"""Absolute-path cron entry. Private logs and bounded model calls."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def main():
    os.umask(0o077)
    os.chdir(ROOT)
    from tools.chat_context import pipeline as p
    from tools.chat_context import background as b
    logs = b.STATE / 'logs'
    logs.mkdir(parents=True, exist_ok=True)
    action = sys.argv[1]
    with (logs / (action + '.log')).open('a') as log:
        os.dup2(log.fileno(), 1); os.dup2(log.fileno(), 2)
        print('\nRun:', b.now(), action, flush=True)
        if action in ('sync', 'sync-codex'):
            with b.writer_lock():
                result = b.sync_codex()
            print(p.encode(result), flush=True)
            if result['status'] != 'ok': sys.exit(2)
        elif action == 'sync-notes':
            with b.writer_lock():
                from tools.chat_context.notes import sync as sync_notes
                result = sync_notes()
            print(p.encode(result), flush=True)
            if result['status'] == 'partial': sys.exit(2)
        else:
            from tools.chat_context.worker import run_due
            print(p.encode(run_due(action)), flush=True)


if __name__ == '__main__':
    main()
