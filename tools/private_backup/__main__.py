"""Encrypted external-drive backups with SQLite snapshots and a private staging tree."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / 'contexts/memory/private_backup'
CONFIG = STATE / 'config.json'
STAGING = STATE / 'staging'
EXCLUDED_DIRS = {'.venv', '.model-venv', 'vendor', 'node_modules', '__pycache__', '.pytest_cache', 'tmp', '.cache'}
EXCLUDED_PATHS = {'contexts/memory/private_backup',
                  'contexts/memory/chat_context/semantic_search/models',
                  'contexts/memory/chat_context/semantic_search/cache'}


def now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2))
    temporary.replace(path)


def mounted_target(config):
    result = subprocess.run(['findmnt', '--json', '--source', 'UUID=' + config['volume_uuid'],
                             '--output', 'TARGET,SOURCE,UUID,FSTYPE'], capture_output=True, text=True)
    if result.returncode:
        return None
    rows = json.loads(result.stdout).get('filesystems', [])
    if len(rows) != 1:
        raise RuntimeError('Backup volume identity is ambiguous')
    row = rows[0]
    mount = Path(row['target']).resolve()
    if row.get('uuid', '').lower() != config['volume_uuid'].lower() or not mount.is_mount():
        raise RuntimeError('Backup volume identity verification failed')
    if mount.stat().st_dev == ROOT.stat().st_dev:
        raise RuntimeError('Backup destination must be on a different filesystem')
    folder = Path(config['folder'])
    if folder.is_absolute() or len(folder.parts) != 1 or folder.name in ('.', '..'):
        raise ValueError('Backup folder must be a single dedicated directory')
    target = mount / folder
    if target.is_symlink() or (target.exists() and target.resolve().parent != mount):
        raise RuntimeError('Backup folder must not redirect outside the volume')
    return target


@contextmanager
def pinned_target(config):
    target = mounted_target(config)
    if target is None:
        raise RuntimeError('Expected external volume is not mounted')
    # Hold the actual mounted filesystem open. A hot unplug/detach must fail,
    # never redirect later writes into the underlying system-disk directory.
    fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        current = mounted_target(config)
        if current != target or os.fstat(fd).st_dev != current.parent.stat().st_dev:
            raise RuntimeError('Volume changed while pinning destination')
        yield Path(f'/proc/self/fd/{fd}') / config['folder']
    finally:
        os.close(fd)


def command(config, target, args, cwd=None, log='restic-last-run'):
    env = {k: v for k, v in os.environ.items() if not k.startswith('RESTIC_')}
    env['GOMAXPROCS'] = '2'
    cmd = [str(STATE / 'bin/restic'), '--repo', str(target / 'repository'),
           '--password-file', str(STATE / 'recovery-key.txt'), '--cache-dir', str(STATE / 'restic-cache')]
    if target.parts[:4] != ('/', 'proc', 'self', 'fd'):
        raise RuntimeError('Repository access requires a pinned external filesystem')
    result = subprocess.run(cmd + args, cwd=cwd, env=env, capture_output=True, text=True,
                            pass_fds=(int(target.parts[4]),))
    (STATE / (log + '.stdout')).write_text(result.stdout)
    (STATE / (log + '.stderr')).write_text(result.stderr)
    if result.returncode:
        raise RuntimeError(f'Restic returned {result.returncode}; see private {log} logs')
    return result.stdout


def verify_repository(config, target):
    marker = target / 'context-backup-volume.json'
    if not marker.is_file() or json.loads(marker.read_text()).get('volume_uuid') != config['volume_uuid']:
        raise RuntimeError('Dedicated backup directory identity is missing or mismatched')
    repo = target / 'repository'
    if repo.is_symlink() or (repo.exists() and repo.resolve().parent != target.resolve()):
        raise RuntimeError('Repository path redirects outside the dedicated folder')
    details = json.loads(command(config, target, ['cat', 'config'], log='repository-identity'))
    if not config.get('repository_id') or details['id'] != config['repository_id']:
        raise RuntimeError('Encrypted repository identity mismatch')


def initialize(config):
    with pinned_target(config) as target:
        return initialize_at(config, target)


def initialize_at(config, target):
    # Never adopt or erase a directory that already contained user files.
    target.mkdir(exist_ok=False)
    write_json(target / 'context-backup-volume.json', dict(purpose='context-private-backup',
                                                         volume_uuid=config['volume_uuid'], created_at=now()))
    import secrets
    key = STATE / 'recovery-key.txt'
    with key.open('x') as handle:
        handle.write(secrets.token_urlsafe(48) + '\n')
    key.chmod(0o600)
    command(config, target, ['init', '--repository-version', '2'], log='init')
    details = json.loads(command(config, target, ['cat', 'config'], log='repository-identity'))
    config['repository_id'] = details['id']
    config['initialized_at'] = now()
    write_json(CONFIG, config)
    return dict(status='initialized', volume_uuid=config['volume_uuid'])


def excluded(relative, path):
    return (relative.as_posix() in EXCLUDED_PATHS or path.name in EXCLUDED_DIRS
            or path.name.endswith(('.log', '.lock', '-wal', '-shm', '-journal')))


def remove_staged(path):
    # Called only for generated staging entries, never original sources or backup snapshots.
    if not path.is_relative_to(STAGING):
        raise RuntimeError('Refusing cleanup outside staging')
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def stable_copy(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        destination.unlink()
    if source.is_symlink():
        if destination.exists():
            remove_staged(destination)
        destination.symlink_to(os.readlink(source))
        return
    if not stat.S_ISREG(source.stat().st_mode):
        return
    if destination.exists() and destination.is_dir():
        remove_staged(destination)
    with source.open('rb') as handle:
        is_database = source.suffix in ('.sqlite3', '.sqlite', '.db') and handle.read(16) == b'SQLite format 3\x00'
    if is_database:
        temp = destination.with_suffix(destination.suffix + '.copying')
        if temp.exists():
            temp.unlink()
        with sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=10) as src:
            with sqlite3.connect(temp) as dest:
                src.backup(dest, pages=1024, sleep=0.05)
        temp.replace(destination)
        return
    for attempt in range(3):
        before = source.stat()
        if (destination.exists() and destination.stat().st_size == before.st_size
                and destination.stat().st_mtime_ns == before.st_mtime_ns):
            return
        temp = destination.with_suffix(destination.suffix + '.copying')
        shutil.copy2(source, temp)
        after = source.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) == (after.st_ino, after.st_size, after.st_mtime_ns):
            temp.replace(destination)
            return
        temp.unlink()
    raise RuntimeError('Source kept changing during staging; backup will retry later')


def mirror(source, destination, relative=Path(), protected=frozenset()):
    destination.mkdir(parents=True, exist_ok=True)
    wanted = set()
    for path in source.iterdir():
        rel = relative / path.name
        if excluded(rel, path):
            continue
        wanted.add(path.name)
        dest = destination / path.name
        if rel.as_posix() in protected:
            continue
        if path.is_dir() and not path.is_symlink():
            if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
                remove_staged(dest)
            mirror(path, dest, rel, protected)
        else:
            try:
                stable_copy(path, dest)
            except FileNotFoundError:
                # Ephemeral files may disappear; manifest-linked originals are checked below.
                if dest.exists() or dest.is_symlink():
                    remove_staged(dest)
    for stale in destination.iterdir():
        if stale.name not in wanted:
            remove_staged(stale)


def archive_names(source):
    raw_name = {'chatgpt': 'raw.json', 'codex': 'raw.jsonl', 'opencode': 'raw.jsonl', 'apple_notes': 'raw.md'}[source]
    return ('normalized.json', raw_name, 'transcript.md')


def validate_archive_manifest(workspace):
    manifest = json.loads((workspace / 'contexts/ai_sessions/manifest.json').read_text())
    for entry in manifest.values():
        path = (workspace / entry['normalized']).resolve()
        if not path.is_relative_to(workspace) or not all((path.parent / name).is_file() and not (path.parent / name).is_symlink() for name in archive_names(entry['source'])):
            raise RuntimeError('Staged archive manifest references a missing source')
    return manifest


def stage():
    from tools.chat_context import background as b
    workspace = STAGING / 'workspace'
    protected = {'contexts/ai_sessions/manifest.json', 'contexts/ai_sessions/search.sqlite3'}
    with b.writer_lock(timeout=10):
        for relative in protected:
            path = ROOT / relative
            if path.exists():
                stable_copy(path, workspace / relative)
    mirror(ROOT, workspace, protected=protected)
    manifest = validate_archive_manifest(workspace)
    sources = Path.home() / '.codex'
    for name in ('sessions', 'archived_sessions'):
        path = sources / name
        if path.is_dir():
            mirror(path, STAGING / ('codex_' + name))
    write_json(STAGING / 'snapshot-scope.json', dict(staged_at=now(), archive_sessions=len(manifest),
               scope='Context workspace and local Codex session originals; excluded dependencies, model weights, semantic cache and backup keys/state',
               consistency='Manifest and FTS under archive writer lock; SQLite online backup; other files stable-copy; not a stopped whole-machine image'))
    return len(manifest)


def restore_check(config, target, snapshot_id):
    command(config, target, ['ls', snapshot_id, '--json'], log='snapshot-list')
    # Discover actual stored paths rather than guessing restic relative-path semantics.
    rows = [json.loads(line) for line in (STATE / 'snapshot-list.stdout').read_text().splitlines()]
    wanted = ['/workspace/contexts/ai_sessions/manifest.json',
              '/workspace/contexts/ai_sessions/search.sqlite3',
              '/workspace/contexts/memory/OBSERVATIONS.md']
    manifest = json.loads((STAGING / 'workspace/contexts/ai_sessions/manifest.json').read_text())
    required_sources = {'chatgpt', 'codex'}
    if any(entry['source'] == 'apple_notes' for entry in manifest.values()):
        required_sources.add('apple_notes')
    sampled = set()
    for entry in manifest.values():
        if entry['source'] in required_sources and entry['source'] not in sampled:
            path = Path(entry['normalized'])
            normalized = STAGING / 'workspace' / path
            if not json.loads(normalized.read_text()).get('messages'):
                continue
            wanted.extend('/workspace/' + str(path.parent / name) for name in archive_names(entry['source']))
            sampled.add(entry['source'])
    if sampled != required_sources:
        raise RuntimeError('All registered supported sources must be sampled for restore verification')
    paths = [r['path'] for r in rows if r.get('type') == 'file' and any(r.get('path', '').endswith(x) for x in wanted)]
    if len(paths) != len(wanted):
        raise RuntimeError('Expected archive/FTS/memory restore sample was not present')
    with tempfile.TemporaryDirectory(prefix='restore-', dir=STATE) as temp:
        args = ['restore', snapshot_id, '--target', temp, '--verify']
        for path in paths:
            args += ['--include', path]
        command(config, target, args, log='restore-test')
        checks = []
        for path in paths:
            restored = Path(temp) / path.lstrip('/')
            suffix = path[path.index('/workspace/') + len('/workspace/'):]
            original = STAGING / 'workspace' / suffix
            with restored.open('rb') as a, original.open('rb') as b:
                if hashlib.file_digest(a, 'sha256').digest() != hashlib.file_digest(b, 'sha256').digest():
                    raise RuntimeError('Restored sample hash mismatch')
            if restored.suffix == '.sqlite3':
                with sqlite3.connect(restored) as db:
                    assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            checks.append(suffix)
    return checks


def run(config, force=False, verify=False):
    status_file = STATE / 'status.json'
    previous = json.loads(status_file.read_text()) if status_file.exists() else {}
    target = mounted_target(config)
    if target is None:
        result = dict(previous, status='waiting_for_drive', checked_at=now())
        write_json(status_file, result)
        return result
    if not force and time.time() - previous.get('last_success_epoch', 0) < config.get('interval_hours', 6)*3600:
        result = dict(previous, status='not_due', checked_at=now())
        write_json(status_file, result)
        return result
    with pinned_target(config) as target:
        return run_at(config, target, previous, verify)


def run_at(config, target, previous, verify):
    status_file = STATE / 'status.json'
    report = dict(previous, status='staging', started_at=now())
    report.pop('error', None)
    report.pop('failed_at', None)
    write_json(status_file, report)
    try:
        verify_repository(config, target)
        sessions = stage()
        current = mounted_target(config)
        if current is None or current.parent.stat().st_dev != target.parent.stat().st_dev:
            raise RuntimeError('External volume disappeared before backup')
        report.update(status='backing_up', archive_sessions=sessions)
        write_json(status_file, report)
        output = command(config, target, ['backup', '.', '--tag', 'context-private', '--host', 'minipc', '--json'], cwd=STAGING)
        summaries = [json.loads(line) for line in output.splitlines() if line.strip()]
        summary = next(row for row in reversed(summaries) if row.get('message_type') == 'summary')
        snapshot_id = summary['snapshot_id']
        report['snapshot_id'] = snapshot_id
        if verify:
            command(config, target, ['check', '--read-data'], log='integrity-check')
            report['restore_verified_files'] = restore_check(config, target, snapshot_id)
            report['verified_at'] = now()
            report['last_verified_snapshot_id'] = snapshot_id
            report['last_check_epoch'] = time.time()
        elif time.time() - previous.get('last_check_epoch', 0) > 7*86400:
            command(config, target, ['check'], log='integrity-check')
            report['last_check_epoch'] = time.time()
        report.update(status='completed', last_success_at=now(), last_success_epoch=time.time(),
                      summary=summary, completed_at=now())
        write_json(status_file, report)
        return {k:v for k,v in report.items() if k != 'summary'}
    except Exception as exc:
        report.update(status='failed', error=str(exc), failed_at=now())
        write_json(status_file, report)
        raise


def main():
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['preflight', 'init', 'run', 'status'])
    parser.add_argument('--force', action='store_true')
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    config = json.loads(CONFIG.read_text())
    if args.action == 'status':
        result = json.loads((STATE / 'status.json').read_text()) if (STATE / 'status.json').exists() else {'status':'not_run'}
        print(json.dumps(result, ensure_ascii=False))
        return
    with (STATE / 'backup.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps(dict(status='already_running')))
            return
        if args.action == 'preflight':
            target = mounted_target(config)
            result = dict(status='ready' if target else 'waiting_for_drive', encrypted=True)
            if target:
                result['free_bytes'] = shutil.disk_usage(target.parent).free
        elif args.action == 'init':
            result = initialize(config)
        else:
            result = run(config, args.force, args.verify)
        print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
