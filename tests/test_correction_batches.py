"""Issue 225 exact, source-bound multi-memory correction batches."""
import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

from contracts.operations import IdempotencyConflict
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class CorrectionBatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "synthetic.sqlite3"
        self.store = Store(self.path, namespace="n", workspace="w")
        self.service = Service(self.store, require_principal=True)
        self.owner = Identity("owner", "deploy", "w")
        self.other = Identity("other", "deploy", "w")
        self.targets = [
            self._remember("first synthetic fact"),
            self._remember("second synthetic fact"),
        ]
        self.replacements = ["first reviewed replacement", "second reviewed replacement"]
        pairs = list(zip(self.targets, self.replacements, strict=True))
        utterance = "correct memories " + "; ".join(
            f'{target["id"]} to "{replacement}"' for target, replacement in pairs
        )
        captured = self.service.dispatch(
            "ingest_turn",
            {
                "conversation_id": "synthetic-batch",
                "session_id": "batch-session",
                "turn_id": "batch-turn",
                "content": utterance,
            },
            principal=self.owner,
        )
        self.args = {
            "source_turn_id": captured["source_turn_id"],
            "items": [
                {
                    "target_id": target["id"],
                    "replacement": replacement,
                    "replacement_sha256": digest(replacement),
                }
                for target, replacement in pairs
            ],
        }

    def _remember(self, content, principal=None):
        principal = principal or self.owner
        row = self.service.dispatch(
            "remember",
            {"content": content, "source": "synthetic", "visibility": "private"},
            principal=principal,
        )
        self.service.dispatch(
            "provenance_repair",
            {"id": row["id"], "user_confirmed": True},
            principal=principal,
        )
        return row

    def _call(self, args=None, principal=None):
        return self.service.dispatch(
            "correction_batch", args or self.args, principal=principal or self.owner
        )

    def _snapshot(self):
        with self.store._connection() as db:
            return "\n".join(db.iterdump())

    def test_preview_and_commit_bind_every_exact_item_and_replay_atomically(self):
        before = self._snapshot()
        preview = self._call()
        self.assertEqual(preview["status"], "review_required")
        self.assertEqual(len(preview["items"]), 2)
        self.assertEqual(self._snapshot(), before, "preview is read-only")
        for index, item in enumerate(preview["items"]):
            self.assertEqual(item["target_id"], self.targets[index]["id"])
            self.assertEqual(item["old_content_sha256"], digest(self.targets[index]["content"]))
            self.assertEqual(item["replacement_sha256"], digest(self.replacements[index]))
        commit = dict(
            self.args,
            confirmed=True,
            review_hash=preview["review_hash"],
            request_id="batch-request-1",
        )
        result = self._call(commit)
        self.assertEqual(result["status"], "corrected")
        self.assertEqual(len(result["items"]), 2)
        self.assertEqual(self._call(commit), result)
        for index, item in enumerate(result["items"]):
            self.assertEqual(item["target_id"], self.targets[index]["id"])
            self.assertEqual(item["memory"]["content"], self.replacements[index])
            self.assertEqual(item["memory"]["parent_id"], self.targets[index]["id"])
            self.assertEqual(self.store.inspect(self.targets[index]["id"])["status"], "superseded")
        changed = dict(commit, review_hash="f" * 64)
        with self.assertRaises(IdempotencyConflict):
            self._call(changed)

    def test_partial_authorization_conflict_refuses_the_whole_batch(self):
        foreign = self._remember("private foreign target", self.other)
        source = self.service.dispatch(
            "ingest_turn",
            {
                "conversation_id": "synthetic-batch",
                "session_id": "batch-session",
                "turn_id": "partial-authorization",
                "content": (
                    f'correct memories {self.targets[0]["id"]} to "one replacement"; '
                    f'{foreign["id"]} to "foreign replacement"'
                ),
            },
            principal=self.owner,
        )
        items = [
            {
                "target_id": self.targets[0]["id"],
                "replacement": "one replacement",
                "replacement_sha256": digest("one replacement"),
            },
            {
                "target_id": foreign["id"],
                "replacement": "foreign replacement",
                "replacement_sha256": digest("foreign replacement"),
            },
        ]
        args = {"source_turn_id": source["source_turn_id"], "items": items}
        before = self._snapshot()
        preview = self._call(args)
        self.assertEqual(preview["status"], "conflict")
        self.assertEqual([item["status"] for item in preview["items"]], ["ready", "unavailable"])
        self.assertEqual(self._snapshot(), before)
        commit = dict(args, confirmed=True, request_id="partial-batch");
        with self.assertRaises(PermissionError):
            self._call(commit)
        self.assertEqual(self._snapshot(), before, "one unauthorized target prevents every write")
        self.assertNotIn(foreign["content"], json.dumps(preview))

    def test_supersession_after_preview_aborts_all_items(self):
        preview = self._call()
        first, second = self.targets
        self.store.correct(first["id"], "external race replacement", "synthetic-race", principal=self.owner)
        before_batch = self._snapshot()
        commit = dict(
            self.args,
            confirmed=True,
            review_hash=preview["review_hash"],
            request_id="supersession-race",
        )
        with self.assertRaises(IdempotencyConflict):
            self._call(commit)
        self.assertEqual(self._snapshot(), before_batch)
        self.assertEqual(self.store.inspect(second["id"], principal=self.owner)["status"], "active")

    def test_late_target_write_failure_rolls_back_earlier_batch_items(self):
        preview = self._call()
        second_id = self.targets[1]["id"]
        with self.store.transaction() as db:
            db.execute(
                f"""CREATE TRIGGER synthetic_batch_failure
                    BEFORE INSERT ON correction_events
                    WHEN NEW.old_fact_id='{second_id}'
                    BEGIN SELECT RAISE(ABORT,'synthetic batch failure'); END"""
            )
        before = self._snapshot()
        commit = dict(
            self.args,
            confirmed=True,
            review_hash=preview["review_hash"],
            request_id="late-write-failure",
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic batch failure"):
            self._call(commit)
        self.assertEqual(self._snapshot(), before)
        with self.store.transaction() as db:
            db.execute("DROP TRIGGER synthetic_batch_failure")
        for target in self.targets:
            self.assertEqual(self.store.inspect(target["id"], principal=self.owner)["status"], "active")

    def test_item_hash_id_and_source_instruction_must_match_exactly(self):
        invalid_hash = json.loads(json.dumps(self.args))
        invalid_hash["items"][0]["replacement_sha256"] = "0" * 64
        before = self._snapshot()
        with self.assertRaises(ValueError):
            self._call(invalid_hash)
        self.assertEqual(self._snapshot(), before)
        extra = json.loads(json.dumps(self.args))
        extra["items"][0]["target_id"] = self.targets[1]["id"]
        with self.assertRaises(ValueError):
            self._call(extra)
        self.assertEqual(self._snapshot(), before)

    def test_revoked_consent_blocks_cached_batch_replay(self):
        preview = self._call()
        commit = dict(
            self.args,
            confirmed=True,
            review_hash=preview["review_hash"],
            request_id="revocation-batch",
        )
        self._call(commit)
        self.service.dispatch(
            "capture_consent_set",
            {
                "state": "revoked",
                "denied_categories": [],
                "retention": "durable",
                "existing_history": "retain",
                "source": "synthetic-revocation",
                "expected_version": 0,
            },
            principal=self.owner,
        )
        before = self._snapshot()
        with self.assertRaises(PermissionError):
            self._call(commit)
        self.assertEqual(self._snapshot(), before)

    def test_generated_mcp_wrapper_uses_the_canonical_preview_and_commit(self):
        from adapters import palimpsest_mcp as mcp

        mcp_service = Service(self.store)
        preview = mcp_service.dispatch("correction_batch", self.args)
        with patch.object(mcp, "get_service", return_value=mcp_service):
            self.assertEqual(mcp.memory_correction_batch(**self.args), preview)
            result = mcp.memory_correction_batch(
                **dict(
                    self.args,
                    confirmed=True,
                    review_hash=preview["review_hash"],
                    request_id="mcp-correction-batch",
                )
            )
            self.assertEqual(result["status"], "corrected")

    def test_hermes_batch_tool_does_not_retry_an_unknown_mutation(self):
        from tests.test_hermes_provider_isolation import load_provider

        provider = load_provider().PalimpsestProvider()
        schema = next(
            tool for tool in provider.get_tool_schemas()
            if tool["name"] == "memory_correction_batch"
        )
        self.assertFalse(schema["annotations"]["readOnlyHint"])
        service = Service(self.store)
        calls = []

        def dispatch(name, args, **options):
            calls.append((name, options))
            return service.dispatch("correction_batch", args)

        provider._call = dispatch
        preview = json.loads(
            provider.handle_tool_call("memory_correction_batch", self.args)
        )
        commit = dict(
            self.args,
            confirmed=True,
            review_hash=preview["review_hash"],
            request_id="hermes-correction-batch",
        )
        result = json.loads(provider.handle_tool_call("memory_correction_batch", commit))
        self.assertEqual(result["status"], "corrected")
        self.assertEqual(
            calls,
            [
                ("memory_correction_batch", {"retry": False}),
                ("memory_correction_batch", {"retry": False}),
            ],
        )

    def test_authenticated_http_dispatch_previews_commits_and_replays_batch(self):
        from adapters.global_http import serve

        server = serve(
            Path(self.tmp.name) / "http.sqlite3",
            "127.0.0.1",
            0,
            "synthetic-batch-token",
            agent="http-owner",
            deployment="batch-test",
            workspace="http-workspace",
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        service = server.RequestHandlerClass.service
        principal = service.security.authenticate("synthetic-batch-token")
        targets = [
            self._remember_http(service, principal, "http first target"),
            self._remember_http(service, principal, "http second target"),
        ]
        replacements = ["http first replacement", "http second replacement"]
        utterance = "correct memories " + "; ".join(
            f'{target["id"]} to "{replacement}"'
            for target, replacement in zip(targets, replacements, strict=True)
        )
        capture = service.dispatch(
            "ingest_turn",
            {
                "conversation_id": "http-batch",
                "session_id": "http-session",
                "turn_id": "http-turn",
                "content": utterance,
            },
            principal=principal,
        )
        args = {
            "source_turn_id": capture["source_turn_id"],
            "items": [
                {
                    "target_id": target["id"],
                    "replacement": replacement,
                    "replacement_sha256": digest(replacement),
                }
                for target, replacement in zip(targets, replacements, strict=True)
            ],
        }
        url = f"http://127.0.0.1:{server.server_port}/v1/dispatch"

        def post(payload):
            request = Request(
                url,
                data=json.dumps({"operation": "correction_batch", "args": payload}).encode(),
                headers={
                    "Authorization": "Bearer synthetic-batch-token",
                    "Content-Type": "application/json",
                },
            )
            try:
                with urlopen(request, timeout=5) as response:
                    return response.status, json.loads(response.read())
            except HTTPError as error:
                with error:
                    return error.code, json.loads(error.read())

        status, response = post(args)
        self.assertEqual(status, 200, response)
        preview = response["result"]
        self.assertEqual(preview["status"], "review_required")
        commit = dict(
            args,
            confirmed=True,
            review_hash=preview["review_hash"],
            request_id="http-correction-batch",
        )
        status, first = post(commit)
        self.assertEqual(status, 200, first)
        self.assertEqual(first["result"]["status"], "corrected")
        self.assertEqual(post(commit), (status, first))

    def _remember_http(self, service, principal, content):
        row = service.dispatch(
            "remember",
            {"content": content, "source": "synthetic", "visibility": "private"},
            principal=principal,
        )
        service.dispatch(
            "provenance_repair",
            {"id": row["id"], "user_confirmed": True},
            principal=principal,
        )
        return row


if __name__ == "__main__":
    unittest.main()
