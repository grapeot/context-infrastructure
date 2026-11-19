import unittest

from tools.chat_context import pipeline as p


class LiveCaptureTests(unittest.TestCase):
    def fixture(self):
        return dict(session_id='chat-1', title='示例', capture_method='browser_dom',
                    source_url='https://chatgpt.com/c/chat-1',
                    messages=[dict(id='m-1', role='user', text='问题'),
                              dict(id='m-2', role='assistant', text='重要的模型素材')])

    def test_visible_snapshot_has_explicit_partial_coverage_and_roles(self):
        c = p.live_capture(self.fixture())
        self.assertEqual(c['source'], 'chatgpt')
        self.assertIn('loaded_messages_only', c['coverage'])
        self.assertEqual([m['role'] for m in c['messages']], ['user', 'assistant'])

    def test_reference_placeholder_rejected(self):
        c = self.fixture()
        c['messages'][1]['text'] = '::chatgpt-content-reference{index="1"}'
        with self.assertRaises(ValueError):
            p.live_capture(c)

    def test_unrelated_url_or_mismatched_id_rejected(self):
        for url in ['https://chatgpt.com.evil.test/c/chat-1',
                    'https://chatgpt.com/c/other', 'https://chatgpt.com@evil.test/c/chat-1']:
            c = self.fixture()
            c['source_url'] = url
            with self.assertRaises(ValueError):
                p.live_capture(c)

    def test_duplicate_message_ids_rejected(self):
        c = self.fixture()
        c['messages'][1]['id'] = 'm-1'
        with self.assertRaises(ValueError):
            p.live_capture(c)


if __name__ == '__main__':
    unittest.main()
