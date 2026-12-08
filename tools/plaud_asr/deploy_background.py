"""Install exactly one periodic job in the existing local Process Launcher."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import tempfile
import urllib.request

import yaml

from . import __main__ as manual
from . import background


LABEL = 'plaud_asr'
LAUNCHER = 'http://127.0.0.1:7997'
CONFIG = manual.ROOT / 'contexts/memory/chat_context/agentic/launcher.yaml'


def job():
    return {'label': LABEL, 'command': ['/usr/bin/nice', '-n', '10', str(manual.ROOT / '.venv/bin/python'),
                                       '-m', 'tools.plaud_asr.background', 'tick'],
            'cwd': str(manual.ROOT), 'enabled': True, 'schedule': {'type': 'interval', 'every_seconds': 900},
            'overlap_policy': 'skip', 'misfire_policy': 'skip', 'timeout': 850}


def proposed(original, spec):
    baseline = yaml.safe_load(original)
    if LABEL in baseline['periodic_jobs']:
        if baseline['periodic_jobs'][LABEL] != spec:
            raise ValueError('Existing Plaud ASR job differs; refusing to overwrite')
        return original
    expected = yaml.safe_load(original)
    expected['periodic_jobs'][LABEL] = spec
    lines = yaml.safe_dump({LABEL: spec}, sort_keys=False).splitlines()
    updated = original.rstrip('\n') + '\n' + '\n'.join('  ' + line for line in lines) + '\n'
    if yaml.safe_load(updated) != expected:
        raise ValueError('Cannot append an isolated periodic job without touching other YAML')
    return updated


def call(path, *, method='GET'):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(urllib.request.Request(LAUNCHER + path, method=method), timeout=30) as reply:
        return json.load(reply)


def atomic(path, content, mode):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        temp.chmod(mode)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def compare_readback(actual, expected):
    pinned = ('label', 'command', 'cwd', 'enabled', 'overlap_policy', 'misfire_policy', 'timeout')
    if any(actual.get(key) != expected.get(key) for key in pinned):
        raise ValueError('Launcher did not read back the exact new job settings')
    if any(actual['schedule'].get(key) != value for key, value in expected['schedule'].items()):
        raise ValueError('Launcher did not read back the expected schedule')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    background.check(manual.STATE)
    original = CONFIG.read_text(encoding='utf-8')
    spec = job()
    updated = proposed(original, spec)
    if not args.apply:
        print(json.dumps({'status': 'ready', 'changed': False, 'interval_seconds': 900}))
        return
    labels = set(yaml.safe_load(original)['periodic_jobs']) - {LABEL}
    before = {name: call('/periodic/' + name)['declared'] for name in sorted(labels)}
    root = background.paths(manual.STATE)
    root.mkdir(mode=0o700, exist_ok=True)
    before_dir = root / 'deployment-history'
    before_dir.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    atomic(before_dir / f'{stamp}-launcher-before.yaml', original, 0o600)
    control = root / 'control.json'
    previous_control = control.read_text(encoding='utf-8') if control.is_file() else None
    mode = stat.S_IMODE(CONFIG.stat().st_mode)
    if CONFIG.read_text(encoding='utf-8') != original:
        raise ValueError('Launcher YAML changed during preflight')
    changed = False
    try:
        if updated != original:
            atomic(CONFIG, updated, mode)
            changed = True
        call('/periodic/reload', method='POST')
        compare_readback(call('/periodic/' + LABEL)['declared'], spec)
        if any(call('/periodic/' + name)['declared'] != declaration for name, declaration in before.items()):
            raise ValueError('An existing periodic job did not read back unchanged')
        status = background.enable(manual.STATE)
    except Exception:
        if previous_control is None:
            background.pause(manual.STATE)
        else:
            atomic(control, previous_control, 0o600)
        if changed:
            atomic(CONFIG, original, mode)
            call('/periodic/reload', method='POST')
        raise
    result = {**status, 'interval_seconds': 900, 'other_jobs_verified': len(before)}
    atomic(before_dir / f'{stamp}-receipt.json', json.dumps(result, indent=2) + '\n', 0o600)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
