"""Owner-bound indexing-policy previews and refresh reconciliation."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from contracts.operations import ContractError
from palimpsest.embedding_provider import EmbeddingBatch
from palimpsest.identity import Identity
from palimpsest.knowledge_accounts import (
    KnowledgeAccounts,
    ProviderProfile,
    SourceAccounts,
)
from palimpsest.knowledge_service import SourcePolicyConflict
from palimpsest.knowledge_sources import AccessDenied, KnowledgeSources
from palimpsest.service import Service
from palimpsest.store import Store

OWNER = SimpleNamespace(
    agent="alice",
    deployment="test",
    workspace="team",
    role="admin",
    principal_id="alice:test:team",
    credential_id="fixture-credential",
)
READER = Identity("reader", "test", "team")
DEFAULT = {"version": 1, "include_prefixes": [], "exclude_patterns": []}


class FakeEmbeddingProvider:
    def __init__(self):
        self.calls = 0

    @property
    def metadata(self):
        return {"model_id": "source-policy-fixture", "dimension": 2}

    def embed(self, texts):
        self.calls += 1
        return EmbeddingBatch(
            "source-policy-fixture", 2, tuple((1.0, 0.0) for _ in texts)
        )


class SourcePolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "fixture@example.test")
        self.git("config", "user.name", "Fixture")
        self.write("public.md", "Public evidence stays available.\n")
        self.write("private/guide.md", "Private evidence is excluded.\n")
        self.git("add", ".")
        self.git("commit", "-qm", "initial")
        self.config = self.root / "accounts.json"
        self.config.write_text(
            json.dumps(
                {
                    "accounts": [
                        {
                            "account_id": "local-account",
                            "provider": "local_git",
                            "owner_key": "team\x1falice\x1ftest",
                            "external_account_id": "repo",
                            "repository_alias": "repo",
                            "selections": [
                                {
                                    "selection_id": "main",
                                    "kind": "repository",
                                    "label": "Main",
                                    "ref": "HEAD",
                                }
                            ],
                        }
                    ],
                    "repositories": {"repo": str(self.repo)},
                }
            ),
            encoding="utf-8",
        )
        self.config.chmod(0o600)
        self.store = Store(self.root / "memory.sqlite3", namespace="test", workspace="team")
        self.embedding = FakeEmbeddingProvider()
        self.engine = KnowledgeSources(self.store, embedding_provider=self.embedding)
        self.engine.initialize()
        self.accounts = SourceAccounts(self.store, self.engine, self.config)
        self.service = Service(self.store)
        self.attached = self.accounts.dispatch(
            "source_attach", {"account_id": "local-account", "selection_id": "main"}, OWNER
        )
        self.source_id = self.attached["source_id"]
        self.initial = self.refresh(0)

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], stderr=subprocess.DEVNULL
        ).decode().strip()

    def write(self, relative, content):
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def refresh(self, generation, **extra):
        return self.accounts.dispatch(
            "source_refresh",
            {"source_id": self.source_id, "expected_generation": generation, **extra},
            OWNER,
        )

    def preview(self, policy, principal=OWNER):
        return self.service.dispatch(
            "source_policy_preview",
            {"source_id": self.source_id, "proposed_policy": policy},
            principal=principal,
        )

    def apply(self, generation, preview):
        return self.service.dispatch(
            "source_policy_apply",
            {
                "source_id": self.source_id,
                "expected_generation": generation,
                "preview_sha256": preview["preview_sha256"],
                "proposed_policy": preview["proposed_policy"],
            },
            principal=OWNER,
        )

    def active_paths(self):
        with self.store._connection() as db:
            return [
                row[0]
                for row in db.execute(
                    "SELECT path FROM knowledge_documents WHERE source_id=? AND state='active' ORDER BY path",
                    (self.source_id,),
                )
            ]

    def binding(self):
        with self.store._connection() as db:
            return dict(
                db.execute(
                    "SELECT * FROM source_account_bindings WHERE source_id=?",
                    (self.source_id,),
                ).fetchone()
            )

    def test_shared_source_history_hides_aggregate_metrics_from_nonowners(self):
        # The attached source owns two documents whose grants remain private to
        # the attaching principal even after the source itself is shared.
        with self.store._connection() as db:
            generation = db.execute(
                "SELECT generation FROM knowledge_sources WHERE id=?", (self.source_id,)
            ).fetchone()[0]
            acl_rows = db.execute(
                "SELECT id,acl_json FROM knowledge_documents WHERE source_id=? ORDER BY id", (self.source_id,)
            ).fetchall()
        for row in acl_rows:
            grants = json.loads(row["acl_json"])
            self.assertTrue(any(grant.get("agent") == OWNER.agent for grant in grants))
            self.assertFalse(any(grant.get("workspace") == OWNER.workspace and "agent" not in grant for grant in grants))

        self.service.dispatch(
            "source_access_apply",
            {"source_id": self.source_id, "expected_generation": generation, "acl": [{"workspace": OWNER.workspace}]},
            principal=OWNER,
        )
        self.assertEqual(
            self.service.dispatch("source_documents", {"source_id": self.source_id}, READER)["documents"],
            [],
        )
        owner_history = self.service.dispatch(
            "source_refresh_history", {"source_id": self.source_id}, OWNER
        )
        self.assertNotEqual(owner_history["runs"][0]["metrics"], {})
        reader_history = self.service.dispatch(
            "source_refresh_history", {"source_id": self.source_id}, READER
        )
        self.assertEqual(reader_history["runs"][0]["metrics"], {})

        # With no hidden documents, the reader can see both records but still
        # receives no whole-source metrics.
        with self.store._connection(write=True) as db:
            db.executemany(
                "UPDATE knowledge_documents SET acl_json=? WHERE id=?",
                [(json.dumps([{"workspace": OWNER.workspace}]), row["id"]) for row in acl_rows],
            )
        visible_docs = self.service.dispatch(
            "source_documents", {"source_id": self.source_id}, READER
        )["documents"]
        self.assertEqual(len(visible_docs), 2)
        zero_hidden_history = self.service.dispatch(
            "source_refresh_history", {"source_id": self.source_id}, READER
        )
        self.assertEqual(zero_hidden_history["runs"][0]["metrics"], {})
        self.assertEqual(set(reader_history), set(zero_hidden_history))
        self.assertEqual(set(reader_history["runs"][0]), set(zero_hidden_history["runs"][0]))

        # Restore one old owner-only grant. The response remains identical even
        # though the reader now has one hidden document rather than none.
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE knowledge_documents SET acl_json=? WHERE id=?",
                (acl_rows[0]["acl_json"], acl_rows[0]["id"]),
            )
        visible_docs = self.service.dispatch(
            "source_documents", {"source_id": self.source_id}, READER
        )["documents"]
        self.assertEqual(len(visible_docs), 1)
        one_hidden_history = self.service.dispatch(
            "source_refresh_history", {"source_id": self.source_id}, READER
        )
        self.assertEqual(one_hidden_history["runs"][0]["metrics"], {})
        self.assertEqual(set(zero_hidden_history), set(one_hidden_history))
        self.assertEqual(set(zero_hidden_history["runs"][0]), set(one_hidden_history["runs"][0]))

        with self.assertRaises(AccessDenied):
            self.service.dispatch(
                "source_refresh_history",
                {"source_id": self.source_id},
                Identity("outsider", "test", "outside-team"),
            )
        workspace_admin = SimpleNamespace(
            agent="other-admin", deployment="test", workspace=OWNER.workspace, role="admin"
        )
        admin_history = self.service.dispatch(
            "source_refresh_history", {"source_id": self.source_id}, workspace_admin
        )
        self.assertEqual(admin_history["runs"][0]["metrics"], {})
        self.assertEqual(set(admin_history["runs"][0]), set(owner_history["runs"][0]))

    def test_preview_is_read_only_owner_scoped_and_apply_is_cas_bound(self):
        with self.store._connection() as db:
            before_tables = db.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
            before_counts = {
                table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in (
                    "knowledge_sources",
                    "knowledge_documents",
                    "knowledge_revisions",
                    "source_account_bindings",
                )
            }
        audit_before = len(self.store.audit_list(limit=1000))
        self.accounts.catalog.fetch = Mock(
            side_effect=AssertionError("policy preview/apply must not fetch provider data")
        )
        proposal = {"version": 1, "include_prefixes": [], "exclude_patterns": ["private/**"]}
        preview = self.preview(proposal)
        self.assertEqual(preview["impact"]["readable_active_documents"], 2)
        self.assertEqual(preview["impact"]["readable_withdrawal_count"], 1)
        self.assertFalse(preview["impact"]["provider_fetch_started"])
        self.assertEqual(preview["generation"], 1)
        self.assertEqual(preview["indexed_revision"]["status"], "verified_commit")
        with self.assertRaises((ContractError, AccessDenied)):
            self.preview(proposal, principal=READER)
        with self.store._connection() as db:
            after_tables = db.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
            after_counts = {
                table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in before_counts
            }
        self.assertEqual([tuple(row) for row in before_tables], [tuple(row) for row in after_tables])
        self.assertEqual(before_counts, after_counts)
        self.assertEqual(len(self.store.audit_list(limit=1000)), audit_before)

        applied = self.apply(1, preview)
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["readable_withdrawn_count"], 1)
        self.assertEqual(self.active_paths(), ["public.md"])
        with self.assertRaises(SourcePolicyConflict):
            self.apply(1, preview)

        current = self.preview(proposal)
        generation = current["generation"]
        noop = self.apply(generation, current)
        self.assertFalse(noop["applied"])
        self.assertEqual(noop["generation"], generation)
        self.accounts.catalog.fetch.assert_not_called()

    def test_widening_forces_full_reconciliation_and_ignores_event_reconciled_flag(self):
        narrow = {"version": 1, "include_prefixes": [], "exclude_patterns": ["private/**"]}
        first = self.preview(narrow)
        applied = self.apply(1, first)
        generation = applied["generation"]
        self.write("private/new.md", "Newly admitted after widening.\n")
        self.git("add", ".")
        self.git("commit", "-qm", "add private document")
        preview = self.preview(DEFAULT)
        self.assertIsNone(preview["impact"]["addition_count"])
        self.assertEqual(preview["impact"]["addition_status"], "unknown_until_explicit_refresh")
        widened = self.apply(generation, preview)
        self.assertTrue(widened["full_reconciliation_required"])
        generation = widened["generation"]

        expected_revision = self.binding()["indexed_revision"]
        previous_cursor = self.binding()["provider_cursor"]
        fake = Mock(
            side_effect=[
                {
                    "records": [
                        {"external_id": "public.md", "path": "public.md", "revision": "partial", "content": "Public evidence stays available.\n"},
                        {"external_id": "private/new.md", "path": "private/new.md", "revision": "partial", "content": "Newly admitted after widening.\n"},
                    ],
                    "revision": "d" * 40,
                    "delta_token": "must-not-advance",
                    "complete": False,
                    "partial": True,
                    "reconciled": False,
                },
                {
                "records": [
                    {"external_id": "public.md", "path": "public.md", "revision": "r2", "content": "Public evidence stays available.\n"},
                    {"external_id": "private/guide.md", "path": "private/guide.md", "revision": "r2", "content": "Private evidence is excluded.\n"},
                    {"external_id": "private/new.md", "path": "private/new.md", "revision": "r2", "content": "Newly admitted after widening.\n"},
                ],
                "revision": "f" * 40,
                "delta_token": "fresh-cursor",
                "complete": True,
                # A normal full-list GitHub/GitLab response reports this event
                # flag false; it does not mean the list itself was incomplete.
                "reconciled": False,
                },
            ]
        )
        self.accounts.catalog.fetch = fake
        incomplete = self.refresh(generation, replace_missing=False)
        self.assertFalse(incomplete["replace_missing"])
        self.assertTrue(incomplete["full_reconciliation_required"])
        generation = incomplete["generation"]
        binding = self.binding()
        self.assertEqual(binding["indexed_revision"], expected_revision)
        self.assertEqual(binding["provider_cursor"], previous_cursor)
        self.assertTrue(
            json.loads(binding["selection_json"])["_palimpsest_internal"][
                "full_reconciliation_required"
            ]
        )

        refreshed = self.refresh(generation, replace_missing=False)
        self.assertTrue(refreshed["replace_missing"])
        self.assertFalse(refreshed["full_reconciliation_required"])
        self.assertEqual(self.active_paths(), ["private/guide.md", "private/new.md", "public.md"])
        kwargs = fake.call_args.kwargs
        self.assertIsNone(kwargs["indexed_revision"])
        self.assertNotIn("delta_token", fake.call_args.args[2])
        binding = self.binding()
        self.assertEqual(binding["indexed_revision"], "f" * 40)
        self.assertEqual(binding["provider_cursor"], "fresh-cursor")
        selection = json.loads(binding["selection_json"])
        self.assertFalse(selection["_palimpsest_internal"]["full_reconciliation_required"])

    def test_internal_policy_withdrawal_batch_uses_bounded_large_delete_path(self):
        from palimpsest.knowledge_sources import KnowledgeError

        generation = self.initial["generation"]
        items = [
            {"external_id": f"absent-{index}", "deleted": True}
            for index in range(5001)
        ]
        with self.assertRaises(KnowledgeError):
            self.engine._op_source_sync(
                {
                    "source_id": self.source_id,
                    "expected_generation": generation,
                    "items": items,
                    "replace_missing": False,
                },
                OWNER,
            )
        result = self.engine.sync_with_finalizer(
            {
                "source_id": self.source_id,
                "expected_generation": generation,
                "items": items,
                "replace_missing": False,
            },
            OWNER,
            lambda _db, _source, _result: None,
            internal_deletion_limit=20000,
        )
        self.assertEqual(result["generation"], generation + 1)

    def test_real_git_widening_fetches_complete_tree_and_reuses_embeddings(self):
        restricted = {
            "version": 1,
            "include_prefixes": [],
            "exclude_patterns": ["private/**"],
        }
        first_preview = self.preview(restricted)
        first_apply = self.apply(1, first_preview)
        self.assertEqual(self.active_paths(), ["public.md"])

        self.write("private/new.md", "New private evidence admitted after review.\n")
        self.git("add", ".")
        self.git("commit", "-qm", "add a previously excluded file")
        widening_preview = self.preview(DEFAULT)
        widening = self.apply(first_apply["generation"], widening_preview)
        self.assertTrue(widening["full_reconciliation_required"])

        refreshed = self.refresh(widening["generation"], replace_missing=False)
        self.assertTrue(refreshed["replace_missing"])
        self.assertFalse(refreshed["full_reconciliation_required"])
        self.assertEqual(
            self.active_paths(), ["private/guide.md", "private/new.md", "public.md"]
        )
        self.assertEqual(refreshed["embedding_calls"], 1)
        self.assertGreaterEqual(refreshed["reused_vectors"], 2)
        self.assertEqual(self.embedding.calls, 2)

    def test_github_and_gitlab_full_listing_flags_are_not_event_reconciliation_flags(self):
        from unittest.mock import patch

        owner_key = KnowledgeAccounts.owner_key(OWNER)
        for provider in ("github", "gitlab"):
            with self.subTest(provider=provider):
                profile_id = f"{provider}-profile"
                self.accounts.catalog.profiles[profile_id] = ProviderProfile(
                    profile_id=profile_id,
                    provider=provider,
                    owner=owner_key,
                    external_account_id="fixture-repository",
                    credential_ref="vault:fixture",
                )
                self.accounts.catalog.secret_resolver = lambda _ref, _principal: "synthetic-token"
                response = {
                    "files": [],
                    "target_commit": "a" * 40,
                    "complete": True,
                    "reconciled": False,
                }
                client_name = "GitHubClient" if provider == "github" else "GitLabClient"
                with patch(f"palimpsest.knowledge_accounts.{client_name}") as client:
                    client.return_value.repository.return_value = response
                    selection = (
                        {"owner": "fixture", "repo": "repo", "ref": "main"}
                        if provider == "github"
                        else {"project": "fixture/repo", "ref": "main"}
                    )
                    fetched = self.accounts.catalog.fetch(
                        OWNER, profile_id, selection, indexed_revision=None
                    )
                self.assertTrue(fetched["complete"])
                self.assertFalse(fetched["reconciled"])

    def test_complete_merge_only_refresh_withdraws_preexisting_excluded_document(self):
        # Model an already-stored policy on a legacy active source so the test
        # exercises a complete fetch whose caller explicitly requested no global
        # replace-missing pass.
        from palimpsest.source_policy import pack_selection

        binding = self.binding()
        selected, _policy, _pending = __import__(
            "palimpsest.source_policy", fromlist=["unpack_selection"]
        ).unpack_selection(binding["selection_json"])
        restricted = {"version": 1, "include_prefixes": [], "exclude_patterns": ["private/**"]}
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE source_account_bindings SET selection_json=? WHERE source_id=?",
                (pack_selection(selected, restricted, False), self.source_id),
            )
        generation = binding["generation"]
        fake = Mock(
            return_value={
                "records": [
                    {"external_id": "public.md", "path": "public.md", "revision": "same", "content": "Public evidence stays available.\n"}
                ],
                "revision": "e" * 40,
                "complete": True,
                "reconciled": False,
            }
        )
        self.accounts.catalog.fetch = fake
        result = self.refresh(generation, replace_missing=False)
        self.assertFalse(result["replace_missing"])
        self.assertEqual(self.active_paths(), ["public.md"])
        self.assertEqual(result["withdrawn_documents"], 1)
        self.assertEqual(result["policy_withdrawals"], 1)

    def test_incremental_rename_into_excluded_path_withdraws_old_identity(self):
        from palimpsest.source_policy import pack_selection, unpack_selection

        binding = self.binding()
        selection, _policy, _pending = unpack_selection(binding["selection_json"])
        restricted = {
            "version": 1,
            "include_prefixes": [],
            "exclude_patterns": ["private/**"],
        }
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE source_account_bindings SET selection_json=? WHERE source_id=?",
                (pack_selection(selection, restricted, False), self.source_id),
            )
        fake = Mock(
            return_value={
                "records": [
                    {
                        "external_id": "public.md",
                        "path": "private/renamed.md",
                        "revision": "renamed",
                        "content": "This moved outside the selected policy.\n",
                    },
                    {
                        "external_id": "new-private.md",
                        "path": "private/new-unindexed.md",
                        "revision": "new",
                        "content": "Never indexed because it is excluded.\n",
                    },
                ],
                "revision": "b" * 40,
                "complete": False,
                "partial": True,
            }
        )
        self.accounts.catalog.fetch = fake
        result = self.refresh(binding["generation"], replace_missing=False)
        self.assertEqual(self.active_paths(), [])
        self.assertEqual(result["withdrawn_documents"], 2)
        self.assertEqual(result["policy_withdrawals"], 2)
        history = self.service.dispatch(
            "source_refresh_history", {"source_id": self.source_id}, OWNER
        )
        self.assertEqual(history["runs"][0]["state"], "partial")
        self.assertEqual(history["runs"][0]["revision"], "b" * 40)

    def test_changed_only_git_refresh_is_completed_and_retains_unchanged_documents(self):
        self.write("public.md", "Updated public evidence stays available.\n")
        self.git("add", "public.md")
        self.git("commit", "-qm", "update public evidence")
        binding = self.binding()
        result = self.refresh(binding["generation"])

        self.assertFalse(result["replace_missing"])
        self.assertEqual(set(self.active_paths()), {"public.md", "private/guide.md"})
        history = self.service.dispatch(
            "source_refresh_history", {"source_id": self.source_id}, OWNER
        )
        run = history["runs"][0]
        self.assertEqual(run["state"], "completed")
        self.assertEqual(run["metrics"]["coverage"], "incremental")
        self.assertEqual(run["revision"], self.git("rev-parse", "HEAD"))

    def test_refresh_history_never_exposes_delta_cursor_as_revision(self):
        binding = self.binding()
        self.accounts.catalog.fetch = Mock(
            return_value={
                "records": [],
                "complete": False,
                "partial": False,
                "delta_token": "secret-next-page-cursor",
            }
        )
        self.refresh(binding["generation"])
        history = self.service.dispatch(
            "source_refresh_history", {"source_id": self.source_id}, OWNER
        )
        run = history["runs"][0]
        self.assertEqual(run["state"], "completed")
        self.assertEqual(run["metrics"]["coverage"], "incremental")
        self.assertIsNone(run["revision"])
        self.assertNotIn("secret-next-page-cursor", str(history))

    def test_invalid_policy_and_foreign_owner_refuse_without_mutation(self):
        before = self.binding()
        for invalid in (
            {"version": 1, "include_prefixes": ["../secret"], "exclude_patterns": []},
            {"version": 1, "include_prefixes": [], "exclude_patterns": ["/private"]},
            {"version": 2, "include_prefixes": [], "exclude_patterns": []},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ContractError):
                self.preview(invalid)
        with self.assertRaises((ContractError, AccessDenied)):
            self.preview(DEFAULT, principal=READER)
        self.assertEqual(self.binding(), before)

    def test_hex_cloud_revision_is_never_reported_as_a_git_commit(self):
        from palimpsest.knowledge_accounts import _refresh_history_provider_revision

        self.assertIsNone(
            _refresh_history_provider_revision("google_drive", "selected-current")
        )
        self.assertIsNone(
            _refresh_history_provider_revision("onedrive", "delta-cursor")
        )
        self.assertEqual(
            _refresh_history_provider_revision("github", "a" * 40), "a" * 40
        )
        self.accounts.catalog.fetch = Mock(side_effect=AssertionError("no provider fetch"))
        for provider in ("google_drive", "onedrive"):
            for revision in ("c" * 40, "d" * 64):
                with self.subTest(provider=provider, length=len(revision)):
                    with self.store._connection(write=True) as db:
                        db.execute(
                            "UPDATE source_account_bindings SET provider=?,indexed_revision=? WHERE source_id=?",
                            (provider, revision, self.source_id),
                        )
                    preview = self.preview(DEFAULT)
                    self.assertEqual(
                        preview["indexed_revision"],
                        {"value": None, "status": "not_publicly_reported"},
                    )
                    result = self.apply(preview["generation"], preview)
                    self.assertFalse(result["applied"])
                    self.assertEqual(result["indexed_revision"], preview["indexed_revision"])
                    self.assertEqual(self.binding()["indexed_revision"], revision)
        self.accounts.catalog.fetch.assert_not_called()

    def test_source_accounts_exposes_current_effective_policy_only_when_parseable(self):
        listing = self.accounts.dispatch("source_accounts", {}, OWNER)
        binding = next(row for row in listing["bindings"] if row["source_id"] == self.source_id)
        self.assertTrue(binding["capabilities"]["can_update_policy"])
        self.assertEqual(binding["effective_policy"], DEFAULT)
        self.assertIsInstance(binding["indexed_revision"], str)
        self.assertNotIn("selection_json", binding)
        preview = self.preview(DEFAULT)
        self.assertEqual(
            preview["indexed_revision"],
            {"value": binding["indexed_revision"], "status": "verified_commit"},
        )
        same_owner_reader = SimpleNamespace(
            agent="alice", deployment="test", workspace="team", role="agent"
        )
        read_only_listing = self.accounts.dispatch(
            "source_accounts", {}, same_owner_reader
        )
        read_only_binding = next(
            row for row in read_only_listing["bindings"] if row["source_id"] == self.source_id
        )
        self.assertFalse(read_only_binding["capabilities"]["can_update_policy"])

        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE source_account_bindings SET selection_json=? WHERE source_id=?",
                (json.dumps({"_palimpsest_internal": {"indexing_policy": {"version": 99}}}), self.source_id),
            )
        malformed = self.accounts.dispatch("source_accounts", {}, OWNER)
        binding = next(row for row in malformed["bindings"] if row["source_id"] == self.source_id)
        self.assertFalse(binding["capabilities"]["can_update_policy"])
        self.assertIsNone(binding["effective_policy"])

    def test_local_ui_bridge_exposes_preview_as_read_and_apply_as_write(self):
        from adapters.local_ui_workspace import KNOWLEDGE_READS, KNOWLEDGE_WRITES

        self.assertIn("source_policy_preview", KNOWLEDGE_READS)
        self.assertNotIn("source_policy_preview", KNOWLEDGE_WRITES)
        self.assertIn("source_policy_apply", KNOWLEDGE_WRITES)
        self.assertNotIn("source_policy_apply", KNOWLEDGE_READS)

    def test_preview_refusal_on_uninitialized_store_does_not_create_schema_or_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "fresh.sqlite3", namespace="test", workspace="team")
            service = Service(store)
            with self.assertRaises(ContractError):
                service.dispatch(
                    "source_policy_preview",
                    {"source_id": "missing", "proposed_policy": DEFAULT},
                    principal=OWNER,
                )
            with store._connection() as db:
                tables = db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            names = {row[0] for row in tables}
            self.assertNotIn("knowledge_schema", names)
            self.assertNotIn("source_account_bindings", names)
            self.assertEqual(store.audit_list(limit=100), [])
