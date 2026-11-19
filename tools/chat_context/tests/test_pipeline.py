import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from tools.chat_context import pipeline as p


def conversation():
    return {'id': '../unsafe-id', 'title': '中文与分支', 'current_node': 'a', 'mapping': {
        'root': {'parent': None, 'message': None},
        'u': {'parent': 'root', 'message': {'id': 'user-1', 'author': {'role': 'user'},
                                          'content': {'parts': ['保留模型回复作为素材']}}},
        'a': {'parent': 'u', 'message': {'id': 'assistant-1', 'author': {'role': 'assistant'},
                                      'content': {'parts': ['建议写开发日记', {'image_asset_pointer': 'private'}]}}},
        'other': {'parent': 'u', 'message': {'id': 'other', 'author': {'role': 'assistant'},
                                          'content': {'parts': ['另一条分支']}}}}}


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patches = [patch.object(p, 'ROOT', self.root),
                        patch.object(p, 'ARCHIVE', self.root / 'archive'),
                        patch.object(p, 'MEMORY', self.root / 'memory')]
        for item in self.patches:
            item.start()
        self.input = self.root / 'conversations.json'
        self.input.write_text(json.dumps([conversation()]))

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def batch(self):
        p.import_selected('chatgpt', self.input, ['../unsafe-id'])
        prepared = p.prepare(['chatgpt:../unsafe-id'])
        self.folder = Path(prepared['folder'])
        batch = p.read(self.folder / 'batch.json')
        result = {'batch_id': batch['id'], 'items': [{
            'kind': 'material', 'status': 'assistant_proposed', 'priority': 'Medium',
            'summary': '模型提出开发日记写作建议，留作素材。',
            'evidence': [{'session': 'chatgpt:../unsafe-id', 'message_id': 'assistant-1',
                          'quote': '建议写开发日记'}]}]}
        return batch, result

    def test_branch_roles_and_attachment_metadata_preserved(self):
        c = p.chatgpt(conversation())
        self.assertEqual([m['role'] for m in c['messages']], ['user', 'assistant'])
        self.assertNotIn('另一条分支', p.transcript(c))
        self.assertIn('Non-text part', p.transcript(c))
        self.assertIn('另一条分支', p.encode(conversation()))

    def test_cycle_and_missing_current_node_rejected(self):
        c = conversation()
        c['mapping']['u']['parent'] = 'a'
        with self.assertRaises(ValueError):
            p.chatgpt(c)
        c = conversation()
        del c['current_node']
        with self.assertRaises(ValueError):
            p.chatgpt(c)

    def test_hidden_chatgpt_messages_stay_in_raw_only(self):
        c = conversation()
        c['mapping']['a']['message']['metadata'] = {'is_visually_hidden_from_conversation': True}
        self.assertEqual([m['role'] for m in p.chatgpt(c)['messages']], ['user'])
        self.assertIn('建议写开发日记', p.encode(c))

    def test_zip_read_without_extraction(self):
        z = self.root / 'export.zip'
        with zipfile.ZipFile(z, 'w') as f:
            f.writestr('../conversations.json', json.dumps([conversation()]))
            f.writestr('../do_not_extract', 'private')
        self.assertEqual(len(list(p.chatgpt_records(z))), 1)
        self.assertFalse((self.root.parent / 'do_not_extract').exists())

    def test_sharded_directory_and_zip_preserve_all_conversations(self):
        folder = self.root / 'export'; folder.mkdir()
        first = conversation(); second = conversation(); second['id'] = 'second'
        for i, value in enumerate([first, second]):
            (folder / ('conversations-%03d.json' % i)).write_text(json.dumps([value]))
        self.assertEqual(len(list(p.chatgpt_records(folder))), 2)
        z = self.root / 'shards.zip'
        with zipfile.ZipFile(z, 'w') as archive:
            for f in folder.iterdir(): archive.write(f, 'export/' + f.name)
        self.assertEqual(len(list(p.chatgpt_records(z))), 2)
        self.assertEqual(len(p.import_selected('chatgpt', folder, ['../unsafe-id', 'second'])), 2)

    def test_shard_gap_or_duplicate_rejected_before_archive_mutation(self):
        folder = self.root / 'export'; folder.mkdir()
        (folder / 'conversations-000.json').write_text(json.dumps([conversation()]))
        (folder / 'conversations-002.json').write_text('[]')
        with self.assertRaises(ValueError):
            p.import_selected('chatgpt', folder, ['../unsafe-id'])
        self.assertFalse(p.ARCHIVE.exists())
        (folder / 'conversations-002.json').rename(folder / 'conversations-001.json')
        (folder / 'conversations-001.json').write_text(json.dumps([conversation()]))
        with self.assertRaises(ValueError):
            p.import_selected('chatgpt', folder, ['../unsafe-id'])
        self.assertFalse(p.ARCHIVE.exists())

    def test_manifest_detects_missing_final_shard(self):
        folder = self.root / 'export'; folder.mkdir()
        (folder / 'conversations-000.json').write_text(json.dumps([conversation()]))
        (folder / 'export_manifest.json').write_text(json.dumps({'logical_files': {
            'conversations.json': {'files': ['conversations-000.json', 'conversations-001.json']}}}))
        with self.assertRaises(ValueError):
            list(p.chatgpt_records(folder))

    def test_reimport_idempotent_and_changed_source_keeps_old_snapshot(self):
        first = p.import_selected('chatgpt', self.input, ['../unsafe-id'])[0]
        again = p.import_selected('chatgpt', self.input, ['../unsafe-id'])[0]
        self.assertEqual(again['status'], 'unchanged')
        c = conversation()
        c['mapping']['a']['message']['content']['parts'].append('新增')
        self.input.write_text(json.dumps([c]))
        changed = p.import_selected('chatgpt', self.input, ['../unsafe-id'])[0]
        self.assertNotEqual(first['version'], changed['version'])
        self.assertTrue((self.root / first['normalized']).exists())
        self.assertEqual(len(list((self.root / 'archive').rglob('normalized.json'))), 2)

    def test_unknown_selection_writes_nothing(self):
        with self.assertRaises(ValueError):
            p.import_selected('chatgpt', self.input, ['unknown'])
        self.assertFalse((self.root / 'archive').exists())

    def test_quote_hallucination_rejected(self):
        b, r = self.batch()
        r['items'][0]['evidence'][0]['quote'] = '用户同意了一切'
        with self.assertRaises(ValueError):
            p.validate_results(b, r)

    def test_assistant_cannot_be_user_preference(self):
        b, r = self.batch()
        r['items'][0]['status'] = 'user_stated'
        r['items'][0]['kind'] = 'user_context'
        with self.assertRaises(ValueError):
            p.validate_results(b, r)

    def test_endorsement_requires_both_roles(self):
        b, r = self.batch()
        r['items'][0]['status'] = 'user_endorsed'
        with self.assertRaises(ValueError):
            p.validate_results(b, r)
        r['items'][0]['evidence'].append({'session': 'chatgpt:../unsafe-id', 'message_id': 'user-1',
                                         'quote': '保留模型回复作为素材'})
        p.validate_results(b, r)  # Semantic endorsement remains a human/Agent review.

    def test_materials_retained_outside_observation_pool_and_finalize_idempotent(self):
        b, r = self.batch()
        p.write(self.folder / 'results.json', p.encode(r))
        p.finalize(b['id'])
        observations = (p.MEMORY / 'OBSERVATIONS.md').read_text()
        self.assertNotIn('模型提出开发日记写作建议', observations)
        self.assertIn('模型提出开发日记写作建议', (self.folder / 'review.md').read_text())
        self.assertEqual(p.finalize(b['id'])['status'], 'unchanged')
        self.assertEqual(observations, (p.MEMORY / 'OBSERVATIONS.md').read_text())
        r['items'][0]['summary'] = '修改后的总结'
        p.write(self.folder / 'results.json', p.encode(r))
        with self.assertRaises(ValueError):
            p.finalize(b['id'])

    def test_user_observation_enters_pool_with_evidence(self):
        b, r = self.batch()
        r['items'].append({'kind': 'user_context', 'status': 'user_stated', 'priority': 'High',
                          'summary': '用户要求保留模型回复作为素材。',
                          'evidence': [{'session': 'chatgpt:../unsafe-id', 'message_id': 'user-1',
                                        'quote': '保留模型回复作为素材'}]})
        p.write(self.folder / 'results.json', p.encode(r))
        p.finalize(b['id'])
        text = (p.MEMORY / 'OBSERVATIONS.md').read_text()
        self.assertIn('🔴 High: [user_context / user_stated]', text)
        self.assertIn('用户要求保留模型回复作为素材', text)
        self.assertIn('transcript.md#m-', text)
        self.assertEqual(p.read(self.folder / 'receipt.json')['observations'], 1)

    def test_decision_is_explicitly_historical_not_a_current_authorization(self):
        b, r = self.batch()
        r['items'] = [{'kind': 'decision', 'status': 'user_stated', 'priority': 'Medium',
                       'summary': '用户当时要求保留素材。', 'evidence': [{
                           'session': 'chatgpt:../unsafe-id', 'message_id': 'user-1',
                           'quote': '保留模型回复作为素材'}]}]
        p.write(self.folder / 'results.json', p.encode(r))
        p.finalize(b['id'])
        self.assertIn('历史决定（当前执行须另核对状态与授权）', (p.MEMORY / 'OBSERVATIONS.md').read_text())
        self.assertIn('来源时间：', (self.folder / 'review.md').read_text())

    def test_codex_deduplicates_events_and_excludes_injected_context(self):
        rows = [
            {'type': 'session_meta', 'payload': {'id': 'codex-1'}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                'content': [{'text': '# AGENTS.md instructions injected'}, {'text': '真实用户问题'}]}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': '真实用户问题'}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                'channel': 'analysis', 'content': [{'text': 'internal reasoning'}]}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                'content': [{'text': '模型回复'}]}},
        ]
        f = self.root / 'rollout.jsonl'
        f.write_text('\n'.join(json.dumps(r) for r in rows) + '\n{"torn')
        c, raw = p.codex(f)
        self.assertTrue(c['torn_tail'])
        self.assertEqual([m['text'] for m in c['messages']], ['真实用户问题', '模型回复'])
        self.assertIn(b'internal reasoning', raw)

    def test_invalid_middle_jsonl_is_not_silently_lost(self):
        f = self.root / 'bad.jsonl'
        f.write_text('{broken}\n{}\n')
        with self.assertRaises(ValueError):
            p.codex(f)

    def test_live_codex_torn_utf8_snapshot_preserved_byte_for_byte(self):
        f = self.root / 'live.jsonl'
        raw = b'{"type":"session_meta","payload":{"id":"live-1"}}\n{"text":"\xe4\xb8'
        f.write_bytes(raw)
        entry = p.import_selected('codex', f, ['live-1'])[0]
        folder = (self.root / entry['normalized']).parent
        self.assertEqual((folder / 'raw.jsonl').read_bytes(), raw)
        self.assertTrue(p.read(folder / 'normalized.json')['torn_tail'])


if __name__ == '__main__':
    unittest.main()
