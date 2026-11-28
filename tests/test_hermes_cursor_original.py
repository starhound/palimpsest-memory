"""Original cursor parameters stay in the bounded native client, not SQLite."""

import json
import unittest

from tests import test_hermes_bsc_sequence as sequence
from tests.retention_fixtures import remember_verified


class HermesCursorOriginalTests(unittest.TestCase):
    def setUp(self):
        self.fixture = sequence.HermesSequenceTransportTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.provider = self.fixture.provider("cursor-original-A")
        self.assertTrue(self.provider._ready)
        listed = self.provider._rpc("tools/list", {}, retry=False)
        self.assertIn("memory_search_page", {t["name"] for t in listed["tools"]})
        self.rows = [
            remember_verified(
                self.fixture.store,
                "Cedar backup phase " + str(i),
                "PRIVATE_SOURCE_SENTINEL",
                t_valid="2000-01-01T00:00:00Z",
            )
            for i in range(5)
        ]
        self.args = {
            "query": "Cedar backup",
            "limit": 2,
            "as_of": "2020-01-01T00:00:00+00:00",
            "prefetch": True,
            "resolve": False,
        }

    def call(self, args, provider=None):
        return json.loads(
            (provider or self.provider).handle_tool_call("memory_search_page", args)
        )

    def test_changed_query_recovers_exact_original_filters_without_retry(self):
        first = self.call(self.args)
        self.assertEqual(len(first["results"]), 2)
        changed = {
            "query": "Different literal request",
            "limit": 1,
            "as_of": None,
            "prefetch": False,
            "resolve": True,
            "cursor": first["next_cursor"],
        }
        import time

        start = time.monotonic()
        before = self.provider._id
        refused = self.call(changed)
        elapsed_ms = (time.monotonic() - start) * 1000
        self.assertEqual(self.provider._id - before, 1)
        restart = refused["error"]["restart"]
        self.assertEqual(
            restart["args"],
            self.args,
            "native client lost the original snapshot parameters",
        )
        self.assertEqual(
            restart["parameters_source"], "client_retained_original_request"
        )
        self.assertTrue(restart["snapshot_parameters_recovered"])
        self.assertTrue(restart["discard_previous_results"])
        self.assertFalse(restart["continuation"])
        self.assertFalse(restart["automatic_retry"])
        self.assertNotIn("results", refused)
        with self.fixture.store._connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM search_page_snapshots").fetchone()[0],
                1,
            )
            self.assertNotIn(
                self.args["query"],
                str(list(db.execute("SELECT * FROM search_page_snapshots"))),
            )
        encoded = json.dumps(restart)
        for forbidden in (
            first["next_cursor"],
            "PRIVATE_SOURCE_SENTINEL",
            "fixture-reader",
            self.rows[0]["id"],
        ):
            self.assertNotIn(forbidden, encoded)
        fresh = self.call(restart["args"])
        self.assertEqual(fresh["snapshot_transition"], "new_snapshot")
        self.assertEqual(fresh["snapshot_result_count"], 5)
        print(
            "CURSOR_ORIGINAL_OBSERVATION "
            + json.dumps(
                {
                    "version": "hermes-original-cursor-v1",
                    "samples": 1,
                    "loopback_refusal_ms": round(elapsed_ms, 3),
                    "guidance_utf8_bytes": len(
                        json.dumps(
                            restart, sort_keys=True, separators=(",", ":")
                        ).encode()
                    ),
                    "automatic_retry": False,
                    "model_task_gain_measured": False,
                },
                sort_keys=True,
            )
        )

    def test_retention_expires_without_extending_on_successful_continuation(self):
        import time
        from types import SimpleNamespace
        from unittest.mock import patch

        first = self.call({**self.args, "limit": 1})
        now = time.monotonic()
        with patch.object(
            self.fixture.module, "time", SimpleNamespace(monotonic=lambda: now + 200)
        ):
            second = self.call(
                {**self.args, "limit": 1, "cursor": first["next_cursor"]}
            )
        self.assertEqual(second["snapshot_transition"], "continuation")
        changed = {"query": "Changed request", "cursor": second["next_cursor"]}
        with patch.object(
            self.fixture.module, "time", SimpleNamespace(monotonic=lambda: now + 301)
        ):
            restart = self.call(changed)["error"]["restart"]
        self.assertEqual(restart["parameters_source"], "current_validated_request")
        self.assertEqual(restart["args"]["query"], "Changed request")
        self.assertEqual(
            self.provider._page_recovery, {}, "expired original query retained"
        )

    def test_original_parameters_do_not_cross_provider_identity_changes(self):
        import os
        from unittest.mock import patch

        # Five distinct original requests, not a test of default server quota.
        self.fixture.stack.enter_context(
            patch.dict(os.environ, {"PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT": "16"})
        )
        for field, value in (
            ("namespace", "other"),
            ("workspace", "other"),
            ("agent_identity", "other"),
            ("_session_id", "other-session"),
            ("read_only", False),
        ):
            with self.subTest(field=field):
                first = self.call(self.args)
                old = getattr(self.provider, field)
                try:
                    setattr(self.provider, field, value)
                    restart = self.call(
                        {"query": "Changed request", "cursor": first["next_cursor"]}
                    )["error"]["restart"]
                    self.assertEqual(
                        restart["parameters_source"], "current_validated_request"
                    )
                    self.assertEqual(self.provider._page_recovery, {})
                finally:
                    setattr(self.provider, field, old)

    def test_shutdown_reinitialize_and_auth_failure_retire_original_queries(self):
        for boundary in ("shutdown", "reinitialize", "wrong_token"):
            with self.subTest(boundary=boundary):
                first = self.call(self.args)
                self.assertTrue(self.provider._page_recovery)
                try:
                    if boundary == "shutdown":
                        self.provider.shutdown()
                    elif boundary == "reinitialize":
                        self.provider.initialize(
                            "cursor-original-A",
                            hermes_home=self.fixture.tmp,
                            agent_identity="reader",
                        )
                    else:
                        self.provider._bearer_token = "wrong-token"
                        refused = self.call(
                            {"query": "Changed request", "cursor": first["next_cursor"]}
                        )
                        self.assertIn("error", refused)
                        self.assertNotIn(self.args["query"], json.dumps(refused))
                    self.assertEqual(
                        self.provider._page_recovery,
                        {},
                        "lifecycle retained original queries",
                    )
                finally:
                    self.provider._bearer_token = "fixture-reader"
                    self.provider.initialize(
                        "cursor-original-A",
                        hermes_home=self.fixture.tmp,
                        agent_identity="reader",
                    )

    def test_cache_entry_and_serialized_byte_caps_evict_without_changing_search(self):
        # Client cache bounds must remain exercised independently of the server's
        # non-evicting quota. Expire only disposable server snapshots between
        # materializations; leave the provider's original-query cache untouched.
        def fresh(args):
            with self.fixture.store.transaction() as db:
                db.execute("UPDATE search_page_snapshots SET expires=0")
            return self.call(args)

        # Establish the optional snapshot table through the actual public path.
        oldest = self.call(self.args)
        for _ in range(17):
            self.assertEqual(len(fresh(self.args)["results"]), 2)
        self.assertLessEqual(len(self.provider._page_recovery), 16)
        changed = {"query": "Changed request", "cursor": oldest["next_cursor"]}
        self.assertEqual(
            self.call(changed)["error"]["restart"]["parameters_source"],
            "current_validated_request",
        )
        large = {**self.args, "as_of": "2020-01-01T00:00:00." + "0" * 7000 + "Z"}
        for _ in range(12):
            self.assertEqual(len(fresh(large)["results"]), 2)
        self.assertLessEqual(
            len(
                json.dumps(
                    self.provider._page_recovery, sort_keys=True, separators=(",", ":")
                ).encode()
            ),
            65536,
        )
        huge = {**self.args, "as_of": "2020-01-01T00:00:00." + "0" * 40000 + "Z"}
        first = fresh(huge)
        self.assertEqual(len(first["results"]), 2)
        refused = self.call(
            {"query": "Changed request", "cursor": first["next_cursor"]}
        )
        self.assertEqual(
            refused["error"]["restart"]["parameters_source"],
            "current_validated_request",
        )

    def test_oversized_changed_request_still_offers_original_restart_action(self):
        first = self.call(self.args)
        changed = {
            "query": "Changed request",
            "as_of": "2020-01-01T00:00:00." + "0" * 70000 + "Z",
            "cursor": first["next_cursor"],
        }
        restart = self.call(changed)["error"]["restart"]
        self.assertEqual(restart["args"], self.args)
        self.assertEqual(restart["action"], "restart_search")

    def test_mutation_expiry_tampering_and_revocation_preserve_refusal(self):
        from unittest.mock import patch

        from palimpsest import search_pagination

        first = self.call(self.args)
        changed = {"query": "Changed request", "cursor": first["next_cursor"]}
        self.fixture.store.forget(self.rows[0]["id"], principal=self.fixture.actor)
        restart = self.call(changed)["error"]["restart"]
        self.assertEqual(restart["args"], self.args)
        fresh = self.call(restart["args"])
        self.assertEqual(fresh["snapshot_result_count"], 4)
        self.assertNotIn(self.rows[0]["id"], {r["id"] for r in fresh["results"]})
        with patch.object(
            search_pagination.time,
            "time",
            return_value=fresh["snapshot_expires_at"] + 1,
        ):
            expired = self.call({**changed, "cursor": fresh["next_cursor"]})
        self.assertEqual(expired["error"]["restart"]["args"], self.args)
        tampered = self.call({**changed, "cursor": fresh["next_cursor"] + "x"})
        self.assertEqual(
            tampered["error"]["restart"]["parameters_source"],
            "current_validated_request",
        )
        credential = self.fixture.service.security.authenticate("fixture-reader")
        self.fixture.service.security.provision(
            "admin", "synthetic", "pilot", "admin", token="fixture-admin"
        )
        admin = self.fixture.service.security.authenticate("fixture-admin")
        self.fixture.service.security.revoke(credential.credential_id, actor=admin)
        refused = self.call(changed)
        self.assertIn("error", refused)
        self.assertNotIn(self.args["query"], json.dumps(refused))
        self.assertEqual(self.provider._page_recovery, {})

    def test_defaults_are_copied_and_fresh_provider_does_not_recover_other_session(
        self,
    ):
        args = {"query": "Cedar backup", "limit": 1}
        first = self.call(args)
        args["query"] = "Modified caller dictionary"
        changed = {"query": "Changed request", "cursor": first["next_cursor"]}
        restart = self.call(changed)["error"]["restart"]
        expected = {
            "query": "Cedar backup",
            "limit": 1,
            "as_of": None,
            "prefetch": False,
            "resolve": True,
        }
        self.assertEqual(restart["args"], expected)
        restart["args"]["query"] = "Modified returned dictionary"
        self.assertEqual(self.call(changed)["error"]["restart"]["args"], expected)
        other = self.fixture.provider("cursor-original-B")
        self.assertEqual(
            self.call(changed, other)["error"]["restart"]["parameters_source"],
            "current_validated_request",
        )
        refused = self.call({**changed, "workspace": "other"})
        self.assertNotIn("Cedar backup", json.dumps(refused))

    def test_credential_and_endpoint_changes_cannot_recover_original_query(self):
        first = self.call(self.args)
        self.fixture.service.security.provision(
            "other", "synthetic", "pilot", "agent", token="fixture-other"
        )
        self.provider._bearer_token = "fixture-other"
        changed = {"query": "Changed request", "cursor": first["next_cursor"]}
        self.assertEqual(
            self.call(changed)["error"]["restart"]["parameters_source"],
            "current_validated_request",
        )
        self.provider._bearer_token = "fixture-reader"
        first = self.call(self.args)
        # Endpoint identity is also bound when the same service accepts a query URL.
        self.provider.base += "?reader=changed"
        result = self.call({**changed, "cursor": first["next_cursor"]})
        self.assertIsInstance(result.get("error"), dict)
        self.assertEqual(
            result["error"]["restart"]["parameters_source"], "current_validated_request"
        )


if __name__ == "__main__":
    unittest.main()
