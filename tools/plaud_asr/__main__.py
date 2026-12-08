"""Run the ADR-001 manual Plaud ASR path. No downloads or scheduler hooks."""

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
from html import escape
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import perf_counter
from uuid import uuid4

from tools.model_management.routing import RoutingError, Task, choose, fingerprint


PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parents[1]
STATE = ROOT / 'contexts/memory/plaud'
HEX = re.compile(r'[0-9a-f]{64}')
PREPROCESSING = 'local-ogg-mono-float32-16000hz-v1'


class WorkflowError(ValueError):
    pass


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')


def sha256(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def archive_source(state, key):
    if not HEX.fullmatch(key):
        raise WorkflowError('Source must be a Plaud archive key (64 lowercase hexadecimal characters)')
    archive = state / 'archive'
    folder = archive / key
    receipt, audio = folder / 'receipt.json', folder / 'original.audio'
    if archive.is_symlink() or folder.is_symlink() or receipt.is_symlink() or audio.is_symlink():
        raise WorkflowError('Archive paths must not be symbolic links')
    if not (receipt.is_file() and audio.is_file()):
        raise WorkflowError('Source is not an accepted local Plaud archive object')
    data = read(receipt)
    validation = data['validation']
    if (data.get('mime_type') != 'audio/ogg' or validation.get('bytes') != audio.stat().st_size
            or not HEX.fullmatch(validation['sha256']) or sha256(audio) != validation['sha256']):
        raise WorkflowError('Archive format or integrity check failed')
    duration = validation['duration_seconds']
    if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
        raise WorkflowError('Invalid source duration')
    return audio, {
        'archive_key': key, 'sha256': validation['sha256'], 'duration_seconds': duration,
        'recorded_at_ms': data['metadata'].get('start_at_ms'), 'content_version': data['content_version'],
    }


def available_memory_mib():
    for line in Path('/proc/meminfo').read_text().splitlines():
        if line.startswith('MemAvailable:'):
            return int(line.split()[1]) // 1024
    raise WorkflowError('Cannot read available host memory')


def prepare_asr(plan, root):
    if (plan.model['adapter'], plan.model['device'], plan.model['compute_type']) != ('faster-whisper', 'cpu', 'int8'):
        raise WorkflowError('No matching offline adapter in this phase')
    runtime = root / plan.deployment['python']
    model_dir = (root / plan.deployment['model_dir']).resolve()
    if not runtime.is_file() or not os.access(runtime, os.X_OK) or not model_dir.is_dir():
        raise WorkflowError('Configured local runtime or model directory is missing')
    verify_model_files(model_dir, plan.model)
    return runtime, model_dir


def verify_model_files(model_dir, model):
    if model_dir.resolve() != model_dir or not model_dir.is_dir():
        raise WorkflowError('Invalid local model directory')
    expected_paths = {Path(n) for n in model['files_sha256']}
    allowed_dirs = {part for path in expected_paths for part in path.parents if part != Path('.')}
    for filename, expected in model['files_sha256'].items():
        path = model_dir / filename
        if (not path.is_relative_to(model_dir) or path.resolve() != path or not path.is_file()
                or sha256(path) != expected):
            raise WorkflowError('Local model file failed pinned SHA-256 verification')
    # Optional files can change runtime behavior. Only permit the pinned model and
    # the existing downloader's inert receipt in the deployment directory.
    for path in model_dir.rglob('*'):
        allowed = allowed_dirs if path.is_dir() else expected_paths | {Path('download.json')}
        if path.is_symlink() or path.relative_to(model_dir) not in allowed:
            raise WorkflowError('Local model directory contains unregistered files')


def invoke_worker(runtime, model_dir, audio, source, model, profile):
    request = {'model_dir': str(model_dir), 'audio': str(audio),
               'duration_seconds': source['duration_seconds'], 'parameters': profile['parameters'],
               'runtime_versions': model['runtime_versions']}
    return run_isolated(runtime, 'worker.py', request, profile['timeout_seconds'])


def run_isolated(runtime, script, request, timeout):
    env = {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C.UTF-8', 'HF_HUB_OFFLINE': '1',
           'TRANSFORMERS_OFFLINE': '1', 'HF_HUB_DISABLE_TELEMETRY': '1', 'DO_NOT_TRACK': '1'}
    try:
        result = subprocess.run(
            [str(runtime), '-I', '-B', str(PACKAGE / script)],
            input=json.dumps(request), capture_output=True, text=True, cwd=PACKAGE,
            env=env, timeout=timeout, close_fds=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkflowError('Offline worker timed out; safe to retry') from exc
    if result.returncode:
        error = result.stderr.splitlines()[-1].strip() if result.stderr.strip() else ''
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9]*Error', error):
            error = 'WorkerError'
        raise WorkflowError(f'Offline worker failed ({error}); no result published')
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise WorkflowError('Offline worker returned invalid JSON') from exc


def validate_output(result, duration, model):
    if (result.get('network_isolation') != 'seccomp_socket_denied'
            or result.get('timestamp_basis') != 'original_audio_seconds'
            or result.get('timestamp_granularity') != model['timestamp_granularity']
            or result.get('runtime_versions') != model['runtime_versions']):
        raise WorkflowError('Result lacks required isolation, time basis or runtime evidence')
    previous = -1
    for entry in result['segments']:
        start, end = entry['start_seconds'], entry['end_seconds']
        if not (math.isfinite(start) and math.isfinite(end) and previous <= start
                and 0 <= start <= end <= duration + 0.1 and isinstance(entry['text'], str)):
            raise WorkflowError('Result contains invalid segment offsets or text')
        previous = start


def review(result, source_link):
    link = escape(source_link, quote=True)
    paragraphs = []
    for segment in result['segments']:
        start = segment['start_seconds']
        label = f'{int(start // 60):02}:{start % 60:06.3f}'
        paragraphs.append(f'<p><button type="button" data-start="{start}">{label}</button> '
                          f'{escape(segment["text"])}</p>')
    body = '\n'.join(paragraphs) or '<p>模型未输出语音片段；尚未经人工回听核对。</p>'
    return f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Plaud 本机转写</title>
<style>:root{{color-scheme:light dark}}body{{max-width:48rem;margin:2rem auto;padding:0 1rem;font:1rem/1.6 system-ui}}button{{font:inherit;cursor:pointer}}audio{{width:100%}}</style>
<h1>Plaud 本机转写</h1><p>原始模型输出，未经人工校对。点时间戳可回听原音。</p>
<audio controls preload="metadata"><source src="{link}" type="audio/ogg"></audio>
<p><a href="{link}">打开原音文件</a></p>
{body}
<script>
document.addEventListener('click', event => {{
    const marker = event.target.closest('button[data-start]');
    if (!marker) return;
    const audio = document.querySelector('audio');
    audio.currentTime = Number(marker.dataset.start);
    audio.play().catch(() => {{}});
}});
</script></html>
"""


def run(state, key, *, root=ROOT, worker=invoke_worker, memory=available_memory_mib):
    state = state.resolve()
    target = state / 'asr'
    runs = target / 'runs'
    failures = target / 'failures'
    for path in (target, runs, failures, target / 'manual.lock'):
        if path.is_symlink():
            raise WorkflowError('ASR state and lock paths must not be symbolic links')
    for directory in (target, runs, failures):
        directory.mkdir(mode=0o700, exist_ok=True)
    with (target / 'manual.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WorkflowError('One ASR job is active; retry after it finishes') from exc
        audio, source = archive_source(state, key)
        policy = read(PACKAGE / 'routing.json')
        deployment_path = target / 'deployment.json'
        if not deployment_path.is_file():
            raise WorkflowError('The private Plaud ASR deployment.json is missing')
        catalog = read(PACKAGE / 'models.json')
        profile = policy['modes']['manual']
        if source['duration_seconds'] > profile['max_audio_seconds']:
            raise WorkflowError('Source exceeds the manual pilot duration limit; no processing started')
        task = Task('asr', 'manual', key)
        plan = choose(task, catalog, policy, read(deployment_path), memory())
        runtime, model_dir = prepare_asr(plan, root)
        identity = {'source': source, 'model_id': plan.model_id, 'model': plan.model,
                    'parameters': profile['parameters'], 'preprocessing': PREPROCESSING,
                    'policy_sha256': plan.policy_sha256, 'worker_sha256': sha256(PACKAGE / 'worker.py')}
        run_id = fingerprint(identity)
        final = runs / run_id
        if final.exists() or final.is_symlink():
            if final.is_symlink() or not all((final / f).is_file() and not (final / f).is_symlink()
                                             for f in ('receipt.json', 'transcript.json', 'review.html')):
                raise WorkflowError('Prior run is incomplete or invalid; it will not be overwritten')
            old = read(final / 'receipt.json')
            if (old.get('status') != 'completed' or old.get('identity') != identity
                    or old.get('artifact_sha256') != {
                        name: sha256(final / name) for name in ('transcript.json', 'review.html')}):
                raise WorkflowError('Prior run failed integrity verification; it will not be overwritten')
            return {'status': 'reused', 'run_id': run_id, 'review': str(final / 'review.html')}
        started = now()
        start = perf_counter()
        try:
            result = worker(runtime, model_dir, audio, source, plan.model, profile)
            validate_output(result, source['duration_seconds'], plan.model)
            if sha256(audio) != source['sha256']:
                raise WorkflowError('Original audio changed; no result published')
        except (WorkflowError, OSError, TypeError, KeyError, ValueError) as exc:
            write(failures / f'{run_id}-{uuid4().hex}.json',
                  {'status': 'failed', 'run_id': run_id, 'started_at': started,
                   'finished_at': now(), 'source_sha256': source['sha256'], 'error_type': type(exc).__name__})
            raise
        source_link = os.path.relpath(audio, final)
        with tempfile.TemporaryDirectory(prefix='.stage-', dir=runs) as temp:
            staging = Path(temp) / 'result'
            staging.mkdir(mode=0o700)
            write(staging / 'transcript.json', result)
            (staging / 'review.html').write_text(review(result, source_link), encoding='utf-8')
            metrics = {**result['metrics'], 'wall_seconds': round(perf_counter() - start, 3),
                       'rtf': round(result['metrics']['transcription_seconds'] / source['duration_seconds'], 4)}
            write(staging / 'receipt.json', {
                'schema_version': 1, 'status': 'completed', 'run_id': run_id, 'identity': identity,
                'started_at': started, 'finished_at': now(), 'source_path': source_link,
                'route': {'model_id': plan.model_id, 'reason': plan.reason, 'policy_version': plan.policy_version,
                          'language_used_for_routing': task.language, 'skipped': plan.skipped},
                'network_isolation': result['network_isolation'], 'metrics': metrics,
                'quality_status': 'unreviewed' if result['segments'] else 'no_segments_unreviewed',
                'artifact_sha256': {name: sha256(staging / name) for name in ('transcript.json', 'review.html')},
            })
            staging.rename(final)
        return {'status': 'completed', 'run_id': run_id, 'review': str(final / 'review.html'), 'metrics': metrics}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['run'])
    parser.add_argument('--source-key', required=True, help='Version key from the local Plaud archive')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        print(json.dumps(run(STATE, args.source_key), ensure_ascii=False))
    except (WorkflowError, RoutingError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f'Invalid local input or configuration ({type(exc).__name__})', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
