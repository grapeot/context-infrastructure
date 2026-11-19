"""Data-driven reflection gates for a historical ingestion run."""


def reflection_plan(records, observation_bytes, final=False):
    history = {r['session_id']: r for r in records
               if r.get('stage') == 'history' and r.get('status') == 'completed'}
    reflections = [r for r in records if r.get('stage') == 'reflector' and r.get('status') == 'completed']
    covered = set()
    for record in reflections:
        if 'reflected_history_sessions' in record:
            covered.update(record['reflected_history_sessions'])
        else:
            # The pre-upgrade reflector can cover only work completed before
            # it started. Never use completion time to swallow newer work.
            covered.update(sid for sid, item in history.items()
                           if item['completed_at'] <= record['submitted_at'])
    pending = sorted(set(history) - covered)
    latest = max(reflections, key=lambda r: r['completed_at'], default={})
    growth = max(0, observation_bytes - latest.get('observation_bytes_after', 0))
    # Old receipts lack changed; preserve their previous reflection semantics.
    meaningful=[sid for sid in pending if 'changed' not in history[sid] or 'contexts/memory/OBSERVATIONS.md' in history[sid]['changed']]
    reason = None
    if meaningful:
        if final:
            reason = 'final_backfill_reflection'
        elif len(meaningful) >= 10:
            reason = 'ten_observation_batches'
        elif growth >= 32768:
            reason = 'observation_growth_32kib'
    return {'due': reason is not None, 'reason': reason,
            'pending_history_sessions': pending,
            'all_history_sessions': sorted(history),
            'pending_batches': len(pending), 'meaningful_batches': len(meaningful), 'growth_bytes': growth}


def historical_backfill_closed(state, records):
    """Use the existing closeout, not notification or daily queue emptiness."""
    import json
    path = state / 'actionable-completion-watch-2026-10-23.json'
    if not path.exists():
        return False
    closeout = json.loads(path.read_text())
    stamp = closeout.get('reflection_completed_at')
    return bool(closeout.get('sessions') and closeout.get('closure_policy') and
                closeout.get('completed_at') and stamp and any(
                    r.get('stage') == 'reflector' and r.get('status') == 'completed' and
                    r.get('completed_at') == stamp for r in records))
