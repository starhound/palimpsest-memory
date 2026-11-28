"""Task-local restart checkpoints and independent progress/delivery receipts."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from palimpsest.autonomous_loop import LoopLedger, LoopStateError

REPO = "starhound/palimpsest-memory"
HEAD = "a" * 40


class AutonomousLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "task-local-state"
        self.worktree = Path(self.temp.name) / "worktree"
        self.worktree.mkdir()
        self.ledger = LoopLedger(self.root)
        self.reader_calls = []

    def issue_reader(self, repo, issue):
        self.reader_calls.append((repo, issue))
        return {"state": "OPEN", "assignees": ["owner"]}

    def sleeper(self):
        return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])

    def claim(self, process, *, now=None, owner="owner"):
        return self.ledger.claim(
            273,
            repo=REPO,
            owner=owner,
            owner_pid=process.pid,
            worktree=str(self.worktree),
            head=HEAD,
            lease_seconds=30,
            issue_reader=self.issue_reader,
            now=now,
        )

    def test_existing_public_state_directory_and_lock_are_refused(self):
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o777)
        with self.assertRaises(LoopStateError):
            self.ledger.start_run(274)
        self.root.chmod(0o700)
        lock = self.root / ".lock"
        lock.write_text("")
        lock.chmod(0o666)
        with self.assertRaises(LoopStateError):
            self.ledger.start_run(274)

    def test_fifo_lock_is_refused_without_entering_the_ledger(self):
        self.root.mkdir(mode=0o700)
        os.mkfifo(self.root / ".lock", mode=0o600)
        with self.assertRaisesRegex(LoopStateError, "regular file"):
            self.ledger.start_run(274)

    def test_gateway_interruption_recovery_preserves_last_verified_milestone(self):
        owner = self.sleeper()
        try:
            first = self.claim(owner, now=1000)
            checkpoint = self.ledger.checkpoint(
                273,
                owner_token=first["lease"]["owner_token"],
                milestone="focused-tests-passed",
                head=HEAD,
                now=1001,
            )
            self.assertEqual(
                checkpoint["last_verified_milestone"]["name"], "focused-tests-passed"
            )
            owner.terminate()
            owner.wait(timeout=3)
            recovered = self.ledger.recover(
                273, repo=REPO, issue_reader=self.issue_reader, now=1031
            )
            self.assertEqual(recovered["lease"]["status"], "reclaimable")
            self.assertIsNone(recovered["lease"]["owner_token"])
            self.assertEqual(recovered["last_verified_milestone"]["head"], HEAD)
            self.assertEqual(len(self.reader_calls), 2)
        finally:
            if owner.poll() is None:
                owner.kill()
                owner.wait(timeout=3)

    def test_completed_child_recovery_keeps_exact_milestone_for_next_owner(self):
        owner = self.sleeper()
        first = self.claim(owner, now=2000)
        child = subprocess.run(
            [sys.executable, "-c", "raise SystemExit(0)"], check=False
        )
        self.assertEqual(child.returncode, 0)
        self.ledger.checkpoint(
            273,
            owner_token=first["lease"]["owner_token"],
            milestone="child-exited-zero",
            head=HEAD,
            now=2001,
        )
        owner.terminate()
        owner.wait(timeout=3)
        recovered = self.ledger.recover(
            273, repo=REPO, issue_reader=self.issue_reader, now=2031
        )
        next_owner = self.sleeper()
        try:
            claimed = self.ledger.claim(
                273,
                repo=REPO,
                owner="owner",
                owner_pid=next_owner.pid,
                worktree=str(self.worktree),
                head=HEAD,
                lease_seconds=30,
                issue_reader=self.issue_reader,
                now=2032,
            )
            self.assertEqual(
                claimed["last_verified_milestone"], recovered["last_verified_milestone"]
            )
            self.assertNotEqual(
                claimed["lease"]["owner_token"], first["lease"]["owner_token"]
            )
        finally:
            next_owner.terminate()
            next_owner.wait(timeout=3)

    def test_expired_live_owner_and_unavailable_github_cannot_be_reclaimed(self):
        owner = self.sleeper()
        try:
            self.claim(owner, now=3000)
            with self.assertRaisesRegex(LoopStateError, "still live"):
                self.ledger.recover(
                    273, repo=REPO, issue_reader=self.issue_reader, now=3031
                )
            with self.assertRaisesRegex(LoopStateError, "unavailable"):
                self.ledger.recover(
                    273,
                    repo=REPO,
                    issue_reader=lambda *_: (_ for _ in ()).throw(RuntimeError()),
                    now=3031,
                )
            self.assertEqual(self.ledger.get_task(273)["lease"]["status"], "owned")
        finally:
            owner.terminate()
            owner.wait(timeout=3)

    def test_remote_host_process_cannot_be_assumed_dead_for_recovery(self):
        owner = self.sleeper()
        try:
            self.claim(owner, now=3300)
            path = self.root / "tasks" / "273.json"
            value = json.loads(path.read_text())
            value["lease"]["owner_host"] = "unreachable-host"
            path.write_text(json.dumps(value))
            with self.assertRaisesRegex(LoopStateError, "cannot be reconciled"):
                self.ledger.recover(
                    273, repo=REPO, issue_reader=self.issue_reader, now=3331
                )
            self.assertEqual(self.ledger.get_task(273)["lease"]["status"], "owned")
        finally:
            owner.terminate()
            owner.wait(timeout=3)

    def test_live_owner_can_renew_before_expiry_but_cannot_resurrect_expired_lease(
        self,
    ):
        owner = self.sleeper()
        try:
            claimed = self.claim(owner, now=3500)
            renewed = self.ledger.renew(
                273,
                owner_token=claimed["lease"]["owner_token"],
                lease_seconds=60,
                now=3520,
            )
            self.assertEqual(renewed["lease"]["expires_at"], 3580)
            with self.assertRaisesRegex(LoopStateError, "expired owner lease"):
                self.ledger.renew(
                    273,
                    owner_token=claimed["lease"]["owner_token"],
                    lease_seconds=60,
                    now=3580,
                )
        finally:
            owner.terminate()
            owner.wait(timeout=3)

    def test_closed_issue_is_completed_not_reclaimed(self):
        owner = self.sleeper()
        self.claim(owner, now=4000)
        owner.terminate()
        owner.wait(timeout=3)
        completed = self.ledger.recover(
            273,
            repo=REPO,
            issue_reader=lambda *_: {"state": "CLOSED", "assignees": []},
            now=4031,
        )
        self.assertEqual(completed["lease"]["status"], "completed")
        self.assertEqual(completed["task_status"], "completed")
        with self.assertRaisesRegex(LoopStateError, "closed issue"):
            self.ledger.claim(
                273,
                repo=REPO,
                owner="owner",
                owner_pid=os.getpid(),
                worktree=str(self.worktree),
                head=HEAD,
                issue_reader=lambda *_: {"state": "CLOSED", "assignees": []},
            )
        with self.assertRaisesRegex(LoopStateError, "completed task state"):
            self.ledger.claim(
                273,
                repo=REPO,
                owner="owner",
                owner_pid=os.getpid(),
                worktree=str(self.worktree),
                head=HEAD,
                issue_reader=self.issue_reader,
            )

    def test_two_concurrent_writers_cannot_claim_one_issue(self):
        outcomes = []
        barrier = threading.Barrier(3)
        code = """
import sys
from palimpsest.autonomous_loop import LoopLedger, LoopStateError
ledger = LoopLedger(sys.argv[1])
try:
    ledger.claim(273, repo='starhound/palimpsest-memory', owner='owner', owner_pid=int(sys.argv[3]),
                 worktree=sys.argv[2], head='aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                 issue_reader=lambda *_: {'state':'OPEN','assignees':['owner']})
except LoopStateError:
    print('refused')
    raise SystemExit(3)
print('claimed')
"""

        def contender():
            barrier.wait()
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    code,
                    str(self.root),
                    str(self.worktree),
                    str(os.getpid()),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            outcomes.append(result.stdout.strip())

        workers = [threading.Thread(target=contender) for _ in range(2)]
        for worker in workers:
            worker.start()
        barrier.wait()
        for worker in workers:
            worker.join(timeout=3)
        self.assertEqual(sorted(outcomes), ["claimed", "refused"])
        self.assertFalse(any(worker.is_alive() for worker in workers))

    def test_successful_commit_with_failed_delivery_is_not_delivered_improvement(self):
        subprocess.run(
            ["git", "init", str(self.worktree)],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "-C", str(self.worktree), "config", "user.name", "Test Owner"],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(self.worktree),
                "config",
                "user.email",
                "test@example.invalid",
            ],
            check=True,
        )
        (self.worktree / "change.txt").write_text("committed change\n")
        subprocess.run(
            ["git", "-C", str(self.worktree), "add", "change.txt"], check=True
        )
        subprocess.run(
            ["git", "-C", str(self.worktree), "commit", "-m", "focused fix"],
            check=True,
            capture_output=True,
            text=True,
        )
        commit_sha = subprocess.check_output(
            ["git", "-C", str(self.worktree), "rev-parse", "HEAD"], text=True
        ).strip()
        run = self.ledger.start_run(274, run_id="a" * 32, started_at=100)
        self.ledger.record_progress(
            run["run_id"],
            outcome="productive",
            summary="committed focused fix",
            commit_sha=commit_sha,
        )
        self.ledger.record_test(run["run_id"], result="pass")
        receipt = self.ledger.acknowledge_delivery(
            run["run_id"], status="failed", kind="improvement", at=110
        )
        self.assertEqual(receipt["productive_delta"], "yes")
        self.assertEqual(receipt["commit_sha"], commit_sha)
        self.assertEqual(receipt["test_result"], "pass")
        self.assertEqual(receipt["delivery_status"], "failed")
        self.assertFalse(receipt["delivered_improvement"])

    def test_blocked_report_can_be_delivered_without_claiming_improvement(self):
        run = self.ledger.start_run(274, run_id="b" * 32, started_at=200)
        self.ledger.record_progress(
            run["run_id"],
            outcome="blocked",
            blocker="required upstream review is pending",
        )
        self.ledger.record_test(run["run_id"], result="not_run")
        with self.assertRaisesRegex(LoopStateError, "productive delta"):
            self.ledger.acknowledge_delivery(
                run["run_id"], status="acknowledged", kind="improvement", at=210
            )
        receipt = self.ledger.acknowledge_delivery(
            run["run_id"], status="acknowledged", kind="blocked_report", at=211
        )
        self.assertEqual(receipt["blocker"], "required upstream review is pending")
        self.assertEqual(receipt["delivery_status"], "acknowledged")
        self.assertFalse(receipt["delivered_improvement"])

    def test_no_progress_requires_named_blocker_and_delivery_does_not_send(self):
        run = self.ledger.start_run(274, run_id="c" * 32)
        with self.assertRaisesRegex(ValueError, "blocker"):
            self.ledger.record_progress(run["run_id"], outcome="no_progress")
        self.ledger.record_progress(
            run["run_id"], outcome="no_progress", blocker="review unavailable"
        )
        self.ledger.record_test(run["run_id"], result="not_run")
        receipt = self.ledger.acknowledge_delivery(
            run["run_id"], status="acknowledged", kind="blocked_report"
        )
        self.assertEqual(self.reader_calls, [])
        self.assertEqual(receipt["outcome"], "no_progress")
        self.assertEqual(receipt["blocker"], "review unavailable")
        self.assertFalse(receipt["delivered_improvement"])
        self.assertEqual(
            list((self.root / "runs").glob("*.json")),
            [self.root / "runs" / f"{run['run_id']}.json"],
        )

    def test_cli_requires_explicit_task_local_state_and_records_receipt(self):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        command = [
            sys.executable,
            "-m",
            "palimpsest.autonomous_loop",
            "--state-dir",
            str(self.root),
            "start",
            "--issue",
            "274",
            "--run-id",
            "d" * 32,
        ]
        result = subprocess.run(
            command, check=True, capture_output=True, text=True, env=env
        )
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["issue"], "274")
        self.assertEqual(receipt["delivery_status"], "pending")
        self.assertTrue((self.root / "runs" / ("d" * 32 + ".json")).is_file())

    def test_cli_claim_and_checkpoint_use_read_only_issue_lookup(self):
        bin_dir = Path(self.temp.name) / "bin"
        bin_dir.mkdir()
        fake_gh = bin_dir / "gh"
        fake_gh.write_text(
            '#!/bin/sh\nprintf \'%s\\n\' \'{"state":"OPEN","assignees":[{"login":"owner"}]}\'\n'
        )
        fake_gh.chmod(0o700)
        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        )
        common = [
            sys.executable,
            "-m",
            "palimpsest.autonomous_loop",
            "--state-dir",
            str(self.root),
        ]
        claimed = subprocess.run(
            [
                *common,
                "claim",
                "--issue",
                "273",
                "--repo",
                REPO,
                "--owner",
                "owner",
                "--owner-pid",
                str(os.getpid()),
                "--worktree",
                str(self.worktree),
                "--head",
                HEAD,
            ],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )
        task = json.loads(claimed.stdout)
        checkpoint = subprocess.run(
            [
                *common,
                "checkpoint",
                "--issue",
                "273",
                "--owner-token",
                task["lease"]["owner_token"],
                "--milestone",
                "cli-tests-passed",
                "--head",
                HEAD,
            ],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(
            json.loads(checkpoint.stdout)["last_verified_milestone"]["name"],
            "cli-tests-passed",
        )


if __name__ == "__main__":
    unittest.main()
