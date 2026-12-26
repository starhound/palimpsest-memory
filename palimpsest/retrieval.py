"""Shared deterministic lexical/entity matching and support gates."""
from __future__ import annotations
import re
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

# Request-local observer, isolated across threads and asynchronous contexts.
# The owning retrieval boundary resets its token even on operation failure.
_stale_observer = ContextVar('stale_suppression_observer', default=None)

_STALE_REASONS = frozenset(('stale_or_inactive', 'stale_superseded', 'stale_unverifiable'))

def _notify_stale_suppression(row, reasons):
    """Fail-open: broken or absent observer never affects the retrieval path."""
    stale = [r for r in reasons if r in _STALE_REASONS]
    if not stale:
        return
    observer = _stale_observer.get()
    if observer is None:
        return
    try:
        observer(row, stale)
    except Exception:
        pass
TOKEN_RE=re.compile(r"[\w]+(?:[._/-][\w]+)*", re.UNICODE)
_STOP={"the","a","an","and","or","of","to","is","are","was","what","where","how","do","does","with","for","in","on"}
ALIASES={"sqlite3":"sqlite","db":"database","mcp":"model context protocol"}
def normalize(text): return " ".join(str(text or "").casefold().replace("’","'").split())
def tokens(text): return [x for x in TOKEN_RE.findall(normalize(text)) if x not in _STOP]
def _token_match(q,c): return q==c or (len(q)>=4 and (c.startswith(q) or q.startswith(c)))
def phrase_match(query,content):
 qt,ct=tokens(query),tokens(content); return bool(qt and len(qt)<=len(ct) and any(ct[i:i+len(qt)]==qt for i in range(len(ct)-len(qt)+1)) )
def lexical_match(query,content,*,minimum=.34):
 qt,ct=tokens(query),tokens(content)
 if not qt or not ct:return False,0.0
 matched=sum(any(_token_match(q,c) for c in ct) for q in qt); score=matched/len(qt)
 if phrase_match(query,content):score=max(score,1.0)
 return score>=minimum,round(score,6)
def entity_match(query,entities,aliases=None):
 q={normalize(x) for x in tokens(query)}; names={normalize(x) for x in (entities or [])}; aliases=aliases or ALIASES; expanded=set(names)
 for n in list(names):
  if n in aliases: expanded.update(normalize(x) for x in aliases[n].split())
 return bool(q&expanded) or any(_token_match(a,b) for a in q for b in expanded)
def negative_match(content,negative): return any(lexical_match(n,content,minimum=1.0)[0] for n in (negative or []) if normalize(n))

# Query support is deliberately separate from candidate ranking and provenance.
# Only declared equivalences count as evidence, never arbitrary prefix matches.
QUERY_SUPPORT_VERSION = "query-support-v3"
_LEGACY_QUERY_SUPPORT_VERSION = "query-support-v1"
_QUERY_SUPPORT_PREFIX = re.compile(
    r"\ACan[ \t]+you[ \t]+tell[ \t]+me[ \t]+"
    r"(?=(?:who|whom|whose|which|what|where|when|why|how)[ \t])",
    re.ASCII | re.IGNORECASE,
)


def normalize_query_support_input(query):
    """Remove one recognized leading query carrier; never normalize evidence."""
    prefix = _QUERY_SUPPORT_PREFIX.match(query)
    return query[prefix.end():] if prefix else query


_QUERY_FUNCTION_WORDS = _STOP | {
    "who", "whom", "whose", "which", "when", "why", "were", "be", "been",
    "being", "did", "can", "could", "would", "should", "will", "please",
    "tell", "me", "about", "has", "have", "had", "s",
}
_QUERY_EQUIVALENTS = {
    "owns": "owner", "owned": "owner", "owners": "owner",
    "belongs": "member", "membership": "member", "members": "member",
    "reports": "report", "connections": "connection", "connect": "connection",
    "related": "relationship", "relationships": "relationship",
}
_ORDINARY_QUERY_EQUIVALENTS = {**_QUERY_EQUIVALENTS, "enters": "enter"}
_RELATION_TOKENS = {
    "owner", "team", "member", "manager", "role", "responsible", "report",
    "relationship", "connection",
}

def query_support_tokens(text, *, ordinary=False):
    """Canonical substantive tokens; aliases work in both evidence and queries."""
    equivalents = _ORDINARY_QUERY_EQUIVALENTS if ordinary else _QUERY_EQUIVALENTS
    result = []
    for token in TOKEN_RE.findall(normalize(text)):
        for expanded in ALIASES.get(token, token).split():
            if expanded not in _QUERY_FUNCTION_WORDS:
                result.append(equivalents.get(expanded, expanded))
    return tuple(result)

def query_support_clauses(query, *, ordinary=False):
    """Coordinated questions may return an independently supported sub-answer.

    Only an explicit new interrogative starts a clause. 'backup and encryption
    key' remains one request, so missing modifiers cannot disappear. Anaphoric
    'that owner' refers to the bridge, not another ownership predicate.
    """
    clauses = re.split(r"\band\s+(?=(?:who|whom|whose|which|what|where|when|how)\b)",
                       normalize(query))
    result = []
    for index, clause in enumerate(clauses):
        if index:
            clause = re.sub(r"\b(?:that|this|their)\s+(?:owner|member|manager)\b", "", clause)
        # An as-of question's tense is retrieval context, not a fact predicate.
        clause = re.sub(r"\b(?:was|were|is)\s+valid\b", "", clause)
        terms = frozenset(query_support_tokens(clause, ordinary=ordinary))
        if terms:
            result.append(terms)
    return tuple(result)

def query_candidate_tokens(query):
    terms = list(dict.fromkeys(query_support_tokens(query)))
    present = set(terms)
    for alias, expansion in {**ALIASES, **_QUERY_EQUIVALENTS}.items():
        if set(query_support_tokens(expansion)) <= present:
            terms.append(alias)
    return tuple(dict.fromkeys(terms))

def relation_query(query):
    return bool(set(query_support_tokens(query)) & _RELATION_TOKENS)

@dataclass(frozen=True)
class QuerySupportDecision:
    supported: bool
    threshold_version: str
    supported_clauses: tuple[int, ...]
    missing_tokens: tuple[str, ...]
    rejection_reasons: tuple[str, ...]

def query_support_decision(query, evidence, *, ordinary=False):
    """Decide coverage over ONE authorized, connected evidence packet.

    The caller owns scope, temporal, provenance and bridge checks. Unconnected
    candidates must never be pooled here to manufacture an answer.
    """
    clauses = query_support_clauses(query, ordinary=ordinary)
    available = {token for content in evidence for token in query_support_tokens(content, ordinary=ordinary)}
    return _query_support_from_terms(clauses, available,
                                     version=QUERY_SUPPORT_VERSION if ordinary else _LEGACY_QUERY_SUPPORT_VERSION)

def _query_support_from_terms(clauses, available, *, version=_LEGACY_QUERY_SUPPORT_VERSION):
    supported = tuple(i for i, terms in enumerate(clauses) if terms <= available)
    missing = tuple(sorted(set().union(*(terms - available for terms in clauses))))
    reasons = () if supported else ("query_predicate_unsupported" if clauses else "no_query_signal",)
    return QuerySupportDecision(bool(supported), version, supported, missing, reasons)

class RequestQuerySupport:
    """Pure lexical computations for one read, never eligibility state.

    Keys are actual text, not source IDs: a changed revision cannot reuse old
    evidence. Values are immutable and the whole object dies with the request.
    Packets remain separate; only their tokenization is shared, not decisions.
    Ordinary callers opt into v2 and use ``self.query`` for query-only work.
    """
    def __init__(self, query, *, prepare=False):
        self.query = normalize_query_support_input(query) if prepare else query
        self._ordinary = prepare
        self._version = QUERY_SUPPORT_VERSION if prepare else _LEGACY_QUERY_SUPPORT_VERSION
        self._tokens = {}
        self._terms = {}
        self._clauses = query_support_clauses(self.query, ordinary=self._ordinary)

    def tokens(self, text):
        if text not in self._tokens:
            self._tokens[text] = query_support_tokens(text, ordinary=self._ordinary)
        return self._tokens[text]

    def terms(self, text):
        if text not in self._terms:
            self._terms[text] = frozenset(self.tokens(text))
        return self._terms[text]

    def clauses(self, query):
        return self._clauses if query == self.query else query_support_clauses(query, ordinary=self._ordinary)

    def candidates(self, query):
        terms = list(dict.fromkeys(self.tokens(query)))
        present = set(terms)
        equivalents = _ORDINARY_QUERY_EQUIVALENTS if self._ordinary else _QUERY_EQUIVALENTS
        for alias, expansion in {**ALIASES, **equivalents}.items():
            if set(self.tokens(expansion)) <= present:
                terms.append(alias)
        return tuple(dict.fromkeys(terms))

    def decision(self, query, evidence):
        available = frozenset().union(*(self.terms(content) for content in evidence))
        return _query_support_from_terms(self.clauses(query), available, version=self._version)

class LiteralQuerySupport(RequestQuerySupport):
    """Function-word-only structured lookup; not natural-language support.

    Store still owns candidate authorization and evidence admission. The BSC
    caller must check complete, case-sensitive literal roles before returning.
    """
    def __init__(self, query):
        super().__init__(query)
        self._clauses = (frozenset(self.tokens(query)),)

    def tokens(self, text):
        if text not in self._tokens:
            self._tokens[text] = tuple(TOKEN_RE.findall(normalize(text)))
        return self._tokens[text]

    def decision(self, query, evidence):
        result = super().decision(query, evidence)
        return QuerySupportDecision(result.supported, "bsc-literal-support-v1",
                                    result.supported_clauses, result.missing_tokens,
                                    result.rejection_reasons)


@dataclass(frozen=True)
class ProvenanceDecision:
    complete: bool
    status: str
    stale: str
    rejection_reasons: tuple[str, ...]

def provenance_decision(row):
    """Shared evidence gate; completeness alone never overrides explicit state.

    Missing columns retain the historical completeness-based default. Explicit
    legacy requires repair, and unknown states fail closed without reflecting
    arbitrary stored text in rejection metadata.
    """
    complete = row.get("provenance_complete") in (True, 1, "1", "true", "TRUE")
    status = row.get("provenance_status", "verified" if complete else "legacy")
    stale = row.get("stale_status", "current")
    reasons = []
    if not complete:
        reasons.append("provenance_incomplete")
    if status == "legacy":
        if complete:
            reasons.append("provenance_legacy")
    elif status not in {"verified", "imported"}:
        reasons.append("provenance_superseded" if status == "superseded" else "provenance_unverifiable")
    if stale not in {"current", "revalidated"}:
        reasons.append("stale_" + stale if stale in {"superseded", "unverifiable"} else "stale_unverifiable")
    return ProvenanceDecision(complete, status, stale, tuple(reasons))

@dataclass(frozen=True)
class SupportDecision:
 supported:bool; support_score:float; provenance_complete:bool; threshold_version:str; rejection_reasons:tuple[str,...]
def support_decision(row,*,threshold=.5,threshold_version="support-v1", applicable_revision=False):
 provenance=provenance_decision(row)
 reasons=[]; raw=row.get("support_score"); score=float(raw) if raw is not None else .5; complete=provenance.complete
 if score<threshold:reasons.append("support_below_threshold")
 reasons.extend(provenance.rejection_reasons)
 # Only Store may attest applicability after its interval and lineage SQL gates.
 if row.get("status") not in (None,"active") and not (applicable_revision and row.get("status")=="superseded"):reasons.append("stale_or_inactive")
 if row.get("superseded_by") and row.get("status")!="superseded":reasons.append("stale_or_inactive")
 if row.get("category") in {"secret","prompt_injection","do_not_remember","deleted","query_negative"}:reasons.append("permanently_ineligible")
 if row.get("conflict_status") in {"unresolved","conflict","resolved_alternative"}:reasons.append("unresolved_conflict" if row.get("conflict_status") != "resolved_alternative" else "conflict_alternative")
 d=SupportDecision(not reasons,score,complete,threshold_version,tuple(reasons))
 # Retrieval callers attest candidate applicability after Store SQL gates.
 # Non-retrieval validation/maintenance must not emit suppression events.
 if not d.supported and applicable_revision: _notify_stale_suppression(row, d.rejection_reasons)
 return d


# Hermes-only, before candidate discovery. Do not weaken the shared evidence
# gates or mix evidence from separate calls (a revision may have changed).
_RECALL_PHRASES = (
    ("rollout slot", "deploy window"), ("deployment window", "deploy window"),
    ("release window", "deploy window"), ("maintenance slot", "maintenance window"),
    ("is in charge of", "owns"), ("is responsible for", "owns"),
    ("has ownership of", "owns"), ("supervisor", "manager"),
    ("is part of", "member of"), ("belongs to", "member of"),
    ("due date", "deadline"), ("cutoff date", "deadline"),
    ("disaster recovery plan", "disaster recovery procedure"),
    ("sign in", "log in"), ("two factor authentication", "2fa"),
    ("time zone", "timezone"), ("working hours", "work hours"),
    ("preferred editor", "editor preference"), ("likes best", "prefers"),
    ("data retention period", "data retention duration"),
    ("restore from backup", "recover from backup"),
    ("repository", "repo"), ("database", "db"),
)
_RECALL_CANONICAL = dict(_RECALL_PHRASES)
_RECALL_REVERSE = {v: k for k, v in reversed(_RECALL_PHRASES)}


# Whole questions only: a bare "finished" can describe status, not a deadline.
# Keep one short, explicitly named subject; don't drop connective words during
# the subsequent bag-of-words support check.
_NAME_PART = r"[A-Z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*"
_NAMED_SUBJECT = rf"({_NAME_PART}(?: {_NAME_PART}){{0,2}})"
_NON_NAMES = _QUERY_FUNCTION_WORDS | _RELATION_TOKENS | {"it", "this", "that"}
_RECALL_QUESTIONS = (
    (re.compile(rf"(?i:when must) {_NAMED_SUBJECT} (?i:be (?:completed|finished))\??"), "deadline"),
    (re.compile(rf"(?i:whose responsibility is) {_NAMED_SUBJECT}\??"), "owner"),
)


def project_keywords(query):
    words = query.split()
    if not 3 <= len(words) <= 10 or not re.fullmatch(r'[A-Z][A-Za-z0-9_]{2,47}', words[0]):
        return None
    if not all(re.fullmatch(r'[A-Z][A-Za-z0-9_]{0,47}(?:#|\+\+)?', w) for w in words[1:]):
        return None
    if not any(re.search(r'[a-z][A-Z]|#|\+\+', w) for w in words[1:]):
        return None
    anchor = words[0].casefold()
    required = {w.casefold() for w in words}
    if len(required) != len(words) or required & {'and', 'or', 'not', 'who', 'what', 'where', 'why',
            'how', 'when', 'which', 'owns', 'owner', 'manager', 'member', 'role', 'is', 'does', 'has'}:
        return None

    def coverage(row):
        if not isinstance(row.get('entities'), list) or anchor not in row['entities']:
            return set()
        return required.intersection(re.findall(r'(?<![\w+#])[\w]+(?:#|\+\+)?(?![\w+#])',
                                                 row['content'].casefold()))

    return required, coverage


def complete_project_pair(query, rows):
    spec = project_keywords(query)
    if not spec or len(rows) != 2 or rows[0]['id'] == rows[1]['id']:
        return False
    required, coverage = spec
    left, right = map(coverage, rows)
    return (min(len(left), len(right)) > 1 and left | right == required
            and max(len(left), len(right)) < len(required)
            and query_support_decision(query, [r['content'] for r in rows], ordinary=True).supported)


def recall_variant(query):
    """One deterministic alternate, never a prefix, stem, or substring of an ID."""
    if len(query) > 4096 or re.search(r"[\"`]|\b(?:no|not|never|except|without|exclude)\b", query, re.I):
        return None
    for question, predicate in _RECALL_QUESTIONS:
        match = question.fullmatch(query)
        if match:
            subject = match[1]
            if any(word.casefold() in _NON_NAMES for word in subject.split()):
                return None
            return f"{subject} {predicate}"
    for mapping in (_RECALL_CANONICAL, _RECALL_REVERSE):
        pattern = r"(?<![\w./-])(?:" + "|".join(mapping) + r")(?![\w/-]|\.\w)"
        alternate = re.sub(pattern, lambda m: mapping[m[0].casefold()], query, flags=re.I | re.ASCII)
        if alternate != query and len(alternate) <= 4096:
            return alternate
    return None


_RECALL_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})")
_RECALL_TIME_SUFFIX = re.compile(
    r"\s+(?:(as of|on|during) (\d{4}-\d{2}-\d{2}(?:T[\d:.+Z-]+)?)|"
    r"(yesterday|last week|last month))\s*[?.]?$", re.I)


def _recall_time(value):
    if not isinstance(value, str) or not _RECALL_TIMESTAMP.fullmatch(value):
        raise ValueError("offset timestamp required")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc)
    except OverflowError:
        raise ValueError("invalid timestamp") from None


def _utc_text(value):
    return value.isoformat().replace("+00:00", "Z")


def recall_window(query, options, *, now=None):
    """Parse only anchored UTC calendar expressions; never widen invalid bounds."""
    bounds = dict(options)
    suffix = _RECALL_TIME_SUFFIX.search(query)
    if suffix:
        if bounds:
            raise ValueError("duplicate recall selectors")
        query = query[:suffix.start()].strip()
        kind, stamp, relative = suffix.groups()
        if relative:
            today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0)
            if relative.lower() == "last month":
                end = today.replace(day=1)
                start = (end - timedelta(days=1)).replace(day=1)
            elif relative.lower() == "last week":
                end = today - timedelta(days=today.weekday())
                start = end - timedelta(days=7)
            else:
                start, end = today - timedelta(days=1), today
        elif kind.lower() == "as of":
            bounds["as_of"] = stamp if len(stamp) > 10 else stamp + "T00:00:00Z"
        else:
            start = datetime.strptime(stamp, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            end = start + timedelta(days=1)
        if not bounds:
            bounds = {"overlap_start": _utc_text(start), "overlap_end": _utc_text(end)}
    if not query or bounds.keys() - {"as_of", "overlap_start", "overlap_end"}:
        raise ValueError("invalid recall arguments")
    parsed = {key: _recall_time(value) for key, value in bounds.items()}
    if len(parsed) > 1 and ("as_of" in parsed or parsed["overlap_start"] >= parsed["overlap_end"]):
        raise ValueError("invalid recall interval")
    return query, bounds


def _episode(row, bounds):
    # Require the native retained interval, not a current result with a similar date.
    if "t_invalid" not in row or "t_valid" not in row:
        return False
    start = _recall_time(row["t_valid"])
    end = None if row["t_invalid"] is None else _recall_time(row["t_invalid"])
    if end and start >= end:
        return False
    if "as_of" in bounds:
        point = _recall_time(bounds["as_of"])
        return start <= point and (end is None or point < end)
    return (("overlap_end" not in bounds or start < _recall_time(bounds["overlap_end"]))
            and ("overlap_start" not in bounds or end is None or end > _recall_time(bounds["overlap_start"])))


def rank_recall(rows, *, match, bounds, prefetch, now=None):
    """Heuristic evidence strength, not truth probability or an eligibility grant."""
    now = now or datetime.now(timezone.utc)
    ranked = []
    for row in rows:
        strength = {"direct": .95, "paraphrase": .80, "relationship": .65}[match]
        if bounds:
            if not _episode(row, bounds):
                continue
            freshness = "historical"
        else:
            volatile = (row.get("category") == "operational" or re.search(
                r"\b(?:temporary|incident|outage|deploy window|on-call|deadline)\b", row["content"], re.I))
            durable = row.get("category") in ("preference", "user_pref")
            days = 14 if volatile else 365 if durable else 90
            try:
                age = (now - _recall_time(row.get("updated_at"))).total_seconds() / 86400
            except ValueError:
                age = -1
            if age < 0:
                freshness = "unknown"
                strength *= .75
            else:
                freshness = "review" if age > days else "recent"
                strength /= 1 + age / (2 * days)
            if prefetch and freshness == "review":
                continue
        ranked.append(dict(row, match=match, freshness=freshness, confidence=round(strength, 3)))
    if bounds:
        ranked.sort(key=lambda r: _recall_time(r["t_valid"]))
    elif match != "relationship":
        ranked.sort(key=lambda r: -r["confidence"])
    return ranked


def recall_relationship_intent(query):
    """Reserve automatic graph reads for compound relation questions."""
    return len(set(query_support_tokens(query)) & _RELATION_TOKENS) >= 2


def recall_chain(query, rows, metadata):
    """One complete ordered path from AuthorityClient's validated projection.

    A result cap may omit selectors and local threat checks may drop witnesses.
    Never splice paths or treat an independently supported clause as the whole.
    """
    if not isinstance(metadata, dict) or metadata.get("evidence_policy") != "lexical_chain_not_entailment":
        return []
    index = {(row["id"], row["revision"]): row for row in rows}
    clauses = query_support_clauses(normalize_query_support_input(query))
    for selectors in metadata["chains"]:
        keys = [(s["id"], s["revision"]) for s in selectors]
        if not keys or not all(key in index for key in keys):
            continue
        chain = [index[key] for key in keys]
        terms = {token for row in chain for token in query_support_tokens(row["content"])}
        if clauses and all(clause <= terms for clause in clauses):
            return chain
    return []
