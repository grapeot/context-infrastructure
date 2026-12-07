import json
from pathlib import Path
import tempfile
import unittest

from tools.plaud_ingest.__main__ import archive, recordings, sha256


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.calls = 0
        self.inventory = {'metadata': {'file_id': 'f_test', 'name': '../../outside'},
                          'contents': [{'content_type': 'AUDIO', 'object_id': 'o_test',
                                        'content_version': '1', 'object_size': 5}]}

    def call(self, *args):
        if args[-1] == '--json':
            return self.inventory
        self.calls += 1
        Path(args[-1]).write_bytes(b'audio')
        return {'file_id': 'f_test', 'object_id': 'o_test', 'bytes': 5}

    def verify(self, path):
        return {'bytes': path.stat().st_size, 'sha256': sha256(path)}

    def save(self):
        return archive('f_test', self.inventory, self.root, self.call, self.verify)

    def test_repeat_and_changed_versions(self):
        self.assertEqual(self.save(), (1, 0))
        self.assertEqual(self.save(), (0, 1))
        self.assertEqual(self.calls, 1)
        self.inventory['contents'][0]['content_version'] = '2'
        self.assertEqual(self.save(), (1, 0))
        self.assertEqual(len(list(self.root.glob('*/original.audio'))), 2)

    def test_corruption_not_silently_overwritten(self):
        self.save()
        original = next(self.root.glob('*/original.audio'))
        original.write_bytes(b'wrong')
        with self.assertRaises(RuntimeError):
            self.save()
        self.assertEqual(original.read_bytes(), b'wrong')
        self.assertEqual(self.calls, 1)

    def test_size_failure_never_committed(self):
        self.inventory['contents'][0]['object_size'] = 7
        with self.assertRaises(RuntimeError):
            self.save()
        self.assertFalse(list(self.root.glob('*/receipt.json')))
        self.assertFalse(list(self.root.glob('*/original.audio')))

    def test_interrupted_receipt_recovers_without_redownload(self):
        self.save()
        next(self.root.glob('*/receipt.json')).unlink()
        self.assertEqual(self.save(), (1, 0))
        self.assertEqual(self.calls, 1)

    def test_wrong_identity_rejected(self):
        self.inventory['metadata']['file_id'] = 'f_other'
        with self.assertRaises(RuntimeError):
            self.save()
        self.assertEqual(self.calls, 0)

    def test_pagination_and_duplicate_ids(self):
        pages = iter([
            {'schema_version': '1', 'recordings': [{'file_id': 'one'}], 'next_cursor': 'next'},
            {'schema_version': '1', 'recordings': [{'file_id': 'one'}, {'file_id': 'two'}],
             'coverage': {'complete': True}, 'next_cursor': None}])
        self.assertEqual(list(recordings(lambda *args: next(pages))), ['one', 'two'])

    def test_incomplete_listing_fails(self):
        with self.assertRaises(RuntimeError):
            list(recordings(lambda *args: {'schema_version': '1', 'recordings': [],
                                          'coverage': {'complete': False}}))

    def test_version_change_during_download_not_published(self):
        def changed(*args):
            if args[-1] == '--json':
                other = json.loads(json.dumps(self.inventory))
                other['contents'][0]['content_version'] = '2'
                return other
            return self.call(*args)
        with self.assertRaises(RuntimeError):
            archive('f_test', self.inventory, self.root, changed, self.verify)
        self.assertFalse(list(self.root.glob('*/original.audio')))
        self.assertFalse(list(self.root.glob('*/receipt.json')))


if __name__ == '__main__':
    unittest.main()
