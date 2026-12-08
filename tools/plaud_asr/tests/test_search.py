import ctypes as c
from ctypes.util import find_library
from datetime import datetime
import hashlib
from html.parser import HTMLParser
from io import StringIO
import json
import math
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from tools.plaud_asr import background as bg, search as index
from tools.plaud_ingest.__main__ import AudioInfo, verify_audio, write_json


ENABLED = '2026-01-02T00:00:00+00:00'
SAVED = '2026-01-03T00:00:00+00:00'
RECORDED = int(datetime.fromisoformat(ENABLED).timestamp() * 1000) + 3600000
PLAN = {'job_identity': 'd' * 64, 'model_id': 'whisper-medium'}


class Media(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sources = []

    def handle_starttag(self, tag, attrs):
        if tag == 'source':
            self.sources.append(dict(attrs))


class SearchTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='plaud # synthetic ')
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.root = self.state / 'asr/background'
        (self.root / 'runs').mkdir(parents=True)
        write_json(self.root / 'control.json', {'enabled': False, 'enabled_at': ENABLED})

    def fixture(self, name='fixture', *, recorded=RECORDED, saved=SAVED, parent=None,
                publish=True, audio_writer=None):
        key = hashlib.sha256(json.dumps([name, 'test-audio', 1]).encode()).hexdigest()
        folder = self.state / 'archive' / key
        folder.mkdir(parents=True)
        audio = folder / 'original.audio'
        if audio_writer:
            audio_writer(audio)
            validation = verify_audio(audio)
        else:
            audio.write_bytes(b'synthetic stand-in for an already checked archive')
            validation = dict(bytes=audio.stat().st_size, sha256=bg.manual.sha256(audio), duration_seconds=3)
        write_json(folder / 'receipt.json', dict(saved_at=saved, content_version=1, object_id='test-audio',
                   metadata={'file_id': name, 'start_at_ms': recorded}, mime_type='audio/ogg', validation=validation))
        job = (parent or self.root / 'runs') / key
        job.mkdir(parents=True)
        write_json(job / 'chunk-00000000.json', {
            'model': PLAN['model_id'],
            'segments': [
                {'start_sample': 2 * bg.RATE, 'end_sample': 5 * bg.RATE // 2, 'granularity': 'model_segment',
                 'text': '合成会议记录：报价，Größe und ÜBERGABE / Cafe\u0301, 25%_x <img src=x>'},
                {'start_sample': 5 * bg.RATE // 2, 'end_sample': 3 * bg.RATE, 'granularity': 'vad_slice',
                 'text': '合成：另一个句子'}
            ]})
        if publish:
            self.complete(job)
        return job, audio

    def complete(self, job):
        audio, source = bg.manual.archive_source(self.state, job.name)
        bg.completed(job, audio, source, PLAN, 1, 3 * bg.RATE)

    def read(self, query):
        return index.search(self.state, query)

    def test_literal_chinese_and_german(self):
        self.fixture()
        self.assertEqual(index.refresh(self.state)['segments'], 2)
        for query in ('价', '报价', '会议记录', 'GRÖSSE', 'übergabe', 'CAFÉ', '25%_x', '%_', '<img'):
            with self.subTest(query=query):
                self.assertEqual(len(self.read(query)), 1)
        for query in ('42%_x', '另一个不存在', '" OR *'):
            self.assertEqual(self.read(query), [])

    def test_incremental_version_replacement_and_no_rewrite(self):
        job, audio = self.fixture()
        self.assertEqual(index.refresh(self.state, check=True),
                         dict(eligible=1, pending=0, outside_window=0, rejected=0))
        self.assertFalse((self.state / '.cache').exists())
        before = {p: p.read_bytes() for p in (audio, audio.with_name('receipt.json'), *job.iterdir())}
        self.assertEqual(index.refresh(self.state)['updated'], 1)
        self.assertEqual(index.refresh(self.state)['updated'], 0)
        version = self.read('报价')[0][2]
        self.assertEqual(version, bg.manual.sha256(job / 'receipt.json'))
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        checkpoint = job / 'chunk-00000000.json'
        chunk = bg.manual.read(checkpoint)
        chunk['segments'][0]['text'] = 'Synthetic replacement'
        write_json(checkpoint, chunk)
        self.complete(job)
        self.assertEqual(index.refresh(self.state)['updated'], 1)
        self.assertEqual(self.read('报价'), [])
        self.assertNotEqual(self.read('replacement')[0][2], version)

    def test_only_new_completed_background_paths(self):
        self.fixture('new')
        self.fixture('old recording', recorded=RECORDED - 86400000)
        self.fixture('old receipt', saved='2026-01-01T04:30:00+00:00')
        self.fixture('pending', publish=False)
        self.fixture('manual', parent=self.state / 'asr/runs')
        self.fixture('experiment', parent=self.state / 'asr/evaluation/runs')
        counts = index.refresh(self.state)
        self.assertEqual((counts['eligible'], counts['outside_window'], counts['pending']), (1, 2, 1))
        self.assertEqual([row[0] for row in self.read('报价')], ['new'])

    def test_corruption_retires_indexed_rows_and_does_not_abort_healthy_jobs(self):
        good, _ = self.fixture('good')
        bad, _ = self.fixture('bad')
        index.refresh(self.state)
        receipt = bad / 'receipt.json'
        original = receipt.read_bytes()
        incomplete = dict(json.loads(original))
        del incomplete['artifact_sha256']['review.html']
        for content in (b'{', json.dumps(incomplete).encode()):
            receipt.write_bytes(content)
            result = index.refresh(self.state)
            self.assertEqual((result['eligible'], result['rejected']), (1, 1))
            self.assertEqual([r[1] for r in self.read('报价')], [good.name])
            receipt.write_bytes(original)
            self.assertEqual(index.refresh(self.state)['updated'], 1)
        for file in ('review.html', 'transcript.json'):
            artifact = bad / file
            data = artifact.read_bytes()
            artifact.write_bytes(data + b' ')
            self.assertEqual(index.refresh(self.state)['removed'], 1)
            artifact.write_bytes(data)
            self.assertEqual(index.refresh(self.state)['updated'], 1)
        original_audio = self.state / 'archive' / bad.name / 'original.audio'
        original_audio.write_bytes(b'damaged')
        self.assertEqual(index.refresh(self.state)['removed'], 1)

    def test_rejects_bad_time_even_if_hash_matches_and_does_not_follow_symlink(self):
        job, _ = self.fixture()
        transcript = job / 'transcript.json'
        doc = bg.manual.read(transcript)
        doc['segments'][0]['start_seconds'] = 9999
        write_json(transcript, doc)
        receipt_path = job / 'receipt.json'
        receipt = bg.manual.read(receipt_path)
        receipt['artifact_sha256']['transcript.json'] = bg.manual.sha256(transcript)
        write_json(receipt_path, receipt)
        self.assertEqual(index.refresh(self.state)['rejected'], 1)
        self.complete(job)
        target = job / 'redirected.json'
        transcript.rename(target)
        transcript.symlink_to(target)
        self.assertEqual(index.refresh(self.state)['rejected'], 1)

    def test_query_cli_only_prints_count_and_local_page_path(self):
        self.fixture()
        index.refresh(self.state)
        out = StringIO()
        terminal = StringIO()
        with (patch.object(index.manual, 'STATE', self.state),
              patch.object(index.sys, 'argv', ['search', 'query']),
              patch.object(index.sys, 'stdin', terminal),
              patch.object(index.sys, 'stderr', terminal),
              patch.object(index.sys, 'stdout', out),
              patch.object(index.os, 'umask'),
              patch.object(index, 'getpass', return_value='报价') as prompt):
            self.assertEqual(index.main(), 1)
            prompt.assert_not_called()
            with patch.object(terminal, 'isatty', return_value=True):
                self.assertEqual(index.main(), 0)
            prompt.assert_called_once()
        result = self.state / '.cache/search/results.html'
        self.assertEqual(out.getvalue(), f'1 matches. Open locally: {result.as_uri()}\n')
        self.assertIn('合成会议记录', result.read_text())
        self.assertNotIn('报价', terminal.getvalue())

    def test_report_points_to_seekable_span_in_original_ogg(self):
        name = find_library('sndfile')
        if not name:
            self.skipTest('libsndfile unavailable')
        lib = c.CDLL(name)
        lib.sf_open.argtypes = [c.c_char_p, c.c_int, c.POINTER(AudioInfo)]
        lib.sf_open.restype = c.c_void_p
        lib.sf_close.argtypes = [c.c_void_p]
        for f in (lib.sf_writef_float, lib.sf_readf_float):
            f.argtypes = [c.c_void_p, c.POINTER(c.c_float), c.c_longlong]
            f.restype = c.c_longlong
        lib.sf_seek.argtypes = [c.c_void_p, c.c_longlong, c.c_int]
        lib.sf_seek.restype = c.c_longlong

        def write_tone(path):
            info = AudioInfo(0, bg.RATE, 1, 0x200060)  # Ogg/Vorbis
            handle = lib.sf_open(os.fsencode(path), 0x20, c.byref(info))
            self.assertTrue(handle)
            try:
                # First two seconds silent, last second contains an audible tone.
                samples = (c.c_float * (3 * bg.RATE))()
                for i in range(2 * bg.RATE, len(samples)):
                    samples[i] = 0.6 * math.sin(2 * math.pi * 440 * i / bg.RATE)
                self.assertEqual(lib.sf_writef_float(handle, samples, len(samples)), len(samples))
            finally:
                lib.sf_close(handle)

        job, audio = self.fixture(audio_writer=write_tone)
        index.refresh(self.state)
        db = self.state / '.cache/search/search.sqlite3'
        before = db.read_bytes()
        hit, = self.read('报价')
        page = index.report(self.state, [hit])
        html = page.read_text()
        self.assertEqual(before, db.read_bytes())
        self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in (db, page, page.parent)],
                         [0o600, 0o600, 0o700])
        self.assertIn(hit[2], html)
        self.assertIn('&lt;img src=x&gt;', html)
        self.assertIn((job / 'review.html').as_uri(), html)
        media = Media()
        media.feed(html)
        source, = media.sources
        location = urlsplit(source['src'])
        self.assertEqual((source['type'], location.scheme, location.netloc), ('audio/ogg', 'file', ''))
        self.assertEqual(Path(unquote(location.path)), audio)
        self.assertEqual(location.fragment, 't=2.000000,2.500000')
        start, end = (float(t) for t in location.fragment[2:].split(','))
        info = AudioInfo()
        handle = lib.sf_open(os.fsencode(unquote(location.path)), 0x10, c.byref(info))
        self.assertTrue(handle)
        try:
            window = (c.c_float * round((end - start) * info.samplerate))()
            self.assertEqual(lib.sf_readf_float(handle, window, len(window)), len(window))
            self.assertLess(max(map(abs, window)), 0.01)
            position = round(start * info.samplerate)
            self.assertEqual(lib.sf_seek(handle, position, os.SEEK_SET), position)
            self.assertEqual(lib.sf_readf_float(handle, window, len(window)), len(window))
            self.assertGreater(max(map(abs, window)), 0.4)
        finally:
            lib.sf_close(handle)
