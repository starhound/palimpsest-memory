"""Shared deterministic lexical/entity matching and support gates."""
from __future__ import annotations
import re
from contextvars import ContextVar
from dataclasses import dataclass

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
