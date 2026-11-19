import json
from pathlib import Path
from tools.agent_operations.attachment_recovery import references, restore_asset


def test_only_structural_refs_current_branch_or_explicit_gap_are_used():
    raw={'current_node':'a','mapping':{'a':{'parent':'u','message':{'content':{'asset_pointer':'file-service://file-one'}}},'u':{'parent':None,'message':{'metadata':{'attachments':[{'id':'file_two','size':3,'name':'x'}]}}},'other':{'message':{'content':{'asset_pointer':'file-service://file-secret'}}}}}
    rows=references(raw,{'messages':[]},'')
    assert {x['id'] for x in rows}=={'file-one','file_two'}
    assert next(x for x in rows if x['id']=='file_two')['expected_sizes']==[3]
    assert references({'mapping':{}},{'messages':[{'id':'u','text':'quoted file-fake'}]},'file-fake')==[]


def test_exact_copy_size_mismatch_not_sent_to_model(tmp_path):
    source=tmp_path/'file-one.dat';source.write_text('原始文本')
    asset={'id':'file-one','expected_sizes':[999],'messages':['u'],'names':['private.txt']}
    result=restore_asset(asset,source,tmp_path/'recovered',tmp_path)
    assert result['status']=='size_mismatch_needs_review' and not result['files']
    assert source.read_text()=='原始文本'


def test_large_text_is_losslessly_paged(tmp_path):
    source=tmp_path/'file-one.dat';text='连续长行测试'*10000;source.write_text(text)
    asset={'id':'file-one','expected_sizes':[source.stat().st_size],'messages':['u'],'names':[]}
    result=restore_asset(asset,source,tmp_path/'recovered',tmp_path)
    restored=''.join(json.loads(line)['text'] for f in result['files'] for line in (tmp_path/f['path']).read_text().splitlines())
    assert restored==text
    assert len(result['files'])>4


def test_unreadable_local_asset_remains_in_registered_unresolved(tmp_path):
    from tools.agent_operations.attachment_recovery import recover
    export=tmp_path/'export';export.mkdir();(export/'conversation_asset_file_names.json').write_text('{}')
    (export/'file-good.dat').write_text('已有原文');(export/'file-bad.dat').write_text('大小不匹配')
    archive=tmp_path/'archive';archive.mkdir();normalized=archive/'normalized.json';normalized.write_text(json.dumps({'session_id':'s','messages':[{'id':'u','role':'user','text':'附件'}]}))
    (archive/'raw.json').write_text(json.dumps({'mapping':{'u':{'message':{'metadata':{'attachments':[{'id':'file-good'},{'id':'file-bad','size':999}]}}}}}))
    session={'source':'chatgpt','session_id':'s','normalized':'archive/normalized.json','context_complete':False,'gap_kind':'media','reason':'附件缺失','resume_at':'补附件'}
    state=tmp_path/'state';report=recover(tmp_path,export,state,{'sessions':[session]},True)
    registry=json.loads((state/'recovered-evidence.json').read_text());entry=next(iter(registry['sources'].values()))
    assert entry['files']
    assert any(x['id']=='file-bad' and x['status']=='size_mismatch_needs_review' for x in entry['unresolved'])


def test_original_audio_reuses_only_same_message_inbound_transcription(tmp_path):
    import wave
    from tools.agent_operations.attachment_recovery import recover
    export=tmp_path/'export';export.mkdir();(export/'conversation_asset_file_names.json').write_text('{}')
    with wave.open(str(export/'file-audio.dat'),'wb') as out:
        out.setnchannels(1);out.setsampwidth(2);out.setframerate(16000);out.writeframes(b'\x00\x00'*100)
    size=(export/'file-audio.dat').stat().st_size
    archive=tmp_path/'archive';archive.mkdir();(archive/'normalized.json').write_text(json.dumps({'session_id':'s','messages':[{'id':'u','role':'user','text':'audio'}]}))
    message={'author':{'role':'user'},'content':{'parts':[{'audio_asset_pointer':{'asset_pointer':'sediment://file-audio','size_bytes':size}}, {'content_type':'audio_transcription','direction':'in','text':'已有的用户转写'}]}}
    (archive/'raw.json').write_text(json.dumps({'mapping':{'u':{'message':message}}}))
    session={'source':'chatgpt','session_id':'s','normalized':'archive/normalized.json','context_complete':False,'gap_kind':'media','reason':'缺原音','resume_at':'恢复原音'}
    report=recover(tmp_path,export,tmp_path/'state',{'sessions':[session]},True)
    asset=report['sessions'][0]['assets'][0]
    assert asset['status']=='restored_readable' and asset['existing_transcriptions'][0]['text']=='已有的用户转写'
    message['content']['parts'][1]['direction']='out'
    (archive/'raw.json').write_text(json.dumps({'mapping':{'u':{'message':message}}}))
    report=recover(tmp_path,export,tmp_path/'state2',{'sessions':[session]},True)
    assert report['sessions'][0]['assets'][0]['status']=='restored_needs_transcription'
