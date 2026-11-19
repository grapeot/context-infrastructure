from tools.agent_operations.catchup import reflection_plan


def history(index):
    return {'stage': 'history', 'status': 'completed', 'session_id': str(index),
            'submitted_at': f'2026-10-21T10:{index:02}:00+00:00',
            'completed_at': f'2026-10-21T10:{index:02}:30+00:00'}


def test_backlog_triggers_without_waiting_for_weekly_schedule():
    assert reflection_plan([history(i) for i in range(10)], 100)['due']


def test_failed_reflection_never_advances_watermark():
    items = [history(i) for i in range(10)]
    items.append({'stage': 'reflector', 'status': 'failed',
                  'reflected_history_sessions': [str(i) for i in range(10)]})
    assert reflection_plan(items, 100)['pending_batches'] == 10


def test_successful_reflection_is_idempotent_and_new_work_accumulates():
    items = [history(i) for i in range(10)]
    items.append({'stage': 'reflector', 'status': 'completed',
                  'completed_at': '2026-10-21T11:00:00+00:00',
                  'reflected_history_sessions': [str(i) for i in range(10)],
                  'observation_bytes_after': 100})
    assert not reflection_plan(items, 100)['due']
    items.append(history(11))
    assert reflection_plan(items, 100)['pending_batches'] == 1
    assert not reflection_plan(items, 100)['due']
    assert reflection_plan(items, 100, final=True)['due']
    assert reflection_plan(items, 100 + 32768)['due']


def test_no_work_means_no_repeated_final_reflection():
    assert not reflection_plan([], 90000, final=True)['due']


def test_legacy_reflector_does_not_cover_work_added_while_it_ran():
    r = {'stage': 'reflector', 'status': 'completed',
         'submitted_at': '2026-10-21T10:01:00+00:00',
         'completed_at': '2026-10-21T11:00:00+00:00'}
    result = reflection_plan([history(0), history(2), r], 100)
    assert result['pending_history_sessions'] == ['2']


def test_empty_observation_batches_do_not_trigger_model_reflection():
    rows=[dict(history(i),changed=[]) for i in range(12)]
    assert not reflection_plan(rows,0)['due']
    assert not reflection_plan(rows,0,final=True)['due']
    rows[0]['changed']=['contexts/memory/OBSERVATIONS.md']
    assert reflection_plan(rows,0,final=True)['due']
