# Opt-in derived knowledge ledger

`palimpsest.domains.cognition.derived_knowledge.DerivedKnowledge` stores a
summary or explicitly reviewed fact in an `OpenSearchAggregate` separate from
the authoritative memory index. Each derived payload names exact source IDs,
revisions, content digests, and validity bounds. `read()` rechecks authoritative
current revision/state before returning text; source correction, supersession,
expiry, deletion, or forgetting therefore withholds the derived output even if
an invalidation event was missed. A derived summary is not a reviewed fact;
`reviewed=True` is accepted only when a configured trusted `review_verifier`
affirmatively validates a revision-bound review evidence selector. The exact
selector is persisted and checked again before a reviewed fact is returned.
Without a verifier, reviewed-fact synthesis and reads fail closed.

`reconcile(resource_ids, after=...)` is a bounded repair pass (`max_scan` per
call) and returns a continuation cursor and an invalidation count. For restart
recovery, `reconcile_pending(after=...)` enumerates the aggregate ledger directly
in stable resource-ID order, processes one bounded page, and returns its cursor;
no caller-provided event list is needed. Continue until `has_more` is false.
`read()` remains authoritative at each access, so a missed or not-yet-processed
page cannot make a stale summary readable. Enumeration is not a transaction with
a concurrent source write. A forgotten derived row is withheld in the ledger
and reports `backup_erasure_claimed: false`; no backup or replica erasure is
asserted. This module is opt-in and is not wired into default retrieval,
candidate adjudication, or orchestration.

Synthetic coverage: `PYTHONPATH=. /home/starhound/projects/pal-021-validation/ci/bin/python -B -m unittest tests.test_derived_knowledge` exercises exact revision binding, source correction/expiry/forget withdrawal, missed-event enumeration after reconstruction and bounded pagination using disposable in-memory search fixtures. Consumer projection/cache integration remains outside this module.
