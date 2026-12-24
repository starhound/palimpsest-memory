"""Incremental, policy-gated materialization of derived cognition for one working set.

Everything here is derived only from the exact, twice-verified records of a bound
working set and from times the source stored with those records. Nothing is
invented: a record with no usable stored time gets no timeline fact, event or
transition (it is ledgered as skipped with a reason); procedures and outcomes are
taken only from records whose content is an explicit, schema-tagged JSON document
(``cognition-procedure-v1`` / ``cognition-outcome-v1``) and are validated by
``cog_practice`` itself. Free text is never turned into a procedure.

Each working set owns a private SQLite file, so sets cannot see one another and
deleting the file is a complete, atomic purge. A ledger of ``(record, revision,
stage)`` makes each pass bounded and resumable after a crash, and makes replays
no-ops. One pass is one transaction: it commits fully or not at all.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from palimpsest.domains.cognition import cog_episodes, cog_practice, cog_router, cog_timeline

PROCEDURE_SCHEMA = "cognition-procedure-v1"
OUTCOME_SCHEMA = "cognition-outcome-v1"
_FEATURES = ("timeline", "episodes", "practice", "transitions", "prefetch")
_PRACTICE_KEYS = {PROCEDURE_SCHEMA: {"schema", "procedure_id", "version", "procedure"},
                  OUTCOME_SCHEMA: {"schema", "procedure_id", "version", "observation"}}
_FILE = re.compile(r"mat-[0-9a-f]{32}\.db\Z")


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z")


@dataclass(frozen=True)
class Features:
    """Which derivations an operator authorized. All default to off."""

    timeline: bool = False
    episodes: bool = False
    practice: bool = False
    transitions: bool = False
    prefetch: bool = False

    def any(self) -> bool:
        return any(getattr(self, name) for name in _FEATURES)


def file_name(set_id: str) -> str:
    return "mat-" + hashlib.sha256(set_id.encode()).hexdigest()[:32] + ".db"


class Materializer:
    """Per-set derived-state files in the private engine state directory."""

    def __init__(self, directory: str | os.PathLike, *, warm: Callable[..., None] | None = None):
        self.directory = Path(directory)
        self.warm = warm  # trusted host cache warmer: (scope, session, ref, ttl_seconds)

    # -- files -------------------------------------------------------------------------
    def _open(self, set_id: str) -> sqlite3.Connection:
        from palimpsest.domains.cognition.engine_lifecycle import open_private_db
        return open_private_db(self.directory, file_name(set_id))

    def _path(self, set_id: str) -> Path:
        return self.directory / file_name(set_id)

    def exists(self, set_id: str) -> bool:
        return self._path(set_id).exists()

    def purge(self, set_id: str) -> bool:
        """Delete every derived artifact for the set. Idempotent."""
        return self._unlink(self._path(set_id))

    @staticmethod
    def _unlink(path: Path) -> bool:
        removed = False
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                os.unlink(str(path) + suffix)
                removed = True
            except FileNotFoundError:
                pass
        return removed

    def sweep(self, live_set_ids: set[str]) -> list[str]:
        """Remove derived files whose set is no longer registered (crash leftovers)."""
        keep = {file_name(s) for s in live_set_ids}
        removed = []
        try:
            entries = sorted(os.listdir(self.directory))
        except FileNotFoundError:
            return removed
        for name in entries:
            if _FILE.fullmatch(name) and name not in keep:
                self._unlink(self.directory / name)
                removed.append(name)
        return removed

    # -- reads (counts only, never content) --------------------------------------------
    def summary(self, set_id: str) -> dict[str, Any]:
        if not self.exists(set_id):
            return {"ledger": {}}
        db = self._open(set_id)
        try:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='cog_mat_ledger'").fetchone():
                return {"ledger": {}}
            counts: dict[str, dict[str, int]] = {}
            for stage, status, n in db.execute(
                    "SELECT stage, status, COUNT(*) FROM cog_mat_ledger GROUP BY stage, status "
                    "ORDER BY stage, status"):
                counts.setdefault(stage, {})[status] = n
            return {"ledger": counts}
        finally:
            db.close()

    # -- one bounded pass --------------------------------------------------------------
    def sync(self, set_id: str, *, generation: int, scope: tuple[str, str, str],
             items: list[dict[str, Any]], times: dict[str, dict[str, Any]],
             features: Features, now: float, limit: int, min_support: int = 2) -> dict[str, Any]:
        """Apply at most ``limit`` not-yet-materialized records. ``items`` are exact live rows."""
        db = self._open(set_id)
        try:
            self._init(db, set_id, generation, scope)
            db.execute("BEGIN IMMEDIATE")
            try:
                report = self._pass(db, set_id, scope, items, times, features, now, limit, min_support)
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            return report
        finally:
            db.close()

    @staticmethod
    def _init(db: sqlite3.Connection, set_id: str, generation: int, scope: tuple[str, ...]) -> None:
        db.executescript(
            "CREATE TABLE IF NOT EXISTS cog_mat_meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS cog_mat_ledger(rec_id TEXT NOT NULL, revision TEXT NOT NULL,"
            " stage TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY(rec_id, revision, stage));")
        identity = json.dumps([set_id, generation, list(scope)])
        row = db.execute("SELECT v FROM cog_mat_meta WHERE k='identity'").fetchone()
        if row is not None and row[0] != identity:
            raise PermissionError("derived state belongs to a different set generation or scope")
        if row is None:
            db.execute("INSERT INTO cog_mat_meta VALUES('identity', ?)", (identity,))

    def _pass(self, db, set_id, scope, items, times, features, now, limit, min_support):
        records = [{"id": r["id"], "revision": r["revision"], "content": r["content"]} for r in items]
        done = {(a, b, c) for a, b, c in db.execute("SELECT rec_id, revision, stage FROM cog_mat_ledger")}
        stamp = _iso(now)
        report: dict[str, Any] = {"status": "ok", "applied": 0, "skipped": [], "pending": 0,
                                  "transitions": 0, "prefetch": 0}

        def mark(rec, stage, status):
            db.execute("INSERT OR REPLACE INTO cog_mat_ledger VALUES(?,?,?,?)",
                       (rec["id"], rec["revision"], stage, status))
            done.add((rec["id"], rec["revision"], stage))
            if status != "done":
                report["skipped"].append({"id_digest": _digest(rec["id"])[:16], "stage": stage,
                                          "reason": status})

        def when(rec):
            """Stored (occurred_at, expires_at) in UTC ISO, or None. Never guessed."""
            raw = times.get(rec["id"])
            if not isinstance(raw, dict):
                return None
            try:
                start = cog_timeline._time(raw.get("occurred_at"))
                end = raw.get("expires_at")
                end = cog_timeline._time(end) if end is not None else None
            except (ValueError, TypeError):
                return None
            return start, (end if end and end > start else None)

        def practice_doc(rec):
            try:
                doc = json.loads(rec["content"])
            except ValueError:
                return None
            if (isinstance(doc, dict) and doc.get("schema") in _PRACTICE_KEYS
                    and set(doc) == _PRACTICE_KEYS[doc["schema"]]):
                return doc
            return None

        # Procedures strictly before outcomes; outcomes wait while any procedure is pending.
        order = sorted(range(len(records)), key=lambda i: (
            0 if (features.practice and (practice_doc(records[i]) or {}).get("schema") == PROCEDURE_SCHEMA)
            else 2 if (features.practice and (practice_doc(records[i]) or {}).get("schema") == OUTCOME_SCHEMA)
            else 1, i))

        def stages(rec):
            plan = []
            if features.timeline:
                plan.append("timeline")
            if features.episodes:
                plan.append("event")
            if features.practice and practice_doc(rec):
                plan.append("practice")
            return [s for s in plan if (rec["id"], rec["revision"], s) not in done]

        procedures_pending = any(
            "practice" in stages(records[i]) for i in order
            if (practice_doc(records[i]) or {}).get("schema") == PROCEDURE_SCHEMA)
        budget = limit
        appended: list[dict[str, Any]] = []
        for i in order:
            rec = records[i]
            todo = stages(rec)
            if not todo or budget <= 0:
                continue
            doc = practice_doc(rec)
            if "practice" in todo and doc and doc["schema"] == OUTCOME_SCHEMA and procedures_pending:
                todo = [s for s in todo if s != "practice"]
                if not todo:
                    continue
            budget -= 1
            report["applied"] += 1
            span = when(rec)
            ref = {"id": rec["id"], "revision": rec["revision"]}
            for stage in todo:
                if stage in ("timeline", "event") and span is None:
                    mark(rec, stage, "skipped:no_stored_time")
                elif stage == "timeline":
                    key = "rec:" + rec["id"]
                    current = db.execute(
                        "SELECT MAX(revision) FROM cog_timeline_facts WHERE namespace=? AND workspace=? "
                        "AND principal=? AND fact_key=?", scope + (key,)).fetchone()[0] \
                        if db.execute("SELECT 1 FROM sqlite_master WHERE name='cog_timeline_facts'").fetchone() \
                        else None
                    cog_timeline.dispatch(
                        db, scope, "put",
                        {"key": key, "value": ref, "valid_from": span[0], "valid_to": span[1],
                         "expected_revision": current}, clock=lambda: stamp)
                    mark(rec, stage, "done")
                elif stage == "event":
                    appended.append({
                        "event_id": "cogev-" + _digest(set_id, rec["id"], rec["revision"])[:40],
                        "episode_key": "set:" + set_id, "ref": ref, "occurred_at": span[0],
                        "expires_at": span[1]})
                    mark(rec, stage, "done")
                elif stage == "practice":
                    self._practice(db, scope, records, rec, doc, mark)
        if appended:
            cog_episodes.dispatch(db, scope, "event_append",
                                  {"records": records, "events": appended, "as_of": stamp})
            cog_episodes.dispatch(db, scope, "rebuild", {"records": records, "as_of": stamp})
        if features.transitions:
            report["transitions"] = self._transitions(db, scope, set_id, records, when, done, mark,
                                                      features)
        if features.prefetch and self.warm is not None:
            report["prefetch"] = self._prefetch(db, scope, set_id, records, when, done, min_support,
                                                features)
        report["pending"] = sum(1 for rec in records if stages(rec))
        return report

    @staticmethod
    def _practice(db, scope, records, rec, doc, mark):
        base = {"procedure_id": doc["procedure_id"], "version": doc["version"], "records": records}
        live = {r["id"]: r["revision"] for r in records}
        body_key = "procedure" if doc["schema"] == PROCEDURE_SCHEMA else "observation"
        body = doc[body_key]
        try:
            # A document cites evidence by id; the pinned, verified revision is attached here.
            # An id that is not in this working set is refused, never looked up elsewhere.
            ids = body.get("ref_ids") if isinstance(body, dict) else None
            if (not isinstance(ids, list) or not ids
                    or not all(isinstance(i, str) and i in live for i in ids)):
                mark(rec, "practice", "skipped:ref_not_pinned")
                return
            body = {**{k: v for k, v in body.items() if k != "ref_ids"},
                    "refs": [{"id": i, "revision": live[i]} for i in ids]}
            if doc["schema"] == PROCEDURE_SCHEMA:
                result = cog_practice.dispatch(db, scope, "put_procedure", dict(base, procedure=body))
            else:
                result = cog_practice.dispatch(db, scope, "record_outcome", dict(base, observation=body))
        except Exception:  # a malformed document is skipped, never repaired or guessed
            result = {"status": "error", "code": "exception"}
        status = result.get("status")
        if status in ("created", "unchanged", "recorded", "ok", "duplicate"):
            mark(rec, "practice", "done")
        else:
            mark(rec, "practice", "skipped:" + str(result.get("error") or result.get("code") or status))

    @staticmethod
    def _timeline_order(records, when, done, features):
        """Time-ordered records, only once every timed record is fully applied.

        Adjacency is only a fact once the whole pinned set is in; before that, a later
        record could sort between two earlier ones and a recorded pair would be false.
        """
        stages = (["timeline"] if features.timeline else []) + (["event"] if features.episodes else [])
        timed = [(when(rec), rec) for rec in records]
        timed = [(span[0], rec["id"], rec) for span, rec in timed if span]
        if any((rec["id"], rec["revision"], st) not in done for _, _, rec in timed for st in stages):
            return []
        timed.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in timed]

    def _transitions(self, db, scope, set_id, records, when, done, mark, features) -> int:
        """Observed order of events in this set: each consecutive pair is one transition."""
        ordered = self._timeline_order(records, when, done, features)
        count = 0
        for prev, cur in zip(ordered, ordered[1:]):
            if (cur["id"], cur["revision"], "transition") in done:
                continue
            result = cog_router.dispatch(db, scope, "transition", {
                "records": records, "session": "set:" + set_id, "confirmed": True,
                "source": {"id": prev["id"], "revision": prev["revision"]},
                "target": {"id": cur["id"], "revision": cur["revision"]},
                "event_id": "cogtr-" + _digest(set_id, prev["id"], prev["revision"], cur["id"],
                                               cur["revision"])[:40]})
            mark(cur, "transition", "done")
            count += 1 if result.get("changed") else 0
        return count

    def _prefetch(self, db, scope, set_id, records, when, done, min_support, features) -> int:
        ordered = self._timeline_order(records, when, done, features)
        if not ordered or self.warm is None:
            return 0
        last, emitted, warm = ordered[-1], [], self.warm

        def cache(sc, session, ref, ttl):
            warm(sc, session, ref, ttl)
            emitted.append(ref)

        cog_router.warm(db, scope, {
            "records": records, "session": "set:" + set_id, "min_support": min_support,
            "source": {"id": last["id"], "revision": last["revision"]}}, cache)
        return len(emitted)
