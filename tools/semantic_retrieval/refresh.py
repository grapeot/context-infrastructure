"""Bounded current-manifest refresh using the author's unchanged cache mechanism."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from datetime import datetime, timezone

from . import __main__ as overlay


def save_status(data, name='refresh-status.json'):
    path = overlay.STATE / name
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    temporary.replace(path)


def select_ready(ready, documents, limit, document_slots=2):
    # Keep live memory/documents moving during the one-time chat backlog.
    docs = sorted((path for path in ready if path in documents),
                  key=lambda path: documents[path] != 'memory')
    selected = docs[:min(limit, document_slots)]
    selected += [path for path in ready if path not in documents][:max(0, limit-len(selected))]
    selected += [path for path in ready if path not in selected][:max(0, limit-len(selected))]
    return selected


def file_order(path):
    try:
        return (Path(path).stat().st_size, path)
    except FileNotFoundError:
        return (0, path)


def refresh():
    from semantic_search_skill.index import CacheConfig, SemanticIndex
    os.umask(0o077)
    overlay.STATE.mkdir(parents=True, exist_ok=True)
    with (overlay.STATE / 'refresh.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps(dict(status='already_running')))
            return
        config = json.loads(overlay.CONFIG.read_text())
        cache = overlay.STATE / 'cache'
        index = SemanticIndex(cache, CacheConfig(provider=config['provider'], model=config['model']))
        index.load()
        files = overlay.current_files()
        pending = index.changed_files(files)
        # Small sources become searchable quickly; every immutable source eventually advances.
        pending.sort(key=file_order)
        failure_file = overlay.STATE / 'refresh-failures.json'
        failures = json.loads(failure_file.read_text()) if failure_file.exists() else {}
        ready = [path for path in pending if failures.get(path, {}).get('retry_after', 0) <= time.time()]
        documents = overlay.document_catalog(overlay.ROOT)
        selected = select_ready(ready, documents, config.get('refresh_files', 8),
                                config.get('document_refresh_files', 2))
        report = dict(status='running', started_at=datetime.now(timezone.utc).isoformat(),
                      current_files=len(files), pending_before=len(pending), selected_files=len(selected),
                      completed_files=0, chunks_added=0, embedding_requests=0,
                      deferred_files=len(pending)-len(ready), failed_files=0,
                      document_files=len(documents), selected_document_files=sum(path in documents for path in selected))
        save_status(report)
        started = time.monotonic()
        try:
            env = dict(os.environ)
            for key in list(env):
                if key.startswith('SEMANTIC_SEARCH_'):
                    env.pop(key)
            env['OPENAI_API_KEY'] = overlay.api_key_from_config(config)
            with tempfile.TemporaryDirectory(prefix='refresh-', dir=overlay.STATE) as temp:
                empty = Path(temp) / 'empty.env'; empty.write_text('')
                listing = Path(temp) / 'files.txt'
                for path in selected:
                    listing.write_text(path + '\n')
                    command = overlay.invocation('rebuild', config, listing)
                    command[1:1] = ['--env-file', str(empty)]
                    result = subprocess.run(command, cwd=overlay.ROOT, env=env, capture_output=True, text=True)
                    if result.returncode:
                        # Keep diagnostics private, separate from aggregate progress.
                        (overlay.STATE / 'refresh-error.log').write_text(result.stdout + result.stderr)
                        attempts = failures.get(path, {}).get('attempts', 0) + 1
                        failures[path] = dict(attempts=attempts, exit_code=result.returncode,
                                              retry_after=time.time()+min(60*2**min(attempts-1, 6), 3600))
                        save_status(failures, 'refresh-failures.json')
                        report['failed_files'] += 1
                        save_status(report)
                        continue
                    event = json.loads(result.stdout)
                    failures.pop(path, None)
                    save_status(failures, 'refresh-failures.json')
                    report['completed_files'] += event['files_updated']
                    report['chunks_added'] += event['chunks_added']
                    report['embedding_requests'] += event['embedding_requests']
                    report['elapsed_seconds'] = round(time.monotonic() - started, 3)
                    save_status(report)
            # Re-read manifest: new archives can arrive during inference.
            current = overlay.current_files()
            remaining = index.changed_files(current)
            report.update(status='caught_up' if not remaining else 'partial', pending_after=len(remaining),
                          current_files=len(current), elapsed_seconds=round(time.monotonic()-started, 3),
                          completed_at=datetime.now(timezone.utc).isoformat())
            save_status(report)
            print(json.dumps(report))
            if not remaining:
                from .cadence import restore_after_catchup
                restore_after_catchup()
            if report['failed_files'] and not report['completed_files']:
                raise RuntimeError('Upstream refresh failed; file retries are deferred')
        except Exception as exc:
            report.update(status='failed', error=str(exc), elapsed_seconds=round(time.monotonic()-started, 3))
            save_status(report)
            raise


if __name__ == '__main__':
    refresh()
