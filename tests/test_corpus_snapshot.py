"""Issue #45: offline snapshot identity and fail-closed synthetic boundaries."""
import copy
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from palimpsest.corpus_snapshot import (
    MAX_CORPUS_BYTES, build_snapshot, canonical_bytes, load_corpus,
    normalize_corpus, snapshot_file, write_snapshot,
)

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "evaluation/synthetic_snapshot_v1.json"
COMMIT = "a" * 40


class CorpusSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.corpus = load_corpus(FIXTURE)

    def build(self, corpus=None, **kwargs):
        return build_snapshot(self.corpus if corpus is None else corpus,
                              commit=kwargs.get("commit", COMMIT),
                              working_tree_dirty=kwargs.get("working_tree_dirty", False))

    def test_repeat_is_byte_identical_and_hashes_are_independently_recomputed(self):
        a, b = self.build(), self.build()
        self.assertEqual(canonical_bytes(a), canonical_bytes(b))
        self.assertEqual(a["corpus_sha256"], hashlib.sha256(canonical_bytes(a["corpus"])).hexdigest())
        body = {k: v for k, v in a.items() if k != "snapshot_sha256"}
        self.assertEqual(a["snapshot_sha256"], hashlib.sha256(canonical_bytes(body)).hexdigest())
        self.assertEqual(a["counts"], {"included": 3, "excluded": 1})
        for key in ("runner_version", "runner_sha256", "secret_detector_sha256", "safety_policy_version"):
            self.assertTrue(a[key])
        self.assertEqual(a["commit"], COMMIT)

    def test_record_order_object_order_and_json_whitespace_do_not_change_identity(self):
        original = self.build()
        self.corpus["records"].reverse()
        self.corpus = dict(reversed(list(self.corpus.items())))
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "fixture.json"
            path.write_text(json.dumps(self.corpus, indent=4))
            other = self.build(load_corpus(path))
        self.assertEqual(original, other)

    def test_exclusion_order_is_canonical(self):
        self.corpus["exclusions"].append({"id": "query-unrelated", "reason": "out-of-scope"})
        before = self.build()
        self.corpus["exclusions"].reverse()
        self.assertEqual(before, self.build())

    def test_text_is_not_silently_normalized(self):
        original = self.build()["corpus_sha256"]
        self.corpus["records"][0]["text"] += " "
        self.assertNotEqual(original, self.build()["corpus_sha256"])

    def test_unicode_is_preserved(self):
        self.corpus["records"][0]["text"] = "Fictional café uses 🌿 notebooks."
        report = self.build()
        self.assertIn("café".encode(), canonical_bytes(report))

    def test_versions_and_exclusion_policy_change_corpus_hash(self):
        original = self.build()["corpus_sha256"]
        mutations = [
            lambda c: c.update(corpus_version="v2"),
            lambda c: c["policy_versions"].update(retrieval="v2"),
            lambda c: c["model_versions"].update(llm="not-used-v2"),
            lambda c: c["exclusions"][0].update(reason="out-of-scope"),
            lambda c: c.update(exclusions=[]),
        ]
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                corpus = copy.deepcopy(self.corpus)
                mutate(corpus)
                self.assertNotEqual(original, self.build(corpus)["corpus_sha256"])

    def test_commit_and_dirty_state_change_snapshot_not_corpus_hash(self):
        original = self.build()
        for report in (self.build(commit="b" * 40), self.build(working_tree_dirty=True)):
            self.assertEqual(original["corpus_sha256"], report["corpus_sha256"])
            self.assertNotEqual(original["snapshot_sha256"], report["snapshot_sha256"])

    def test_excluded_text_is_absent_and_does_not_affect_effective_hash(self):
        original = self.build()
        self.assertNotIn("lighthouse", canonical_bytes(original).decode())
        self.corpus["records"][-1]["text"] = "Another reviewed fictional held-out record."
        self.assertEqual(original, self.build())

    def test_conversations_and_claimed_consent_are_rejected(self):
        for provenance in ("conversation", "consented", "redacted", None, True):
            with self.subTest(provenance=provenance):
                self.corpus["provenance"] = provenance
                with self.assertRaises(ValueError):
                    self.build()

    def test_secrets_rejected_even_in_excluded_records_without_echo(self):
        samples = ["password=synthetic-canary", "api_key: synthetic-canary",
                   "Bearer synthetic-canary", "sk-" + "x" * 24,
                   "ghp_" + "x" * 24, "github_pat_" + "x" * 24,
                   "AKIA" + "X" * 16, "-----BEGIN RSA PRIVATE KEY-----",
                   "https://person:synthetic-canary@example.invalid",
                   "refresh_cookie=synthetic-canary", "SERVICE_TOKEN=synthetic-canary"]
        for value in samples:
            for index in (0, -1):
                with self.subTest(value=value, index=index):
                    corpus = copy.deepcopy(self.corpus)
                    corpus["records"][index]["text"] = value
                    with self.assertRaises(ValueError) as error:
                        self.build(corpus)
                    self.assertNotIn(value, str(error.exception))

    def test_metadata_is_also_secret_checked(self):
        self.corpus["model_versions"]["llm"] = "ghp_" + "x" * 24
        with self.assertRaises(ValueError):
            self.build()

    def test_unknown_fields_rejected_instead_of_copying_conversation_metadata(self):
        for target in (self.corpus, self.corpus["records"][0], self.corpus["exclusions"][0]):
            target["conversation_id"] = "not-approved"
            with self.assertRaises(ValueError):
                self.build()
            del target["conversation_id"]

    def test_duplicate_ids_unknown_exclusions_and_empty_effective_corpus_rejected(self):
        bad = []
        corpus = copy.deepcopy(self.corpus)
        corpus["records"].append(corpus["records"][0])
        bad.append(corpus)
        for exclusion in ({"id": "unknown", "reason": "held-out"}, self.corpus["exclusions"][0]):
            corpus = copy.deepcopy(self.corpus)
            corpus["exclusions"].append(exclusion)
            bad.append(corpus)
        corpus = copy.deepcopy(self.corpus)
        corpus["exclusions"] = [{"id": r["id"], "reason": "held-out"} for r in corpus["records"]]
        bad.append(corpus)
        for corpus in bad:
            with self.assertRaises(ValueError):
                self.build(corpus)

    def test_required_metadata_and_invalid_record_types_fail_closed(self):
        for key in self.corpus:
            corpus = copy.deepcopy(self.corpus)
            del corpus[key]
            with self.assertRaises(ValueError):
                self.build(corpus)
        for key in ("policy_versions", "model_versions"):
            corpus = copy.deepcopy(self.corpus)
            corpus[key] = {}
            with self.assertRaises(ValueError):
                self.build(corpus)
        for text in (None, 42, "", " ", "bad\x00text", "\ud800"):
            corpus = copy.deepcopy(self.corpus)
            corpus["records"][0]["text"] = text
            with self.assertRaises(ValueError):
                self.build(corpus)

    def test_commit_and_dirty_state_validation(self):
        for value in ("abc123", "HEAD", "A" * 40, "a" * 39, None):
            with self.assertRaises(ValueError):
                self.build(commit=value)
        with self.assertRaises(ValueError):
            self.build(working_tree_dirty="false")

    def test_json_parser_rejects_duplicates_nonfinite_and_malformed_without_echo(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "bad.json"
            for text in ('{"secret-canary":1,"secret-canary":2}', '{"value":NaN}',
                         '{"value":Infinity}', '{"password=secret-canary":'):
                path.write_text(text)
                with self.assertRaises(ValueError) as error:
                    load_corpus(path)
                self.assertNotIn("secret-canary", str(error.exception))

    def test_loader_rejects_oversize_and_symlink_files_and_parent_directories(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "large.json"
            path.write_bytes(b" " * (MAX_CORPUS_BYTES + 1))
            with self.assertRaises(ValueError):
                load_corpus(path)
            (root / "alias.json").symlink_to(FIXTURE)
            with self.assertRaises(ValueError):
                load_corpus(root / "alias.json")
            (root / "alias").symlink_to(FIXTURE.parent, target_is_directory=True)
            with self.assertRaises(ValueError):
                load_corpus(root / "alias" / FIXTURE.name)

    def test_atomic_private_output_no_clobber_or_temporary_leaks(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "snapshot.json"
            report = self.build()
            write_snapshot(path, report)
            self.assertEqual(path.read_bytes(), canonical_bytes(report) + b"\n")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            with self.assertRaises(FileExistsError):
                write_snapshot(path, self.build(commit="b" * 40))
            self.assertEqual(path.read_bytes(), canonical_bytes(report) + b"\n")
            self.assertEqual([p.name for p in Path(td).iterdir()], ["snapshot.json"])

    def test_output_symlink_and_symlink_parent_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "target"
            target.write_text("preserve")
            alias = root / "alias.json"
            alias.symlink_to(target)
            with self.assertRaises(FileExistsError):
                write_snapshot(alias, self.build())
            self.assertEqual(target.read_text(), "preserve")
            (root / "diralias").symlink_to(root, target_is_directory=True)
            with self.assertRaises(ValueError):
                write_snapshot(root / "diralias" / "new.json", self.build())

    def test_missing_git_provenance_is_not_fabricated(self):
        with patch("palimpsest.corpus_snapshot.subprocess.check_output", side_effect=OSError):
            with self.assertRaises(ValueError):
                snapshot_file(FIXTURE)

    def run_cli(self, *args):
        return subprocess.run([os.sys.executable, str(ROOT / "scripts/snapshot_corpus.py"), *args],
                              cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)},
                              capture_output=True, check=False)

    def test_cli_real_git_provenance_and_two_runs_are_identical(self):
        a = self.run_cli("--corpus", str(FIXTURE))
        b = self.run_cli("--corpus", str(FIXTURE))
        self.assertEqual(a.returncode, 0, a.stderr)
        self.assertEqual(a.stdout, b.stdout)
        report = json.loads(a.stdout)
        expected = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT).decode().strip()
        self.assertEqual(report["commit"], expected)
        self.assertIsInstance(report["working_tree_dirty"], bool)

    def test_cli_rejects_unsafe_input_without_output_or_secret_diagnostics(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "unsafe.json"
            output = Path(td) / "output.json"
            self.corpus["records"][0]["text"] = "password=synthetic-canary"
            path.write_text(json.dumps(self.corpus))
            run = self.run_cli("--corpus", str(path), "--output", str(output))
            self.assertEqual(run.returncode, 2)
            self.assertEqual(run.stdout, b"")
            self.assertNotIn(b"synthetic-canary", run.stderr)
            self.assertFalse(output.exists())

    def test_cli_output_readback_and_no_clobber(self):
        with tempfile.TemporaryDirectory() as td:
            output = Path(td) / "artifact.json"
            args = ("--corpus", str(FIXTURE), "--output", str(output))
            run = self.run_cli(*args)
            self.assertEqual(run.returncode, 0, run.stderr)
            original = output.read_bytes()
            self.assertEqual(json.loads(original)["counts"]["included"], 3)
            self.assertEqual(self.run_cli(*args).returncode, 2)
            self.assertEqual(output.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
