import json

from tools.agent_operations.reading_views import create_view, verify_view, source_layout


def test_long_native_read_lines_roundtrip_without_loss(tmp_path):
    text = ('中文🌿\\"\n\x00' + 'x' * 2100) * 40
    document = {'coverage': 'current_branch_text', 'messages': [
        {'id': 'long', 'role': 'assistant', 'text': text},
        {'id': 'empty', 'role': 'user', 'text': ''},
    ]}
    source = tmp_path / 'normalized.json'
    source.write_text(json.dumps(document, ensure_ascii=False, indent=2))
    original = source.read_bytes()
    assert max(map(len, source.read_text().splitlines())) > 2000
    view = create_view(source, tmp_path / 'readable')
    assert len(view['pages']) > 1
    verify_view(source, view)
    assert source.read_bytes() == original
    assert view['metadata']['coverage'] == 'current_branch_text'


def test_empty_snapshot_has_no_invented_messages(tmp_path):
    source = tmp_path / 'normalized.json'
    source.write_text(json.dumps({'coverage': 'compacted', 'messages': []}))
    view = create_view(source, tmp_path / 'readable')
    assert view['pages'] == []
    assert view['message_count'] == 0
    assert view['metadata']['coverage'] == 'compacted'
    verify_view(source, view)


def test_wide_pages_reduce_calls_without_changing_segments(tmp_path):
    source = tmp_path / 'normalized.json'
    source.write_text(json.dumps({'messages': [{'id': 'm', 'role': 'user',
        'text': ('中文🌿\\"\n\x00 abc' * 2500)}]}))
    old = create_view(source, tmp_path / 'old')
    wide = create_view(source, tmp_path / 'wide', layout='wide-v1')
    verify_view(source, wide)
    assert len(wide['pages']) < len(old['pages'])
    assert ''.join(open(f).read() for f in old['pages']) == ''.join(open(f).read() for f in wide['pages'])
    assert all(len(open(f).read()) <= 9000 and len(open(f,'rb').read()) < 24000 for f in wide['pages'])


def test_existing_version_keeps_original_page_layout(tmp_path):
    runs = tmp_path / 'runs'
    previous = runs / 'prior'
    guide = previous / 'readable/source_01/index.json'
    guide.parent.mkdir(parents=True)
    guide.write_text(json.dumps({'pages': []}))
    (previous/'receipt.json').write_text(json.dumps({'stage':'history','status':'submitted',
        'folder':str(previous),'selected':[['source.json','old-version']]}))
    assert source_layout('source.json','old-version',runs) == 'legacy-12'
    assert source_layout('source.json','new-version',runs) == 'wide-v1'
    guide.write_text(json.dumps({'pages': [],'page_layout':'wide-v1'}))
    assert source_layout('source.json','old-version',runs) == 'wide-v1'
