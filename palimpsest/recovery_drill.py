"""Read-only-source SQLite backups and evidence-checked restore drills.

Operator entry point: python -m palimpsest.recovery_drill --help.
This module deliberately never constructs Store (which can migrate a database).
"""
import argparse
import fcntl
import hashlib
import hmac
import io
import json
import math
import os
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .audit import canonical

VERSION = "palimpsest-recovery-v4"
SIDECARS = ("-wal", "-shm", "-journal")
CAPTURE_KEY = ".capture-key"
ATTRIBUTION_KEY = ".attribution-key"
ROLLBACK_READER_COMMIT = "1b33236c6846030cd3d62ede7a22f308afe0a00e"
MAX_READER_ARCHIVE = 32 * 1024 * 1024


def _key_path(path, suffix=CAPTURE_KEY):
    return Path(str(path) + suffix)


def _capture_key(db, path):
    """Read an existing private key only; never generate or repair one.

    The shared nonblocking lock coordinates with capture's exclusive key lock.
    The database snapshot decides whether a missing key is safe.
    """
    keyed = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_turns'").fetchone()
    required = keyed and db.execute(
        "SELECT 1 FROM source_turns WHERE content_hash LIKE 'hmac-sha256-v1:%' LIMIT 1").fetchone()
    return _read_key(path, CAPTURE_KEY, required)


def _attribution_key(db, path):
    # Match the writer's conservative existing-v2-history check. Legacy raw
    # query rows alone do not require a key; never rewrite/adopt their IDs.
    keyed = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attribution_events'").fetchone()
    required = keyed and db.execute(
        "SELECT 1 FROM attribution_events WHERE query LIKE ? LIMIT 1",
        ('%retrieval-attribution-v2%',)).fetchone()
    return _read_key(path, ATTRIBUTION_KEY, required)


def _read_key(path, suffix, required):
    """Read stable private sidecars under the corresponding writer's lock."""
    try:
        fd = os.open(_key_path(path, suffix), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if required:
            raise ValueError(suffix + " required by snapshot is missing") from None
        return None
    with os.fdopen(fd, "rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError(suffix + " must be private, owned and singly linked")
        key = stream.read(33)
        if len(key) != 32:
            raise ValueError("invalid " + suffix + " length")
        return key


def _key_evidence(key, database_digest, suffix=CAPTURE_KEY):
    # A per-artifact binding, not key bytes or a reusable bare key fingerprint.
    return {"state": "absent"} if key is None else {
        "state": "included", "binding": hmac.new(
            key, (b"palimpsest-recovery-key-v1\0" if suffix == CAPTURE_KEY else
                  b"palimpsest-recovery-attribution-key-v1\0") + database_digest.encode(),
            hashlib.sha256).hexdigest()}


def _stage_key(directory, key, destination, suffix=CAPTURE_KEY):
    if key is None:
        return []
    staged = Path(directory) / suffix.lstrip('.')
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(key)
    return [(staged, _key_path(destination, suffix))]


def _json(value):
    return canonical(value).decode("utf-8")


def _digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def _regular(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("source/evidence must be a regular file, not a symlink")


def _new_path(path):
    parent = path.parent
    info = parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise PermissionError("output parent must be owned by this user and mode 0700")
    for candidate in (path, *(Path(str(path) + suffix) for suffix in SIDECARS)):
        if os.path.lexists(candidate):
            raise FileExistsError(str(candidate))


def _deadline(timeout):
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be finite and positive")
    end = time.monotonic() + timeout

    def check(*_):
        if time.monotonic() >= end:
            raise TimeoutError("recovery operation exceeded timeout")
    def remaining():
        value = end - time.monotonic()
        if value <= 0:
            raise TimeoutError("recovery operation exceeded timeout")
        return value
    check.remaining = remaining
    return check


def _rollback_input_snapshot(backup, evidence):
    """Return content identities for the immutable backup and required sidecars."""
    _regular(backup)
    _regular(evidence)
    return (
        _digest(backup),
        _digest(evidence),
        *tuple(None if (key := _read_key(backup, suffix, False)) is None
               else hashlib.sha256(key).hexdigest()
               for suffix in (CAPTURE_KEY, ATTRIBUTION_KEY)),
    )


def _connect(path, check):
    # Quote URI metacharacters; never use immutable=1 on a live WAL database.
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.set_progress_handler(lambda: int(_expired(check)), 1000)
    except BaseException:
        # Callers cannot close a connection whose setup never returned it.
        db.close()
        raise
    return db


def _expired(check):
    try:
        check()
        return False
    except TimeoutError:
        return True


def _identifier(name):
    return '"' + name.replace('"', '""') + '"'


def _inventory(db, expected_database_id):
    integrity = [row[0] for row in db.execute("PRAGMA integrity_check")]
    if integrity != ["ok"]:
        raise ValueError("database failed integrity check")
    meta = dict(db.execute("SELECT key,value FROM schema_meta"))
    if (not expected_database_id or meta.get("database_id") != expected_database_id
            or not meta.get("schema_version") or not meta.get("migration_id")):
        raise ValueError("database identity/schema metadata mismatch")
    schema = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master "
                        "ORDER BY type,name").fetchall()
    tables = [row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*' ORDER BY name")]
    if not {"memories", "documents"}.issubset(tables):
        raise ValueError("required Palimpsest tables missing")
    counts, scopes, bsc_recovery = {}, {}, {}
    # Commit complete derived/replay state, not merely counts. SQLite integrity
    # does not detect a valid same-count vector or receipt substitution during
    # staging. Absent optional tables remain distinct from present empty ones.
    committed_tables = {
        "bsc_projections", "bsc_source_bindings_v1", "native_bsc_projection",
        "native_bsa_projection", "native_bsq_projection", "requests", "audit_events",
        "evidence_revision_attestations",
    }
    for table in tables:
        ident = _identifier(table)
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({ident})")}
        counts[table] = db.execute(f"SELECT COUNT(*) FROM {ident}").fetchone()[0]
        if table in committed_tables:
            digest = hashlib.sha256()
            # Fixed schema-order columns and SQLite's complete typed row order
            # make this independent of rowid/insertion order. Stream rows; BLOBs
            # are hashed separately rather than hex-expanded or published.
            order = ",".join(str(i + 1) for i in range(len(columns)))
            for row in db.execute(f"SELECT * FROM {ident} ORDER BY {order}"):
                values = [
                    ["blob-sha256", hashlib.sha256(value).hexdigest()]
                    if isinstance(value, bytes) else [type(value).__name__, value]
                    for value in row
                ]
                digest.update((_json(values) + "\n").encode("utf-8"))
            bsc_recovery[table] = digest.hexdigest()
        if {"namespace", "workspace"}.issubset(columns):
            group = "namespace,workspace" + (",status" if "status" in columns else "")
            scopes[table] = db.execute(
                f"SELECT {group},COUNT(*) FROM {ident} GROUP BY {group} ORDER BY {group}").fetchall()
    # documents are globally keyed in the existing schema, not tenant-scoped.
    # Hash names so evidence contains no document names or memory text.
    revisions = [{"name_sha256": hashlib.sha256(name.encode()).hexdigest(),
                  "revision": revision, "sha256": digest}
                 for name, revision, digest in db.execute(
                     "SELECT name,revision,sha256 FROM documents ORDER BY name")]
    # Include fact identity/lineage and lifecycle, not just totals. This catches
    # equal-count replacement and correction loss without exposing fact text.
    lineage = hashlib.sha256()
    for row in db.execute("SELECT namespace,workspace,id,parent_id,superseded_by,"
                          "chain_root,status,t_valid,t_invalid,document_name "
                          "FROM memories ORDER BY namespace,workspace,id"):
        lineage.update((_json(row) + "\n").encode())
    return json.loads(_json({"metadata": meta, "schema_sha256": hashlib.sha256(
        _json(schema).encode()).hexdigest(), "table_counts": counts,
        "scoped_counts": scopes, "document_revisions": revisions,
        "memory_lineage_sha256": lineage.hexdigest(),
        "bsc_recovery_payload_sha256": bsc_recovery}))


def _copy(src, destination, check):
    with closing(sqlite3.connect(destination, timeout=0.25)) as dst:
        src.backup(dst, pages=256, progress=check, sleep=0.01)
        # Publish a self-contained artifact, not a DB dependent on staging WAL.
        dst.execute("PRAGMA journal_mode=DELETE")
    check()
    # The caller independently verifies integrity and inventory through a closed
    # read-only connection before publication; no unclosed legacy check handles.
    os.chmod(destination, 0o600)


def _sync_file(path):
    with path.open("rb") as stream:
        os.fsync(stream.fileno())


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(pairs):
    installed = []
    try:
        for staged, target in pairs:
            _new_path(target)
            _sync_file(staged)
            # link is an atomic no-replace publication on the same filesystem.
            info = staged.stat()
            os.link(staged, target)
            installed.append((target, info.st_ino, info.st_dev))
            _sync_directory(target.parent)
    except BaseException:
        for target, inode, device in reversed(installed):
            try:
                info = target.lstat()
                if (info.st_ino, info.st_dev) == (inode, device):
                    target.unlink()
                    _sync_directory(target.parent)
            except OSError:
                # Cleanup is best-effort: preserve the publication failure and
                # still attempt rollback of the other installed artifacts.
                pass
        raise


def _distinct_paths(*paths):
    families = []
    for path in paths:
        family = {os.path.realpath(str(path) + suffix)
                  for suffix in ("", *SIDECARS, CAPTURE_KEY, ATTRIBUTION_KEY,
                                 *(CAPTURE_KEY + s for s in SIDECARS),
                                 *(ATTRIBUTION_KEY + s for s in SIDECARS))}
        if any(family & existing for existing in families):
            raise ValueError("database/evidence paths and their sidecars must be distinct")
        families.append(family)


def _paths(source, destination, evidence):
    source, destination, evidence = (Path(p).absolute() for p in (source, destination, evidence))
    _regular(source)
    _distinct_paths(source, destination, evidence)
    _new_path(destination)
    _new_path(_key_path(destination))
    _new_path(_key_path(destination, ATTRIBUTION_KEY))
    _new_path(evidence)
    return source, destination, evidence


def backup(source, destination, evidence, *, expected_database_id, timeout=60):
    """Create a verified backup and manifest without logical source writes."""
    check = _deadline(timeout)
    source, destination, evidence = _paths(source, destination, evidence)
    with tempfile.TemporaryDirectory(prefix=".recovery-", dir=destination.parent) as directory:
        staged = Path(directory) / "database.sqlite3"
        with closing(_connect(source, check)) as src:
            src.execute("BEGIN")
            expected = _inventory(src, expected_database_id)  # pins the read snapshot
            key = _capture_key(src, source)
            attribution_key = _attribution_key(src, source)
            journal_mode = src.execute("PRAGMA journal_mode").fetchone()[0]
            _copy(src, staged, check)
            with closing(_connect(staged, check)) as restored:
                actual = _inventory(restored, expected_database_id)
            if expected != actual:
                raise ValueError("backup snapshot counts/revisions mismatch")
        report = {"version": VERSION, "operation": "backup", "status": "verified",
                  "created_at": datetime.now(timezone.utc).isoformat(),
                  "database_id": expected_database_id, "source_journal_mode": journal_mode,
                  "sha256": _digest(staged), "snapshot": expected}
        report["capture_key"] = _key_evidence(key, report["sha256"])
        report["attribution_key"] = _key_evidence(attribution_key, report["sha256"], ATTRIBUTION_KEY)
        key_pairs = _stage_key(directory, key, destination)
        key_pairs += _stage_key(directory, attribution_key, destination, ATTRIBUTION_KEY)
        # Evidence may live in another private directory/filesystem.
        with tempfile.TemporaryDirectory(prefix=".recovery-", dir=evidence.parent) as evidence_dir:
            manifest = Path(evidence_dir) / "evidence.json"
            manifest.write_text(_json(report) + "\n", encoding="utf-8")
            os.chmod(manifest, 0o600)
            check()
            _publish([(staged, destination), *key_pairs, (manifest, evidence)])
    return report


def restore_drill(backup_path, destination, evidence, *, expected_database_id, timeout=60):
    """Verify retained evidence and restore into a new, isolated path only.

    evidence is the input manifest; this function does not update it or the backup.
    The returned report can be retained separately by the operator.
    """
    check = _deadline(timeout)
    source, destination, evidence = (Path(p).absolute() for p in (backup_path, destination, evidence))
    _regular(source)
    _regular(evidence)
    _distinct_paths(source, destination, evidence)
    _new_path(destination)
    _new_path(_key_path(destination))
    _new_path(_key_path(destination, ATTRIBUTION_KEY))
    manifest = json.loads(evidence.read_text(encoding="utf-8"))
    if (not isinstance(manifest, dict) or manifest.get("version") != VERSION or manifest.get("operation") != "backup"
            or manifest.get("status") != "verified"
            or manifest.get("database_id") != expected_database_id):
        raise ValueError("backup evidence identity/version mismatch")
    if any(os.path.lexists(str(source) + suffix) for suffix in SIDECARS):
        raise ValueError("backup artifact has unexpected WAL/journal sidecars")
    with tempfile.TemporaryDirectory(prefix=".recovery-", dir=destination.parent) as directory:
        staged = Path(directory) / "database.sqlite3"
        with closing(_connect(source, check)) as src:
            src.execute("BEGIN")
            expected = _inventory(src, expected_database_id)
            if src.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise ValueError("backup artifact must use DELETE journal mode")
            if expected != manifest.get("snapshot") or _digest(source) != manifest.get("sha256"):
                raise ValueError("backup artifact differs from retained evidence")
            key = _capture_key(src, source)
            if _key_evidence(key, manifest["sha256"]) != manifest.get("capture_key"):
                raise ValueError("capture key differs from retained evidence")
            attribution_key = _attribution_key(src, source)
            if _key_evidence(attribution_key, manifest["sha256"], ATTRIBUTION_KEY) != manifest.get("attribution_key"):
                raise ValueError("attribution key differs from retained evidence")
            _copy(src, staged, check)
            with closing(_connect(staged, check)) as restored:
                actual = _inventory(restored, expected_database_id)
            if actual != expected:
                raise ValueError("restore snapshot counts/revisions mismatch")
            restored_digest = _digest(staged)
            check()
            key_pairs = _stage_key(directory, key, destination)
            key_pairs += _stage_key(directory, attribution_key, destination, ATTRIBUTION_KEY)
            _publish([(staged, destination), *key_pairs])
        return {"version": VERSION, "operation": "restore-drill", "status": "verified",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "database_id": expected_database_id, "backup_sha256": manifest["sha256"],
                "restored_sha256": restored_digest, "snapshot": actual,
                "capture_key": manifest["capture_key"],
                "attribution_key": manifest["attribution_key"]}


def rollback_check(backup_path, evidence, *, expected_database_id, timeout=60,
                  repository=None):
    """Run the pinned historical Store reader against a private restored copy.

    This is an admission check only: the live source is never opened by an old
    binary, and the temporary copy is removed regardless of the reader result.
    Missing historical source/runtime prerequisites are reported as unknown.
    """
    check = _deadline(timeout)
    backup_path, evidence = (Path(p).absolute() for p in (backup_path, evidence))
    _regular(backup_path)
    _regular(evidence)
    inputs_before = _rollback_input_snapshot(backup_path, evidence)
    parent = Path(tempfile.mkdtemp(prefix="palimpsest-rollback-"))
    os.chmod(parent, 0o700)
    try:
        restored = parent / "restored.sqlite3"
        restore_report = restore_drill(backup_path, restored, evidence,
                                       expected_database_id=expected_database_id,
                                       timeout=check.remaining())
        checkout = Path(repository).resolve() if repository else Path(__file__).resolve().parents[1]
        env = {"PATH": os.defpath, "HOME": str(parent), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
        try:
            archived = subprocess.run(
                ["git", "-c", f"safe.directory={checkout}", "-C", str(checkout), "archive", "--format=tar",
                 ROLLBACK_READER_COMMIT, "palimpsest", "contracts"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
                timeout=min(check.remaining(), 30), env=env)
        except (OSError, subprocess.TimeoutExpired):
            archived = None
        memory_count = None
        if archived is None or archived.returncode or len(archived.stdout) > MAX_READER_ARCHIVE:
            state = "unknown"
        else:
            source_root = parent / "reader"
            source_root.mkdir(mode=0o700)
            try:
                with tarfile.open(fileobj=io.BytesIO(archived.stdout), mode="r:") as archive:
                    for member in archive.getmembers():
                        target = Path(member.name)
                        if target.is_absolute() or ".." in target.parts or not (member.isfile() or member.isdir()):
                            raise ValueError("unsafe pinned reader archive")
                    for member in archive.getmembers():
                        target = source_root / member.name
                        if member.isdir():
                            target.mkdir(mode=0o700, parents=True, exist_ok=True)
                        else:
                            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                            stream = archive.extractfile(member)
                            if stream is None:
                                raise ValueError("invalid pinned reader archive")
                            with stream, target.open("xb") as output:
                                output.write(stream.read())
            except (tarfile.TarError, OSError, ValueError):
                state = "unknown"
            else:
                script = (
                    "import json,sys\n"
                    "sys.path.insert(0,sys.argv[1])\n"
                    "try:\n"
                    " from palimpsest.store import Store\n"
                    " from palimpsest.schema import SchemaCompatibilityError\n"
                    "except BaseException:\n"
                    " print(json.dumps({'state':'unknown'})); sys.exit(3)\n"
                    "try:\n"
                    " db=Store(sys.argv[2],read_only=True,initialize=False)\n"
                    " with db._connection() as c: n=c.execute('SELECT COUNT(*) FROM memories').fetchone()[0]\n"
                    " print(json.dumps({'state':'readable','memory_count':n}))\n"
                    "except SchemaCompatibilityError:\n"
                    " print(json.dumps({'state':'refused'})); sys.exit(2)\n"
                    "except BaseException:\n"
                    " print(json.dumps({'state':'unknown'})); sys.exit(3)\n")
                # setup-python runtimes can require their private libpython
                # directory even under -I. Keep only this interpreter-owned
                # runtime path, never the caller's wider loader/provider env.
                child_env = dict(env, LD_LIBRARY_PATH=str(Path(sys.base_prefix) / "lib"))
                try:
                    child = subprocess.run(
                        [sys.executable, "-I", "-c", script, str(source_root), str(restored)],
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
                        timeout=min(check.remaining(), 30), env=child_env, cwd=parent)
                except subprocess.TimeoutExpired:
                    state = "unknown"
                else:
                    try:
                        # Accept exactly one bounded, fixed-schema response.
                        if len(child.stdout) > 4096:
                            raise ValueError
                        reply = json.loads(child.stdout.decode("ascii"))
                        if not isinstance(reply, dict):
                            state = "unknown"
                        elif (
                            child.returncode == 0
                            and set(reply) == {"state", "memory_count"}
                            and reply["state"] == "readable"
                        ):
                            state = "readable"
                        elif (
                            child.returncode == 2
                            and set(reply) == {"state"}
                            and reply["state"] == "refused"
                        ):
                            state = "refused"
                        else:
                            state = "unknown"
                        if state == "readable":
                            value = reply.get("memory_count")
                            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                                state = "unknown"
                            else:
                                memory_count = value
                    except (ValueError, KeyError, UnicodeError):
                        state = "unknown"
        check()
        try:
            inputs_unchanged = _rollback_input_snapshot(backup_path, evidence) == inputs_before
        except (OSError, ValueError):
            inputs_unchanged = False
        if not inputs_unchanged:
            state = "unknown"
        old_reader_admission = state
        refusal_reason = None
        # This pinned binary predates exact-source experimental BSC admission.
        # Opening the schema does not establish policy-equivalent rollback. Keep
        # the actual reader result visible, but refuse support for retained rows.
        if (state == "readable"
                and restore_report["snapshot"]["table_counts"].get("bsc_projections", 0)):
            state = "refused"
            refusal_reason = "experimental_bsc_policy_not_supported"
        return {"version": VERSION, "operation": "rollback-check", "status": state,
                "old_reader_admission": old_reader_admission,
                "refusal_reason": refusal_reason,
                "rollback_supported": state == "readable", "reader_commit": ROLLBACK_READER_COMMIT,
                "old_reader_memory_count": memory_count,
                "restored_copy": restore_report["status"],
                "capture_key": {"state": restore_report["capture_key"]["state"]},
                "attribution_key": {"state": restore_report["attribution_key"]["state"]},
                "inputs_unchanged": inputs_unchanged}
    except (subprocess.TimeoutExpired, TimeoutError):
        try:
            inputs_unchanged = _rollback_input_snapshot(backup_path, evidence) == inputs_before
        except (OSError, ValueError):
            inputs_unchanged = False
        return {"version": VERSION, "operation": "rollback-check", "status": "unknown",
                "rollback_supported": False, "reader_commit": ROLLBACK_READER_COMMIT,
                "restored_copy": "unknown", "inputs_unchanged": inputs_unchanged}
    finally:
        import shutil
        shutil.rmtree(parent, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    for operation in ("backup", "restore-drill"):
        command = sub.add_parser(operation)
        command.add_argument("source", type=Path)
        command.add_argument("destination", type=Path)
        command.add_argument("--evidence", type=Path, required=True,
                             help="new backup manifest / retained backup manifest for drill")
        command.add_argument("--expected-database-id", required=True,
                             help="identity from independently trusted operational inventory")
        command.add_argument("--timeout", type=float, default=60)
    rollback = sub.add_parser("rollback-check")
    rollback.add_argument("backup", type=Path)
    rollback.add_argument("--evidence", type=Path, required=True)
    rollback.add_argument("--expected-database-id", required=True)
    rollback.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args(argv)
    operation = backup if args.operation == "backup" else restore_drill
    try:
        if args.operation == "rollback-check":
            report = rollback_check(args.backup, args.evidence,
                                    expected_database_id=args.expected_database_id, timeout=args.timeout)
        else:
            report = operation(args.source, args.destination, args.evidence,
                               expected_database_id=args.expected_database_id, timeout=args.timeout)
    except (OSError, ValueError, sqlite3.Error) as exc:
        # Do not echo SQLite exception details, memory text, SQL, or file contents.
        print(_json({"status": "error", "error": type(exc).__name__,
                     "operation": args.operation}))
        return 1
    print(_json(report))
    if args.operation == "rollback-check" and report["status"] != "readable":
        return 2 if report["status"] == "refused" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
