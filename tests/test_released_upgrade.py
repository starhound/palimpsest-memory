"""Opt-in, offline tests of immutable release wheels, not rebuilt source archives."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

PINS = {
    "0.20.0": "f45ffd131c16c81f387a7bd54f3c8d9f101ebb6eab12e0efd2449907f3507a61",
    "0.20.1": "e896c1c267f233270e361f2b94742b881378a802b7eafacf8fd4f6d4d04babf5",
    "0.21.0": "554c444b9460d7df83c22891debec292004443916a49604ac9807cc8b9097d28",
    "0.22.0": "493a1b27c52cd3d1c3314c8516824cdf087a13def878aacf70da8a051b4227b9",
}
FIXTURE = Path(__file__).resolve().with_name("upgrade_binding_fixture.py")


class PublishedUpgrade(unittest.TestCase):
    def _cli(
        self, python, home, *args, database="memory.db", admin=False, refusal=None
    ):
        # Use the wheel's actual entry point, outside the checkout, with no ambient credentials.
        path = home / database
        self.assertTrue(path.is_file())
        env = {"HOME": str(home), "TMPDIR": str(home), "PATH": os.environ["PATH"]}
        if admin:
            env["PALIMPSEST_TOKEN"] = json.loads((home / "fixture.json").read_text())[4]
        process = subprocess.run(
            [
                python,
                "-IB",
                python.with_name("palimpsest-cli"),
                "--db",
                path,
                "--namespace",
                "demo",
                "--workspace",
                "desk",
                *args,
            ],
            env=env,
            cwd=home,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if refusal is not None:
            self.assertNotEqual(process.returncode, 0, args[0])
            self.assertEqual(process.stdout, "")
            self.assertIn(refusal, process.stderr)
            return None
        self.assertEqual(process.returncode, 0, process.stderr[-1000:])
        return json.loads(process.stdout)

    def _prepare_review(self, python, home, state, *, database="memory.db"):
        captured = self._cli(
            python,
            home,
            "ingest-turn",
            "demo",
            "session",
            "review",
            "Remember that JuniperGlaze | step:0 | Check the latch",
            "--request-id",
            "pending-at-switch",
            database=database,
        )
        self.assertEqual(captured["status"], "candidate")
        self.assertTrue(captured["candidate_id"] and captured["source_turn_id"])
        policy = self._cli(
            python,
            home,
            "capture-consent-set",
            "--state",
            state,
            "--retention",
            "no_capture",
            "--existing-history",
            "retain",
            "--source",
            "synthetic:opt-out",
            "--expected-version",
            "0",
            database=database,
        )
        self.assertEqual(
            (policy["state"], policy["retention"], policy["version"]),
            (state, "no_capture", 1),
        )
        reason = "consent_revoked" if state == "revoked" else "retention_no_capture"
        return captured["candidate_id"], captured["source_turn_id"], policy, reason

    def _check_review(self, python, home, review, *, database="memory.db"):
        def call(*args, **kwargs):
            return self._cli(python, home, *args, database=database, **kwargs)

        candidate, turn, policy, reason = review
        self.assertEqual(call("capture-consent-inspect"), policy)
        call("candidate-approve", candidate, refusal=reason)
        blocked = call(
            "ingest-turn",
            "demo",
            "session",
            "after-opt-out-" + uuid4().hex,
            "Remember that JuniperGlaze | step:1 | Check the seal",
        )
        self.assertEqual((blocked["status"], blocked["reason"]), ("blocked", reason))
        self.assertIsNone(blocked["candidate_id"])
        self.assertIsNone(blocked["source_turn_id"])
        pending = call("candidate-list")["results"]
        self.assertEqual([row["id"] for row in pending], [candidate])
        item = call("candidate-inspect", candidate)
        self.assertEqual(
            (item["status"], item["source_turn_id"], item["memory_id"]),
            ("pending", turn, None),
        )
        self.assertEqual(item["content"], "JuniperGlaze | step:0 | Check the latch")
        self.assertEqual(call("search", "JuniperGlaze")["results"], [])

    def _check_restore_default_mode(self, python, home, *, database):
        mode = self._cli(
            python, home, "service-mode-read", database=database, admin=True
        )
        self.assertEqual((mode["desired_mode"], mode["revision"]), ("normal", 0))

    def _set_mode(self, python, home, desired, revision):
        result = self._cli(
            python,
            home,
            "service-mode-configure",
            "--desired-mode",
            desired,
            "--expected-revision",
            str(revision),
            "--reason",
            "synthetic upgrade",
            admin=True,
        )
        self.assertEqual(
            (result["desired_mode"], result["revision"]), (desired, revision + 1)
        )

    def _check_fence(self, python, home, ident):
        database = home / "memory.db"
        original = hashlib.sha256(database.read_bytes()).digest()
        self._cli(python, home, "service-mode-read", refusal="unauthorized")
        mode = self._cli(python, home, "service-mode-read", admin=True)
        self.assertEqual(
            (mode["effective_mode"], mode["revision"]), ("degraded_read_only", 1)
        )
        self.assertIs(mode["new_writes_refused"], True)
        self._cli(python, home, "forget", ident, refusal="writes are disabled")
        self.assertEqual(hashlib.sha256(database.read_bytes()).digest(), original)
        self._check_recall(python, home, ident, "Synthetic continuity note.")

    def _check_recall(self, python, home, ident, content, *, database="memory.db"):
        health = self._cli(python, home, "health", database=database)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(
            health["database_identity"], (home / "seed-identity").read_text()
        )
        rows = self._cli(python, home, "search", content, database=database)["results"]
        self.assertEqual(
            [
                (
                    r["id"],
                    r["content"],
                    r["citation"]["fact_id"],
                    r["citation"]["revision_id"],
                )
                for r in rows
            ],
            [(ident, content, ident, ident)],
        )

    @contextmanager
    def _installed_runtimes(self):
        location = os.environ.get("PALIMPSEST_RELEASED_WHEELS")
        if not location:
            self.skipTest(
                "set PALIMPSEST_RELEASED_WHEELS to the offline release asset directory"
            )
        self.assertEqual(os.name, "posix")
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            wheels = {}
            for version, digest in PINS.items():
                name = f"palimpsest_memory-{version}-py3-none-any.whl"
                raw = (Path(location) / f"v{version}" / name).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)
                wheels[version] = root / name
                wheels[version].write_bytes(raw)
            env = {"PATH": os.environ["PATH"], "HOME": str(root), "TMPDIR": str(root)}

            def execute(*args, home=root):
                proc = subprocess.run(
                    args,
                    cwd=home,
                    env={**env, "HOME": str(home)},
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
                return proc.stdout.strip()

            runtimes = {}
            for version, wheel in wheels.items():
                prefix = root / version
                python = prefix / "bin/python"
                execute(sys.executable, "-I", "-m", "venv", "--without-pip", prefix)
                execute(
                    sys.executable,
                    "-I",
                    "-m",
                    "pip",
                    "--isolated",
                    "--python",
                    python,
                    "install",
                    "--no-index",
                    "--no-deps",
                    "--no-cache-dir",
                    wheel,
                )
                self.assertEqual(
                    execute(
                        python,
                        "-IB",
                        "-c",
                        "from importlib.metadata import version; import palimpsest, sys; "
                        "from pathlib import Path; assert Path(palimpsest.__file__).resolve().is_relative_to(sys.prefix); "
                        "print(version('palimpsest-memory'))",
                    ),
                    version,
                )
                execute(python, "-IB", prefix / "bin/palimpsest", "--help")
                runtimes[version] = python

            yield root, runtimes, execute

    def test_restored_client_rollback(self):
        with self._installed_runtimes() as (root, runtimes, execute):
            target = runtimes["0.22.0"]
            for version, previous in runtimes.items():
                if previous == target:
                    continue
                with self.subTest(previous=version):
                    home = root / f"case-{version}-restored-rollback"
                    home.mkdir(mode=0o700)
                    self._exercise_restored_client(home, execute, previous, target)

    def _exercise_restored_client(self, home, execute, previous, target):
        def phase(runtime, operation):
            execute(runtime, "-IB", FIXTURE, operation, home=home)

        def protected_files():
            return {
                path.name: hashlib.sha256(path.read_bytes()).digest()
                for pattern in ("memory.db*", "backup.db*", "backup.json")
                for path in home.glob(pattern)
                if path.is_file()
            }

        phase(previous, "seed")
        ident = json.loads((home / "fixture.json").read_text())[0]
        phase(previous, "backup")
        untouched = protected_files()
        self.assertTrue({"memory.db", "backup.db", "backup.json"} <= untouched.keys())
        database = "restored.db"
        for original in ("memory.db", "backup.db"):
            self.assertFalse((home / database).samefile(home / original))
        phase(target, "check-restore")
        phase(previous, "check-restore")

        # Only the trial restore receives new writes. Reopen it with the old
        # client, then switch forward without restoring the backup again.
        content = "Synthetic post-switch witness."
        witness = self._cli(
            target,
            home,
            "remember",
            content,
            "--source",
            "synthetic:installed-rollback",
            database=database,
        )["id"]
        self._cli(
            target,
            home,
            "provenance-repair",
            witness,
            "--source-ref",
            "synthetic:installed-rollback-witness",
            database=database,
        )
        (home / "witness").write_text(witness)
        review = self._prepare_review(target, home, "revoked", database=database)
        phase(target, "revoke-restored")
        forgotten = self._cli(target, home, "forget", ident, database=database)
        self.assertEqual(
            (forgotten["status"], forgotten["affected_ids"]), ("deleted", [ident])
        )
        for runtime in (target, previous, target):
            phase(runtime, "check-restored-after-switch")
            self._check_review(runtime, home, review, database=database)
            deleted = self._cli(runtime, home, "inspect", ident, database=database)
            self.assertEqual((deleted["id"], deleted["status"]), (ident, "deleted"))
            self._check_recall(runtime, home, witness, content, database=database)
            self.assertEqual(protected_files(), untouched)

    def test_released_wheels(self):
        with self._installed_runtimes() as (root, runtimes, execute):
            target = runtimes["0.22.0"]
            for version, previous in runtimes.items():
                if previous == target:
                    continue
                for state in ("active", "revoked"):
                    with self.subTest(
                        previous=version, state=state, retention="no_capture"
                    ):
                        home = root / f"case-{version}-{state}-no-capture"
                        home.mkdir(mode=0o700)

                        # Exactly one process at a time; no shared service or existing profile.
                        def phase(runtime, operation, home=home):
                            return execute(
                                runtime, "-IB", FIXTURE, operation, home=home
                            )

                        phase(previous, "seed")
                        ident = json.loads((home / "fixture.json").read_text())[0]
                        review = self._prepare_review(previous, home, state)
                        self._check_review(previous, home, review)
                        self._set_mode(previous, home, "degraded_read_only", 0)
                        self._check_fence(previous, home, ident)
                        phase(previous, "backup")
                        self.assertTrue((home / "restored.db").is_file())
                        archive = home / "backup.db"
                        expected = hashlib.sha256(archive.read_bytes()).digest()
                        phase(target, "check-restore")
                        phase(previous, "check-restore")
                        self._check_review(target, home, review, database="restored.db")
                        self._check_review(
                            previous, home, review, database="restored.db"
                        )
                        self._check_restore_default_mode(
                            target, home, database="restored.db"
                        )
                        self._check_restore_default_mode(
                            previous, home, database="restored.db"
                        )
                        # The same CLI and ID can delete on the disposable restore, but not
                        # on the fenced source. Never promote this modified trial copy.
                        deleted = self._cli(
                            target, home, "forget", ident, database="restored.db"
                        )
                        self.assertEqual(
                            (deleted["status"], deleted["affected_ids"]),
                            ("deleted", [ident]),
                        )
                        self._check_review(target, home, review, database="restored.db")
                        self._check_review(
                            previous, home, review, database="restored.db"
                        )
                        trial = self._cli(
                            previous, home, "inspect", ident, database="restored.db"
                        )
                        self.assertEqual(
                            (trial["id"], trial["status"]), (ident, "deleted")
                        )
                        self._check_fence(target, home, ident)
                        self._set_mode(target, home, "normal", 1)
                        self._check_review(target, home, review)
                        self._check_review(previous, home, review)
                        phase(target, "verify")
                        phase(target, "write-after-switch")
                        for runtime in (target, previous, target):
                            phase(runtime, "check-after-switch")
                            self._check_review(runtime, home, review)
                            self._check_recall(
                                runtime,
                                home,
                                (home / "witness").read_text(),
                                "Synthetic post-switch witness.",
                            )
                        self.assertEqual(
                            hashlib.sha256(archive.read_bytes()).digest(), expected
                        )
