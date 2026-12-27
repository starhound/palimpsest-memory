"""Opt-in hierarchical episodic consolidation with pattern separation.

This module is a *derived-state* layer. It never stores or owns memory content.
Durable events, episodes and projects reference the caller's live, already
authorized records by ``{id, revision}``. Every read rechecks those references
against the live records supplied by the integration and fails closed: stale,
changed, forgotten, expired, out-of-scope or missing evidence is withheld and
reported, never reconstructed from stored text.

Design rules enforced here:

* Tables are prefixed ``cog_episodes_`` and created idempotently.
* ``dispatch`` never commits, never calls ``executescript``, never changes the
  connection row factory and never executes recalled text. Callers own the
  transaction.
* Scope is a trusted ``(namespace, workspace, principal)`` tuple. Every row and
  every query is scope-bound, so identical ids in another scope are invisible.
* Summaries are extractive: each excerpt is a slice of live content and the
  summary is those excerpts joined. No stored summary exists, so a rebuild or a
  correction cannot resurrect old wording and no fact is promoted.
* Pattern separation reports and preserves near twins, opposite polarity,
  differing dates/versions/numbers and similar-but-distinct entities. Only
  byte-identical normalized text is reported as merge-safe.

Public entry point: :func:`dispatch`. Operations: ``status``, ``inspect``,
``event_append``, ``episode_build``, ``hierarchy_build``, ``rebuild``,
``recall``, ``separate``, ``correct`` and ``forget``. Request/response schemas
and bounds are documented in ``docs/cog_episodes.md``.
"""

from __future__ import annotations

import difflib
import hashlib
import itertools
import json
import re
import sqlite3
import unicodedata
import uuid
from datetime import datetime, timezone

VERSION = "cog-episodes-v1"
SCHEMA_VERSION = "1"

META = "cog_episodes_meta"
EVENTS = "cog_episodes_events"
EPISODES = "cog_episodes_episodes"
EPISODE_EVENTS = "cog_episodes_episode_events"
PROJECTS = "cog_episodes_projects"
PROJECT_EPISODES = "cog_episodes_project_episodes"
TOMBSTONES = "cog_episodes_tombstones"
SUPERSESSIONS = "cog_episodes_supersessions"

MAX_SCOPE_PART = 256
MAX_ID = 256
MAX_KEY = 256
MAX_REASON = 512
MAX_RECORDS = 256
MAX_EVENTS = 64
MAX_KEYS = 64
MAX_CONTENT_BYTES = 32768
MAX_EXCERPT_CHARS = 280
MAX_SUMMARY_CHARS = 640
MAX_UNITS = 32
MAX_PROJECT_UNITS = 8
MAX_EVENTS_PER_UNIT = 32
MAX_PROJECT_EPISODES = 8
MAX_PAIRS = 64
MAX_INTERFERENCE = 8
MAX_FEATURES = 12
MAX_TAG_COUNT = 16
MAX_CITATION_REFS = 64
DEFAULT_SIMILARITY_THRESHOLD = 0.72
CONFLICT_SIMILARITY_FLOOR = 0.5
DEFAULT_EPISODE_LIMIT = 8
DEFAULT_EVENTS_PER_UNIT = 8

_STOPWORDS = frozenset(
    """
    a an the and or but if then than that this these those is are was were be
    been being to of in on at for with by from as it its we you they he she i
    our your their has have had do does did will would should could can may
    might must so such per via into over under after before during also only
    very more most less least up down out off about across between among while
    when where which who whom what how all any each other same own just now
    """.split()
)

# Negation cues are removed from the similarity token set and tracked as
# polarity so an affirmative/negative pair is never merged or averaged away.
_NEGATION_TOKENS = frozenset(
    """
    not no never none without neither nor cannot cant isnt arent wasnt werent
    dont doesnt didnt wont wouldnt shouldnt couldnt hardly barely lacks lacking
    lacks disabled revoked expired false refuserefused
    """.split()
)

_NEGATION_RE = re.compile(
    r"\b(?:not|no|never|none|without|neither|nor|cannot|can't|isn't|aren't|"
    r"wasn't|weren't|don't|doesn't|didn't|won't|wouldn't|shouldn't|couldn't|"
    r"hardly|barely|lacks?|lacking|disabled|revoked|expired|false)\b",
    re.IGNORECASE,
)
_DATE_RE = re.compile(r"(?<!\d)(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|\d{4}/\d{2}/\d{2})(?!\d)")
# A sentence-ending period is punctuation, not another component.
_VERSION_RE = re.compile(r"(?<![\w.])v?(\d+\.\d+(?:\.\d+)*)(?!\w|\.\w)", re.IGNORECASE)
_NUMBER_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?!\w|\.\w)")
_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
_CAPITALIZED_RE = re.compile(r"\b[A-Z][^\W\d_]*")
_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")

_ANTONYMS = (
    frozenset({"allow", "allows", "allowed", "deny", "denies", "denied", "forbid", "forbids"}),
    frozenset({"enable", "enables", "enabled", "disable", "disables", "disabled"}),
    frozenset({"accept", "accepts", "accepted", "reject", "rejects", "rejected"}),
    frozenset({"include", "includes", "included", "exclude", "excludes", "excluded"}),
    frozenset({"present", "absent"}),
    frozenset({"success", "successful", "failure", "failed", "fails"}),
    frozenset({"true", "false"}),
    frozenset({"increase", "increases", "decrease", "decreases"}),
)


class CogEpisodesError(ValueError):
    """A cognition request is malformed, stale, out of scope or ambiguous."""


_DDL = (
    f"""CREATE TABLE IF NOT EXISTS {META} (
        meta_key TEXT PRIMARY KEY,
        meta_value TEXT NOT NULL
    )""",
    f"""CREATE TABLE IF NOT EXISTS {EVENTS} (
        namespace TEXT NOT NULL,
        workspace TEXT NOT NULL,
        principal TEXT NOT NULL,
        event_id TEXT NOT NULL,
        episode_key TEXT NOT NULL,
        project_key TEXT,
        event_kind TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        expires_at TEXT,
        record_id TEXT NOT NULL,
        record_revision TEXT NOT NULL,
        content_sha256 TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (namespace, workspace, principal, event_id),
        UNIQUE (namespace, workspace, principal, episode_key, sequence)
    )""",
    f"""CREATE TABLE IF NOT EXISTS {EPISODES} (
        namespace TEXT NOT NULL,
        workspace TEXT NOT NULL,
        principal TEXT NOT NULL,
        episode_id TEXT NOT NULL,
        episode_key TEXT NOT NULL,
        project_key TEXT,
        conflict_keys TEXT,
        revision TEXT NOT NULL,
        started_at TEXT NOT NULL,
        ended_at TEXT NOT NULL,
        event_count INTEGER NOT NULL,
        state TEXT NOT NULL,
        built_at TEXT NOT NULL,
        PRIMARY KEY (namespace, workspace, principal, episode_id),
        UNIQUE (namespace, workspace, principal, episode_key)
    )""",
    f"""CREATE TABLE IF NOT EXISTS {EPISODE_EVENTS} (
        namespace TEXT NOT NULL,
        workspace TEXT NOT NULL,
        principal TEXT NOT NULL,
        episode_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        occurred_at TEXT NOT NULL,
        expires_at TEXT,
        record_id TEXT NOT NULL,
        record_revision TEXT NOT NULL,
        content_sha256 TEXT NOT NULL,
        PRIMARY KEY (namespace, workspace, principal, episode_id, event_id)
    )""",
    f"""CREATE TABLE IF NOT EXISTS {PROJECTS} (
        namespace TEXT NOT NULL,
        workspace TEXT NOT NULL,
        principal TEXT NOT NULL,
        project_id TEXT NOT NULL,
        project_key TEXT NOT NULL,
        revision TEXT NOT NULL,
        started_at TEXT NOT NULL,
        ended_at TEXT NOT NULL,
        episode_count INTEGER NOT NULL,
        built_at TEXT NOT NULL,
        PRIMARY KEY (namespace, workspace, principal, project_id),
        UNIQUE (namespace, workspace, principal, project_key)
    )""",
    f"""CREATE TABLE IF NOT EXISTS {PROJECT_EPISODES} (
        namespace TEXT NOT NULL,
        workspace TEXT NOT NULL,
        principal TEXT NOT NULL,
        project_id TEXT NOT NULL,
        episode_id TEXT NOT NULL,
        episode_revision TEXT NOT NULL,
        position INTEGER NOT NULL,
        PRIMARY KEY (namespace, workspace, principal, project_id, episode_id),
        UNIQUE (namespace, workspace, principal, project_id, position)
    )""",
    f"""CREATE TABLE IF NOT EXISTS {TOMBSTONES} (
        namespace TEXT NOT NULL,
        workspace TEXT NOT NULL,
        principal TEXT NOT NULL,
        record_id TEXT NOT NULL,
        tombstone_id TEXT NOT NULL,
        tombstone_revision TEXT NOT NULL,
        record_revision TEXT,
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (namespace, workspace, principal, record_id),
        UNIQUE (namespace, workspace, principal, tombstone_id)
    )""",
    f"""CREATE TABLE IF NOT EXISTS {SUPERSESSIONS} (
        namespace TEXT NOT NULL,
        workspace TEXT NOT NULL,
        principal TEXT NOT NULL,
        supersession_id TEXT NOT NULL,
        supersession_revision TEXT NOT NULL,
        prior_id TEXT NOT NULL,
        prior_revision TEXT NOT NULL,
        prior_sha256 TEXT NOT NULL,
        replacement_id TEXT NOT NULL,
        replacement_revision TEXT NOT NULL,
        replacement_sha256 TEXT NOT NULL,
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (namespace, workspace, principal, supersession_id),
        UNIQUE (
            namespace, workspace, principal,
            prior_id, prior_revision, replacement_id, replacement_revision
        )
    )""",
    f"""CREATE INDEX IF NOT EXISTS {EVENTS}_episode_idx
        ON {EVENTS} (namespace, workspace, principal, episode_key, sequence)""",
    f"""CREATE INDEX IF NOT EXISTS {EPISODE_EVENTS}_episode_idx
        ON {EPISODE_EVENTS} (namespace, workspace, principal, episode_id, sequence)""",
    f"""CREATE INDEX IF NOT EXISTS {PROJECT_EPISODES}_project_idx
        ON {PROJECT_EPISODES} (namespace, workspace, principal, project_id, position)""",
    f"""CREATE INDEX IF NOT EXISTS {TOMBSTONES}_record_idx
        ON {TOMBSTONES} (namespace, workspace, principal, record_id)""",
)


# ---------------------------------------------------------------------------
# validation and small helpers
# ---------------------------------------------------------------------------


def _text(value, field, limit=MAX_ID):
    if (
        not isinstance(value, str)
        or not value
        or value.strip() != value
        or len(value) > limit
        or any(ord(char) < 32 for char in value)
    ):
        raise CogEpisodesError(
            "%s must be a trimmed non-empty string of at most %d characters" % (field, limit)
        )
    return value


def _normalize_scope(scope):
    if not isinstance(scope, (tuple, list)) or len(scope) != 3:
        raise CogEpisodesError("scope must be a (namespace, workspace, principal) tuple")
    parts = []
    for index, name in enumerate(("namespace", "workspace", "principal")):
        parts.append(_text(scope[index], "scope.%s" % name, MAX_SCOPE_PART))
    return tuple(parts)


def _bound(value, low, high, field):
    if isinstance(value, bool) or not isinstance(value, int):
        raise CogEpisodesError("%s must be an integer" % field)
    if not low <= value <= high:
        raise CogEpisodesError("%s must be between %d and %d" % (field, low, high))
    return value


def _optional_id_list(value, limit, field):
    if value is None:
        return None
    if not isinstance(value, list):
        raise CogEpisodesError("%s must be a list of strings" % field)
    if len(value) > limit:
        raise CogEpisodesError("%s accepts at most %d entries" % (field, limit))
    seen, out = set(), []
    for item in value:
        text = _text(item, field + " entry")
        if text in seen:
            raise CogEpisodesError("%s contains a duplicate entry" % field)
        seen.add(text)
        out.append(text)
    return out


def _ref(value, field="ref"):
    if not isinstance(value, dict):
        raise CogEpisodesError("%s must be an object with id and revision" % field)
    return {
        "id": _text(value.get("id"), field + ".id"),
        "revision": _text(value.get("revision"), field + ".revision"),
    }


def _parse_time(value, field, default=None):
    if value is None:
        if default is None:
            raise CogEpisodesError("%s is required" % field)
        return default
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        text = value.replace("Z", "+00:00")
        if len(text) >= 16 and text[-5:-4] in {"+", "-"} and text[-4:].isascii() and text[-4:].isdigit():
            text = text[:-2] + ":" + text[-2:]
        try:
            parsed = datetime.fromisoformat(text)
        except (TypeError, ValueError):
            raise CogEpisodesError("%s must be an ISO-8601 timestamp" % field) from None
    else:
        raise CogEpisodesError("%s must be an ISO-8601 timestamp" % field)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _digest_ref(prefix, scope, parts):
    return prefix + "-" + _sha(_canonical({"scope": list(scope), "parts": parts}))[:32]


def _episode_id(scope, episode_key):
    return "cogep_" + _sha(_canonical({"kind": "episode", "scope": list(scope), "key": episode_key}))[:32]


def _project_id(scope, project_key):
    return "cogpr_" + _sha(_canonical({"kind": "project", "scope": list(scope), "key": project_key}))[:32]


def _event_ref(
    scope,
    event_id,
    episode_key,
    project_key,
    event_kind,
    occurred_at,
    expires_at,
    record_id,
    record_revision,
    content_sha256,
    sequence,
):
    revision = _digest_ref(
        "ev1",
        scope,
        [
            event_id,
            episode_key,
            project_key,
            event_kind,
            occurred_at,
            expires_at,
            record_id,
            record_revision,
            content_sha256,
            sequence,
        ],
    )
    return {"id": event_id, "revision": revision}


def _tombstone_id(scope, record_id):
    return "cogct_" + _sha(_canonical({"kind": "tombstone", "scope": list(scope), "id": record_id}))[:32]


def _supersession_id(scope, prior, replacement):
    parts = [prior["id"], prior["revision"], replacement["id"], replacement["revision"]]
    return "cogcs_" + _sha(_canonical({"kind": "supersession", "scope": list(scope), "parts": parts}))[:32]


def _as_of(payload):
    raw = payload.get("as_of", payload.get("now"))
    if raw is None:
        return _parse_time(_iso(datetime.now(timezone.utc)), "as_of")
    return _parse_time(raw, "as_of")


def _as_ref(record_id, revision):
    return {"id": record_id, "revision": revision}


def _scope_dict(scope):
    return {"namespace": scope[0], "workspace": scope[1], "principal": scope[2]}


# ---------------------------------------------------------------------------
# live record handling
# ---------------------------------------------------------------------------


def _records(payload, scope, required):
    """Normalize caller-supplied, already authorized live records."""
    raw = payload.get("records")
    if raw is None:
        if required:
            raise CogEpisodesError("payload.records is required for this operation")
        return {}
    if not isinstance(raw, list):
        raise CogEpisodesError("payload.records must be a list")
    if len(raw) > MAX_RECORDS:
        raise CogEpisodesError("payload.records accepts at most %d records" % MAX_RECORDS)
    out = {}
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise CogEpisodesError("payload.records[%d] must be an object" % index)
        record_id = _text(item.get("id"), "records[%d].id" % index)
        revision = _text(item.get("revision"), "records[%d].revision" % index)
        content = item.get("content")
        if not isinstance(content, str):
            raise CogEpisodesError("records[%d].content must be a string" % index)
        if "\x00" in content:
            raise CogEpisodesError("records[%d].content must not contain NUL" % index)
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_CONTENT_BYTES:
            raise CogEpisodesError(
                "records[%d].content exceeds %d UTF-8 bytes" % (index, MAX_CONTENT_BYTES)
            )
        for position, name in enumerate(("namespace", "workspace", "principal")):
            if name in item and item[name] != scope[position]:
                raise CogEpisodesError(
                    "records[%d] declares a foreign %s; caller scope is not widened by payload"
                    % (index, name)
                )
        metadata = item.get("metadata")
        if metadata is not None and not isinstance(metadata, dict):
            raise CogEpisodesError("records[%d].metadata must be an object" % index)
        expires_at = None
        if isinstance(metadata, dict) and "expires_at" in metadata:
            expires_at = _parse_time(metadata["expires_at"], "records[%d].metadata.expires_at" % index)
        if record_id in out:
            raise CogEpisodesError("payload.records repeats record id %r" % record_id)
        out[record_id] = {
            "id": record_id,
            "revision": revision,
            "content": content,
            "sha256": hashlib.sha256(encoded).hexdigest(),
            "expires_at": expires_at,
        }
    return out


def _sanitize(text):
    """Remove ANSI escapes and non-printable C0/C1 controls from quoted text."""
    cleaned = _ANSI_RE.sub("", text)
    return "".join(
        char
        for char in cleaned
        if char in "\n\t" or (32 <= ord(char) < 127) or ord(char) > 159
    )


def _excerpt(content, limit=MAX_EXCERPT_CHARS):
    """Return an extractive slice of live content plus truthful flags."""
    start = 0
    while start < len(content) and content[start] in " \t\r\n":
        start += 1
    raw = content[start : start + limit]
    cleaned = _sanitize(raw)
    verbatim = cleaned == raw
    truncated = (start + limit) < len(content)
    return {"excerpt": cleaned, "verbatim": verbatim, "truncated": truncated}


def _record_expired(record, as_of):
    return record["expires_at"] is not None and record["expires_at"] <= as_of


# ---------------------------------------------------------------------------
# pattern separation
# ---------------------------------------------------------------------------


def _masked_tokens(text, spans):
    masked = list(text)
    for start, end in spans:
        for index in range(start, end):
            masked[index] = " "
    return "".join(masked)


def _features(text):
    normalized = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
    dates = sorted({match.group(0) for match in _DATE_RE.finditer(text)})
    versions = sorted({match.group(1) for match in _VERSION_RE.finditer(text)})
    spans = [match.span() for match in _DATE_RE.finditer(text)]
    spans += [match.span() for match in _VERSION_RE.finditer(text)]
    numbers = sorted(
        {
            match.group(0)
            for match in _NUMBER_RE.finditer(text)
            if not any(start < match.end() and match.start() < end for start, end in spans)
        }
    )
    letters = _WORD_RE.findall(_masked_tokens(text, spans))
    tokens = [token.casefold() for token in letters]
    content_tokens = [
        token for token in tokens if token not in _STOPWORDS and token not in _NEGATION_TOKENS
    ]
    proper = {
        token.casefold()
        for token in _CAPITALIZED_RE.findall(_masked_tokens(text, spans))
        if token.casefold() not in _STOPWORDS
    }
    negations = len(_NEGATION_RE.findall(text))
    return {
        "normalized": normalized,
        "token_set": frozenset(content_tokens),
        "dates": frozenset(dates),
        "versions": frozenset(versions),
        "numbers": frozenset(numbers),
        "proper": frozenset(proper),
        "negative": negations % 2 == 1,
        "negations": negations,
    }


def _jaccard(left, right):
    if not left and not right:
        return 1.0
    union = left | right
    if not union:
        return 1.0
    return len(left & right) / len(union)


def _similarity(left, right):
    token = _jaccard(left["token_set"], right["token_set"])
    char = difflib.SequenceMatcher(None, left["normalized"], right["normalized"]).ratio()
    return round((token + char) / 2.0, 4)


def _antonym_conflict(left, right):
    for group in _ANTONYMS:
        left_hits = left["token_set"] & group
        right_hits = right["token_set"] & group
        if left_hits and right_hits and left_hits != right_hits:
            return sorted(left_hits)[0], sorted(right_hits)[0]
    return None


def _classify_pair(left_ref, left, right_ref, right, threshold):
    discriminative = {
        "only_a": sorted(left["token_set"] - right["token_set"])[:MAX_FEATURES],
        "only_b": sorted(right["token_set"] - left["token_set"])[:MAX_FEATURES],
        "dates_only_a": sorted(left["dates"] - right["dates"])[:MAX_TAG_COUNT],
        "dates_only_b": sorted(right["dates"] - left["dates"])[:MAX_TAG_COUNT],
        "versions_only_a": sorted(left["versions"] - right["versions"])[:MAX_TAG_COUNT],
        "versions_only_b": sorted(right["versions"] - left["versions"])[:MAX_TAG_COUNT],
        "numbers_only_a": sorted(left["numbers"] - right["numbers"])[:MAX_TAG_COUNT],
        "numbers_only_b": sorted(right["numbers"] - left["numbers"])[:MAX_TAG_COUNT],
        "polarity": {
            "a": "negative" if left["negative"] else "affirmative",
            "b": "negative" if right["negative"] else "affirmative",
        },
    }
    similarity = _similarity(left, right)
    reasons = []
    relation = "distinct"
    if left["normalized"] == right["normalized"]:
        relation = "duplicate"
    else:
        antonym = _antonym_conflict(left, right)
        if left["negative"] != right["negative"] and similarity >= CONFLICT_SIMILARITY_FLOOR:
            relation, reasons = "conflict", ["opposite_polarity"]
        elif antonym is not None and similarity >= CONFLICT_SIMILARITY_FLOOR:
            relation, reasons = "conflict", ["antonym:%s/%s" % antonym]
        elif similarity >= threshold:
            if left["dates"] != right["dates"]:
                reasons.append("dates")
            if left["versions"] != right["versions"]:
                reasons.append("versions")
            if left["numbers"] != right["numbers"]:
                reasons.append("numbers")
            divergent = (left["token_set"] - right["token_set"]) | (
                right["token_set"] - left["token_set"]
            )
            if divergent & (left["proper"] | right["proper"]):
                reasons.append("entity")
            relation = "near_twin" if reasons else "variant"
    return {
        "a": dict(left_ref),
        "b": dict(right_ref),
        "relation": relation,
        "similarity": similarity,
        "merge_safe": relation == "duplicate",
        "reasons": reasons,
        "discriminative": discriminative,
    }


def _pair_reports(items, threshold, limit=MAX_PAIRS):
    """Compare records pairwise in input order, bounded by ``limit`` pairs."""
    pairs, compared, truncated = [], 0, False
    count = len(items)
    for left_index in range(count):
        for right_index in range(left_index + 1, count):
            if compared >= limit:
                truncated = True
                break
            left_ref, left = items[left_index]
            right_ref, right = items[right_index]
            compared += 1
            pairs.append(_classify_pair(left_ref, left, right_ref, right, threshold))
        if truncated:
            break
    return pairs, compared, truncated


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------


def ensure_schema(db):
    """Create the derived-state tables idempotently and verify their version."""
    for statement in _DDL:
        db.execute(statement)
    row = db.execute(
        "SELECT meta_value FROM %s WHERE meta_key = 'schema_version'" % META
    ).fetchone()
    if row is None:
        db.execute(
            "INSERT OR IGNORE INTO %s (meta_key, meta_value) VALUES ('schema_version', ?)" % META,
            (SCHEMA_VERSION,),
        )
        row = db.execute(
            "SELECT meta_value FROM %s WHERE meta_key = 'schema_version'" % META
        ).fetchone()
    if row is None or row[0] != SCHEMA_VERSION:
        raise CogEpisodesError(
            "incompatible cog_episodes schema %r; expected %r"
            % (None if row is None else row[0], SCHEMA_VERSION)
        )


# ---------------------------------------------------------------------------
# operations
# ---------------------------------------------------------------------------


def _event_append(db, scope, payload):
    as_of = _as_of(payload)
    records = _records(payload, scope, required=True)
    raw_events = payload.get("events")
    if not isinstance(raw_events, list) or not raw_events:
        raise CogEpisodesError("event_append requires a non-empty events list")
    if len(raw_events) > MAX_EVENTS:
        raise CogEpisodesError("event_append accepts at most %d events" % MAX_EVENTS)

    appended, existing, sequences = [], [], {}
    seen = set()
    for index, raw in enumerate(raw_events):
        if not isinstance(raw, dict):
            raise CogEpisodesError("events[%d] must be an object" % index)
        explicit = raw.get("event_id")
        event_id = _text(explicit, "events[%d].event_id" % index) if explicit is not None else (
            "cogev_" + uuid.uuid4().hex
        )
        if event_id in seen:
            raise CogEpisodesError("event_append repeats event id %r" % event_id)
        seen.add(event_id)
        episode_key = _text(raw.get("episode_key"), "events[%d].episode_key" % index, MAX_KEY)
        project_key = raw.get("project_key")
        if project_key is not None:
            project_key = _text(project_key, "events[%d].project_key" % index, MAX_KEY)
        event_kind = raw.get("event_kind", "observation")
        event_kind = _text(event_kind, "events[%d].event_kind" % index, 64)
        ref = _ref(raw.get("ref"), "events[%d].ref" % index)
        record = records.get(ref["id"])
        if record is None:
            raise CogEpisodesError(
                "events[%d].ref %r is not live in payload.records" % (index, ref["id"])
            )
        if record["revision"] != ref["revision"]:
            raise CogEpisodesError(
                "events[%d].ref %r revision does not match the live record" % (index, ref["id"])
            )
        occurred = _parse_time(raw.get("occurred_at"), "events[%d].occurred_at" % index, as_of)
        expires_raw = raw.get("expires_at")
        expires = None
        if expires_raw is not None:
            expires = _parse_time(expires_raw, "events[%d].expires_at" % index)
            if expires <= occurred:
                raise CogEpisodesError(
                    "events[%d].expires_at must follow occurred_at" % index
                )

        stored = db.execute(
            "SELECT episode_key, project_key, event_kind, occurred_at, expires_at, "
            "record_id, record_revision, content_sha256, sequence FROM %s "
            "WHERE namespace = ? AND workspace = ? AND principal = ? AND event_id = ?" % EVENTS,
            (*scope, event_id),
        ).fetchone()

        if stored is not None:
            expected = (
                episode_key,
                project_key,
                event_kind,
                _iso(occurred),
                None if expires is None else _iso(expires),
                ref["id"],
                ref["revision"],
                record["sha256"],
            )
            if tuple(stored[:8]) != expected:
                raise CogEpisodesError(
                    "event %r already exists with different content; append a new event"
                    % event_id
                )
            existing.append(
                {
                    "event": _event_ref(
                        scope,
                        event_id,
                        stored[0],
                        stored[1],
                        stored[2],
                        stored[3],
                        stored[4],
                        stored[5],
                        stored[6],
                        stored[7],
                        int(stored[8]),
                    ),
                    "ref": dict(ref),
                    "episode_key": stored[0],
                    "sequence": int(stored[8]),
                }
            )
            continue

        sequence = raw.get("sequence")
        if sequence is None:
            cursor_key = (episode_key,)
            if cursor_key not in sequences:
                row = db.execute(
                    "SELECT MAX(sequence) FROM %s WHERE namespace = ? AND workspace = ? "
                    "AND principal = ? AND episode_key = ?" % EVENTS,
                    (*scope, episode_key),
                ).fetchone()
                sequences[cursor_key] = 0 if row is None or row[0] is None else int(row[0]) + 1
            sequence = sequences[cursor_key]
        else:
            sequence = _bound(sequence, 0, 2**31 - 1, "events[%d].sequence" % index)
            clash = db.execute(
                "SELECT 1 FROM %s WHERE namespace = ? AND workspace = ? AND principal = ? "
                "AND episode_key = ? AND sequence = ?" % EVENTS,
                (*scope, episode_key, sequence),
            ).fetchone()
            if clash is not None:
                raise CogEpisodesError(
                    "events[%d].sequence %d is already used in episode %r"
                    % (index, sequence, episode_key)
                )
        sequences[(episode_key,)] = max(sequence, sequences.get((episode_key,), 0)) + 1

        values = (
            *scope,
            event_id,
            episode_key,
            project_key,
            event_kind,
            _iso(occurred),
            None if expires is None else _iso(expires),
            ref["id"],
            ref["revision"],
            record["sha256"],
            sequence,
            _iso(as_of),
        )
        db.execute(
            "INSERT INTO %s (namespace, workspace, principal, event_id, episode_key, "
            "project_key, event_kind, occurred_at, expires_at, record_id, record_revision, "
            "content_sha256, sequence, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)" % EVENTS,
            values,
        )
        appended.append(
            {
                "event": _event_ref(
                    scope,
                    event_id,
                    episode_key,
                    project_key,
                    event_kind,
                    _iso(occurred),
                    None if expires is None else _iso(expires),
                    ref["id"],
                    ref["revision"],
                    record["sha256"],
                    sequence,
                ),
                "ref": dict(ref),
                "episode_key": episode_key,
                "sequence": sequence,
            }
        )

    return {
        "version": VERSION,
        "op": "event_append",
        "scope": _scope_dict(scope),
        "as_of": _iso(as_of),
        "appended": appended,
        "existing": existing,
        "counts": {"appended": len(appended), "existing": len(existing)},
    }


def _episode_members(db, scope, episode_key):
    return db.execute(
        "SELECT event_id, sequence, occurred_at, expires_at, record_id, record_revision, "
        "content_sha256 FROM %s WHERE namespace = ? AND workspace = ? AND principal = ? "
        "AND episode_key = ? ORDER BY sequence, occurred_at, event_id" % EVENTS,
        (*scope, episode_key),
    ).fetchall()


def _episode_revision(scope, episode_key, members):
    parts = [
        [row[0], int(row[1]), row[2], row[3], row[4], row[5], row[6]] for row in members
    ]
    return _digest_ref("ep1", scope, [episode_key, parts])


def _project_revision(scope, project_key, members):
    parts = [[row[0], row[3], position] for position, row in enumerate(members)]
    return _digest_ref("pr1", scope, [project_key, parts])


def _episode_build(db, scope, payload):
    as_of = _as_of(payload)
    requested = _optional_id_list(payload.get("episode_keys"), MAX_KEYS, "episode_keys")
    if requested is None:
        rows = db.execute(
            "SELECT DISTINCT episode_key FROM %s WHERE namespace = ? AND workspace = ? "
            "AND principal = ? ORDER BY episode_key" % EVENTS,
            scope,
        ).fetchall()
        keys = [row[0] for row in rows]
    else:
        keys = requested

    built, conflicted, pruned = [], [], []
    for episode_key in keys:
        members = _episode_members(db, scope, episode_key)
        episode_id = _episode_id(scope, episode_key)
        if not members:
            db.execute(
                "DELETE FROM %s WHERE namespace = ? AND workspace = ? AND principal = ? "
                "AND episode_id = ?" % EPISODE_EVENTS,
                (*scope, episode_id),
            )
            db.execute(
                "DELETE FROM %s WHERE namespace = ? AND workspace = ? AND principal = ? "
                "AND episode_id = ?" % EPISODES,
                (*scope, episode_id),
            )
            pruned.append({"id": episode_id, "episode_key": episode_key})
            continue

        project_keys = sorted(
            {
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT project_key FROM %s WHERE namespace = ? AND workspace = ? "
                    "AND principal = ? AND episode_key = ?" % EVENTS,
                    (*scope, episode_key),
                ).fetchall()
            }
            - {None}
        )
        if len(project_keys) > 1:
            state, project_key, conflict_keys = "conflicted", None, project_keys
            conflicted.append(
                {
                    "id": episode_id,
                    "episode_key": episode_key,
                    "project_keys": project_keys,
                }
            )
        else:
            state, conflict_keys = "active", None
            project_key = project_keys[0] if project_keys else None
        revision = _episode_revision(scope, episode_key, members)
        started_at = min(row[2] for row in members)
        ended_at = max(row[2] for row in members)
        db.execute(
            "INSERT INTO %s (namespace, workspace, principal, episode_id, episode_key, "
            "project_key, conflict_keys, revision, started_at, ended_at, event_count, state, "
            "built_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (namespace, workspace, principal, episode_id) DO UPDATE SET "
            "episode_key = excluded.episode_key, project_key = excluded.project_key, "
            "conflict_keys = excluded.conflict_keys, revision = excluded.revision, "
            "started_at = excluded.started_at, ended_at = excluded.ended_at, "
            "event_count = excluded.event_count, state = excluded.state, "
            "built_at = excluded.built_at" % EPISODES,
            (
                *scope,
                episode_id,
                episode_key,
                project_key,
                None if conflict_keys is None else _canonical(conflict_keys),
                revision,
                started_at,
                ended_at,
                len(members),
                state,
                _iso(as_of),
            ),
        )
        db.execute(
            "DELETE FROM %s WHERE namespace = ? AND workspace = ? AND principal = ? "
            "AND episode_id = ?" % EPISODE_EVENTS,
            (*scope, episode_id),
        )
        for row in members:
            db.execute(
                "INSERT INTO %s (namespace, workspace, principal, episode_id, event_id, "
                "sequence, occurred_at, expires_at, record_id, record_revision, content_sha256) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)" % EPISODE_EVENTS,
                (*scope, episode_id, row[0], int(row[1]), row[2], row[3], row[4], row[5], row[6]),
            )
        built.append(
            {
                "episode": {"id": episode_id, "revision": revision},
                "episode_key": episode_key,
                "project_key": project_key,
                "state": state,
                "event_count": len(members),
                "started_at": started_at,
                "ended_at": ended_at,
            }
        )

    return {
        "version": VERSION,
        "op": "episode_build",
        "scope": _scope_dict(scope),
        "as_of": _iso(as_of),
        "built": built,
        "conflicted": conflicted,
        "pruned": pruned,
        "counts": {"built": len(built), "conflicted": len(conflicted), "pruned": len(pruned)},
    }


def _hierarchy_build(db, scope, payload):
    as_of = _as_of(payload)
    episodes = db.execute(
        "SELECT episode_id, episode_key, project_key, revision, started_at, ended_at "
        "FROM %s WHERE namespace = ? AND workspace = ? AND principal = ? "
        "ORDER BY project_key, ended_at, episode_id" % EPISODES,
        scope,
    ).fetchall()
    grouped = {}
    unassigned = []
    for row in episodes:
        if row[2] is None:
            unassigned.append({"id": row[0], "revision": row[3], "episode_key": row[1]})
            continue
        grouped.setdefault(row[2], []).append(row)

    built = []
    for project_key, members in sorted(grouped.items()):
        project_id = _project_id(scope, project_key)
        revision = _project_revision(scope, project_key, members)
        db.execute(
            "INSERT INTO %s (namespace, workspace, principal, project_id, project_key, "
            "revision, started_at, ended_at, episode_count, built_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (namespace, workspace, principal, project_id) DO UPDATE SET "
            "project_key = excluded.project_key, revision = excluded.revision, "
            "started_at = excluded.started_at, ended_at = excluded.ended_at, "
            "episode_count = excluded.episode_count, built_at = excluded.built_at" % PROJECTS,
            (
                *scope,
                project_id,
                project_key,
                revision,
                min(row[4] for row in members),
                max(row[5] for row in members),
                len(members),
                _iso(as_of),
            ),
        )
        db.execute(
            "DELETE FROM %s WHERE namespace = ? AND workspace = ? AND principal = ? "
            "AND project_id = ?" % PROJECT_EPISODES,
            (*scope, project_id),
        )
        for position, row in enumerate(members):
            db.execute(
                "INSERT INTO %s (namespace, workspace, principal, project_id, episode_id, "
                "episode_revision, position) VALUES (?,?,?,?,?,?,?)" % PROJECT_EPISODES,
                (*scope, project_id, row[0], row[3], position),
            )
        built.append(
            {
                "project": {"id": project_id, "revision": revision},
                "project_key": project_key,
                "episode_count": len(members),
            }
        )

    keep = {entry["project"]["id"] for entry in built}
    pruned = []
    for row in db.execute(
        "SELECT project_id, project_key FROM %s WHERE namespace = ? AND workspace = ? "
        "AND principal = ?" % PROJECTS,
        scope,
    ).fetchall():
        if row[0] not in keep:
            db.execute(
                "DELETE FROM %s WHERE namespace = ? AND workspace = ? AND principal = ? "
                "AND project_id = ?" % PROJECT_EPISODES,
                (*scope, row[0]),
            )
            db.execute(
                "DELETE FROM %s WHERE namespace = ? AND workspace = ? AND principal = ? "
                "AND project_id = ?" % PROJECTS,
                (*scope, row[0]),
            )
            pruned.append({"id": row[0], "project_key": row[1]})

    return {
        "version": VERSION,
        "op": "hierarchy_build",
        "scope": _scope_dict(scope),
        "as_of": _iso(as_of),
        "built": built,
        "unassigned": unassigned,
        "pruned": pruned,
        "counts": {"built": len(built), "unassigned": len(unassigned), "pruned": len(pruned)},
    }


def _rebuild(db, scope, payload):
    episodes = _episode_build(db, scope, payload)
    projects = _hierarchy_build(db, scope, payload)
    return {
        "version": VERSION,
        "op": "rebuild",
        "scope": _scope_dict(scope),
        "as_of": episodes["as_of"],
        "episodes": episodes,
        "projects": projects,
        "counts": {
            "episodes_built": episodes["counts"]["built"],
            "episodes_pruned": episodes["counts"]["pruned"],
            "projects_built": projects["counts"]["built"],
            "projects_pruned": projects["counts"]["pruned"],
        },
    }


def _tombstones_for(db, scope, record_ids):
    if not record_ids:
        return {}
    marks = ",".join("?" for _ in record_ids)
    rows = db.execute(
        "SELECT record_id, tombstone_id, tombstone_revision, record_revision, reason, created_at "
        "FROM %s WHERE namespace = ? AND workspace = ? AND principal = ? "
        "AND record_id IN (%s)" % (TOMBSTONES, marks),
        (*scope, *record_ids),
    ).fetchall()
    return {row[0]: row for row in rows}


def _edges_for(db, scope, record_ids):
    if not record_ids:
        return {}
    marks = ",".join("?" for _ in record_ids)
    rows = db.execute(
        "SELECT prior_id, prior_revision, prior_sha256, replacement_id, replacement_revision, "
        "replacement_sha256, reason FROM %s WHERE namespace = ? AND workspace = ? "
        "AND principal = ? AND prior_id IN (%s)" % (SUPERSESSIONS, marks),
        (*scope, *record_ids),
    ).fetchall()
    edges = {}
    for row in rows:
        edges.setdefault(row[0], []).append(row)
    return edges


def _resolve_member(member, records, tombstones, edges, as_of):
    record_id, revision, sha = member[4], member[5], member[6]
    # Authorization first: if the caller's authorized set does not contain the
    # record, every later reason is moot and none of them may echo the
    # identifier. A revoked memory that is also expired or forgotten would
    # otherwise disclose its id through the reason branch.
    record = records.get(record_id)
    if record is None:
        return {"status": "withheld", "reason": "unavailable"}
    if record_id in tombstones:
        return {"status": "withheld", "reason": "forgotten"}
    if member[3] is not None and _parse_time(member[3], "expires_at") <= as_of:
        return {"status": "withheld", "reason": "expired"}
    candidates = edges.get(record_id, ())
    if candidates and record["revision"] != revision:
        # The record advanced past the reviewed correction. Do not emit text
        # that may still need review against the newer revision.
        return {"status": "withheld", "reason": "correction_stale"}
    if record["revision"] != revision:
        return {"status": "withheld", "reason": "stale_revision"}
    if record["sha256"] != sha:
        return {"status": "withheld", "reason": "content_changed"}
    if _record_expired(record, as_of):
        return {"status": "withheld", "reason": "expired"}
    ref = _as_ref(record_id, revision)
    edge = next((candidate for candidate in candidates if candidate[1] == revision), None)
    if edge is not None:
        if edge[2] != sha:
            return {"status": "withheld", "reason": "correction_stale"}
        replacement = records.get(edge[3])
        if (replacement is None or replacement["revision"] != edge[4]
                or edge[3] in tombstones or _record_expired(replacement, as_of)):
            return {"status": "withheld", "reason": "replacement_unavailable"}
        if replacement["sha256"] != edge[5]:
            return {"status": "withheld", "reason": "replacement_changed"}
        return {
            "status": "superseded",
            "ref": ref,
            "replacement": _as_ref(edge[3], edge[4]),
            "reason": edge[6],
        }
    return {"status": "live", "ref": ref, "record": record}


def _compose_summary(excerpts, limit=MAX_SUMMARY_CHARS):
    parts, used, truncated = [], 0, False
    for text in excerpts:
        extra = len(text) + (3 if parts else 0)
        if used + extra > limit:
            truncated = True
            break
        parts.append(text)
        used += extra
    return " | ".join(parts), truncated


def _unit_evidence(resolutions, events_per_unit):
    evidence, withheld, superseded = [], [], []
    # The presentation cap is not an authorization boundary. Even the unseen
    # tail contributes to the unit revision, time span and parent project.
    for index, resolution in enumerate(resolutions):
        if resolution["status"] == "withheld":
            return None, withheld + [dict(resolution)]
        if index >= events_per_unit:
            continue
        if resolution["status"] == "superseded":
            superseded.append(
                {
                    "ref": dict(resolution["ref"]),
                    "superseded_by": dict(resolution["replacement"]),
                    "reason": resolution["reason"],
                }
            )
            continue
        record = resolution["record"]
        slice_ = _excerpt(record["content"])
        evidence.append(
            {
                "ref": dict(resolution["ref"]),
                "excerpt": slice_["excerpt"],
                "excerpt_verbatim": slice_["verbatim"],
                "excerpt_truncated": slice_["truncated"],
            }
        )
    return {
        "evidence": evidence,
        "superseded": superseded,
        "evidence_truncated": len(resolutions) > events_per_unit,
    }, withheld


def _unit_interference(evidence, records, threshold):
    items = [(item["ref"], records[item["ref"]["id"]]) for item in evidence]
    features = [(ref, _features(record["content"])) for ref, record in items]
    pairs, compared, truncated = _pair_reports(features, threshold, MAX_INTERFERENCE)
    interesting = [pair for pair in pairs if pair["relation"] in {"near_twin", "conflict", "variant"}]
    return {
        "interference": interesting,
        "interference_pairs_compared": compared,
        "interference_truncated": truncated,
    }


def _resolve_episode(db, scope, row, context):
    episode_id, episode_key, project_key, conflict_keys, revision = row[0], row[1], row[2], row[3], row[4]
    unit: dict = {
        "level": "episode",
        "id": episode_id,
        "revision": revision,
        "episode_key": episode_key,
        "project_key": project_key,
        "state": row[8],
        "started_at": row[5],
        "ended_at": row[6],
        "event_count": int(row[7]),
    }
    if conflict_keys:
        unit["project_key_conflict"] = json.loads(conflict_keys)
    members = db.execute(
        "SELECT m.event_id, m.sequence, m.occurred_at, m.expires_at, m.record_id, "
        "m.record_revision, m.content_sha256, e.created_at "
        "FROM %s m JOIN %s e ON e.namespace = m.namespace AND e.workspace = m.workspace "
        "AND e.principal = m.principal AND e.event_id = m.event_id "
        "WHERE m.namespace = ? AND m.workspace = ? AND m.principal = ? "
        "AND m.episode_id = ? ORDER BY m.sequence, m.occurred_at, m.event_id" % (EPISODE_EVENTS, EVENTS),
        (*scope, episode_id),
    ).fetchall()
    if not members or len(members) != unit['event_count']:
        unit['withheld'] = [{'status': 'withheld', 'reason': 'unavailable'}]
        return unit, unit
    record_ids = {member[4] for member in members if member[4] in context['records']}
    edges = _edges_for(db, scope, record_ids)
    replacements = {edge[3] for group in edges.values() for edge in group}
    tombstones = _tombstones_for(db, scope, record_ids | replacements.intersection(context['records']))
    resolutions = [
        _resolve_member(member, context["records"], tombstones, edges, context["as_of"])
        for member in members
    ]
    payload_unit, withheld = _unit_evidence(resolutions, context["events_per_unit"])
    if payload_unit is None:
        unit["withheld"] = withheld
        return unit, unit
    unit.update(payload_unit)
    # Timeline metadata must never reveal a tail that the evidence delivery cap
    # withheld.  Bind visible timeline rows to the exact displayed citations so
    # a superseded source cannot reappear as a current citation here.
    displayed = {
        (item["ref"]["id"], item["ref"]["revision"])
        for item in unit["evidence"]
    }
    timeline = [
        {"event_id": member[0], "sequence": int(member[1]),
         "occurred_at": member[2], "known_at": member[7],
         "ref": _as_ref(member[4], member[5])}
        for member in members
        if (member[4], member[5]) in displayed
    ]
    unit["event_timeline"] = timeline
    unit["timeline_truncated"] = len(timeline) < len(members)
    unit["sequence_gaps"] = [
        {"after": int(left["sequence"]), "before": int(right["sequence"])}
        for left, right in itertools.pairwise(timeline)
        if int(right["sequence"]) > int(left["sequence"]) + 1
    ]
    unit["sequence_conflicts"] = [
        {"earlier_sequence": int(left["sequence"]), "later_sequence": int(right["sequence"]),
         "earlier_occurred_at": left["occurred_at"], "later_occurred_at": right["occurred_at"]}
        for left, right in itertools.pairwise(timeline)
        if right["occurred_at"] < left["occurred_at"]
    ]
    excerpts = [item["excerpt"] for item in unit["evidence"]]
    unit["summary"], unit["summary_truncated"] = _compose_summary(excerpts)
    unit["citations"] = [dict(item["ref"]) for item in unit["evidence"]]
    live_records = context["records"]
    unit.update(_unit_interference(unit["evidence"], live_records, context["threshold"]))
    return unit, None


def _resolve_project(db, scope, row, context):
    project_id, project_key, revision = row[0], row[1], row[2]
    unit = {
        "level": "project",
        "id": project_id,
        "revision": revision,
        "project_key": project_key,
        "started_at": row[6],
        "ended_at": row[7],
        "episode_count": int(row[8]),
    }
    children = db.execute(
        "SELECT e.episode_id, e.episode_key, e.project_key, e.conflict_keys, e.revision, "
        "e.started_at, e.ended_at, e.event_count, e.state, e.built_at, e.namespace, "
        "e.workspace, e.principal "
        "FROM %s pe JOIN %s e ON e.namespace = pe.namespace AND e.workspace = pe.workspace "
        "AND e.principal = pe.principal AND e.episode_id = pe.episode_id "
        "WHERE pe.namespace = ? AND pe.workspace = ? AND pe.principal = ? "
        "AND pe.project_id = ? ORDER BY pe.position" % (PROJECT_EPISODES, EPISODES),
        (*scope, project_id),
    ).fetchall()
    if not children or len(children) != unit['episode_count']:
        unit['withheld'] = [{'status': 'withheld', 'reason': 'unavailable'}]
        return unit, unit
    if len(children) > MAX_PROJECT_EPISODES:
        unit["withheld"] = [{"ref": None, "reason": "project_episode_limit"}]
        return unit, unit
    episodes, withheld, citations, summaries = [], [], [], []
    for child in children:
        child_row = (
            child[0], child[1], child[2], child[3], child[4], child[5], child[6], child[7],
            child[8], child[9], child[10], child[11], child[12],
        )
        resolved, blocked = _resolve_episode(db, scope, child_row, context)
        if blocked is not None:
            withheld.append(
                {
                    "episode": {"id": resolved["id"], "revision": resolved["revision"]},
                    "withheld": resolved["withheld"],
                }
            )
            continue
        episodes.append(
            {"id": resolved["id"], "revision": resolved["revision"], "state": resolved["state"]}
        )
        summaries.append(resolved["summary"])
        citations.extend(resolved["citations"])
    unit["episodes"] = episodes
    if withheld:
        unit["withheld"] = withheld
        return unit, unit
    unit["summary"], unit["summary_truncated"] = _compose_summary(
        [summary for summary in summaries if summary]
    )
    unit["citations"] = citations[:MAX_CITATION_REFS]
    unit["citations_truncated"] = len(citations) > MAX_CITATION_REFS
    return unit, None


def _recall(db, scope, payload):
    as_of = _as_of(payload)
    records = _records(payload, scope, required=False)
    levels = payload.get("levels", ["episode", "project"])
    if not isinstance(levels, list) or not levels:
        raise CogEpisodesError("levels must be a non-empty list")
    allowed = {"episode", "project"}
    if any(level not in allowed for level in levels) or len(set(levels)) != len(levels):
        raise CogEpisodesError("levels accepts unique values from %s" % sorted(allowed))
    limit = _bound(payload.get("limit", DEFAULT_EPISODE_LIMIT), 1, MAX_UNITS, "limit")
    project_limit = _bound(
        payload.get("project_limit", DEFAULT_EPISODE_LIMIT), 1, MAX_PROJECT_UNITS, "project_limit"
    )
    events_per_unit = _bound(
        payload.get("events_per_unit", DEFAULT_EVENTS_PER_UNIT),
        1,
        MAX_EVENTS_PER_UNIT,
        "events_per_unit",
    )
    threshold = payload.get("similarity_threshold", DEFAULT_SIMILARITY_THRESHOLD)
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        raise CogEpisodesError("similarity_threshold must be a number")
    threshold = float(threshold)
    if not 0.0 <= threshold <= 1.0:
        raise CogEpisodesError("similarity_threshold must be between 0 and 1")
    episode_ids = _optional_id_list(payload.get("episode_ids"), MAX_UNITS, "episode_ids")
    project_ids = _optional_id_list(payload.get("project_ids"), MAX_UNITS, "project_ids")

    context = {
        "records": records,
        "as_of": as_of,
        "events_per_unit": events_per_unit,
        "threshold": threshold,
    }
    units, withheld, unknown = [], [], []
    counts = {
        "episodes_matched": 0,
        "episodes_selected": 0,
        "episodes_returned": 0,
        "projects_matched": 0,
        "projects_selected": 0,
        "projects_returned": 0,
    }

    if "episode" in levels and episode_ids != []:
        sql = (
            "SELECT episode_id, episode_key, project_key, conflict_keys, revision, "
            "started_at, ended_at, event_count, state, built_at, namespace, workspace, principal "
            "FROM %s WHERE namespace = ? AND workspace = ? AND principal = ?" % EPISODES
        )
        params = list(scope)
        if episode_ids is not None:
            sql += " AND episode_id IN (%s)" % ",".join("?" for _ in episode_ids)
            params.extend(episode_ids)
        sql += " ORDER BY ended_at DESC, episode_id ASC"
        missing_ids = set(episode_ids or [])
        counts["episodes_matched"] = int(
            db.execute(
                "SELECT COUNT(*) FROM %s WHERE namespace = ? AND workspace = ? "
                "AND principal = ?" % EPISODES,
                scope,
            ).fetchone()[0]
        )
        for row in db.execute(sql, params):
            counts["episodes_selected"] += 1
            missing_ids.discard(row[0])
            unit, blocked = _resolve_episode(db, scope, row, context)
            if blocked is None:
                units.append(unit)
                counts["episodes_returned"] += 1
                if episode_ids is None and counts["episodes_returned"] == limit:
                    break
            elif episode_ids is not None or counts["episodes_selected"] <= limit:
                withheld.append(unit)
        for missing in sorted(missing_ids):
            unknown.append({"level": "episode", "id": missing, "reason": "not_found"})

    if "project" in levels and project_ids != []:
        sql = (
            "SELECT project_id, project_key, revision, namespace, workspace, principal, "
            "started_at, ended_at, episode_count FROM %s "
            "WHERE namespace = ? AND workspace = ? AND principal = ?" % PROJECTS
        )
        params = list(scope)
        if project_ids is not None:
            sql += " AND project_id IN (%s)" % ",".join("?" for _ in project_ids)
            params.extend(project_ids)
        sql += " ORDER BY ended_at DESC, project_id ASC"
        missing_ids = set(project_ids or [])
        counts["projects_matched"] = int(
            db.execute(
                "SELECT COUNT(*) FROM %s WHERE namespace = ? AND workspace = ? "
                "AND principal = ?" % PROJECTS,
                scope,
            ).fetchone()[0]
        )
        for row in db.execute(sql, params):
            counts["projects_selected"] += 1
            missing_ids.discard(row[0])
            unit, blocked = _resolve_project(db, scope, row, context)
            if blocked is None:
                units.append(unit)
                counts["projects_returned"] += 1
                if project_ids is None and counts["projects_returned"] == project_limit:
                    break
            elif project_ids is not None or counts["projects_selected"] <= project_limit:
                withheld.append(unit)
        for missing in sorted(missing_ids):
            unknown.append({"level": "project", "id": missing, "reason": "not_found"})

    truncated = False
    if episode_ids is None and counts["episodes_matched"] > counts["episodes_selected"]:
        truncated = True
    if project_ids is None and counts["projects_matched"] > counts["projects_selected"]:
        truncated = True

    return {
        "version": VERSION,
        "op": "recall",
        "scope": _scope_dict(scope),
        "as_of": _iso(as_of),
        "levels": list(levels),
        "units": units,
        "withheld": withheld,
        "unknown": unknown,
        "complete": not withheld and not unknown,
        "truncated": truncated,
        "retrieval": {
            **counts,
            "records_supplied": len(records),
            "episode_limit": limit,
            "project_limit": project_limit,
            "events_per_unit": events_per_unit,
        },
        "policy": {
            "extractive_only": True,
            "summary_source": "live_rechecked_records",
            "promotion": "none",
            "executes_recalled_text": False,
            "merge": "never-automatic",
        },
    }


def _separate(db, scope, payload):
    _as_of(payload)
    records = _records(payload, scope, required=True)
    threshold = payload.get("similarity_threshold", DEFAULT_SIMILARITY_THRESHOLD)
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        raise CogEpisodesError("similarity_threshold must be a number")
    threshold = float(threshold)
    if not 0.0 <= threshold <= 1.0:
        raise CogEpisodesError("similarity_threshold must be between 0 and 1")

    ordered = [( _as_ref(key, record["revision"]), _features(record["content"]))
               for key, record in records.items()]
    pairs, compared, truncated = _pair_reports(ordered, threshold, MAX_PAIRS)
    groups = {"duplicates": [], "near_twins": [], "variants": [], "conflicts": [], "distinct": []}
    buckets = {
        "duplicate": "duplicates",
        "near_twin": "near_twins",
        "variant": "variants",
        "conflict": "conflicts",
        "distinct": "distinct",
    }
    for pair in pairs:
        groups[buckets[pair["relation"]]].append([dict(pair["a"]), dict(pair["b"])])
    return {
        "version": VERSION,
        "op": "separate",
        "scope": _scope_dict(scope),
        "threshold": threshold,
        "records": [dict(ref) for ref, _ in ordered],
        "pairs": pairs,
        "groups": groups,
        "dropped": [],
        "counts": {
            "records": len(ordered),
            "pairs_compared": compared,
            "pairs_truncated": truncated,
            "duplicate_pairs": len(groups["duplicates"]),
            "near_twin_pairs": len(groups["near_twins"]),
            "variant_pairs": len(groups["variants"]),
            "conflict_pairs": len(groups["conflicts"]),
        },
        "policy": {
            "preserves_all_inputs": True,
            "merge": "never-automatic",
            "merge_safe": "identical-normalized-text-only",
            "scope_bound": True,
        },
    }


def _forget(db, scope, payload):
    as_of = _as_of(payload)
    raw = payload.get("tombstones")
    if not isinstance(raw, list) or not raw:
        raise CogEpisodesError("forget requires a non-empty tombstones list")
    if len(raw) > MAX_KEYS:
        raise CogEpisodesError("forget accepts at most %d tombstones" % MAX_KEYS)
    created, existing = [], []
    record_ids = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise CogEpisodesError("tombstones[%d] must be an object" % index)
        record_id = _text(item.get("id"), "tombstones[%d].id" % index)
        revision = item.get("revision")
        if revision is not None:
            revision = _text(revision, "tombstones[%d].revision" % index)
        reason = item.get("reason", "forgotten")
        reason = _text(reason, "tombstones[%d].reason" % index, MAX_REASON)
        tombstone_id = _tombstone_id(scope, record_id)
        tombstone_revision = _digest_ref(
            "ct1", scope, [record_id, revision, reason, _iso(as_of)]
        )
        row = db.execute(
            "SELECT tombstone_id, tombstone_revision, record_revision, reason, created_at "
            "FROM %s WHERE namespace = ? AND workspace = ? AND principal = ? "
            "AND record_id = ?" % TOMBSTONES,
            (*scope, record_id),
        ).fetchone()
        entry = {
            "ref": {"id": tombstone_id, "revision": tombstone_revision},
            "record": {"id": record_id, "revision": revision or "*"},
            "reason": reason,
        }
        if row is not None:
            existing.append(
                {
                    "ref": {"id": row[0], "revision": row[1]},
                    "record": {"id": record_id, "revision": row[2] or "*"},
                    "reason": row[3],
                    "created_at": row[4],
                }
            )
            record_ids.append(record_id)
            continue
        db.execute(
            "INSERT INTO %s (namespace, workspace, principal, record_id, tombstone_id, "
            "tombstone_revision, record_revision, reason, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)" % TOMBSTONES,
            (*scope, record_id, tombstone_id, tombstone_revision, revision, reason, _iso(as_of)),
        )
        created.append({**entry, "created_at": _iso(as_of)})
        record_ids.append(record_id)

    marks = ",".join("?" for _ in record_ids)
    affected_episodes = db.execute(
        "SELECT COUNT(DISTINCT episode_id) FROM %s WHERE namespace = ? AND workspace = ? "
        "AND principal = ? AND record_id IN (%s)" % (EPISODE_EVENTS, marks),
        (*scope, *record_ids),
    ).fetchone()[0]
    affected_projects = db.execute(
        "SELECT COUNT(DISTINCT pe.project_id) FROM %s pe JOIN %s ee "
        "ON ee.namespace = pe.namespace AND ee.workspace = pe.workspace "
        "AND ee.principal = pe.principal AND ee.episode_id = pe.episode_id "
        "WHERE pe.namespace = ? AND pe.workspace = ? AND pe.principal = ? "
        "AND ee.record_id IN (%s)" % (PROJECT_EPISODES, EPISODE_EVENTS, marks),
        (*scope, *record_ids),
    ).fetchone()[0]
    return {
        "version": VERSION,
        "op": "forget",
        "scope": _scope_dict(scope),
        "as_of": _iso(as_of),
        "tombstones": created,
        "existing": existing,
        "counts": {
            "created": len(created),
            "existing": len(existing),
            "affected_episodes": int(affected_episodes),
            "affected_projects": int(affected_projects),
        },
    }


def _correct(db, scope, payload):
    as_of = _as_of(payload)
    records = _records(payload, scope, required=True)
    raw = payload.get("corrections")
    if not isinstance(raw, list) or not raw:
        raise CogEpisodesError("correct requires a non-empty corrections list")
    if len(raw) > MAX_KEYS:
        raise CogEpisodesError("correct accepts at most %d corrections" % MAX_KEYS)
    created, existing = [], []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise CogEpisodesError("corrections[%d] must be an object" % index)
        prior = _ref(item.get("prior"), "corrections[%d].prior" % index)
        replacement = _ref(item.get("replacement"), "corrections[%d].replacement" % index)
        if prior["id"] == replacement["id"]:
            raise CogEpisodesError(
                "corrections[%d] requires distinct record ids; a new revision of one id is stale, "
                "not a correction" % index
            )
        reason = item.get("reason", "corrected")
        reason = _text(reason, "corrections[%d].reason" % index, MAX_REASON)
        for field, ref in (("prior", prior), ("replacement", replacement)):
            record = records.get(ref["id"])
            if record is None:
                raise CogEpisodesError(
                    "corrections[%d].%s %r is not live in payload.records"
                    % (index, field, ref["id"])
                )
            if record["revision"] != ref["revision"]:
                raise CogEpisodesError(
                    "corrections[%d].%s %r revision does not match the live record"
                    % (index, field, ref["id"])
                )
        prior_sha = records[prior["id"]]["sha256"]
        replacement_sha = records[replacement["id"]]["sha256"]
        supersession_id = _supersession_id(scope, prior, replacement)
        supersession_revision = _digest_ref(
            "cs1", scope, [prior_sha, replacement_sha, reason]
        )
        row = db.execute(
            "SELECT supersession_revision FROM %s WHERE namespace = ? AND workspace = ? "
            "AND principal = ? AND supersession_id = ?" % SUPERSESSIONS,
            (*scope, supersession_id),
        ).fetchone()
        if row is not None:
            existing.append(
                {"ref": {"id": supersession_id, "revision": row[0]},
                 "prior": dict(prior), "replacement": dict(replacement)}
            )
            continue
        db.execute(
            "INSERT INTO %s (namespace, workspace, principal, supersession_id, "
            "supersession_revision, prior_id, prior_revision, prior_sha256, replacement_id, "
            "replacement_revision, replacement_sha256, reason, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)" % SUPERSESSIONS,
            (
                *scope,
                supersession_id,
                supersession_revision,
                prior["id"],
                prior["revision"],
                prior_sha,
                replacement["id"],
                replacement["revision"],
                replacement_sha,
                reason,
                _iso(as_of),
            ),
        )
        created.append(
            {
                "ref": {"id": supersession_id, "revision": supersession_revision},
                "prior": dict(prior),
                "replacement": dict(replacement),
                "reason": reason,
            }
        )
    return {
        "version": VERSION,
        "op": "correct",
        "scope": _scope_dict(scope),
        "as_of": _iso(as_of),
        "supersessions": created,
        "existing": existing,
        "counts": {"created": len(created), "existing": len(existing)},
    }


def _status(db, scope, payload):
    def count(table):
        return int(
            db.execute(
                "SELECT COUNT(*) FROM %s WHERE namespace = ? AND workspace = ? "
                "AND principal = ?" % table,
                scope,
            ).fetchone()[0]
        )

    pending = int(
        db.execute(
            "SELECT COUNT(*) FROM %s e WHERE e.namespace = ? AND e.workspace = ? "
            "AND e.principal = ? AND NOT EXISTS (SELECT 1 FROM %s m JOIN %s p "
            "ON p.namespace = m.namespace AND p.workspace = m.workspace "
            "AND p.principal = m.principal AND p.episode_id = m.episode_id "
            "WHERE m.namespace = e.namespace AND m.workspace = e.workspace "
            "AND m.principal = e.principal AND p.episode_key = e.episode_key "
            "AND m.event_id = e.event_id)" % (EVENTS, EPISODE_EVENTS, EPISODES),
            scope,
        ).fetchone()[0]
    )
    return {
        "version": VERSION,
        "op": "status",
        "schema_version": SCHEMA_VERSION,
        "scope": _scope_dict(scope),
        "counts": {
            "events": count(EVENTS),
            "episodes": count(EPISODES),
            "projects": count(PROJECTS),
            "tombstones": count(TOMBSTONES),
            "supersessions": count(SUPERSESSIONS),
            "pending_events": pending,
        },
        "policy": {
            "extractive_only": True,
            "promotion": "none",
            "owns_content": False,
            "commits": False,
        },
    }


def _inspect(db, scope, payload):
    as_of = _as_of(payload)
    limit = _bound(payload.get("limit", MAX_UNITS), 1, MAX_UNITS, "limit")
    episodes = db.execute(
        "SELECT episode_id, episode_key, project_key, conflict_keys, revision, started_at, "
        "ended_at, event_count, state, built_at FROM %s WHERE namespace = ? AND workspace = ? "
        "AND principal = ? ORDER BY ended_at DESC, episode_id ASC LIMIT ?" % EPISODES,
        (*scope, limit + 1),
    ).fetchall()
    projects = db.execute(
        "SELECT project_id, project_key, revision, started_at, ended_at, episode_count, built_at "
        "FROM %s WHERE namespace = ? AND workspace = ? AND principal = ? "
        "ORDER BY ended_at DESC, project_id ASC LIMIT ?" % PROJECTS,
        (*scope, limit + 1),
    ).fetchall()
    truncated = len(episodes) > limit or len(projects) > limit
    return {
        "version": VERSION,
        "op": "inspect",
        "scope": _scope_dict(scope),
        "as_of": _iso(as_of),
        "episodes": [
            {
                "ref": {"id": row[0], "revision": row[4]},
                "episode_key": row[1],
                "project_key": row[2],
                "project_key_conflict": json.loads(row[3]) if row[3] else None,
                "state": row[8],
                "event_count": int(row[7]),
                "started_at": row[5],
                "ended_at": row[6],
                "built_at": row[9],
            }
            for row in episodes[:limit]
        ],
        "projects": [
            {
                "ref": {"id": row[0], "revision": row[2]},
                "project_key": row[1],
                "episode_count": int(row[5]),
                "started_at": row[3],
                "ended_at": row[4],
                "built_at": row[6],
            }
            for row in projects[:limit]
        ],
        "truncated": truncated,
        "content_included": False,
    }


_OPERATIONS = {
    "event_append": _event_append,
    "episode_build": _episode_build,
    "hierarchy_build": _hierarchy_build,
    "rebuild": _rebuild,
    "recall": _recall,
    "separate": _separate,
    "correct": _correct,
    "forget": _forget,
    "status": _status,
    "inspect": _inspect,
}


def dispatch(db, scope, op, payload):
    """Apply one scoped cognition operation and return a JSON-ready dict.

    ``db`` is an existing :class:`sqlite3.Connection` with its default tuple row
    factory. The caller owns the transaction: this function never commits, never
    calls ``executescript`` and never executes recalled text. ``scope`` is the
    trusted ``(namespace, workspace, principal)`` tuple. ``op`` selects one of
    :data:`_OPERATIONS`; ``payload`` is a JSON object (``None`` means ``{}``).
    """
    if not isinstance(db, sqlite3.Connection):
        raise CogEpisodesError("db must be a sqlite3.Connection")
    if not isinstance(op, str) or not op:
        raise CogEpisodesError("operation must be a non-empty string")
    scope_tuple = _normalize_scope(scope)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise CogEpisodesError("payload must be a JSON object")
    ensure_schema(db)
    handler = _OPERATIONS.get(op)
    if handler is None:
        raise CogEpisodesError(
            "unsupported operation %r; supported operations: %s"
            % (op, ", ".join(sorted(_OPERATIONS)))
        )
    return handler(db, scope_tuple, payload)


__all__ = ["CogEpisodesError", "SCHEMA_VERSION", "VERSION", "dispatch", "ensure_schema"]
