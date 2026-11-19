import hashlib
import json
from pathlib import Path

from tools.chat_context import notes, pipeline as p
from tools.agent_operations import runner
from tools.agent_operations.context_focus import create_focus, cumulative_user_coverage


def setup_sources(monkeypatch, tmp_path):
    archive = tmp_path / 'contexts/ai_sessions'
    archive.mkdir(parents=True)
    (archive / 'manifest.json').write_text('{}')
    memory = tmp_path / 'contexts/memory/chat_context'
    (memory / 'background').mkdir(parents=True)
    monkeypatch.setattr(p, 'ROOT', tmp_path)
    monkeypatch.setattr(p, 'ARCHIVE', archive)
    monkeypatch.setattr(p, 'MEMORY', memory)
    roots = [tmp_path / 'contexts/memory/notes_ingest/raw' / dev for dev in ('book', 'mini')]
    for root in roots:
        root.mkdir(parents=True)
        (root / 'same.md').write_text('---\napple-notes-id: SAME\n---\nAI: 我的结论不是用户观点。\n')
    sources = [dict(id=dev, root=str(root)) for dev, root in zip(('book', 'mini'), roots)]
    registry = memory / 'background/notes-sources.json'
    registry.write_text(json.dumps({'sources': sources}))
    return roots, registry


def test_notes_devices_versions_unknown_roles_and_symlinks(monkeypatch, tmp_path):
    roots, registry = setup_sources(monkeypatch, tmp_path)
    (roots[0] / 'secret.md').write_text('private')
    (roots[0] / 'linked.md').symlink_to(roots[0] / 'secret.md')
    d = p.read(registry); d['sources'][0]['exclude'] = ['secret.md']; p.write(registry, p.encode(d))
    first = notes.sync()
    assert first['registered'] == first['changed'] == 2
    manifest = p.read(p.ARCHIVE / 'manifest.json')
    assert len(manifest) == 2
    assert notes.sync()['changed'] == 0
    old = {e['normalized']: (tmp_path / e['normalized']).read_bytes() for e in manifest.values()}
    for e in manifest.values():
        doc = p.read(tmp_path / e['normalized'])
        assert doc['messages'][0]['role'] == 'unknown'
        assert (tmp_path / e['normalized']).with_name('raw.md').is_file()
    (roots[0] / 'same.md').write_text('新的本人笔记，角色仍须核对。')
    assert notes.sync()['changed'] == 1
    assert all((tmp_path / path).read_bytes() == body for path, body in old.items())
    assert notes.sync()['registered'] == 2


def test_note_provenance_move_does_not_mutate_old_snapshot(monkeypatch, tmp_path):
    roots, registry = setup_sources(monkeypatch, tmp_path)
    notes.sync()
    old = {e['normalized']: (tmp_path / e['normalized']).read_bytes()
           for e in p.read(p.ARCHIVE / 'manifest.json').values()}
    moved = roots[0].with_name('moved')
    roots[0].rename(moved)
    d = p.read(registry); d['sources'][0]['root'] = str(moved); p.write(registry, p.encode(d))
    assert notes.sync()['changed'] == 1
    assert all((tmp_path / path).read_bytes() == body for path, body in old.items())


def test_unknown_note_pages_resume_and_enter_existing_history_queue(monkeypatch, tmp_path):
    setup_sources(monkeypatch, tmp_path); notes.sync()
    entry = next(iter(p.read(p.ARCHIVE / 'manifest.json').values()))
    source = tmp_path / entry['normalized']; sha = hashlib.sha256(source.read_bytes()).hexdigest()
    state = tmp_path / 'state'; old = state / 'runs/old'; old.mkdir(parents=True)
    g = create_focus(source, old / 'readable/source_01')
    p.write(old / 'readable/source_01/index.json', p.encode(g))
    assert g['message_count'] == 1
    rows = [json.loads(line) for page in g['pages'] for line in Path(page).read_text().splitlines()]
    assert all(row['role'] == 'unknown' for row in rows)
    record = dict(stage='history', status='completed', folder=str(old),
                  selected=[[entry['normalized'], sha]],
                  tools=[dict(tool='read', status='completed', input={'filePath': page}) for page in g['pages']])
    p.write(old / 'receipt.json', p.encode(record))
    current = state / 'runs/current'; view = create_focus(source, current / 'readable/source_01')
    p.write(current / 'readable/source_01/index.json', p.encode(view))
    coverage = cumulative_user_coverage([(entry['normalized'], sha)], current, state / 'runs', tmp_path)
    assert len(coverage[entry['normalized']]) == len(view['pages'])
    monkeypatch.setattr(runner, 'STATE', state)
    prompt, selected = runner.prompt_for('history', '2026-10-24', state / 'runs/next')
    assert len(selected) == 2
    assert 'unknown分页必须筛选但不能当作user原话' in prompt
    record['context_reviewed'] = [rel + ':' + runner.digest(tmp_path / rel) for rel, _ in selected]
    p.write(old / 'receipt.json', p.encode(record))
    assert runner.prompt_for('history', '2026-10-24', state / 'runs/done') == (None, [])
