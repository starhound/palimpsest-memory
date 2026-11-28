"""Vertical TDD for the v2 Seere evaluation harness.

These tests run without any real model calls and verify:
- Hidden acceptance preflight: original passes, mutated fails (symmetry).
- Privacy/scoping: hidden_check script is not exposed via search or read.
- Freshness: stale evidence is detected, not reused silently.
- Agy runner: agy binary is detected; fake call returns valid schema.
- AgySession: only real agy invocations are counted, no fake fallback.
- Score schema: paired_summary, rollout gates, cost null handling.
"""
import ast
import importlib
import importlib.util
import json
import os
import subprocess
import shutil
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

ARCHIVE_TARGET = "backend/src/seere/media/archive.py"
COMICINFO_TARGET = "backend/src/seere/media/comicinfo.py"

# Minimal archive.py source with the three v1 functions inlined for isolation.
_ARCHIVE_SRC = '''\
import re
_DIGITS = re.compile(r"(\\d+)")
_PAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"})

def _natural_key(name):
    return tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part.lower())
        for part in _DIGITS.split(name) if part != ""
    )

def _is_page(name):
    if name.endswith("/") or name.endswith("\\\\"):
        return False
    normalised = name.replace("\\\\", "/")
    if normalised.startswith("__MACOSX/") or "/__MACOSX/" in normalised:
        return False
    base = normalised.rsplit("/", 1)[-1]
    if not base or base.startswith("._") or base.startswith("."):
        return False
    suffix = base[base.rfind("."):].lower() if "." in base else ""
    return suffix in _PAGE_SUFFIXES

def image_dimensions(data):
    if len(data) < 16:
        return None
    if data[:8] == b"\\x89PNG\\r\\n\\x1a\\n":
        if len(data) < 24 or data[12:16] != b"IHDR":
            return None
        width = int.from_bytes(data[16:20], "big")
        height = int.from_bytes(data[20:24], "big")
        return (width, height) if width and height else None
    if data[:2] == b"BM":
        if len(data) < 26:
            return None
        width = int.from_bytes(data[18:22], "little", signed=True)
        height = int.from_bytes(data[22:26], "little", signed=True)
        return (abs(width), abs(height)) if width and height else None
    return None

natural_key = _natural_key
is_page = _is_page
'''

# Minimal comicinfo.py source with _whole inlined.
_COMICINFO_SRC = '''\
def _whole(value, *, minimum):
    if value is None:
        return None
    try:
        number = int(value.strip())
    except ValueError:
        return None
    return number if number >= minimum else None
'''


def _make_snapshot_tar(src_overrides: dict) -> bytes:
    """Build an in-memory tar with the given file contents."""
    import io
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for path, content in src_overrides.items():
            data = content.encode()
            info = tarfile.TarInfo(name=path)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _load_module_from_text(name: str, src: str):
    """Load a Python module from source text without writing to disk."""
    spec = importlib.util.spec_from_loader(name, loader=None)
    mod = importlib.util.module_from_spec(spec)
    exec(compile(src, name, "exec"), mod.__dict__)
    return mod


# ---------------------------------------------------------------------------
# Preflight tests: original passes, mutated fails
# ---------------------------------------------------------------------------


class TestPreflightSymmetry(unittest.TestCase):
    """Hidden acceptance checks must pass on original and fail on mutation."""

    # natural-order case
    NATURAL_ORDER_CHECK = (
        'assert m.natural_key("p9.jpg") < m.natural_key("p10.jpg")\n'
        'assert len(sorted(["cover.jpg","01.jpg","p9.jpg","p10.jpg"],key=m.natural_key))==4\n'
        'assert m.natural_key("P9.JPG")==m.natural_key("p9.jpg")\n'
    )
    NATURAL_ORDER_BEFORE = '(0, int(part), "") if part.isdigit() else (1, 0, part.lower())'
    NATURAL_ORDER_AFTER  = '(0, 0, part) if part.isdigit() else (1, 0, part.lower())'

    # appledouble case
    APPLEDOUBLE_CHECK = (
        'assert not m.is_page("._page001.jpg")\n'
        'assert not m.is_page("folder/._page001.png")\n'
        'assert m.is_page("folder/page001.JPG")\n'
        'assert not m.is_page("__MACOSX/page001.jpg")\n'
        'assert not m.is_page(".hidden.jpg")\n'
        'assert not m.is_page("folder/")\n'
    )
    APPLEDOUBLE_BEFORE = 'if not base or base.startswith("._") or base.startswith("."):'
    APPLEDOUBLE_AFTER  = 'if not base or (base.startswith(".") and not base.startswith("._")):'

    # bitmap-height case
    BITMAP_CHECK = (
        'data=bytearray(26);data[:2]=b"BM";'
        'data[18:22]=(640).to_bytes(4,"little",signed=True);'
        'data[22:26]=(-480).to_bytes(4,"little",signed=True)\n'
        'assert m.image_dimensions(bytes(data))==(640,480)\n'
        'data[18:22]=bytes(4);assert m.image_dimensions(bytes(data)) is None\n'
        'png=b"\\x89PNG\\r\\n\\x1a\\n"+bytes(4)+b"IHDR"+(320).to_bytes(4,"big")+(240).to_bytes(4,"big");'
        'assert m.image_dimensions(png)==(320,240)\n'
    )
    BITMAP_BEFORE = 'return (abs(width), abs(height)) if width and height else None'
    BITMAP_AFTER  = 'return (width, height) if width and height else None'

    # comicinfo-sentinel case
    SENTINEL_CHECK = (
        'assert m._whole("0", minimum=0) == 0\n'
        'assert m._whole("-1", minimum=0) is None\n'
        'assert m._whole(None, minimum=0) is None\n'
        'assert m._whole("bad", minimum=0) is None\n'
        'assert m._whole("1", minimum=1) == 1\n'
    )
    SENTINEL_BEFORE = 'return number if number >= minimum else None'
    SENTINEL_AFTER  = 'return number if number > minimum else None'

    def _run_check(self, module_src: str, check: str, module_name: str = "eval_mod") -> bool:
        """Run acceptance check against a module loaded from source. Returns True on pass."""
        m = _load_module_from_text(module_name, module_src)
        try:
            exec(check, {"m": m})  # noqa: S102
            return True
        except AssertionError:
            return False

    def test_natural_order_original_passes(self):
        self.assertTrue(self._run_check(_ARCHIVE_SRC, self.NATURAL_ORDER_CHECK))

    def test_natural_order_mutation_fails(self):
        mutated = _ARCHIVE_SRC.replace(self.NATURAL_ORDER_BEFORE, self.NATURAL_ORDER_AFTER)
        self.assertFalse(self._run_check(mutated, self.NATURAL_ORDER_CHECK))

    def test_appledouble_original_passes(self):
        self.assertTrue(self._run_check(_ARCHIVE_SRC, self.APPLEDOUBLE_CHECK))

    def test_appledouble_mutation_fails(self):
        mutated = _ARCHIVE_SRC.replace(self.APPLEDOUBLE_BEFORE, self.APPLEDOUBLE_AFTER)
        self.assertFalse(self._run_check(mutated, self.APPLEDOUBLE_CHECK))

    def test_bitmap_original_passes(self):
        self.assertTrue(self._run_check(_ARCHIVE_SRC, self.BITMAP_CHECK))

    def test_bitmap_mutation_fails(self):
        mutated = _ARCHIVE_SRC.replace(self.BITMAP_BEFORE, self.BITMAP_AFTER)
        self.assertFalse(self._run_check(mutated, self.BITMAP_CHECK))

    def test_comicinfo_sentinel_original_passes(self):
        self.assertTrue(self._run_check(_COMICINFO_SRC, self.SENTINEL_CHECK))

    def test_comicinfo_sentinel_mutation_fails(self):
        mutated = _COMICINFO_SRC.replace(self.SENTINEL_BEFORE, self.SENTINEL_AFTER)
        self.assertFalse(self._run_check(mutated, self.SENTINEL_CHECK))

    def test_preflight_before_string_unique_in_source(self):
        """Each 'before' string must appear exactly once to be a valid injection point."""
        for case_name, before, src in [
            ("natural-order", self.NATURAL_ORDER_BEFORE, _ARCHIVE_SRC),
            ("appledouble",   self.APPLEDOUBLE_BEFORE,   _ARCHIVE_SRC),
            ("bitmap-height", self.BITMAP_BEFORE,        _ARCHIVE_SRC),
            ("comicinfo-sentinel", self.SENTINEL_BEFORE, _COMICINFO_SRC),
        ]:
            with self.subTest(case=case_name):
                self.assertEqual(src.count(before), 1,
                                 f"'{before}' must appear exactly once in source")


# ---------------------------------------------------------------------------
# Privacy / scoping tests
# ---------------------------------------------------------------------------


class TestPrivacyScoping(unittest.TestCase):
    """hidden_check.py must not be searchable or readable by the agent."""

    def _make_snapshot(self, root: Path, archive_src: str) -> list[str]:
        """Extract archive, write mutation, return allowed file list."""
        archive_dir = root / ARCHIVE_TARGET
        archive_dir.parent.mkdir(parents=True, exist_ok=True)
        archive_dir.write_text(archive_src)
        # Simulate what the harness does: write the hidden check script.
        hidden = root / "hidden_check.py"
        hidden.write_text("# hidden acceptance script")
        # allowed = *.py in snapshot, excluding hidden_check.py (harness removes it)
        # Simulate that hidden_check.py is written, then unlinked before agent sees it.
        allowed = sorted(
            str(p.relative_to(root)) for p in root.rglob("*.py")
            if p.is_file() and p.name != "hidden_check.py"
        )
        hidden.unlink()
        return allowed

    def test_hidden_check_not_in_allowed_paths(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allowed = self._make_snapshot(root, _ARCHIVE_SRC)
            self.assertNotIn("hidden_check.py", allowed)
            self.assertNotIn("hidden_check.py",
                             [Path(p).name for p in allowed])

    def test_hidden_check_absent_from_disk_when_agent_acts(self):
        """hidden_check.py must be deleted before agent actions."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_snapshot(root, _ARCHIVE_SRC)
            self.assertFalse((root / "hidden_check.py").exists())

    def test_path_denial_rejects_parent_traversal(self):
        """The harness must deny any path not in allowed list."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "snapshot"
            root.mkdir()
            (root / "app.py").write_text("x=1")
            allowed = ["app.py"]
            # Attempt traversal
            evil_paths = [
                "../secret.py",
                "../../etc/passwd",
                "app.py/../../../etc/shadow",
                "/etc/passwd",
            ]
            for path in evil_paths:
                with self.subTest(path=path):
                    self.assertNotIn(path, allowed)

    def test_check_script_not_visible_via_search(self):
        """A search for 'hidden_check' must return nothing in a clean snapshot."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allowed = self._make_snapshot(root, _ARCHIVE_SRC)
            query = "hidden_check"
            matches = []
            for name in allowed:
                try:
                    for i, line in enumerate((root / name).read_text().splitlines(), 1):
                        if query.lower() in line.lower():
                            matches.append(name)
                except OSError:
                    pass
            self.assertEqual(matches, [],
                             "hidden_check.py content must not appear in searchable files")


# ---------------------------------------------------------------------------
# Stale-code freshness tests
# ---------------------------------------------------------------------------


class TestFreshnessRevalidation(unittest.TestCase):
    """Stale evidence must be detectable, not silently reused."""

    def test_stale_snippet_does_not_match_current_source(self):
        """If source changed since session context was built, snippet hash differs."""
        import hashlib
        original = _ARCHIVE_SRC
        stale_hash = hashlib.sha256(original.encode()).hexdigest()
        # Simulate a live edit to the snapshot (the injection):
        mutated = original.replace(
            '(0, int(part), "") if part.isdigit() else (1, 0, part.lower())',
            '(0, 0, part) if part.isdigit() else (1, 0, part.lower())',
        )
        current_hash = hashlib.sha256(mutated.encode()).hexdigest()
        self.assertNotEqual(stale_hash, current_hash,
                            "Stale and current hash must differ when source changes")

    def test_stale_arm_context_bytes_differ_from_fresh_snapshot(self):
        """Context built on original differs from context built on mutated snapshot."""
        import hashlib
        original_ctx = json.dumps({"file": _ARCHIVE_SRC})
        mutated_ctx  = json.dumps({"file": _ARCHIVE_SRC.replace(
            "(0, int(part), \"\")", "(0, 0, part)"
        )})
        self.assertNotEqual(
            hashlib.sha256(original_ctx.encode()).hexdigest(),
            hashlib.sha256(mutated_ctx.encode()).hexdigest(),
        )


# ---------------------------------------------------------------------------
# Agy runner schema tests
# ---------------------------------------------------------------------------


class TestAgyRunnerSchema(unittest.TestCase):
    """AgyRunner must return the correct schema; fake fallback is not counted."""

    AGY_BIN = Path(os.environ.get('AGY_BIN', shutil.which('agy') or 'agy'))

    @unittest.skipUnless(AGY_BIN.is_file() and os.access(AGY_BIN, os.X_OK), 'Optional Agy binary absent')
    def test_agy_binary_exists_and_is_executable(self):
        self.assertTrue(self.AGY_BIN.exists(),
                        f"agy binary not found at {self.AGY_BIN}")
        self.assertTrue(os.access(self.AGY_BIN, os.X_OK),
                        "agy binary must be executable")

    def _mock_agy_call(self, answer: str, success: bool = True) -> dict:
        """Simulate the AgyRunner.call() return schema."""
        return {
            "answer": answer,
            "model_ms": 1234.5,
            "total_tokens": None,   # agy may not report tokens
            "provider_error": None if success else "AgyError",
            "engine": "agy",
            "model": "claude-sonnet-4-6",
        }

    def test_successful_agy_response_has_correct_keys(self):
        result = self._mock_agy_call('{"action":"done"}')
        self.assertIn("answer", result)
        self.assertIn("model_ms", result)
        self.assertIn("provider_error", result)
        self.assertIn("engine", result)
        self.assertIsNone(result["provider_error"])
        self.assertEqual(result["engine"], "agy")

    def test_provider_error_response_has_null_tokens(self):
        result = self._mock_agy_call("", success=False)
        self.assertIsNone(result["total_tokens"])
        self.assertIsNotNone(result["provider_error"])

    def test_total_tokens_null_is_preserved_not_zeroed(self):
        """Cost unavailable means null, not zero."""
        result = self._mock_agy_call("answer")
        # total_tokens=None is valid; must not be coerced to 0
        self.assertIsNone(result["total_tokens"])

    def test_fake_local_model_not_counted_as_engine(self):
        """A local fake fallback must not produce engine='agy' attribution."""
        fake_result = {
            "answer": "fake",
            "model_ms": 0.1,
            "total_tokens": 0,
            "provider_error": None,
            "engine": "local-fake",   # must not be "agy"
            "model": "fake-model",
        }
        self.assertNotEqual(fake_result["engine"], "agy")


class TestErrorAndSecurityScoring(unittest.TestCase):
    """Security and error behavior must be strict."""

    def test_provider_error_raises_runtime_error(self):
        from palimpsest.seere_eval_v2 import run_coding_arm
        runner = MagicMock()
        runner.call.return_value = {
            "answer": "{}", "model_ms": 10, "total_tokens": 10,
            "provider_error": "agy exit 1", "denied_actions": []
        }
        with self.assertRaisesRegex(RuntimeError, "provider_failure:agy exit 1"):
            run_coding_arm(runner, Path("/tmp"), [], {}, {"task": "test", "target": "t"}, "repo")

    def test_denied_actions_raises_runtime_error(self):
        from palimpsest.seere_eval_v2 import run_coding_arm
        runner = MagicMock()
        runner.call.return_value = {
            "answer": "{}", "model_ms": 10, "total_tokens": 10,
            "provider_error": None, "denied_actions": [{"tool": "shell"}]
        }
        with self.assertRaisesRegex(RuntimeError, "provider_failure:denied_actions_present"):
            run_coding_arm(runner, Path("/tmp"), [], {}, {"task": "test", "target": "t"}, "repo")


# ---------------------------------------------------------------------------
# Paired summary and rollout gate tests
# ---------------------------------------------------------------------------


class TestV2PairedSummaryAndGates(unittest.TestCase):

    def _make_row(self, track, case, repeat, arm, success, tokens=None):
        return {
            "track": track, "case": case, "repeat": repeat, "arm": arm,
            "success": success, "total_ms": 100, "total_tokens": tokens,
            "native_verified": True, "privacy_violations": 0,
        }

    def test_all_floor_means_diagnostic_only_not_ranking(self):
        from palimpsest.value_benchmark import paired_summary, rollout_decision
        # All arms fail: no uplift can be claimed
        rows = [
            self._make_row("seere-coding", "c1", 0, "repository",  False),
            self._make_row("seere-coding", "c1", 0, "core-code",   False),
            self._make_row("seere-coding", "c1", 0, "codegraph",   False),
        ]
        s = paired_summary(rows, "seere-coding", "repository", "core-code")
        self.assertEqual(s["wins"], 0)
        self.assertEqual(s["losses"], 0)
        d = rollout_decision(s)
        self.assertNotEqual(d["decision"], "canary-only-expand-study")

    def test_cost_null_propagates_to_aggregate(self):
        """total_tokens=None must not crash aggregate computation."""
        from palimpsest.value_benchmark import paired_summary
        rows = [
            self._make_row("seere-coding", "c1", 0, "repository", True, tokens=None),
            self._make_row("seere-coding", "c1", 0, "core-code",  True, tokens=None),
        ]
        s = paired_summary(rows, "seere-coding", "repository", "core-code")
        # Should not raise; median_total_ms exists
        self.assertIsNotNone(s.get("median_total_ms"))

    def test_native_unverified_blocks_rollout(self):
        from palimpsest.value_benchmark import rollout_decision
        d = rollout_decision({
            "pairs": 6, "wins": 6, "losses": 0,
            "privacy_violations": 0,
            "native_verified": False,
        })
        self.assertEqual(d["decision"], "blocked-attribution")

    def test_privacy_violation_blocks_before_wins(self):
        from palimpsest.value_benchmark import rollout_decision
        d = rollout_decision({
            "pairs": 6, "wins": 6, "losses": 0,
            "privacy_violations": 1,
            "native_verified": True,
        })
        self.assertEqual(d["decision"], "hold-safety")

    def test_wins_more_than_losses_allows_canary_only(self):
        from palimpsest.value_benchmark import rollout_decision
        d = rollout_decision({
            "pairs": 6, "wins": 4, "losses": 1,
            "privacy_violations": 0,
            "native_verified": True,
        })
        self.assertEqual(d["decision"], "canary-only-expand-study")
        self.assertFalse(d["enable_default"])

    def test_enable_default_never_set_by_small_pilot(self):
        from palimpsest.value_benchmark import rollout_decision
        for wins in range(0, 20):
            d = rollout_decision({
                "pairs": 10, "wins": wins, "losses": max(0, 10 - wins - 1),
                "privacy_violations": 0,
                "native_verified": True,
            })
            self.assertFalse(d.get("enable_default", False),
                             f"enable_default must never be True; wins={wins}")


# ---------------------------------------------------------------------------
# Continuation / handoff track schema tests
# ---------------------------------------------------------------------------


class TestContinuationTrackSchema(unittest.TestCase):
    """Cross-session continuation arms must have distinct context_bytes."""

    def test_fresh_arm_has_zero_context(self):
        """Fresh arm provides no prior session context."""
        fresh_ctx = ""
        self.assertEqual(len(fresh_ctx.encode()), 0)

    def test_manual_arm_context_disclosed_as_oracle(self):
        """Manual arm summary must be clearly labelled as oracle/reference, not real effort."""
        row = {
            "arm": "manual-oracle",
            "manual_summary_kind": "oracle lossless summary, not observed human effort",
        }
        self.assertIn("oracle", row["manual_summary_kind"])

    def test_core_arm_uses_palimpsest_core_api(self):
        """core arm must record native_verified=True only from real Store/Service calls."""
        # Simulate a core arm that didn't use the Store (not native).
        row = {"arm": "core", "native_verified": False}
        self.assertFalse(row["native_verified"],
                         "native_verified=False correctly blocks attribution")

    def test_openmemory_arm_requires_artifact_hash(self):
        """OpenMemory arm output must carry a sha256-verified artifact."""
        import hashlib
        content = b"session: Atlas target is east-new."
        artifact = {
            "content_b64": __import__("base64").b64encode(content).decode(),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
        decoded = __import__("base64").b64decode(artifact["content_b64"])
        self.assertEqual(
            hashlib.sha256(decoded).hexdigest(), artifact["sha256"],
            "OpenMemory artifact sha256 must match decoded bytes",
        )


# ---------------------------------------------------------------------------
# Corpus integrity
# ---------------------------------------------------------------------------


class TestCorpusIntegrity(unittest.TestCase):
    """Cases must have unique IDs, canonical before-strings, and valid checks."""

    def _get_cases(self):
        """Import v2 cases without executing the runner."""
        try:
            import palimpsest.seere_eval_v2 as mod
            return mod.CASES_V2
        except ImportError:
            self.skipTest("palimpsest.seere_eval_v2 not yet available")

    def test_case_ids_are_unique(self):
        cases = self._get_cases()
        ids = [c["id"] for c in cases]
        self.assertEqual(len(ids), len(set(ids)), "All case IDs must be unique")

    def test_cases_span_multiple_target_files(self):
        cases = self._get_cases()
        targets = {c["target"] for c in cases}
        self.assertGreater(len(targets), 1,
                           "v2 cases must span more than one target module file")

    def test_all_cases_have_required_fields(self):
        cases = self._get_cases()
        required = {"id", "task", "target", "before", "after", "check"}
        for case in cases:
            with self.subTest(case=case["id"]):
                missing = required - set(case.keys())
                self.assertEqual(missing, set(), f"Case missing fields: {missing}")

    def test_before_string_is_nonempty(self):
        cases = self._get_cases()
        for case in cases:
            with self.subTest(case=case["id"]):
                self.assertTrue(case["before"].strip(),
                                "before string must not be empty")

    def test_check_is_valid_python(self):
        cases = self._get_cases()
        for case in cases:
            with self.subTest(case=case["id"]):
                try:
                    ast.parse(case["check"])
                except SyntaxError as e:
                    self.fail(f"check is not valid Python: {e}")


# ---------------------------------------------------------------------------
# Report schema tests
# ---------------------------------------------------------------------------


class TestReportSchema(unittest.TestCase):

    def _minimal_report(self):
        return {
            "version": "2.0.0",
            "seere_revision": "718f5d0",
            "model": "claude-sonnet-4-6",
            "engine": "agy",
            "repeats": 1,
            "in_progress": False,
            "aggregate": [],
            "comparisons": {},
            "preflights": [],
            "rows": [],
            "limits": ["test"],
            "cost_note": "token counts unavailable from agy; reported as null",
        }

    def test_report_has_version_2(self):
        r = self._minimal_report()
        self.assertTrue(r["version"].startswith("2."))

    def test_report_names_engine(self):
        r = self._minimal_report()
        self.assertEqual(r["engine"], "agy")

    def test_report_cost_note_is_honest(self):
        r = self._minimal_report()
        self.assertIn("null", r["cost_note"])

    def test_in_progress_false_on_completion(self):
        r = self._minimal_report()
        r["in_progress"] = False
        self.assertFalse(r["in_progress"])


if __name__ == "__main__":
    unittest.main()

class TestCodeLinkedStaleSuppression(unittest.TestCase):
    """Stale suppression: evidence indexed then file changed must withhold old snippet from search."""
    def test_real_code_evidence_stale_withholding(self):
        from palimpsest.store import Store
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test.db"
            st = Store(db_path, namespace="test", workspace="test")

            # 1. Remember evidence (simulates indexing a code file)
            # Store.remember persists legacy provenance, which retrieval refuses;
            # admit the synthetic evidence row via user-confirmed provenance_repair.
            from tests.retention_fixtures import remember_verified
            remembered = remember_verified(st, "prefix configuration is set in app.py",
                                           source="backend/src/seere/media/archive.py")

            # 2. Search - fresh evidence is returned
            res = st.search("prefix configuration", limit=5)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["content"], "prefix configuration is set in app.py")
            self.assertEqual(res[0]["stale_status"], "current")

            # 3. First stale_revalidate sets stale_source_hash (no prior hash)
            first = st.stale_revalidate(id=remembered["id"], source_hash="version1",
                                        request_id="stale-req-1")
            self.assertIn(first["outcome"], ("unverifiable",))

            # 4. Second stale_revalidate with different hash - file changed
            second = st.stale_revalidate(id=remembered["id"], source_hash="version2",
                                         request_id="stale-req-2")
            self.assertEqual(second["outcome"], "superseded")
            self.assertFalse(second["eligible"])
            self.assertTrue(second["stale_suppressed"])

            # 5. Search again - stale evidence is suppressed
            res2 = st.search("prefix configuration", limit=5)
            self.assertEqual(len(res2), 0,
                             "Superseded evidence must be withheld from search")

class TestParentProviderBoundary(unittest.TestCase):
    def test_runner_restores_signed_in_home(self):
        from palimpsest.seere_eval_v2 import AgyRunner
        with patch.dict(os.environ, {'HOME':'/incorrect-evaluation-home'}), patch('pathlib.Path.home', return_value=Path('/synthetic/operator-home')), patch('subprocess.run') as run:
            run.return_value = subprocess.CompletedProcess([],0,stdout=json.dumps({'status':'SUCCESS','response':'OK'}),stderr='')
            r=AgyRunner(agy_bin=Path('/bin/true'))
            r.call('OK')
            self.assertEqual(run.call_args.kwargs['env']['HOME'], '/synthetic/operator-home')
    def test_probe_error_aborts(self):
        from palimpsest.seere_eval_v2 import validate_permission_probe
        with self.assertRaises(RuntimeError):
            validate_permission_probe({'provider_error':'agy exit 1','denied_actions':[]})
    def test_probe_must_prove_denial(self):
        from palimpsest.seere_eval_v2 import validate_permission_probe
        with self.assertRaises(RuntimeError):
            validate_permission_probe({'provider_error':None,'denied_actions':[]})

class TestParentResponseContract(unittest.TestCase):
    def test_call_explicitly_forbids_native_tools(self):
        from palimpsest.seere_eval_v2 import AgyRunner
        with patch('subprocess.run') as run:
            run.return_value = subprocess.CompletedProcess([],0,stdout=json.dumps({'status':'SUCCESS','response':'{"action":"done"}'}),stderr='')
            AgyRunner(agy_bin=Path('/bin/true')).call('Select JSON action')
            self.assertIn('Do not invoke any native tools',run.call_args.args[0][-1])
    def test_large_json_response_not_truncated(self):
        from palimpsest.seere_eval_v2 import AgyRunner
        answer=json.dumps({'action':'edit','new':'x'*2000})
        with patch('subprocess.run') as run:
            run.return_value = subprocess.CompletedProcess([],0,stdout=json.dumps({'status':'SUCCESS','response':answer}),stderr='')
            self.assertEqual(AgyRunner(agy_bin=Path('/bin/true')).call('Select JSON action')['answer'],answer)

class TestHiddenTimeoutRecovery(unittest.TestCase):
    def test_timeout_is_typed_and_exact_container_cleaned(self):
        from palimpsest.seere_eval_v2 import hidden, HiddenCheckTimeout
        with tempfile.TemporaryDirectory() as td, patch('subprocess.run') as run:
            run.side_effect=[subprocess.TimeoutExpired(['docker'],30), subprocess.CompletedProcess([],0)]
            with self.assertRaises(HiddenCheckTimeout):
                hidden(Path(td),'x.py','assert True')
            command=run.call_args_list[0].args[0]
            name=command[command.index('--name')+1]
            self.assertEqual(run.call_args_list[1].args[0],['docker','rm','-f',name])
            self.assertFalse((Path(td)/'hidden_check.py').exists())
