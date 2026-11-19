import json

from tools.agent_operations.reading_views import create_view, cumulative_coverage


def test_page_reads_survive_batch_boundaries(tmp_path):
    source = tmp_path / 'normalized.json'
    source.write_text(json.dumps({'messages': [{'id': 'm', 'role': 'user', 'text': 'x' * 7000}]}))
    selected = [('normalized.json', 'source-version-1')]
    runs = tmp_path / 'runs'
    previous = runs / 'previous'
    old = create_view(source, previous / 'readable/source_01')
    assert len(old['pages']) == 2
    receipt = {'status': 'completed', 'stage': 'history', 'folder': str(previous),
               'selected': selected, 'tools': [{'tool': 'read', 'status': 'completed',
               'input': {'filePath': old['pages'][0]}}]}
    (previous / 'receipt.json').write_text(json.dumps(receipt))
    current = runs / 'current'
    view = create_view(source, current / 'readable/source_01')
    tools = [{'tool': 'read', 'status': 'completed', 'input': {'filePath': view['pages'][1]}}]
    coverage = cumulative_coverage(selected, current, runs, tmp_path, tools)
    assert set(coverage['normalized.json']) == {'page_0001.jsonl', 'page_0002.jsonl'}


def test_different_version_or_failed_tool_cannot_fill_coverage(tmp_path):
    source = tmp_path / 'normalized.json'
    source.write_text(json.dumps({'messages': [{'id': 'm', 'role': 'assistant', 'text': 'x' * 7000}]}))
    runs = tmp_path / 'runs'
    previous = runs / 'previous'
    view = create_view(source, previous / 'readable/source_01')
    receipt = {'status': 'completed', 'stage': 'history', 'folder': str(previous),
               'selected': [('normalized.json', 'old-version')],
               'tools': [{'tool': 'read', 'status': 'completed', 'input': {'filePath': view['pages'][0]}}]}
    (previous / 'receipt.json').write_text(json.dumps(receipt))
    current = runs / 'current'
    create_view(source, current / 'readable/source_01')
    coverage = cumulative_coverage([('normalized.json', 'new-version')], current, runs, tmp_path,
                                   [{'tool': 'read', 'status': 'error', 'input': {'filePath': view['pages'][1]}}])
    assert coverage['normalized.json'] == {}


def test_page_name_cannot_reuse_coverage_across_layouts(tmp_path):
    source = tmp_path / 'normalized.json'
    source.write_text(json.dumps({'messages': [{'id': 'm', 'role': 'user', 'text': 'x' * 14000}]}))
    runs = tmp_path / 'runs'
    prior = runs / 'prior'
    old = create_view(source, prior / 'readable/source_01')
    selected = [('normalized.json', 'same-version')]
    (prior / 'receipt.json').write_text(json.dumps({'stage': 'history', 'status': 'completed',
        'folder': str(prior), 'selected': selected, 'tools': [
            {'tool': 'read', 'status': 'completed', 'input': {'filePath': old['pages'][0]}}]}))
    current = runs / 'current'
    wide = create_view(source, current / 'readable/source_01', layout='wide-v1')
    assert len(wide['pages']) < len(old['pages'])
    assert cumulative_coverage(selected, current, runs, tmp_path)['normalized.json'] == {}
    reads = [{'tool': 'read', 'status': 'completed', 'input': {'filePath': page}}
             for page in wide['pages']]
    assert len(cumulative_coverage(selected, current, runs, tmp_path, reads)['normalized.json']) == len(wide['pages'])
