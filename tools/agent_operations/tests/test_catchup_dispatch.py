import json
from pathlib import Path

from tools.agent_operations import runner


def setup_run(monkeypatch, tmp_path, count):
    state = tmp_path / 'state'
    (state / 'runs').mkdir(parents=True)
    archive = tmp_path / 'archive'
    archive.mkdir()
    (archive / 'manifest.json').write_text('{}')
    canonical = tmp_path / 'contexts/memory/OBSERVATIONS.md'
    canonical.parent.mkdir(parents=True)
    canonical.write_text('Date: 2026-10-21\n🟡 Medium: Existing observation\n')
    monkeypatch.setattr(runner, 'STATE', state)
    monkeypatch.setattr(runner, 'CANONICAL', canonical)
    monkeypatch.setattr(runner.b, 'STATE', state)
    monkeypatch.setattr(runner.p, 'ROOT', tmp_path)
    monkeypatch.setattr(runner.p, 'ARCHIVE', archive)
    monkeypatch.setattr(runner, 'client', lambda: object())
    for index in range(count):
        folder = state / 'runs' / str(index)
        folder.mkdir()
        (folder / 'receipt.json').write_text(json.dumps({
            'stage': 'history', 'status': 'completed', 'session_id': str(index),
            'submitted_at': '2026-10-21T10:00:00+00:00',
            'completed_at': '2026-10-21T10:01:00+00:00'}))
    dispatched = []

    def prompt(stage, date, folder, reflection_context=None):
        if stage == 'history':
            return None, []
        assert stage == 'reflector'
        dispatched.append(stage)
        return 'Reflect observations', []

    def completed(client, session):
        active = json.loads((state / 'active.json').read_text())
        folder = Path(active['folder'])
        scope = active.get('reflection_scope')
        if scope is None:
            return [{'parts': [{'type': 'tool', 'tool': 'read',
                               'state': {'status': 'completed',
                                         'input': {'filePath': str(canonical)}}}]}]
        (folder / 'reflection-report.json').write_text(json.dumps({
            'scope_file': scope['scope_file'], 'summary': 'Reviewed; no new promotion warranted'}))
        return [{'parts': [{'type': 'tool', 'tool': 'read',
                           'state': {'status': 'completed', 'input': {'filePath': page}}}
                          for page in scope['pages']]}]

    monkeypatch.setattr(runner, 'prompt_for', prompt)
    monkeypatch.setattr(runner, 'submit_job', lambda *a, **kw: type('Submission', (), {'session_id': 'reflect-new'})())
    monkeypatch.setattr(runner, 'await_result', completed)
    return state, dispatched


def test_history_dispatches_reflector_at_batch_boundary(monkeypatch, tmp_path):
    _, dispatched = setup_run(monkeypatch, tmp_path, 10)
    result = runner.run('history')
    assert dispatched == ['reflector']
    assert result['stage'] == 'reflector'
    assert result['trigger'] == 'history_catchup'
    assert len(result['reflected_history_sessions']) == 10


def test_last_small_block_gets_one_final_reflection(monkeypatch, tmp_path):
    _, dispatched = setup_run(monkeypatch, tmp_path, 1)
    first = runner.run('history')
    assert first['stage'] == 'reflector'
    second = runner.run('history')
    assert second['status'] == 'no_pending_sources'
    assert dispatched == ['reflector']


def mark_closed(state):
    stamp = '2026-10-21T09:00:00+00:00'
    folder = state / 'runs' / 'closeout'
    folder.mkdir()
    (folder / 'receipt.json').write_text(json.dumps({
        'stage': 'reflector', 'status': 'completed', 'completed_at': stamp,
        'submitted_at': stamp, 'reflected_history_sessions': [], 'observation_bytes_after': 0}))
    (state / 'actionable-completion-watch-2026-10-23.json').write_text(json.dumps({
        'sessions': [{'normalized': 'fixed-old-version'}], 'closure_policy': {'required': 'text'},
        'completed_at': stamp, 'reflection_completed_at': stamp}))


def test_closed_history_skips_final_and_threshold_reflection(monkeypatch, tmp_path):
    for count in (1, 10):
        root = tmp_path / str(count)
        root.mkdir()
        state, dispatched = setup_run(monkeypatch, root, count)
        mark_closed(state)
        result = runner.run('history')
        assert result['status'] == 'no_pending_sources'
        assert dispatched == []


def test_closed_history_keeps_explicit_reflector(monkeypatch, tmp_path):
    state, dispatched = setup_run(monkeypatch, tmp_path, 1)
    mark_closed(state)
    def no_historical_scope(*args):
        raise AssertionError('Ordinary reflection must not create a historical page contract')
    monkeypatch.setattr(runner, 'prepare_reflection', no_historical_scope)
    result = runner.run('reflector')
    assert result['stage'] == 'reflector'
    assert result['status'] == 'completed'
    assert 'reflection_scope' not in result
    assert result['trigger'] is None
    assert result['observation_bytes_after'] == runner.CANONICAL.stat().st_size
    assert dispatched == ['reflector']


def test_manual_reflector_uses_upstream_prompt_without_page_contract(monkeypatch, tmp_path):
    state, _ = setup_run(monkeypatch, tmp_path, 1)
    actual_root = Path(__file__).resolve().parents[3]
    relative = 'periodic_jobs/ai_heartbeat/src/v0/reflector.py'
    target = tmp_path / relative
    target.parent.mkdir(parents=True)
    target.write_text((actual_root / relative).read_text())
    # Keep the mocked execution, but exercise the real upstream prompt loader.
    monkeypatch.setattr(runner, 'prompt_for', runner.prompt_for_full)
    monkeypatch.setattr(runner, 'prepare_reflection', lambda *a: (_ for _ in ()).throw(
        AssertionError('Manual reflection cannot impose a historical scope')))
    result = runner.run('reflector')
    prompt = (Path(result['folder']) / 'prompt.txt').read_text()
    from periodic_jobs.ai_heartbeat.src.v0.reflector import PROMPT_TEMPLATE
    assert prompt == PROMPT_TEMPLATE.format(
        kb_path=tmp_path / 'periodic_jobs/ai_heartbeat/docs/KNOWLEDGE_BASE.md',
        target_date=result['date'], root=tmp_path)
    assert 'reflection_scope' not in result


def test_notification_alone_does_not_close_backfill(tmp_path):
    from tools.agent_operations.catchup import historical_backfill_closed
    (tmp_path / 'actionable-completion-watch-2026-10-23.json').write_text('{"notified":true}')
    assert not historical_backfill_closed(tmp_path, [])


def test_closed_backfill_keeps_new_chat_and_notes_selection(monkeypatch, tmp_path):
    from tools.agent_operations.context_focus import prompt_for_history
    state, _ = setup_run(monkeypatch, tmp_path, 1)
    mark_closed(state)
    manifest = {}
    for name, source, sid in [('new-chat', 'chatgpt', 'new-chat'), ('new-note', 'codex', 'macbook:note.md')]:
        path = tmp_path / 'archive' / name / 'normalized.json'
        path.parent.mkdir()
        path.write_text(json.dumps({'source': source, 'session_id': sid, 'title': name,
                                    'messages': [{'id': name, 'role': 'user', 'text': '新增正文'}]}))
        manifest[name] = {'source': source, 'normalized': str(path.relative_to(tmp_path))}
    (tmp_path / 'archive/manifest.json').write_text(json.dumps(manifest))
    folder = state / 'runs/new-batch'
    folder.mkdir()
    prompt, selected = prompt_for_history(runner, '2026-10-24', folder)
    assert prompt
    assert {path for path, _ in selected} == {e['normalized'] for e in manifest.values()}
