import hashlib
import json
from tools.agent_operations.progress import build_progress
from tools.agent_operations.context_focus import create_focus


def test_text_coverage_is_separate_from_missing_media_and_versions(tmp_path):
    source=tmp_path/'archive/s.json';source.parent.mkdir()
    source.write_text(json.dumps({'source':'chatgpt','session_id':'s','title':'sample','messages':[{'id':'u','role':'user','text':'看图片'}]}))
    rel='archive/s.json';sha=hashlib.sha256(source.read_bytes()).hexdigest()
    folder=tmp_path/'state/runs/one';guide=create_focus(source,folder/'readable/source_01')
    (folder/'readable/source_01/index.json').write_text(json.dumps(guide))
    receipt={'stage':'history','status':'completed','processing_profile':'user-context-on-demand-v2','folder':str(folder),'completed_at':'2026-10-23T00:00:00+00:00','selected':[[rel,sha]],'partial':[{'path':rel,'reason':'全部user文字已检查，缺原图','blocked':True}],'verified_page_coverage':{rel:{'page_0001.jsonl':['verified-run']}}}
    rp=folder/'receipt.json';rp.write_text(json.dumps(receipt));before=rp.read_bytes()
    manifest=source.parent/'manifest.json';manifest.write_text(json.dumps({'s':{'source':'chatgpt','normalized':rel}}))
    report=build_progress(tmp_path,source.parent,tmp_path/'state')
    item=report['sessions'][0]
    assert item['context_complete'] is False
    assert item['user_text_read_complete'] is True
    assert item['gap_kind']=='media'
    assert report['counts']['chatgpt']['user_text_read_media_pending']==1
    assert rp.read_bytes()==before
    source.write_text(source.read_text()+' ')
    item=build_progress(tmp_path,source.parent,tmp_path/'state')['sessions'][0]
    assert item['user_text_read_complete'] is False
    assert item['gap_kind']=='unassessed'


def test_missing_native_coverage_cannot_be_counted_as_text_done(tmp_path):
    test_text_coverage_is_separate_from_missing_media_and_versions(tmp_path)
    source=tmp_path/'archive/s.json';source.write_text(source.read_text().rstrip())
    rp=tmp_path/'state/runs/one/receipt.json';r=json.loads(rp.read_text());r['verified_page_coverage']={};rp.write_text(json.dumps(r))
    item=build_progress(tmp_path,source.parent,tmp_path/'state')['sessions'][0]
    assert item['user_text_read_complete'] is False
    assert item['gap_kind']=='media'


def test_guide_must_reconstruct_all_original_user_text(tmp_path):
    test_text_coverage_is_separate_from_missing_media_and_versions(tmp_path)
    source=tmp_path/'archive/s.json';source.write_text(source.read_text().rstrip())
    folder=tmp_path/'state/runs/one/readable/source_01'
    page=next((folder/'users').glob('page_*.jsonl'));row=json.loads(page.read_text());row['text']='截断的不同文字';page.write_text(json.dumps(row)+'\n')
    item=build_progress(tmp_path,source.parent,tmp_path/'state')['sessions'][0]
    assert item['user_text_read_complete'] is False


def test_missing_page_file_is_evidence_gap_not_attachment(tmp_path):
    test_text_coverage_is_separate_from_missing_media_and_versions(tmp_path)
    source=tmp_path/'archive/s.json';source.write_text(source.read_text().rstrip())
    rp=tmp_path/'state/runs/one/receipt.json';r=json.loads(rp.read_text());r['partial'][0]['reason']='分页文件缺失，阅读证据不足';rp.write_text(json.dumps(r))
    item=build_progress(tmp_path,source.parent,tmp_path/'state')['sessions'][0]
    assert item['gap_kind']=='evidence'
    assert item['context_complete'] is False


def test_only_completed_receipts_advance_context_completion(tmp_path):
    test_text_coverage_is_separate_from_missing_media_and_versions(tmp_path)
    source=tmp_path/'archive/s.json';source.write_text(source.read_text().rstrip())
    rp=tmp_path/'state/runs/one/receipt.json';r=json.loads(rp.read_text());r['context_reviewed']=[r['selected'][0][0]+':'+r['selected'][0][1]]
    r['status']='submitted';rp.write_text(json.dumps(r))
    item=build_progress(tmp_path,source.parent,tmp_path/'state')['sessions'][0]
    assert item['context_complete'] is False and item['user_text_read_complete'] is False
    r['status']='completed';rp.write_text(json.dumps(r))
    item=build_progress(tmp_path,source.parent,tmp_path/'state')['sessions'][0]
    assert item['context_complete'] is True and item['facet']=='context_complete'


def test_doc_attachment_without_space_before_chinese(tmp_path):
    test_text_coverage_is_separate_from_missing_media_and_versions(tmp_path)
    source=tmp_path/'archive/s.json';source.write_text(source.read_text().rstrip())
    rp=tmp_path/'state/runs/one/receipt.json';r=json.loads(rp.read_text());r['partial'][0]['reason']='简历.doc只有元数据，缺正文';rp.write_text(json.dumps(r))
    item=build_progress(tmp_path,source.parent,tmp_path/'state')['sessions'][0]
    assert item['gap_kind']=='media'


def test_automatic_approval_is_not_counted_as_personal_chat(tmp_path):
    test_text_coverage_is_separate_from_missing_media_and_versions(tmp_path)
    source=tmp_path/'archive/s.json';doc=json.loads(source.read_text());doc['source']='codex';source.write_text(json.dumps(doc))
    source.with_name('raw.jsonl').write_text(json.dumps({'type':'session_meta','payload':{'id':'s','source':{'subagent':{'other':'guardian'}}}})+'\n')
    (source.parent/'manifest.json').write_text(json.dumps({'s':{'source':'codex','normalized':'archive/s.json'}}))
    report=build_progress(tmp_path,source.parent,tmp_path/'state')
    assert not report['sessions']
    assert report['counts']['codex']['excluded_automation']==1
    assert report['counts']['codex']['total']==0
