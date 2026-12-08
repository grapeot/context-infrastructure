import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.model_management.routing import RoutingError, Task, choose
from tools.plaud_asr import __main__ as workflow


KEY = 'a' * 64


class RoutingTests(unittest.TestCase):
    def test_only_eligible_local_candidate_can_run(self):
        catalog = {'schema_version': 1, 'models': {'first': {'tasks': ['asr']}, 'second': {'tasks': ['asr']}}}
        policy = {'schema_version': 1, 'task': 'asr', 'local_only': True, 'version': 'demo',
                  'modes': {'manual': {'candidates': ['first', 'second'], 'eligible_statuses': ['verified_manual'],
                                       'min_available_mib': 3}}}
        deployment = {'schema_version': 1, 'models': {
            'first': {'status': 'verified_manual', 'execution': 'remote'},
            'second': {'status': 'verified_manual', 'execution': 'local_subprocess'},
        }}
        task = Task('asr', 'manual', KEY)
        plan = choose(task, catalog, policy, deployment, available_mib=4)
        self.assertEqual(plan.model_id, 'second')
        self.assertEqual(plan.skipped, (('first', 'no_eligible_local_deployment'),))
        with self.assertRaisesRegex(RoutingError, 'insufficient_available_memory'):
            choose(task, catalog, policy, deployment, available_mib=2)
        with self.assertRaisesRegex(RoutingError, 'Task mode'):
            choose(Task('asr', 'automatic', KEY), catalog, policy, deployment, available_mib=4)

    def test_artifacts_must_match_pinned_files(self):
        catalog = workflow.read(workflow.PACKAGE / 'models.json')
        policy = workflow.read(workflow.PACKAGE / 'routing.json')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            weight = root / 'model.bin'
            weight.write_bytes(b'local sample weight')
            model = catalog['models']['whisper-medium']
            model['files_sha256'] = {'model.bin': workflow.sha256(weight)}
            deployment = {'schema_version': 1, 'models': {'whisper-medium': {
                'status': 'verified_manual', 'execution': 'local_subprocess',
                'model_dir': '.', 'python': sys.executable,
            }}}
            plan = choose(Task('asr', 'manual', KEY), catalog, policy, deployment, 8192)
            self.assertEqual(workflow.prepare_asr(plan, root)[1], root)
            weight.write_bytes(b'tampered sample weight')
            with self.assertRaisesRegex(workflow.WorkflowError, 'SHA-256'):
                workflow.prepare_asr(plan, root)

    def test_pinned_nested_files_allowed_but_extra_files_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / 'tokenizer/vocab.json'
            path.parent.mkdir()
            path.write_bytes(b'local vocabulary')
            model = {'files_sha256': {'tokenizer/vocab.json': workflow.sha256(path)}}
            workflow.verify_model_files(root, model)
            (path.parent / 'extra.json').touch()
            with self.assertRaisesRegex(workflow.WorkflowError, 'unregistered'):
                workflow.verify_model_files(root, model)


class ManualTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        folder = self.state / 'archive' / KEY
        folder.mkdir(parents=True)
        self.audio = folder / 'original.audio'
        self.audio.write_bytes(b'fake audio')
        raw = self.audio.read_bytes()
        self.receipt = folder / 'receipt.json'
        workflow.write(self.receipt, {'mime_type': 'audio/ogg', 'content_version': 1,
                                      'metadata': {'start_at_ms': 1000}, 'validation': {
                                          'duration_seconds': 2.0, 'bytes': len(raw),
                                          'sha256': hashlib.sha256(raw).hexdigest(),
                                      }})
        (self.state / 'asr').mkdir()
        workflow.write(self.state / 'asr/deployment.json', workflow.read(workflow.PACKAGE / 'deployment.example.json'))
        patcher = patch.object(workflow, 'prepare_asr', return_value=(Path(sys.executable), self.state))
        patcher.start()
        self.addCleanup(patcher.stop)

    def output(self, runtime, directory, audio, source, model, profile):
        return {'runtime_versions': model['runtime_versions'], 'network_isolation': 'seccomp_socket_denied',
                'timestamp_basis': 'original_audio_seconds', 'timestamp_granularity': 'segment',
                'language_detection': {'language': 'de', 'score': 0.8},
                'segments': [{'start_seconds': 0.5, 'end_seconds': 1.5, 'text': '<literal>'}],
                'metrics': {'transcription_seconds': 1.0, 'peak_rss_mib': 30.0}}

    def test_success_and_idempotent_reuse(self):
        first = workflow.run(self.state, KEY, memory=lambda: 8192, worker=self.output)
        second = workflow.run(self.state, KEY, memory=lambda: 8192, worker=self.fail)
        self.assertEqual((first['status'], second['status']), ('completed', 'reused'))
        self.assertEqual(first['run_id'], second['run_id'])
        page = Path(first['review'])
        self.assertIn('&lt;literal&gt;', page.read_text())
        receipt = json.loads((page.parent / 'receipt.json').read_text())
        self.assertEqual((page.parent / receipt['source_path']).resolve(), self.audio.resolve())
        self.assertEqual(receipt['quality_status'], 'unreviewed')
        page.write_text('different')
        with self.assertRaisesRegex(workflow.WorkflowError, 'Prior run failed integrity'):
            workflow.run(self.state, KEY, memory=lambda: 8192, worker=self.fail)

    def test_invalid_source_or_changed_audio_refuses_before_work(self):
        with self.assertRaisesRegex(workflow.WorkflowError, 'archive key'):
            workflow.run(self.state, '../a', memory=lambda: 8192, worker=self.fail)
        self.audio.write_bytes(b'fake audiO')
        with self.assertRaisesRegex(workflow.WorkflowError, 'integrity'):
            workflow.run(self.state, KEY, memory=lambda: 8192, worker=self.fail)

    def test_failed_attempt_does_not_block_retry(self):
        def malformed(*args):
            output = self.output(*args)
            output['segments'][0]['end_seconds'] = 999
            return output

        with self.assertRaisesRegex(workflow.WorkflowError, 'offsets'):
            workflow.run(self.state, KEY, memory=lambda: 8192, worker=malformed)
        self.assertEqual(list((self.state / 'asr/runs').iterdir()), [])
        self.assertEqual(len(list((self.state / 'asr/failures').iterdir())), 1)
        self.assertEqual(workflow.run(self.state, KEY, memory=lambda: 8192, worker=self.output)['status'],
                         'completed')

    def test_original_hash_is_rechecked_after_worker(self):
        def changed(*args):
            output = self.output(*args)
            self.audio.write_bytes(b'fake audiO')
            return output

        with self.assertRaisesRegex(workflow.WorkflowError, 'Original audio changed'):
            workflow.run(self.state, KEY, memory=lambda: 8192, worker=changed)
        self.assertFalse(any((self.state / 'asr/runs').iterdir()))

    def test_seccomp_probe(self):
        if sys.platform != 'linux':
            self.skipTest('Linux-only execution filter')
        proc = subprocess.run([sys.executable, '-I', '-B', str(workflow.PACKAGE / 'worker.py'), '--probe'],
                              check=True, capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.stdout.strip(), 'seccomp_socket_denied')
