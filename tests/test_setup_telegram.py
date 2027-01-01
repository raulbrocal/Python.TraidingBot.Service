import tempfile
import unittest
from pathlib import Path

from setup_telegram import new_session_path


class TelegramSetupTests(unittest.TestCase):
    def test_existing_session_is_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            path = new_session_path(Path(folder))
            self.assertFalse(path.exists())
            path.write_bytes(b"fixture")
            with self.assertRaises(FileExistsError):
                new_session_path(Path(folder))
            self.assertEqual(path.read_bytes(), b"fixture")
