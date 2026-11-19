import json

from tools.agent_operations import runner


def test_prompt_only_inlines_latest_valid_resume_and_retains_history(monkeypatch, tmp_path):
    archive = tmp_path / 'archive'
    archive.mkdir()
    source = archive / 'normalized.json'
    source.write_text(json.dumps({'messages': [{'id': 'm', 'role': 'user', 'text': 'source text'}]}))
    relative = str(source.relative_to(tmp_path))
    version = runner.digest(source)
    (archive / 'manifest.json').write_text(json.dumps({'one': {'source': 'chatgpt', 'normalized': relative}}))
    state = tmp_path / 'state'
    runs = state / 'runs'
    runs.mkdir(parents=True)
    monkeypatch.setattr(runner, 'STATE', state)
    monkeypatch.setattr(runner.p, 'ROOT', tmp_path)
    monkeypatch.setattr(runner.p, 'ARCHIVE', archive)
    originals = {}
    for index in range(22):
        folder = runs / f'run-{index:02d}'
        folder.mkdir()
        receipt = folder / 'receipt.json'
        receipt.write_text(json.dumps({
            'stage': 'history', 'status': 'failed' if index == 21 else 'completed',
            'folder': str(folder), 'completed_at': f'2026-10-21T10:{index:02d}:00+00:00',
            'selected': [(relative, 'different-version' if index == 20 else version)],
            'partial': [{'path': relative, 'reason': f'old-note-{index:02d}', 'resume_at': f'page-{index}'}],
            'tools': []}))
        originals[receipt] = receipt.read_bytes()
    current = runs / 'current'
    current.mkdir()
    prompt, selected = runner.prompt_for('history', '2026-10-22', current)
    assert selected == [(relative, version)]
    assert 'old-note-19' in prompt
    assert 'old-note-00' not in prompt
    assert 'old-note-20' not in prompt
    assert 'old-note-21' not in prompt
    assert prompt.count('previous_run') == 1
    index = json.loads((current / 'resume-history.json').read_text())
    assert len(index[relative]) == 20
    assert all(path.read_bytes() == data for path, data in originals.items())
