import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.chat_context import background as b
from tools.chat_context import pipeline as p


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patches = [patch.object(p, 'ROOT', self.root),
                        patch.object(p, 'ARCHIVE', self.root / 'archive'),
                        patch.object(p, 'MEMORY', self.root / 'memory'),
                        patch.object(b, 'STATE', self.root / 'state')]
        for x in self.patches: x.start()

    def tearDown(self):
        for x in reversed(self.patches): x.stop()
        self.temp.cleanup()

    def test_codex_exclusion_keeps_session_out_of_both_archive_paths(self):
        excluded = '11111111-1111-1111-1111-111111111111'
        included = '22222222-2222-2222-2222-222222222222'
        roots = [self.root / name for name in ('sessions', 'archived_sessions')]
        for root, sid in zip(roots, (excluded, included)):
            root.mkdir()
            (root / f'rollout-2026-01-01T10-00-00-{sid}.jsonl').write_text('{}\n')
        b.STATE.mkdir()
        (b.STATE / 'codex-exclusions.json').write_text(json.dumps({'session_ids': [excluded]}))

        def verify_export_scope(command, **kwargs):
            visible = list(Path(command[-1]).rglob('rollout-*.jsonl'))
            self.assertEqual(len(visible), 1)
            self.assertTrue(visible[0].is_symlink())
            self.assertIn(included, visible[0].name)
            return SimpleNamespace(returncode=0, stdout=b'', stderr=b'')

        with patch.object(b.subprocess, 'run', side_effect=verify_export_scope), \
             patch.object(p, 'codex', return_value=({'session_id': included, 'messages': []}, b'')) as parse, \
             patch.object(p, 'archive_records', return_value=[{'normalized': 'archive/item.json', 'version': '1'}]):
            report = b.sync_codex(roots)
        parse.assert_called_once_with(next(roots[1].glob('*.jsonl')))
        self.assertEqual((report['excluded'], report['scanned'], report['changed']), (1, 1, 1))

    def test_discovery_merge_requeues_updated_chat_without_claiming_global_coverage(self):
        b.discover([dict(id='id-1', kind='chatgpt', title='一', updatedAt=1)])
        db = p.read(b.STATE / 'chatgpt.json')
        db['sessions']['id-1']['status'] = 'captured'
        p.write(b.STATE / 'chatgpt.json', p.encode(db))
        b.discover([dict(id='id-1', kind='chatgpt', title='一', updatedAt=1)])
        self.assertEqual(b.chatgpt_next(5)['pending'], 0)
        b.discover([dict(id='id-1', kind='chatgpt', title='一', updatedAt=2),
                    dict(id='codex-1', kind='codex', title='非ChatGPT')])
        queued = b.chatgpt_next(5)
        self.assertEqual(queued['pending'], 1)
        self.assertEqual(queued['known'], 1)
        self.assertFalse(queued['discovery_complete'])

    def test_batch_resumes_untouched_ids_and_skips_gaps_in_same_run(self):
        b.discover([dict(id=str(i), updatedAt=50-i) for i in range(12)])
        def batch(run):
            return [item['id'] for item in b.chatgpt_batch(run)['sessions']]
        self.assertEqual(batch('first'), list('01234'))
        b.mark_chatgpt('0', 'partial', 'missing attachment', 'first')
        for sid in '1234':
            b.mark_chatgpt(sid, 'failed', 'page unavailable', 'first')
        b.discover([dict(id='new')])
        self.assertEqual(batch('first'), list('56789'))
        b.mark_chatgpt('5', 'partial', 'image pending', 'first')
        self.assertEqual(batch('second'), ['6', '7', '8', '9', '10'])
        while ids := batch('second'):
            for sid in ids:
                b.mark_chatgpt(sid, 'partial', 'gap', 'second')
        self.assertEqual(b.chatgpt_batch('second')['remaining'], 0)

    def test_missing_or_older_discovery_timestamp_preserves_export_baseline(self):
        b.discover([dict(id='x', title='导出基线', updatedAt=10)])
        db = p.read(b.STATE / 'chatgpt.json')
        db['sessions']['x']['status'] = 'captured'
        p.write(b.STATE / 'chatgpt.json', p.encode(db))
        b.discover([dict(id='x', title='网页没有时间')])
        b.discover([dict(id='x', title='应用旧时间', updatedAt=9)])
        row = p.read(b.STATE / 'chatgpt.json')['sessions']['x']
        self.assertEqual(row['updatedAt'], 10)
        self.assertEqual(row['status'], 'captured')
        b.discover([dict(id='x', title='确有新活动', updatedAt=11)])
        self.assertEqual(b.chatgpt_next(1)['pending'], 1)

    def test_failure_retains_retry_item(self):
        b.discover([dict(id='id-1', title='一')])
        b.mark_chatgpt('id-1', 'needs_login', '需要本人验证')
        queue = b.chatgpt_next(5)
        self.assertEqual(queue['pending'], 1)
        self.assertEqual(queue['deferred'], 1)
        self.assertEqual(queue['sessions'], [])
        item = b.state_read('chatgpt.json', {})['sessions']['id-1']
        self.assertEqual(item['attempts'], 1)
        self.assertEqual(item['status'], 'needs_login')

    def test_export_import_reconciles_partial_and_preserves_newer_retry(self):
        raw = dict(id='x', title='导出会话', update_time=10, current_node='u', mapping={
            'u': {'parent': None, 'message': {'id': 'm', 'author': {'role': 'user'},
                                           'content': {'parts': ['原文']}}}})
        f = self.root / 'conversations.json'; p.write(f, p.encode([raw]))
        b.discover([dict(id='x', title='网页', updatedAt=10), dict(id='outside', title='导出后新增')])
        b.mark_chatgpt('x', 'partial', '历史未加载')
        b.import_chatgpt_export(f)
        db = b.state_read('chatgpt.json', {})
        self.assertEqual(db['sessions']['x']['status'], 'captured')
        self.assertEqual(db['sessions']['x']['capture_method'], 'account_export')
        self.assertNotIn('reason', db['sessions']['x'])
        self.assertEqual(db['sessions']['outside']['status'], 'pending')
        self.assertFalse(db['discovery_complete'])
        b.discover([dict(id='x', title='较新', updatedAt=20)])
        b.import_chatgpt_export(f)
        self.assertEqual(b.state_read('chatgpt.json', {})['sessions']['x']['status'], 'pending')
        self.assertEqual(len(list(p.ARCHIVE.rglob('raw.json'))), 1)

    def test_large_messages_are_chunked_without_losing_text_or_forging_ids(self):
        document = dict(source='chatgpt', session_id='x', title='大对话',
                        messages=[dict(id='actual-id', role='assistant', text='长文本' * 50000)])
        entry = p.archive_records({'x': (document, p.encode(document).encode())})[0]
        pieces = b.chunks(entry, 80, max_chars=10000)
        contents = [p.read(p.ROOT / x['normalized']) for x in pieces]
        self.assertEqual(''.join(c['messages'][0]['text'] for c in contents), document['messages'][0]['text'])
        self.assertTrue(all(c['messages'][0]['id'] == 'actual-id' for c in contents))
        self.assertEqual(len({x['version'] for x in pieces}), len(pieces))
        self.assertTrue(all((p.ROOT / x['normalized']).with_name('transcript.md').exists() for x in pieces))

    def test_processing_hold_keeps_raw_but_excludes_model_queue_until_released(self):
        document = dict(source='chatgpt', session_id='x', title='私有导出',
                        messages=[dict(id='m', role='user', text='原文')])
        entry = p.archive_records({'x': (document, p.encode(document).encode())})[0]
        p.write(b.STATE / 'model-processing-holds.json', p.encode({
            'entries': {'chatgpt:x': entry['version']}}))
        queue = b.prepare_next(1, 80)
        self.assertEqual(queue['held_sessions'], 1)
        self.assertEqual(queue['pending_chunks'], 0)
        self.assertIsNone(queue['batch'])
        self.assertTrue((p.ROOT / entry['normalized']).exists())
        p.write(b.STATE / 'model-processing-holds.json', p.encode({'entries': {}}))
        self.assertEqual(b.prepare_next(1, 80)['pending_chunks'], 1)

    def test_source_snapshot_immutable_on_same_capture(self):
        data = dict(session_id='live-1', title='测试', source_url='https://chatgpt.com/c/live-1',
                    capture_method='browser_dom', messages=[dict(id='m', role='user', text='保留')])
        f = self.root / 'capture.json'; p.write(f, p.encode(data))
        self.assertEqual(b.ingest_capture(f)['status'], 'imported')
        self.assertEqual(b.ingest_capture(f)['status'], 'unchanged')
        self.assertEqual(len(list(p.ARCHIVE.rglob('raw.json'))), 1)

    def test_partial_capture_clears_stale_failure_without_claiming_complete(self):
        b.discover([dict(id='x', title='test')])
        b.mark_chatgpt('x', 'failed', 'verification pending')
        data = dict(session_id='x', title='test', source_url='https://chatgpt.com/c/x',
                    capture_method='browser_dom', messages=[dict(id='m', role='user', text='body')])
        f = self.root / 'capture.json'; p.write(f, p.encode(data))
        b.ingest_capture(f, source_text_only=True)
        row = b.state_read('chatgpt.json', {})['sessions']['x']
        self.assertNotIn('retry_after', row)
        self.assertNotIn('reason', row)
        self.assertEqual(row['status'], 'partial')
        self.assertEqual(row['consecutive_failures'], 0)
        b.mark_chatgpt('x', 'partial', 'earlier messages missing')
        row = b.state_read('chatgpt.json', {})['sessions']['x']
        self.assertEqual(row['consecutive_failures'], 0)
        self.assertNotIn('retry_after', row)

    def test_waiting_recovers_at_90_seconds_without_archive_completion(self):
        b.discover([dict(id='x', title='test')])
        for seconds in (0, 30):
            with patch.object(b, 'now', return_value=f'2026-11-04T10:00:{seconds:02d}+00:00'):
                row = b.observe_browser('x', 'waiting', 'run1', 'loading', 'browser:tab')
                self.assertEqual(row['status'], 'pending')
                self.assertEqual(row['attempts'], 0)
        with patch.object(b, 'now', return_value='2026-11-04T10:01:30+00:00'):
            with self.assertRaises(ValueError):
                b.observe_browser('x', 'blocked', 'run1', 'still loading')
            row = b.observe_browser('x', 'readable', 'run1', 'actual message body')
        self.assertEqual(row['status'], 'pending')
        self.assertEqual(row['browser']['state'], 'readable')
        self.assertNotIn('retry_after', row)

    def test_blocked_at_180_seconds_counts_once_then_retained_page_recovers(self):
        b.discover([dict(id='x', title='test')])
        with patch.object(b, 'now', return_value='2026-11-04T10:00:00+00:00'):
            b.observe_browser('x', 'waiting', 'run1', 'loading', 'browser:tab')
        with patch.object(b, 'now', return_value='2026-11-04T10:03:00+00:00'):
            first = b.observe_browser('x', 'blocked', 'run1', 'still loading')
            again = b.observe_browser('x', 'blocked', 'run1', 'final recheck loading')
        self.assertEqual(first['retry_after'], again['retry_after'])
        self.assertEqual(again['consecutive_failures'], 1)
        self.assertEqual(again['attempts'], 1)
        self.assertEqual(b.chatgpt_next(5)['deferred'], 1)
        row = b.observe_browser('x', 'readable', 'run2', 'retained page has body')
        self.assertEqual(row['status'], 'pending')
        self.assertEqual(row['browser']['tab'], 'browser:tab')
        self.assertNotIn('retry_after', row)
        self.assertEqual(row['consecutive_failures'], 0)
        events = [json.loads(line) for line in (b.STATE / 'collection-events.jsonl').read_text().splitlines()]
        self.assertEqual(events[-1]['previous']['status'], 'failed')

    def test_legacy_attempt_count_does_not_inflate_new_failure_backoff(self):
        b.discover([dict(id='x', title='test')])
        db = b.state_read('chatgpt.json', {})
        db['sessions']['x']['attempts'] = 90
        p.write(b.STATE / 'chatgpt.json', p.encode(db))
        row = b.mark_chatgpt('x', 'failed', 'network error', 'run1')
        self.assertEqual(row['consecutive_failures'], 1)
        self.assertEqual(row['attempts'], 91)
        row2 = b.mark_chatgpt('x', 'failed', 'repeat', 'run1')
        self.assertEqual(row2['attempts'], 91)
        self.assertEqual(row2['retry_after'], row['retry_after'])

    def test_readable_preserves_unresolved_content_gap(self):
        b.discover([dict(id='x', title='test')])
        b.mark_chatgpt('x', 'partial', 'attachment missing')
        row = b.observe_browser('x', 'readable', 'run1', 'message body visible')
        self.assertEqual(row['status'], 'partial')
        self.assertEqual(row['reason'], 'attachment missing')

    def test_same_run_reblock_restores_retry_without_counting_twice(self):
        b.discover([dict(id='x', title='test')])
        first = b.mark_chatgpt('x', 'failed', 'network failure', 'run1')
        b.observe_browser('x', 'readable', 'run1', 'body visible')
        row = b.mark_chatgpt('x', 'failed', 'network failed again', 'run1')
        self.assertEqual(row['attempts'], first['attempts'])
        self.assertEqual(row['retry_after'], first['retry_after'])
        self.assertEqual(row['consecutive_failures'], 1)

    def test_content_gap_survives_intervening_browser_failure(self):
        b.discover([dict(id='x', title='test')])
        b.mark_chatgpt('x', 'partial', 'attachment missing')
        b.mark_chatgpt('x', 'failed', 'verification blocked', 'run1')
        row = b.observe_browser('x', 'readable', 'run2', 'body visible')
        self.assertEqual(row['status'], 'partial')
        self.assertEqual(row['reason'], 'attachment missing')
        self.assertEqual(row['consecutive_failures'], 0)
        self.assertNotIn('retry_after', row)

    def test_incremental_observation_reads_new_messages_only(self):
        old = dict(id='user-1', role='user', text='旧的决定')
        new = dict(id='assistant-2', role='assistant', text='新的建议')
        data = dict(source='chatgpt', session_id='x', title='继续对话', messages=[old, new])
        entry = p.archive_records({'x': (data, p.encode(data).encode())})[0]
        pieces = b.chunks(entry, 80, covered={b.segment_key(old)})
        self.assertEqual(len(pieces), 1)
        self.assertEqual(p.read(p.ROOT / pieces[0]['normalized'])['messages'], [new])
        self.assertEqual(b.chunks(entry, 80, covered={b.segment_key(old), b.segment_key(new)}), [])


if __name__ == '__main__':
    unittest.main()


def test_retry_backoff_preserves_pending_and_new_activity_releases(tmp_path,monkeypatch):
    monkeypatch.setattr(b,'STATE',tmp_path/'state')
    b.discover([dict(id='x',title='test',updatedAt=1)])
    b.mark_chatgpt('x','failed','page unavailable')
    assert b.chatgpt_next(5)['deferred']==1
    assert b.chatgpt_next(5,force=True)['sessions'][0]['id']=='x'
    b.discover([dict(id='x',title='test',updatedAt=2)])
    assert b.chatgpt_next(5)['sessions'][0]['id']=='x'
    assert b.state_read('chatgpt.json',{})['sessions']['x']['attempts']==1
