"""Read-only topic hints for a trusted, already authorized OpenSearch authority.

Not a client API or access grant. Keep hints inside the source's authority;
recheck caller access separately and revalidate each hint before later use.
"""

from dataclasses import dataclass

from palimpsest.domains.cognition.ingestion_topics import (
    IngestionTopicProposal,
    _infer_proposal,
)
from palimpsest.domains.opensearch.authority import _ID
from palimpsest.redaction import redact


@dataclass(frozen=True, kw_only=True)
class OpenSearchTopicProposal(IngestionTopicProposal):
    cluster_uuid: str
    index_uuid: str


def _current(authority, ident, accepted=None):
    if not isinstance(ident, str) or not _ID.fullmatch(ident):
        return None
    try:
        identity = authority.identity()
        # Inspect is insufficient: future, canary and conflict rows may be inspectable.
        before = authority._recall_current_source(ident)
        if accepted is not None and before != accepted:
            return None
        entities = before["entities"]
        if (
            redact(before["content"])[1]
            or redact(before["source"])[1]
            or not isinstance(entities, list)
            or len(entities) > 32
            or any(not isinstance(e, str) or len(e) > 128 for e in entities)
        ):
            return None
        row = dict(
            before, visibility="authority-only", owner_agent=None, owner_deployment=None
        )
        proposal = _infer_proposal(ident, (row, before["revision"], entities))
        if (
            proposal.status != "pending"
            or authority._recall_current_source(ident) != before
        ):
            return None
        return OpenSearchTopicProposal(
            **vars(proposal),
            cluster_uuid=identity["cluster_uuid"],
            index_uuid=identity["index_uuid"],
        )
    except (KeyError, TypeError, ValueError, RuntimeError, OSError):
        # Optional classification must not turn a committed write into a retry.
        return None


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
