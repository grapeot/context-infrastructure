import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import pytest
from tools.private_backup import __main__ as b


def test_absent_drive_never_creates_repository(tmp_path,monkeypatch):
    monkeypatch.setattr(b.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=1,stdout=''))
    assert b.mounted_target({'volume_uuid':'synthetic','folder':'dedicated'}) is None
    assert list(tmp_path.iterdir()) == []


def test_initialize_refuses_existing_user_directory(tmp_path,monkeypatch):
    state=tmp_path/'state';state.mkdir();target=tmp_path/'existing';target.mkdir()
    original=target/'important.txt';original.write_text('Keep original')
    monkeypatch.setattr(b,'STATE',state)
    monkeypatch.setattr(b,'mounted_target',lambda _:target)
    with pytest.raises(FileExistsError):b.initialize({'volume_uuid':'synthetic','folder':'existing'})
    assert original.read_text()=='Keep original'
    assert not (state/'recovery-key.txt').exists()


def test_sqlite_backup_includes_live_wal_and_is_valid(tmp_path,monkeypatch):
    stage=tmp_path/'stage';stage.mkdir();monkeypatch.setattr(b,'STAGING',stage)
    source=tmp_path/'source.sqlite3'
    with sqlite3.connect(source) as db:
        db.execute('PRAGMA journal_mode=WAL');db.execute('CREATE TABLE evidence(value TEXT)')
        db.execute("INSERT INTO evidence VALUES ('Synthetic private content')");db.commit()
        target=stage/'database.sqlite3';b.stable_copy(source,target)
        with sqlite3.connect(target) as restored:
            assert restored.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
            assert restored.execute('SELECT value FROM evidence').fetchone()[0]=='Synthetic private content'
        assert db.execute('SELECT count(*) FROM evidence').fetchone()[0]==1


def test_staging_excludes_own_keys_dependencies_and_model(tmp_path,monkeypatch):
    source=tmp_path/'source';source.mkdir();stage=tmp_path/'stage';stage.mkdir()
    monkeypatch.setattr(b,'STAGING',stage)
    for name in ['contexts/memory/private_backup/recovery-key.txt','contexts/memory/chat_context/semantic_search/models/weight','node_modules/library','contexts/ai_sessions/original.json']:
        p=source/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('Synthetic source')
    b.mirror(source,stage/'workspace')
    assert (stage/'workspace/contexts/ai_sessions/original.json').exists()
    assert not (stage/'workspace/contexts/memory/private_backup').exists()
    assert not (stage/'workspace/contexts/memory/chat_context/semantic_search/models').exists()
    assert not (stage/'workspace/node_modules').exists()


def test_only_generated_staging_can_be_cleaned(tmp_path,monkeypatch):
    stage=tmp_path/'stage';stage.mkdir();monkeypatch.setattr(b,'STAGING',stage)
    original=tmp_path/'original';original.write_text('preserve')
    with pytest.raises(RuntimeError,match='outside staging'):b.remove_staged(original)
    assert original.read_text()=='preserve'


def test_pinned_target_cannot_fall_back_to_replacement_mount_directory(tmp_path,monkeypatch):
    mount=tmp_path/'mount';mount.mkdir()
    target=mount/'dedicated'
    monkeypatch.setattr(b,'mounted_target',lambda _:target)
    with b.pinned_target({'folder':'dedicated'}) as pinned:
        detached=tmp_path/'detached'
        mount.rename(detached);mount.mkdir()
        pinned.mkdir();(pinned/'marker').write_text('generated')
        assert (detached/'dedicated/marker').read_text()=='generated'
        assert not (mount/'dedicated').exists()


@pytest.mark.parametrize('missing_source,missing_raw', [('chatgpt','raw.json'),('codex','raw.jsonl'),('apple_notes','raw.md')])
def test_manifest_validates_all_source_formats_and_detects_missing_raw(tmp_path, missing_source, missing_raw):
    manifest={}
    for source,raw in [('chatgpt','raw.json'),('codex','raw.jsonl'),('apple_notes','raw.md')]:
        folder=tmp_path/'contexts/ai_sessions'/source/'session'/'version';folder.mkdir(parents=True)
        for name in ('normalized.json',raw,'transcript.md'):(folder/name).write_text('synthetic')
        manifest[source]={'source':source,'normalized':str((folder/'normalized.json').relative_to(tmp_path))}
    (tmp_path/'contexts/ai_sessions/manifest.json').write_text(json.dumps(manifest))
    assert len(b.validate_archive_manifest(tmp_path))==3
    (tmp_path/'contexts/ai_sessions'/missing_source/'session/version'/missing_raw).unlink()
    with pytest.raises(RuntimeError,match='missing source'):b.validate_archive_manifest(tmp_path)
