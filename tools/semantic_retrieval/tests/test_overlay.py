import json
from pathlib import Path
import pytest
from tools.semantic_retrieval import __main__ as overlay


def test_current_manifest_only_and_scope(tmp_path, monkeypatch):
    archive = tmp_path / 'contexts/ai_sessions'
    archive.mkdir(parents=True)
    entries = {}
    for source in ['chatgpt', 'codex']:
        for version in ['old', 'current']:
            folder = archive / source / 'session' / version
            folder.mkdir(parents=True)
            (folder / 'transcript.md').write_text('Synthetic source only')
        entries[source] = {'source': source, 'normalized': f'contexts/ai_sessions/{source}/session/current/normalized.json'}
    (archive / 'manifest.json').write_text(json.dumps(entries))
    monkeypatch.setattr(overlay, 'ROOT', tmp_path)
    files = overlay.current_files()
    assert len(files) == 2 and all('/current/' in p for p in files)
    assert len(overlay.current_files('codex')) == 1


def test_manifest_cannot_escape_archive(tmp_path, monkeypatch):
    archive = tmp_path / 'contexts/ai_sessions'; archive.mkdir(parents=True)
    (archive / 'manifest.json').write_text(json.dumps({'x': {'source': 'chatgpt', 'normalized': '../outside.json'}}))
    monkeypatch.setattr(overlay, 'ROOT', tmp_path)
    with pytest.raises(ValueError, match='escapes'):
        overlay.current_files()


def test_unconfigured_does_not_invoke_default_provider():
    with pytest.raises(ValueError, match='not configured'):
        overlay.invocation('query', {}, query='Synthetic question')


def test_query_is_read_only_and_rebuild_has_bounded_parallelism():
    config = {'base_url': 'http://127.0.0.1:1234/v1', 'model': 'example-embedding', 'provider': 'local'}
    command = overlay.invocation('query', config, '/tmp/synthetic.txt', 'Synthetic question')
    assert '--no-refresh' in command
    command = overlay.invocation('rebuild', config, '/tmp/synthetic.txt')
    assert command[command.index('--workers')+1] == '1'
    assert command[command.index('--batch-size')+1] == '8'


def test_private_env_key_is_literal_and_never_in_command(tmp_path):
    path = tmp_path / 'credentials.env'
    path.write_text("OPENAI_API_KEY='sk-synthetic-${UNEXPANDED}'\n")
    config = {'provider': 'openai', 'api_key_env_file': str(path), 'base_url': 'https://api.openai.com/v1', 'model': 'text-embedding-3-small'}
    assert overlay.api_key_from_config(config) == 'sk-synthetic-${UNEXPANDED}'
    assert 'sk-synthetic' not in ' '.join(overlay.invocation('query', config, '/tmp/synthetic', 'example'))
    path.write_text('OPENAI_API_KEY=\n')
    with pytest.raises(ValueError, match='credential'):
        overlay.api_key_from_config(config)
