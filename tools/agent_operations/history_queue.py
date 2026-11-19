"""Derive retry eligibility from immutable history receipts, without advancing coverage."""
from datetime import datetime, timezone
import json
import re
from pathlib import Path


def idle_result(queue):
    deferred = queue.get('deferred', [])
    if deferred:
        return {'status': 'waiting_for_sources', 'stage': 'history',
                'deferred_sources': len(deferred),
                'next_retry_at': min((item['retry_after'] for item in deferred
                                      if not item.get('awaiting_source_change')), default=None),
                'awaiting_source_change': sum(bool(item.get('awaiting_source_change')) for item in deferred),
                'coverage': 'Unresolved sources retained; not complete.'}
    return {'status': 'no_pending_sources', 'stage': 'history',
            'coverage': 'agent-reported review; not proof of complete ChatGPT discovery'}


def retry_schedule(receipts, now=None):
    now = now or datetime.now(timezone.utc)
    state = {}
    for record in sorted(receipts, key=lambda r: r.get('completed_at', '')):
        if record.get('stage') != 'history' or record.get('status') != 'completed':
            continue
        stamp = record.get('completed_at')
        if not stamp:
            continue
        completed = datetime.fromisoformat(stamp)
        partial = {item.get('path'): item for item in record.get('partial', [])}
        done = set(record.get('context_reviewed', []) + record.get('agent_reported_reviewed', []))
        for index, (relative, sha) in enumerate(record.get('selected', []), 1):
            key = relative + ':' + sha
            if key in done:
                state.pop(key, None)
                continue
            if relative not in partial:
                continue
            prior = state.get(key, {})
            covered = set(record.get('verified_page_coverage', {}).get(relative, {}))
            old_coverage = set(prior.get('covered_pages', []))
            guide_path = Path(record['folder']) / 'readable' / f'source_{index:02d}' / 'index.json'
            # Missing/legacy guide is not evidence that all user pages were read.
            exhausted = False
            verified_user_pages = False
            if record.get('processing_profile', '').startswith('user-context-on-demand') and guide_path.is_file():
                pages = json.loads(guide_path.read_text()).get('pages', [])
                exhausted = all(Path(page).name in covered for page in pages)
                verified = record.get('verified_page_coverage', {}).get(relative, {})
                verified_user_pages = all(verified.get(Path(page).name) for page in pages)
            stalled = bool(prior) and not covered.difference(old_coverage)
            blocked = partial[relative].get('blocked') is True or exhausted or stalled
            attempts = prior.get('blocked_attempts', 0) + 1 if blocked else 0
            hours = min(24, 2 ** min(attempts - 1, 5)) if attempts else 0
            retry_after = completed.timestamp() + hours * 3600
            detail = partial[relative].get('reason', '') + ' ' + partial[relative].get('resume_at', '')
            media_term = r'(?:原图|成图|截图|照片|图像|图片|图|音频|原音|PDF|\.docx?|附件|媒体|文件|文档|image|attachment)'
            clause = r'[^，。；;\n]{0,30}'
            media = bool(re.search(
                r'(?:缺失|缺少|缺|未取得|无法取得|未恢复)' + clause + media_term +
                '|' + media_term + clause + r'(?:仍缺|缺失|缺少|缺口|缺证|未取得|无法取得|未恢复|未归档|只有元数据|正文仍缺|转录为空|恢复后)',
                detail, re.I))
            external_recovery = re.search(
                r'(?:恢复|取得|补齐|补该源|补user|需user)[^，。；;\n]{0,1024}' + media_term,
                partial[relative].get('resume_at', ''), re.I)
            media = media or bool(external_recovery)
            missing_read_evidence = bool(re.search(r'分页文件|阅读证据|读取证据|未补齐.*筛选证据', detail))
            # A clock cannot recover an absent original attachment. Keep the gap,
            # but do not spend another model call on an unchanged source version.
            explicit_blocked = partial[relative].get('blocked') is True
            inherited_media_gap = (partial[relative].get('blocked') is None and
                                   bool(re.search(r'继承(?:原图|附件|照片|图片).*缺口', detail)))
            parked = (exhausted and verified_user_pages and media and
                      (explicit_blocked or inherited_media_gap) and not missing_read_evidence)
            state[key] = {
                'path': relative, 'sha256': sha,
                'covered_pages': sorted(covered | old_coverage),
                'blocked_attempts': attempts,
                'reason': partial[relative].get('reason', ''),
                'resume_at': partial[relative].get('resume_at', ''),
                'last_receipt': record['folder'],
                'retry_after': datetime.fromtimestamp(retry_after, timezone.utc).isoformat(),
                'awaiting_source_change': parked,
                'deferred': parked or (blocked and now.timestamp() < retry_after),
            }
    return state
