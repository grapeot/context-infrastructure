import json
from pathlib import Path
import pytest
from tools.semantic_retrieval.documents import document_catalog,registry_path
from tools.semantic_retrieval import __main__ as overlay


def configure(root,sources,enabled=True):
    path=registry_path(root);path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps({'enabled':enabled,'sources':sources}))


def test_document_allowlist_and_filters(tmp_path):
    for name in ['contexts/memory/OBSERVATIONS.md','contexts/survey_sessions/report.md','docs/architecture.md','docs/.env','docs/credentials/secret.md','docs/private_backup/recovery.md']:
        path=tmp_path/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('Synthetic document')
    sources=[{'source':'memory','root':str(tmp_path),'files':['contexts/memory/OBSERVATIONS.md']},{'source':'research','root':str(tmp_path),'directories':['contexts/survey_sessions']},{'source':'project','root':str(tmp_path),'directories':['docs']}]
    configure(tmp_path,sources)
    result=document_catalog(tmp_path)
    assert len(result)==3 and set(result.values())=={'memory','research','project'}
    assert len(document_catalog(tmp_path,'memory'))==1
    assert document_catalog(tmp_path,'codex')=={}


def test_disabled_registry_does_not_expand_background_scope(tmp_path):
    path=tmp_path/'README.md';path.write_text('Synthetic project')
    configure(tmp_path,[{'source':'project','root':str(tmp_path),'files':['README.md']}],False)
    assert document_catalog(tmp_path)=={}
    assert len(document_catalog(tmp_path,include_disabled=True))==1


def test_symlink_escape_and_relative_escape_are_rejected(tmp_path):
    root=tmp_path/'project';root.mkdir();outside=tmp_path/'outside.md';outside.write_text('Do not index')
    (root/'linked.md').symlink_to(outside)
    configure(root,[{'source':'project','root':str(root),'files':['linked.md']}])
    assert document_catalog(root)=={}
    configure(root,[{'source':'project','root':str(root),'files':['../outside.md']}])
    with pytest.raises(ValueError,match='escapes'):document_catalog(root)


def test_memory_never_recursively_scans_private_state(tmp_path):
    configure(tmp_path,[{'source':'memory','root':str(tmp_path),'directories':['contexts/memory']}])
    with pytest.raises(ValueError,match='individually'):document_catalog(tmp_path)


def test_expansion_keeps_existing_chat_paths_and_document_identity(tmp_path,monkeypatch):
    archive=tmp_path/'contexts/ai_sessions';archive.mkdir(parents=True)
    folder=archive/'codex/session/version';folder.mkdir(parents=True)
    (folder/'transcript.md').write_text('Synthetic chat')
    (archive/'manifest.json').write_text(json.dumps({'x':{'source':'codex','normalized':'contexts/ai_sessions/codex/session/version/normalized.json'}}))
    (tmp_path/'README.md').write_text('Synthetic project')
    configure(tmp_path,[{'source':'project','root':str(tmp_path),'files':['README.md']}])
    monkeypatch.setattr(overlay,'ROOT',tmp_path)
    assert overlay.current_files('codex')==[str(folder/'transcript.md')]
    assert overlay.current_files('project')==[str(tmp_path/'README.md')]
    assert len(overlay.current_files())==2


def test_live_memory_and_documents_do_not_wait_for_chat_backlog():
    from tools.semantic_retrieval.refresh import select_ready
    ready=['chat-small','doc-small','chat-medium','memory-large','doc-large','chat-large']
    docs={'doc-small':'project','memory-large':'memory','doc-large':'research'}
    selected=select_ready(ready,docs,4)
    assert selected==['memory-large','doc-small','chat-small','chat-medium']
    assert select_ready(['chat-only'],{},8)==['chat-only']
    assert len(select_ready(ready,docs,8))==len(set(ready))
