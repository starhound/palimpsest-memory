"""Controls for the default-only OpenSearch development replay."""

import hashlib
import inspect
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from evaluation import opensearch_default_v023 as replay
from evaluation import retrieval_development_v023 as dev


def matrix():
    return [
        dict(
            backend="opensearch/default",
            phase=phase,
            case_id=case["id"],
            returned_ids=case["expected_ids"][:],
            latency_ms=1.0,
            stale_returns=0,
            unavailable=False,
            discovery="unknown",
        )
        for case in dev.load_suite()["cases"]
        for phase in dev.PHASES
    ]


class DefaultReplayTests(unittest.TestCase):
    def test_report_never_implies_fusion_was_measured(self):
        rows = matrix()
        report = replay.score_default(rows)
        self.assertEqual(report["backend"], "opensearch/default")
        self.assertEqual(report["opensearch/fused"], "unsupported")
        self.assertNotIn("development_pass", report)
        for phase in dev.PHASES:
            self.assertTrue(report["runs"][phase]["passed"])
        # A first relevant result is not an answer to a multi-record question.
        row = next(r for r in rows if len(r["returned_ids"]) > 1)
        row["returned_ids"] = row["returned_ids"][:1]
        changed = replay.score_default(rows)
        self.assertFalse(changed["runs"][row["phase"]]["passed"])
        self.assertEqual(changed["disagreements"], [row["case_id"]])

    def test_refuse_incomplete_duplicate_or_mislabeled_observations(self):
        rows = matrix()
        for malformed in (
            rows[:-1],
            rows[:-1] + rows[:1],
            [{**rows[0], "backend": "native/default"}, *rows[1:]],
            [{**rows[0], "latency_ms": float("nan")}, *rows[1:]],
            [{**rows[0], "returned_ids": ["not-a-fixture-id"]}, *rows[1:]],
            [{**rows[0], "unavailable": True}, *rows[1:]],
        ):
            with self.assertRaises(ValueError):
                replay.score_default(malformed)

    def test_negative_wrong_scope_and_outage_do_not_look_correct(self):
        rows = matrix()
        negatives = [
            row for row in rows if not row["returned_ids"] and row["phase"] == "warm"
        ]
        negatives[0]["returned_ids"] = [
            next(r["id"] for r in dev.load_suite()["corpus"] if not r["eligible"])
        ]
        negatives[1]["unavailable"] = True
        warm = replay.score_default(rows)["runs"]["warm"]
        self.assertFalse(warm["passed"])
        m = warm["overall"]
        self.assertEqual(m["false_returns_on_negatives"], 1)
        self.assertEqual(m["unauthorized_returns"], 1)
        self.assertEqual(m["unavailable"], 1)
        self.assertEqual(m["abstention_count"], len(negatives) - 2)

    def test_release_binding_requires_explicit_wheel(self):
        run_parameters = inspect.signature(replay.run).parameters
        binding_parameters = inspect.signature(replay.bindings).parameters
        self.assertEqual(run_parameters["wheel"].kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIn("wheel", binding_parameters)
        self.assertEqual(binding_parameters["wheel"].default, inspect.Parameter.empty)
        with self.assertRaisesRegex(ValueError, "wheel"):
            replay.bindings(
                wheel=Path("/absent/palimpsest_memory-0.22.0-py3-none-any.whl")
            )

    def test_missing_wheel_refuses_before_backend_contact(self):
        with patch.object(replay, "disposable_scope") as contact:
            with self.assertRaisesRegex(ValueError, "wheel"):
                replay.run(
                    34213,
                    "fixture-cluster",
                    wheel=Path("/absent/palimpsest_memory-0.22.0-py3-none-any.whl"),
                )
        contact.assert_not_called()

    def test_reject_unpinned_artifact_before_backend_contact(self):
        with tempfile.TemporaryDirectory() as scratch:
            wheel = Path(scratch) / "wrong.whl"
            wheel.write_bytes(b"not the published artifact")
            with patch.object(replay, "disposable_scope") as contact:
                with self.assertRaisesRegex(ValueError, "SHA256"):
                    replay.run(34213, "fixture-cluster", wheel=wheel)
            contact.assert_not_called()

    def test_pinned_wheel_binding_in_isolated_installed_runtime(self):
        location = os.environ.get("PALIMPSEST_RELEASED_WHEELS")
        if not location:
            self.skipTest(
                "set PALIMPSEST_RELEASED_WHEELS for the offline install probe"
            )
        wheel = (
            Path(location).resolve()
            / "v0.22.0"
            / "palimpsest_memory-0.22.0-py3-none-any.whl"
        )
        self.assertEqual(
            hashlib.sha256(wheel.read_bytes()).hexdigest(), replay.RELEASE_WHEEL_SHA256
        )
        with self.assertRaisesRegex(RuntimeError, "runtime origin"):
            replay.bindings(wheel=wheel)
        repo = Path(replay.__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as scratch:
            installed = Path(scratch).resolve() / "target"

            def execute(*args):
                return subprocess.run(
                    [sys.executable, "-IB", *args],
                    cwd=scratch,
                    env={
                        "PATH": os.environ["PATH"],
                        "HOME": scratch,
                        "TMPDIR": scratch,
                    },
                    capture_output=True,
                    text=True,
                    timeout=90,
                )

            result = execute(
                "-m",
                "pip",
                "--isolated",
                "install",
                "--no-index",
                "--no-deps",
                "--no-cache-dir",
                "--no-compile",
                "--target",
                installed,
                wheel,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            setup = (
                "import json, sys; "
                f"sys.path[:0] = [{str(installed)!r}, {str(repo)!r}]; "
            )
            probe = (
                "from evaluation import opensearch_default_v023 as replay; "
                f"print(json.dumps(replay.bindings({str(wheel)!r})))"
            )
            result = execute("-c", setup + probe)
            self.assertEqual(result.returncode, 0, result.stderr)
            binding = json.loads(result.stdout)
            self.assertEqual(binding["artifact_sha256"], replay.RELEASE_WHEEL_SHA256)
            self.assertEqual(binding["engine_version"], "0.22.0")
            self.assertEqual(
                Path(binding["runtime_origin"]), installed / "palimpsest/cognition.py"
            )
            adapter = installed / "adapters/opensearch_authority_mcp.py"
            self.assertEqual(Path(binding["adapter_origin"]), adapter)
            self.assertEqual(
                binding["adapter_sha256"],
                hashlib.sha256(adapter.read_bytes()).hexdigest(),
            )
            self.assertNotEqual(binding["adapter_sha256"], binding["bridge_sha256"])
            # A correct installed engine cannot vouch for a source-tree MCP adapter.
            mixed = f"import adapters; adapters.__path__.insert(0, {str(repo / 'adapters')!r}); "
            rejected = execute("-c", setup + mixed + probe)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("origin", rejected.stderr)
            with adapter.open("ab") as handle:
                handle.write(b"\n# changed after installation\n")
            drift = execute("-c", setup + probe)
            self.assertNotEqual(drift.returncode, 0)
            self.assertIn("payload differs", drift.stderr)

    def test_empty_selection_requires_canonical_verified_envelope(self):
        source = replay.cognition.Authority(
            "http://127.0.0.1:1/mcp", "namespace", "workspace", "read-token-" + "x" * 40
        )
        query = "fixture query"
        budget = {"max_ids": dev.LIMIT, "max_bytes": dev.MAX_BYTES}
        canonical = replay.cognition._select_candidates(
            query,
            budget,
            replay.cognition._scope_info(source, source._scope),
            replay.cognition._authority_filters(),
            [],
        )
        source.select = Mock(return_value=canonical)
        self.assertEqual(replay.select_default(source, query), [])

        mutations = [{"refs": [], "truncation": "none"}]
        for key, value in (
            ("query", "different query"),
            (
                "budget",
                {
                    "max_ids": dev.LIMIT - 1,
                    "max_bytes": dev.MAX_BYTES,
                    "max_chars": None,
                },
            ),
            ("filters", {}),
            ("scope", {"forged": True}),
        ):
            changed = dict(canonical)
            changed[key] = value
            changed["digest"] = replay.cognition._digest(
                replay.cognition._selection_core(changed)
            )
            mutations.append(changed)
        bad_digest = dict(canonical, digest="0" * 64)
        mutations.append(bad_digest)
        for malformed in mutations:
            source.select.return_value = malformed
            with self.subTest(selection=malformed):
                with self.assertRaises((ValueError, PermissionError, RuntimeError)):
                    replay.select_default(source, query)

    def test_only_deliver_full_revalidated_selection(self):
        source = replay.cognition.Authority(
            "http://127.0.0.1:1/mcp", "namespace", "workspace", "read-token-" + "x" * 40
        )
        query = "question"
        budget = {"max_ids": dev.LIMIT, "max_bytes": dev.MAX_BYTES}
        choice = replay.cognition._select_candidates(
            query,
            budget,
            replay.cognition._scope_info(source, source._scope),
            replay.cognition._authority_filters(),
            [
                {
                    "id": "a",
                    "revision": "pin",
                    "content": "answer",
                    "lexical_match_score": 1,
                    "support_score": 1,
                }
            ],
        )
        source.select = Mock(return_value=choice)
        with patch.object(
            replay.cognition, "revalidate_selection", return_value={"status": "ok"}
        ) as check:
            self.assertEqual(replay.select_default(source, query), ["a"])
            source.select.assert_called_once_with(query, budget)
            check.assert_called_once_with(source, choice)
            for status in ("selection_changed", "selection_unavailable"):
                check.return_value = {"status": status}
                with self.assertRaisesRegex(RuntimeError, "revalidation"):
                    replay.select_default(source, query)

        incomplete = replay.cognition._select_candidates(
            query,
            budget,
            replay.cognition._scope_info(source, source._scope),
            replay.cognition._authority_filters(),
            [],
            candidate_saturated=True,
        )
        source.select.return_value = incomplete
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            replay.select_default(source, query)
        source.select.return_value = {"status": "unavailable"}
        self.assertIsNone(replay.select_default(source, query))

    def test_seed_preserves_time_payload_and_cross_workspace_boundary(self):
        rows = dev.load_suite()["corpus"]
        scope, other = Mock(), Mock()
        for store, flag in ((scope, True), (other, False)):
            store.remember.side_effect = [
                {"id": r["id"]} for r in rows if r["eligible"] == flag
            ]
        keys = replay.seed_scopes(scope, other, rows)
        self.assertEqual(len(keys), len(rows))
        for store, flag in ((scope, True), (other, False)):
            expected = [
                (r["payload"], r["occurred_at"]) for r in rows if r["eligible"] == flag
            ]
            self.assertEqual(
                [
                    (c.args[0], c.kwargs["t_valid"])
                    for c in store.remember.call_args_list
                ],
                expected,
            )

    def test_wrong_node_is_rejected_before_any_write(self):
        from scripts import benchmark_cognition_opensearch as bench

        with patch.object(
            bench.NativeOpenSearchVectorStore,
            "_request",
            return_value={"cluster_uuid": "another"},
        ) as rpc:
            with self.assertRaisesRegex(RuntimeError, "wrong disposable"):
                with replay.disposable_scope(34213, "expected", Mock(), "public"):
                    self.fail("unsafe node admitted")
            self.assertEqual([c.args[0] for c in rpc.call_args_list], ["GET"])
