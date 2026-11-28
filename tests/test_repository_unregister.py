"""Repository removal requires a scoped, current, one-use preview."""
import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class RepositoryUnregisterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
        self.git("add", "app.py")
        self.git("-c", "user.name=test", "-c", "user.email=test@example.test", "commit", "-qm", "initial")
        self.db = root / "memory.sqlite3"
        self.store = Store(self.db, namespace="tenant-a", workspace="workspace-a")
        self.service = Service(self.store)
        self.owner = Identity("operator", "local", "workspace-a")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], text=True, stderr=subprocess.DEVNULL
        ).strip()

    def index_and_link(self):
        indexed = self.service.dispatch("code_index_repository", {"path": str(self.repo)}, principal=self.owner)
        memory = self.service.dispatch(
            "remember", {"content": "Cedar uses a local source index", "source": "synthetic:repo-unregister"},
            principal=self.owner,
        )
        self.service.dispatch(
            "code_link_memory",
            {"memory_id": memory["id"], "repository": str(self.repo), "path": "app.py",
             "line": 1, "revision": indexed["revision"]},
            principal=self.owner,
        )
        return indexed, memory

    def test_real_service_preview_is_read_only_and_confirm_retains_citations(self):
        indexed, memory = self.index_and_link()
        audit_before = len(self.store.audit_list(limit=200))
        before = self.service.dispatch("code_index_status", {"path": str(self.repo)}, principal=self.owner)
        preview = self.service.dispatch(
            "code_repository_unregister_preview", {"path": str(self.repo)}, principal=self.owner
        )
        self.assertTrue(preview["read_only"])
        self.assertFalse(preview["durable_memories_touched"])
        self.assertEqual(preview["repository_revision"], indexed["revision"])
        self.assertEqual(preview["code_memory_links"], 1)
        self.assertEqual(preview["code_memory_link_examples"][0]["path"], "app.py")
        self.assertIn("run", {item["name"] for item in preview["symbol_examples"]})
        self.assertEqual(self.service.dispatch("code_index_status", {"path": str(self.repo)}, principal=self.owner), before)
        self.assertEqual(len(self.store.audit_list(limit=200)), audit_before)

        with self.assertRaisesRegex(ValueError, "confirm=true"):
            self.service.dispatch(
                "code_repository_unregister",
                {"path": str(self.repo), "preview_token": preview["preview_token"], "confirm": False},
                principal=self.owner,
            )
        result = self.service.dispatch(
            "code_repository_unregister",
            {"path": str(self.repo), "preview_token": preview["preview_token"], "confirm": True},
            principal=self.owner,
        )
        self.assertEqual(result["status"], "unregistered")
        self.assertFalse(result["shared_index_retained"])
        self.assertFalse(result["durable_memories_touched"])
        status = self.service.dispatch("code_index_status", {"path": str(self.repo)}, principal=self.owner)
        self.assertEqual((status["file_count"], status["symbol_count"], status["edge_count"]), (0, 0, 0))
        links = self.service.dispatch("code_memory_links", {"memory_id": memory["id"]}, principal=self.owner)["results"]
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["status"], "invalidated")
        self.assertEqual(links[0]["invalidation_reason"], "repository_unregistered")
        self.assertEqual(len(self.store.list_facts()), 1)
        with self.store.read_connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM code_repositories WHERE path=?", (str(self.repo),)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM code_repository_scopes").fetchone()[0], 0)
        with self.assertRaisesRegex(ValueError, "unavailable, expired, or already used"):
            self.service.dispatch(
                "code_repository_unregister",
                {"path": str(self.repo), "preview_token": preview["preview_token"], "confirm": True},
                principal=self.owner,
            )

    def test_shared_scope_detaches_only_caller_then_last_scope_removes_index(self):
        _first, _memory = self.index_and_link()
        second_store = Store(self.db, namespace="tenant-b", workspace="workspace-b")
        second = Service(second_store)
        second_owner = Identity("operator-b", "local", "workspace-b")
        second.dispatch("code_index_repository", {"path": str(self.repo)}, principal=second_owner)

        preview = self.service.dispatch(
            "code_repository_unregister_preview", {"path": str(self.repo)}, principal=self.owner
        )
        self.assertEqual(preview["shared_repository_scopes"], 2)
        self.assertEqual(preview["action"], "detach_scope_keep_shared_index")
        removed = self.service.dispatch(
            "code_repository_unregister",
            {"path": str(self.repo), "preview_token": preview["preview_token"], "confirm": True},
            principal=self.owner,
        )
        self.assertTrue(removed["shared_index_retained"])
        self.assertGreater(second.dispatch("code_index_status", {"path": str(self.repo)}, principal=second_owner)["file_count"], 0)
        self.assertEqual(self.service.dispatch("code_index_status", {"path": str(self.repo)}, principal=self.owner)["file_count"], 0)

        last_preview = second.dispatch(
            "code_repository_unregister_preview", {"path": str(self.repo)}, principal=second_owner
        )
        self.assertEqual(last_preview["shared_repository_scopes"], 1)
        removed = second.dispatch(
            "code_repository_unregister",
            {"path": str(self.repo), "preview_token": last_preview["preview_token"], "confirm": True},
            principal=second_owner,
        )
        self.assertFalse(removed["shared_index_retained"])
        self.assertEqual(second.dispatch("code_index_status", {"path": str(self.repo)}, principal=second_owner)["file_count"], 0)
        with second_store.read_connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM code_repository_scopes").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM code_files").fetchone()[0], 0)

    def test_revision_change_and_other_principal_cannot_confirm(self):
        self.index_and_link()
        preview = self.service.dispatch(
            "code_repository_unregister_preview", {"path": str(self.repo)}, principal=self.owner
        )
        other = Identity("other", "local", "workspace-a")
        args = {"path": str(self.repo), "preview_token": preview["preview_token"], "confirm": True}
        with self.assertRaisesRegex(ValueError, "another principal"):
            self.service.dispatch("code_repository_unregister", args, principal=other)
        with self.assertRaisesRegex(ValueError, "unavailable, expired, or already used"):
            self.service.dispatch("code_repository_unregister", args, principal=self.owner)

        preview = self.service.dispatch(
            "code_repository_unregister_preview", {"path": str(self.repo)}, principal=self.owner
        )
        (self.repo / "app.py").write_text("def run():\n    return 2\n", encoding="utf-8")
        self.git("add", "app.py")
        self.git("-c", "user.name=test", "-c", "user.email=test@example.test", "commit", "-qm", "next")
        with self.assertRaisesRegex(ValueError, "revision changed after preview"):
            self.service.dispatch(
                "code_repository_unregister",
                {"path": str(self.repo), "preview_token": preview["preview_token"], "confirm": True},
                principal=self.owner,
            )
        self.assertGreater(self.service.dispatch("code_index_status", {"path": str(self.repo)}, principal=self.owner)["file_count"], 0)

    def test_registered_mcp_tools_run_preview_and_explicit_confirmation(self):
        import adapters.palimpsest_mcp as adapter
        from tests.test_search_pagination_transports import _payload

        self.service.dispatch("code_index_repository", {"path": str(self.repo)}, principal=self.owner)

        class BoundService:
            def dispatch(_self, operation, args):
                return self.service.dispatch(operation, args, principal=self.owner)

        with patch.object(adapter, "_service", BoundService()):
            preview_call = asyncio.run(adapter.mcp.call_tool(
                "code_repository_unregister_preview", {"path": str(self.repo)}
            ))
            if isinstance(preview_call, tuple):
                self.assertFalse(preview_call[1])
            preview = _payload(preview_call)
            self.assertTrue(preview["read_only"])
            remove_call = asyncio.run(adapter.mcp.call_tool(
                "code_repository_unregister",
                {"path": str(self.repo), "preview_token": preview["preview_token"], "confirm": True},
            ))
            if isinstance(remove_call, tuple):
                self.assertFalse(remove_call[1])
            removed = _payload(remove_call)
            self.assertEqual(removed["status"], "unregistered")
        self.assertEqual(self.service.dispatch("code_index_status", {"path": str(self.repo)}, principal=self.owner)["file_count"], 0)

    def test_oversized_retained_manifest_refuses_preview_without_cache_or_audit_write(self):
        self.service.dispatch("code_index_repository", {"path": str(self.repo)}, principal=self.owner)
        with self.store.transaction() as db:
            db.execute(
                "UPDATE code_upstream_backends SET snapshot=? WHERE repository_id=("
                "SELECT id FROM code_repositories WHERE path=?)",
                ("x" * (self.service.code_index.MAX_INDEX_METADATA_BYTES + 1), str(self.repo)),
            )
        audit_before = len(self.store.audit_list(limit=200))
        with self.assertRaisesRegex(ValueError, "metadata is too large"):
            self.service.dispatch(
                "code_repository_unregister_preview", {"path": str(self.repo)}, principal=self.owner
            )
        self.assertEqual(self.service.code_index._unregister_previews, {})
        self.assertEqual(len(self.store.audit_list(limit=200)), audit_before)

    def test_audit_failure_rolls_back_unregistration(self):
        self.service.dispatch("code_index_repository", {"path": str(self.repo)}, principal=self.owner)
        preview = self.service.dispatch(
            "code_repository_unregister_preview", {"path": str(self.repo)}, principal=self.owner
        )
        with patch.object(self.store, "audit_event", side_effect=RuntimeError("audit unavailable")):
            with self.assertRaisesRegex(RuntimeError, "audit unavailable"):
                self.service.dispatch(
                    "code_repository_unregister",
                    {"path": str(self.repo), "preview_token": preview["preview_token"], "confirm": True},
                    principal=self.owner,
                )
        self.assertGreater(
            self.service.dispatch("code_index_status", {"path": str(self.repo)}, principal=self.owner)["file_count"],
            0,
        )


if __name__ == "__main__":
    unittest.main()
