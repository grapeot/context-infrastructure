"""Read-only progress facets; media gaps never erase verified text coverage.

User-page coverage proves reading, not completion of image-dependent personal
context judgements. Existing completion receipts and scheduling stay unchanged.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from .context_focus import source_kind, screening_messages
from .history_queue import retry_schedule
from .reading_views import verify_view


def _text_covered(root, relative, document, record, index):
    if not record.get('processing_profile', '').startswith('user-context-on-demand-'):
        return False
    folder = Path(record['folder']) / 'readable' / f'source_{index:02d}'
    try:
        guide = json.loads((folder / 'index.json').read_text())
        filtered = folder / 'user-input.json'
        users = screening_messages(document)
        if json.loads(filtered.read_text()).get('messages') != users:
            return False
        verify_view(filtered, guide)
        covered = record.get('verified_page_coverage', {}).get(relative, {})
        return all(covered.get(Path(page).name) for page in guide['pages'])
    except (OSError, ValueError, KeyError, AssertionError, TypeError):
        return False


def build_progress(root, archive, state, now=None):
    now = now or datetime.now(timezone.utc)
    records = [json.loads(f.read_text()) for f in (state / 'runs').glob('*/receipt.json')]
    completed = sorted((r for r in records if r.get('stage') == 'history' and
                        r.get('status') == 'completed'), key=lambda r: r.get('completed_at', ''))
    done, latest = set(), {}
    for record in completed:
        done.update(record.get('context_reviewed', []) + record.get('agent_reported_reviewed', []))
        for index, (relative, sha) in enumerate(record.get('selected', []), 1):
            latest[relative + ':' + sha] = (record, index)
    retries = retry_schedule(records, now=now)
    from .recovered_evidence import available, fresh_keys, remaining_evidence
    fresh_recovered = fresh_keys(remaining_evidence(available(root, state), records), records)
    active_path = state / 'active.json'
    active = json.loads(active_path.read_text()) if active_path.exists() else {}
    active_keys = {rel+':'+sha for rel,sha in active.get('selected', [])} if active.get('stage') == 'history' else set()
    demand_path = state / 'on-demand-attachments.json'
    on_demand = set(json.loads(demand_path.read_text()).get('keys', [])) if demand_path.exists() else set()
    counts, sessions = {}, []
    manifest = json.loads((archive / 'manifest.json').read_text())
    for entry in manifest.values():
        if entry.get('source') not in ('chatgpt', 'codex', 'apple_notes') or not entry.get('normalized'):
            continue
        relative = entry['normalized']; path = root / relative
        payload = path.read_bytes(); document = json.loads(payload)
        key = relative + ':' + hashlib.sha256(payload).hexdigest()
        counter = counts.setdefault(entry['source'], Counter())
        if source_kind(path, document) != 'conversation':
            counter['excluded_automation'] += 1
            continue
        counter['total'] += 1
        record, index = latest.get(key, ({}, 0))
        partial = next((p for p in record.get('partial', []) if p.get('path') == relative), {})
        reason = partial.get('reason', '')
        detail = reason + ' ' + partial.get('resume_at', '')
        evidence_missing = re.search(r'未补齐.*筛选证据|分页文件|阅读证据|读取证据|native.*evidence', detail, re.I)
        gap = ('evidence' if evidence_missing else 'media' if re.search(r'图|照片|音频|原音|转写|PDF|\.docx?(?=\W|[\u4e00-\u9fff]|$)|文件|文档|附件|媒体|\bimage\b|\bmedia\b|\battachment\b', detail, re.I)
               else 'evidence' if re.search(r'证据|覆盖|分页|page|evidence', detail, re.I)
               else 'other' if partial else 'unassessed')
        complete = key in done
        text_read = complete or bool(record and _text_covered(root, relative, document, record, index))
        facet = ('context_complete' if complete else 'user_text_read_media_pending' if text_read and gap == 'media'
                 else 'user_text_read_context_pending' if text_read else 'text_or_read_evidence_pending')
        counter[facet] += 1
        if text_read: counter['user_text_read_complete'] += 1
        retry = retries.get(key, {})
        demand = key in on_demand and not complete
        parked = demand or (bool(retry.get('awaiting_source_change')) and key not in fresh_recovered and key not in active_keys)
        queue = ('complete' if complete else 'processing' if key in active_keys else
                 'on_demand' if demand else 'deferred' if retry.get('deferred') and key not in fresh_recovered else 'ready')
        counter[queue if queue != 'complete' else 'queue_complete'] += 1
        if not complete and not parked:
            counter['context_work_pending'] += 1
        if parked and not complete:
            counter['awaiting_source_change'] += 1
        dimensions = status_dimensions(complete, text_read, gap, demand)
        sessions.append({'dimensions': dimensions, 'source': entry['source'], 'session_id': document.get('session_id'),
                         'text_scope': 'unknown-role note screening' if entry['source']=='apple_notes' else 'user-role text',
                         'title': document.get('title', entry.get('title')), 'normalized': relative,
                         'context_complete': complete, 'user_text_read_complete': text_read,
                         'facet': facet, 'gap_kind': None if complete else gap,
                         'recovered_evidence_available': key in fresh_recovered,
                         'queue': queue, 'awaiting_source_change': parked and not complete,
                         'reason': reason, 'resume_at': partial.get('resume_at'),
                         'retry_after': retry.get('retry_after'),
                         'receipt': record.get('folder')})
    return {'at': now.isoformat(), 'counts': counts, 'sessions': sessions,
            'policy': 'Read-only current-version facets. Verified user-page coverage is not proof of '
                      'all contextual judgements or media completion. Gap labels classify receipt '
                      'reasons, not attachment inventory. Original receipts and queue are unchanged.'}


def status_dimensions(complete, text_read, gap, on_demand=False):
    """Evidence levels, not a fabricated independent text-extraction receipt."""
    return {
        'archive': 'normalized_present',
        'user_text_reading': 'covered' if text_read else 'pending',
        'extraction': 'receipt_complete' if complete else 'partial_or_pending',
        'attachments': 'on_demand_unverified' if on_demand else
                       'gap_reported' if gap == 'media' and not complete else
                       'inventory_not_verified',
    }


def evaluate_contract(sessions, contract, reflection_pending=True, active=False):
    """Fixed exact-version scope; a missing member cannot silently pass."""
    if contract['criterion'] not in ('user_text_reading', 'context_complete'):
        raise ValueError('Unknown completion criterion')
    by_path = {s['normalized']: s for s in sessions}
    missing, pending = [], []
    for path in contract['normalized_paths']:
        item = by_path.get(path)
        if item is None:
            missing.append(path)
        elif not item['user_text_read_complete' if contract['criterion'] == 'user_text_reading' else 'context_complete']:
            pending.append(path)
    return {'scope_complete': not missing and not pending,
            'ready_to_close': not missing and not pending and not reflection_pending and not active,
            'missing': missing, 'pending': pending,
            'criterion': contract['criterion'],
            'meaning': 'Reading coverage alone does not prove extraction or attachment verification.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='Optional private JSON report path')
    args = parser.parse_args()
    from tools.chat_context import pipeline as p
    report = build_progress(p.ROOT, p.ARCHIVE, p.MEMORY / 'agentic')
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({k: v for k, v in report.items() if k != 'sessions'}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
