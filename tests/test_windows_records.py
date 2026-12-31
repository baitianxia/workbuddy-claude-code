"""How WorkBuddy's own records are read while it may replace them."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'windows/app'))
import engine, winfs, winorigin
sys.path.pop(0)


class SharedRecord(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / 'private'
        folder.mkdir(mode=0o700)
        self.path = folder / 'task.jsonl'
        self.path.write_bytes(b'{"n":1}\n{"n":2}\n')
        self.path.chmod(0o600)

    def test_reading_a_workbuddy_record_does_not_lock_it(self):
        with patch.object(winfs, 'reading', wraps=winfs.reading) as reading:
            self.assertEqual(winorigin.record_tail(self.path, 64), self.path.read_bytes())
            self.assertEqual(engine._real_read_record(self.path, 64), self.path.read_bytes())
        self.assertEqual([entry.kwargs.get('shared') for entry in reading.call_args_list], [True, True])

    @unittest.skipUnless(os.name == 'nt', 'Windows file sharing')
    def test_owner_can_move_a_shared_record_but_not_a_pinned_file(self):
        moved = self.path.with_name('moved.jsonl')
        with self.assertRaises(PermissionError), winfs.reading(self.path) as (stream, _):
            os.replace(self.path, moved)
        with self.assertRaises((FileNotFoundError, PermissionError)), winfs.reading(self.path, shared=True) as (stream, _):
            os.replace(self.path, moved)
            self.assertTrue(stream.read())
        self.assertTrue(moved.is_file())


if __name__ == '__main__':
    unittest.main()
