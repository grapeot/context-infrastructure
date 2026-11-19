import json
import pytest
from tools.semantic_retrieval import cadence as c


def test_only_authorized_active_catchup_is_restored(tmp_path, monkeypatch):
    marker=tmp_path/'cadence.json'; monkeypatch.setattr(c,'MARKER',marker)
    calls=[];monkeypatch.setattr(c,'change_interval',lambda n:calls.append(n) or [])
    c.restore_after_catchup();assert calls==[]
    marker.write_text(json.dumps({'status':'active','authorization':'user'}))
    c.restore_after_catchup()
    assert calls==[7200]
    assert json.loads(marker.read_text())['status']=='restored'
    c.restore_after_catchup();assert calls==[7200]


def test_reload_failure_keeps_catchup_active(tmp_path,monkeypatch):
    marker=tmp_path/'cadence.json';marker.write_text(json.dumps({'status':'active'}))
    monkeypatch.setattr(c,'MARKER',marker)
    def fail(_):raise RuntimeError('reload failed')
    monkeypatch.setattr(c,'change_interval',fail)
    with pytest.raises(RuntimeError):c.restore_after_catchup()
    assert json.loads(marker.read_text())['status']=='active'


def test_import_in_actual_embedding_runtime_without_yaml():
    import subprocess
    from pathlib import Path
    runtime = c.ROOT / 'tools/semantic_retrieval/.venv/bin/python'
    result = subprocess.run([str(runtime), '-c',
        'from tools.semantic_retrieval.cadence import restore_after_catchup'],
        cwd=c.ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
