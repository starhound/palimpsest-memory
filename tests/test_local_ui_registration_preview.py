"""Real authenticated viewer preview; no registration or indexing mutations."""

import http.cookiejar
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from adapters.global_http import serve
from adapters.local_ui import Backend, Viewer


class RegistrationPreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo = root / "repository"
        self.repo.mkdir()
        self.engine = serve(root / "engine.db", "127.0.0.1", 0, "fixture-token")
        self.backend = Backend(
            "http://127.0.0.1:" + str(self.engine.server_port), "fixture-token"
        )
        self.viewer = Viewer(
            0,
            self.backend,
            root / "code",
            admin_backend=self.backend,
            admin_code_file=root / "admin",
            projects={"demo": str(self.repo)},
        )
        for server in (self.engine, self.viewer):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(thread.join, 5)
            self.addCleanup(server.shutdown)
        self.origin = "http://127.0.0.1:" + str(self.viewer.server_port)
        self.client = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )

    def call(self, path, body, headers=None):
        request = urllib.request.Request(
            self.origin + path,
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                "X-Palimpsest-UI": "1",
                **(headers or {}),
            },
        )
        try:
            response = self.client.open(request, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def login(self, admin=True):
        self.assertEqual(self.call("/api/login", {"code": self.viewer.code})[0], 200)
        if admin:
            self.assertEqual(
                self.call("/api/admin-login", {"code": self.viewer.admin_code})[0], 200
            )

    def test_admin_previews_unindexed_allowed_alias_without_registering(self):
        self.login()
        scope = self.backend.read("health", {})
        status, result = self.call("/api/project-preview", {"project": "demo"})
        self.assertEqual(status, 200)
        self.assertEqual(
            result,
            {
                "version": "repository-preview-v1",
                "alias": "demo",
                "readable": True,
                "scope": {
                    "namespace": scope["namespace"],
                    "workspace": scope["workspace"],
                },
                "registration_performed": False,
                "indexing_performed": False,
            },
        )
        self.assertNotIn(str(self.repo), json.dumps(result))
        self.assertEqual(self.call("/api/project", {"project": "demo"})[0], 503)
        self.assertEqual(list(self.repo.iterdir()), [])

    def test_git_head_preview_is_exact_and_does_not_bind_dirty_content(self):
        import subprocess

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(self.repo), *args], text=True,
                stderr=subprocess.DEVNULL).strip()

        git("init", "-q")
        source = self.repo / "app.py"
        source.write_text("def fixture(): return 1\n")
        git("add", "app.py")
        git("-c", "user.email=test@example.com", "-c", "user.name=Test",
            "commit", "-qm", "fixture")
        expected = git("rev-parse", "HEAD")
        source.write_text("def dirty(): return 2\n")
        before = git("status", "--porcelain")
        self.login()
        status, result = self.call("/api/project-preview", {"project": "demo"})
        self.assertEqual(status, 200)
        self.assertEqual(result.get("revision"), expected)
        self.assertEqual(result["revision_binding"], "head-only")
        self.assertFalse(result["dirty_worktree_bound"])
        self.assertFalse(result["registration_performed"])
        self.assertFalse(result["indexing_performed"])
        self.assertEqual(git("status", "--porcelain"), before)
        self.assertNotIn(str(self.repo), json.dumps(result))

    def test_revision_preview_ignores_ambient_git_repository_and_nested_paths(self):
        import os
        import subprocess
        from unittest.mock import patch

        from adapters.local_ui_repository_preview import repository_head

        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / "app.py").write_text("fixture\n")
        for args in (["add", "."], ["-c", "user.email=test@example.com", "-c",
                     "user.name=Test", "commit", "-qm", "fixture"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True)
        expected = subprocess.check_output(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True).strip()
        with patch.dict(os.environ, {"GIT_DIR": "/nonexistent/foreign",
                                    "GIT_WORK_TREE": "/nonexistent/foreign"}):
            self.assertEqual(repository_head(str(self.repo)), expected)
        nested = self.repo / "nested"
        nested.mkdir()
        self.assertIsNone(repository_head(str(nested)))

    def test_revision_child_output_and_deadline_are_bounded_and_reaped(self):
        import os
        import select
        import signal
        import subprocess
        from unittest.mock import patch

        from adapters.local_ui_repository_preview import repository_head

        popen = subprocess.Popen
        read = os.read
        # Shell builtins work with the deliberately minimal Git environment.
        # Fixture startup has its own bounded readiness handshake; it does NOT
        # reset or extend repository_head's production monotonic deadline.
        for program, timeout, expected_bytes in (
                ('exec /bin/sleep 30', 0.5, 0),
                ("printf '%0129d' 0; exec /bin/sleep 30", 5.0, 129)):
            children = []
            observed = []
            reached = Path(self.tmp.name) / "child-reached"
            reached.unlink(missing_ok=True)

            def spawn(*args, program=program, children=children, reached=reached, **kwargs):
                self.assertNotIn("LD_LIBRARY_PATH", kwargs["env"])
                self.assertEqual(args[0][0], "git")
                ready_read, ready_write = os.pipe()
                child = None
                try:
                    child = popen(
                        ["/bin/sh", "-c",
                         ': > "$1"; printf R > /dev/fd/"$2"; ' + program,
                         "fixture", str(reached), str(ready_write)],
                        pass_fds=(ready_write,), **kwargs,
                    )
                    children.append(child)
                    self.assertTrue(
                        select.select([ready_read], [], [], 5.0)[0],
                        "fixture child did not become ready",
                    )
                    self.assertEqual(read(ready_read, 1), b"R")
                    return child
                except BaseException:
                    if child is not None:
                        try:
                            os.killpg(child.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        child.wait()
                        child.stdout.close()
                    raise
                finally:
                    os.close(ready_read)
                    os.close(ready_write)

            def observe_read(fd, size):
                chunk = read(fd, size)
                if children and fd == children[0].stdout.fileno():
                    self.assertLessEqual(size, 129)
                    observed.append(len(chunk))
                return chunk

            with self.subTest(program=program), patch(
                    "adapters.local_ui_repository_preview.subprocess.Popen", side_effect=spawn), patch(
                    "palimpsest.repository_observation.os.read", side_effect=observe_read):
                with self.assertRaises(ValueError):
                    repository_head(str(self.repo), timeout=timeout)
                self.assertTrue(reached.exists(), "child must reach the intended fault")
                # An oversize case must exercise the read cap, not just timeout.
                self.assertEqual(sum(observed), expected_bytes)
                self.assertEqual(len(children), 1)
                self.assertEqual(children[0].poll(), -signal.SIGKILL)
                self.assertTrue(children[0].stdout.closed)

    def test_revision_failure_is_fixed_at_authenticated_http_boundary(self):
        from unittest.mock import patch

        self.login()
        with patch("adapters.local_ui.repository_head",
                   side_effect=ValueError("SENSITIVE_REPOSITORY_CONTENT")):
            status, result = self.call("/api/project-preview", {"project": "demo"})
        self.assertEqual(status, 503)
        self.assertEqual(result, {"error": "project preview unavailable; no registration performed"})

    def test_anonymous_readonly_csrf_and_arbitrary_paths_are_refused(self):
        self.assertEqual(self.call("/api/project-preview", {"project": "demo"})[0], 401)
        self.login(admin=False)
        self.assertEqual(self.call("/api/project-preview", {"project": "demo"})[0], 403)
        self.assertEqual(
            self.call("/api/admin-login", {"code": self.viewer.admin_code})[0], 200
        )
        self.assertEqual(
            self.call(
                "/api/project-preview", {"project": "demo"}, {"X-Palimpsest-UI": ""}
            )[0],
            403,
        )
        for body in (
            {"path": str(self.repo)},
            {"project": str(self.repo)},
            {"project": "../demo"},
            {"project": "demo", "workspace": "foreign"},
        ):
            with self.subTest(body=body):
                self.assertEqual(self.call("/api/project-preview", body)[0], 400)
        self.assertEqual(self.call("/api/logout", {})[0], 200)
        self.assertEqual(self.call("/api/project-preview", {"project": "demo"})[0], 401)

    def test_replaced_directory_and_symlink_are_unavailable(self):
        self.login()
        self.assertEqual(self.call("/api/project-preview", {"project": "demo"})[0], 200)
        moved = self.repo.with_name("moved")
        self.repo.rename(moved)
        self.repo.symlink_to(moved, target_is_directory=True)
        status, result = self.call("/api/project-preview", {"project": "demo"})
        self.assertEqual(status, 503)
        self.assertNotIn(str(moved), json.dumps(result))
        self.repo.unlink()
        self.repo.mkdir()
        self.assertEqual(self.call("/api/project-preview", {"project": "demo"})[0], 503)

    def test_backend_failure_is_fixed_and_late_path_change_is_refused(self):
        from unittest.mock import patch

        self.login()
        with patch.object(
            self.backend, "read", side_effect=RuntimeError("SENSITIVE_PROVIDER_TOKEN")
        ) as failure:
            status, result = self.call("/api/project-preview", {"project": "demo"})
        failure.assert_called_once_with("health", {})
        self.assertEqual(status, 503)
        self.assertNotIn("SENSITIVE", json.dumps(result))
        original = self.backend.read

        def replace(operation, args):
            result = original(operation, args)
            self.repo.rename(self.repo.with_name("moved"))
            self.repo.mkdir()
            return result

        with patch.object(self.backend, "read", side_effect=replace):
            self.assertEqual(
                self.call("/api/project-preview", {"project": "demo"})[0], 503
            )

    def test_alias_collision_and_literal_traversal_are_refused(self):
        from adapters.local_ui import project_aliases
        from adapters.local_ui_repository_preview import directory_identity

        with self.assertRaises(ValueError):
            project_aliases(["demo=" + str(self.repo)] * 2)
        with self.assertRaises(ValueError):
            directory_identity(str(self.repo) + "/../repository")

    def test_expired_admin_during_backend_read_cannot_receive_preview(self):
        from unittest.mock import patch

        self.login()
        original = self.backend.read

        def revoke(operation, args):
            result = original(operation, args)
            with self.viewer.lock:
                self.viewer.admin_sessions.clear()
            return result

        with patch.object(self.backend, "read", side_effect=revoke):
            self.assertEqual(
                self.call("/api/project-preview", {"project": "demo"})[0], 403
            )

    def test_startup_symlink_stays_unavailable_after_target_is_restored(self):
        moved = self.repo.with_name("target")
        self.repo.rename(moved)
        self.repo.symlink_to(moved, target_is_directory=True)
        fresh = Viewer(
            0,
            self.backend,
            Path(self.tmp.name) / "fresh-code",
            admin_backend=self.backend,
            admin_code_file=Path(self.tmp.name) / "fresh-admin",
            projects={"demo": str(self.repo)},
        )
        thread = threading.Thread(target=fresh.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(fresh.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(fresh.shutdown)
        self.viewer = fresh
        self.origin = "http://127.0.0.1:" + str(fresh.server_port)
        self.repo.unlink()
        moved.rename(self.repo)
        self.login()
        self.assertEqual(self.call("/api/project-preview", {"project": "demo"})[0], 503)
