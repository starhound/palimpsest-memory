"""Offline context evaluation helpers, NOT production prompt or budget enforcement.
Compatibility names are lazily re-exported from adapters.context_schema.
"""
from __future__ import annotations
import hashlib,json,re,time
from dataclasses import dataclass,field
from typing import Any

# ---------------------------------------------------------------------------
# Issue 40 - UTF-8 byte budget accounting
# ---------------------------------------------------------------------------

def utf8_byte_len(text: str) -> int:
    """Return the number of UTF-8 encoded bytes for *text*."""
    return len(text.encode("utf-8"))


def apply_byte_budget(
    items: list,
    budget: int,
    header: str = "",
    content_key: str = "content",
    overhead_per_item: int = 4,
) -> tuple:
    """Estimate a content-only selection, not a final serialized envelope budget.

    Returns (kept, used_bytes, truncated).  Each item must have *content_key*.
    *overhead_per_item* is a caller-supplied guess. IDs, citations, JSON escapes
    and final framing are not measured here. Callers must measure final output.
    Items that individually exceed the remaining budget are skipped, not split.
    """
    used = utf8_byte_len(header)
    kept: list = []
    truncated = False

    for item in items:
        content = str(item.get(content_key, ""))
        cost = utf8_byte_len(content) + overhead_per_item
        if used + cost > budget:
            truncated = True
            continue
        kept.append(item)
        used += cost

    return kept, used, truncated


# ---------------------------------------------------------------------------
# Issue 39 - Context delivery instrumentation
# ---------------------------------------------------------------------------

@dataclass
class ContextDeliveryEvent:
    """Caller-reported delivery summary; not observed prompt-boundary evidence.

    This records the *decision* made about each result: whether it was included
    in the prompt, skipped due to budget, or skipped for another policy reason.
    This helper has no prompt-builder/model-call hook and cannot verify those
    caller assertions. It stores no raw memory/query text; supplied IDs still
    need validation/redaction/retention at the real harness boundary.
    """
    turn_id: str
    session_id: str
    provider: str
    query_hash: str          # sha256 of the query string
    eligible_count: int      # results returned by provider
    included_count: int      # results actually framed into the prompt
    skipped_budget: int      # results skipped because budget was exhausted
    skipped_policy: int      # results skipped for policy reasons
    byte_estimate: int       # UTF-8 bytes of delivered context
    prompt_included: bool    # True only when context was actually inserted
    truncated: bool
    provider_only: bool      # True when provider returned results but none reached prompt
    ts: float = field(default_factory=time.monotonic)

    def as_dict(self) -> dict:
        return {
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "provider": self.provider,
            "query_hash": self.query_hash,
            "eligible_count": self.eligible_count,
            "included_count": self.included_count,
            "skipped_budget": self.skipped_budget,
            "skipped_policy": self.skipped_policy,
            "byte_estimate": self.byte_estimate,
            "prompt_included": self.prompt_included,
            "truncated": self.truncated,
            "provider_only": self.provider_only,
        }


def make_delivery_event(
    *,
    turn_id: str,
    session_id: str,
    provider: str,
    query: str,
    provider_results: list,
    included_results: list,
    context_text: str,
    policy_skipped: int = 0,
) -> ContextDeliveryEvent:
    """Summarize caller-supplied lists/text; does not observe model delivery.

    prompt_included is inferred, not evidence of a final model request. Only an
    actual prompt assembly/handoff hook could establish issue 39 acceptance.

    *provider_results* - raw results from the provider (before any filtering).
    *included_results* - subset actually placed in the prompt context.
    *context_text* - the framed text passed to the model prompt.
    *policy_skipped* - count of results dropped by policy (category, rejection).
    """
    eligible = len(provider_results)
    included = len(included_results)
    budget_skipped = eligible - included - policy_skipped
    prompt_included = bool(context_text and included > 0)
    provider_only = eligible > 0 and not prompt_included
    return ContextDeliveryEvent(
        turn_id=turn_id,
        session_id=session_id,
        provider=provider,
        query_hash=hashlib.sha256(query.encode("utf-8")).hexdigest(),
        eligible_count=eligible,
        included_count=included,
        skipped_budget=max(0, budget_skipped),
        skipped_policy=policy_skipped,
        byte_estimate=utf8_byte_len(context_text),
        prompt_included=prompt_included,
        truncated=budget_skipped > 0,
        provider_only=provider_only,
    )


# ---------------------------------------------------------------------------
# Issue 41 - Safe turn attribution
# ---------------------------------------------------------------------------

@dataclass
class TurnAttributionRecord:
    """Privacy-safe record linking a retrieval event to a turn.

    Stores IDs, counts, policy versions, and a hash of the query.
    Does NOT store raw transcript text or conversation content.
    """
    attribution_id: str
    turn_id: str
    session_id: str
    conversation_id: str
    memory_ids: tuple
    event: str                   # supplied / used / cited / contradicted
    count: int
    policy_version: str
    query_hash: str              # sha256 of the query, never raw query text
    ts: float = field(default_factory=time.time)

    def as_dict(self) -> dict:
        return {
            "attribution_id": self.attribution_id,
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "conversation_id": self.conversation_id,
            "memory_ids": list(self.memory_ids),
            "event": self.event,
            "count": self.count,
            "policy_version": self.policy_version,
            "query_hash": self.query_hash,
        }

    def has_raw_text(self) -> bool:
        """True if any ID field suspiciously looks like raw transcript.
        Used in tests to confirm no prose leaked in.
        """
        prose_fields = [
            self.turn_id, self.session_id, self.conversation_id, self.attribution_id
        ]
        # IDs are short and opaque; if any looks like prose (spaces + many words) flag it.
        return any(len(f.split()) > 4 for f in prose_fields)


_ATTRIBUTION_POLICY_VERSION = "attribution-v1"
_VALID_EVENTS = {"supplied", "used", "cited", "contradicted"}


def make_turn_attribution(
    *,
    attribution_id: str,
    turn_id: str,
    session_id: str,
    conversation_id: str,
    memory_ids: list,
    event: str,
    query: str,
) -> TurnAttributionRecord:
    """Build a TurnAttributionRecord; raises ValueError for invalid inputs."""
    if not turn_id or not session_id:
        raise ValueError("turn_id and session_id are required")
    if event not in _VALID_EVENTS:
        raise ValueError(f"event must be one of {sorted(_VALID_EVENTS)}")
    if not all(isinstance(mid, str) and mid for mid in memory_ids):
        raise ValueError("memory_ids must be non-empty strings")
    return TurnAttributionRecord(
        attribution_id=attribution_id,
        turn_id=turn_id,
        session_id=session_id,
        conversation_id=conversation_id,
        memory_ids=tuple(memory_ids),
        event=event,
        count=len(memory_ids),
        policy_version=_ATTRIBUTION_POLICY_VERSION,
        query_hash=hashlib.sha256(query.encode("utf-8")).hexdigest(),
    )


# ---------------------------------------------------------------------------
# Issue 38 - Bounded followup retrieval hooks
# ---------------------------------------------------------------------------

_FOLLOWUP_MAX_ITERATIONS = 1      # only one followup pass per turn
_FOLLOWUP_MIN_QUERY_CHANGE = 0.3  # Jaccard distance required to treat as a new query


def _token_set(text: str) -> frozenset:
    return frozenset(re.findall(r"[a-z0-9]{3,}", text.lower()))


def _jaccard_distance(a: frozenset, b: frozenset) -> float:
    """Jaccard distance in [0,1].  0 = identical, 1 = disjoint."""
    if not a and not b:
        return 0.0
    union = a | b
    return 1.0 - len(a & b) / len(union)


def needs_followup_retrieval(
    original_query: str,
    new_entities: list,
    already_retrieved_queries: list,
) -> tuple:
    """Decide whether a followup retrieval is warranted and return the new query.

    Returns (should_retrieve, followup_query).
    Returns (False, "") when:
      - no new entities were found;
      - the new query is too similar to one already retrieved (no change);
      - the iteration budget is exhausted.

    The followup query is a minimal extension of the original query with the
    first new entity appended; never synthesised prose.
    """
    if not new_entities:
        return False, ""

    # Build followup query from first new entity only (bounded).
    first_entity = str(new_entities[0]).strip()
    if not first_entity:
        return False, ""

    followup = f"{original_query.strip()} {first_entity}".strip()
    followup_tokens = _token_set(followup)

    # Suppress if we already issued a sufficiently similar query.
    for past_query in already_retrieved_queries:
        past_tokens = _token_set(past_query)
        if _jaccard_distance(followup_tokens, past_tokens) < _FOLLOWUP_MIN_QUERY_CHANGE:
            return False, ""

    return True, followup


@dataclass
class FollowupRetrievalResult:
    """Result of a bounded followup retrieval attempt."""
    attempted: bool
    followup_query: str
    suppressed_reason: str         # "" when attempted, else reason for suppression
    new_results: list = field(default_factory=list)
    original_query: str = ""
    iteration: int = 1
    bound: int = _FOLLOWUP_MAX_ITERATIONS

    @property
    def bounded(self) -> bool:
        return self.iteration <= self.bound


def run_followup_retrieval(
    original_query: str,
    new_entities: list,
    already_retrieved_queries: list,
    retrieve_fn,
    *,
    iteration: int = 1,
) -> FollowupRetrievalResult:
    """Execute a bounded single followup retrieval if warranted.

    *retrieve_fn* is called at most once and must accept a query string and
    return a list of result dicts.  Results are not deduplicated against the
    original set here; callers should filter.

    iteration > _FOLLOWUP_MAX_ITERATIONS suppresses the retrieval.
    """
    if iteration > _FOLLOWUP_MAX_ITERATIONS:
        return FollowupRetrievalResult(
            attempted=False,
            followup_query="",
            suppressed_reason="iteration_budget_exhausted",
            original_query=original_query,
            iteration=iteration,
        )

    should, followup_query = needs_followup_retrieval(
        original_query, new_entities, already_retrieved_queries
    )
    if not should:
        return FollowupRetrievalResult(
            attempted=False,
            followup_query=followup_query,
            suppressed_reason="no_change" if not followup_query else "query_too_similar",
            original_query=original_query,
            iteration=iteration,
        )

    results = list(retrieve_fn(followup_query))
    return FollowupRetrievalResult(
        attempted=True,
        followup_query=followup_query,
        suppressed_reason="",
        new_results=results,
        original_query=original_query,
        iteration=iteration,
    )
