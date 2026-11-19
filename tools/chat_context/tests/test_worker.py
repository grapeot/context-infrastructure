import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.chat_context import background as b
from tools.chat_context import worker


class WorkerContentionTests(unittest.TestCase):
    def test_contention_timeout_does_not_write_completion_receipt(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(b, 'STATE', Path(folder)):
            with patch.object(worker, 'observe', side_effect=BlockingIOError('busy')):
                result = worker.run_due('observer', force=True)
            self.assertEqual(result['status'], 'busy')
            self.assertEqual(list(Path(folder).glob('schedule/*.json')), [])
            self.assertEqual(b.state_read('observer-status.json', {})['status'], 'busy')

    def test_writer_timeout_keeps_existing_owner_exclusive(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(b, 'STATE', Path(folder)):
            with b.writer_lock():
                with self.assertRaises(BlockingIOError):
                    with b.writer_lock(timeout=0.02):
                        self.fail('must not enter while another writer holds the lock')
            with b.writer_lock(timeout=0.02):
                pass

    def test_observer_waits_for_concurrent_archive_writer(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(b, 'STATE', Path(folder)):
            acquired = threading.Event()
            release = threading.Event()

            def archiver():
                with b.writer_lock():
                    acquired.set()
                    release.wait(5)

            owner = threading.Thread(target=archiver)
            owner.start()
            self.assertTrue(acquired.wait(2))
            timer = threading.Timer(0.3, release.set)
            timer.start()
            try:
                with patch.object(b, 'prepare_next', return_value={'batch': None}):
                    self.assertEqual(worker.observe()['status'], 'empty')
            finally:
                release.set()
                timer.cancel()
                owner.join()


if __name__ == '__main__':
    unittest.main()
