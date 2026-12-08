import ctypes as c
from ctypes.util import find_library
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import wave

from tools.plaud_asr import background as bg, diarization as d
from tools.plaud_ingest.__main__ import AudioInfo, verify_audio, write_json


START = '2026-01-02T00:00:00+00:00'
SAVED = '2026-01-03T00:00:00+00:00'
OFFLINE = 'seccomp_socket_denied'


class DiarizationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.root = self.state / 'asr/background'
        (self.root / 'runs').mkdir(parents=True)
        write_json(self.root / 'control.json', {'enabled': False, 'enabled_at': START})
        memory = patch.object(d.manual, 'available_memory_mib', return_value=4096)
        memory.start()
        self.addCleanup(memory.stop)

    def fixture(self, *, generation=None, finished=True, old=False):
        key = hashlib.sha256(json.dumps(['synthetic', 'test-ogg', 1]).encode()).hexdigest()
        archive = self.state / 'archive' / key
        archive.mkdir(parents=True)
        audio = archive / 'original.audio'
        if generation:
            generation(audio)
            validation = verify_audio(audio)
        else:
            audio.write_bytes(b'synthetic archive example')
            validation = {'bytes': audio.stat().st_size, 'sha256': d.manual.sha256(audio), 'duration_seconds': 8}
        recorded = int(datetime.fromisoformat(START).timestamp() * 1000)
        write_json(archive / 'receipt.json', {'saved_at': SAVED, 'metadata': {
            'file_id': 'synthetic', 'start_at_ms': recorded + (-1000 if old else 1000)},
            'object_id': 'test-ogg', 'content_version': 1, 'mime_type': 'audio/ogg', 'validation': validation})
        job = self.root / 'runs' / key
        job.mkdir()
        samples = round(validation['duration_seconds'] * d.RATE)
        write_json(job / 'chunk-00000000.json', {'model': 'no_speech', 'segments': []})
        if finished:
            _, source = d.manual.archive_source(self.state, key)
            bg.completed(job, audio, source, {'model_id': 'whisper-medium', 'job_identity': 'd' * 64}, 1, samples)
        return key, audio, job

    def test_isolated_result_reuse_preserves_turns_and_overlap(self):
        key, audio, job = self.fixture()
        raw = [{'start': 3.25, 'end': 5, 'cluster': 7},
               {'start': 0.5, 'end': 4, 'cluster': 42},
               {'start': 5.5, 'end': 6, 'cluster': 42}]
        worker = Mock(return_value={'turns': raw, 'isolation': OFFLINE})
        before = {p: p.read_bytes() for p in (audio, audio.with_name('receipt.json'), *job.iterdir())}
        page, result = d.run(self.state, key, worker=worker)
        self.assertEqual(result, 'completed')
        data = d.manual.read(page.with_name('turns.json'))
        self.assertEqual(data['label_scope'], 'recording_and_run_only')
        self.assertEqual([x['speaker'] for x in data['turns']], ['SPEAKER_01', 'SPEAKER_02', 'SPEAKER_01'])
        self.assertGreater(data['turns'][0]['end_sample'], data['turns'][1]['start_sample'])
        self.assertIn(f'{audio.as_uri()}#t=3.250000,5.000000', page.read_text())
        receipt = d.manual.read(page.with_name('receipt.json'))
        self.assertEqual(receipt['identity']['transcript_version'], d.manual.sha256(job / 'receipt.json'))
        self.assertEqual(d.run(self.state, key, worker=worker), (page, 'reused'))
        worker.assert_called_once()
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        page.write_text('broken')
        with self.assertRaises(ValueError):
            d.run(self.state, key, worker=worker)
        self.assertEqual(page.read_text(), 'broken')

    def test_partial_never_runs(self):
        key, _, _ = self.fixture(finished=False)
        worker = Mock()
        with self.assertRaises(OSError):
            d.run(self.state, key, worker=worker)
        worker.assert_not_called()

    def test_old_recording_never_runs(self):
        key, _, _ = self.fixture(old=True)
        worker = Mock()
        with self.assertRaises(ValueError):
            d.run(self.state, key, worker=worker)
        worker.assert_not_called()

    def test_fail_closed_and_retry(self):
        key, _, _ = self.fixture()
        attempts = [
            {'isolation': 'not_isolated', 'turns': []},
            {'isolation': OFFLINE, 'turns': [{'start': 1, 'end': 999, 'cluster': 1}]},
            {'isolation': OFFLINE, 'turns': [{'start': 1, 'end': 3, 'cluster': 1}]},
        ]
        worker = Mock(side_effect=attempts)
        for _ in range(2):
            with self.assertRaises(ValueError):
                d.run(self.state, key, worker=worker)
            self.assertEqual(list((self.state / 'diarization/runs').iterdir()), [])
        self.assertEqual(d.run(self.state, key, worker=worker)[1], 'completed')

    @unittest.skipUnless(os.environ.get('PLAUD_DIARIZATION_MODEL_TEST') == '1', 'explicit local weight test')
    def test_real_model_synthetic_a_b_a(self):
        windows = []

        def generation(audio):
            synthesize(audio, windows)

        key, _, _ = self.fixture(generation=generation)
        worker = lambda _state, req: d.infer(d.manual.STATE, req)
        page, _ = d.run(self.state, key, worker=worker)
        turns = d.manual.read(page.with_name('turns.json'))['turns']
        assigned = []
        for a, b in windows:
            scores = {}
            for turn in turns:
                speaker = turn['speaker']
                overlap = max(0, min(b, turn['end_sample']) - max(a, turn['start_sample']))
                scores[speaker] = scores.get(speaker, 0) + overlap
            self.assertTrue(scores)
            label = max(scores, key=scores.get)
            self.assertGreater(scores[label], (b - a) * 0.4)
            assigned.append(label)
        self.assertEqual(assigned[0], assigned[2])
        self.assertNotEqual(assigned[0], assigned[1])


def synthesize(audio, windows):
    """Generate an A/B/A Ogg from two local synthetic voices, with silence between turns."""
    flite, sf = (c.CDLL(find_library(name)) for name in ('flite', 'sndfile'))
    flite.flite_init()
    flite.flite_text_to_speech.argtypes = [c.c_char_p, c.c_void_p, c.c_char_p]
    flite.flite_text_to_speech.restype = c.c_float
    waveforms = []
    for i, name in enumerate(('slt', 'rms', 'slt')):
        voice_lib = c.CDLL(find_library(f'flite_cmu_us_{name}'))
        register = getattr(voice_lib, f'register_cmu_us_{name}')
        register.argtypes = [c.c_char_p]
        register.restype = c.c_void_p
        voice = register(None)
        path = audio.parent / f'fixture-{i}.wav'
        flite.flite_text_to_speech(
            b'This is a synthetic conversation for an offline test. '
            b'The numbers are seven, thirty five, and eleven. '
            b'A tiny boat crossed the harbor before breakfast.', voice, os.fsencode(path))
        with wave.open(str(path), 'rb') as wav:
            assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (d.RATE, 1, 2)
            n = wav.getnframes()
            waveforms.append((c.c_short * n).from_buffer_copy(wav.readframes(n)))
        path.unlink()
    samples = [0] * d.RATE
    for speech in waveforms:
        windows.append((len(samples), len(samples) + len(speech)))
        samples.extend(speech)
        samples.extend([0] * (d.RATE * 2))
    sf.sf_open.argtypes = [c.c_char_p, c.c_int, c.POINTER(AudioInfo)]
    sf.sf_open.restype = c.c_void_p
    sf.sf_writef_short.argtypes = [c.c_void_p, c.POINTER(c.c_short), c.c_longlong]
    sf.sf_writef_short.restype = c.c_longlong
    sf.sf_close.argtypes = [c.c_void_p]
    info = AudioInfo(0, d.RATE, 1, 0x200060)
    handle = sf.sf_open(os.fsencode(audio), 0x20, c.byref(info))
    assert handle
    try:
        assert sf.sf_writef_short(handle, (c.c_short * len(samples))(*samples), len(samples)) == len(samples)
    finally:
        sf.sf_close(handle)
