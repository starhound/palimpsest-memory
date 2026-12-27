# Execution and result limits

Interpret partial results, explicit gaps and request-local caches. The examples use the [reviewed alternatives and episode steps](bsc-projection.md) with a [configured client](bsc-client.md).

## Bounded BSC result counts and display omissions { #bounded-bsc-result-counts-and-display-omissions }

Both `bsc_sequence_recall` and `bsc_association_recall` return
`observed_result_count` and `omitted_result_count`. These count eligible **source
rows in the bounded candidate window**, after final lifecycle readmission and
before the display limit. The latter is `max(0, observed_result_count - limit)`;
the returned row count is their difference. Two alternative values at one
position are two evidence rows, not two observed positions. A caller can now
explicitly say “one displayed, one additional admitted evidence row omitted”
instead of confusing a limit-one result with the entire observed evidence.

For two reviewed `Cedar | step:1 | ...` alternatives, either recall at `limit=1`
reports observed **2**, omitted **1**, while retaining the existing ambiguity
metadata and the displayed row's citation. After forgetting one source, a fresh
recall reports observed **1**, omitted **0**. Pending, excluded, expired, foreign
or late-forgotten rows do not inflate either count. No additional content or IDs
from omitted rows are returned by these two fields.

```python
packet = client.bsc_sequence_recall("Cedar", limit=1)
print(packet["observed_result_count"], packet["omitted_result_count"])
# 2 1 for the two separately reviewed alternatives.
```

These are **not corpus totals, pagination cursors, uniqueness certificates or
completeness guarantees**. At most 64 candidate rows are inspected; authorized
sources outside that window remain uncounted. Zero omissions means only that
the admitted window fits the display limit. `exhaustive=false` and the sequence
`complete_sequence=false` remain unchanged. Selection, ranking, scope, source
admission, projection invalidation and read-only behavior are unchanged.

## Observed episode interior gaps { #observed-episode-interior-gaps }

Literal episode recall returns `observed_positions` (sorted unique positions)
and `missing_interior_positions` (absent positions strictly between the lowest
and highest observed positions). For reviewed `Cedar | step:1 | Review backup`
and `Cedar | step:3 | Review restore`, a call with `limit=1` still reports
`observed_positions: [1, 3]` and `missing_interior_positions: [2]`. A caller can
surface that gap for review rather than silently present a contiguous procedure.
No action is inferred for the missing position.

These fields use fully admitted source rows after the final lifecycle readback,
**before display truncation**, preserving all existing citations and competing
values. They describe the bounded candidate window, not the entire collection:
an absent source may be unrecorded, excluded, expired, outside the 64-candidate
window or no longer authorized. Empty and single-position evidence have no
interior gap; that does not prove the beginning/end or completeness. Both
`exhaustive` and `complete_sequence` remain false. Explicit zero-based positions
are supported, but no starting convention, chronology, winner or dependency is
guessed. No new read-time writes or production capture/approval is introduced.

```python
packet = client.bsc_sequence_recall("Cedar", limit=1)
print(packet["observed_positions"], packet["missing_interior_positions"])
# [1, 3] [2] for the two explicitly reviewed example sources.
```

## Bounded reads of malformed BSC projections { #bounded-reads-of-malformed-bsc-projections }

Native text, role-association and episode-sequence caches reject malformed
persisted payloads **inside the SQLite selection**, before sqlite3 decodes the
payload into Python. Selection requires the exact current source identity,
BLOB vectors of the configured dimension and a 64-byte text checksum. The SQL
guard measures checksum bytes so a NUL character cannot hide an oversized
suffix from SQLite's text-length function. Existing
checksum verification still runs afterward. Invalid, foreign, incorrectly typed
or oversized derived rows fall back to deterministic encoding of the already
admitted source; no read-time repair, schema change or source-policy waiver is
introduced. Valid projections remain usable after read-only restart.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_projection_read_bounds -v
```

## Resume from an explicit episode position { #resume-from-an-explicit-episode-position }

`bsc_sequence_recall` accepts optional `from_position` (strict integer 0..255,
 default 0). Select only literal episode positions **at or after** that boundary
before display truncation. Counts, observed/interior-gap and ambiguity fields
refer to the selected, finally re-admitted evidence. It does not mark work done,
choose among alternatives, infer a next action, or certify completeness.

```bash
python -m palimpsest.cli --db /path/to/existing-memory.db bsc-sequence-recall Cedar --from-position 3 --limit 1
```

Python `LocalClient`/`RemoteClient.bsc_sequence_recall("Cedar", from_position=3)`
and MCP/Hermes `memory_bsc_sequence_recall` expose the same option. HTTP uses the
canonical `bsc_sequence_recall` operation. Source citations, consent/provenance,
scope, expiry and forget checks remain authoritative. A late forget removes the
selected source before return; a read-only restart can use rebuilt projections.

Selection operates **within the existing 64-candidate admission window**, not
before global candidate discovery. An empty selection cannot prove that later
positions do not exist elsewhere. `exhaustive=false` and `complete_sequence=false`
remain unchanged; this is not exhaustive pagination or a durable resume cursor.
Omitting the option (or using zero) preserves the existing decoded packet.

## Selected episode projection work { #selected-episode-projection-work }

Episode recall applies the exact literal episode and `from_position` selection
**before looking up derived sequence projections**. Excluded prefix, malformed
and wrong-case source rows no longer cause sequence-cache payload decoding. An
empty selection does not open the projection lookup. This narrows work only;
the same authorized 64-candidate window is discovered first, the display limit
is applied afterward, and final source eligibility is still rechecked. Missing
or corrupt selected projections retain deterministic request-local fallback.
No schema, public arguments, ranking, evidence or read-time writes change.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_sequence_selection -v
```

## Selected association projection work { #selected-association-projection-work }

Literal association recall filters exact subject/relation and valid fields
**before looking up derived role-bound projections**. It still discovers the
same authorized, bounded 64-candidate window first. Only fully matching sources
enter cache lookup; an empty literal selection skips lookup entirely. Display
limits remain later, so omitted evidence and observed competing values are not
hidden. Final source/lifecycle readmission, citations, fallback encoding and
read-only state are unchanged. This is not a new ranker or broader retrieval.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_association_selection -v
```

## Final BSC rebuild expiry admission { #final-bsc-rebuild-expiry-admission }

An explicit `bsc_rebuild` checks the whole source batch again after projection
publication and readback, immediately before acknowledging it. Evidence can
expire while those writes run even if encoding finished before its deadline.
A source at its expiry boundary refuses the **whole** rebuild; newly created
projection tables and replacement rows roll back together. Existing warm caches
are preserved on refusal. Source-authorized recall still independently checks
current eligibility and never treats a cached vector as evidence authority.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_publication_expiry -v
```

## Request-local BSC association value reuse { #request-local-bsc-association-value-reuse }

`bsc_association_recall` now encodes each distinct fallback literal value once
per request, even when several admitted source rows repeat that value. Every
source remains a separate evidence row with its original citation. Display
counts, competing values, exact case/roles and final lifecycle readmission are
unchanged. Persisted projections retain their own validated payloads; no cached
row supplies authority for another row. Reuse is request-local, bounded by the
existing 64-source window, and performs no read-time writes or provider calls.

Use the unchanged CLI, authenticated HTTP, MCP or Hermes operation. For example:

```bash
python -m palimpsest.cli --db /path/to/existing-memory.db bsc-association-recall Cedar "next action"
PYTHONPATH=. python -m unittest tests.test_bsc_association_value_reuse -v
```

## Request-local episode fallback encoding reuse { #request-local-episode-fallback-encoding-reuse }

`bsc_sequence_recall` shares each distinct deterministic fallback value atom
and one episode atom within the current authorized request. Different positions
still receive their own permutation/binding, and every source keeps its original
citation. Literal case, gaps, ambiguity, display counts, `from_position`, the
64-source admission bound and final lifecycle readmission remain unchanged.
Persisted payloads retain independent validation; no source lends cache authority
to another. No cross-request cache, schema/provider or read-time write is added.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_sequence_value_reuse -v
```

## Algebraic consistency of cached BSC bindings { #algebraic-consistency-of-cached-bsc-bindings }

A valid payload checksum does not prove that a stored association binding belongs
to the requested subject/relation, or that an episode binding belongs to its
literal episode/position. Recall now checks that unbinding recovers the cached
value vector exactly. If not, it deterministically re-encodes the admitted source
value and performs the normal binding/unbinding path; it does not return an
incorrect similarity or repair the persisted cache during a read.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_binding_consistency -v
```

This is an algebraic consistency check, **not cryptographic cache authenticity**
or proof that an arbitrarily coordinated binding/value pair encodes the claimed
source value. SQLite source authorization, scope, provenance and final lifecycle
readmission remain authoritative. No new ranker, schema, read-time write, provider
call or production activation is introduced. Synthetic integrity evidence is not
representative human multi-session task benefit or release/deployment acceptance.

## Empty literal association admission avoids encoding { #empty-literal-association-admission-avoids-encoding }

If the authorized 64-source window contains no valid exact subject/relation
match, `bsc_association_recall` returns its existing `insufficient_evidence` /
`no_eligible_literal_association` packet without constructing BSC role atoms.
This includes absent sources, lexical matches with different literal roles and
sources excluded by scope, provenance or forgetting. No global absence or
completeness is inferred; `exhaustive=false` remains unchanged. Positive recall
still performs the normal binding/unbinding and final lifecycle admission; an
encoder failure is not disguised as a successful positive result.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_association_empty -v
```

## Final BSC rebuild admission cannot invalidate certified writes { #final-bsc-rebuild-admission-cannot-invalidate-certified-writes }

`bsc_rebuild` repeats exact text/association/sequence projection readback after
its final clock and eligibility check. An owned synchronous clock/lifecycle
callback can otherwise mutate source state or invalidate derived rows after an
earlier successful readback. Such a rebuild now refuses instead of acknowledging
rows that SQLite no longer retains, and the complete transaction rolls back.
The existing expiry sample still follows the first complete readback; no expiry,
source admission, scope or authorization check is removed or moved earlier.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_final_rebuild_readback -v
```

This deliberately adds bounded SELECT work to an explicit rebuild, not ordinary
recall or read-time cache repair. It is not a latency improvement, a distributed
lock, physical erasure, power-loss proof or representative human multi-session
task gain. Source-authorized reads still enforce expiry after the final sampled
instant. Verified source is not production installation, activation or release.

[← Techniques](engine-techniques.md) · [Next: Experimental projection contracts →](bsc-experimental.md)