from pathlib import Path
import hashlib
import json
import numpy as np
import pytest

from tools.semantic_retrieval import __main__ as overlay
from tools.semantic_retrieval import refresh as worker


def test_unchanged_refresh_reuses_cache_without_model_call(tmp_path, monkeypatch):
    index_module = pytest.importorskip('semantic_search_skill.index')
    from semantic_search_skill.models import Chunk
    state = tmp_path / 'private'
    state.mkdir()
    source = tmp_path / 'original.md'
    source.write_text('Synthetic archival evidence')
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    (state / 'config.json').write_text(json.dumps(dict(provider='local', model='synthetic')))
    monkeypatch.setattr(overlay, 'STATE', state)
    monkeypatch.setattr(overlay, 'CONFIG', state / 'config.json')
    monkeypatch.setattr(overlay, 'current_files', lambda: [str(source)])
    index = index_module.SemanticIndex(state / 'cache', index_module.CacheConfig(provider='local', model='synthetic'))
    chunk = Chunk(id='synthetic:0', source_file=str(source), text=source.read_text(), header='', position=(1, 1), metadata={})
    index.replace_files([chunk], np.array([[1, 0]], dtype=np.float32), [str(source)])
    monkeypatch.setattr(overlay, 'api_key_from_config', lambda _: 'local-service')
    def forbidden(*args, **kwargs):
        pytest.fail('Unchanged sources must not invoke the embedding service')
    monkeypatch.setattr(worker.subprocess, 'run', forbidden)
    worker.refresh()
    report = json.loads((state / 'refresh-status.json').read_text())
    assert report['status'] == 'caught_up'
    assert report['embedding_requests'] == 0
    assert report['pending_after'] == 0
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before


def test_failed_file_does_not_publish_success_or_modify_source(tmp_path, monkeypatch):
    pytest.importorskip('semantic_search_skill.index')
    state = tmp_path / 'private'; state.mkdir()
    source = tmp_path / 'original.md'; source.write_text('Synthetic unchanged original')
    (state / 'config.json').write_text(json.dumps(dict(provider='local', model='synthetic', base_url='http://127.0.0.1:7998/v1')))
    monkeypatch.setattr(overlay, 'STATE', state)
    monkeypatch.setattr(overlay, 'CONFIG', state / 'config.json')
    monkeypatch.setattr(overlay, 'current_files', lambda: [str(source)])
    monkeypatch.setattr(overlay, 'api_key_from_config', lambda _: 'local-service')
    from types import SimpleNamespace
    monkeypatch.setattr(worker.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=1, stdout='', stderr='synthetic failure'))
    with pytest.raises(RuntimeError, match='Upstream refresh failed'):
        worker.refresh()
    report = json.loads((state / 'refresh-status.json').read_text())
    assert report['status'] == 'failed' and report['completed_files'] == 0
    assert not (state / 'cache/index.sqlite3').exists()
    assert source.read_text() == 'Synthetic unchanged original'


def test_duplicate_refresh_does_not_launch_second_writer(tmp_path, monkeypatch, capsys):
    pytest.importorskip('semantic_search_skill.index')
    import fcntl
    state = tmp_path / 'private'; state.mkdir()
    monkeypatch.setattr(overlay, 'STATE', state)
    with (state / 'refresh.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        worker.refresh()
    assert json.loads(capsys.readouterr().out)['status'] == 'already_running'


def test_failure_backoff_does_not_block_other_files_and_recovers(tmp_path, monkeypatch):
    index_module = pytest.importorskip('semantic_search_skill.index')
    from semantic_search_skill.models import Chunk
    from types import SimpleNamespace
    state = tmp_path / 'private'; state.mkdir()
    bad = tmp_path / 'small.md'; bad.write_text('small')
    good = tmp_path / 'large.md'; good.write_text('larger synthetic source')
    config = state / 'config.json'
    config.write_text(json.dumps(dict(provider='local', model='synthetic', base_url='http://127.0.0.1:7998/v1')))
    monkeypatch.setattr(overlay, 'STATE', state)
    monkeypatch.setattr(overlay, 'CONFIG', config)
    monkeypatch.setattr(overlay, 'current_files', lambda: [str(bad), str(good)])
    monkeypatch.setattr(overlay, 'api_key_from_config', lambda _: 'local-service')
    calls = []
    failing = {str(bad)}
    def run(command, **kwargs):
        path = Path(command[command.index('--file-list')+1]).read_text().strip()
        calls.append(path)
        if path in failing:
            return SimpleNamespace(returncode=1, stdout='', stderr='synthetic failure')
        index = index_module.SemanticIndex(state/'cache', index_module.CacheConfig(provider='local', model='synthetic'))
        chunk = Chunk(id=path+':0', source_file=path, text=Path(path).read_text(), header='', position=(1, 1), metadata={})
        index.replace_files([chunk], np.array([[1, 0]], dtype=np.float32), [path])
        return SimpleNamespace(returncode=0, stdout=json.dumps(dict(files_updated=1, chunks_added=1, embedding_requests=1)), stderr='')
    monkeypatch.setattr(worker.subprocess, 'run', run)
    worker.refresh()
    report = json.loads((state/'refresh-status.json').read_text())
    assert report['failed_files'] == report['completed_files'] == report['pending_after'] == 1
    assert calls == [str(bad), str(good)]
    worker.refresh()
    assert json.loads((state/'refresh-status.json').read_text())['deferred_files'] == 1
    assert len(calls) == 2
    failures = json.loads((state/'refresh-failures.json').read_text())
    failures[str(bad)]['retry_after'] = 0
    (state/'refresh-failures.json').write_text(json.dumps(failures))
    failing.clear()
    worker.refresh()
    report = json.loads((state/'refresh-status.json').read_text())
    assert report['status'] == 'caught_up' and report['pending_after'] == 0
    assert json.loads((state/'refresh-failures.json').read_text()) == {}
