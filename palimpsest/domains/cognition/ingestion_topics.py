"""Opt-in lexical ingestion hints that remain pending and non-authoritative.

This module deliberately does not install Store hooks or persist derived text.
Callers pass the result of a committed ``Store.remember`` and receive an
in-memory proposal bound to that exact record, source, revision, and scope.
Every later use must call :func:`revalidate_ingestion_proposal` again.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from itertools import islice
from typing import Any

from palimpsest.domains.retrieval.temporal import instant_value
from palimpsest.domains.storage.security import Principal
from palimpsest.redaction import redact

_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_+#-]{2,}")
# Count declarations even where their position prevents a full label match.
# Casing does not distinguish a name from prose. Treat a common compound
# followed by a word as an adjective; a standalone "Project-Wide." is a label.
_PROJECT_PREFIX = r"project(?!-(?:specific|wide|based|related|level)[ 	]+\w)[ 	]*"
_PROJECT_MARKER = re.compile(rf"(?i)\b{_PROJECT_PREFIX}[:#\u2013\u2014-]")
_PROJECT = re.compile(
    rf"(?im)(?:^|(?<=\.))[ \t]*{_PROJECT_PREFIX}[:#-][ \t]*"
    r"(?P<name>[A-Z][A-Za-z0-9_-]*(?:[ \t]+[A-Z0-9][A-Za-z0-9_-]*){0,2})"
    r"(?=\s*(?:\.|$))"
)
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "he",
        "her",
        "here",
        "hers",
        "him",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "may",
        "might",
        "more",
        "most",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "out",
        "over",
        "she",
        "should",
        "so",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "to",
        "too",
        "under",
        "up",
        "us",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "will",
        "with",
        "would",
        "you",
        "your",
        "after",
        "before",
        "around",
        "across",
        "about",
        "between",
        "during",
        "each",
        "other",
        "some",
        "such",
        "through",
        "while",
        "project",
    }
)


@dataclass(frozen=True)
class RelationshipHint:
    left: str
    right: str
    relation: str = "co-mentioned"
    uncertainty: str = "co-occurrence-does-not-establish-a-relationship"


@dataclass(frozen=True)
class IngestionTopicProposal:
    record_id: str
    revision: int
    source: str
    namespace: str
    workspace: str
    visibility: str
    owner_agent: str | None
    owner_deployment: str | None
    project: str | None
    topics: tuple[str, ...]
    relationships: tuple[RelationshipHint, ...]
    status: str
    recallable: bool
    uncertainty: tuple[str, ...]
    abstention_reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Keep this text-derived metadata under the same access policy as its source."""
        return asdict(self)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _permitted(db, store, principal):
    if principal is None:
        return True  # Local ownerless records only; see _current_proposal.
    if not isinstance(principal, Principal) or principal.workspace != store.workspace:
        return False
    # A previously admitted Principal can outlive its credential. Read both
    # membership and revocation in the same snapshot as the source record.
    return (
        db.execute(
            """SELECT 1 FROM principals p JOIN credentials c ON c.principal_id=p.id
            JOIN principal_workspaces w ON w.principal_id=p.id
            WHERE p.id=? AND p.agent=? AND p.deployment=? AND p.role=?
            AND p.revoked_at IS NULL AND c.id=? AND c.revoked_at IS NULL
            AND w.workspace=?""",
            (
                principal.principal_id,
                principal.agent,
                principal.deployment,
                principal.role,
                principal.credential_id,
                store.workspace,
            ),
        ).fetchone()
        is not None
    )


def _revision(store, db, row, principal):
    # Cap the cost of a long or damaged correction chain; never guess an ordinal.
    seen = {row["id"]}
    while row["parent_id"] is not None:
        if row["parent_id"] in seen or len(seen) >= 32:
            return None
        row = store._get(db, row["parent_id"], principal=principal)
        seen.add(row["id"])
    return len(seen)


def _is_currently_eligible(
    store: Any, snapshot: dict[str, Any], *, as_of: datetime
) -> bool:
    if snapshot.get("namespace") != getattr(store, "namespace", None) or snapshot.get(
        "workspace"
    ) != getattr(store, "workspace", None):
        return False
    if (
        snapshot.get("status") != "active"
        or snapshot.get("source_revision_state", "current") != "current"
        or snapshot.get("stale_status", "current") not in {"current", "revalidated"}
    ):
        return False
    if (
        snapshot.get("memory_type") == "preference"
        and snapshot.get("preference_state") != "active"
    ):
        return False
    if snapshot.get("source") == "canary" or snapshot.get("category") in {
        "secret",
        "prompt_injection",
        "do_not_remember",
        "deleted",
        "query_negative",
    }:
        return False
    if snapshot.get("conflict_status") not in (None, "resolved_winner"):
        return False

    # Use the Store's integer UTC keys, including date-only and naive legacy
    # timestamps. Both validity and retention intervals exclude the end.
    at = instant_value(as_of.isoformat())
    valid_from = instant_value(snapshot.get("t_valid"))
    valid_until_raw = snapshot.get("t_invalid")
    valid_until = instant_value(valid_until_raw)
    if (
        at is None
        or valid_from is None
        or valid_from > at
        or (valid_until_raw is not None and valid_until is None)
        or (valid_until is not None and valid_until <= at)
    ):
        return False

    # The retention read shares the exact record's validated snapshot.
    try:
        with store.read_connection() as db:
            row = db.execute(
                "SELECT expires_at FROM retention WHERE fact_id=?",
                (snapshot.get("id"),),
            ).fetchone()
    except (AttributeError, TypeError, sqlite3.Error):
        return False
    if row is None or row["expires_at"] is None:
        return True
    expires_at = instant_value(row["expires_at"])
    return expires_at is not None and expires_at > at


def _topics(content: str, project: str | None) -> tuple[str, ...]:
    project_terms = {word.casefold() for word in _TOKEN.findall(project or "")}
    counts = Counter()
    first_seen = {}
    for index, match in enumerate(_TOKEN.finditer(content)):
        word = match.group(0).casefold()
        if word in _STOPWORDS or word in project_terms:
            continue
        counts[word] += 1
        first_seen.setdefault(word, index)
    # These are lexical anchors, not normalized topic labels or a trained model.
    ranked = sorted(counts, key=lambda word: (-counts[word], first_seen[word]))
    return tuple(ranked[:5])


def _relationships(entities: Any, content: str) -> tuple[RelationshipHint, ...]:
    if not isinstance(entities, list):
        return ()
    folded = content.casefold()
    selected = []
    seen = set()
    for entity in entities:
        if not isinstance(entity, str) or not entity.strip():
            continue
        normalized = entity.strip()
        key = normalized.casefold()
        if key in seen or not re.search(
            r"(?<!\w)" + re.escape(key) + r"(?!\w)", folded
        ):
            continue
        seen.add(key)
        selected.append(normalized)
    hints = []
    for index, left in enumerate(selected):
        for right in selected[index + 1 :]:
            hints.append(RelationshipHint(left, right))
            if len(hints) == 8:
                return tuple(hints)
    return tuple(hints)


def _read_source(store, db, record_id, principal, accepted):
    # Use the Store's current ACL and source-revision checks. Unlike inspect,
    # do not collect an unbounded history or arbitrary caller entity list.
    row = store._get(db, record_id, principal=principal)
    owner = row["owner_agent"], row["owner_deployment"]
    if principal is None:
        if owner != (None, None) or row["visibility"] not in {
            "global",
            "workspace",
        }:
            return None
    elif owner != (principal.agent, principal.deployment):
        return None
    if accepted is not None:
        binding = (
            "namespace",
            "workspace",
            "content",
            "source",
            "visibility",
            "owner_agent",
            "owner_deployment",
            "status",
            "category",
            "memory_type",
            "parent_id",
            "t_valid",
        )
        if any(k not in accepted or accepted[k] != row[k] for k in binding):
            return None
    content = row["content"]
    if (
        not content
        or len(content) > 8192
        or len(row["source"]) > 256
        or redact(content)[1]
        or redact(row["source"])[1]
    ):
        return None
    revision = _revision(store, db, row, principal)
    if revision is None:
        return None
    entities = [
        r[0]
        for r in db.execute(
            "SELECT entity_name FROM memory_entities WHERE memory_id=? ORDER BY entity_name LIMIT 33",
            (record_id,),
        )
    ]
    if len(entities) > 32 or any(len(e) > 128 for e in entities):
        return None

    return row, revision, entities


def _snapshots(store, record_ids, principal, accepted=None):
    """Read the batch at one fresh SQLite snapshot and one eligibility time."""
    if (
        getattr(store, "_protected_review", False)
        or getattr(store, "_schema_bootstrap", False)
        or getattr(store._transaction_state, "connection", None) is not None
        or getattr(store._session_state(), "db", None) is not None
    ):
        return {}
    with store.read_session(), store.read_connection() as db:
        if not _permitted(db, store, principal):
            return {}
        sources = {}
        for record_id in record_ids:
            try:
                source = _read_source(store, db, record_id, principal, accepted)
            except (PermissionError, ValueError):
                # Missing or inaccessible handles do not disqualify other IDs.
                continue
            if source is not None:
                sources[record_id] = source
        cutoff = _now()
        return {
            key: source
            for key, source in sources.items()
            if _is_currently_eligible(store, source[0], as_of=cutoff)
        }


def _current_proposal(store, record_id, principal, accepted=None):
    if not isinstance(record_id, str) or not record_id:
        return None
    initial = _snapshots(store, (record_id,), principal, accepted).get(record_id)
    if initial is None:
        return None
    proposal = _infer_proposal(record_id, initial)
    if _snapshots(store, (record_id,), principal, accepted).get(record_id) != initial:
        return None
    return proposal


def _infer_proposal(record_id, initial):
    row, revision, entities = initial
    content = row["content"]
    labels = list(_PROJECT.finditer(content))
    project = labels[0].group("name") if len(labels) == 1 else None
    topics = _topics(content, project)
    relationships = _relationships(entities, content)
    reason = None
    if (
        len(labels) > 1
        or len(_PROJECT_MARKER.findall(content)) != len(labels)
        or (
            project
            and (
                len(project) > 96
                or any(word.casefold() in {"and", "or"} for word in project.split())
            )
        )
    ):
        reason = "ambiguous_project"
    elif not project and len(topics) < 3 and not relationships:
        reason = "insufficient_independent_lexical_evidence"
    if reason:
        project, topics, relationships = None, (), ()
    return IngestionTopicProposal(
        record_id=record_id,
        revision=revision,
        source=row["source"],
        namespace=row["namespace"],
        workspace=row["workspace"],
        visibility=row["visibility"],
        owner_agent=row["owner_agent"],
        owner_deployment=row["owner_deployment"],
        project=project,
        topics=topics,
        relationships=relationships,
        status="abstained" if reason else "pending",
        recallable=False,
        uncertainty=(
            "lexical-only",
            "unreviewed",
            *(("relationship-is-co-mention-only",) if relationships else ()),
        ),
        abstention_reason=reason,
    )


def derive_ingestion_topics(
    store: Any,
    accepted_record: dict[str, Any],
    *,
    enabled: bool = False,
    principal=None,
) -> IngestionTopicProposal | None:
    """Project an exact committed record; never admit a caller's own labels as evidence."""
    if enabled is not True or not isinstance(accepted_record, dict):
        return None
    if any(accepted_record.get(k) for k in ("topics", "tags", "project")):
        return None
    try:
        return _current_proposal(
            store, accepted_record.get("id"), principal, accepted_record
        )
    except (
        AttributeError,
        KeyError,
        PermissionError,
        TypeError,
        ValueError,
        sqlite3.Error,
    ):
        return None


_MAX_REBUILD_IDS = 32
_MAX_REBUILD_ID_BYTES = 256


def rebuild_ingestion_topic_proposals(
    store: Any,
    source_ids: Any,
    *,
    enabled: bool = False,
    principal=None,
) -> tuple[IngestionTopicProposal, ...]:
    """Recompute pending proposals from a bounded, explicit set of source IDs.

    IDs are only candidate handles: every proposal is rebuilt from an authorized
    fresh Store snapshot. This helper never searches, persists, or promotes hints.
    """
    if type(source_ids) not in (list, tuple, set, frozenset):
        raise ValueError("source_ids must be a bounded list, tuple, or set")
    # Bound the actual snapshot, even if a caller mutates a list concurrently.
    ids = tuple(islice(source_ids, _MAX_REBUILD_IDS + 1))
    if not ids or len(ids) > _MAX_REBUILD_IDS:
        raise ValueError("source_ids must contain between 1 and 32 IDs")
    if any(type(record_id) is not str for record_id in ids):
        raise ValueError("source IDs must be strings")
    try:
        valid_ids = all(
            len(record_id) <= _MAX_REBUILD_ID_BYTES
            and record_id.strip()
            and len(record_id.encode("utf-8")) <= _MAX_REBUILD_ID_BYTES
            for record_id in ids
        )
    except UnicodeEncodeError:
        valid_ids = False
    if not valid_ids or len(set(ids)) != len(ids):
        raise ValueError("source IDs must be unique, non-empty, and at most 256 bytes")
    if enabled is not True:
        return ()

    try:
        initial = _snapshots(store, ids, principal)
        proposals = [_infer_proposal(key, source) for key, source in initial.items()]
        # Finish *all* inference before opening the final read. Recomputing each
        # proposal separately here could expose an earlier result after the
        # reader was revoked while processing a later member of the batch.
        pending = [p for p in proposals if p.status == "pending"]
        if not pending:
            return ()
        current = _snapshots(store, [p.record_id for p in pending], principal)
        return tuple(
            p for p in pending if current.get(p.record_id) == initial[p.record_id]
        )
    except (
        AttributeError,
        KeyError,
        PermissionError,
        TypeError,
        ValueError,
        sqlite3.Error,
    ):
        return ()


def revalidate_ingestion_proposal(
    store: Any, proposal: IngestionTopicProposal, *, principal=None
) -> bool:
    """Recompute from the current authorized source, including all hint values."""
    if (
        not isinstance(proposal, IngestionTopicProposal)
        or proposal.status != "pending"
        or proposal.recallable is not False
        or type(proposal.revision) is not int
        or proposal.namespace != getattr(store, "namespace", None)
        or proposal.workspace != getattr(store, "workspace", None)
    ):
        return False
    try:
        return _current_proposal(store, proposal.record_id, principal) == proposal
    except (
        AttributeError,
        KeyError,
        PermissionError,
        TypeError,
        ValueError,
        sqlite3.Error,
    ):
        return False
