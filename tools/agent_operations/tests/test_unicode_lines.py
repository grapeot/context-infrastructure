import json
from pathlib import Path

import pytest

from tools.agent_operations.context_focus import create_focus, cumulative_user_coverage
from tools.agent_operations.reading_views import create_view, verify_view


@pytest.mark.parametrize('separator', ['\u0085', '\u2028', '\u2029'])
@pytest.mark.parametrize('layout', ['legacy-12', 'wide-v1'])
def test_unicode_separators_do_not_split_jsonl_records(tmp_path, separator, layout):
    source = tmp_path/'normalized.json'
    text = '原文'+separator+'保留\n真实换行和字面量\\u2028'
    source.write_text(json.dumps({'messages':[{'id':'u', 'role':'user', 'text':text}]}, ensure_ascii=False))
    before = source.read_bytes()
    view = create_view(source, tmp_path/'view', layout=layout)
    verify_view(source, view)
    rows = [json.loads(line) for page in view['pages'] for line in Path(page).read_text().splitlines()]
    assert ''.join(row['text'] for row in rows) == text
    assert len(rows) == 1 and source.read_bytes() == before


def test_focus_and_read_coverage_preserve_unicode_text(tmp_path):
    source = tmp_path/'normalized.json'
    text = '甲\u2028乙\u0085丙\u2029丁'
    source.write_text(json.dumps({'messages':[{'id':'u','role':'user','text':text}]}, ensure_ascii=False))
    folder = tmp_path/'runs/current'
    guide = create_focus(source, folder/'readable/source_01')
    (folder/'readable/source_01/index.json').write_text(json.dumps(guide))
    tools = [{'tool':'read','status':'completed','input':{'filePath':page,'offset':1,'limit':1}}
             for page in guide['pages']]
    covered = cumulative_user_coverage([('normalized.json','sha')], folder, tmp_path/'runs', tmp_path, tools)
    assert set(covered['normalized.json']) == {Path(page).name for page in guide['pages']}
