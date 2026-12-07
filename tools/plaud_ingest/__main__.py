"""Download original audio via the official CLI; never transcribe or delete remotely."""
import argparse
import ctypes as c
import ctypes.util
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / 'contexts/memory/plaud'


def now():
    return datetime.now(timezone.utc).isoformat()


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_json(path, value):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.receipt-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        sync_directory(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


class AudioInfo(c.Structure):
    _fields_ = [('frames', c.c_longlong), ('samplerate', c.c_int),
                ('channels', c.c_int), ('format', c.c_int),
                ('sections', c.c_int), ('seekable', c.c_int)]


def verify_audio(path):
    """Decode the whole file locally without exposing or transcribing its contents."""
    name = ctypes.util.find_library('sndfile')
    if not name:
        raise RuntimeError('libsndfile is required for audio validation')
    lib = c.CDLL(name)
    lib.sf_open.argtypes = [c.c_char_p, c.c_int, c.POINTER(AudioInfo)]
    lib.sf_open.restype = c.c_void_p
    lib.sf_readf_float.argtypes = [c.c_void_p, c.POINTER(c.c_float), c.c_longlong]
    lib.sf_readf_float.restype = c.c_longlong
    lib.sf_error.argtypes = [c.c_void_p]
    lib.sf_close.argtypes = [c.c_void_p]
    info = AudioInfo()
    handle = lib.sf_open(os.fsencode(path), 0x10, c.byref(info))
    if not handle:
        raise RuntimeError('Audio cannot be decoded')
    try:
        if not (0 < info.channels <= 32 and info.samplerate > 0):
            raise RuntimeError('Invalid audio properties')
        buffer = (c.c_float * (4096 * info.channels))()
        frames = 0
        while True:
            count = lib.sf_readf_float(handle, buffer, 4096)
            if count <= 0:
                break
            frames += count
        if lib.sf_error(handle) or frames != info.frames or frames <= 0:
            raise RuntimeError('Incomplete audio decode')
        return dict(frames=frames, sample_rate=info.samplerate,
                    channels=info.channels, duration_seconds=frames / info.samplerate,
                    bytes=path.stat().st_size, sha256=sha256(path))
    finally:
        lib.sf_close(handle)


def cli(*args):
    vendor = STATE / 'vendor'
    command = [str(vendor / 'node-v24.23.0-linux-x64/bin/node'),
               str(vendor / 'cli/node_modules/@plaud-ai/cli/dist/index.js'),
               'recordings', *args]
    env = dict(os.environ, PLAUD_TELEMETRY_DISABLED='1', DO_NOT_TRACK='1')
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=180)
    if result.returncode:
        # Do not publish CLI output: it can include signed URLs or account details.
        raise RuntimeError(f'Plaud CLI {args[0]} failed (exit {result.returncode})')
    return json.loads(result.stdout)


def recordings(call):
    cursor = None
    seen_cursors, seen_files = set(), set()
    for _ in range(1000):
        args = ['list', '--json', '--limit', '100']
        if cursor:
            args += ['--cursor', cursor]
        page = call(*args)
        if page.get('schema_version') != '1' or not isinstance(page.get('recordings'), list):
            raise RuntimeError('Unexpected listing schema')
        if page.get('coverage', {}).get('authorization_scope_limited'):
            raise RuntimeError('Recording authorization is incomplete')
        for item in page['recordings']:
            file_id = item['file_id']
            if not isinstance(file_id, str) or not file_id or file_id.startswith('-'):
                raise RuntimeError('Invalid recording ID')
            if file_id not in seen_files:
                seen_files.add(file_id)
                yield file_id
        cursor = page.get('next_cursor')
        if not cursor:
            if page.get('coverage', {}).get('complete') is not True:
                raise RuntimeError('Listing did not confirm complete coverage')
            return
        if not isinstance(cursor, str) or cursor in seen_cursors:
            raise RuntimeError('Invalid or repeated pagination cursor')
        seen_cursors.add(cursor)
    raise RuntimeError('Listing page limit reached')


def archive(file_id, inventory, root, call=cli, verify=verify_audio):
    if inventory.get('metadata', {}).get('file_id') != file_id:
        raise RuntimeError('Inventory recording mismatch')
    audio = [x for x in inventory['contents'] if x.get('content_type') == 'AUDIO']
    if not audio:
        raise RuntimeError('No audio object yet')
    downloaded = skipped = 0
    for item in audio:
        object_id = item['object_id']
        version = item['content_version']
        if not isinstance(object_id, str) or not object_id or object_id.startswith('-') or version is None:
            raise RuntimeError('Invalid audio identity')
        key = hashlib.sha256(json.dumps([file_id, object_id, version]).encode()).hexdigest()
        folder = root / key
        if folder.is_symlink():
            raise RuntimeError('Archive folder must not be a symbolic link')
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        sync_directory(root)
        receipt_path = folder / 'receipt.json'
        target = folder / 'original.audio'
        if target.is_symlink() or receipt_path.is_symlink():
            raise RuntimeError('Archive files must not be symbolic links')
        if receipt_path.exists():
            receipt = json.loads(receipt_path.read_text())
            if target.is_symlink() or not target.is_file() or sha256(target) != receipt['validation']['sha256']:
                raise RuntimeError('Archived audio integrity mismatch; original retained for inspection')
            skipped += 1
            continue
        # Unreceipted files are retained after a crash, never accepted without validation.
        if not target.exists():
            with tempfile.TemporaryDirectory(dir=folder, prefix='.download-') as tmp:
                partial = Path(tmp) / 'audio'
                result = call('get', file_id, '--object-id', object_id, '--output', str(partial))
                if result.get('file_id') != file_id or result.get('object_id') != object_id:
                    raise RuntimeError('Download identity mismatch')
                validation = verify(partial)
                if validation['bytes'] != item['object_size'] or validation['bytes'] != result['bytes']:
                    raise RuntimeError('Download byte count mismatch')
                latest = call('get', file_id, '--json')
                matches = [x for x in latest.get('contents', []) if x.get('object_id') == object_id]
                if (latest.get('metadata', {}).get('file_id') != file_id or len(matches) != 1
                        or matches[0].get('content_version') != version
                        or matches[0].get('object_size') != validation['bytes']):
                    raise RuntimeError('Audio changed during download; retry next run')
                partial.chmod(0o600)
                with partial.open('rb') as stream:
                    os.fsync(stream.fileno())
                # Atomic no-overwrite publication; old versions have different keys.
                os.link(partial, target)
                sync_directory(folder)
        validation = verify(target)
        if validation['bytes'] != item['object_size']:
            raise RuntimeError('Unreceipted audio size mismatch')
        metadata = {k: inventory['metadata'].get(k) for k in
                    ('file_id', 'name', 'created_at_ms', 'start_at_ms', 'duration_ms', 'space')}
        write_json(receipt_path, dict(saved_at=now(), metadata=metadata,
                   object_id=object_id, content_version=version, mime_type=item.get('mime_type'),
                   cloud_content_types=[x.get('content_type') for x in inventory['contents']],
                   validation=validation))
        downloaded += 1
    return downloaded, skipped


def run(state=STATE, call=cli):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / 'sync.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'already_running'}
        result = dict(started_at=now(), downloaded=0, skipped=0, errors=[])
        try:
            for file_id in recordings(call):
                try:
                    inventory = call('get', file_id, '--json')
                    added, skipped = archive(file_id, inventory, state / 'archive', call)
                    result['downloaded'] += added
                    result['skipped'] += skipped
                except Exception as exc:
                    result['errors'].append({'file_id': file_id, 'error_type': type(exc).__name__})
        except Exception as exc:
            result['errors'].append({'stage': 'listing', 'error_type': type(exc).__name__})
        result.update(status='failed' if result['errors'] else 'ok', finished_at=now())
        write_json(state / 'last-run.json', result)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['sync', 'status'])
    args = parser.parse_args()
    os.umask(0o077)
    result = run() if args.action == 'sync' else json.loads((STATE / 'last-run.json').read_text())
    print(json.dumps({k: v for k, v in result.items() if k != 'errors'}))
    raise SystemExit(1 if result.get('status') == 'failed' else 0)


if __name__ == '__main__':
    main()
