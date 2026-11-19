import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tools.agent_operations import runner
from tools.agent_operations.context_focus import create_focus, prompt_for_history
from tools.agent_operations.history_queue import retry_schedule, idle_result


def test_gaps_do_not_fill_batch_while_fresh_history_waits(tmp_path, monkeypatch):
    root = tmp_path
    archive = root/'archive'
    archive.mkdir()
    state = root/'state'
    old = state/'runs/old'
    old.mkdir(parents=True)
    manifest = {}
    for i in range(24):
        path = archive/f'{i:02}.json'
        path.write_text(json.dumps({'source':'chatgpt', 'session_id':str(i),
            'messages':[{'id':'u', 'role':'user',
                         'text':'这个附件' if i < 20 else '待筛选的新资料'}]}))
        manifest[str(i)] = {'source':'chatgpt', 'normalized':str(path.relative_to(root))}
    selected, partial, tools = [], [], []
    covered = {}
    for i in range(20):
        relative = f'archive/{i:02}.json'
        selected.append((relative, runner.digest(root/relative)))
        folder = old/'readable'/f'source_{i+1:02d}'
        guide = create_focus(root/relative, folder)
        (folder/'index.json').write_text(json.dumps(guide))
        covered[relative] = {Path(page).name:['prior'] for page in guide['pages']}
        partial.append({'path':relative, 'reason':'附件缺失', 'resume_at':'保留附件待补'})
        tools.extend({'tool':'read', 'status':'completed', 'input':{'filePath':page}}
                     for page in guide['pages'])
    stamp = datetime.now(timezone.utc).isoformat()
    receipt = old/'receipt.json'
    receipt.write_text(json.dumps({'stage':'history', 'status':'completed',
        'processing_profile':'user-context-on-demand-v2', 'folder':str(old),
        'submitted_at':stamp, 'completed_at':stamp, 'selected':selected,
        'partial':partial, 'verified_page_coverage':covered, 'tools':tools}))
    original_receipt = receipt.read_bytes()
    (archive/'manifest.json').write_text(json.dumps(manifest))
    monkeypatch.setattr(runner, 'STATE', state)
    monkeypatch.setattr(runner.p, 'ROOT', root)
    monkeypatch.setattr(runner.p, 'ARCHIVE', archive)
    folder = state/'runs/new'
    folder.mkdir()
    _, got = prompt_for_history(runner, '2026-10-22', folder)
    assert len(got) == 4
    assert all(rel not in dict(selected) for rel, _ in got)
    queue = json.loads((state/'history-queue.json').read_text())
    assert len(queue['deferred']) == 20 and queue['ready'] == 4
    assert receipt.read_bytes() == original_receipt
    # New source evidence changes the SHA, so it must not inherit the old gap's delay.
    source = archive/'00.json'
    source.write_text(source.read_text()+'\n')
    next_folder = state/'runs/new-version'
    next_folder.mkdir()
    _, next_selected = prompt_for_history(runner, '2026-10-22', next_folder)
    assert len(next_selected) == 5
    assert ('archive/00.json', runner.digest(source)) in next_selected


def test_backoff_progress_expiry_versions_and_cap(tmp_path):
    now = datetime(2026, 10, 22, 12, tzinfo=timezone.utc)
    records = []
    for i in range(7):
        folder = tmp_path/str(i)
        guide = folder/'readable/source_01/index.json'
        guide.parent.mkdir(parents=True)
        guide.write_text(json.dumps({'pages':['page_0001.jsonl','page_0002.jsonl']}))
        stamp = (now + timedelta(minutes=i)).isoformat()
        records.append({'stage':'history','status':'completed', 'folder':str(folder),
            'completed_at':stamp, 'selected':[['s.json','sha']],
            'processing_profile':'user-context-on-demand-v2',
            'verified_page_coverage':{'s.json':{'page_0001.jsonl':[], 'page_0002.jsonl':[]}},
            'partial':[{'path':'s.json','reason':'missing attachment','resume_at':'keep gap'}]})
    for n, hours in enumerate([1,2,4,8,16,24,24], 1):
        state = retry_schedule(records[:n], now=now + timedelta(minutes=n))['s.json:sha']
        assert state['deferred'] and state['blocked_attempts'] == n
        assert datetime.fromisoformat(state['retry_after']) == now + timedelta(minutes=n-1,hours=hours)
        assert state['resume_at'] == 'keep gap'
    assert not retry_schedule(records, now=now+timedelta(days=2))['s.json:sha']['deferred']
    assert 's.json:new-sha' not in retry_schedule(records, now=now)
    records[-1]['context_reviewed']=['s.json:sha']
    assert 's.json:sha' not in retry_schedule(records, now=now)


def test_genuine_page_progress_keeps_long_continuation_ready(tmp_path):
    now = datetime(2026,10,22,12,tzinfo=timezone.utc)
    records=[]
    for i in range(3):
        folder=tmp_path/str(i); guide=folder/'readable/source_01/index.json'
        guide.parent.mkdir(parents=True);guide.write_text(json.dumps({'pages':[f'page_{j}.jsonl' for j in range(4)]}))
        records.append({'stage':'history','status':'completed','completed_at':now.isoformat(),
            'folder':str(folder),'processing_profile':'user-context-on-demand-v2',
            'selected':[['s','sha']], 'partial':[{'path':'s','reason':'more pages'}],
            'verified_page_coverage':{'s':{f'page_{j}.jsonl':[] for j in range(i+1)}}})
        assert not retry_schedule(records,now=now)['s:sha']['deferred']
    records[-1]['verified_page_coverage']=records[-2]['verified_page_coverage']
    assert retry_schedule(records,now=now)['s:sha']['deferred']


def test_only_deferred_sources_wait_without_claiming_completion():
    result = idle_result({'deferred':[
        {'retry_after':'2026-10-23T11:00:00+00:00'},
        {'retry_after':'2026-10-23T10:00:00+00:00'}]})
    assert result['status'] == 'waiting_for_sources'
    assert result['deferred_sources'] == 2
    assert result['next_retry_at'] == '2026-10-23T10:00:00+00:00'
    assert idle_result({'deferred':[]})['status'] == 'no_pending_sources'


def test_runner_returns_waiting_without_submitting_empty_model_job(tmp_path, monkeypatch):
    state = tmp_path/'state'
    (state/'runs').mkdir(parents=True)
    memory = tmp_path/'OBSERVATIONS.md'
    memory.write_text('unchanged memory')
    (state/'history-queue.json').write_text(json.dumps({'deferred':[
        {'retry_after':'2026-10-23T10:00:00+00:00'}]}))
    monkeypatch.setattr(runner, 'STATE', state)
    monkeypatch.setattr(runner, 'CANONICAL', memory)
    monkeypatch.setattr(runner.b, 'STATE', state)
    monkeypatch.setattr(runner, 'client', lambda: None)
    monkeypatch.setattr(runner, 'prompt_for', lambda *args: (None, []))
    def unexpected_submit(*args, **kwargs):
        raise AssertionError('No ready source should submit no model job')
    monkeypatch.setattr(runner, 'submit_job', unexpected_submit)
    assert runner.run('history')['status'] == 'waiting_for_sources'
    assert memory.read_text() == 'unchanged memory'


def test_explicit_missing_evidence_defers_on_first_attempt_without_read_coverage(tmp_path):
    now = datetime(2026, 10, 22, 12, tzinfo=timezone.utc)
    record = {'stage':'history', 'status':'completed', 'folder':str(tmp_path),
              'completed_at':now.isoformat(), 'selected':[['s','sha']],
              'partial':[{'path':'s', 'reason':'original media unavailable', 'blocked':True}]}
    assert retry_schedule([record], now=now)['s:sha']['deferred']
    record['partial'][0]['blocked'] = False
    assert not retry_schedule([record], now=now)['s:sha']['deferred']


def test_exhausted_media_gap_does_not_retry_model_on_elapsed_time(tmp_path):
    folder=tmp_path/'run';guide=folder/'readable/source_01/index.json';guide.parent.mkdir(parents=True)
    guide.write_text(json.dumps({'pages':['page_0001.jsonl']}))
    record={'stage':'history','status':'completed','folder':str(folder),
            'processing_profile':'user-context-on-demand-v2','completed_at':'2026-10-20T00:00:00+00:00',
            'selected':[['s','sha']], 'partial':[{'path':'s','reason':'用户文字已核，缺原图','blocked':True}],
            'verified_page_coverage':{'s':{'page_0001.jsonl':['evidence']}}}
    queue=retry_schedule([record],now=datetime(2026,10,23,tzinfo=timezone.utc))['s:sha']
    assert queue['awaiting_source_change'] and queue['deferred']
    assert idle_result({'deferred':[queue]})['next_retry_at'] is None
    record['partial'][0]['reason']='尚有文字筛选证据待补'
    assert not retry_schedule([record],now=datetime(2026,10,23,tzinfo=timezone.utc))['s:sha']['deferred']


def test_mentioning_checked_media_does_not_park_executable_context_work(tmp_path):
    folder=tmp_path/'run';guide=folder/'readable/source_01/index.json';guide.parent.mkdir(parents=True)
    guide.write_text(json.dumps({'pages':['page_0001.jsonl']}))
    record={'stage':'history','status':'completed','folder':str(folder),
            'processing_profile':'user-context-on-demand-v2','completed_at':'2026-10-20T00:00:00+00:00',
            'selected':[['s','sha']], 'partial':[{'path':'s','reason':'用户文字已读，图片已检查，仍需回读 assistant 前文核对明确采纳范围','blocked':False}],
            'verified_page_coverage':{'s':{'page_0001.jsonl':['evidence']}}}
    state=retry_schedule([record],now=datetime(2026,10,23,tzinfo=timezone.utc))['s:sha']
    assert not state['awaiting_source_change'] and not state['deferred']
    record['partial'][0]['blocked']=True
    record['partial'][0]['resume_at']='继续回读已有前文，补齐明确采纳依据'
    assert not retry_schedule([record],now=datetime(2026,10,23,tzinfo=timezone.utc))['s:sha']['awaiting_source_change']


def test_readable_transcript_work_is_not_parked_with_missing_audio(tmp_path):
    folder=tmp_path/'run';guide=folder/'readable/source_01/index.json';guide.parent.mkdir(parents=True)
    guide.write_text(json.dumps({'pages':['page_0001.jsonl']}))
    record={'stage':'history','status':'completed','folder':str(folder),
            'processing_profile':'user-context-on-demand-v2','completed_at':'2026-10-20T00:00:00+00:00',
            'selected':[['s','sha']], 'partial':[{'path':'s','reason':'原音频缺失，但仍有raw可读转写待筛选','resume_at':'先读raw转录，取得原音后补音频','blocked':False}],
            'verified_page_coverage':{'s':{'page_0001.jsonl':['evidence']}}}
    state=retry_schedule([record],now=datetime(2026,10,23,tzinfo=timezone.utc))['s:sha']
    assert not state['awaiting_source_change']
