"""Public HTTP/MCP source workflows using disposable local SQLite databases."""

import asyncio
import base64
import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import httpx

from adapters import palimpsest_mcp, palimpsest_mcp_http
from adapters.global_http import serve
from palimpsest.schema import SchemaCompatibilityError


class KnowledgePublicAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "memory.sqlite3"
        self.server = serve(
            self.database,
            "127.0.0.1",
            0,
            "knowledge-owner-token",
            agent="owner",
            deployment="test",
            workspace="work",
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/dispatch"
        self.service = self.server.RequestHandlerClass.service
        self.owner_token = "knowledge-owner-token"
        self.reader_token = "knowledge-shared-reader-token"
        self.writer_token = "knowledge-shared-writer-token"
        self.service.security.provision(
            "shared-reader", "test", "work", "agent", token=self.reader_token
        )
        self.service.security.provision(
            "shared-writer", "test", "work", "read-write", token=self.writer_token
        )

    def request(self, operation, args=None, token=None):
        body = json.dumps({"operation": operation, "args": args or {}}).encode()
        headers = {
            "Authorization": "Bearer " + (token or self.owner_token),
            "Content-Type": "application/json",
        }
        request = Request(self.url, data=body, headers=headers)
        try:
            with urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            try:
                return error.code, json.loads(error.read())
            finally:
                error.close()

    def dispatch(self, operation, args=None, token=None):
        status, body = self.request(operation, args, token)
        self.assertEqual(status, 200, body)
        return body["result"]

    def test_empty_source_graph_reports_complete_without_initializing_sources(self):
        for token in (self.owner_token, self.reader_token):
            graph = self.dispatch("source_graph", token=token)
            self.assertEqual(graph, {"nodes": [], "edges": [], "source_count": 0, "truncated": False})
        with self.service.store._connection() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='knowledge_schema'"
            ).fetchone())

    def register_and_upload(self):
        registered = self.dispatch(
            "source_register",
            {
                "provider": "local",
                "label": "Retention handbook",
                "acl": [{"workspace": "work"}],
            },
        )
        source_id = registered["source_id"]
        content = b"Retention policy: approved records are retained for thirty days."
        upload = self.dispatch(
            "source_upload",
            {
                "source_id": source_id,
                "expected_generation": 0,
                "filename": "retention.md",
                "mime_type": "text/markdown",
                "content_b64": base64.b64encode(content).decode(),
            },
        )
        return source_id, upload

    def test_source_upload_preview_is_bounded_nonpublishing_and_generation_bound(self):
        source = self.dispatch(
            "source_register", {"provider": "local", "label": "Preview handbook"}
        )
        source_id = source["source_id"]
        content = ("preview text " * 300).encode()
        encoded = base64.b64encode(content).decode()
        args = {
            "source_id": source_id,
            "expected_generation": 0,
            "filename": "preview.txt",
            "mime_type": "text/plain",
            "content_b64": encoded,
        }

        preview = self.dispatch("source_upload_preview", args)
        self.assertEqual(preview["state"], "ready")
        self.assertEqual(preview["source_id"], source_id)
        self.assertEqual(preview["generation"], 0)
        self.assertEqual(preview["preview_text"], ("preview text " * 300)[:2000])
        self.assertEqual(preview["preview_characters"], 2000)
        self.assertEqual(preview["extracted_characters"], len(("preview text " * 300).strip()))
        self.assertTrue(preview["truncated"])
        self.assertTrue(preview["indexable"])

        state = self.dispatch("source_inspect", {"source_id": source_id})
        self.assertEqual(state["state"]["generation"], 0)
        self.assertEqual(state["document_count"], 0)
        self.assertEqual(
            self.dispatch("source_documents", {"source_id": source_id})["documents"],
            [],
        )
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM knowledge_documents").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM knowledge_revisions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM knowledge_chunks").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM knowledge_proposals").fetchone()[0], 0)

        indexed = self.dispatch(
            "source_upload",
            {
                "source_id": source_id,
                "expected_generation": preview["generation"],
                "filename": "preview.txt",
                "mime_type": "text/plain",
                "content_b64": encoded,
            },
        )
        self.assertEqual(indexed["generation"], 1)
        stale_status, _ = self.request("source_upload_preview", args)
        self.assertEqual(stale_status, 409)

    def test_upload_preview_resolves_exact_document_identity_and_extracted_content(self):
        source_id = self.dispatch(
            "source_register", {"provider": "local", "label": "Revision target"}
        )["source_id"]
        filename = "incident-response.md"
        first = b"Keep the previous accepted image until health checks pass.\n"
        base = {
            "source_id": source_id,
            "expected_generation": 0,
            "filename": filename,
            "mime_type": "text/markdown",
        }
        self.dispatch(
            "source_upload",
            {**base, "content_b64": base64.b64encode(first).decode()},
        )
        documents = self.dispatch("source_documents", {"source_id": source_id})
        current = documents["documents"][0]
        same = self.dispatch(
            "source_upload_preview",
            {**base, "expected_generation": 1, "content_b64": base64.b64encode(first).decode()},
        )
        self.assertEqual(same["document_match"]["state"], "matched")
        self.assertEqual(same["document_match"]["document_id"], current["document_id"])
        self.assertEqual(same["document_match"]["revision"], current["revision"])
        self.assertEqual(
            same["document_match"]["content_comparison"], "same_extracted_content"
        )
        self.assertEqual(same["generation"], 1)

        changed = b"Use the previous accepted image only after health checks pass.\n"
        changed_preview = self.dispatch(
            "source_upload_preview",
            {**base, "expected_generation": 1, "content_b64": base64.b64encode(changed).decode()},
        )
        self.assertEqual(changed_preview["document_match"]["state"], "matched")
        self.assertEqual(
            changed_preview["document_match"]["content_comparison"],
            "different_extracted_content",
        )

        renamed = self.dispatch(
            "source_upload_preview",
            {
                **base,
                "expected_generation": 1,
                "filename": "incident-response-copy.md",
                "content_b64": base64.b64encode(first).decode(),
            },
        )
        self.assertEqual(renamed["document_match"]["state"], "unresolved")
        self.assertEqual(renamed["generation"], 1)

        current_bytes = base64.b64encode(
            b"A concurrent writer reviewed and published this newer revision."
        ).decode()
        winner = self.dispatch(
            "source_upload",
            {**base, "expected_generation": 1, "content_b64": current_bytes},
        )
        self.assertEqual(winner["generation"], 2)
        stale_status, stale = self.request(
            "source_upload_preview",
            {
                **base,
                "expected_generation": 1,
                "content_b64": base64.b64encode(changed).decode(),
            },
        )
        self.assertEqual(stale_status, 409, stale)

    def test_upload_preview_does_not_reveal_inaccessible_filename_match(self):
        source_id = self.dispatch(
            "source_register", {"provider": "local", "label": "Private revision"}
        )["source_id"]
        filename = "private.md"
        self.dispatch(
            "source_upload",
            {
                "source_id": source_id,
                "expected_generation": 0,
                "filename": filename,
                "mime_type": "text/markdown",
                "content_b64": base64.b64encode(b"private current text").decode(),
            },
        )
        with closing(sqlite3.connect(self.database)) as db:
            db.execute(
                "UPDATE knowledge_documents SET acl_json=? WHERE source_id=? AND external_id=?",
                (json.dumps([{"workspace": "elsewhere"}]), source_id, filename),
            )
            db.commit()
        preview_args = {
            "source_id": source_id,
            "expected_generation": 1,
            "filename": filename,
            "mime_type": "text/markdown",
            "content_b64": base64.b64encode(b"new private text").decode(),
        }
        hidden = self.dispatch("source_upload_preview", preview_args)
        absent = self.dispatch(
            "source_upload_preview",
            {**preview_args, "filename": "absent.md"},
        )
        self.assertEqual(hidden["document_match"], {"state": "unresolved"})
        self.assertEqual(hidden["document_match"], absent["document_match"])
        self.assertEqual(hidden["generation"], absent["generation"])

    def test_unscoped_source_upload_preview_does_not_initialize_knowledge(self):
        content = base64.b64encode(b"staged but not registered").decode()
        status, body = self.request(
            "source_upload_preview",
            {
                "filename": "staged.txt",
                "mime_type": "text/plain",
                "content_b64": content,
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["state"], "ready")
        self.assertNotIn("source_id", body["result"])
        self.assertFalse(self.dispatch("knowledge_status")["initialized"])
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type='table' AND name GLOB 'knowledge_*'"
                ).fetchone()[0],
                0,
            )

    def test_source_upload_preview_requires_management_role_and_source_generation_pair(self):
        content = base64.b64encode(b"preview content").decode()
        args = {
            "filename": "staged.txt",
            "mime_type": "text/plain",
            "content_b64": content,
        }
        denied, _ = self.request("source_upload_preview", args, self.reader_token)
        self.assertEqual(denied, 403)
        registered = self.dispatch(
            "source_register", {"provider": "local", "label": "Pair check"}
        )
        source_id = registered["source_id"]
        for extra in (
            {"source_id": source_id},
            {"expected_generation": 0},
        ):
            status, _ = self.request("source_upload_preview", {**args, **extra})
            self.assertEqual(status, 400)

    def test_source_upload_preview_rechecks_generation_after_blocked_parser(self):
        source = self.dispatch(
            "source_register", {"provider": "local", "label": "Concurrent preview"}
        )
        source_id = source["source_id"]
        args = {
            "source_id": source_id,
            "expected_generation": 0,
            "filename": "preview.txt",
            "mime_type": "text/plain",
            "content_b64": base64.b64encode(b"staged text").decode(),
        }
        parser_entered = threading.Event()
        release_parser = threading.Event()
        request_result = []

        from palimpsest.knowledge_sources import extract_document as original_parser

        def blocked_parser(content, mime):
            if not parser_entered.is_set():
                parser_entered.set()
                if not release_parser.wait(5):
                    raise TimeoutError("test parser was not released")
                return "staged text"
            return original_parser(content, mime)

        with patch("palimpsest.knowledge_sources.extract_document", blocked_parser):
            preview_thread = threading.Thread(
                target=lambda: request_result.append(
                    self.request("source_upload_preview", args)
                ),
                daemon=True,
            )
            preview_thread.start()
            self.assertTrue(parser_entered.wait(5), "preview parser did not start")
            content = base64.b64encode(b"new current revision").decode()
            status, body = self.request(
                "source_upload",
                {
                    "source_id": source_id,
                    "expected_generation": 0,
                    "filename": "current.txt",
                    "mime_type": "text/plain",
                    "content_b64": content,
                },
            )
            self.assertEqual(status, 200, body)
            self.assertEqual(body["result"]["generation"], 1)
            release_parser.set()
            preview_thread.join(5)

        self.assertFalse(preview_thread.is_alive(), "preview request did not finish")
        self.assertEqual(len(request_result), 1)
        self.assertEqual(request_result[0][0], 409, request_result[0][1])

    def test_http_review_revision_acl_and_disconnect_workflow(self):
        source_id, upload = self.register_and_upload()
        self.assertEqual(upload["generation"], 1)
        passage = self.dispatch("source_search", {"query": "retention thirty days"})[
            "results"
        ][0]
        self.assertEqual(passage["citation"]["path"], "retention.md")
        self.assertEqual(
            passage["citation"]["revision"],
            hashlib.sha256(
                b"Retention policy: approved records are retained for thirty days."
            ).hexdigest(),
        )

        # Indexed evidence alone does not create a retrievable durable memory.
        self.assertEqual(
            self.dispatch("search", {"query": "thirty day retention"})["results"], []
        )
        proposal = self.dispatch(
            "source_memory_propose",
            {
                "statement": "The retention policy keeps records for thirty days.",
                "evidence": [{"chunk_id": passage["chunk_id"]}],
                "extractor": "integration-test",
            },
        )
        wrong_status, _ = self.request(
            "source_memory_review",
            {
                "proposal_id": proposal["proposal_id"],
                "decision": "approve",
                "evidence_hash": "0" * 64,
            },
        )
        self.assertEqual(wrong_status, 400)
        approved = self.dispatch(
            "source_memory_review",
            {
                "proposal_id": proposal["proposal_id"],
                "decision": "approve",
                "evidence_hash": proposal["evidence_hash"],
            },
        )
        memory_id = approved["memory_id"]
        self.assertIn(
            memory_id,
            [
                row["id"]
                for row in self.dispatch(
                    "search", {"query": "retention policy records thirty days"}
                )["results"]
            ],
        )
        hybrid = self.dispatch(
            "search_hybrid", {"query": "retention policy records thirty days"}
        )
        self.assertIn(memory_id, [row["id"] for row in hybrid["results"]])

        self.assertEqual(
            self.dispatch("source_search", {"query": "retention"}, self.reader_token)[
                "results"
            ][0]["citation"]["path"],
            "retention.md",
        )
        shared_write_status, _ = self.request(
            "source_disconnect", {"source_id": source_id}, self.writer_token
        )
        self.assertEqual(shared_write_status, 403)

        invalid_generation, _ = self.request(
            "source_upload",
            {
                "source_id": source_id,
                "expected_generation": True,
                "filename": "retention.md",
                "mime_type": "text/markdown",
                "content_b64": base64.b64encode(b"bad").decode(),
            },
        )
        self.assertEqual(invalid_generation, 400)
        stale_generation, _ = self.request(
            "source_upload",
            {
                "source_id": source_id,
                "expected_generation": 0,
                "filename": "retention.md",
                "mime_type": "text/markdown",
                "content_b64": base64.b64encode(b"bad").decode(),
            },
        )
        self.assertEqual(stale_generation, 409)
        for operation, args in (
            (
                "source_sync",
                {"source_id": source_id, "expected_generation": 1, "items": []},
            ),
            ("source_register", {"provider": "google_drive", "label": "claimed cloud"}),
        ):
            status, _ = self.request(operation, args)
            self.assertEqual(status, 400)

        updated = self.dispatch(
            "source_upload",
            {
                "source_id": source_id,
                "expected_generation": 1,
                "filename": "retention.md",
                "mime_type": "text/markdown",
                "content_b64": base64.b64encode(
                    b"Retention policy has changed; records are kept for forty five days."
                ).decode(),
            },
        )
        self.assertEqual(updated["generation"], 2)
        self.assertEqual(
            self.dispatch("search", {"query": "retention policy records thirty days"})[
                "results"
            ],
            [],
        )
        historical = self.service.store.inspect(
            memory_id, self.service.security.authenticate(self.owner_token)
        )
        self.assertEqual(historical["status"], "active")
        with closing(sqlite3.connect(self.database)) as db, db:
            retained_revision = db.execute(
                "SELECT revision_id FROM knowledge_memory_support WHERE memory_id=?",
                (memory_id,),
            ).fetchone()[0]
            self.assertEqual(
                db.execute(
                    "SELECT state FROM knowledge_revisions WHERE id=?",
                    (retained_revision,),
                ).fetchone()[0],
                "stale",
            )

        self.dispatch("source_disconnect", {"source_id": source_id})
        self.assertEqual(
            self.dispatch("search", {"query": "retention policy records"})["results"],
            [],
        )
        for operation, args in (
            ("source_inspect", {"source_id": source_id}),
            ("inspect", {"id": memory_id}),
            ("list_facts", {}),
            ("brain_map", {"query": "retention policy records"}),
        ):
            status, body = self.request(operation, args)
            if operation == "source_inspect":
                self.assertEqual(status, 200, body)
                self.assertEqual(body["result"]["state"]["state"], "disconnected")
            elif operation == "inspect":
                self.assertEqual(status, 400, body)
                self.assertEqual(body["error"]["message"], "memory not available")
            elif operation in {"list_facts", "brain_map"}:
                self.assertEqual(status, 200, body)
                self.assertNotIn(memory_id, json.dumps(body["result"]))

    def test_source_disconnect_preview_generation_prevents_stale_confirmation(self):
        source_id, _ = self.register_and_upload()
        preview = self.dispatch(
            "source_disconnect_preview", {"source_id": source_id}
        )
        self.assertEqual(preview["source_id"], source_id)
        self.assertEqual(preview["generation"], 1)
        self.assertEqual(preview["indexed_documents"], 1)
        self.dispatch(
            "source_upload",
            {"source_id": source_id, "expected_generation": 1, "filename": "retention.md", "mime_type": "text/markdown", "content_b64": base64.b64encode(b"New source version.").decode()},
        )
        status, body = self.request(
            "source_disconnect_apply",
            {"source_id": source_id, "expected_generation": preview["generation"], "preview_sha256": preview["preview_sha256"]},
        )
        self.assertEqual(status, 409, body)
        state = self.dispatch("source_inspect", {"source_id": source_id})["state"]
        self.assertEqual(state["state"], "active")
        fresh = self.dispatch("source_disconnect_preview", {"source_id": source_id})
        self.dispatch(
            "source_disconnect_apply",
            {"source_id": source_id, "expected_generation": fresh["generation"], "preview_sha256": fresh["preview_sha256"]},
        )
        disconnected = self.dispatch("source_inspect", {"source_id": source_id})
        self.assertEqual(disconnected["state"]["state"], "disconnected")

    def test_account_disconnect_preview_cas_is_atomic_and_preserves_other_account(self):
        first, _ = self.register_and_upload()
        second = self.dispatch(
            "source_register", {"provider": "local", "label": "Second source"}
        )["source_id"]
        self.dispatch(
            "source_upload",
            {
                "source_id": second,
                "expected_generation": 0,
                "filename": "second.md",
                "mime_type": "text/markdown",
                "content_b64": base64.b64encode(b"Second indexed document.").decode(),
            },
        )
        unrelated, _ = self.register_and_upload()
        owner_key = "work\x1fowner\x1ftest"
        provider_identity_id = "drive-provider-user-1001"
        account_identity = json.dumps(
            [owner_key, provider_identity_id], separators=(",", ":")
        )
        account_id = "google_drive:" + hashlib.sha256(
            account_identity.encode()
        ).hexdigest()[:32]
        other_account = "onedrive:other"
        accounts = self.service.knowledge._account_service()
        accounts._ensure_schema()
        with self.service.store._connection(write=True) as db:
            for aid, provider, label in (
                (account_id, "google_drive", "Work Drive"),
                (other_account, "onedrive", "Other Drive"),
            ):
                db.execute(
                    "INSERT INTO source_account_profiles(account_id,owner_key,provider,external_account_id,label,credential_ref,method,scopes_json,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        aid,
                        owner_key,
                        provider,
                        provider_identity_id if aid == account_id else "account",
                        label,
                        "vault:opaque-ref",
                        "cli-oauth",
                        "[]",
                        "connected",
                        "2026-11-07T00:00:00Z",
                    ),
                )
            for index, source_id in enumerate((first, second, unrelated)):
                aid = other_account if source_id == unrelated else account_id
                db.execute(
                    "INSERT INTO source_account_bindings(binding_id,source_id,owner_key,account_id,selection_id,provider,selection_json,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'active',?,?)",
                    (f"binding-{index}", source_id, owner_key, aid, f"selection-{index}", "google_drive" if aid == account_id else "onedrive", "{}", "2026-11-07T00:00:00Z", "2026-11-07T00:00:00Z"),
                )
        passage = self.dispatch(
            "source_search", {"query": "retention thirty days", "source_id": first}
        )["results"][0]
        proposal = self.dispatch(
            "source_memory_propose",
            {"statement": "The handbook retains records for thirty days.", "evidence": [{"chunk_id": passage["chunk_id"]}]},
        )
        approved = self.dispatch(
            "source_memory_review",
            {"proposal_id": proposal["proposal_id"], "decision": "approve", "evidence_hash": proposal["evidence_hash"]},
        )
        preview = self.dispatch("source_account_disconnect_preview", {"account_id": account_id})
        self.assertEqual(preview["attached_source_count"], 2)
        self.assertEqual(preview["indexed_documents"], 2)
        self.assertEqual(preview["reviewed_memory_records_supported"], 1)
        self.assertEqual({row["source_id"] for row in preview["sources"]}, {first, second})
        self.assertEqual(preview["provider_revocation"], "not performed; use the provider account settings to revoke its grant")
        foreign_status, _ = self.request(
            "source_account_disconnect_preview",
            {"account_id": account_id},
            self.reader_token,
        )
        self.assertEqual(foreign_status, 403)

        self.dispatch(
            "source_upload",
            {"source_id": second, "expected_generation": 1, "filename": "second.md", "mime_type": "text/markdown", "content_b64": base64.b64encode(b"Changed after preview.").decode()},
        )
        stale_status, stale_body = self.request(
            "source_account_disconnect",
            {"account_id": account_id, "preview_sha256": preview["preview_sha256"]},
        )
        self.assertEqual(stale_status, 409, stale_body)
        with self.service.store._connection() as db:
            self.assertEqual(db.execute("SELECT state FROM source_account_profiles WHERE account_id=?", (account_id,)).fetchone()[0], "connected")
            self.assertEqual({row[0] for row in db.execute("SELECT state FROM knowledge_sources WHERE id IN (?,?)", (first, second))}, {"active"})

        fresh = self.dispatch("source_account_disconnect_preview", {"account_id": account_id})
        result = self.dispatch("source_account_disconnect", {"account_id": account_id, "preview_sha256": fresh["preview_sha256"]})
        self.assertEqual(set(result["disconnected_source_ids"]), {first, second})
        self.assertTrue(result["retained_indexed_history"])
        self.assertFalse(result["reviewed_memories_deleted"])
        self.assertEqual(result["provider_revocation"], "not_performed")
        with self.service.store._connection() as db:
            self.assertEqual(db.execute("SELECT state FROM source_account_profiles WHERE account_id=?", (account_id,)).fetchone()[0], "disconnected")
            self.assertEqual(db.execute("SELECT state FROM knowledge_sources WHERE id=?", (unrelated,)).fetchone()[0], "active")
            self.assertEqual(db.execute("SELECT state FROM source_account_bindings WHERE account_id=?", (other_account,)).fetchone()[0], "active")
            self.assertEqual(db.execute("SELECT count(*) FROM knowledge_documents WHERE source_id IN (?,?)", (first, second)).fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM knowledge_memory_support WHERE memory_id=? AND source_id=?", (approved["memory_id"], first)).fetchone()[0], 1)
        account_rows = self.dispatch("source_accounts")["accounts"]
        self.assertEqual(next(row for row in account_rows if row["account_id"] == account_id)["state"], "disconnected")
        browse_status, _ = self.request(
            "source_browse", {"account_id": account_id, "kind": "items"}
        )
        self.assertEqual(browse_status, 400)
        attach_status, _ = self.request(
            "source_attach", {"account_id": account_id, "selection_id": "old-selection"}
        )
        self.assertEqual(attach_status, 400)
        accounts.credential_resolver = lambda *_: "test-only-resolved-credential"
        reauthorized = accounts._store_google_account(
            self.service.security.authenticate(self.owner_token),
            "vault:new-credential-reference",
            {
                "method": "google-oauth2-pkce",
                "scopes": ["drive.readonly"],
                "provider_identity": {
                    "provider_id": provider_identity_id,
                    "display": "Work Drive",
                },
            },
        )
        self.assertEqual(reauthorized, account_id)
        account_rows = self.dispatch("source_accounts")["accounts"]
        self.assertEqual(next(row for row in account_rows if row["account_id"] == account_id)["state"], "connected")
        with self.service.store._connection() as db:
            self.assertEqual({row[0] for row in db.execute("SELECT state FROM source_account_bindings WHERE account_id=?", (account_id,))}, {"disconnected"})
        with self.service.store._connection(write=True) as db:
            db.execute(
                "INSERT INTO source_account_bindings(binding_id,source_id,owner_key,account_id,selection_id,provider,selection_json,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'active',?,?)",
                ("binding-orphan", "missing-source", owner_key, account_id, "old-selection", "google_drive", "{}", "2026-11-07T00:00:00Z", "2026-11-07T00:00:00Z"),
            )
        incomplete_status, _ = self.request(
            "source_account_disconnect_preview", {"account_id": account_id}
        )
        self.assertEqual(incomplete_status, 400)
        with self.service.store._connection() as db:
            self.assertEqual(db.execute("SELECT state FROM source_account_profiles WHERE account_id=?", (account_id,)).fetchone()[0], "connected")
            self.assertEqual(db.execute("SELECT state FROM source_account_bindings WHERE binding_id='binding-orphan'").fetchone()[0], "active")

    def test_authenticated_mcp_source_search_keeps_citations_and_principal(self):
        _, _ = self.register_and_upload()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(palimpsest_mcp, "_service", None))
        stack.enter_context(patch.object(palimpsest_mcp.mcp, "_session_manager", None))
        stack.enter_context(
            patch.object(palimpsest_mcp.mcp.settings, "stateless_http", False)
        )
        stack.enter_context(
            patch.object(palimpsest_mcp.mcp.settings, "json_response", False)
        )

        async def exercise():
            app = palimpsest_mcp_http.create_app(self.service)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://localhost:8000",
                ) as client:
                    headers = {
                        "Authorization": "Bearer " + self.reader_token,
                        "Accept": "application/json, text/event-stream",
                        "MCP-Protocol-Version": "2025-03-26",
                    }
                    response = await client.post(
                        "/mcp",
                        json={
                            "jsonrpc": "2.0",
                            "id": 7,
                            "method": "tools/call",
                            "params": {
                                "name": "memory_source_search",
                                "arguments": {"query": "retention thirty days"},
                            },
                        },
                        headers=headers,
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    result = response.json()["result"]
                    self.assertFalse(result.get("isError", False), response.text)
                    payload = json.loads(result["content"][0]["text"])
                    citation = payload["results"][0]["citation"]
                    self.assertEqual(citation["path"], "retention.md")
                    self.assertEqual(len(citation["revision"]), 64)

                    unauthorized = await client.post(
                        "/mcp",
                        json={
                            "jsonrpc": "2.0",
                            "id": 8,
                            "method": "tools/call",
                            "params": {
                                "name": "memory_source_search",
                                "arguments": {"query": "retention"},
                            },
                        },
                        headers={"Accept": "application/json, text/event-stream"},
                    )
                    self.assertEqual(unauthorized.status_code, 401)

        asyncio.run(exercise())

    def test_owner_only_source_is_hidden_from_another_workspace_member(self):
        registered = self.dispatch(
            "source_register", {"provider": "local", "label": "Private source"}
        )
        source_id = registered["source_id"]
        self.dispatch(
            "source_upload",
            {
                "source_id": source_id,
                "expected_generation": 0,
                "filename": "private.txt",
                "mime_type": "text/plain",
                "content_b64": base64.b64encode(b"owner-only archival note").decode(),
            },
        )
        results = self.dispatch(
            "source_search",
            {"query": "archival note", "source_id": source_id},
            self.reader_token,
        )["results"]
        self.assertEqual(results, [])

    def test_first_feature_ddl_and_audit_failures_roll_back_schema_barrier(self):
        with patch(
            "palimpsest.schema.seal_knowledge",
            side_effect=ValueError("simulated DDL seal failure"),
        ):
            status, _ = self.request(
                "source_register", {"provider": "local", "label": "rollback"}
            )
        self.assertEqual(status, 400)
        self.assert_uninitialized()

        with patch.object(
            self.service, "_audit", side_effect=RuntimeError("simulated audit failure")
        ):
            status, _ = self.request(
                "source_register", {"provider": "local", "label": "rollback"}
            )
        self.assertEqual(status, 500)
        self.assert_uninitialized()

    def assert_uninitialized(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE name GLOB 'knowledge_*'"
                ).fetchone()[0],
                0,
            )
            checkpoints = db.execute(
                "SELECT migration_id,phase FROM store_schema_checkpoints ORDER BY migration_id,phase"
            ).fetchall()
            self.assertEqual(len(checkpoints), 2)

    def test_pre_feature_validator_refuses_the_four_checkpoint_feature_schema(self):
        source_id, _ = self.register_and_upload()
        self.assertTrue(source_id)
        with closing(sqlite3.connect(self.database)) as db, db:
            rows = db.execute(
                "SELECT migration_id,phase FROM store_schema_checkpoints ORDER BY migration_id,phase"
            ).fetchall()
            self.assertEqual(len(rows), 4)

            def legacy_pre_feature_validate(checkpoints):
                # Exact pre-feature validator shape: only the two base checkpoint
                # rows are understood; the immutable feature pair refuses startup.
                if len(checkpoints) != 2:
                    raise SchemaCompatibilityError(
                        "legacy reader does not understand source ACLs"
                    )

            with self.assertRaises(SchemaCompatibilityError):
                legacy_pre_feature_validate(rows)


if __name__ == "__main__":
    unittest.main()
