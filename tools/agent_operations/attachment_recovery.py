"""Match pending media to exact export IDs; restore private bytes, never guess.

No network, OCR, model calls, source edits, or completion checkpoint changes.
"""
import argparse
import base64
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile

FILE_ID = re.compile(r'file_[A-Za-z0-9]+|file-(?!service\b)[A-Za-z0-9]+')


def references(raw, normalized, detail):
    mapping = raw.get('mapping', {})
    active = {m['id'] for m in normalized.get('messages', [])}
    active.update(re.findall(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', detail))
    node = raw.get('current_node'); visited = set()
    while node in mapping and node not in visited:
        visited.add(node); active.add(node); node = mapping[node].get('parent')
    found = {}

    def add(identifier, message_id, metadata=None):
        if not isinstance(identifier, str): return
        match = FILE_ID.fullmatch(identifier)
        if not match: return
        row = found.setdefault(identifier, {'id': identifier, 'messages': [], 'expected_sizes': [], 'names': []})
        if message_id not in row['messages']: row['messages'].append(message_id)
        meta = metadata or {}
        for key in ('size', 'size_bytes'):
            if isinstance(meta.get(key), int) and meta[key] not in row['expected_sizes']:
                row['expected_sizes'].append(meta[key])
        if meta.get('name') and meta['name'] not in row['names']: row['names'].append(meta['name'])

    def walk(value, mid):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in ('asset_pointer', 'audio_asset_pointer', 'image_asset_pointer', 'video_container_asset_pointer') and isinstance(item, str):
                    for identifier in FILE_ID.findall(item): add(identifier, mid, value)
                walk(item, mid)
        elif isinstance(value, list):
            for item in value: walk(item, mid)

    for mid in sorted(active):
        message = (mapping.get(mid) or {}).get('message') or {}
        walk(message.get('content', {}), mid)
        for attachment in message.get('metadata', {}).get('attachments', []):
            if isinstance(attachment, dict): add(attachment.get('id'), mid, attachment)
    return sorted(found.values(), key=lambda r: r['id'])


def mime_type(path):
    return subprocess.run(['file', '-b', '--mime-type', str(path)], check=True,
                          capture_output=True, text=True).stdout.strip()


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)


def copy_exact(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha256(source.read_bytes()).hexdigest()
    if target.exists():
        if hashlib.sha256(target.read_bytes()).hexdigest() != sha:
            raise ValueError('Existing recovery copy differs; refusing overwrite')
    else:
        shutil.copyfile(source, target)
    if hashlib.sha256(target.read_bytes()).hexdigest() != sha:
        raise ValueError('Recovery copy fingerprint mismatch')
    return sha


def text_pages(text, destination, root, original, original_sha, method):
    from .reading_views import create_view, verify_view
    document = destination / 'extracted.json'
    payload = {'coverage': method, 'original': original, 'original_sha256': original_sha,
               'messages': [{'id': 'attachment-text', 'role': 'attachment', 'text': text}]}
    index = destination / 'pages/index.json'
    if document.exists() and index.exists():
        if json.loads(document.read_text()) != payload:
            raise ValueError('Existing extracted evidence differs; refusing overwrite')
        view = json.loads(index.read_text())
    else:
        write_json(document, payload)
        view = create_view(document, destination / 'pages', layout='wide-v1')
    verify_view(document, view)
    return [{'path': str(Path(page).relative_to(root)), 'sha256': hashlib.sha256(Path(page).read_bytes()).hexdigest(),
             'kind': 'text', 'original': original, 'original_sha256': original_sha,
             'derivation': method} for page in view['pages']]


def docx_text(path):
    ns = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    out = []
    with zipfile.ZipFile(path) as archive:
        names = sorted(n for n in archive.namelist() if re.fullmatch(
            r'word/(?:document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml', n))
        for name in names:
            info = archive.getinfo(name)
            if info.file_size > 20 * 1024 * 1024: raise ValueError('DOCX XML exceeds recovery limit')
            out.append('\n[XML part: ' + name + ']\n')
            for element in ET.fromstring(archive.read(name)).iter():
                if element.tag == ns + 't': out.append(element.text or '')
                elif element.tag in (ns + 'tab',): out.append('\t')
                elif element.tag in (ns + 'br', ns + 'p'): out.append('\n')
    return ''.join(out)


def restore_asset(asset, source, destination, root):
    mime = mime_type(source)
    extensions = {'image/png': '.png', 'image/jpeg': '.jpg', 'audio/x-wav': '.wav',
                  'audio/wav': '.wav', 'application/pdf': '.pdf',
                  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': '.docx',
                  'text/plain': '.txt', 'text/csv': '.csv', 'text/html': '.html'}
    target = destination / (asset['id'] + extensions.get(mime, '.bin'))
    sha = copy_exact(source, target)
    result = {**asset, 'mime': mime, 'bytes': target.stat().st_size, 'sha256': sha,
              'path': str(target.relative_to(root)), 'original': str(source.relative_to(root))}
    if asset['expected_sizes'] and result['bytes'] not in asset['expected_sizes']:
        return {**result, 'status': 'size_mismatch_needs_review', 'files': []}
    original = str(target.relative_to(root)); files = []
    if mime.startswith('audio/') and asset.get('existing_transcriptions'):
        transcript = '\n'.join(json.dumps(x, ensure_ascii=False) for x in asset['existing_transcriptions'])
        files = text_pages(transcript, destination / (asset['id']+'-transcript'), root, original, sha,
                           'Existing raw user-direction audio_transcription only. Original audio restored; no new ASR or claim of acoustic verification.')
    elif mime in ('image/png', 'image/jpeg'):
        files = [{'path': original, 'sha256': sha, 'kind': 'image',
                  'original': result['original'], 'message_ids': asset['messages'], 'asset_id': asset['id']}]
    elif mime == 'application/vnd.openxmlformats-officedocument.wordprocessingml.document':
        files = text_pages(docx_text(target), destination / (asset['id'] + '-text'), root, original, sha,
                           'Local XML text extraction: body, tables, headers, footers, footnotes, endnotes and comments. Original DOCX retained; no claim of layout fidelity.')
    elif mime.startswith('text/'):
        payload = target.read_bytes()
        encoding = 'utf-16' if payload.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
        files = text_pages(payload.decode(encoding), destination / (asset['id'] + '-text'), root, original, sha,
                           'Local decoded source text; original bytes retained. HTML is inert source, not executed.')
    elif mime == 'application/pdf':
        rendered = destination / (asset['id'] + '-pdf'); rendered.mkdir(exist_ok=True)
        if not list(rendered.glob('page-*.png')):
            subprocess.run(['pdftoppm', '-r', '100', '-png', str(target), str(rendered/'page')],
                           check=True, capture_output=True, timeout=120)
        files = [{'path': str(p.relative_to(root)), 'sha256': hashlib.sha256(p.read_bytes()).hexdigest(),
                  'kind': 'image', 'original': original, 'original_sha256': sha,
                  'derivation': 'Local Poppler PDF rendering, 100dpi; original retained'}
                 for p in sorted(rendered.glob('page-*.png'))]
    if not files:
        return {**result, 'status': 'restored_needs_transcription' if mime.startswith('audio/') else 'restored_unsupported_or_empty', 'files': []}
    return {**result, 'status': 'restored_readable', 'files': files}


def recover(root, export, state, progress, apply=False):
    export = export.resolve(); root = root.resolve(); state = state.resolve()
    if not export.is_relative_to(root): raise ValueError('Export must be inside private workspace')
    export_names = json.loads((export/'conversation_asset_file_names.json').read_text())
    report = {'at': datetime.now(timezone.utc).isoformat(), 'scope': 'Current pending media gaps only; exact IDs and structured source metadata, not filename guesses.', 'sessions': []}
    registry_path = state/'recovered-evidence.json'
    registry = json.loads(registry_path.read_text()) if registry_path.exists() else {'sources': {}}
    for session in progress['sessions']:
        if session['context_complete'] or session['gap_kind'] != 'media': continue
        normalized = root/session['normalized']; document = json.loads(normalized.read_text())
        row = {**session, 'assets': [], 'unresolved': []}
        destination = state/'recovered'/(session['source']+'-'+document['session_id'])
        if session['source'] == 'chatgpt':
            raw = json.loads(normalized.with_name('raw.json').read_text())
            refs = references(raw, document, session['reason']+' '+(session['resume_at'] or ''))
            for asset in refs:
                source = export/(asset['id']+'.dat')
                asset['export_name'] = export_names.get(source.name)
                transcripts = []
                for mid in asset['messages']:
                    message = (raw.get('mapping', {}).get(mid) or {}).get('message') or {}
                    if message.get('author', {}).get('role') != 'user': continue
                    parts = message.get('content', {}).get('parts', [])
                    audio_ids = set()
                    for part in parts:
                        if not isinstance(part, dict): continue
                        pointer = part.get('audio_asset_pointer')
                        if isinstance(pointer, dict): audio_ids.update(FILE_ID.findall(pointer.get('asset_pointer', '')))
                        if part.get('content_type') == 'audio_asset_pointer': audio_ids.update(FILE_ID.findall(part.get('asset_pointer', '')))
                    if audio_ids != {asset['id']}: continue
                    for part in parts:
                        if (isinstance(part, dict) and part.get('content_type') == 'audio_transcription' and
                                part.get('direction') == 'in' and isinstance(part.get('text'), str) and part['text'].strip()):
                            transcripts.append({'message_id': mid, 'role': 'user', 'text': part['text']})
                if transcripts: asset['existing_transcriptions'] = transcripts
                if not source.is_file():
                    row['unresolved'].append({**asset, 'status': 'not_in_export_by_exact_id'}); continue
                if apply:
                    try:
                        result = restore_asset(asset, source, destination, root)
                    except (UnicodeDecodeError, zipfile.BadZipFile, ET.ParseError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                        result = {**asset, 'status': 'restored_extraction_failed', 'files': [],
                                  'error_type': type(error).__name__, 'original': str(source.relative_to(root))}
                    row['assets'].append(result)
                else:
                    row['assets'].append({**asset, 'status': 'found_exact_id', 'bytes': source.stat().st_size,
                                          'mime': mime_type(source)})
            if not refs: row['unresolved'].append({'status': 'no_structured_asset_reference_in_source'})
        elif session['source'] == 'codex':
            targets = set(re.findall(r'msg_[a-f0-9-]+', session['resume_at'] or ''))
            for number, line in enumerate(normalized.with_name('raw.jsonl').read_text().splitlines(), 1):
                record = json.loads(line); message = record.get('payload', {})
                if message.get('type') != 'message' or message.get('id') not in targets: continue
                for index, part in enumerate(message.get('content', [])):
                    if not isinstance(part, dict): continue
                    url = part.get('image_url', '')
                    if part.get('type') != 'input_image' or not url.startswith('data:image/'): continue
                    header, encoded = url.split(',', 1)
                    if header not in ('data:image/png;base64', 'data:image/jpeg;base64'): continue
                    payload = base64.b64decode(encoded, validate=True)
                    identifier = message['id']+'-'+str(index)
                    asset = {'id': identifier, 'messages': [message['id']], 'expected_sizes': [], 'names': []}
                    if apply:
                        destination.mkdir(parents=True, exist_ok=True)
                        original = destination/(identifier+'.embedded')
                        if original.exists() and original.read_bytes()!=payload: raise ValueError('Embedded recovery changed')
                        if not original.exists(): original.write_bytes(payload)
                        result = restore_asset(asset, original, destination, root)
                        result['derivation'] = 'Exact base64 decode of raw user input_image; not generated or reconstructed'
                        row['assets'].append(result)
                    else: row['assets'].append({**asset, 'status': 'found_embedded_image', 'bytes': len(payload)})
            if not row['assets']: row['unresolved'].append({'status': 'no_embedded_image_for_required_message'})
        row['unresolved'].extend({k: asset[k] for k in ('id', 'messages', 'status', 'path', 'mime', 'bytes', 'expected_sizes', 'names', 'export_name') if k in asset}
                                 for asset in row['assets'] if asset['status'] != 'restored_readable')
        row['readable_files'] = [f for asset in row['assets'] for f in asset.get('files', [])]
        if apply and row['readable_files']:
            # Recheck current source bytes; registry is exact-version scoped.
            key = session['normalized']+':'+hashlib.sha256(normalized.read_bytes()).hexdigest()
            identity = hashlib.sha256(json.dumps(row['readable_files'], sort_keys=True).encode()).hexdigest()[:24]
            registry['sources'][key] = {'recovery_id': 'attachment-audit-'+identity,
                'files': row['readable_files'], 'unresolved': row['unresolved'],
                'coverage': 'Only recovered identifiable assets. Does not prove every original generated image or missing audio is present; inspect old partial against message IDs.'}
        report['sessions'].append(row)
    report['counts'] = {'sessions': len(report['sessions']),
        'sessions_with_local_assets': sum(bool(r['assets']) for r in report['sessions']),
        'sessions_with_readable_recovery': sum(bool(r['readable_files']) for r in report['sessions']),
        'sessions_with_unresolved_references': sum(bool(r['unresolved']) for r in report['sessions']),
        'asset_statuses': dict(Counter(a['status'] for r in report['sessions'] for a in r['assets'])),
        'unresolved_reference_count': sum(len(r['unresolved']) for r in report['sessions'])}
    if apply:
        write_json(registry_path, registry)
        write_json(state/'attachment-recovery-audit.json', report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--export', required=True, type=Path)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    from tools.chat_context import pipeline as p
    from .progress import build_progress
    state = p.MEMORY/'agentic'
    report = recover(p.ROOT, args.export, state, build_progress(p.ROOT,p.ARCHIVE,state), args.apply)
    print(json.dumps(report['counts'], ensure_ascii=False, indent=2))


if __name__ == '__main__': main()
