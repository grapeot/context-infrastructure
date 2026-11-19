import hashlib
import json
from pathlib import Path
import pytest
from tools.agent_operations.recovered_evidence import available, fresh_keys, unread_files, pin_snapshot, verify_snapshot


def test_recovery_bypasses_time_only_once_and_requires_full_read(tmp_path):
    state=tmp_path/'state';state.mkdir();plan=tmp_path/'plan.md';plan.write_text('一\n二\n三\n')
    item={'recovery_id':'one','files':[{'path':'plan.md','sha256':hashlib.sha256(plan.read_bytes()).hexdigest()}]}
    (state/'recovered-evidence.json').write_text(json.dumps({'sources':{'s:sha':item}}))
    evidence=available(tmp_path,state);assert fresh_keys(evidence,[])=={'s:sha'}
    assert unread_files(item,[],tmp_path)==['plan.md']
    tools=[{'tool':'read','status':'completed','input':{'filePath':str(plan),'offset':1,'limit':2}}]
    assert unread_files(item,tools,tmp_path)==['plan.md']
    tools.append({'tool':'read','status':'completed','input':{'filePath':str(plan),'offset':3,'limit':1}})
    assert not unread_files(item,tools,tmp_path)
    folder=state/'run';folder.mkdir();(folder/'recovered-evidence.json').write_text(json.dumps(evidence))
    record={'folder':str(folder),'stage':'history','status':'submitted','session_id':'submitted-once','recovery_scope':pin_snapshot(folder)}
    assert not fresh_keys(evidence,[record])
    record['status']='completed';assert not fresh_keys(evidence,[record])
    plan.write_text('changed')
    with pytest.raises(ValueError):available(tmp_path,state)


def test_registered_recovery_reenters_history_without_rewriting_old_receipt(tmp_path,monkeypatch):
    from tools.agent_operations import runner
    from tools.agent_operations.context_focus import create_focus,prompt_for_history
    archive=tmp_path/'archive';archive.mkdir();state=tmp_path/'state';old=state/'runs/old';old.mkdir(parents=True)
    source=archive/'source.json';source.write_text(json.dumps({'source':'chatgpt','session_id':'s','messages':[{'role':'user','id':'u','text':'按原计划做了'}]}));rel='archive/source.json';sha=hashlib.sha256(source.read_bytes()).hexdigest()
    guide=create_focus(source,old/'readable/source_01');(old/'readable/source_01/index.json').write_text(json.dumps(guide))
    record={'stage':'history','status':'completed','folder':str(old),'processing_profile':'user-context-on-demand-v2','submitted_at':'2026-10-22T00:00:00+00:00','completed_at':'2026-10-22T00:00:01+00:00','selected':[[rel,sha]],'partial':[{'path':rel,'reason':'原计划附件缺失','blocked':True}], 'verified_page_coverage':{rel:{'page_0001.jsonl':['prior']}}}
    receipt=old/'receipt.json';receipt.write_text(json.dumps(record));before=receipt.read_bytes()
    (archive/'manifest.json').write_text(json.dumps({'s':{'source':'chatgpt','normalized':rel}}))
    plan=tmp_path/'plan.md';plan.write_text('历史计划原文')
    evidence={rel+':'+sha:{'recovery_id':'plan','files':[{'path':'plan.md','sha256':hashlib.sha256(plan.read_bytes()).hexdigest()}]}}
    (state/'recovered-evidence.json').write_text(json.dumps({'sources':evidence}))
    monkeypatch.setattr(runner,'STATE',state);monkeypatch.setattr(runner.p,'ROOT',tmp_path);monkeypatch.setattr(runner.p,'ARCHIVE',archive)
    new=state/'runs/new';new.mkdir();prompt,selected=prompt_for_history(runner,'2026-10-23',new)
    assert selected==[(rel,sha)]
    assert 'plan.md' in prompt and 'recovered_evidence' in prompt
    saved=json.loads((new/'recovered-evidence.json').read_text());assert saved[rel+':'+sha]['files']==evidence[rel+':'+sha]['files']
    assert receipt.read_bytes()==before


def test_pinned_scope_cannot_be_removed_or_emptied_and_failed_call_consumes_bypass(tmp_path):
    path=tmp_path/'recovered-evidence.json';item={'s:sha':{'recovery_id':'r','files':[]}};path.write_text(json.dumps(item));scope=pin_snapshot(tmp_path)
    assert verify_snapshot(scope)==item
    path.write_text('{}')
    with pytest.raises(ValueError):verify_snapshot(scope)
    path.unlink()
    with pytest.raises(ValueError):verify_snapshot(scope)
    assert not fresh_keys(item,[{'stage':'history','session_id':'submitted','status':'failed','recovery_scope':scope}])


def test_binary_image_recovery_and_bounded_continuations(tmp_path):
    import base64
    from tools.agent_operations.recovered_evidence import remaining_evidence
    image=tmp_path/'one.png';image.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aXioAAAAASUVORK5CYII='))
    f={'path':'one.png','kind':'image','sha256':hashlib.sha256(image.read_bytes()).hexdigest()}
    state=tmp_path/'state';state.mkdir();item={'recovery_id':'r','files':[f]}
    (state/'recovered-evidence.json').write_text(json.dumps({'sources':{'s:sha':item}}))
    assert available(tmp_path,state)['s:sha']==item
    assert unread_files(item,[],tmp_path)==['one.png']
    tool={'tool':'read','status':'completed','input':{'filePath':str(image)}}
    assert unread_files(item,[tool],tmp_path)==['one.png']
    tool['image_read_verified']=True
    assert not unread_files(item,[tool],tmp_path)
    evidence={'s:sha':{'recovery_id':'r','files':[{**f,'path':str(i)+'.png'} for i in range(7)]}}
    work=remaining_evidence(evidence,[])
    assert len(work['s:sha']['files'])==4 and work['s:sha']['remaining_file_count']==3
    old={'stage':'history','status':'completed','session_id':'one','recovery_scope':{'items':work},'recovery_verified_files':{'s:sha':work['s:sha']['files']}}
    next_work=remaining_evidence(evidence,[old])
    assert len(next_work['s:sha']['files'])==3
    assert fresh_keys(next_work,[old])=={'s:sha'}
    assert not fresh_keys(work,[old])
