import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from palimpsest.code_index import CodeIndex
from palimpsest.store import Store


class CodeIndexSnapshotSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "repo")
        os.mkdir(self.repo)
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        self.source = os.path.join(self.repo, "app.py")
        with open(self.source, "w") as stream:
            stream.write("def original():\n    return 1\n")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", "snapshot"], cwd=self.repo, check=True)
        self.store = Store(os.path.join(self.tmp, "memory.sqlite3"))
        self.index = CodeIndex(self.store)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def snapshot(self):
        with self.index._conn(write=False) as db:
            return tuple(db.iterdump())

    def assert_race_rolls_back(self, mutation):
        before = self.snapshot()
        read = self.index._read_source
        calls = 0

        def racing_read(root, rel):
            nonlocal calls
            calls += 1
            if calls == 2:
                mutation()
            return read(root, rel)

        with patch.object(self.index, "_read_source", side_effect=racing_read):
            with self.assertRaisesRegex(ValueError, "mixed source snapshot refused"):
                self.index.index_repository(self.repo)
        self.assertEqual(self.snapshot(), before)

    def test_dirty_edit_without_head_change_refuses_and_rolls_back(self):
        def edit():
            with open(self.source, "w") as stream:
                stream.write("def changed():\n    return 2\n")
        self.assert_race_rolls_back(edit)

    def test_delete_and_recreate_without_head_change_refuses_and_rolls_back(self):
        def replace():
            os.unlink(self.source)
            with open(self.source, "w") as stream:
                stream.write("def recreated():\n    return 3\n")
        self.assert_race_rolls_back(replace)

    def test_same_size_replacement_without_head_change_refuses_and_rolls_back(self):
        def replace():
            with open(self.source, "w") as stream:
                stream.write("def original():\n    return 2\n")
        self.assertEqual(os.path.getsize(self.source), len(b"def original():\n    return 2\n"))
        self.assert_race_rolls_back(replace)


if __name__ == "__main__":
    unittest.main()
