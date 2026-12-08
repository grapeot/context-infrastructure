import json
from pathlib import Path
import tempfile
from time import time
import unittest
from unittest.mock import patch

from tools.plaud_asr import background as bg
from tools.plaud_asr.background_worker import RATE, choose_end, sample_ranges
from tools.plaud_ingest.__main__ import write_json


KEY = 'b' * 64


class BackgroundTest(unittest.TestCase):
    def test_routes_mandarin_only_with_consensus(self):
        config = {'mandarin_min_windows': 2, 'mandarin_min_score': .85, 'mandarin_min_margin': .25}
        zh = {'voiced_samples': 4*RATE, 'candidates': [
            {'language': 'zh', 'score': .9}, {'language': 'de', 'score': .05}]}
        de = {'voiced_samples': 4*RATE, 'candidates': [
            {'language': 'de', 'score': .9}, {'language': 'zh', 'score': .05}]}
        self.assertEqual(bg.language_evidence([zh, zh], config)[0], 'zh')
        self.assertEqual(bg.language_evidence([zh, zh, de], config)[0], 'unknown')
        self.assertEqual(bg.language_evidence([zh], config)[0], 'unknown')
        self.assertEqual(len(sample_ranges(3600*RATE)), 9)

    def test_prefers_quiet_boundary_and_keeps_all_original_samples(self):
        end, reason = choose_end(0, 400*RATE, [(0, 88*RATE), (92*RATE, 100*RATE)])
        self.assertEqual((end, reason), (90*RATE, 'quiet_boundary'))
        self.assertEqual(choose_end(0, 400*RATE, [(0, 100*RATE)]), (90*RATE, 'hard_boundary'))
        self.assertEqual(choose_end(360*RATE, 400*RATE, []), (400*RATE, 'end_of_audio'))

    def test_resume_long_fixture_no_backfill_no_duplicate_publication(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            root = bg.paths(state)
            for f in (root, root / '.cache', root / 'runs'):
                f.mkdir(parents=True, exist_ok=True)
            enabled = '2026-01-02T00:00:00+00:00'
            write_json(root / 'control.json', {'enabled': True, 'enabled_at': enabled})
            saved = '2026-01-02T00:30:00+00:00'
            for key, recorded in ((KEY, 1767313800000), ('c'*64, 1767227400000)):
                folder = state / 'archive' / key
                folder.mkdir(parents=True)
                wave = folder / 'original.audio'
                wave.write_bytes(b'local sample')
                write_json(folder / 'receipt.json', {
                    'saved_at': saved, 'content_version': 1, 'metadata': {'start_at_ms': recorded},
                    'mime_type': 'audio/ogg', 'validation': {'bytes': wave.stat().st_size,
                        'sha256': bg.manual.sha256(wave), 'duration_seconds': 325},
                })
            self.assertEqual([key for _, key in bg.eligible_archives(state, enabled)], [KEY])
            catalog = bg.manual.read(bg.manual.PACKAGE / 'models.json')
            policy = bg.manual.read(bg.manual.PACKAGE / 'background_routing.json')
            deployments = {'schema_version': 1, 'models': {
                'whisper-medium': {'status': 'admitted', 'execution': 'local_subprocess',
                                   'python': '/usr/bin/python3', 'model_dir': '/tmp/example'},
            }}
            total = 325 * RATE
            calls = []

            def work(python, versions, action, **data):
                if action == 'lid':
                    return {'windows': []}
                if action == 'plan_chunk':
                    end = min(total, data['start_sample'] + 90*RATE)
                    return {'end_sample': end, 'boundary': 'test', 'speech': [[data['start_sample'], end]]}
                if action == 'asr':
                    start, end = data['start_sample'], data['end_sample']
                    calls.append(start)
                    if len(calls) == 2:
                        raise bg.manual.WorkflowError('Interrupted block')
                    return {'segments': [{'start_sample': start, 'end_sample': end,
                                          'text': 'fixture', 'granularity': 'model_segment'}]}
                self.fail(action)

            pcm = root / '.cache/fake'
            pcm.touch()
            with (patch.object(bg, 'checked_models', return_value=(catalog, policy, deployments, root, None, {})),
                  patch.object(bg, 'ensure_pcm', return_value=(pcm, total)),
                  patch.object(bg, 'worker', side_effect=work),
                  patch.object(bg.manual, 'available_memory_mib', return_value=8000)):
                self.assertEqual(bg.tick(state, budget=1)['status'], 'in_progress')
                self.assertEqual(bg.tick(state, budget=1)['status'], 'retry_scheduled')
                self.assertEqual(bg.tick(state, budget=1)['status'], 'waiting_for_retry')
                retry = root / 'runs' / KEY / 'retry.json'
                failed = json.loads(retry.read_text())
                write_json(retry, {**failed, 'retry_after': time() - 1})
                self.assertEqual(bg.tick(state, budget=4)['status'], 'completed')
                self.assertEqual(bg.tick(state)['status'], 'idle')
            saved = json.loads((root / 'runs' / KEY / 'receipt.json').read_text())
            self.assertEqual((saved['chunks'], saved['samples']), (4, total))
            self.assertEqual(calls, [0, 90*RATE, 90*RATE, 180*RATE, 270*RATE])
