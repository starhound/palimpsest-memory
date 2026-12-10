"""Canonical two-release cutover rehearsal confined to the fixture sandbox."""
import json
import os
import secrets
import signal
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

sys.path[:0] = ["/fixtures", "/harness"]

from backend_cross_release import _CONTENT, _contents, _dispatch, _logical_state, _request, _serve
from palimpsest import operator_mode, recovery_drill
from palimpsest.backend_update_journal import CutoverJournal
from palimpsest.backend_update_rehearsal import ProbeRejected, rehearse_cold_start

OLD = "13effc8f0ad61f550ff7602ff367a82742652e01a4257ac90e22c42bd61b33bf"
NEW = "713b278a0232763550f5266e8b3be4dc1a8f2e19e149bd9ff95f092a602510c9"
_RELEASES = {OLD: "/old", NEW: "/new"}


def _pids():
    return {entry.name for entry in Path("/proc").iterdir() if entry.name.isdecimal()}


def _run_separate(code, root, *args):
    bootstrap = "import sys;sys.path.insert(0,'/harness');from palimpsest.backend_update_journal import CutoverJournal\n"
    return subprocess.run([sys.executable, "-I", "-S", "-B", "-c", bootstrap + code, str(root), *args],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=8, check=False)


def main():
    assert not Path("/home").exists()
    os.umask(0o077)
    private = Path("/tmp/cutover")
    private.mkdir(mode=0o700)
    for name in ("source", "backup", "copies"):
        (private / name).mkdir(mode=0o700)
    source = private / "source" / "a.db"
    backup = private / "backup" / "a.db"
    evidence = backup.with_name("evidence.json")
    credential = secrets.token_urlsafe(32)
    owners = _pids()

    with _serve("/old", source, credential):
        assert _request(credential, "/v1/health")[0] == 200
        record = _dispatch(credential, "remember", content=_CONTENT, source="synthetic-fixture", visibility="private")
        record_id = record["id"]
        assert _dispatch(credential, "provenance_repair", id=record_id, user_confirmed=True,
                         source_ref="synthetic fixture review")["repair_applied"] is True
        assert _dispatch(credential, "retrieval_attribution", query=_CONTENT)["attributions"][0]["id"] == record_id
        _dispatch(credential, "ingest_turn", conversation_id="fixture", session_id="fixture",
                  turn_id="fixture", content="remember that password=" + secrets.token_urlsafe(16))
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
            ident = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]

    assert _pids() == owners, "source fixture left a process in its private namespace"
    mode = operator_mode.default_path(source)
    fenced = operator_mode.configure(
        mode, desired_mode=operator_mode.DEGRADED_READ_ONLY, reason="Rehearse owned cutover on copies",
        expected_revision=0, principal=SimpleNamespace(agent="rehearsal", deployment="fixture", workspace="global"),
    )
    from time import monotonic

    @contextmanager
    def fence():
        with operator_mode.hold_read_only(mode, expected_revision=fenced["revision"], deadline=monotonic() + 2):
            yield source

    with fence():
        saved = recovery_drill.backup(source, backup, evidence, expected_database_id=ident, timeout=8)
    assert all(saved[k]["state"] == "included" for k in ("capture_key", "attribution_key"))
    source_before, backup_before = _contents(source.parent), _contents(backup.parent)
    source_logical = _logical_state(source)
    assert not any(name.endswith(("-wal", "-journal", "-shm")) for name in source_before)
    calls = []

    def cold(root, now, *, reject=False, crash=False):
        def probe(digest, checkpoint, fenced_source):
            assert fenced_source == source
            with closing(sqlite3.connect((root / "journal.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
                observed, phase = db.execute("SELECT active, phase FROM journal").fetchone()
            if checkpoint == "pre_switch":
                assert (observed, phase) == (OLD, "scheduled") and digest == NEW
            elif checkpoint == "post_switch":
                assert (observed, phase) == (NEW, "switched") and digest == NEW
            elif checkpoint == "rollback":
                assert (observed, phase) == (OLD, "rolling_back") and digest == OLD
            else:
                assert checkpoint == "startup" and observed == digest
            calls.append((checkpoint, digest))
            folder = Path(tempfile.mkdtemp(dir=private / "copies"))
            copied = folder / "a.db"
            restored = recovery_drill.restore_drill(backup, copied, evidence, expected_database_id=ident, timeout=8)
            assert restored["snapshot"] == saved["snapshot"]
            assert len({path.stat().st_ino for path in (source, backup, copied)}) == 3
            before = _contents(folder)
            assert _logical_state(copied) == source_logical

            owners = _pids()
            with _serve(_RELEASES[digest], copied, credential):
                assert _logical_state(copied) == source_logical, "runtime changed restore before HTTP"
                started = _contents(folder)
                started.pop("a.db.service-mode.json.lock", None)
                assert started == before
                # Rehearse a real wire refusal after selection with a failed
                # authentication probe, not a mock replacing process startup.
                if reject and checkpoint == "post_switch":
                    assert _request(secrets.token_urlsafe(32), "/v1/health")[0] == 401
                else:
                    health, payload = _request(credential, "/v1/health")
                    assert health == 200 and payload["engine"] == "Palimpsest"
                    retained = _dispatch(credential, "inspect", id=record_id)
                    assert (retained["id"], retained["content"]) == (record_id, _CONTENT)
            assert _pids() == owners, "candidate fixture left a process in its private namespace"
            after = _contents(folder)
            for suffix in (".capture-key", ".attribution-key"):
                assert before["a.db" + suffix] == after["a.db" + suffix]
            assert _contents(source.parent) == source_before and _contents(backup.parent) == backup_before
            # The context above proves the exact fixture child stopped before
            # reporting a refusal; uncertain exit must instead raise outward.
            if reject and checkpoint == "post_switch":
                raise ProbeRejected("injected post-switch wire refusal")
            if crash and checkpoint == "post_switch":
                # Kill the journal owner after the real candidate ran and was
                # reaped, but before verified success is durably committed.
                os.kill(os.getpid(), signal.SIGKILL)
            return True

        return rehearse_cold_start(root, now=now, quiesced_source=fence(), probe=probe)

    def schedule(root, previous, target):
        result = _run_separate("with CutoverJournal.create(sys.argv[1], sys.argv[2]) as j:\n"
                               " print(j.schedule(sys.argv[3], not_before=10))", root, previous, target)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    root = private / "success"
    assert schedule(root, OLD, NEW) == b"True"
    assert cold(root, 9) == {"status": "started", "active": OLD}
    assert calls[-1:] == [("startup", OLD)]
    assert cold(root, 10) == {"status": "updated", "active": NEW}
    assert calls[-2:] == [("pre_switch", NEW), ("post_switch", NEW)]
    with CutoverJournal.open(root) as journal:
        assert journal.state()["phase"] == "idle"
        assert not journal.schedule(NEW, not_before=10)
    assert cold(root, 11) == {"status": "started", "active": NEW}
    assert calls[-1:] == [("startup", NEW)]

    root = private / "failed-post-switch"
    assert schedule(root, OLD, NEW) == b"True"
    assert cold(root, 10, reject=True) == {"status": "rolled_back", "active": OLD}
    assert calls[-3:] == [("pre_switch", NEW), ("post_switch", NEW), ("rollback", OLD)]
    assert cold(root, 11) == {"status": "started", "active": OLD}

    root = private / "after-crash"
    assert schedule(root, OLD, NEW) == b"True"
    pid = os.fork()  # Single-threaded fixture; the child opens its own journal lease.
    if pid == 0:
        try:
            cold(root, 10, crash=True)
        except BaseException:
            import traceback
            traceback.print_exc()
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == -signal.SIGKILL
    with CutoverJournal.open(root) as journal:
        assert (journal.state()["phase"], journal.state()["active"]) == ("switched", NEW)
    count = len(calls)
    assert cold(root, 11) == {"status": "rolled_back", "active": OLD}
    assert calls[count:] == [("rollback", OLD)]
    assert _contents(source.parent) == source_before and _contents(backup.parent) == backup_before
    print(json.dumps({"scheduled_cold_start": True, "update_no_op": True, "failed_post_switch_rolled_back": True,
                      "sigkill_recovered_previous_runtime": True, "source_and_backup_unchanged": True,
                      "exact_retained_record": True}))


if __name__ == "__main__":
    main()
