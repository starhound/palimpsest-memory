import copy
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from palimpsest.repository_evaluation import allowed_source, load_corpus, run, snapshot
from unittest.mock import Mock


class RepositoryEvaluationTests(unittest.TestCase):
    def test_corpus_pins_real_defects_and_has_no_duplicate_cases(self):
        corpus = load_corpus()
        self.assertEqual(len(corpus["cases"]), 12)
        self.assertEqual(len({case["target"] for case in corpus["cases"]}), 3)

    def test_no_labels_tests_or_solutions_enter_source_snapshot(self):
        for name in ("tests/test_app.py", "evaluation/test_replay_harness.py",
                     "evaluation/repository_tasks.json", "evaluation/reports/outcome.py",
                     "docs/solution.py", ".env", "palimpsest/data/gold.json"):
            self.assertFalse(allowed_source(name), name)
        self.assertTrue(allowed_source("palimpsest/store.py"))
        self.assertTrue(allowed_source("evaluation/replay_harness.py"))
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as stream:
            for name, text in (("palimpsest/app.py", "print('source')"),
                               ("tests/test_gold.py", "hidden solution"),
                               ("evaluation/reports/solution.py", "gold")):
                body = text.encode()
                member = tarfile.TarInfo(name); member.size = len(body)
                stream.addfile(member, io.BytesIO(body))
        with tempfile.TemporaryDirectory() as temporary:
            with patch("palimpsest.repository_evaluation.git", return_value=archive.getvalue()):
                result = snapshot("pinned", Path(temporary) / "source")
            self.assertEqual(result["allowed"], ["palimpsest/app.py"])
            self.assertFalse((Path(temporary) / "source/tests").exists())
            self.assertFalse((Path(temporary) / "source/evaluation").exists())

    def test_mutable_revisions_and_unsafe_test_paths_rejected(self):
        corpus = load_corpus()
        for key, value in (("fix", "HEAD"), ("test_file", "../test_hidden.py"),
                           ("test", "test_module")):
            changed = copy.deepcopy(corpus)
            changed["cases"][0][key] = value
            with tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "cases.json"
                path.write_text(json.dumps(changed))
                with self.assertRaises(ValueError):
                    load_corpus(path)

    def test_paired_runner_completes_and_never_overwrites_existing_report(self):
        case = load_corpus()["cases"][0]
        runner = Mock(model="test-model")
        runner._run.return_value = {"provider_error": None, "denied_actions": ["command"]}

        def source(revision, root):
            root.mkdir()
            return {"revision": revision, "source_sha256": "same", "allowed": ["app.py"]}

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "result.json"
            with patch("palimpsest.repository_evaluation.load_corpus", return_value={"cases": [case]}), \
                    patch("palimpsest.repository_evaluation.git", return_value=b"pinned"), \
                    patch("palimpsest.repository_evaluation.subprocess.check_output", return_value="image"), \
                    patch("palimpsest.repository_evaluation.AgyRunner", return_value=runner), \
                    patch("palimpsest.repository_evaluation.snapshot", side_effect=source), \
                    patch("palimpsest.repository_evaluation.grade", side_effect=[
                        {"success": False, "error": None}, {"success": True, "error": None},
                        {"success": True, "error": None}, {"success": True, "error": None}]), \
                    patch("palimpsest.repository_evaluation.context", return_value=({}, 1, 1)), \
                    patch("palimpsest.repository_evaluation.run_coding_arm", return_value={
                        "unrelated_edits": 0, "total_tokens": None, "actions": ["done"]}):
                report = run(output, agents=True)
                self.assertTrue(report["agent_study_complete"], report["blockers"])
                self.assertEqual(len(report["rows"]), 2)
                self.assertEqual(report["paired"]["pairs"], 1)
                self.assertFalse(report["enable_defaults"])
                before = output.read_bytes()
                with self.assertRaises(FileExistsError):
                    run(output, agents=True)
                self.assertEqual(output.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
