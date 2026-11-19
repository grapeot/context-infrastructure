import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.chat_context import background as b, harness as h, pipeline as p, backfill, worker


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patches = [patch.object(p, 'ROOT', self.root), patch.object(b, 'STATE', self.root / 'state')]
        for item in self.patches:
            item.start()
        b.STATE.mkdir()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def fake_process(self, events=None, exit_code=0):
        events = events if events is not None else [
            {'type': 'thread.started', 'thread_id': 'real-cli-event'},
            {'type': 'turn.completed', 'usage': {'input_tokens': 123}}]

        class Process:
            returncode = exit_code

            def __init__(inner, command, **kwargs):
                self.command, self.kwargs = command, kwargs
                inner.output = Path(command[command.index('--output-last-message') + 1])

            def communicate(inner, prompt, timeout):
                self.prompt = prompt
                inner.output.write_text(json.dumps({'batch_id': 'test', 'items': []}))
                for event in events:
                    self.kwargs['stdout'].write(json.dumps(event) + '\n')
                self.kwargs['stdout'].flush()

        return Process

    def test_codex_returns_only_completed_structured_output_with_provenance(self):
        with patch.object(h.subprocess, 'Popen', self.fake_process()):
            result, run = h.codex_generate('private source text', 'Context Observer', {'binary': '/fake/codex'})
        self.assertEqual(result['batch_id'], 'test')
        self.assertEqual(run['backend'], 'codex')
        self.assertEqual(run['session_id'], 'real-cli-event')
        self.assertEqual(run['tool_activity'], [])
        self.assertIn('--ephemeral', self.command)
        self.assertEqual(self.command[self.command.index('--sandbox') + 1], 'read-only')
        self.assertNotIn('private source text', ' '.join(self.command))
        self.assertIn('private source text', self.prompt)
        self.assertNotIn('--dangerously-bypass-approvals-and-sandbox', self.command)

    def test_tool_activity_or_missing_completion_is_not_accepted(self):
        for events in ([{'type': 'item.completed', 'item': {'type': 'command_execution'}},
                        {'type': 'turn.completed', 'usage': {}}], []):
            with patch.object(h.subprocess, 'Popen', self.fake_process(events)):
                with self.assertRaises(RuntimeError):
                    h.codex_generate('text', 'Context Observer', {'binary': '/fake/codex'})

    def test_codex_limit_is_classified_and_backfill_backs_off(self):
        events = [{'type': 'error', 'message': 'usage limit reached'}]
        with patch.object(h.subprocess, 'Popen', self.fake_process(events, 1)):
            with self.assertRaises(h.ModelRateLimited):
                h.codex_generate('text', 'Context Observer', {'binary': '/fake/codex'})
        with patch.object(worker, 'run_due', side_effect=h.ModelRateLimited('limited')) as generate:
            self.assertEqual(backfill.run(20, 900, 0)['status'], 'rate_limited')
            backfill.run(20, 900, 0)
            self.assertEqual(generate.call_count, 1)

    def test_backend_dispatch_retains_opencode_and_has_no_automatic_fallback(self):
        with patch.object(h, 'opencode_generate', return_value=({}, {})) as opencode:
            h.generate('a', 'b')
            self.assertEqual(opencode.call_count, 1)
            p.write(b.STATE / 'model-backend.json', p.encode({'backend': 'codex'}))
            with patch.object(h, 'codex_generate', side_effect=RuntimeError('login expired')):
                with self.assertRaises(RuntimeError):
                    h.generate('a', 'b')
            self.assertEqual(opencode.call_count, 1)

    def test_both_observer_and_reflector_have_strict_output_contracts(self):
        observer = h.output_schema('Context Observer x')
        reflector = h.output_schema('Context Reflector x')
        self.assertEqual(set(observer['required']), {'batch_id', 'items'})
        self.assertEqual(set(reflector['required']), {'period', 'candidates', 'merge_suggestions'})
        self.assertFalse(observer['additionalProperties'])
        self.assertFalse(reflector['properties']['candidates']['items']['additionalProperties'])

    def test_benchmark_model_and_effort_can_be_pinned_without_changing_auth(self):
        cmd = h.codex_command('/codex', '/tmp/work', '/tmp/schema', '/tmp/output',
                              {'model': 'tested-model', 'effort': 'low'})
        self.assertEqual(cmd[cmd.index('--model') + 1], 'tested-model')
        self.assertIn('model_reasoning_effort="low"', cmd)
        self.assertNotIn('--api-key', cmd)


if __name__ == '__main__':
    unittest.main()
