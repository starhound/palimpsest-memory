"""Opt-in, task-local checkpoint and progress receipt ledger.

This module does not schedule work or send notifications. Its CLI only changes
the explicitly supplied local state directory; GitHub is queried read-only when
claiming or recovering a task.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import socket
import stat
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

_ISSUE_RE = re.compile(r"^[1-9][0-9]{0,8}$")
_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_MAX_TEXT = 500
_VERSION = 1


class LoopStateError(RuntimeError):
    """A local task state transition was refused."""


def _issue(value: int | str) -> str:
    raw = str(value)
    if not _ISSUE_RE.fullmatch(raw):
        raise ValueError("issue must be a positive decimal number")
    return raw


def _text(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_TEXT:
        raise ValueError(f"{label} must contain 1..{_MAX_TEXT} characters")
    return value.strip()


def process_details(pid: int) -> tuple[str, str] | None:
    """Return Linux process state and start ticks, avoiding PID-reuse errors."""
    if not isinstance(pid, int) or pid < 2:
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        # comm is parenthesized and may itself contain spaces or ')'. Fields
        # after the final ')' start with field 3; starttime is field 22.
        tail = stat.rsplit(")", 1)[1].split()
        return tail[0], tail[19]
    except (OSError, UnicodeError, IndexError, ValueError):
        return None


def process_start_time(pid: int) -> str | None:
    details = process_details(pid)
    return details[1] if details else None


def process_is_same(pid: int, start_time: str, host: str) -> bool:
    return (
        host == socket.gethostname()
        and bool(start_time)
        and process_start_time(pid) == start_time
    )


def process_liveness(pid: int, start_time: str, host: str) -> str:
    """Return live/dead/unknown; remote hosts and permission failures fail closed."""
    if (
        host != socket.gethostname()
        or not isinstance(pid, int)
        or pid < 2
        or not start_time
    ):
        return "unknown"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "unknown"
    details = process_details(pid)
    if details is None:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "dead"
        except PermissionError:
            return "unknown"
        return "unknown"
    state, observed = details
    if state in {"Z", "X"}:
        return "dead"
    return "live" if observed == start_time else "dead"


def github_issue(repo: str, issue: str, *, timeout: float = 10.0) -> dict:
    """Read issue state and assignees using the installed `gh` CLI only."""
    if not _REPO_RE.fullmatch(repo):
        raise ValueError("repository must be owner/name")
    try:
        result = subprocess.run(
            ["gh", "issue", "view", issue, "--repo", repo, "--json", "state,assignees"],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LoopStateError("GitHub issue reconciliation unavailable") from exc
    if result.returncode != 0:
        raise LoopStateError("GitHub issue reconciliation failed")
    try:
        value = json.loads(result.stdout)
        state = value["state"]
        assignees = value["assignees"]
        if state not in {"OPEN", "CLOSED"} or not isinstance(assignees, list):
            raise ValueError
        names = [row["login"] for row in assignees]
        if any(not isinstance(name, str) or not name for name in names):
            raise ValueError
        return {"state": state, "assignees": names}
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise LoopStateError("GitHub issue response was malformed") from exc


@dataclass(frozen=True)
class LoopLedger:
    root: Path

    def __init__(self, root: str | os.PathLike[str]):
        object.__setattr__(self, "root", Path(root).expanduser().absolute())

    @contextmanager
    def _locked(self, *, create: bool):
        if create:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            info = self.root.lstat()
        except OSError as exc:
            raise LoopStateError("state directory is unavailable") from exc
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise LoopStateError(
                "state directory must be an owner-private real directory"
            )
        lock_path = self.root / ".lock"
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = None
        try:
            fd = os.open(lock_path, flags, 0o600)
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                os.close(fd)
                fd = None
                raise LoopStateError("state lock must be an owner-private regular file")
        except OSError as exc:
            if fd is not None:
                os.close(fd)
            raise LoopStateError("cannot safely open state lock") from exc
        with os.fdopen(fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _task_path(self, issue: str) -> Path:
        return self.root / "tasks" / f"{issue}.json"

    @staticmethod
    def _lease(value: dict) -> dict:
        lease = value.get("lease")
        if lease is None:
            return {}
        if not isinstance(lease, dict):
            raise LoopStateError("task lease state is malformed")
        return lease

    def _run_path(self, run_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise ValueError("run id is malformed")
        return self.root / "runs" / f"{run_id}.json"

    @staticmethod
    def _load(path: Path) -> dict | None:
        if path.parent.is_symlink() or path.is_symlink():
            raise LoopStateError("refuse symlink state path")
        if not path.exists():
            return None
        if not path.is_file() or path.stat().st_size > 256 * 1024:
            raise LoopStateError("state file is unsafe or exceeds 256 KiB")
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
            raise LoopStateError("state file is unreadable") from exc
        if not isinstance(value, dict) or value.get("version") != _VERSION:
            raise LoopStateError("state file version is unsupported")
        return value

    @staticmethod
    def _write(path: Path, value: dict) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.parent.is_symlink() or path.is_symlink():
            raise LoopStateError("refuse symlink state path")
        fd, name = tempfile.mkstemp(prefix=".loop-state-", dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(
                    json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
                )
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
            directory_fd = os.open(
                path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    @staticmethod
    def _github(repo: str, issue: str, reader) -> dict:
        try:
            result = reader(repo, issue)
        except Exception as exc:
            raise LoopStateError("GitHub issue reconciliation unavailable") from exc
        if not isinstance(result, dict) or result.get("state") not in {
            "OPEN",
            "CLOSED",
        }:
            raise LoopStateError("GitHub issue reconciliation unavailable or malformed")
        assignees = result.get("assignees", [])
        if not isinstance(assignees, list) or any(
            not isinstance(item, str) for item in assignees
        ):
            raise LoopStateError("GitHub issue reconciliation unavailable or malformed")
        return {"state": result["state"], "assignees": assignees}

    def claim(
        self,
        issue: int | str,
        *,
        repo: str,
        owner: str,
        owner_pid: int,
        worktree: str,
        head: str,
        lease_seconds: int = 900,
        issue_reader=github_issue,
        now: float | None = None,
    ) -> dict:
        issue = _issue(issue)
        owner = _text(owner, "owner")
        if not _REPO_RE.fullmatch(repo):
            raise ValueError("repository must be owner/name")
        if not _SHA_RE.fullmatch(head):
            raise ValueError("head must be a full lowercase commit id")
        if not isinstance(lease_seconds, int) or not 30 <= lease_seconds <= 86_400:
            raise ValueError("lease must be between 30 and 86400 seconds")
        start = process_start_time(owner_pid)
        if not start:
            raise LoopStateError("owner process is not live on this host")
        worktree = str(Path(worktree).resolve(strict=True))
        task_path = self._task_path(issue)
        with self._locked(create=True):
            old = self._load(task_path)
            if old and (old.get("issue") != issue or old.get("repo") != repo):
                raise LoopStateError("task state identity mismatch")
            if old and self._lease(old).get("owner_token"):
                raise LoopStateError(
                    "issue already owned; recover explicitly before another claim"
                )
            remote = self._github(repo, issue, issue_reader)
            if remote["state"] != "OPEN":
                raise LoopStateError("closed issue cannot be claimed")
            if remote["assignees"] and owner not in remote["assignees"]:
                raise LoopStateError("owner is not assigned to this issue")
            now = time.time() if now is None else now
            token = uuid.uuid4().hex
            value = old or {
                "version": _VERSION,
                "issue": issue,
                "repo": repo,
                "last_verified_milestone": None,
            }
            if value.get("issue") != issue or value.get("repo") != repo:
                raise LoopStateError("task state identity mismatch")
            if value.get("task_status") == "completed":
                raise LoopStateError("completed task state cannot be reclaimed")
            value["lease"] = {
                "owner": owner,
                "owner_token": token,
                "owner_pid": owner_pid,
                "owner_process_start": start,
                "owner_host": socket.gethostname(),
                "worktree": worktree,
                "head": head,
                "claimed_at": now,
                "expires_at": now + lease_seconds,
                "status": "owned",
            }
            self._write(task_path, value)
            return value

    def checkpoint(
        self,
        issue: int | str,
        *,
        owner_token: str,
        milestone: str,
        head: str,
        verification: str = "pass",
        now: float | None = None,
    ) -> dict:
        issue = _issue(issue)
        milestone = _text(milestone, "milestone")
        if not _SHA_RE.fullmatch(head):
            raise ValueError("head must be a full lowercase commit id")
        if verification != "pass":
            raise ValueError("a verified milestone requires verification=pass")
        with self._locked(create=False):
            path = self._task_path(issue)
            value = self._load(path)
            if not value:
                raise LoopStateError("task is not claimed")
            if value.get("issue") != issue:
                raise LoopStateError("task state identity mismatch")
            lease = self._lease(value)
            now = time.time() if now is None else now
            if (
                lease.get("owner_token") != owner_token
                or lease.get("status") != "owned"
            ):
                raise LoopStateError("owner token is stale")
            if lease.get("expires_at", 0) <= now:
                raise LoopStateError("owner lease expired")
            if not process_is_same(
                lease.get("owner_pid"),
                lease.get("owner_process_start"),
                lease.get("owner_host"),
            ):
                raise LoopStateError("owner process is no longer live")
            lease["head"] = head
            lease["updated_at"] = now
            value["last_verified_milestone"] = {
                "name": milestone,
                "head": head,
                "verification": verification,
                "verified_at": now,
            }
            self._write(path, value)
            return value

    def renew(
        self,
        issue: int | str,
        *,
        owner_token: str,
        lease_seconds: int = 900,
        now: float | None = None,
    ) -> dict:
        issue = _issue(issue)
        if not isinstance(lease_seconds, int) or not 30 <= lease_seconds <= 86_400:
            raise ValueError("lease must be between 30 and 86400 seconds")
        now = time.time() if now is None else now
        with self._locked(create=False):
            path = self._task_path(issue)
            value = self._load(path)
            if not value:
                raise LoopStateError("task is not claimed")
            if value.get("issue") != issue:
                raise LoopStateError("task state identity mismatch")
            lease = self._lease(value)
            if (
                lease.get("owner_token") != owner_token
                or lease.get("status") != "owned"
            ):
                raise LoopStateError("owner token is stale")
            if lease.get("expires_at", 0) <= now:
                raise LoopStateError("expired owner lease cannot be renewed")
            if not process_is_same(
                lease.get("owner_pid"),
                lease.get("owner_process_start"),
                lease.get("owner_host"),
            ):
                raise LoopStateError("owner process is no longer live")
            lease["expires_at"] = now + lease_seconds
            lease["updated_at"] = now
            self._write(path, value)
            return value

    def recover(
        self,
        issue: int | str,
        *,
        repo: str,
        issue_reader=github_issue,
        now: float | None = None,
    ) -> dict:
        """Reclaim only a dead local owner after read-only GitHub reconciliation."""
        issue = _issue(issue)
        if not _REPO_RE.fullmatch(repo):
            raise ValueError("repository must be owner/name")
        with self._locked(create=False):
            path = self._task_path(issue)
            value = self._load(path)
            if not value:
                raise LoopStateError("task state does not exist")
            if value.get("repo") != repo:
                raise LoopStateError("task repository identity mismatch")
            lease = self._lease(value)
            now = time.time() if now is None else now
            if not lease.get("owner_token"):
                return value
            if lease.get("expires_at", now + 1) > now:
                raise LoopStateError("owner lease has not expired")
            owner_liveness = process_liveness(
                lease.get("owner_pid"),
                lease.get("owner_process_start"),
                lease.get("owner_host"),
            )
            remote = self._github(repo, issue, issue_reader)
            if owner_liveness == "live":
                raise LoopStateError(
                    "expired owner process is still live; ownership retained"
                )
            if owner_liveness == "unknown":
                raise LoopStateError(
                    "owner process cannot be reconciled on this host; ownership retained"
                )
            if remote["state"] == "CLOSED":
                lease.update(status="completed", owner_token=None, recovered_at=now)
                value["task_status"] = "completed"
            else:
                if (
                    remote["assignees"]
                    and lease.get("owner") not in remote["assignees"]
                ):
                    raise LoopStateError(
                        "GitHub assignment changed; refusing ownership reclaim"
                    )
                lease.update(status="reclaimable", owner_token=None, recovered_at=now)
            self._write(path, value)
            return value

    def start_run(
        self,
        issue: int | str,
        *,
        run_id: str | None = None,
        started_at: float | None = None,
    ) -> dict:
        issue = _issue(issue)
        run_id = run_id or uuid.uuid4().hex
        path = self._run_path(run_id)
        with self._locked(create=True):
            if path.exists():
                raise LoopStateError("run id already exists")
            value = {
                "version": _VERSION,
                "run_id": run_id,
                "issue": issue,
                "started_at": time.time() if started_at is None else started_at,
                "execution_state": "started",
                "outcome": None,
                "productive_delta": "pending",
                "blocked": "pending",
                "blocker": None,
                "test_result": "pending",
                "delivery_status": "pending",
                "delivery_kind": None,
                "delivery_acknowledged_at": None,
            }
            self._write(path, value)
            return value

    def record_progress(
        self,
        run_id: str,
        *,
        outcome: str,
        summary: str | None = None,
        blocker: str | None = None,
        commit_sha: str | None = None,
    ) -> dict:
        if outcome not in {"productive", "blocked", "no_progress"}:
            raise ValueError("outcome must be productive, blocked or no_progress")
        if outcome == "productive":
            summary = _text(summary or "", "productive delta")
            if not isinstance(commit_sha, str) or not _SHA_RE.fullmatch(commit_sha):
                raise ValueError("productive delta requires a full commit SHA")
            if blocker is not None:
                raise ValueError("productive result cannot include blocker")
            delta, blocker_value = "yes", None
        else:
            blocker_value = _text(blocker or "", "blocker")
            if commit_sha is not None:
                raise ValueError(
                    "blocked or no-progress result cannot include a commit SHA"
                )
            delta = "no"
            summary = None
        with self._locked(create=False):
            path = self._run_path(run_id)
            value = self._load(path)
            if not value:
                raise LoopStateError("run receipt does not exist")
            if value["productive_delta"] != "pending":
                raise LoopStateError("progress outcome is already recorded")
            value.update(
                execution_state="recorded",
                outcome=outcome,
                productive_delta=delta,
                blocked="no" if outcome == "productive" else "yes",
                delta_summary=summary,
                blocker=blocker_value,
                commit_sha=commit_sha,
            )
            self._write(path, value)
            return value

    def record_test(self, run_id: str, *, result: str) -> dict:
        if result not in {"pass", "fail", "not_run"}:
            raise ValueError("test result must be pass, fail or not_run")
        with self._locked(create=False):
            path = self._run_path(run_id)
            value = self._load(path)
            if not value:
                raise LoopStateError("run receipt does not exist")
            if value["test_result"] != "pending":
                raise LoopStateError("test result is already recorded")
            value["test_result"] = result
            self._write(path, value)
            return value

    def acknowledge_delivery(
        self, run_id: str, *, status: str, kind: str, at: float | None = None
    ) -> dict:
        if status not in {"acknowledged", "failed"}:
            raise ValueError("delivery status must be acknowledged or failed")
        if kind not in {"improvement", "blocked_report"}:
            raise ValueError("delivery kind must be improvement or blocked_report")
        with self._locked(create=False):
            path = self._run_path(run_id)
            value = self._load(path)
            if not value:
                raise LoopStateError("run receipt does not exist")
            if value["delivery_status"] != "pending":
                raise LoopStateError("delivery outcome is already recorded")
            if kind == "improvement":
                if value["productive_delta"] != "yes" or value["test_result"] != "pass":
                    raise LoopStateError(
                        "improvement delivery requires a productive delta and passing tests"
                    )
            elif value["productive_delta"] != "no" or not value.get("blocker"):
                raise LoopStateError(
                    "blocked report requires a named no-progress blocker"
                )
            value.update(
                delivery_status=status,
                delivery_kind=kind,
                delivery_acknowledged_at=(time.time() if at is None else at)
                if status == "acknowledged"
                else None,
            )
            value["delivered_improvement"] = bool(
                status == "acknowledged"
                and kind == "improvement"
                and value["productive_delta"] == "yes"
                and value["test_result"] == "pass"
            )
            self._write(path, value)
            return value

    def get_task(self, issue: int | str) -> dict | None:
        issue = _issue(issue)
        with self._locked(create=False):
            return self._load(self._task_path(issue))

    def get_run(self, run_id: str) -> dict | None:
        with self._locked(create=False):
            return self._load(self._run_path(run_id))


def _emit(value: dict) -> None:
    print(json.dumps(value, sort_keys=True, indent=2))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state-dir",
        type=Path,
        required=True,
        help="explicit task-local directory; this command never selects a global state path",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    claim = sub.add_parser("claim")
    claim.add_argument("--issue", required=True)
    claim.add_argument("--repo", required=True)
    claim.add_argument("--owner", required=True)
    claim.add_argument("--owner-pid", type=int, required=True)
    claim.add_argument("--worktree", type=Path, required=True)
    claim.add_argument("--head", required=True)
    claim.add_argument("--lease-seconds", type=int, default=900)
    checkpoint = sub.add_parser("checkpoint")
    checkpoint.add_argument("--issue", required=True)
    checkpoint.add_argument("--owner-token", required=True)
    checkpoint.add_argument("--milestone", required=True)
    checkpoint.add_argument("--head", required=True)
    renew = sub.add_parser("renew")
    renew.add_argument("--issue", required=True)
    renew.add_argument("--owner-token", required=True)
    renew.add_argument("--lease-seconds", type=int, default=900)
    recover = sub.add_parser("recover")
    recover.add_argument("--issue", required=True)
    recover.add_argument("--repo", required=True)
    start = sub.add_parser("start")
    start.add_argument("--issue", required=True)
    start.add_argument("--run-id")
    progress = sub.add_parser("progress")
    progress.add_argument("--run-id", required=True)
    progress.add_argument(
        "--outcome", choices=("productive", "blocked", "no_progress"), required=True
    )
    progress.add_argument("--summary")
    progress.add_argument("--blocker")
    progress.add_argument("--commit-sha")
    test = sub.add_parser("test")
    test.add_argument("--run-id", required=True)
    test.add_argument("--result", choices=("pass", "fail", "not_run"), required=True)
    delivery = sub.add_parser("delivery")
    delivery.add_argument("--run-id", required=True)
    delivery.add_argument("--status", choices=("acknowledged", "failed"), required=True)
    delivery.add_argument(
        "--kind", choices=("improvement", "blocked_report"), required=True
    )
    show = sub.add_parser("show")
    show.add_argument("--issue")
    show.add_argument("--run-id")
    args = parser.parse_args(argv)
    ledger = LoopLedger(args.state_dir)
    try:
        if args.command == "claim":
            value = ledger.claim(
                args.issue,
                repo=args.repo,
                owner=args.owner,
                owner_pid=args.owner_pid,
                worktree=str(args.worktree),
                head=args.head,
                lease_seconds=args.lease_seconds,
            )
        elif args.command == "checkpoint":
            value = ledger.checkpoint(
                args.issue,
                owner_token=args.owner_token,
                milestone=args.milestone,
                head=args.head,
            )
        elif args.command == "renew":
            value = ledger.renew(
                args.issue,
                owner_token=args.owner_token,
                lease_seconds=args.lease_seconds,
            )
        elif args.command == "recover":
            value = ledger.recover(args.issue, repo=args.repo)
        elif args.command == "start":
            value = ledger.start_run(args.issue, run_id=args.run_id)
        elif args.command == "progress":
            value = ledger.record_progress(
                args.run_id,
                outcome=args.outcome,
                summary=args.summary,
                blocker=args.blocker,
                commit_sha=args.commit_sha,
            )
        elif args.command == "test":
            value = ledger.record_test(args.run_id, result=args.result)
        elif args.command == "delivery":
            value = ledger.acknowledge_delivery(
                args.run_id, status=args.status, kind=args.kind
            )
        elif args.command == "show":
            if bool(args.issue) == bool(args.run_id):
                parser.error("show requires exactly one of --issue or --run-id")
            value = (
                ledger.get_task(args.issue)
                if args.issue
                else ledger.get_run(args.run_id)
            )
            if value is None:
                raise LoopStateError("requested state does not exist")
        _emit(value)
        return 0
    except (LoopStateError, ValueError) as exc:
        parser.exit(2, f"refused: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
