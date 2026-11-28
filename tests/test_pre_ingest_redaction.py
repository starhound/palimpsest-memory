# Issue 13: invented corpus, disposable SQLite, real serialization probes.
#
# The provider cases originally exercised the Mem0 extractor.  Mem0 was retired
# in 0.6.0; the same assertions now run against the native explicit capture
# (palimpsest.candidate_capture), which has no provider at all: statements are
# supplied by the caller, redacted, receipt-bound and consent-gated.
import hashlib
import io
import json
import logging
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from contracts.operations import IdempotencyConflict
from palimpsest.candidate_capture import propose_candidates
from palimpsest.ingestion import redact_secrets
from palimpsest.redaction import redact
from palimpsest.service import Service
from palimpsest.store import Store

# The legacy receipt replay executes the actual assigned-base source_turns
# implementation. That object lives in upstream ancestry; a public source-only
# snapshot ships a single squashed commit, so it is absent unless fetched from
# history. Report the absence explicitly rather than erroring in git.
LEGACY_BASE_COMMIT = "8a0e19b0b2251dcc116850a6c1b37e96f996e0c3"


def legacy_base_source():
    """Return the historical source_turns.py text, or None when unavailable."""
    root = Path(__file__).resolve().parents[1]
    try:
        return subprocess.check_output(
            ["git", "-C", str(root), "show",
             LEGACY_BASE_COMMIT + ":palimpsest/source_turns.py"],
            text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        return None

SENSITIVE = (
    "password=synthetic-pass-13",
    "token=synthetic-token",
    "client_secret=synthetic-client",
    "+12025550100",
    "aa:bb:cc:dd:ee:13",
    "db-13.corp",
    "{\"password\": \"synthetic spaced pass\"}",
    "api_key = \"synthetic quoted key\"",
    'Authorization: Bearer synthetic-fixture-token',
    'Cookie: synthetic-fixture',
    "refresh_token: synthetic-refresh",
    'sk-synthetic-fixture-token',
    'ghp_syntheticfixturetoken00',
    'github_pat_syntheticfixturetoken00',
    'AKIASYNTHETICFIXTUR0',
    'eyJzeW50aGV0aWM.c3ludGhldGlj.Zml4dHVyZQ',
    '-----BEGIN SYNTHETIC PRIVATE KEY-----',
    '-----BEGIN SYNTHETIC PRIVATE KEY-----',
    "postgresql://synthetic:synthetic@db.example.test:5432/db",
    "synthetic.person@example.test",
    "+1 (202) 555-0198",
    "10.255.0.17:5432",
    "[fd12:3456:789a::1]:443",
    "db-13.svc.cluster.local",
    "https://internal.example.test/private?token=synthetic-query",
    "/home/synthetic/.ssh/id_rsa",
    "C:\\Users\\Synthetic\\private.key",
    "host=synthetic-db-13",
    "arn:aws:iam::123456789012:role/synthetic",
    "i-0123456789abcdef0",
)
NEAR_MISSES = (
    "remember that my favorite color is blue",
    "remember that password managers are useful",
    "remember that the token budget is 4096",
    "remember that API key rotation is monthly",
    "remember that I prefer tea at 10:30",
    "remember that release version 1.2.3 is stable",
    "remember that 2026-01-13 is a synthetic date",
    "remember that ssh is a protocol",
    "remember that my preference is dark mode",
)

class PreIngestRedactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "synthetic.db"
        self.store = Store(self.path, namespace="synthetic", workspace="w")
        self.svc = Service(self.store)
        self.log = io.StringIO()
        handler = logging.StreamHandler(self.log)
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)

    def capture(self, content, **kw):
        return self.svc.dispatch("ingest_turn", dict(conversation_id="c", session_id="s", turn_id="t", content=content, **kw))

    def dump(self):
        with self.store._connection() as db:
            return "\n".join(db.iterdump())

    def test_corpus_quarantined_before_extraction_sql_and_logs(self):
        for i, secret in enumerate(SENSITIVE):
            with self.subTest(case=i):
                content = "remember that " + secret
                with patch("palimpsest.source_turns.extract_explicit") as extract:
                    result = self.svc.dispatch("ingest_turn", dict(conversation_id="c", session_id="s", turn_id=str(i), content=content, request_id="r" + str(i)))
                self.assertEqual(result["status"], "rejected_secret")
                self.assertIsNone(result["candidate_id"])
                extract.assert_not_called()
                self.assertEqual(redact_secrets(content), ("[REDACTED_SECRET]", True))
                serialized = self.dump() + json.dumps(result) + self.log.getvalue()
                self.assertNotIn(secret, serialized)
                self.assertNotIn(hashlib.sha256(content.encode()).hexdigest(), serialized)
                self.assertEqual(redact(content), ("[REDACTED_SECRET]", True))
        self.assertEqual(self.store.candidate_list(), [])
        self.assertEqual(self.store.list_facts(), [])

    def test_key_permissions_loss_and_independent_database_commitments(self):
        content = "password=synthetic-key-bound"
        first = self.capture(content)
        keypath = Path(str(self.path) + ".capture-key")
        self.assertEqual(keypath.stat().st_mode & 0o777, 0o600)
        other = Store(Path(self.tmp.name) / "other.db", namespace="synthetic", workspace="w")
        second = other.ingest_turn("c", "s", "t", content)
        self.assertNotEqual(first["evidence"]["content_hash"], second["evidence"]["content_hash"])
        saved = keypath.read_bytes()
        keypath.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "commitment key unavailable"):
            self.capture(content)
        keypath.chmod(0o600)
        keypath.unlink()
        with self.assertRaisesRegex(ValueError, "commitment key unavailable"):
            self.capture(content)
        keypath.write_bytes(saved)
        self.assertEqual(self.capture(content), first)

    def test_legacy_receipt_replays_without_rewrite_even_with_new_detection(self):
        import types
        # Execute actual assigned-base implementation on synthetic data only.
        code = legacy_base_source()
        if code is None:
            self.skipTest(
                "assigned-base source_turns %s is not present in this "
                "source-only snapshot" % LEGACY_BASE_COMMIT)
        module = types.ModuleType("palimpsest.legacy_capture")
        module.__package__ = "palimpsest"
        exec(compile(code, "base_source_turns", "exec"), module.__dict__)
        content = "remember that password=synthetic-legacy"
        first = module.ingest(self.store, "c", "s", "t", content, request_id="legacy")
        before = self.dump()
        self.assertEqual(self.capture(content, request_id="legacy"), first)
        self.assertEqual(self.capture(content), first)
        self.assertEqual(self.dump(), before)
        with self.assertRaises(IdempotencyConflict):
            self.capture("remember that password=synthetic-changed")
        legacy_session = "session-" + hashlib.sha256(content.encode()).hexdigest()[:8]
        # Historical rows written by the retired Mem0 extractor keep their receipt;
        # the native explicit capture neither rewrites nor adopts them.
        module.ingest(self.store, "capture", legacy_session, "old", content, extractor_version="mem0ai-0.1.118")
        before = self.dump()
        with self.assertRaisesRegex(IdempotencyConflict, "legacy evidence requires explicit reconciliation"):
            propose_candidates(self.store, content, "capture:old", ["synthetic statement"], session=legacy_session)
        self.assertEqual(self.dump(), before)
        with self.assertRaises(IdempotencyConflict):
            propose_candidates(self.store, "remember that password=synthetic-changed", "capture:old", ["synthetic statement"], session=legacy_session)
        self.assertEqual(self.dump(), before)

    def test_unknown_argument_name_does_not_echo_secret(self):
        raw = "synthetic.person@example.test"
        with self.assertRaises(ValueError) as exc:
            self.svc.dispatch("ingest_turn", dict(conversation_id="c", session_id="s", turn_id="t", content="safe", **{raw: "value"}))
        self.assertNotIn(raw, str(exc.exception))
        self.assertNotIn(raw, self.dump())

    def test_explicit_capture_metadata_fails_closed_without_echoing_secrets(self):
        for field in ("source", "category", "agent", "deployment", "session"):
            args = dict(content="synthetic ordinary input", source="capture:turn", facts=["synthetic statement"])
            args[field] = "synthetic.person@example.test"
            with self.subTest(field=field), self.assertRaises(ValueError) as exc:
                propose_candidates(self.store, **args)
            self.assertNotIn("synthetic.person@example.test", str(exc.exception))
        self.assertNotIn("synthetic.person@example.test", self.dump() + self.log.getvalue())
        self.assertEqual(self.store.candidate_list(), [])
        # There is no extraction provider any more, so a provider exception can
        # not leak: the service refuses the retired operation before any call.
        from contracts.operations import RetiredOperation
        with self.assertRaises(RetiredOperation) as refused:
            self.svc.dispatch("mem0_extract_candidates", dict(content="synthetic ordinary input", source="capture:failed"))
        self.assertNotIn("synthetic ordinary input", str(refused.exception) + self.dump() + self.log.getvalue())

    def test_sensitive_capture_concurrency_and_sql_bytes(self):
        from concurrent.futures import ThreadPoolExecutor
        content = "remember that password=synthetic-concurrent-secret"
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.capture(content), range(8)))
        self.assertTrue(all(item == results[0] for item in results))
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM source_turns").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_candidates").fetchone()[0], 0)
        for path in (self.path, Path(str(self.path) + "-wal")):
            if path.exists():
                self.assertNotIn(b"synthetic-concurrent-secret", path.read_bytes())

    def test_key_symlink_rejected_and_no_target_write(self):
        target = Path(self.tmp.name) / "synthetic-target"
        target.write_bytes(b"synthetic target")
        Path(str(self.path) + ".capture-key").symlink_to(target)
        with self.assertRaisesRegex(ValueError, "commitment key unavailable"):
            self.capture("password=synthetic-key")
        self.assertEqual(target.read_bytes(), b"synthetic target")
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM source_turns").fetchone()[0], 0)

    def test_http_and_mcp_corpus_and_generic_errors(self):
        from tests.test_source_turn_transports import SourceTurnTransportTests
        harness = SourceTurnTransportTests("test_http_cross_principal_isolation_role_and_session")
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        call, service = harness.http_server()
        for i, secret in enumerate(SENSITIVE):
            args = dict(harness.args, turn_id=str(i), content="remember that " + secret)
            status, payload = call("ingest_turn", args)
            self.assertEqual(status, 200)
            self.assertEqual(payload["result"]["status"], "rejected_secret")
            self.assertNotIn(secret, json.dumps(payload))
            self.assertEqual(call("ingest_turn", args)[1], payload)
        raw = "synthetic.person@example.test"
        for change in ({"request_id": raw}, {raw: "unknown"}):
            status, payload = call("ingest_turn", dict(harness.args, **change))
            self.assertEqual(status, 400)
            self.assertNotIn(raw, json.dumps(payload))
        with service.store._connection() as db:
            dump = "\n".join(db.iterdump())
        for secret in SENSITIVE:
            self.assertNotIn(secret, dump)
        from adapters import palimpsest_mcp as mcp
        with patch.object(mcp, "get_service", return_value=self.svc):
            for i, secret in enumerate(SENSITIVE):
                result = mcp.memory_ingest_turn("c", "s", str(i), "remember that " + secret)
                self.assertEqual(result["status"], "rejected_secret")
                self.assertNotIn(secret, json.dumps(result) + self.dump())

    def test_explicit_capture_rejects_invalid_statement_shapes_before_enqueue(self):
        for value in (None, "password=synthetic-provider", {}, ["safe"] * 101, [None], [""]):
            with self.subTest(value=str(value)[:40]), self.assertRaises(ValueError):
                propose_candidates(self.store, "synthetic ordinary input", "capture:turn", value)
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM source_turns").fetchone()[0], 0)
        # A statement that itself carries a secret is dropped, never enqueued redacted.
        result = propose_candidates(self.store, "synthetic ordinary input", "capture:turn", ["password=synthetic-provider"])
        self.assertEqual((result["status"], result["enqueued_count"], result["skipped_redacted"]), ("ok", 0, 1))
        self.assertNotIn("synthetic-provider", self.dump())
        self.assertEqual(self.store.candidate_list(), [])

    def test_near_misses_remain_explicit_pending_candidates(self):
        for i, text in enumerate(NEAR_MISSES):
            with self.subTest(case=i):
                self.assertEqual(redact_secrets(text), (text, False))
                result = self.svc.dispatch("ingest_turn", dict(conversation_id="c", session_id="s", turn_id=str(i), content=text))
                self.assertEqual(result["status"], "candidate")
        self.assertEqual(self.store.list_facts(), [])

    def test_changed_raw_same_redaction_conflicts_restart_and_keys(self):
        content = "remember that password=synthetic-first"
        first = self.capture(content, request_id="first")
        self.assertEqual(self.capture(content), first)
        self.assertEqual(self.capture(content, request_id="second"), first)
        reopened = Store(self.path, namespace="synthetic", workspace="w")
        self.assertEqual(reopened.ingest_turn("c", "s", "t", content), first)
        for key in (None, "first", "third"):
            with self.subTest(key=key), self.assertRaises(IdempotencyConflict) as exc:
                self.capture("remember that password=synthetic-second", **({"request_id": key} if key else {}))
            self.assertNotIn("synthetic-second", str(exc.exception))
        self.assertNotIn("synthetic-first", self.dump())
        self.assertNotIn("synthetic-second", self.dump() + self.log.getvalue())

    def test_sensitive_metadata_rejected_without_error_audit_leak(self):
        for field in ("conversation_id", "session_id", "turn_id", "extractor_version", "request_id"):
            args = dict(conversation_id="c", session_id="s", turn_id="t", content="ordinary synthetic prose")
            args[field] = "synthetic.person@example.test"
            with self.subTest(field=field), self.assertRaises(ValueError) as exc:
                self.svc.dispatch("ingest_turn", args)
            self.assertNotIn(args[field], str(exc.exception))
            self.assertNotIn(args[field], self.dump() + self.log.getvalue())

    def test_explicit_capture_output_and_provenance_are_safe(self):
        result = propose_candidates(self.store, "password=synthetic-provider-pass", "capture:turn",
                                    ["synthetic.person@example.test", "synthetic safe preference"])
        self.assertEqual(result["enqueued_count"], 1)
        self.assertEqual(result["skipped_redacted"], 1)
        serialized = json.dumps(result) + self.dump() + self.log.getvalue()
        for raw in ("synthetic.person@example.test", "synthetic-provider-pass", hashlib.sha256(b"password=synthetic-provider-pass").hexdigest()):
            self.assertNotIn(raw, serialized)
        self.assertEqual([c["content"] for c in self.store.candidate_list()], ["synthetic safe preference"])
        provenance = json.loads(self.store.candidate_list()[0]["provenance"])
        self.assertEqual(provenance["extractor"], "explicit-batch-v1")
        self.assertEqual(provenance["source_turn_id"], result["source_turn_id"])

    def test_explicit_capture_default_session_does_not_hide_raw_identity_change(self):
        propose_candidates(self.store, "password=synthetic-first", "capture:turn", ["synthetic statement"])
        with self.assertRaises(IdempotencyConflict):
            propose_candidates(self.store, "password=synthetic-second", "capture:turn", ["synthetic statement"])
        self.assertNotIn("synthetic-first", self.dump())
        self.assertNotIn("synthetic-second", self.dump() + self.log.getvalue())

if __name__ == "__main__":
    unittest.main()
