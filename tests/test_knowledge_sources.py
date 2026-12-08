import io
import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from palimpsest.embedding_provider import EmbeddingBatch
from palimpsest.knowledge_sources import (
    AccessDenied,
    KnowledgeConflict,
    KnowledgeError,
    KnowledgeSources,
    extract_document,
    memory_access_clause,
)
from palimpsest.security import Principal
from palimpsest.store import Store


def principal(agent="writer", role="read-write", workspace="team"):
    return Principal(agent, agent, "dev", workspace, role, "cred")


class FakeEmbeddingProvider:
    def __init__(self, model_id="fake-v1"):
        self.model_id = model_id
        self.calls = 0

    @property
    def metadata(self):
        return {"model_id": self.model_id, "dimension": 2}

    def embed(self, texts):
        self.calls += 1
        return EmbeddingBatch(self.model_id, 2, tuple((1.0, 0.0) for _ in texts))


class KnowledgeSourcesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(
            Path(self.tmp.name) / "memory.db", namespace="test", workspace="team"
        )
        self.api = KnowledgeSources(self.store)
        self.writer = principal()
        self.reader = principal("reader", "agent")
        self.api.initialize()
        result = self.api.dispatch(
            "source_register",
            {"provider": "local", "label": "Handbook", "acl": [{"workspace": "team"}]},
            self.writer,
        )
        self.source = result["source_id"]

    def tearDown(self):
        self.tmp.cleanup()

    def sync(
        self,
        revision="r1",
        content="Alpha policy\n\nRetention is thirty days.",
        modified_at=None,
        metadata=None,
        expected_generation=0,
    ):
        return self.api.dispatch(
            "source_sync",
            {
                "source_id": self.source,
                "expected_generation": expected_generation,
                "items": [
                    {
                        "external_id": "handbook",
                        "path": "docs/policy.md",
                        "title": "Policy",
                        "mime": "text/markdown",
                        "revision": revision,
                        "content": content,
                        "acl": [{"workspace": "team"}],
                        "modified_at": modified_at,
                        "metadata": metadata or {},
                    }
                ],
            },
            self.writer,
        )

    def test_source_documents_report_only_bounded_provider_modified_time(self):
        self.sync(
            modified_at="2026-10-31T23:59:00Z",
            metadata={"provider_modified_at": "not-the-provider-time"},
        )
        documents = self.api.dispatch(
            "source_documents", {"source_id": self.source}, self.reader
        )
        self.assertEqual(documents["documents"][0]["index_status"], "active")
        self.assertEqual(
            documents["documents"][0]["modified_at"], "2026-10-31T23:59:00Z"
        )
        self.sync(
            revision="r2",
            content="Updated policy text.",
            modified_at="bad\nmetadata",
            metadata={"provider_modified_at": "2026-11-01T12:00:00Z"},
            expected_generation=1,
        )
        documents = self.api.dispatch(
            "source_documents", {"source_id": self.source}, self.reader
        )
        self.assertIsNone(documents["documents"][0]["modified_at"])

    def approved_memory(self):
        self.sync()
        hit = self.api.dispatch("source_search", {"query": "retention"}, self.reader)[
            "results"
        ][0]
        proposal = self.api.dispatch(
            "source_memory_propose",
            {
                "statement": "Thirty day retention.",
                "evidence": [{"chunk_id": hit["chunk_id"]}],
            },
            self.reader,
        )
        approved = self.api.dispatch(
            "source_memory_review",
            {
                "proposal_id": proposal["proposal_id"],
                "decision": "approve",
                "evidence_hash": proposal["evidence_hash"],
            },
            self.writer,
        )
        return proposal, approved

    def test_memory_list_returns_authoritative_source_document_revision_ids(self):
        proposal, _approved = self.approved_memory()

        listed = self.api.dispatch(
            "source_memory_list", {"state": "all"}, self.writer
        )
        row = next(
            item for item in listed["proposals"]
            if item["proposal_id"] == proposal["proposal_id"]
        )
        passage = row["evidence"][0]
        self.assertEqual(passage["chunk_id"], proposal["evidence"][0]["chunk_id"])
        self.assertEqual(passage["revision_id"], proposal["evidence"][0]["revision_id"])
        self.assertEqual(passage["citation"]["source_id"], self.source)
        self.assertEqual(passage["citation"]["document_id"], proposal["evidence"][0]["document_id"])

    def test_constructor_and_reads_do_not_initialize_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "empty.db", namespace="test", workspace="team")
            api = KnowledgeSources(store)
            graph = api.dispatch("source_graph", {}, self.writer)
            self.assertEqual(graph["nodes"], [])
            self.assertEqual(graph["edges"], [])
            self.assertEqual(graph["source_count"], 0)
            self.assertIs(graph["truncated"], False)
            with store._connection() as db:
                self.assertIsNone(
                    db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='knowledge_schema'"
                    ).fetchone()
                )

    def test_unauthorized_registration_does_not_initialize_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "empty.db", namespace="test", workspace="team")
            api = KnowledgeSources(store)
            with self.assertRaises(AccessDenied):
                api.dispatch("source_register", {}, principal("reader", "agent"))
            with store._connection() as db:
                self.assertIsNone(
                    db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='knowledge_schema'"
                    ).fetchone()
                )
            self.assertEqual(
                api.dispatch("knowledge_status", {}, self.writer)["sources"], 0
            )
            with store._connection() as db:
                self.assertIsNone(
                    db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='knowledge_schema'"
                    ).fetchone()
                )

    def test_generation_cas_and_authorized_cited_search(self):
        result = self.sync()
        self.assertEqual(result["generation"], 1)
        self.assertEqual(result["embedding_calls"], 0)
        with self.assertRaises(KnowledgeConflict):
            self.sync()
        hits = self.api.dispatch(
            "source_search", {"query": "retention thirty days"}, self.reader
        )
        self.assertEqual(hits["retrieval_status"], "supported")
        self.assertEqual(hits["results"][0]["citation"]["revision"], "r1")
        outsider = principal("outsider", "agent", workspace="other")
        with self.assertRaises(AccessDenied):
            self.api.dispatch("source_documents", {"source_id": self.source}, outsider)

    def test_non_owner_reader_cannot_sync_even_with_read_write_role(self):
        shared_writer = principal("shared", "read-write")
        with self.assertRaises(AccessDenied):
            self.api.dispatch(
                "source_sync",
                {"source_id": self.source, "expected_generation": 0, "items": []},
                shared_writer,
            )

    def test_unbound_source_access_update_honors_optional_generation_and_noop(self):
        noop = self.api.dispatch(
            "source_acl_update",
            {
                "source_id": self.source,
                "expected_generation": 0,
                "acl": [{"workspace": "team"}],
            },
            self.writer,
        )
        self.assertFalse(noop["applied"])
        self.assertEqual(noop["generation"], 0)

        with self.assertRaises(KnowledgeConflict):
            self.api.dispatch(
                "source_acl_update",
                {
                    "source_id": self.source,
                    "expected_generation": 7,
                    "acl": [],
                },
                self.writer,
            )
        with self.store._connection() as db:
            row = db.execute(
                "SELECT acl_json,generation FROM knowledge_sources WHERE id=?",
                (self.source,),
            ).fetchone()
        owner = {"agent": "writer", "deployment": "dev", "workspace": "team"}
        self.assertEqual(json.loads(row["acl_json"]), [owner, {"workspace": "team"}])
        self.assertEqual(row["generation"], 0)
        self.assertEqual(
            self.api.dispatch("source_state", {"source_id": self.source}, self.reader)["state"],
            "active",
            "a stale attempt must leave the existing workspace grant intact",
        )

        changed = self.api.dispatch(
            "source_acl_update",
            {"source_id": self.source, "expected_generation": 0, "acl": []},
            self.writer,
        )
        self.assertTrue(changed["applied"])
        self.assertEqual(changed["generation"], 1)
        with self.assertRaises(AccessDenied):
            self.api.dispatch("source_state", {"source_id": self.source}, self.reader)

    def test_unbound_source_access_update_keeps_legacy_generation_omission(self):
        result = self.api.dispatch(
            "source_acl_update", {"source_id": self.source, "acl": []}, self.writer
        )
        self.assertTrue(result["applied"])
        self.assertEqual(result["generation"], 1)
        with self.assertRaises(AccessDenied):
            self.api.dispatch("source_state", {"source_id": self.source}, self.reader)
        with self.assertRaises(AccessDenied):
            self.api.dispatch(
                "source_access_apply",
                {"source_id": self.source, "expected_generation": 1, "acl": []},
                self.writer,
            )

    def test_attached_source_access_review_uses_cas_and_does_not_widen_old_documents(self):
        owner_acl = [{"agent": "writer", "deployment": "dev", "workspace": "team"}]
        self.api.dispatch(
            "source_sync",
            {
                "source_id": self.source,
                "expected_generation": 0,
                "items": [
                    {
                        "external_id": "private-doc",
                        "path": "private.md",
                        "title": "Private source document",
                        "mime": "text/markdown",
                        "revision": "r1",
                        "content": "Private source evidence.",
                        "acl": owner_acl,
                    }
                ],
            },
            self.writer,
        )
        self.api.dispatch(
            "source_acl_update",
            {"source_id": self.source, "acl": []},
            self.writer,
        )
        with self.store._connection(write=True) as db:
            db.execute(
                "CREATE TABLE source_account_bindings(binding_id TEXT PRIMARY KEY,source_id TEXT NOT NULL,owner_key TEXT NOT NULL,share_with_workspace INTEGER NOT NULL,generation INTEGER NOT NULL,updated_at TEXT NOT NULL)"
            )
            db.execute(
                "INSERT INTO source_account_bindings VALUES('binding-1',?,?,0,2,'2026-11-07T00:00:00Z')",
                (self.source, "team\x1fwriter\x1fdev"),
            )

        with self.assertRaises(KnowledgeError):
            self.api.dispatch(
                "source_access_apply",
                {"source_id": self.source, "acl": [{"workspace": "team"}]},
                self.writer,
            )
        with self.assertRaises(KnowledgeConflict):
            self.api.dispatch(
                "source_access_apply",
                {
                    "source_id": self.source,
                    "expected_generation": 1,
                    "acl": [{"workspace": "team"}],
                },
                self.writer,
            )
        noop = self.api.dispatch(
            "source_access_apply",
            {"source_id": self.source, "expected_generation": 2, "acl": []},
            self.writer,
        )
        self.assertFalse(noop["applied"])
        self.assertEqual(noop["generation"], 2)
        with self.assertRaises(AccessDenied):
            self.api.dispatch(
                "source_access_apply",
                {
                    "source_id": self.source,
                    "expected_generation": 2,
                    "acl": [{"workspace": "other"}],
                },
                self.writer,
            )

        shared = self.api.dispatch(
            "source_access_apply",
            {
                "source_id": self.source,
                "expected_generation": 2,
                "acl": [{"workspace": "team"}],
            },
            self.writer,
        )
        self.assertEqual(shared["generation"], 3)
        self.assertTrue(shared["workspace_access"])
        self.assertEqual(shared["document_count"], 1)
        self.assertEqual(
            self.api.dispatch(
                "source_documents", {"source_id": self.source}, self.reader
            )["documents"],
            [],
            "the source gate can widen, but the old document ACL remains private until an explicit refresh",
        )
        with self.store._connection() as db:
            binding = db.execute(
                "SELECT share_with_workspace,generation FROM source_account_bindings WHERE source_id=?",
                (self.source,),
            ).fetchone()
        self.assertEqual(tuple(binding), (1, 3))

        self.api.dispatch(
            "source_sync",
            {
                "source_id": self.source,
                "expected_generation": 3,
                "items": [
                    {
                        "external_id": "private-doc",
                        "path": "private.md",
                        "title": "Private source document",
                        "mime": "text/markdown",
                        "revision": "r2",
                        "content": "Refreshed shared source evidence.",
                    }
                ],
            },
            self.writer,
        )
        self.assertEqual(
            len(
                self.api.dispatch(
                    "source_documents", {"source_id": self.source}, self.reader
                )["documents"]
            ),
            1,
            "an explicit refresh applies the workspace grant to the new document revision",
        )
        private = self.api.dispatch(
            "source_access_apply",
            {"source_id": self.source, "expected_generation": 4, "acl": []},
            self.writer,
        )
        self.assertFalse(private["workspace_access"])
        self.assertEqual(private["generation"], 5)
        with self.assertRaises(AccessDenied):
            self.api.dispatch("source_documents", {"source_id": self.source}, self.reader)

    def test_legacy_attached_acl_update_only_narrows_without_generation(self):
        owner_key = "team\x1fwriter\x1fdev"
        with self.store._connection(write=True) as db:
            db.execute(
                "CREATE TABLE source_account_bindings(binding_id TEXT PRIMARY KEY,source_id TEXT NOT NULL,owner_key TEXT NOT NULL,share_with_workspace INTEGER NOT NULL,generation INTEGER NOT NULL,updated_at TEXT NOT NULL)"
            )
            db.execute(
                "INSERT INTO source_account_bindings VALUES('binding-1',?,?,1,0,'2026-11-07T00:00:00Z')",
                (self.source, owner_key),
            )

        narrowed = self.api.dispatch(
            "source_acl_update", {"source_id": self.source, "acl": []}, self.writer
        )
        self.assertTrue(narrowed["applied"])
        self.assertEqual(narrowed["generation"], 1)
        with self.store._connection() as db:
            binding = db.execute(
                "SELECT share_with_workspace,generation FROM source_account_bindings WHERE source_id=?",
                (self.source,),
            ).fetchone()
        self.assertEqual(tuple(binding), (0, 1))

        noop = self.api.dispatch(
            "source_acl_update", {"source_id": self.source, "acl": []}, self.writer
        )
        self.assertFalse(noop["applied"])
        self.assertEqual(noop["generation"], 1)

        with self.assertRaises(AccessDenied):
            self.api.dispatch(
                "source_acl_update",
                {"source_id": self.source, "acl": [{"workspace": "team"}]},
                self.writer,
            )
        with self.store._connection() as db:
            generation = db.execute(
                "SELECT generation FROM knowledge_sources WHERE id=?", (self.source,)
            ).fetchone()[0]
        self.assertEqual(generation, 1)

        widened = self.api.dispatch(
            "source_access_apply",
            {
                "source_id": self.source,
                "expected_generation": 1,
                "acl": [{"workspace": "team"}],
            },
            self.writer,
        )
        self.assertTrue(widened["applied"])
        self.assertEqual(widened["generation"], 2)
        self.assertTrue(widened["workspace_access"])

    def test_authorized_source_graph_has_distinct_cited_nodes(self):
        self.sync()
        graph = self.api.dispatch("source_graph", {}, self.reader)
        source = next(node for node in graph["nodes"] if node["type"] == "source")
        document = next(node for node in graph["nodes"] if node["type"] == "document")
        self.assertEqual(source["provider"], "local")
        self.assertEqual(document["source_id"], source["source_id"])
        self.assertEqual(document["path"], "docs/policy.md")
        self.assertLessEqual(len(document["label"]), 160)
        self.assertRegex(document["revision_id"], r"^[0-9a-f-]{36}$")
        self.assertIn("truncated", graph)

    def test_source_graph_respects_private_memory_visibility(self):
        _proposal, approved = self.approved_memory()
        owner = self.api.dispatch("source_graph", {}, self.writer)
        self.assertIn(approved["memory_id"], {node["id"] for node in owner["nodes"]})
        shared_source_reader = self.api.dispatch("source_graph", {}, self.reader)
        self.assertNotIn(approved["memory_id"], {node["id"] for node in shared_source_reader["nodes"]})
        self.assertFalse(any(edge["target"] == approved["memory_id"] for edge in shared_source_reader["edges"]))

    def test_source_graph_reports_support_cap_only_after_memory_access_filtering(self):
        self.sync()
        hit = self.api.dispatch("source_search", {"query": "retention"}, self.reader)["results"][0]
        def approve(index, visibility):
            proposal = self.api.dispatch("source_memory_propose", {
                "statement": f"Retention policy observation {index}.",
                "evidence": [{"chunk_id": hit["chunk_id"]}],
            }, self.reader)
            return self.api.dispatch("source_memory_review", {
                "proposal_id": proposal["proposal_id"], "decision": "approve",
                "evidence_hash": proposal["evidence_hash"], "visibility": visibility,
            }, self.writer)
        private = approve("private", "private")
        for index in range(100):
            approve(index, "workspace")
        reader = self.api.dispatch("source_graph", {}, self.reader)
        self.assertEqual(sum(node["type"] == "memory" for node in reader["nodes"]), 100)
        self.assertNotIn(private["memory_id"], {node["id"] for node in reader["nodes"]})
        self.assertFalse(reader["truncated"], "hidden supported memories cannot affect completeness")
        owner = self.api.dispatch("source_graph", {}, self.writer)
        self.assertEqual(sum(node["type"] == "memory" for node in owner["nodes"]), 100)
        self.assertTrue(owner["truncated"], "an omitted authorized support must mark the graph partial")
        approve("additional", "workspace")
        reader = self.api.dispatch("source_graph", {}, self.reader)
        self.assertEqual(sum(node["type"] == "memory" for node in reader["nodes"]), 100)
        self.assertTrue(reader["truncated"])

    def test_citation_revision_id_binds_active_search_document_graph_and_acl(self):
        self.sync(content="Repeated phrase. Repeated phrase.")
        hit = self.api.dispatch(
            "source_search", {"query": "repeated phrase"}, self.reader
        )["results"][0]
        self.assertRegex(hit["revision_id"], r"^[0-9a-f-]{36}$")
        self.assertEqual(hit["citation"]["content_hash"], hit["content_hash"])
        document = self.api.dispatch(
            "source_document", {"document_id": hit["document_id"]}, self.reader
        )
        matching = next(
            chunk for chunk in document["chunks"] if chunk["chunk_id"] == hit["chunk_id"]
        )
        self.assertEqual(document["source_id"], hit["source_id"])
        self.assertEqual(document["revision_id"], hit["revision_id"])
        self.assertEqual(matching["revision_id"], hit["revision_id"])
        self.assertEqual(matching["content_hash"], hit["citation"]["content_hash"])
        graph = self.api.dispatch("source_graph", {}, self.reader)
        graph_document = next(
            node for node in graph["nodes"] if node.get("document_id") == hit["document_id"]
        )
        self.assertEqual(graph_document["revision_id"], hit["revision_id"])

        self.api.dispatch(
            "source_sync",
            {
                "source_id": self.source,
                "expected_generation": 1,
                "items": [{
                    "external_id": "handbook",
                    "path": "docs/renamed-policy.md",
                    "title": "Renamed policy",
                    "mime": "text/markdown",
                    "revision": "r2",
                    "content": "A changed current document without the repeated phrase.",
                    "acl": [{"workspace": "team"}],
                }],
            },
            self.writer,
        )
        current = self.api.dispatch(
            "source_document", {"document_id": hit["document_id"]}, self.reader
        )
        self.assertNotEqual(current["revision_id"], hit["revision_id"])
        self.assertNotIn(hit["chunk_id"], {chunk["chunk_id"] for chunk in current["chunks"]})
        with self.assertRaises(AccessDenied):
            self.api.dispatch(
                "source_document", {"document_id": hit["document_id"]},
                principal("outsider", "agent", "other-workspace"),
            )

        self.api.dispatch(
            "source_sync",
            {"source_id": self.source, "expected_generation": 2, "items": [], "replace_missing": True},
            self.writer,
        )
        with self.assertRaises(AccessDenied):
            self.api.dispatch(
                "source_document", {"document_id": hit["document_id"]}, self.reader
            )

    def test_fts_retrieves_beyond_preview_and_filters_acl_before_candidate_cap(self):
        private_acl = [{"agent": "writer", "deployment": "dev", "workspace": "team"}]
        items = [
            {
                "external_id": f"private-{i:03d}",
                "path": f"private/{i:03d}.md",
                "revision": "r1",
                "content": f"needle secret record {i}",
                "mime": "text/markdown",
                "acl": private_acl,
            }
            for i in range(204)
        ]
        items.append(
            {
                "external_id": "shared-last",
                "path": "shared/last.md",
                "revision": "r1",
                "content": "needle shared record",
                "mime": "text/markdown",
                "acl": [{"workspace": "team"}],
            }
        )
        self.api.dispatch(
            "source_sync",
            {"source_id": self.source, "expected_generation": 0, "items": items},
            self.writer,
        )
        result = self.api.dispatch(
            "source_search", {"query": "needle", "limit": 5}, self.reader
        )
        self.assertEqual(
            [row["citation"]["path"] for row in result["results"]], ["shared/last.md"]
        )
        self.assertEqual(result["native_bsc_status"], "scored")

    def test_bounded_html_and_docx_extraction(self):
        html_text = extract_document(
            "<h1>Rules</h1><p>Thirty &amp; sixty days.</p><script>private()</script>",
            "text/html",
        )
        self.assertIn("Thirty & sixty days.", html_text)
        self.assertNotIn("private", html_text)
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(
                "word/document.xml",
                "<w:document><w:p><w:r><w:t>DOCX policy</w:t></w:r></w:p></w:document>",
            )
        self.assertEqual(
            extract_document(
                output.getvalue(),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ),
            "DOCX policy",
        )

    def test_pdf_setup_error_or_bounded_text_extraction(self):
        try:
            import pypdf  # noqa: F401
        except ImportError:
            with self.assertRaisesRegex(
                KnowledgeError, r"install palimpsest-memory\[documents\]"
            ):
                extract_document(b"%PDF-1.4", "application/pdf")
            return
        stream = b"BT /F1 12 Tf 72 720 Td (Retention rule thirty days) Tj ET"
        objects = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        ]
        pdf = bytearray(b"%PDF-1.4\n")
        offsets = [0]
        for index, obj in enumerate(objects, 1):
            offsets.append(len(pdf))
            pdf.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
        xref = len(pdf)
        pdf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
        for offset in offsets[1:]:
            pdf.extend(f"{offset:010d} 00000 n \n".encode())
        pdf.extend(
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
        )
        loader_path = os.environ.get("LD_LIBRARY_PATH", "/synthetic/python/lib")
        with patch.dict(
            os.environ,
            {
                "LD_LIBRARY_PATH": loader_path,
                "PALIMPSEST_TOKEN": "synthetic-secret-must-not-reach-parser",
                "REMOTE_GPU_API_KEY": "synthetic-provider-secret",
            },
        ):
            with patch(
                "palimpsest.knowledge_sources.subprocess.run", wraps=subprocess.run
            ) as run:
                extracted = extract_document(bytes(pdf), "application/pdf")
        worker_env = run.call_args.kwargs["env"]
        self.assertEqual(worker_env.get("LD_LIBRARY_PATH"), loader_path)
        self.assertNotIn("PALIMPSEST_TOKEN", worker_env)
        self.assertNotIn("REMOTE_GPU_API_KEY", worker_env)
        self.assertIn("Retention rule thirty days", extracted)
        self.assertIn("[Page 1]", extracted)

    def test_provider_vectors_reuse_content_model_and_acl_partition(self):
        provider = FakeEmbeddingProvider()
        api = KnowledgeSources(self.store, embedding_provider=provider)
        first = api.dispatch(
            "source_sync",
            {
                "source_id": self.source,
                "expected_generation": 0,
                "items": [
                    {
                        "external_id": "same",
                        "path": "one.md",
                        "revision": "r1",
                        "content": "Stable chunk.",
                        "mime": "text/markdown",
                    }
                ],
            },
            self.writer,
        )
        self.assertEqual(first["embedding_calls"], 1)
        second = api.dispatch(
            "source_sync",
            {
                "source_id": self.source,
                "expected_generation": 1,
                "items": [
                    {
                        "external_id": "same",
                        "path": "renamed.md",
                        "revision": "r2",
                        "content": "Stable chunk.",
                        "mime": "text/markdown",
                    }
                ],
            },
            self.writer,
        )
        self.assertEqual(second["embedding_calls"], 0)
        self.assertEqual(second["reused_vectors"], 1)
        self.assertEqual(provider.calls, 1)
        api.embedding_provider = FakeEmbeddingProvider("fake-v2")
        third = api.dispatch(
            "source_sync",
            {
                "source_id": self.source,
                "expected_generation": 2,
                "items": [
                    {
                        "external_id": "same",
                        "path": "renamed.md",
                        "revision": "r3",
                        "content": "Stable chunk.",
                        "mime": "text/markdown",
                    }
                ],
            },
            self.writer,
        )
        self.assertEqual(third["embedding_calls"], 1)
        with patch(
            "palimpsest.knowledge_sources.CHUNKER_VERSION", "paragraph-window-v2"
        ):
            fourth = api.dispatch(
                "source_sync",
                {
                    "source_id": self.source,
                    "expected_generation": 3,
                    "items": [
                        {
                            "external_id": "same",
                            "path": "renamed.md",
                            "revision": "r4",
                            "content": "Stable chunk.",
                            "mime": "text/markdown",
                        }
                    ],
                },
                self.writer,
            )
        self.assertEqual(fourth["embedding_calls"], 1)

    def test_proposal_requires_current_exact_evidence_and_review(self):
        self.sync()
        hits = self.api.dispatch("source_search", {"query": "retention"}, self.reader)[
            "results"
        ]
        proposal = self.api.dispatch(
            "source_memory_propose",
            {
                "statement": "The policy keeps records for thirty days.",
                "evidence": [{"chunk_id": hits[0]["chunk_id"]}],
            },
            self.reader,
        )
        self.assertEqual(proposal["state"], "pending_review")
        with self.assertRaises(KnowledgeError):
            self.api.dispatch(
                "source_memory_review",
                {
                    "proposal_id": proposal["proposal_id"],
                    "decision": "approve",
                    "evidence_hash": "bad",
                },
                self.writer,
            )
        reviewed = self.api.dispatch(
            "source_memory_review",
            {
                "proposal_id": proposal["proposal_id"],
                "decision": "approve",
                "evidence_hash": proposal["evidence_hash"],
            },
            self.writer,
        )
        self.assertEqual(reviewed["state"], "approved")
        stored = self.store.inspect(reviewed["memory_id"], self.writer)
        self.assertEqual(stored["content"], "The policy keeps records for thirty days.")
        self.assertEqual(
            stored["provenance_ref"], "knowledge-proposal:" + proposal["proposal_id"]
        )

    def test_stale_revision_and_disconnect_gate_derived_memory_without_erasing_it(self):
        self.sync()
        hit = self.api.dispatch("source_search", {"query": "retention"}, self.reader)[
            "results"
        ][0]
        proposal = self.api.dispatch(
            "source_memory_propose",
            {
                "statement": "Thirty day retention.",
                "evidence": [{"chunk_id": hit["chunk_id"]}],
            },
            self.reader,
        )
        approved = self.api.dispatch(
            "source_memory_review",
            {
                "proposal_id": proposal["proposal_id"],
                "decision": "approve",
                "evidence_hash": proposal["evidence_hash"],
            },
            self.writer,
        )
        self.api.dispatch(
            "source_sync",
            {
                "source_id": self.source,
                "expected_generation": 1,
                "items": [
                    {
                        "external_id": "handbook",
                        "path": "docs/policy.md",
                        "title": "Policy",
                        "mime": "text/markdown",
                        "revision": "r2",
                        "content": "New rules apply.",
                        "acl": [{"workspace": "team"}],
                    }
                ],
            },
            self.writer,
        )
        with self.store._connection() as db:
            current_sql, current_params = memory_access_clause(db, self.writer)
            retained_sql, retained_params = memory_access_clause(
                db, self.writer, require_current=False
            )
            self.assertIsNone(
                db.execute(
                    f"SELECT 1 FROM memories m WHERE m.id=? AND ({current_sql})",
                    (approved["memory_id"], *current_params),
                ).fetchone()
            )
            self.assertIsNotNone(
                db.execute(
                    f"SELECT 1 FROM memories m WHERE m.id=? AND ({retained_sql})",
                    (approved["memory_id"], *retained_params),
                ).fetchone()
            )
        self.api.dispatch("source_disconnect", {"source_id": self.source}, self.writer)
        self.assertEqual(
            self.api.dispatch(
                "source_documents", {"source_id": self.source}, self.reader
            )["documents"],
            [],
        )
        with self.store._connection() as db:
            retained_sql, retained_params = memory_access_clause(
                db, self.writer, require_current=False
            )
            self.assertIsNone(
                db.execute(
                    f"SELECT 1 FROM memories m WHERE m.id=? AND ({retained_sql})",
                    (approved["memory_id"], *retained_params),
                ).fetchone()
            )
        with self.assertRaisesRegex(ValueError, "memory not available"):
            self.store.inspect(approved["memory_id"], self.writer)
        with self.store._connection() as db:
            retained = db.execute(
                "SELECT status,provenance_ref,provenance_hash FROM memories WHERE id=?",
                (approved["memory_id"],),
            ).fetchone()
            support_count = db.execute(
                "SELECT count(*) FROM knowledge_memory_support WHERE memory_id=?",
                (approved["memory_id"],),
            ).fetchone()[0]
            self.assertEqual(retained["status"], "active")
            self.assertTrue(
                retained["provenance_ref"].startswith("knowledge-proposal:")
            )
            self.assertEqual(support_count, 1)

    def test_malformed_retention_deadline_withholds_support_change(self):
        _proposal, approved = self.approved_memory()
        self.api.dispatch(
            "source_sync",
            {
                "source_id": self.source,
                "expected_generation": 1,
                "items": [{
                    "external_id": "handbook",
                    "path": "docs/policy.md",
                    "title": "Policy",
                    "mime": "text/markdown",
                    "revision": "r2",
                    "content": "New rules apply.",
                    "acl": [{"workspace": "team"}],
                }],
            },
            self.writer,
        )
        with patch.object(self.store, "_now", return_value="2026-03-01T00:00:00Z"):
            with self.store._connection(write=True) as db:
                db.execute(
                    "INSERT INTO retention(fact_id,expires_at,policy) VALUES(?,?,?)",
                    (approved["memory_id"], "not-an-iso-timestamp", "suppress"),
                )

            listed = self.api.dispatch("source_memory_list", {"state": "all"}, self.writer)
            self.assertEqual(listed["support_changes"], [])

            with self.store._connection(write=True) as db:
                db.execute(
                    "UPDATE retention SET expires_at=? WHERE fact_id=?",
                    ("2026-03-01T01:00:00+01:00", approved["memory_id"]),
                )
            listed = self.api.dispatch("source_memory_list", {"state": "all"}, self.writer)
            self.assertEqual(listed["support_changes"], [])

            with self.store._connection(write=True) as db:
                db.execute(
                    "UPDATE retention SET expires_at=? WHERE fact_id=?",
                    ("2026-03-01T00:00:00.000001Z", approved["memory_id"]),
                )
            listed = self.api.dispatch("source_memory_list", {"state": "all"}, self.writer)
            self.assertEqual(len(listed["support_changes"]), 1)

    def test_approved_memory_support_change_is_deduplicated_and_owner_scoped(self):
        _proposal, approved = self.approved_memory()
        self.api.dispatch(
            "source_sync",
            {
                "source_id": self.source,
                "expected_generation": 1,
                "items": [
                    {
                        "external_id": "handbook",
                        "path": "docs/policy.md",
                        "title": "Policy",
                        "mime": "text/markdown",
                        "revision": "r2",
                        "content": "New rules apply.",
                        "acl": [{"workspace": "team"}],
                    }
                ],
            },
            self.writer,
        )
        before = self.api.dispatch("source_memory_list", {"state": "all"}, self.writer)
        after = self.api.dispatch("source_memory_list", {"state": "all"}, self.writer)
        self.assertEqual(before["support_changes"], after["support_changes"])
        self.assertFalse(before["support_changes_truncated"])
        change = before["support_changes"][0]
        self.assertEqual(change["memory_id"], approved["memory_id"])
        self.assertEqual(change["old_revision"], "r1")
        self.assertEqual(change["new_revision"], "r2")
        self.assertEqual(change["status"], "unresolved")
        self.assertFalse(change["auto_correction"])
        self.assertNotIn("statement", change)
        self.assertNotIn("content", change)
        self.assertEqual(
            self.api.dispatch("source_memory_list", {"state": "all"}, self.reader)[
                "support_changes"
            ],
            [],
        )

    def test_failed_sync_has_no_notification_and_delete_restore_are_distinct(self):
        _proposal, approved = self.approved_memory()
        with self.assertRaises(KnowledgeError):
            self.api.dispatch(
                "source_sync",
                {
                    "source_id": self.source,
                    "expected_generation": 1,
                    "items": [
                        {
                            "external_id": "handbook",
                            "revision": "bad",
                            "content": "bad",
                            "mime": "text/markdown",
                            "metadata": object(),
                        }
                    ],
                },
                self.writer,
            )
        self.assertEqual(
            self.api.dispatch("source_memory_list", {"state": "all"}, self.writer)[
                "support_changes"
            ],
            [],
        )
        self.api.dispatch(
            "source_sync",
            {
                "source_id": self.source,
                "expected_generation": 1,
                "items": [{"external_id": "handbook", "deleted": True}],
            },
            self.writer,
        )
        self.assertEqual(
            self.api.dispatch(
                "source_documents", {"source_id": self.source}, self.reader
            )["documents"],
            [],
            "withdrawn document rows do not appear in the active-only inventory",
        )
        deleted = self.api.dispatch("source_memory_list", {"state": "all"}, self.writer)[
            "support_changes"
        ][0]
        self.assertEqual(deleted["status"], "source_withdrawn")
        self.assertIsNone(deleted["new_revision"])
        self.api.dispatch(
            "source_sync",
            {
                "source_id": self.source,
                "expected_generation": 2,
                "items": [
                    {
                        "external_id": "handbook",
                        "path": "docs/policy.md",
                        "title": "Policy",
                        "mime": "text/markdown",
                        "revision": "r3",
                        "content": "Restored policy.",
                        "acl": [{"workspace": "team"}],
                    }
                ],
            },
            self.writer,
        )
        restored = self.api.dispatch("source_memory_list", {"state": "all"}, self.writer)[
            "support_changes"
        ][0]
        self.assertEqual(restored["status"], "unresolved")
        self.assertEqual(restored["new_revision"], "r3")
        self.assertNotEqual(deleted["change_id"], restored["change_id"])
        self.assertEqual(self.store.inspect(approved["memory_id"], self.writer)["status"], "active")


if __name__ == "__main__":
    unittest.main()
