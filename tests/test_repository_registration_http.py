"""Authenticated metadata registration remains separate from source ingestion."""

import json
import subprocess
import unittest
from unittest.mock import patch

from tests import test_local_ui_registration_preview as preview


class RegistrationHTTPTests(unittest.TestCase):
    call = preview.RegistrationPreviewTests.call
    login = preview.RegistrationPreviewTests.login

    # Reuse only fixtures; do not import or inherit another concrete test class.
    def setUp(self):
        preview.RegistrationPreviewTests.setUp(self)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / "app.py").write_text("def fixture(): return 1\n")
        for args in (
            ["add", "."],
            [
                "-c",
                "user.email=test@example.com",
                "-c",
                "user.name=Test",
                "commit",
                "-qm",
                "fixture",
            ],
        ):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True)
        self.revision = subprocess.check_output(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True
        ).strip()

    def registration(self, **changes):
        return {
            "project": "demo",
            "expected_revision": self.revision,
            "confirmed": True,
            "request_id": "registration-fixture-0001",
            **changes,
        }

    def test_register_replay_audit_without_ingestion_through_authenticated_proxy(self):
        self.login()
        status, observed = self.call("/api/project-preview", {"project": "demo"})
        self.assertEqual(status, 200)
        self.assertEqual(observed["revision"], self.revision)
        status, registered = self.call("/api/project-register", self.registration())
        self.assertEqual(status, 200, registered)
        self.assertEqual(registered["state"], "registered_not_indexed")
        self.assertEqual(registered["revision"], self.revision)
        self.assertFalse(registered["indexing_performed"])
        self.assertFalse(registered["dirty_worktree_bound"])
        self.assertNotIn(str(self.repo), json.dumps(registered))
        self.assertEqual(
            self.call("/api/project-register", self.registration()), (200, registered)
        )
        audit = self.backend._call(
            "audit_list", {"operation": "code_repository_register"}
        )
        self.assertEqual(len(audit["results"]), 1)
        self.assertEqual(audit["results"][0]["resource"], registered["id"])
        self.assertNotIn(str(self.repo), json.dumps(audit))
        self.assertEqual(self.call("/api/project", {"project": "demo"})[0], 503)

    def test_authentication_separate_admin_csrf_and_browser_paths_are_refused(self):
        self.assertEqual(
            self.call("/api/project-register", self.registration())[0], 401
        )
        self.login(admin=False)
        self.assertEqual(
            self.call("/api/project-register", self.registration())[0], 403
        )
        self.assertEqual(
            self.call("/api/admin-login", {"code": self.viewer.admin_code})[0], 200
        )
        self.assertEqual(
            self.call(
                "/api/project-register", self.registration(), {"X-Palimpsest-UI": ""}
            )[0],
            403,
        )
        for changes in (
            {"project": str(self.repo)},
            {"project": "../demo"},
            {"path": str(self.repo)},
            {"workspace": "foreign"},
            {"confirmed": False},
            {"request_id": None},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(
                    self.call("/api/project-register", self.registration(**changes))[0],
                    400,
                )

    def test_head_change_refuses_then_explicit_new_preview_succeeds(self):
        self.login()
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "--allow-empty",
                "-qm",
                "changed",
            ],
            check=True,
        )
        self.assertEqual(
            self.call("/api/project-register", self.registration())[0], 409
        )
        status, observed = self.call("/api/project-preview", {"project": "demo"})
        self.assertEqual(status, 200)
        self.assertNotEqual(observed["revision"], self.revision)
        status, registered = self.call(
            "/api/project-register",
            self.registration(expected_revision=observed["revision"]),
        )
        self.assertEqual(status, 200)
        self.assertEqual(registered["revision"], observed["revision"])

    def test_startup_path_substitution_refuses_before_registration_transport(self):
        self.login()
        self.repo.rename(self.repo.with_name("moved"))
        self.repo.mkdir()
        with patch.object(self.backend, "register_repository") as call:
            self.assertEqual(
                self.call("/api/project-register", self.registration())[0], 503
            )
        call.assert_not_called()

    def test_unknown_backend_outcome_is_not_retried_or_exposed(self):
        self.login()
        with patch.object(
            self.backend,
            "register_repository",
            side_effect=RuntimeError("SENSITIVE_BACKEND_VALUE"),
        ) as call:
            status, result = self.call("/api/project-register", self.registration())
        self.assertEqual(status, 503)
        self.assertEqual(call.call_count, 1)
        self.assertNotIn("SENSITIVE", json.dumps(result))
        self.assertIn("outcome unknown; do not retry automatically", result["error"])

    def test_expired_separate_admin_cannot_receive_registration_result(self):
        self.login()
        original = self.backend.register_repository

        def expire(args):
            result = original(args)
            with self.viewer.lock:
                self.viewer.admin_sessions.clear()
            return result

        with patch.object(
            self.backend, "register_repository", side_effect=expire
        ) as call:
            self.assertEqual(
                self.call("/api/project-register", self.registration())[0], 403
            )
        self.assertEqual(call.call_count, 1)
        audit = self.backend._call(
            "audit_list", {"operation": "code_repository_register"}
        )
        self.assertEqual(len(audit["results"]), 1)  # committed, not a retry invitation

    def test_engine_http_audit_failures_are_fixed_classified_and_atomic(self):
        import urllib.error
        import urllib.request

        from palimpsest.store import Store

        original = Store.audit_event
        for error_type, expected_status in ((ValueError, 400), (PermissionError, 403)):

            def fail(store, *args, error_type=error_type, **kwargs):
                original(store, *args, **kwargs)
                raise error_type("SENSITIVE_AUDIT_VALUE")

            args = {
                "alias": "demo",
                "path": str(self.repo),
                "expected_revision": self.revision,
                "confirmed": True,
                "request_id": "registration-fixture-0001",
            }
            request = urllib.request.Request(
                self.backend.endpoint + "/v1/dispatch",
                data=json.dumps(
                    {"operation": "code_repository_register", "args": args}
                ).encode(),
                headers={
                    "Authorization": "Bearer fixture-token",
                    "Content-Type": "application/json",
                },
            )
            with self.subTest(error_type=error_type):
                with patch.object(
                    Store, "audit_event", autospec=True, side_effect=fail
                ) as audit:
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        urllib.request.urlopen(request, timeout=5)
                    with caught.exception as response:
                        self.assertEqual(response.status, expected_status)
                        error = json.load(response)
                self.assertEqual(audit.call_count, 1)
                self.assertNotIn("SENSITIVE", json.dumps(error))
                self.assertEqual(
                    self.backend._call(
                        "audit_list", {"operation": "code_repository_register"}
                    )["results"],
                    [],
                )

    def test_engine_http_observation_permission_failure_is_fixed(self):
        import urllib.error
        import urllib.request

        args = {
            "alias": "demo",
            "path": str(self.repo),
            "expected_revision": self.revision,
            "confirmed": True,
            "request_id": "registration-fixture-0001",
        }
        request = urllib.request.Request(
            self.backend.endpoint + "/v1/dispatch",
            data=json.dumps(
                {"operation": "code_repository_register", "args": args}
            ).encode(),
            headers={
                "Authorization": "Bearer fixture-token",
                "Content-Type": "application/json",
            },
        )
        with patch(
            "palimpsest.repository_registration.directory_identity",
            side_effect=PermissionError("SENSITIVE_PATH_VALUE"),
        ):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request, timeout=5)
            with caught.exception as response:
                self.assertEqual(response.status, 403)
                self.assertNotIn("SENSITIVE", json.dumps(json.load(response)))
