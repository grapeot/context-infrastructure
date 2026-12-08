import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.plaud_asr import evaluate
from tools.plaud_asr.__main__ import sha256, write


class EvaluationPublicationTest(unittest.TestCase):
    def test_publishes_local_comparison_and_reuses_it(self):
        source_key, baseline_id = 'a' * 64, 'b' * 64
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source_dir = root / 'archive' / source_key
            source_dir.mkdir(parents=True)
            audio = source_dir / 'original.audio'
            audio.write_bytes(b'local audio fixture')
            source = {'archive_key': source_key, 'sha256': sha256(audio), 'duration_seconds': 4,
                      'recorded_at_ms': 1000, 'content_version': 1}
            target = root / 'asr'
            baseline = target / 'runs' / baseline_id
            baseline.mkdir(parents=True)
            write(baseline / 'transcript.json', {'segments': [
                {'start_seconds': 0.0, 'end_seconds': 4.0, 'text': 'Test eins'},
            ]})
            write(baseline / 'receipt.json', {
                'identity': {'model_id': 'whisper-medium', 'source': source}, 'status': 'completed',
                'artifact_sha256': {'transcript.json': sha256(baseline / 'transcript.json')},
                'metrics': {'transcription_seconds': 2.0, 'peak_rss_mib': 100},
            })
            runtime = target / 'evaluation/.venv/bin/python'
            runtime.parent.mkdir(parents=True)
            runtime.touch()
            write(target / 'deployment.json', {'models': {'whisper-medium': {'python': str(runtime)}}})
            lid = {'speech_slices': [[0, 64000]], 'windows': [{
                'candidates': [{'language': 'de', 'score': 0.9}],
            }], 'summary': {'label': 'unknown'}, 'lid_seconds': 0.5, 'vad_seconds': 0.1}
            asr = {'segments': [{'start_seconds': 0.0, 'end_seconds': 4.0, 'text': 'Test <zwei>'}],
                   'transcription_seconds': 1.0, 'peak_rss_mib': 90,
                   'model_load_seconds': 0.2, 'decode_seconds': 0.1}
            with (patch.object(evaluate, 'STATE', root),
                  patch.object(evaluate, 'archive_source', return_value=(audio, source)),
                  patch.object(evaluate, 'verify_model_files'),
                  patch.object(evaluate, 'evaluate', side_effect=[lid, asr]) as infer):
                result = evaluate.run(source_key, [], baseline_id)
                self.assertEqual(result['status'], 'completed')
                review = Path(result['review'])
                self.assertIn('Test &lt;zwei&gt;', review.read_text())
                self.assertIn('<audio controls', review.read_text())
                receipt = json.loads((review.parent / 'receipt.json').read_text())
                for name, digest in receipt['artifact_sha256'].items():
                    self.assertEqual(sha256(review.parent / name), digest)
                self.assertEqual(evaluate.run(source_key, [], baseline_id)['status'], 'reused')
                self.assertEqual(infer.call_count, 2)
            with (patch.object(evaluate, 'STATE', root),
                  patch.object(evaluate, 'archive_source', return_value=(audio, source)),
                  patch.object(evaluate, 'verify_model_files'),
                  patch.object(evaluate, 'evaluate', side_effect=[lid, asr, asr]) as infer):
                result = evaluate.run(source_key, [], baseline_id,
                                      ('sensevoice-small', 'qwen3-asr-1.7b'), language='zh')
                review = Path(result['review'])
                self.assertIn('SenseVoice Small', review.read_text())
                self.assertIn('Qwen3-ASR 1.7B', review.read_text())
                self.assertTrue((review.parent / 'sensevoice-small.json').is_file())
                self.assertTrue((review.parent / 'qwen3-asr-1.7b.json').is_file())
                self.assertEqual(infer.call_args_list[-1].kwargs['min_memory_mib'], 6144)
            with (patch.object(evaluate, 'STATE', root),
                  patch.object(evaluate, 'archive_source', return_value=(audio, source)),
                  patch.object(evaluate, 'verify_model_files'),
                  patch.object(evaluate, 'evaluate', side_effect=[lid, asr, asr]) as infer):
                result = evaluate.run(source_key, [], baseline_id, ('qwen3-asr-0.6b', 'qwen3-asr-1.7b'), language='de')
                self.assertIn('德语录音离线转写对比', Path(result['review']).read_text())
                self.assertEqual(infer.call_args_list[-1].kwargs['min_memory_mib'], 6144)
                with self.assertRaisesRegex(evaluate.WorkflowError, 'supported'):
                    evaluate.run(source_key, [], baseline_id, ('sensevoice-small',), language='de')
