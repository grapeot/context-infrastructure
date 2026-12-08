"""Plaud background queue: new archives only, resumable local transcription."""

import argparse
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import shutil
import sys
from time import monotonic, time

from tools.model_management.routing import RoutingError, Task, choose, fingerprint
from tools.plaud_ingest.__main__ import write_json
from . import __main__ as manual
from .background_worker import BLOCK, MARGIN, RATE
from .evaluate import SHERPA_VERSIONS


JOBS_PER_TICK = 4
MIN_FREE_BYTES = 2 * 1024**3
MAX_ATTEMPTS = 4


def paths(state):
    root = state / 'asr/background'
    for path in (root, root / 'runs', root / '.cache'):
        if path.is_symlink():
            raise manual.WorkflowError('Background state must not be a symbolic link')
    return root


def language_evidence(windows, thresholds):
    observed = [w['candidates'] for w in windows if w['voiced_samples'] >= 3 * RATE]
    if len(observed) < thresholds['mandarin_min_windows']:
        return 'unknown', 'insufficient_voiced_windows'
    if all(len(c) >= 2 and c[0]['language'] == 'zh'
           and c[0]['score'] >= thresholds['mandarin_min_score']
           and c[0]['score'] - c[1]['score'] >= thresholds['mandarin_min_margin'] for c in observed):
        return 'zh', 'mandarin_consensus'
    return 'unknown', 'non_mandarin_or_uncertain'


def eligible_archives(state, enabled_at):
    """Require both a new recording and a new accepted local receipt."""
    since = datetime.fromisoformat(enabled_at)
    for receipt in (state / 'archive').glob('*/receipt.json'):
        key = receipt.parent.name
        if not manual.HEX.fullmatch(key) or receipt.parent.is_symlink() or receipt.is_symlink():
            continue
        try:
            row = manual.read(receipt)
            saved = datetime.fromisoformat(row['saved_at'])
            recorded = row['metadata'].get('start_at_ms') or row['metadata'].get('created_at_ms')
            if saved >= since and isinstance(recorded, int) and recorded >= since.timestamp() * 1000:
                yield saved, key
        except (OSError, ValueError, TypeError, KeyError):
            continue


def configuration(state):
    catalog = manual.read(manual.PACKAGE / 'models.json')
    policy = manual.read(manual.PACKAGE / 'background_routing.json')
    deployment = manual.read(state / 'asr/deployment.json')
    medium = dict(deployment['models']['whisper-medium'], status='admitted')
    assets = state / 'asr/evaluation/.cache/models'
    deployments = {'schema_version': 1, 'models': {
        'whisper-medium': medium,
        'sensevoice-small': {'execution': 'local_subprocess', 'status': 'admitted',
                             'python': str(state / 'asr/evaluation/.venv/bin/python'),
                             'model_dir': str(assets / 'sensevoice-small')},
    }}
    return catalog, policy, deployments, assets


def runtime(deployment):
    path = manual.ROOT / deployment['python']
    if not path.is_file() or not os.access(path, os.X_OK):
        raise manual.WorkflowError('Expected local interpreter not available')
    return path


def worker(python, versions, action, timeout=300, **params):
    result = manual.run_isolated(python, 'background_worker.py',
                                 {'action': action, 'runtime_versions': versions, **params}, timeout)
    if result.get('isolation') != 'seccomp_socket_denied':
        raise manual.WorkflowError('Missing background worker isolation receipt')
    return result


def checked_models(state, *, sense_required=False):
    catalog, policy, deployments, assets = configuration(state)
    models = catalog['models']
    medium = deployments['models']['whisper-medium']
    whisper_python = runtime(medium)
    whisper_versions = models['whisper-medium']['runtime_versions']
    manual.verify_model_files((manual.ROOT / medium['model_dir']).resolve(), models['whisper-medium'])
    manual.verify_model_files(assets / 'whisper-tiny', models['whisper-tiny'])
    sense = deployments['models']['sensevoice-small']
    try:
        runtime(sense)
        manual.verify_model_files(Path(sense['model_dir']), models['sensevoice-small'])
    except (manual.WorkflowError, OSError):
        if sense_required:
            raise
        sense['status'] = 'unavailable'
    return catalog, policy, deployments, assets, whisper_python, whisper_versions


def check(state):
    data = checked_models(state, sense_required=True)
    runtime_sense = runtime(data[2]['models']['sensevoice-small'])
    for python, module in ((data[4], 'faster_whisper'), (runtime_sense, 'sherpa_onnx')):
        result = manual.run_isolated(python, 'background_worker.py',
                                     {'action': 'probe', 'module': module,
                                      'runtime_versions': data[5] if module == 'faster_whisper' else SHERPA_VERSIONS}, 30)
        if result.get('isolation') != 'seccomp_socket_denied':
            raise manual.WorkflowError('Offline worker probe failed')
    return {'status': 'ready', 'changed': False}


def ensure_pcm(cache, audio, source, python, versions):
    cache.mkdir(mode=0o700, exist_ok=True)
    pcm, meta, partial = (cache / name for name in ('audio.s16', 'receipt.json', 'audio.s16.partial'))
    if any(p.is_symlink() for p in (cache, pcm, meta, partial)):
        raise manual.WorkflowError('Invalid generated PCM cache path')
    if pcm.is_file() and meta.is_file():
        saved = manual.read(meta)
        if saved['source_sha256'] == source['sha256'] and pcm.stat().st_size == 2 * saved['samples']:
            return pcm, saved['samples']
    expected = round(source['duration_seconds'] * RATE)
    if shutil.disk_usage(cache).free < expected * 2 + MIN_FREE_BYTES:
        raise manual.WorkflowError('Insufficient disk space for the recoverable PCM cache')
    result = worker(python, versions, 'decode', timeout=360, audio=str(audio),
                    pcm=str(partial), expected_samples=expected)
    if manual.sha256(audio) != source['sha256']:
        raise manual.WorkflowError('Archived source changed during decode')
    count = result['samples']
    if partial.stat().st_size != count * 2:
        raise manual.WorkflowError('The decoded PCM cache is incomplete')
    partial.replace(pcm)
    write_json(meta, {'source_sha256': source['sha256'], 'samples': count})
    return pcm, count


def progress(job, identity, total):
    offset, count = 0, 0
    for path in sorted(job.glob('chunk-*.json')):
        row = manual.read(path)
        if (row['job_identity'] != identity or row['start_sample'] != offset
                or not offset < row['end_sample'] <= total or path.name != f'chunk-{count:08d}.json'):
            raise manual.WorkflowError('Stored transcript checkpoints are not contiguous')
        offset, count = row['end_sample'], count + 1
    return offset, count


def validate_segments(segments, start, end):
    previous = start
    for part in segments:
        a, b = part['start_sample'], part['end_sample']
        if not (isinstance(a, int) and isinstance(b, int) and previous <= a <= b <= end
                and isinstance(part['text'], str) and part['granularity'] in ('vad_slice', 'model_segment')):
            raise manual.WorkflowError('Unexpected ASR segment range or format')
        previous = a


def completed(job, audio, source, plan, count, total):
    if manual.sha256(audio) != source['sha256']:
        raise manual.WorkflowError('Archived source changed; will not publish')
    parts = []
    actual_models = set()
    for path in sorted(job.glob('chunk-*.json')):
        row = manual.read(path)
        if row['model'] != 'no_speech':
            actual_models.add(row['model'])
        for segment in row['segments']:
            parts.append({**segment, 'start_seconds': round(segment['start_sample'] / RATE, 3),
                          'end_seconds': round(segment['end_sample'] / RATE, 3), 'model': row['model']})
    result = {'source': source, 'timestamp_basis': 'original_audio_seconds',
              'planned_model': plan['model_id'], 'segments': parts}
    transcript = job / 'transcript.json'
    write_json(transcript, result)
    with (job / '.review.html.tmp').open('w', encoding='utf-8') as handle:
        handle.write(manual.review(result, os.path.relpath(audio, job)))
        handle.flush()
        os.fsync(handle.fileno())
    page = job / 'review.html'
    (job / '.review.html.tmp').replace(page)
    write_json(job / 'receipt.json', {
        'status': 'completed', 'finished_at': manual.now(), 'source': source,
        'chunks': count, 'samples': total, 'planned_model': plan['model_id'], 'actual_models': sorted(actual_models),
        'quality_status': 'unreviewed', 'route': plan,
        'artifact_sha256': {f.name: manual.sha256(f) for f in (transcript, page)},
    })


def process(state, root, key, budget, deadline):
    audio, source = manual.archive_source(state, key)
    catalog, policy, deployments, assets, py, versions = checked_models(state)
    job = root / 'runs' / key
    cache = root / '.cache' / key
    if job.is_symlink() or cache.is_symlink():
        raise manual.WorkflowError('Invalid background job path')
    job.mkdir(mode=0o700, exist_ok=True)
    pcm, total = ensure_pcm(cache, audio, source, py, versions)
    plan_path = job / 'plan.json'
    model_names = ('whisper-tiny', 'whisper-medium', 'sensevoice-small')
    identity = fingerprint({'source': source, 'policy': policy, 'samples': total,
                            'models': [catalog['models'][name] for name in model_names],
                            'worker': manual.sha256(manual.PACKAGE / 'background_worker.py')})
    if plan_path.is_file():
        route = manual.read(plan_path)
        if route['job_identity'] != identity:
            raise manual.WorkflowError('Pinned job settings changed; no checkpoint was overwritten')
    else:
        verdict = worker(py, versions, 'lid', pcm=str(pcm), samples=total,
                         model_dir=str(assets / 'whisper-tiny'))
        lang, reason = language_evidence(verdict['windows'], policy['language_evidence'])
        selected = choose(Task('asr', 'background', key, lang), catalog, policy,
                          deployments, manual.available_memory_mib())
        route = {'job_identity': identity, 'model_id': selected.model_id, 'language_evidence': lang,
                 'selection_reason': reason, 'selection_policy': selected.policy_version,
                 'policy_sha256': selected.policy_sha256, 'skipped': selected.skipped,
                 'model_revisions': {name: catalog['models'][name]['revision'] for name in model_names},
                 'windows': verdict['windows']}
        write_json(plan_path, route)
    offset, count = progress(job, identity, total)
    for _ in range(budget):
        if offset == total or monotonic() + 330 >= deadline:
            break
        if not manual.read(root / 'control.json')['enabled']:
            break
        if manual.available_memory_mib() < 3072:
            break
        block = worker(py, versions, 'plan_chunk', pcm=str(pcm), start_sample=offset, samples=total)
        end = block['end_sample']
        if not offset < end <= min(total, offset + BLOCK + MARGIN):
            raise manual.WorkflowError('Invalid checkpoint extent')
        model_id, fallback, segments = route['model_id'], None, []
        if block['speech']:
            def infer(name):
                deployment = deployments['models'][name]
                if deployment['status'] != 'admitted':
                    raise manual.WorkflowError('Selected local candidate is unavailable')
                return worker(runtime(deployment), versions if name == 'whisper-medium' else SHERPA_VERSIONS,
                              'asr', model_id=name, model_dir=str(manual.ROOT / deployment['model_dir']),
                              pcm=str(pcm), start_sample=offset, end_sample=end, speech=block['speech'])['segments']

            try:
                segments = infer(model_id)
                validate_segments(segments, offset, end)
                if model_id == 'sensevoice-small' and not any(s['text'].strip() for s in segments):
                    raise manual.WorkflowError('SenseVoice returned no text for voiced audio')
            except (manual.WorkflowError, OSError, ValueError, TypeError, KeyError):
                if model_id != 'sensevoice-small':
                    raise
                fallback, model_id = 'sensevoice_unavailable_or_failed', 'whisper-medium'
                segments = infer(model_id)
                validate_segments(segments, offset, end)
        else:
            model_id = 'no_speech'
        write_json(job / f'chunk-{count:08d}.json', {
            'job_identity': identity, 'start_sample': offset, 'end_sample': end,
            'boundary': block['boundary'], 'model': model_id, 'fallback': fallback,
            'finished_at': manual.now(), 'segments': segments,
        })
        offset, count = end, count + 1
    if offset == total:
        completed(job, audio, source, route, count, total)
        pcm.unlink(missing_ok=True)
        return {'status': 'completed', 'chunks': count}
    return {'status': 'in_progress', 'chunks': count, 'processed_seconds': round(offset / RATE, 1),
            'audio_seconds': source['duration_seconds']}


def status(state):
    root = paths(state)
    control = root / 'control.json'
    if not control.is_file() or not manual.read(control)['enabled']:
        return {'status': 'disabled'}
    enabled_at = manual.read(control)['enabled_at']
    paths_by_key = [root / 'runs' / key for _, key in eligible_archives(state, enabled_at)]
    return {'status': 'enabled', 'enabled_at': enabled_at,
            'pending': sum(not (d / 'receipt.json').is_file() for d in paths_by_key),
            'needs_attention': sum((d / 'retry.json').is_file() and
                                   manual.read(d / 'retry.json')['attempt'] >= MAX_ATTEMPTS
                                   for d in paths_by_key),
            'completed': sum((d / 'receipt.json').is_file() for d in paths_by_key)}


def tick(state, *, budget=JOBS_PER_TICK, deadline_seconds=760):
    root = paths(state)
    current = status(state)
    if current['status'] != 'enabled':
        return current
    deadline = monotonic() + deadline_seconds
    with (state / 'asr/manual.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'asr_busy'}
        if manual.available_memory_mib() < 3072:
            return {'status': 'waiting_for_memory'}
        def due(record):
            saved, key = record
            directory = root / 'runs' / key
            return (directory.stat().st_mtime if directory.is_dir() else saved.timestamp(), key)

        for _, key in sorted(eligible_archives(state, current['enabled_at']), key=due):
            job = root / 'runs' / key
            if job.is_symlink():
                continue
            if (job / 'receipt.json').is_file():
                continue
            failed = job / 'retry.json'
            last = manual.read(failed) if failed.is_file() else {}
            if last.get('attempt', 0) >= MAX_ATTEMPTS or last.get('retry_after', 0) > time():
                continue
            before = len(list(job.glob('chunk-*.json')))
            try:
                result = process(state, root, key, budget, deadline)
            except (manual.WorkflowError, RoutingError, OSError, TypeError, KeyError, ValueError) as exc:
                job.mkdir(mode=0o700, exist_ok=True)
                after = len(list(job.glob('chunk-*.json')))
                attempt = (last.get('attempt', 0) if before == after else 0) + 1
                write_json(failed, {'attempt': attempt, 'retry_after': time() + 900 * 2**(attempt-1),
                                    'error_type': type(exc).__name__, 'at': manual.now()})
                return {'status': 'waiting_for_attention' if attempt >= MAX_ATTEMPTS else 'retry_scheduled',
                        'attempt': attempt, 'error_type': type(exc).__name__}
            failed.unlink(missing_ok=True)
            return result
    return {'status': 'idle' if current['pending'] == 0 else 'waiting_for_retry',
            'pending': current['pending']}


def enable(state):
    check(state)
    root = paths(state)
    for folder in (root, root / '.cache', root / 'runs'):
        folder.mkdir(mode=0o700, exist_ok=True)
    control = root / 'control.json'
    existing = manual.read(control) if control.is_file() else {}
    write_json(control, {'enabled': True, 'enabled_at': existing.get('enabled_at', manual.now())})
    return status(state)


def pause(state):
    control = paths(state) / 'control.json'
    if control.is_file():
        write_json(control, {**manual.read(control), 'enabled': False})
    return {'status': 'disabled'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['check', 'enable', 'pause', 'status', 'tick'])
    args = parser.parse_args()
    os.umask(0o077)
    try:
        result = globals()[args.action](manual.STATE)
        print(json.dumps(result, ensure_ascii=False))
    except (manual.WorkflowError, RoutingError, OSError, TypeError, KeyError, ValueError) as exc:
        print(f'Plaud background did not complete ({type(exc).__name__})', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
