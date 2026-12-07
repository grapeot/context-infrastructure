"""Durable local ingestion and bounded observation queue; no browser credentials."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from . import pipeline as p

STATE = p.MEMORY / 'background'
VENDOR = p.ROOT / 'tools/chat_context/vendor/ai_session_export'


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def writer_lock(timeout=0):
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / 'writer.lock').open('a') as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.1, remaining))
        yield


def state_read(name, default):
    path = STATE / name
    return p.read(path) if path.exists() else default


def codex_exclusion_ids():
    ids = state_read('codex-exclusions.json', {}).get('session_ids', [])
    if not isinstance(ids, list) or any(
        not isinstance(sid, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', sid)
        for sid in ids
    ):
        raise ValueError('Invalid Codex session exclusion list')
    return set(ids)


def partition_codex_files(files, excluded_ids):
    included, excluded = [], []
    for file in files:
        target = excluded if file.stem[-36:] in excluded_ids else included
        target.append(file)
    return included, excluded


def export_codex_files(output, roots, files, exclusions_configured):
    command = [sys.executable, str(VENDOR / 'export_sessions.py'), '--source', 'codex',
               '--base-dir', str(output), '--state-file', str(output / 'export_state.json')]
    if not exclusions_configured:
        for root in roots:
            command += ['--codex-dir', str(root)]
        return subprocess.run(command, cwd=VENDOR, capture_output=True, timeout=900)
    # Give the upstream exporter only approved paths, without changing its code
    # or copying the private source files.
    with tempfile.TemporaryDirectory(dir=STATE, prefix='codex-export-') as scratch:
        for index, file in enumerate(files):
            slot = Path(scratch) / str(index)
            slot.mkdir()
            (slot / file.name).symlink_to(file.absolute())
        return subprocess.run(command + ['--codex-dir', scratch], cwd=VENDOR,
                              capture_output=True, timeout=900)


def sync_codex(roots=None):
    roots = roots or [Path.home() / '.codex/sessions', Path.home() / '.codex/archived_sessions']
    missing = [str(r) for r in roots if not r.is_dir()]
    files = sorted({f for root in roots if root.is_dir() for f in root.rglob('rollout-*.jsonl')},
                   key=lambda f: (f.stat().st_mtime_ns, str(f)))
    if not files:
        raise ValueError('No Codex rollout sources found')
    excluded_ids = codex_exclusion_ids()
    files, excluded = partition_codex_files(files, excluded_ids)
    checkpoint = state_read('codex.json', {'files': {}})
    errors = []
    saved = []
    unchanged = 0
    raw_only = 0
    # Run the repo's existing exporter alongside immutable source snapshots.
    output = p.ARCHIVE / 'upstream'
    output.mkdir(parents=True, exist_ok=True)
    completed = export_codex_files(output, roots, files, bool(excluded_ids))
    p.write(STATE / 'exporter-last.log', completed.stdout + completed.stderr)
    if completed.returncode:
        errors.append({'stage': 'upstream_exporter', 'exit_code': completed.returncode})
    for file in files:
        stat = file.stat()
        signature = [stat.st_mtime_ns, stat.st_size]
        previous = checkpoint['files'].get(str(file), {})
        if previous.get('signature') == signature and (p.ROOT / previous['normalized']).is_file():
            unchanged += 1
            continue
        try:
            record, raw = p.codex(file)
            entry = p.archive_records({record['session_id']: (record, raw)})[0]
            if not record['messages']: raw_only += 1
            checkpoint['files'][str(file)] = dict(signature=signature, normalized=entry['normalized'],
                                                 session_id=record['session_id'], version=entry['version'])
            saved.append(entry)
        except (ValueError, OSError, KeyError) as exc:
            errors.append({'file': str(file), 'error': str(exc), 'type': type(exc).__name__})
    checkpoint.update(last_run=now(), scanned=len(files), excluded=len(excluded),
                      changed=len(saved), unchanged=unchanged, raw_only=raw_only,
                      errors=errors, absent_roots=missing)
    p.write(STATE / 'codex.json', p.encode(checkpoint))
    report = {k: v for k, v in checkpoint.items() if k != 'files'}
    report['status'] = 'partial' if errors else 'ok'
    p.write(STATE / 'codex-last-run.json', p.encode(report))
    return report


def discover(catalog):
    """Merge observed app/browser metadata. Never claims a complete account list."""
    db = state_read('chatgpt.json', {'sessions': {}, 'discovery_complete': False})
    for c in catalog:
        if c.get('kind', 'chatgpt') != 'chatgpt':
            continue
        sid = c['id']
        url = c.get('url') or 'https://chatgpt.com/c/' + sid
        item = db['sessions'].setdefault(sid, {'status': 'pending', 'attempts': 0})
        previous = item.get('updatedAt')
        incoming = c.get('updatedAt')
        # UI lists may omit timestamps or lag behind an account export.
        # Neither is evidence that captured content changed.
        changed = incoming is not None and (previous is None or incoming > previous)
        item.update(id=sid, title=c.get('title', item.get('title', 'Untitled')), url=url)
        if changed:
            item['updatedAt'] = incoming
        if changed:
            item.pop('retry_after', None)
            if item['status'] == 'captured':
                item['status'] = 'pending'
    db['last_discovery'] = now()
    p.write(STATE / 'chatgpt.json', p.encode(db))
    return {'known': len(db['sessions']), 'discovery_complete': db['discovery_complete']}


def chatgpt_next(limit, force=False):
    db = state_read('chatgpt.json', {'sessions': {}, 'discovery_complete': False})
    pending = [x for x in db['sessions'].values() if x['status'] != 'captured']
    pending.sort(key=lambda x: (x.get('attempts', 0), -(x.get('updatedAt') or 0)))
    ready=[x for x in pending if force or not x.get('retry_after') or x['retry_after'] <= now()]
    return {'discovery_complete': db['discovery_complete'], 'known': len(db['sessions']),
            'pending': len(pending), 'deferred':len(pending)-len(ready), 'sessions': ready[:limit]}


def chatgpt_batch(run_id):
    """Freeze eligible IDs per wakeup. Selection never acknowledges delivery."""
    queue = chatgpt_next(None)
    ready = {item['id']: item for item in queue['sessions']}
    path = STATE / 'chatgpt-batch.json'
    scan = state_read(path.name, {})
    if scan.get('run_id') != run_id:
        follow = state_read('discovery-progress.json', {}).get('pending_chatgpt_followup', {})
        # Finish untouched work from an interrupted wakeup before revisiting gaps.
        previous = [sid for sid in scan.get('ids', []) if sid in ready and
                    ready[sid].get('last_collection_run') != scan.get('run_id')]
        priority = follow.get('sessions', {}) if not follow.get('notified_complete') else {}
        ids = list(dict.fromkeys(sid for sid in [*previous, *priority, *ready] if sid in ready))
        scan = dict(run_id=run_id, ids=ids)
        p.write(path, p.encode(scan))
    remaining = [ready[sid] for sid in scan['ids'] if sid in ready
                 and ready[sid].get('last_collection_run') != run_id]
    return dict(run_id=run_id, scope_size=len(scan['ids']), remaining=len(remaining),
                sessions=remaining[:5], deferred=queue['deferred'])


def collection_event(sid, item, event, **details):
    """Append evidence before changing current state; retain legacy failure fields."""
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / 'collection-events.jsonl').open('a') as handle:
        handle.write(json.dumps(dict(at=now(), session_id=sid, event=event,
                                     previous=dict(item), **details), ensure_ascii=False) + '\n')


def clear_collection_failure(item, new_capture=False):
    item['consecutive_failures'] = 0
    item.pop('retry_after', None)
    if new_capture:
        item.pop('content_gap_reason', None)
        item.pop('reason', None)
    elif item.get('content_gap_reason'):
        item['reason'] = item['content_gap_reason']
    elif item.get('status') != 'partial':
        item.pop('reason', None)


def observe_browser(sid, state, run_id, evidence, tab=None):
    """Record actual UI evidence; readable is not an archive completion claim."""
    if state not in ('waiting', 'readable', 'blocked', 'needs_login') or not run_id or not evidence:
        raise ValueError('Browser observation requires state, run ID and evidence')
    db = state_read('chatgpt.json', {'sessions': {}})
    item = db['sessions'][sid]
    previous = item.get('browser', {})
    stamp = now()
    started = previous.get('waiting_since') if previous.get('run_id') == run_id else None
    if state == 'blocked':
        if not started or (datetime.fromisoformat(stamp) - datetime.fromisoformat(started)).total_seconds() < 180:
            raise ValueError('Verification is not blocked before 180 seconds of observation')
    collection_event(sid, item, 'browser', state=state, run_id=run_id, evidence=evidence)
    browser = dict(state=state, observed_at=stamp, run_id=run_id, evidence=evidence,
                   tab=tab or previous.get('tab'))
    if state in ('waiting', 'blocked'):
        browser['waiting_since'] = started or stamp
    item['browser'] = browser
    if state == 'readable':
        clear_collection_failure(item)
        if item.get('status') in ('failed', 'needs_login', 'waiting_verification'):
            item['status'] = 'partial' if item.get('version') or item.get('content_gap_reason') else 'pending'
    elif state == 'waiting':
        # Preserve actual archive status; browser waiting is a separate dimension.
        pass
    else:
        apply_collection_failure(item, 'needs_login' if state == 'needs_login' else 'failed',
                                 evidence, run_id)
    p.write(STATE / 'chatgpt.json', p.encode(db))
    return item


def apply_collection_failure(item, status, reason, run_id=None):
    if item.get('status') == 'partial' and item.get('reason'):
        item.setdefault('content_gap_reason', item['reason'])
    item.update(status=status, reason=reason)
    if run_id and item.get('last_failure_run') == run_id:
        # Recovery followed by another block in this run reuses its one retry window.
        item['consecutive_failures'] = max(1, item.get('consecutive_failures', 0))
        item['retry_after'] = item['last_failure_retry_after']
        return
    item.update(last_attempt=now(), attempts=item.get('attempts', 0) + 1,
                consecutive_failures=item.get('consecutive_failures', 0) + 1)
    if run_id:
        item['last_failure_run'] = run_id
    delay = min(24, 2 ** min(item['consecutive_failures'] - 1, 5))
    item['retry_after'] = (datetime.now(timezone.utc) + timedelta(hours=delay)).isoformat()
    if run_id:
        item['last_failure_retry_after'] = item['retry_after']


def ingest_capture(path, source_text_only=False):
    data = p.read(path)
    record = p.live_capture(data)
    entry = p.archive_records({record['session_id']: (record, p.encode(data).encode())})[0]
    db = state_read('chatgpt.json', {'sessions': {}, 'discovery_complete': False})
    item = db['sessions'].setdefault(record['session_id'], {})
    collection_event(record['session_id'], item, 'ingest', version=entry['version'])
    clear_collection_failure(item, new_capture=True)
    if record['messages']:
        item['browser'] = dict(item.get('browser', {}), state='readable', observed_at=now(),
                               evidence='Validated browser capture archived: ' + entry['version'])
        item['browser'].pop('waiting_since', None)
    item.update(id=record['session_id'], title=record['title'], url=record['source_url'],
                status='captured' if not source_text_only else 'partial', captured_at=now(),
                coverage=record['coverage'], version=entry['version'], attempts=item.get('attempts', 0) + 1)
    p.write(STATE / 'chatgpt.json', p.encode(db))
    return entry


def import_chatgpt_export(path):
    """Validate a complete supplied export before archiving; caller owns writer lock."""
    found = {}
    metadata = {}
    for raw in p.chatgpt_records(path):
        doc = p.chatgpt(raw)
        sid = doc['session_id']
        found[sid] = (doc, p.encode(raw).encode())
        metadata[sid] = raw.get('update_time') or raw.get('create_time') or 0
    if not found:
        raise ValueError('Empty ChatGPT export')
    entries = p.archive_records(found)
    db = state_read('chatgpt.json', {'sessions': {}, 'discovery_complete': False})
    newer = 0
    for entry in entries:
        sid = entry['session_id']
        item = db['sessions'].setdefault(sid, {'attempts': 0})
        needs_refresh = (item.get('updatedAt') or 0) > metadata[sid] + 1
        newer += needs_refresh
        item.update(id=sid, title=entry['title'], url='https://chatgpt.com/c/' + sid,
                    status='pending' if needs_refresh else 'captured',
                    captured_at=now(), capture_method='account_export', version=entry['version'],
                    updatedAt=max(item.get('updatedAt') or 0, metadata[sid]),
                    coverage=found[sid][0]['coverage'], export_input=str(Path(path).resolve()))
        item.pop('reason', None)
        if needs_refresh:
            item['reason'] = 'Newer activity discovered after the supplied export snapshot'
    report = {'at': now(), 'input': str(Path(path).resolve()), 'sessions': len(entries),
              'newer_activity_pending': newer, 'account_discovery_complete': False,
              'scope': 'All conversation records in supplied export; current branch text normalized; '
                       'all branch metadata preserved; binary files remain at original export path'}
    p.write(STATE / 'chatgpt.json', p.encode(db))
    p.write(STATE / 'export-import-last-run.json', p.encode(report))
    return report


def mark_chatgpt(sid, status, reason, run_id=None):
    if status not in ('needs_login', 'partial', 'failed'):
        raise ValueError('Invalid collection status')
    db = state_read('chatgpt.json', {'sessions': {}, 'discovery_complete': False})
    if sid not in db['sessions']:
        raise ValueError('Unknown conversation ID')
    item = db['sessions'][sid]
    collection_event(sid, item, 'mark', status=status, reason=reason, run_id=run_id)
    if status == 'partial':
        # A content gap is not evidence of a browser/network failure.
        item.update(status=status, reason=reason, content_gap_reason=reason)
    else:
        apply_collection_failure(item, status, reason, run_id)
    if run_id:
        item['last_collection_run'] = run_id
    p.write(STATE / 'chatgpt.json', p.encode(db))
    return item


def prepare_next(limit, max_messages):
    manifest = p.read(p.ARCHIVE / 'manifest.json') if (p.ARCHIVE / 'manifest.json').exists() else {}
    # Explicit processing holds prevent a scheduled worker from retrying a
    # model transfer that requires additional authorization. Raw stays archived.
    holds = state_read('model-processing-holds.json', {}).get('entries', {})
    held = 0
    finished = set()
    covered = {}
    for file in (p.MEMORY / 'batches').glob('*/receipt.json'):
        batch = p.read(file.with_name('batch.json'))
        finished.update((x['source'], x['session_id'], x['version']) for x in batch['sessions'])
        for entry in batch['sessions']:
            key = (entry['source'], entry['session_id'])
            doc = p.read(p.ROOT / entry['normalized'])
            covered.setdefault(key, set()).update(segment_key(m) for m in doc['messages'])
    pending = []
    for e in manifest.values():
        if holds.get(e['source'] + ':' + e['session_id']) == e['version']:
            held += 1
            continue
        if (e['source'], e['session_id'], e['version']) in finished:
            continue
        c = p.read(p.ROOT / e['normalized'])
        if not c['messages']:
            continue
        if e['source'] == 'codex':
            raw = (p.ROOT / e['normalized']).with_name('raw.jsonl')
            with raw.open() as handle:
                first = json.loads(next(handle))
            origin = first.get('payload', {}).get('source', {})
            if isinstance(origin, dict) and 'subagent' in origin:
                continue  # Preserve raw, but delegated prompts are not human preferences.
        pending.extend(chunks(e, max_messages, covered=covered.get((e['source'], e['session_id']), set())))
    pending = [e for e in pending if (e['source'], e['session_id'], e['version']) not in finished]
    retries = state_read('observation-retries.json', {})
    ready = [e for e in pending if retries.get(p.digest([e])[:24], {}).get('retry_after', 0) <= time.time()]
    selected = []
    for e in ready:
        if len(selected) < limit:
            selected.append(e)
    # One source session per batch to keep message evidence namespaces unambiguous.
    selected = selected[:1]
    result = {'pending_chunks': len(pending), 'ready_chunks': len(ready),
              'deferred_chunks': len(pending) - len(ready), 'held_sessions': held,
              'batch': p.prepare_entries(selected) if selected else None}
    p.write(STATE / 'observation-queue.json', p.encode(result))
    return result


def segment_key(message):
    return p.digest({'id': message['id'], 'text': message['text']})


def chunks(entry, max_messages, max_chars=48000, covered=None):
    """Bound reading cost without skipping large conversations or single long messages."""
    c = p.read(p.ROOT / entry['normalized'])
    covered = covered or set()
    if not covered and len(c['messages']) <= max_messages and sum(len(m['text']) for m in c['messages']) <= max_chars:
        return [entry]
    groups = []
    current = []
    length = 0
    for m in c['messages']:
        if segment_key(m) in covered:
            continue
        for start in range(0, max(1, len(m['text'])), max_chars):
            part = dict(m, text=m['text'][start:start + max_chars])
            if segment_key(part) in covered:
                continue
            if current and (len(current) >= max_messages or length + len(part['text']) > max_chars):
                groups.append(current); current = []; length = 0
            current.append(part); length += len(part['text'])
    if current: groups.append(current)
    result = []
    for i, messages in enumerate(groups):
        version = p.digest({'parent': entry['version'], 'chunk': i, 'messages': messages})
        folder = (p.ROOT / entry['normalized']).parent / 'chunks' / version
        doc = dict(c, messages=messages, parent_normalized=entry['normalized'],
                   excerpt={'index': i, 'count': len(groups)}, version=version)
        if not (folder / 'normalized.json').exists():
            p.write(folder / 'normalized.json', p.encode(doc))
            p.write(folder / 'transcript.md', p.transcript(doc))
        result.append(dict(entry, version=version, normalized=str((folder / 'normalized.json').relative_to(p.ROOT))))
    return result


def status():
    return dict(codex=state_read('codex-last-run.json', {'status': 'not_run'}),
                chatgpt=chatgpt_next(0), observations=state_read('observation-queue.json', {}),
                observer=state_read('observer-status.json', {'status': 'not_run'}),
                reflector=state_read('reflect-status.json', {'status': 'not_run'}),
                installation=state_read('install.json', {}))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('sync-codex')
    p1 = sub.add_parser('discover-chatgpt'); p1.add_argument('--input', required=True)
    p1 = sub.add_parser('next-chatgpt'); p1.add_argument('--limit', type=int, default=5); p1.add_argument('--force', action='store_true', help='Inspect deferred items after explicit user recovery or a targeted manual recheck')
    p1 = sub.add_parser('batch-chatgpt'); p1.add_argument('--run-id', required=True)
    p1 = sub.add_parser('ingest-chatgpt'); p1.add_argument('--input', required=True)
    p1.add_argument('--partial', action='store_true')
    p1 = sub.add_parser('import-chatgpt-export'); p1.add_argument('--input', required=True)
    p1 = sub.add_parser('mark-chatgpt'); p1.add_argument('--id', required=True)
    p1.add_argument('--status', required=True); p1.add_argument('--reason', required=True)
    p1.add_argument('--run-id')
    p1 = sub.add_parser('observe-browser'); p1.add_argument('--id', required=True)
    p1.add_argument('--state', required=True, choices=['waiting', 'readable', 'blocked', 'needs_login'])
    p1.add_argument('--run-id', required=True); p1.add_argument('--evidence', required=True)
    p1.add_argument('--tab', help='Retained browser and tab identity, no credentials')
    p1 = sub.add_parser('prepare-observer'); p1.add_argument('--limit', type=int, default=2)
    p1.add_argument('--max-messages', type=int, default=120)
    sub.add_parser('status')
    args = parser.parse_args()
    try:
        with writer_lock():
            if args.action == 'sync-codex': result = sync_codex()
            elif args.action == 'discover-chatgpt': result = discover(p.read(args.input))
            elif args.action == 'next-chatgpt': result = chatgpt_next(args.limit, args.force)
            elif args.action == 'batch-chatgpt': result = chatgpt_batch(args.run_id)
            elif args.action == 'ingest-chatgpt': result = ingest_capture(args.input, args.partial)
            elif args.action == 'import-chatgpt-export': result = import_chatgpt_export(args.input)
            elif args.action == 'mark-chatgpt': result = mark_chatgpt(args.id, args.status, args.reason, args.run_id)
            elif args.action == 'observe-browser': result = observe_browser(args.id, args.state, args.run_id, args.evidence, args.tab)
            elif args.action == 'prepare-observer': result = prepare_next(args.limit, args.max_messages)
            else: result = status()
        print(p.encode(result), end='')
        if args.action == 'sync-codex' and result['status'] != 'ok': sys.exit(2)
    except BlockingIOError:
        parser.exit(3, 'Another ingestion writer holds the lock; retry next run.\n')
    except (ValueError, KeyError, OSError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, '%s: %s\n' % (type(exc).__name__, exc))


if __name__ == '__main__':
    main()
