"""Read-only topic hints for a trusted, already authorized OpenSearch authority.

Not a client API or access grant. Keep hints inside the source's authority;
recheck caller access separately and revalidate each hint before later use.
"""

from dataclasses import dataclass

from palimpsest.domains.cognition.ingestion_topics import (
    IngestionTopicProposal,
    _infer_proposal,
)
from palimpsest.domains.opensearch.authority import _ID, _now
from palimpsest.redaction import redact


@dataclass(frozen=True, kw_only=True)
class OpenSearchTopicProposal(IngestionTopicProposal):
    cluster_uuid: str
    index_uuid: str


def _sources(authority, ids):
    # Pin the concrete index around each realtime batch. Check every row at
    # the same time after readback; this is not a cross-document transaction.
    authority.verify()
    docs = authority._recall_docs(ids)
    authority.verify()
    observed = _now()
    return {
        ident: authority._public(ident, doc["_source"])
        for ident, doc in zip(ids, docs, strict=True)
        if authority._current_hybrid_eligible(
            doc, ident, prefetch=False, observed=observed
        )
    }


def _pending(authority, ids, accepted=None):
    try:
        identity = authority.identity()
        initial = _sources(authority, ids)
        pending = []
        for ident, before in initial.items():
            if accepted is not None and before != accepted:
                continue
            entities = before["entities"]
            if (
                redact(before["content"])[1]
                or redact(before["source"])[1]
                or not isinstance(entities, list)
                or len(entities) > 32
                or any(not isinstance(e, str) or len(e) > 128 for e in entities)
            ):
                continue
            row = dict(
                before,
                visibility="authority-only",
                owner_agent=None,
                owner_deployment=None,
            )
            proposal = _infer_proposal(ident, (row, before["revision"], entities))
            if proposal.status == "pending":
                pending.append(
                    OpenSearchTopicProposal(
                        **vars(proposal),
                        cluster_uuid=identity["cluster_uuid"],
                        index_uuid=identity["index_uuid"],
                    )
                )
        if not pending:
            return ()
        current = _sources(authority, [p.record_id for p in pending])
        return tuple(
            p for p in pending if current.get(p.record_id) == initial[p.record_id]
        )
    except (KeyError, TypeError, ValueError, RuntimeError, OSError):
        # Optional classification must not turn a committed write into a retry.
        return ()


def rebuild_ingestion_topic_proposals(authority, source_ids, *, enabled=False):
    """Rebuild independent single-source proposals in input order.

    Omit ineligible or changed sources without discarding unrelated proposals.
    An incomplete read makes the entire batch unusable. No search or promotion.
    """
    if type(source_ids) not in (list, tuple):
        raise ValueError("expected a bounded list or tuple of source IDs")
    ids = list(source_ids[:33])
    if (
        not 1 <= len(ids) <= 32
        or any(type(i) is not str or not _ID.fullmatch(i) for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("expected 1 through 32 distinct OpenSearch memory IDs")
    return _pending(authority, ids) if enabled is True else ()


def _current(authority, ident, accepted=None):
    if type(ident) is not str or not _ID.fullmatch(ident):
        return None
    proposals = _pending(authority, [ident], accepted)
    return proposals[0] if proposals else None


def derive_ingestion_topics(authority, accepted_record, *, enabled=False):
    """Bind a proposal to the exact public result of remember or correct."""
    if (
        enabled is not True
        or type(accepted_record) is not dict
        or type(accepted_record.get("revision")) is not int
    ):
        return None
    return _current(authority, accepted_record.get("id"), accepted_record)


def revalidate_ingestion_proposal(authority, proposal):
    """Reject stale revisions, changed hints and lookalike restored indices."""
    if (
        type(proposal) is not OpenSearchTopicProposal
        or type(proposal.revision) is not int
        or proposal.recallable is not False
        or proposal.status != "pending"
        or proposal.namespace != authority.namespace
        or proposal.workspace != authority.workspace
    ):
        return False
    return _current(authority, proposal.record_id) == proposal
