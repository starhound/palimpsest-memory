# Missing recall and policy comparisons

Inspect a search snapshot before comparing or rolling back presentation policies.

## Diagnosing missing recall { #diagnosing-missing-recall }

Check these in order before changing thresholds:

1. **Availability:** does authenticated health succeed? Is a failure reported explicitly?
2. **Scope:** is the current principal querying the intended namespace/workspace?
3. **Eligibility:** inspect lifecycle, provenance, stale/conflict and suppression state.
4. **Support:** does the query match supported lexical, clause or typed-entity evidence?
5. **Filters and limits:** verify the requested time, policy, cursor and budget contracts.
6. **Controls:** prove one known eligible positive and one unrelated negative query.

Do not lower thresholds just to make a favored example appear. A returned claim still needs independent task-level verification when used for a consequential decision.

<div class="pm-next" markdown>
[← Architecture](architecture.md) [Next: techniques and algorithms →](engine-techniques.md) [Use the local viewer](local-ui.md)
</div>


## Inspect the returned search snapshot { #inspect-the-returned-search-snapshot }

Lifecycle labels come from each returned result. An unknown or absent value
stays unknown, and “No recorded conflict” does not establish agreement. Category,
freshness and provenance filters narrow only the retained response rows. The
original returned order, rank and IDs remain intact. Zero visible rows after a
local filter does not mean the engine returned no results.

The search receipt previews the submitted query, exact returned IDs and
validated scope/retrieval metadata from that same successful response. It
excludes statement content and does not infer a timestamp from the browser’s
clock. Review the query and scope before explicitly copying them. Clipboard
failure leaves selectable text and reports failure. A transient search failure
can retain the previous response under its original query; permission loss
withdraws protected rows and receipts.

Memory statements and passage context are labeled separately. The current
memory-search API returns an exact citation handle rather than a source-passage
excerpt, so passage context is shown as not returned. The UI does not substitute
the statement, synthesize missing evidence or fetch a provider passage silently.

## Preview and roll back the optional result policy { #preview-and-roll-back-the-optional-result-policy }

Admin-only `retrieval_policy_rollback_preview` and
`retrieval_policy_rollback_apply` review a bounded scope-authorized query window
and compare-and-swap a persistent optional result-diversity selection. The
absent selection preserves the normal routing; an explicit selection affects
otherwise unoverridden Service `search`/`search_hybrid`, while a per-request
policy, interval or subject selection bypasses it. The preview does not simulate
BSC or provider ranking and reports these as unsupported. It includes no source
content or labels. See the [preview and rollback contract](retrieval-policy-rollback.md).

## Compare presentation policies on a shared query window { #compare-presentation-policies-on-a-shared-query-window }

`retrieval_policy_compare` is an admin diagnostic available through Service and
HTTP. It compares `lexical-v1` ordering with any explicit
`result-diversity-v1`–`result-diversity-v4` policy, or compares two diversity
configurations. Both arms consume the same authorized, query-supported window
at one fixed `as_of` instant. Normal `search_hybrid` defaults are unchanged;
BSC, embeddings, relationship policies, typo fallback and expansion policies
are outside this comparison version.

A complete response contains `arms.left` and `arms.right` with scoped IDs,
one-based ranks and a small allowlist of actual selection reasons. `deltas`
contains the union of those returned IDs: missing ranks are null, and
`rank_delta = left_rank - right_rank` is positive when the right arm moves a
record earlier. There is no quality winner. Diversity counters describe the
policy's presentation choices; source labels do not establish independent
authority. The response contains no fact text, source labels or raw query.
`query_sha256` binds the exact supplied query.

`corpus_revision` fingerprints the authorized query window, witness revisions,
ordering scores, scope, instant and current admission policy. It identifies
that comparison's corpus inputs, rather than a durable database-wide commit
number. A single SQLite read snapshot supplies both arms, including when a
concurrent writer commits. Another request can observe a newer window.

| Shared bound | Default / maximum |
| --- | --- |
| Returned records per arm | 5 / 20 |
| Candidate window | 256 admitted packets; a capacity refusal marks the comparison incomplete |
| Logical work across extraction and both selectors | 32,768 steps |
| SQLite work across the request | 200,000 VM instructions |
| SQLite value/record size | 16 KiB |
| Complete serialized JSON body | 32 KiB |
| Query | 2,048 UTF-8 bytes |

`candidate_limit`, `work_limit` and `sql_step_limit` can request smaller bounds.
Neither arm can reset the budget or choose a separate candidate limit. SQL write
and schema/attachment operations are denied on the comparison connection. The
operation creates no attribution, fact, vector or policy records, and calls no
embedding provider. It requires its own read snapshot and rejects a caller-owned
transaction or read session. Current freshness configurations above 100 rules
or 128-character versions/selectors are refused for bounded comparison.

If a candidate, work, row-size or output limit is reached, `complete=false` and
`truncation_reasons` explains the boundary. Both arms' results and deltas are
withheld so that a partial execution cannot look like a measured difference.
A refusal is separate from a complete empty result for an unsupported query.
These work/data limits do not promise a wall-clock deadline or total process
heap ceiling. Bounded reads require Python 3.11+ SQLite limit support; runtimes
without it receive an explicit refusal. The operation is not exposed through
MCP, CLI or the viewer in this version.

Run this synthetic example from the installed source checkout:

```python
import json
import tempfile
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store

with tempfile.TemporaryDirectory(prefix="palimpsest-comparison-") as directory:
    store = Store(Path(directory) / "memory.sqlite3",
                  namespace="docs/demo", workspace="lab")
    service = Service(store, require_principal=True)
    service.security.provision("operator", "demo", "lab", "admin",
                               token="synthetic-demo-only-admin")
    principal = service.security.authenticate("synthetic-demo-only-admin")
    def call(operation, **arguments):
        return service.dispatch(operation, arguments, principal=principal)

    # Explicit confirmation is confined to these new synthetic fixture claims.
    for index, source in enumerate(("synthetic-a", "synthetic-a", "synthetic-b")):
        fact = call("remember", content="Cedar backup uses encrypted snapshots" + "." * index,
                    source=source, t_valid="2000-01-01T00:00:00Z")
        call("provenance_repair", id=fact["id"], user_confirmed=True)
    with store._connection() as db:
        before = tuple(db.iterdump())
    report = call("retrieval_policy_compare", query="Cedar backup", limit=2,
                  left_policy={"version": "lexical-v1"},
                  right_policy={"version": "result-diversity-v2", "relevance_floor": 0.5},
                  as_of="2030-01-01T00:00:00Z")
    assert report["complete"]
    with store._connection() as db:
        assert before == tuple(db.iterdump())
    print(json.dumps({key: report[key] for key in (
        "complete", "corpus_revision", "deltas"
    )}, indent=2))
```

For HTTP, send the same operation and arguments to `/v1/dispatch` using an
existing scoped admin credential. See the [operation catalog](reference/operations.md)
for fields. The executable negative controls are
`python -m unittest tests.test_retrieval_comparison -v`.

[← Retrieval](retrieval.md)
