from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from tools.chat_context import backfill, background as b, pipeline as p, worker


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.patches = [patch.object(p, 'ROOT', root), patch.object(p, 'ARCHIVE', root / 'archive'),
                        patch.object(p, 'MEMORY', root / 'memory'), patch.object(b, 'STATE', root / 'state')]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_bounded_loop_continues_immediately_but_stops_on_empty(self):
        with patch.object(worker, 'run_due', side_effect=[{'status': 'finalized'},
                {'status': 'finalized'}, {'status': 'empty'}]) as run:
            result = backfill.run(20, 900, 0)
        self.assertEqual(run.call_count, 3)
        self.assertEqual(result['completed_this_run'], 2)
        self.assertEqual(result['status'], 'queue_drained')

    def test_batch_limit_and_busy_do_not_claim_completion(self):
        with patch.object(worker, 'run_due', return_value={'status': 'finalized'}) as run:
            self.assertEqual(backfill.run(2, 900, 0)['status'], 'slice_finished')
            self.assertEqual(run.call_count, 2)
        with patch.object(worker, 'run_due', return_value={'status': 'busy'}):
            self.assertEqual(backfill.run(20, 900, 0)['status'], 'busy')

    def test_rate_limit_prevents_immediate_repeated_calls(self):
        error = HTTPError('http://localhost', 429, 'limited', {}, None)
        with patch.object(worker, 'run_due', side_effect=error) as run:
            self.assertEqual(backfill.run(20, 900, 0)['status'], 'rate_limited')
            self.assertEqual(backfill.run(20, 900, 0)['status'], 'rate_limited')
            self.assertEqual(run.call_count, 1)

    def test_processing_hold_is_not_a_drained_queue(self):
        with patch.object(worker, 'run_due', return_value={'status': 'empty', 'held_sessions': 1}):
            self.assertEqual(backfill.run(20, 900, 0)['status'], 'held')

    def test_invalid_evidence_is_deferred_without_blocking_other_sessions(self):
        entries = []
        for sid in ('x', 'y'):
            doc = dict(source='chatgpt', session_id=sid, title=sid,
                       messages=[dict(id='m', role='user', text='真实原文')])
            entries.extend(p.archive_records({sid: (doc, p.encode(doc).encode())}))
        batch_id = p.read(Path(b.prepare_next(1, 80)['batch']['folder']) / 'batch.json')['id']
        bad = {'batch_id': batch_id, 'items': [{'kind': 'user_context', 'status': 'user_stated',
            'priority': 'Medium', 'summary': '示例', 'evidence': [
                {'session': 'chatgpt:x', 'message_id': 'm', 'quote': '不存在的引文'}]}]}
        with patch.object(worker, 'generate', return_value=(bad, {'model': 'test'})):
            with self.assertRaises(ValueError):
                worker.observe()
        self.assertFalse((p.MEMORY / 'batches' / batch_id / 'receipt.json').exists())
        queue = b.prepare_next(1, 80)
        self.assertEqual(queue['pending_chunks'], 2)
        self.assertEqual(queue['deferred_chunks'], 1)
        batch = p.read(Path(queue['batch']['folder']) / 'batch.json')
        self.assertEqual(batch['sessions'][0]['session_id'], 'y')

    def test_corrected_evidence_can_finalize_after_rejected_first_attempt(self):
        doc = dict(source='chatgpt', session_id='x', title='修正',
                   messages=[dict(id='m', role='user', text='真实原文')])
        entry = p.archive_records({'x': (doc, p.encode(doc).encode())})[0]
        batch_id = p.read(Path(b.prepare_next(1, 80)['batch']['folder']) / 'batch.json')['id']
        bad = {'batch_id': batch_id, 'items': [{'kind': 'user_context', 'status': 'user_stated',
            'priority': 'Medium', 'summary': '示例', 'evidence': [
                {'session': 'chatgpt:x', 'message_id': 'm', 'quote': '错误引文'}]}]}
        good = {'batch_id': batch_id, 'items': []}
        with patch.object(worker, 'generate', side_effect=[(bad, {}), (good, {})]) as generate:
            result = worker.observe()
        self.assertEqual(result['status'], 'finalized')
        self.assertIn('错误引文', generate.call_args_list[1].args[0])
        self.assertEqual(b.prepare_next(1, 80)['pending_chunks'], 0)


if __name__ == '__main__':
    unittest.main()
