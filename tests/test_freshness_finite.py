"""Finite freshness thresholds must be admitted before a policy can run."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.freshness import FreshnessPolicy
from palimpsest.service import Service
from palimpsest.store import Store


class FiniteFreshnessTests(unittest.TestCase):
    def test_nonfinite_and_float_overflow_thresholds_are_refused(self):
        values = (float("nan"), float("inf"), -float("inf"), 10**1000)
        for field in ("review_after_days", "suppress_after_days"):
            for value in values:
                with self.subTest(field=field, value=str(value)[:30]):
                    config = {"version": "invalid-v1", "rules": [{field: value}]}
                    with self.assertRaisesRegex(ValueError, "non-negative number"):
                        FreshnessPolicy(config)

    def test_service_startup_refuses_invalid_environment_before_database_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            for field in ("review_after_days", "suppress_after_days"):
                for index, literal in enumerate(
                    ("NaN", "Infinity", "-Infinity", "1e10000", str(10**1000))
                ):
                    path = Path(directory) / (field + "-" + str(index) + ".sqlite3")
                    with self.subTest(field=field, literal=literal[:30]):
                        raw = (
                            '{"version":"invalid-v1","rules":[{"'
                            + field
                            + '":'
                            + literal
                            + "}]}"
                        )
                        with patch.dict(
                            os.environ, {"PALIMPSEST_FRESHNESS_POLICY": raw}, clear=True
                        ):
                            with self.assertRaisesRegex(
                                ValueError, "non-negative number"
                            ):
                                Service(Store(path))
                        self.assertFalse(path.exists())

    def test_invalid_restart_leaves_existing_database_and_policy_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "existing.sqlite3"
            valid = {"version": "accepted-v1", "rules": [{"review_after_days": 0.5}]}
            with patch.dict(os.environ, {}, clear=True):
                original = Service(Store(path, freshness_policy=valid))
            before = path.read_bytes()
            for field in ("review_after_days", "suppress_after_days"):
                for value in (float("nan"), float("inf"), -float("inf"), 10**1000):
                    with self.subTest(field=field, value=str(value)[:30]):
                        raw = json.dumps(
                            {"version": "invalid-v1", "rules": [{field: value}]}
                        )
                        with patch.dict(
                            os.environ, {"PALIMPSEST_FRESHNESS_POLICY": raw}, clear=True
                        ):
                            with self.assertRaisesRegex(
                                ValueError, "non-negative number"
                            ):
                                Service(Store(path))
                        self.assertEqual(path.read_bytes(), before)
                        self.assertEqual(
                            original.store.freshness_policy.version, "accepted-v1"
                        )

    def test_finite_zero_fractional_thresholds_and_specificity_remain_usable(self):
        policy = FreshnessPolicy(
            {
                "version": "finite-v1",
                "rules": [
                    {"review_after_days": 0, "suppress_after_days": 0.5},
                    {
                        "category": "project",
                        "review_after_days": 0.25,
                        "suppress_after_days": 1,
                    },
                    {
                        "category": "project",
                        "source_type": "user",
                        "review_after_days": 0.75,
                    },
                ],
            }
        )
        record = {
            "created_at": "2026-01-01T00:00:00Z",
            "category": "other",
            "source": "note:1",
        }
        self.assertEqual(
            policy.assess(record, "2026-01-01T00:00:00Z")["freshness_status"], "review"
        )
        self.assertEqual(
            policy.assess(record, "2026-01-01T12:00:00Z")["freshness_status"],
            "suppressed",
        )
        record["category"] = "project"
        self.assertEqual(
            policy.assess(record, "2026-01-01T12:00:00Z")["freshness_status"], "review"
        )
        record["source"] = "user:1"
        self.assertEqual(
            policy.assess(record, "2026-01-01T12:00:00Z")["freshness_status"], "current"
        )
        self.assertEqual(
            policy.assess(record, "2026-01-01T18:00:00Z")["freshness_status"], "review"
        )

    def test_cli_startup_refuses_overflow_configuration_without_creating_database(self):
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "absent.sqlite3"
            env = dict(
                PATH=os.defpath,
                PYTHONPATH=".",
                PALIMPSEST_FRESHNESS_POLICY='{"version":"overflow-v1","rules":[{"review_after_days":1e10000}]}',
            )
            # Hosted setup-python interpreters need their shared-library path.
            # Keep only this runtime prerequisite, not ambient service credentials.
            if "LD_LIBRARY_PATH" in os.environ:
                env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
            result = subprocess.run(
                [sys.executable, "-m", "palimpsest.cli", "--db", str(path), "health"],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("finite non-negative number", result.stderr)
            self.assertFalse(path.exists())
            env["PALIMPSEST_FRESHNESS_POLICY"] = json.dumps(
                {
                    "version": "finite-cli-v1",
                    "rules": [{"review_after_days": 0, "suppress_after_days": 0.5}],
                }
            )
            result = subprocess.run(
                [sys.executable, "-m", "palimpsest.cli", "--db", str(path), "health"],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            health = json.loads(result.stdout)
            self.assertEqual(health["status"], "ok")
            self.assertTrue(path.is_file())

    def test_cli_preserves_loader_path_without_inheriting_credentials(self):
        import subprocess
        import sysconfig

        run = subprocess.run
        library_path = os.environ.get(
            "LD_LIBRARY_PATH", sysconfig.get_config_var("LIBDIR")
        )
        observed = []

        def checked_run(*args, **kwargs):
            environment = kwargs["env"]
            self.assertEqual(environment.get("LD_LIBRARY_PATH"), library_path)
            self.assertNotIn("PALIMPSEST_TOKEN", environment)
            observed.append(environment.copy())
            return run(*args, **kwargs)

        with (
            patch.dict(
                os.environ,
                {
                    "LD_LIBRARY_PATH": library_path,
                    "PALIMPSEST_TOKEN": "synthetic-must-not-reach-cli",
                },
            ),
            patch.object(subprocess, "run", side_effect=checked_run),
        ):
            self.test_cli_startup_refuses_overflow_configuration_without_creating_database()
        self.assertEqual(len(observed), 2)

    def test_authenticated_http_settings_cannot_activate_freshness_policy(self):
        import threading
        import urllib.error
        import urllib.request
        from contextlib import closing
        from adapters.http_admission import BoundedHTTPServer as ThreadingHTTPServer

        from adapters.global_http import APIHandler

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {}, clear=True),
        ):
            store = Store(
                Path(directory) / "settings.sqlite3",
                namespace="fixture",
                workspace="fixture",
            )
            service = Service(store, require_principal=True)
            service.security.provision(
                "fixture-admin",
                "fixture",
                "fixture",
                "admin",
                token="synthetic-freshness-admin",
            )
            policy = store.freshness_policy
            handler = type(
                "FixtureAPI",
                (APIHandler,),
                {"service": service, "security": service.security},
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                principal = service.security.authenticate("synthetic-freshness-admin")
                before = service.dispatch(
                    "engine_settings_read", {}, principal=principal
                )
                with store._connection() as db:
                    snapshot = tuple(db.iterdump())
                for value in (
                    float("nan"),
                    float("inf"),
                    -float("inf"),
                    10**1000,
                    0,
                    0.5,
                ):
                    with self.subTest(value=str(value)[:30]):
                        request = urllib.request.Request(
                            "http://127.0.0.1:"
                            + str(server.server_port)
                            + "/v1/dispatch",
                            data=json.dumps(
                                {
                                    "operation": "engine_settings_update",
                                    "args": {
                                        "expected_version": before["version"],
                                        "changes": {
                                            "freshness_policy": {
                                                "version": "forbidden-v1",
                                                "rules": [{"review_after_days": value}],
                                            }
                                        },
                                    },
                                }
                            ).encode(),
                            headers={
                                "Content-Type": "application/json",
                                "Authorization": "Bearer synthetic-freshness-admin",
                            },
                        )
                        with self.assertRaises(urllib.error.HTTPError) as caught:
                            urllib.request.urlopen(request, timeout=10)
                        with closing(caught.exception):
                            self.assertEqual(caught.exception.code, 400)
                        self.assertIs(store.freshness_policy, policy)
                        self.assertEqual(
                            service.dispatch(
                                "engine_settings_read", {}, principal=principal
                            )["version"],
                            before["version"],
                        )
                        with store._connection() as db:
                            self.assertEqual(tuple(db.iterdump()), snapshot)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)
                self.assertFalse(thread.is_alive())
