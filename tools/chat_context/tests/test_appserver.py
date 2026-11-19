import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tools.chat_context import appserver as a, pipeline as p


class AppServerProtocolTests(unittest.TestCase):
    def client(self, messages):
        client = a.AppServer.__new__(a.AppServer)
        client.config = {'timeout_seconds': 10, 'model': 'same-model', 'effort': 'low'}
        client.workdir = Mock(name='/tmp/private-evidence')
        client.workdir.name = '/tmp/private-evidence'
        client.folder = Path(self.temp.name)
        client.pending = list(messages)
        client.request = Mock(side_effect=lambda method, params, **kw: {
            'thread/start': {'thread': {'id': 'fresh-thread'}, 'model': 'same-model'},
            'turn/start': {'turn': {'id': 'one-turn'}},
            'turn/interrupt': {}, 'thread/unsubscribe': {}}[method])
        return client

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp.cleanup()

    def event(self, method, **params):
        return {'method': method, 'params': {'threadId': 'fresh-thread', **params}}

    def test_user_message_is_evidence_and_old_thread_events_cannot_override_result(self):
        client = self.client([
            {'method': 'item/completed', 'params': {'threadId': 'old-thread', 'item': {'type': 'commandExecution'}}},
            self.event('item/completed', item={'type': 'userMessage'}),
            self.event('thread/tokenUsage/updated', tokenUsage={'last': {'inputTokens': 10, 'cachedInputTokens': 4, 'outputTokens': 2}}),
            self.event('item/completed', item={'type': 'agentMessage', 'text': '{"items": []}'}),
            self.event('turn/completed', turn={'status': 'completed'})])
        result, run = client.generate('historical evidence', 'observer', {'type': 'object'})
        self.assertEqual(result, {'items': []})
        self.assertEqual(run['usage']['cached_input_tokens'], 4)
        start = client.request.call_args_list[0]
        self.assertTrue(start.args[1]['ephemeral'])
        self.assertEqual(start.args[1]['sandbox'], 'read-only')
        self.assertIsNone(start.args[1]['config']['service_tier'])

    def test_tool_execution_and_incomplete_turn_interrupt_instead_of_accepting_output(self):
        for events in ([self.event('item/completed', item={'type': 'commandExecution'}),
                        self.event('item/completed', item={'type': 'agentMessage', 'text': '{}'}),
                        self.event('turn/completed', turn={'status': 'completed'})],
                       [self.event('turn/completed', turn={'status': 'failed', 'error': {'message': 'limit'}})]):
            client = self.client(events)
            with self.assertRaises(RuntimeError):
                client.generate('source', 'observer', {})
            self.assertIn('turn/interrupt', [call.args[0] for call in client.request.call_args_list])

    def test_expired_deadline_never_waits_for_another_event(self):
        client = a.AppServer.__new__(a.AppServer)
        client.messages = Mock()
        with self.assertRaises(TimeoutError):
            client.receive(-1)
        client.messages.get.assert_not_called()


if __name__ == '__main__':
    unittest.main()
