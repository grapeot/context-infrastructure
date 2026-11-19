"""Explicit local evidence recovery, versioned separately from immutable chats."""
import hashlib
import json
from pathlib import Path


def available(root, state):
    registry = state / 'recovered-evidence.json'
    if not registry.exists():
        return {}
    result = json.loads(registry.read_text()).get('sources', {})
    for key, item in result.items():
        for file in item['files']:
            path = (root / file['path']).resolve()
            if not path.is_relative_to(root.resolve()):
                raise ValueError('Recovered evidence outside workspace')
            payload = path.read_bytes()
            if hashlib.sha256(payload).hexdigest() != file['sha256']:
                raise ValueError('Recovered evidence fingerprint changed')
            if file.get('kind') == 'image':
                if not (payload.startswith(b'\x89PNG\r\n\x1a\n') or payload.startswith(b'\xff\xd8\xff')):
                    raise ValueError('Recovered image has unsupported or invalid signature')
                if len(payload) > 20 * 1024 * 1024:
                    raise ValueError('Recovered image exceeds native read limit')
            else:
                text = payload.decode('utf-8')
                if len(payload) >= 24000 or any(len(line) > 1900 for line in text.splitlines()):
                    raise ValueError('Recovered text needs lossless pagination before registration')
    return result


def fresh_keys(evidence, records):
    if not evidence: return set()
    seen = set()
    for record in records:
        if record.get('stage') != 'history' or not record.get('session_id'):
            continue
        for key, item in record.get('recovery_scope', {}).get('items', {}).items():
            seen.add((key, item['recovery_id']))
    return {key for key, item in evidence.items() if item['files'] and (key, item['recovery_id']) not in seen}


def unread_files(item, tools, root):
    """Require actual native reads of all registered text, not a completion claim."""
    missing = []
    for file in item['files']:
        path = root / file['path']
        if hashlib.sha256(path.read_bytes()).hexdigest() != file['sha256']:
            raise ValueError('Recovered evidence changed during model run')
        image = file.get('kind') == 'image'
        needed = {1} if image else set(range(1, len(path.read_text().splitlines()) + 1))
        for tool in tools:
            args = tool.get('input', {})
            if tool.get('tool') != 'read' or tool.get('status') != 'completed' or not args.get('filePath'):
                continue
            target = Path(args['filePath'])
            if not target.is_absolute(): target = root / target
            if target.resolve() == path.resolve():
                if image:
                    if not tool.get('image_read_verified'): continue
                    needed.clear()
                    continue
                start = args.get('offset') or 1
                needed.difference_update(range(start, start + (args.get('limit') or 2000)))
        if needed: missing.append(file['path'])
    return missing


def pin_snapshot(folder):
    path = folder / 'recovered-evidence.json'
    if not path.exists(): return None
    payload = path.read_bytes()
    return {'path': str(path), 'sha256': hashlib.sha256(payload).hexdigest(),
            'items': json.loads(payload)}


def verify_snapshot(scope):
    path = Path(scope['path'])
    if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != scope['sha256']:
        raise ValueError('Recovered evidence scope changed during execution')
    return scope['items']


def remaining_evidence(evidence, records, per_source=4):
    """Reuse accepted same-source asset reads; bound each model batch's media."""
    verified = {}
    for record in records:
        if record.get('stage') != 'history' or record.get('status') != 'completed':
            continue
        for key, files in record.get('recovery_verified_files', {}).items():
            verified.setdefault(key, set()).update((f['path'], f['sha256']) for f in files)
    result = {}
    for key, item in evidence.items():
        pending = [f for f in item['files'] if (f['path'], f['sha256']) not in verified.get(key, set())]
        files = pending[:per_source]
        fingerprint = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()[:20]
        result[key] = {**item, 'files': files, 'remaining_file_count': max(0, len(pending) - len(files)),
                       'recovery_id': item['recovery_id'] + ':' + fingerprint}
    return result
