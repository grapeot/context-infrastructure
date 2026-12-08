"""Manual, offline speaker diarization for approved Plaud background archives."""

import argparse
import fcntl
from html import escape
import json
import math
import os
from pathlib import Path
import sys
import tempfile

from . import __main__ as manual
from .background import paths
from .background_worker import RATE
from .prepare_evaluation import fetch
from .search import instant, object_json, published, refresh, regular, require
from tools.model_management.routing import fingerprint


VERSIONS = {'av': '19.0.2', 'numpy': '2.5.5', 'sherpa-onnx': '1.13.7'}
PROFILE = {'threshold': 0.5, 'min_duration_on': 0.3, 'min_duration_off': 0.5}
MAX_SECONDS = 3600
ARTIFACTS = ('turns.json', 'review.html')


def catalog():
    return manual.read(manual.PACKAGE / 'diarization_models.json')


def assets(state, *, create=False):
    root = state / 'diarization' / '.cache' / 'models'
    require(root.resolve() == root)
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def prepare(state):
    """Fetch only pinned public weights, without opening any private input."""
    root = assets(state, create=True)
    for spec in catalog().values():
        file = root / spec['filename']
        require(not file.is_symlink() and not file.with_suffix('.onnx.partial').is_symlink())
        url = f"https://huggingface.co/{spec['repository']}/resolve/{spec['revision']}/{spec['filename']}"
        fetch(url, file, spec['size'], spec['sha256'])
    return {'status': 'weights_verified'}


def infer(state, request):
    root = assets(state)
    runtime = state / 'asr/evaluation/.venv/bin/python'
    require(runtime.is_file() and os.access(runtime, os.X_OK))
    models = {}
    for role, spec in catalog().items():
        file = regular(root / spec['filename'])
        require(file.stat().st_size == spec['size'] and manual.sha256(file) == spec['sha256'])
        models[role] = str(file)
    response = manual.run_isolated(runtime, 'diarization_worker.py',
                                   {**request, 'runtime_versions': VERSIONS, 'profile': PROFILE, 'models': models},
                                   1200 if request['action'] == 'run' else 45)
    require(response['isolation'] == 'seccomp_socket_denied')
    return response


def approved(state, key):
    require(manual.HEX.fullmatch(key) and not state.is_symlink() and not (state / 'asr').is_symlink())
    root = paths(state)
    since = instant(object_json(regular(root / 'control.json').read_bytes())['enabled_at'])
    _, transcript_version, _, _ = published(state, root / 'runs' / key, since)
    audio, source = manual.archive_source(state, key)
    require(source['duration_seconds'] <= MAX_SECONDS)
    return audio, source, transcript_version


def normalize(raw, samples):
    require(isinstance(raw, list))
    validated = []
    for turn in raw:
        a, b, cluster = turn['start'], turn['end'], turn['cluster']
        require(type(cluster) is int and cluster >= 0 and
                all(type(t) in (float, int) and math.isfinite(t) for t in (a, b)) and
                0 <= a < b <= samples / RATE + 0.1)
        first, last = round(a * RATE), min(samples, round(b * RATE))
        require(first < last)
        validated.append((first, last, cluster))
    labels = {}
    turns = []
    for first, last, cluster in sorted(set(validated)):
        if cluster not in labels:
            labels[cluster] = f'SPEAKER_{len(labels) + 1:02}'
        turns.append({'speaker': labels[cluster], 'start_sample': first, 'end_sample': last})
    return turns


def review(audio, turns):
    link = escape(audio.as_uri())
    rows = []
    for turn in turns:
        a, b = turn['start_sample'] / RATE, turn['end_sample'] / RATE
        rows.append(f'<p>{escape(turn["speaker"])} · {a:.3f}–{b:.3f} 秒 · '
                    f'<a href="{link}#t={a:.6f},{b:.6f}">跳到原音</a></p>')
    return ('<!doctype html>\n<html lang="zh-CN"><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; media-src file:; '
            'base-uri \'none\'"><title>Plaud 本机说话人分离</title><h1>Plaud 本机说话人分离</h1>'
            '<p>标签只在本次录音和运行中有效，不代表真人身份。输出未经人工校对，时间可以重叠。'
            '若浏览器不支持时间链接，可在下方播放器按秒定位。</p>'
            f'<audio controls preload="none"><source src="{link}" type="audio/ogg"></audio>'
            f'{"".join(rows) or "<p>模型未返回说话段，不等于录音没有语音。</p>"}</html>\n')


def run(state, key, *, worker=infer):
    audio, source, transcript_version = approved(state, key)
    models = catalog()
    identity = {'schema_version': 1, 'source': source, 'transcript_version': transcript_version,
                'models': models, 'runtime_versions': VERSIONS, 'profile': PROFILE,
                'code_sha256': {name: manual.sha256(manual.PACKAGE / name)
                                for name in ('diarization.py', 'diarization_worker.py', 'worker.py')}}
    run_id = fingerprint(identity)
    root = state / 'diarization' / 'runs'
    require(root.resolve() == root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    final = root / run_id
    lock_path = state / 'asr/manual.lock'
    require(not lock_path.is_symlink())
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if final.exists() or final.is_symlink():
            require(final.is_dir() and not final.is_symlink())
            receipt = manual.read(regular(final / 'receipt.json'))
            require(receipt['status'] == 'completed' and receipt['run_id'] == run_id and
                    receipt['identity'] == identity and all(
                        manual.sha256(regular(final / name)) == receipt['artifact_sha256'][name]
                        for name in ARTIFACTS))
            return final / 'review.html', 'reused'
        require(manual.available_memory_mib() >= 3072)
        samples = round(source['duration_seconds'] * RATE)
        response = worker(state, {'action': 'run', 'audio': str(audio), 'samples': samples})
        require(response['isolation'] == 'seccomp_socket_denied')
        turns = normalize(response['turns'], samples)
        # Revalidate the source and transcript before making a result visible.
        require(approved(state, key) == (audio, source, transcript_version))
        with tempfile.TemporaryDirectory(dir=root, prefix='.partial-') as name:
            stage = Path(name)
            manual.write(stage / 'turns.json', {'sample_rate': RATE, 'timestamp_basis': 'original_audio_samples',
                                               'label_scope': 'recording_and_run_only', 'turns': turns})
            (stage / 'review.html').write_text(review(audio, turns), encoding='utf-8')
            manual.write(stage / 'receipt.json', {
                'status': 'completed', 'quality_status': 'unreviewed', 'run_id': run_id, 'identity': identity,
                'isolation': response['isolation'], 'finished_at': manual.now(),
                'turns': len(turns), 'labels': len({t['speaker'] for t in turns}),
                'artifact_sha256': {name: manual.sha256(stage / name) for name in ARTIFACTS}})
            for name in (*ARTIFACTS, 'receipt.json'):
                (stage / name).chmod(0o600)
            stage.rename(final)
    return final / 'review.html', 'completed'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('prepare', help='download pinned public model weights only')
    actions.add_parser('check', help='load local weights in the isolated worker without opening audio')
    actions.add_parser('status', help='count eligible background publications without printing private content')
    actions.add_parser('run', help='diarize a single approved archive').add_argument('--source-key', required=True)
    args = parser.parse_args()
    state = manual.STATE
    os.umask(0o077)
    try:
        if args.action == 'prepare':
            result = prepare(state)
        elif args.action == 'check':
            result = {'status': 'ready', **infer(state, {'action': 'probe'})}
        elif args.action == 'status':
            result = refresh(state, check=True)
        else:
            page, status = run(state, args.source_key)
            result = {'status': status, 'review': page.as_uri()}
        print(json.dumps(result, ensure_ascii=False))
    except BlockingIOError:
        print('Plaud ASR or diarization is busy. Retry later.', file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        print('Plaud diarization did not complete. Check local stage, model setup and source eligibility.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
