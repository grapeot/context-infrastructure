from pathlib import Path
import json
import pytest
from tools.agent_operations.context_focus import create_focus, validate_endorsements
from tools.agent_operations.reading_views import cumulative_coverage
from tools.agent_operations import runner


def test_focus_preserves_all_user_text_and_on_demand_assistant(tmp_path):
    source=tmp_path/'normalized.json'
    messages=[{'id':'a','role':'assistant','text':'方案一'+('正文'*5000)},
              {'id':'u','role':'user','text':'我采纳第二个方案，但只针对本项目。'},
              {'id':'a2','role':'assistant','text':'一般知识'}]
    source.write_text(json.dumps({'messages':messages}))
    view=create_focus(source,tmp_path/'readable/source_01')
    rows=[json.loads(line) for page in view['pages'] for line in open(page)]
    assert ''.join(r['text'] for r in rows)==messages[1]['text']
    assert all(r['message_id']=='u' and r['role']=='user' for r in rows)
    nav=json.loads(open(view['on_demand_lookup']).read())
    assert nav['user_context']==[{'user_id':'u','preceding_assistant_id':'a'}]
    recovered=[]
    for page in nav['message_pages']['a']:
        recovered.extend(json.loads(line) for line in open(page))
    assert ''.join(x['text'] for x in recovered if x['message_id']=='a')==messages[0]['text']


def test_endorsement_needs_exact_roles_quotes_and_actual_read(tmp_path):
    source=tmp_path/'normalized.json'
    source.write_text(json.dumps({'messages':[{'id':'a','role':'assistant','text':'方案二：暂缓发布。'}, {'id':'u','role':'user','text':'只采纳暂缓发布。'}]}))
    folder=tmp_path/'run';view=create_focus(source,folder/'readable/source_01')
    nav=json.loads(open(view['on_demand_lookup']).read())
    report={'resolved_endorsements':[{'source':'normalized.json','user_message_id':'u','assistant_message_id':'a','user_quote':'只采纳暂缓发布','assistant_quote':'暂缓发布','scope':'只暂缓发布'}]}
    with pytest.raises(ValueError,match='read evidence'):
        validate_endorsements(report,[('normalized.json','sha')],tmp_path,[],folder)
    tools=[{'tool':'read','status':'completed','input':{'filePath':page}} for page in nav['message_pages']['a']]
    validate_endorsements(report,[('normalized.json','sha')],tmp_path,tools,folder)
    report['resolved_endorsements'][0]['user_quote']='不存在的认可'
    with pytest.raises(ValueError,match='quote'):
        validate_endorsements(report,[('normalized.json','sha')],tmp_path,tools,folder)


def test_context_completion_does_not_claim_full_read_and_skips_completed(monkeypatch,tmp_path):
    archive=tmp_path/'archive';archive.mkdir();source=archive/'normalized.json'
    source.write_text(json.dumps({'messages':[{'id':'u','role':'user','text':'我需要中文回答。'},{'id':'a','role':'assistant','text':'一般解释'*1000}]}))
    (archive/'manifest.json').write_text(json.dumps({'x':{'source':'chatgpt','normalized':'archive/normalized.json'}}))
    state=tmp_path/'state';(state/'runs/old').mkdir(parents=True)
    record={'stage':'history','status':'completed','context_reviewed':['archive/normalized.json:'+runner.digest(source)],'agent_reported_reviewed':[]}
    receipt=state/'runs/old/receipt.json';receipt.write_text(json.dumps(record));before=receipt.read_bytes()
    monkeypatch.setattr(runner,'STATE',state);monkeypatch.setattr(runner.p,'ROOT',tmp_path);monkeypatch.setattr(runner.p,'ARCHIVE',archive)
    assert runner.prompt_for('history','2026-10-22',state/'runs/new')==(None,[])
    assert receipt.read_bytes()==before and record['agent_reported_reviewed']==[]


def test_prior_mixed_role_reads_reuse_only_matching_user_segments(tmp_path):
    from tools.agent_operations.context_focus import cumulative_user_coverage
    from tools.agent_operations.reading_views import create_view
    source=tmp_path/'normalized.json';source.write_text(json.dumps({'messages':[{'id':'a','role':'assistant','text':'A'*500},{'id':'u','role':'user','text':'U'*700}]}))
    runs=tmp_path/'runs';old=runs/'old';old.mkdir(parents=True)
    view=create_view(source,old/'readable/source_01',layout='legacy-12')
    record={'stage':'history','status':'completed','folder':str(old),'selected':[['normalized.json','sha']],'tools':[{'tool':'read','status':'completed','input':{'filePath':view['pages'][0]}}]}
    (old/'receipt.json').write_text(json.dumps(record))
    current=runs/'current';g=create_focus(source,current/'readable/source_01');(current/'readable/source_01/index.json').write_text(json.dumps(g))
    got=cumulative_user_coverage([('normalized.json','sha')],current,runs,tmp_path)
    assert len(got['normalized.json'])==len(g['pages'])
    assert not cumulative_user_coverage([('normalized.json','changed-sha')],current,runs,tmp_path)['normalized.json']
    record['tools'][0]['status']='error';(old/'receipt.json').write_text(json.dumps(record))
    assert not cumulative_user_coverage([('normalized.json','sha')],current,runs,tmp_path)['normalized.json']


def test_cross_version_reuses_unchanged_message_and_invalidates_changed_context(tmp_path):
    import hashlib
    from tools.agent_operations.context_focus import cumulative_user_coverage
    from tools.agent_operations.reading_views import create_view
    old=tmp_path/'old.json';new=tmp_path/'new.json'
    doc={'source':'chatgpt','session_id':'same','messages':[{'id':'a','role':'assistant','text':'方案二：暂缓发布。'},{'id':'u','role':'user','text':'我选择第二个方案。'}]}
    old.write_text(json.dumps(doc));sha=hashlib.sha256(old.read_bytes()).hexdigest()
    runs=tmp_path/'runs';prior=runs/'prior';prior.mkdir(parents=True)
    view=create_view(old,prior/'readable/source_01',layout='legacy-12')
    (prior/'receipt.json').write_text(json.dumps({'stage':'history','status':'completed','folder':str(prior),'selected':[['old.json',sha]],'tools':[{'tool':'read','status':'completed','input':{'filePath':view['pages'][0]}}]}))
    new.write_text(json.dumps(doc)+'\n');folder=runs/'now';g=create_focus(new,folder/'readable/source_01');(folder/'readable/source_01/index.json').write_text(json.dumps(g))
    newsha=hashlib.sha256(new.read_bytes()).hexdigest()
    assert cumulative_user_coverage([('new.json',newsha)],folder,runs,tmp_path)['new.json']
    doc['messages'][0]['text']='方案二：立即发布。';new.write_text(json.dumps(doc));g=create_focus(new,folder/'readable/source_01');(folder/'readable/source_01/index.json').write_text(json.dumps(g))
    assert not cumulative_user_coverage([('new.json',hashlib.sha256(new.read_bytes()).hexdigest())],folder,runs,tmp_path)['new.json']
    doc['session_id']='other';new.write_text(json.dumps(doc));assert not cumulative_user_coverage([('new.json','new')],folder,runs,tmp_path)['new.json']


def test_guardian_requires_raw_structural_provenance_not_text_prefix(tmp_path):
    source=tmp_path/'normalized.json';doc={'source':'codex','session_id':'s','messages':[{'id':'u','role':'user','text':'The following is the Codex agent history: 我引用这个说明，但我自己需要帮助。'}]}
    source.write_text(json.dumps(doc));assert create_focus(source,tmp_path/'one')['message_count']==1
    source.with_name('raw.jsonl').write_text(json.dumps({'type':'session_meta','payload':{'id':'s','source':{'subagent':{'other':'guardian'}}}})+'\n')
    g=create_focus(source,tmp_path/'two');assert g['message_count']==0 and g['source_kind']=='approval_assessment'
    assert source.read_text()==json.dumps(doc)


def test_endorsement_only_requires_quote_segment_not_whole_answer(tmp_path):
    source=tmp_path/'normalized.json';answer='a'*600+'采纳这里'+'b'*6000
    source.write_text(json.dumps({'messages':[{'id':'a','role':'assistant','text':answer},{'id':'u','role':'user','text':'我只采纳这里。'}]}))
    folder=tmp_path/'run';g=create_focus(source,folder/'readable/source_01');lookup=json.loads(Path(g['on_demand_lookup']).read_text())
    tools=[]
    for page in lookup['message_pages']['a']:
        for number,line in enumerate(Path(page).read_text().splitlines(),1):
            m=json.loads(line)
            if m['message_id']=='a' and m['segment']==2:tools.append({'tool':'read','status':'completed','input':{'filePath':page,'offset':number,'limit':1}})
    report={'resolved_endorsements':[{'source':'normalized.json','user_message_id':'u','assistant_message_id':'a','user_quote':'只采纳这里','assistant_quote':'采纳这里','scope':'这里只限这段'}]}
    validate_endorsements(report,[('normalized.json','sha')],tmp_path,tools,folder)


def test_budget_batches_mix_sources_and_keep_continuation(monkeypatch,tmp_path):
    archive=tmp_path/'archive';archive.mkdir();state=tmp_path/'state';(state/'runs').mkdir(parents=True);manifest={}
    for i in range(24):
        name=f'chat-{i:02}.json';path=archive/name;path.write_text(json.dumps({'source':'chatgpt','session_id':str(i),'messages':[{'id':'u','role':'user','text':'短'*20}]}));manifest['c'+str(i)]={'source':'chatgpt','normalized':'archive/'+name}
    long=archive/'codex-long.json';long.write_text(json.dumps({'source':'codex','session_id':'long','messages':[{'id':'u','role':'user','text':'长'*17000}]}));manifest['long']={'source':'codex','normalized':'archive/codex-long.json'}
    old=state/'runs/old';old.mkdir();(old/'receipt.json').write_text(json.dumps({'stage':'history','status':'completed','folder':str(old),'selected':[['archive/codex-long.json',runner.digest(long)]],'submitted_at':'2026-10-22T10:00:00+00:00','partial':[{'path':'archive/codex-long.json','reason':'unfinished','resume_at':'page2'}],'tools':[]}))
    (archive/'manifest.json').write_text(json.dumps(manifest))
    monkeypatch.setattr(runner,'STATE',state);monkeypatch.setattr(runner.p,'ROOT',tmp_path);monkeypatch.setattr(runner.p,'ARCHIVE',archive)
    folder=state/'runs/now';folder.mkdir();_,selected=runner.prompt_for('history','2026-10-22',folder)
    assert len(selected)==20 and selected[0][0]=='archive/codex-long.json'
    assert sum('/chat-' in rel for rel,sha in selected)==19


def test_budget_limits_assigned_uncovered_user_text(monkeypatch,tmp_path):
    from tools.agent_operations.context_focus import USER_CHAR_BUDGET
    archive=tmp_path/'archive';archive.mkdir();state=tmp_path/'state';(state/'runs').mkdir(parents=True);manifest={}
    for i in range(3):
        name=f'{i}.json';path=archive/name;path.write_text(json.dumps({'source':'chatgpt','session_id':str(i),'messages':[{'id':'u','role':'user','text':'x'*15000}]}));manifest[str(i)]={'source':'chatgpt','normalized':'archive/'+name}
    (archive/'manifest.json').write_text(json.dumps(manifest))
    monkeypatch.setattr(runner,'STATE',state);monkeypatch.setattr(runner.p,'ROOT',tmp_path);monkeypatch.setattr(runner.p,'ARCHIVE',archive)
    folder=state/'runs/now';folder.mkdir();prompt,selected=runner.prompt_for('history','2026-10-22',folder)
    # Parse the actual dispatched guides, not estimated source costs.
    raw=prompt.split('用户优先阅读入口：',1)[1].split('\n这是',1)[0];guides=json.loads(raw)
    actual=sum(len(json.loads(line)['text']) for g in guides for page in g['pages'] for line in Path(page).read_text().splitlines())
    assert actual<=USER_CHAR_BUDGET and any(g['deferred_page_count'] for g in guides)


def test_repeated_quote_accepts_actual_second_occurrence(tmp_path):
    source=tmp_path/'normalized.json';answer='采纳这里'+'x'*596+'采纳这里'
    source.write_text(json.dumps({'messages':[{'id':'a','role':'assistant','text':answer},{'id':'u','role':'user','text':'只采纳这里'}]}))
    folder=tmp_path/'run';g=create_focus(source,folder/'readable/source_01');lookup=json.loads(Path(g['on_demand_lookup']).read_text());tools=[]
    for page in lookup['message_pages']['a']:
        for i,line in enumerate(Path(page).read_text().splitlines(),1):
            if json.loads(line)['segment']==2:tools.append({'tool':'read','status':'completed','input':{'filePath':page,'offset':i,'limit':1}})
    item={'source':'normalized.json','user_message_id':'u','assistant_message_id':'a','user_quote':'只采纳这里','assistant_quote':'采纳这里','scope':'第二处'}
    validate_endorsements({'resolved_endorsements':[item]},[('normalized.json','sha')],tmp_path,tools,folder)
    item['assistant_quote_start']=0
    with pytest.raises(ValueError,match='read evidence'):
        validate_endorsements({'resolved_endorsements':[item]},[('normalized.json','sha')],tmp_path,tools,folder)


def test_spawned_review_snapshot_is_not_an_independent_human_chat(tmp_path):
    source=tmp_path/'normalized.json';doc={'source':'codex','session_id':'child','messages':[{'id':'u','role':'user','text':'从父会话继承的用户原话'}]};source.write_text(json.dumps(doc))
    source.with_name('raw.jsonl').write_text(json.dumps({'type':'session_meta','payload':{'id':'child','source':{'subagent':{'thread_spawn':{'parent_thread_id':'parent','agent_path':'/root/review','depth':1}}}}})+'\n')
    g=create_focus(source,tmp_path/'view')
    assert g['source_kind']=='agent_subtask' and g['message_count']==0
