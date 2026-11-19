import json
from pathlib import Path
from tools.chat_context import search_index as idx


def test_full_text_index_keeps_roles_and_updates_only_current_version(monkeypatch,tmp_path):
    monkeypatch.setattr(idx.p,'ROOT',tmp_path);monkeypatch.setattr(idx.p,'ARCHIVE',tmp_path/'archive')
    f=tmp_path/'one/normalized.json';f.parent.mkdir();f.write_text(json.dumps({'messages':[{'id':'u','role':'user','text':'我住柏林'},{'id':'a','role':'assistant','text':'完整模型回答：水龙头工具和螺母'}]}))
    e={'source':'chatgpt','session_id':'s','title':'工具','normalized':'one/normalized.json'}
    assert idx.refresh([e])['messages']==2
    assert idx.search('水龙头')[0]['role']=='assistant'
    assert idx.search('柏林')[0]['message_id']=='u'
    assert idx.refresh([e])['updated']==0
    second=tmp_path/'two/normalized.json';second.parent.mkdir();second.write_text(json.dumps({'messages':[{'id':'u','role':'user','text':'我现在住慕尼黑'}]}))
    e['normalized']='two/normalized.json';idx.refresh([e])
    assert not idx.search('柏林') and idx.search('慕尼黑')[0]['transcript']=='two/transcript.md'
    assert f.exists()
