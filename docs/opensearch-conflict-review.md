# OpenSearch conflict review scope

The native OpenSearch MCP exposes authenticated, read-only `memory_conflict_explain` and `memory_conflict_review`. Explain reads both scoped IDs in realtime and always abstains rather than choosing a winner. Review nominates similar claims from at most 150 current candidates, using shared entities and the same word-overlap threshold as SQLite. It checks candidate versions and eligibility against realtime readback. OpenSearch orders the discovery window by its update timestamp, not SQLite's creation timestamp; equal review results are not guaranteed outside the shared scope and candidate window.

The Python authority client exposes `conflict_review(limit=50)`. It verifies the configured authority with the same read credential before asking for claim pairs and rejects malformed or duplicate results. An empty list means no pairs qualified in the bounded window, not that the store contains no conflicts.

This is not full SQLite conflict lifecycle parity. OpenSearch does not persist SQLite's conflict status/group fields or immutable `conflict_events`; `memory_conflict_history` and `memory_conflict_resolve` are not registered. Resolution needs to bind both exact source revisions, the actor/request replay identity, and authoritative recall eligibility. A separate event write alone does not atomically update the source records. Evidence review (`memory_evidence_review`) is a separate provenance operation.

Do not treat the read-only paths as completion of conflict lifecycle parity.
