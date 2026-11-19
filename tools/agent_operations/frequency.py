"""Switch existing local schedules; bulk mode requires an explicit import scope."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import urllib.request

import yaml

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / 'contexts/memory/chat_context/agentic'


def transform(config, crontab, mode):
    jobs = config['periodic_jobs']
    jobs['semantic_refresh']['schedule']['every_seconds'] = 60 if mode == 'bulk' else 7200
    jobs['private_backup']['schedule']['every_seconds'] = 3600
    lines = crontab.splitlines()
    matches = [i for i, line in enumerate(lines)
               if not line.lstrip().startswith('#') and
               str(ROOT / 'tools/chat_context/cron.py') in line and
               line.split()[-1] in ('sync', 'sync-codex')]
    if len(matches) != 1:
        raise ValueError('Expected exactly one existing Codex archive cron entry')
    i = matches[0]
    command = lines[i].split(maxsplit=5)[5].rsplit(' ', 1)[0] + ' sync-codex'
    lines[i] = ('*/15 * * * * ' if mode == 'bulk' else '0 * * * * ') + command
    return config, '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['daily', 'bulk'])
    parser.add_argument('--scope', help='User-authorized import scope; required for bulk')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if args.mode == 'bulk' and not args.scope:
        parser.error('bulk requires an explicitly authorized --scope')
    config_path = STATE / 'launcher.yaml'
    original = config_path.read_text()
    cron = subprocess.run(['crontab', '-l'], check=True, capture_output=True, text=True).stdout
    config, updated = transform(yaml.safe_load(original), cron, args.mode)
    if not args.apply:
        print(json.dumps(dict(mode=args.mode, semantic_seconds=config['periodic_jobs']['semantic_refresh']['schedule']['every_seconds'],
                              backup_check_seconds=3600, codex_minutes=15 if args.mode == 'bulk' else 60,
                              notes='explicit per-import sync-notes only')))
        return
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    folder = STATE / 'schedule-change' / stamp
    folder.mkdir(parents=True, exist_ok=False)
    (folder / 'launcher-before.yaml').write_text(original)
    (folder / 'crontab-before.txt').write_text(cron)
    request = urllib.request.Request('http://127.0.0.1:7997/periodic/reload', method='POST')
    try:
        config_path.write_text(yaml.safe_dump(config, sort_keys=False))
        subprocess.run(['crontab', '-'], input=updated, text=True, check=True)
        with urllib.request.urlopen(request, timeout=30) as response:
            reload_result = json.load(response)
        with urllib.request.urlopen('http://127.0.0.1:7997/periodic', timeout=30) as response:
            actual = json.load(response)
        by_label = {job['label']: job for job in actual}
        assert len(by_label) == len(actual) == len(config['periodic_jobs'])
        for name, expected in config['periodic_jobs'].items():
            assert by_label[name]['declared']['schedule']['type'] == expected['schedule']['type']
            for key, value in expected['schedule'].items():
                assert by_label[name]['declared']['schedule'][key] == value, name
        assert subprocess.run(['crontab', '-l'], check=True, capture_output=True, text=True).stdout == updated
    except Exception:
        config_path.write_text(original)
        subprocess.run(['crontab', '-'], input=cron, text=True, check=True)
        with urllib.request.urlopen(request, timeout=30):
            pass
        raise
    receipt = dict(mode=args.mode, scope=args.scope, applied_at=stamp, verified=True,
                   before_folder=str(folder), reload=reload_result,
                   periodic=actual, crontab=updated)
    (folder / 'receipt.json').write_text(json.dumps(receipt, ensure_ascii=False, indent=2))
    previous = STATE / 'frequency-mode.json'
    if previous.exists():
        (folder / 'previous-mode.json').write_text(previous.read_text())
    previous.write_text(json.dumps(receipt, ensure_ascii=False, indent=2))
    print(json.dumps(dict(mode=args.mode, verified=True, receipt=str(folder / 'receipt.json'))))


if __name__ == '__main__':
    main()
