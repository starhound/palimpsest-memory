"""Real shared-Service event journal: independent clients, scoped current delivery."""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class CollectionStreamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {"PALIMPSEST_ACTIVITY_STREAM": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.path = Path(self.tmp.name) / "memory.db"
        self.store = Store(self.path, namespace="n", workspace="w")
        self.service = Service(self.store, require_principal=True)
        self.service.security.provision(
            "alice", "one", "w", "read-write", token="stream-one"
        )
        self.service.security.provision(
            "bob", "two", "w", "read-write", token="stream-two"
        )
        self.p = self.service.security.authenticate("stream-one")
        self.other = self.service.security.authenticate("stream-two")
        self.row = remember_verified(
            self.store, "Cobalt stream evidence", "fixture", entities=["Cobalt"]
        )

    def manager(self):
        self.assertIsNotNone(
            importlib.util.find_spec("palimpsest.collection_stream"),
            "cross-client stream is not implemented",
        )
        from palimpsest.collection_stream import CollectionStreams

        return CollectionStreams(self.service)

    def test_independent_service_search_reaches_authorized_stream(self):
        manager = self.manager()
        opened = manager.execute(
            {"action": "open", "overview_page": 1}, self.p, "stream-one"
        )
        second = Service(
            Store(self.path, namespace="n", workspace="w"), require_principal=True
        )
        result = second.dispatch("search", {"query": "Cobalt"}, principal=self.other)
        self.assertEqual(len(result["results"]), 1)
        batch = manager.execute(
            {"action": "poll", "subscription_id": opened["subscription_id"]},
            self.p,
            "stream-one",
            wait=0,
        )
        self.assertEqual(batch["kind"], "activity")
        self.assertEqual(batch["activity"]["events"][0]["phase"], "returned_evidence")
        self.assertNotIn("Cobalt", str(batch["activity"]))
        self.assertNotIn("bob", str(batch["activity"]))
        self.assertEqual(
            batch["activity"]["events"][0]["edges"][0]["basis"], "recorded"
        )

    def test_private_evidence_is_not_delivered_to_other_principal(self):
        hidden = remember_verified(
            self.store,
            "Hidden stream secret",
            "fixture",
            visibility="private",
            owner_agent="bob",
            owner_deployment="two",
        )
        m = self.manager()
        opened = m.execute({"action": "open", "overview_page": 1}, self.p, "stream-one")
        self.service.dispatch("search", {"query": "Hidden"}, principal=self.other)
        batch = m.execute(
            {"action": "poll", "subscription_id": opened["subscription_id"]},
            self.p,
            "stream-one",
            wait=0,
        )
        self.assertEqual(batch["activity"]["events"], [])
        self.assertNotIn(hidden["id"], str(batch))

    def test_forget_suppresses_buffered_read_and_refreshes_collection(self):
        m = self.manager()
        opened = m.execute({"action": "open", "overview_page": 1}, self.p, "stream-one")
        self.service.dispatch("search", {"query": "Cobalt"}, principal=self.other)
        self.service.dispatch("forget", {"id": self.row["id"]}, principal=self.p)
        batch = m.execute(
            {"action": "poll", "subscription_id": opened["subscription_id"]},
            self.p,
            "stream-one",
            wait=0,
        )
        self.assertEqual(batch["activity"]["events"], [])
        self.assertEqual(batch["kind"], "snapshot")
        self.assertEqual(batch["graph"]["nodes"], [])
        self.assertEqual(batch["changes"][0]["operation"], "forget")

    def test_lease_scope_revocation_close_and_capacity(self):
        m = self.manager()
        opened = m.execute({"action": "open", "overview_page": 1}, self.p, "stream-one")
        with self.assertRaises(KeyError):
            m.execute(
                {"action": "poll", "subscription_id": opened["subscription_id"]},
                self.other,
                "stream-two",
                wait=0,
            )
        for page in (True, -1, 100001):
            with self.assertRaises(ValueError):
                m.execute(
                    {"action": "open", "overview_page": page}, self.p, "stream-one"
                )
        for _ in range(3):
            m.execute({"action": "open", "overview_page": 1}, self.p, "stream-one")
        with self.assertRaises(ValueError):
            m.execute({"action": "open", "overview_page": 1}, self.p, "stream-one")
        m.execute(
            {"action": "close", "subscription_id": opened["subscription_id"]},
            self.p,
            "stream-one",
        )
        with self.assertRaises(KeyError):
            m.execute(
                {"action": "poll", "subscription_id": opened["subscription_id"]},
                self.p,
                "stream-one",
                wait=0,
            )
        opened = m.execute({"action": "open", "overview_page": 1}, self.p, "stream-one")
        self.service.security.provision(
            "root", "fixture", "w", "admin", token="stream-admin"
        )
        self.service.security.revoke(
            self.p.credential_id,
            actor=self.service.security.authenticate("stream-admin"),
        )
        with self.assertRaises(PermissionError):
            m.execute(
                {"action": "poll", "subscription_id": opened["subscription_id"]},
                self.p,
                "stream-one",
                wait=0,
            )

    def test_actual_process_boundary_and_empty_refresh_has_no_receipts(self):
        import subprocess
        import sys

        m = self.manager()
        opened = m.execute({"action": "open", "overview_page": 1}, self.p, "stream-one")
        empty = m.execute(
            {"action": "poll", "subscription_id": opened["subscription_id"]},
            self.p,
            "stream-one",
            wait=0,
        )
        self.assertEqual(empty["activity"]["events"], [])
        code = "from palimpsest.store import Store;from palimpsest.service import Service;import sys;s=Service(Store(sys.argv[1],namespace='n',workspace='w'),require_principal=True);p=s.security.authenticate('stream-two');assert s.dispatch('search_hybrid',{'query':'Cobalt'},principal=p)['results']"
        subprocess.run(
            [sys.executable, "-c", code, str(self.path)],
            check=True,
            capture_output=True,
            timeout=15,
        )
        batch = m.execute(
            {"action": "poll", "subscription_id": opened["subscription_id"]},
            self.p,
            "stream-one",
            wait=0,
        )
        self.assertEqual(
            batch["activity"]["events"][0]["observed_operation"], "search_hybrid"
        )

    def test_expiry_and_revision_change_remove_buffered_evidence(self):
        m = self.manager()
        opened = m.execute({"action": "open", "overview_page": 1}, self.p, "stream-one")
        self.service.dispatch("search", {"query": "Cobalt"}, principal=self.other)
        self.service.research.set_retention(self.row["id"], "2000-01-01T00:00:00Z")
        batch = m.execute(
            {"action": "poll", "subscription_id": opened["subscription_id"]},
            self.p,
            "stream-one",
            wait=0,
        )
        self.assertEqual(batch["activity"]["events"], [])
        self.assertEqual(batch["graph"]["nodes"], [])

    def test_journal_does_not_retain_content_queries_or_raw_ids_and_refuses_symlink(
        self,
    ):
        from palimpsest.collection_stream import Journal

        self.service.dispatch("search", {"query": "Cobalt"}, principal=self.other)
        journal = Journal(self.store)
        with journal.connect() as db:
            raw = str(db.execute("SELECT payload FROM events").fetchall())
        self.assertNotIn("Cobalt", raw)
        self.assertNotIn(self.row["id"], raw)
        self.assertNotIn("stream-two", raw)
        other = Store(Path(self.tmp.name) / "unsafe.db", namespace="n", workspace="w")
        root = Path(str(other._path) + ".activity")
        root.mkdir(mode=0o700)
        (root / "events.sqlite3").symlink_to(self.path)
        with self.assertRaises(OSError):
            Journal(other)

    def test_nested_transaction_and_replayed_write_do_not_claim_new_commit(self):
        from palimpsest.collection_stream import Journal

        m = self.manager()
        m.execute({"action": "open", "overview_page": 1}, self.p, "stream-one")
        with self.store.transaction():
            self.service.dispatch(
                "remember",
                {"content": "Nested evidence", "source": "fixture"},
                principal=self.p,
            )
        journal = Journal(self.store)
        _, events, _ = journal.tail(0)
        self.assertFalse(any(e.get("operation") == "remember" for e in events))
        args = {
            "content": "Idempotent evidence",
            "source": "fixture",
            "request_id": "stream-idem",
        }
        self.service.dispatch("remember", args, principal=self.p)
        high, _, _ = journal.tail(0)
        self.service.dispatch("remember", args, principal=self.p)
        _, events, _ = journal.tail(high)
        self.assertEqual(events, [])

    def test_health_matches_the_release_package_version(self):
        import tomllib

        package = tomllib.loads(
            (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
        )["project"]["version"]
        self.assertEqual(
            self.service.dispatch("health", {}, principal=self.p)["version"], package
        )

    def test_setgid_volume_inheritance_keeps_owner_only_journal_safe(self):
        from palimpsest.collection_stream import Journal

        parent = Path(self.tmp.name) / "setgid-volume"
        parent.mkdir(mode=0o700)
        parent.chmod(0o2700)
        store = Store(parent / "memory.db", namespace="n", workspace="w")
        journal = Journal(store)
        self.assertEqual(journal.path.parent.stat().st_mode & 0o777, 0o700)
        with journal.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)

    def test_group_or_other_access_and_unexpected_mode_bits_remain_refused(self):
        from palimpsest.collection_stream import Journal

        for mode in (0o750, 0o770, 0o707, 0o4700, 0o1700):
            with self.subTest(mode=oct(mode)):
                store = Store(
                    Path(self.tmp.name) / ("unsafe-mode-" + str(mode) + ".db"),
                    namespace="n",
                    workspace="w",
                )
                root = Path(str(store._path) + ".activity")
                root.mkdir(mode=0o700)
                root.chmod(mode)
                with self.assertRaisesRegex(ValueError, "unsafe activity directory"):
                    Journal(store)

    def test_browser_fixture_retains_only_loader_and_explicit_stream_setting(self):
        from tests import brain_browser_fixture

        self.assertTrue(
            callable(getattr(brain_browser_fixture, "runtime_environment", None)),
            "isolated fixture loses the shared-Python loader prerequisite",
        )
        with patch.dict(
            os.environ,
            {
                "LD_LIBRARY_PATH": "/fixture/runtime/lib",
                "PALIMPSEST_TOKEN": "synthetic-not-for-child",
                "UNRELATED_SECRET": "synthetic-not-for-child",
            },
            clear=True,
        ):
            self.assertEqual(
                brain_browser_fixture.runtime_environment(),
                {
                    "LD_LIBRARY_PATH": "/fixture/runtime/lib",
                    "PALIMPSEST_ACTIVITY_STREAM": "1",
                },
            )
