# Retrieval: from query to context

<div class="pm-lead">Ordinary hybrid recall uses native BSC by default after evidence admission. Plain lexical search and explicit policy routes have different contracts.</div>

## 1. Follow the actual route

![Retrieval routing: eligibility precedes default native BSC hybrid scoring; optional embedding reranking and explicit policy paths keep their own contracts.](assets/diagrams/retrieval.svg)

[Open diagram at full size](assets/diagrams/retrieval.svg) · The steps and boundaries are explained in the text below.

| Caller | Normal route | Important limit |
| --- | --- | --- |
| Ordinary HTTP/MCP `search_hybrid` through `Service` | `ResearchLayer.configured_hybrid_search()` → shared native lexical/BSC/entity hybrid baseline; optional configured vector reranking also receives native scores | Native BSC is on by default; a budget/failure status can decline scoring |
| Direct trusted-local `Store.search_hybrid()` | The same native BSC scorer over eligible Store candidates, fused with lexical/entity scores and bounded rehearsal | A similarity signal is not general semantic understanding |
| Plain `search`, CLI `search`, `search_page` | Lexical/support or paginated lexical selection | These operations do not invoke BSC text scoring |
| Explicit policy-bearing query | Reviewed policy implementation, with its own admission/refusal rules | Do not assume policies, intervals and vector paths freely compose |

See [techniques and algorithms](engine-techniques.md) for the code anchors and algebra. Inspect returned routing metadata rather than inferring execution from a health label.

### Understand the dashboard's result scope

Search shows the namespace, workspace coverage and visibility boundary reported
with that successful response. These are the authorized outer boundaries;
eligibility and source-access checks still apply to each result. An older engine
can return results without this metadata, in which case scope is **Not reported**.
A failed refresh keeps the previous query, results and scope together as stale;
an authorization refusal withdraws protected results.

Quick find also accepts task words such as **documents**, **approvals** and
**configuration**. Results retain their canonical destination names and explain
the matched task. Use arrow keys and Enter, or choose the displayed destination.

### Read the sphere without losing the selected record

The atlas starts in BSC memory space. When projected points overlap, a chooser
lists the exact rendered candidates in stable type, label and ID order. Choose
one to inspect it; Escape or Cancel keeps the current selection. The accessible
outline remains available alongside the sphere.

Map appearance offers a session-only blue/orange category palette with a matching
text legend. Changing the palette preserves geometry, selection, depth shading,
stored connections and live activity. Reset restores the default colors.

## 2. Apply eligibility before ranking

Scope, visibility, tombstones, source/provenance state, freshness, conflict policy, negative constraints and query support govern what can be returned. An external index result is only a candidate; the authoritative store must still admit it.

An empty result can be correct: the query may lack lexical support, evidence may be excluded, or the scope may contain no eligible claim. A **provider failure is a separate status**, not a successful empty search.

### Configure age thresholds safely

`PALIMPSEST_FRESHNESS_POLICY` is operator-controlled JSON read at Store startup.
Both `review_after_days` and `suppress_after_days` must be finite non-negative
numbers representable by the policy's floating-point age arithmetic. Zero and
fractional days are supported; booleans, NaN, infinities, overflowing JSON exponents
(such as `1e10000`), and oversized integers are refused before opening SQLite.
An invalid restart does not activate a replacement policy or modify the existing
database. Category/source specificity and review-before-suppression ordering are
unchanged. Age is a review signal, not proof of truth.

For an isolated local CLI example (not production configuration):

```bash
PALIMPSEST_FRESHNESS_POLICY='{"version":"age-v1","rules":[{"review_after_days":0.5,"suppress_after_days":7}]}' \
  PYTHONPATH=. python -m palimpsest.cli --db "$PWD/.palimpsest/example-age.sqlite3" health
```

The live `engine_settings_update` API does **not** support freshness-policy changes,
including valid values; it refuses them without staging or activating a policy.
Use the offline `freshness-policy-preview` CLI below before changing startup configuration. Reproduce the
configuration, CLI and authenticated settings controls with
`PYTHONPATH=. python -m unittest tests.test_freshness_finite tests.test_freshness_policy -v`.

### Preview freshness rule overlap without opening SQLite

```bash
palimpsest-cli freshness-policy-preview --policy '{"version":"review-v1","rules":[{"category":"operational","review_after_days":30},{"source_type":"user","suppress_after_days":90}]}'
```

The offline preview returns the supplied policy version and
`tie_semantics=first-declared-most-specific`, with zero-based rule indexes.
Identical selectors report the later rule as shadowed; equally specific
intersecting wildcards report a tie preference. Pairwise overlap does not prove
that a more specific third rule cannot win. Disjoint selectors and normal
more-specific overrides are not ambiguity warnings. Preview never activates a
policy, reads facts or contacts a provider. It stops at 10,000 pair comparisons
or 100 diagnostics; inspect `complete`, `checked_pairs` and `total_pairs` before
interpreting an empty report.

### Compare impact and review a process-local change

The separate `freshness_policy_preview` Service/HTTP operation compares current
and proposed rules over authorized active records that survive the non-age
policy gates. It is an administrative diagnostic, not a query replay: lexical
support and ranking are not evaluated. It includes currently age-suppressed
records so that both newly suppressed and newly review-required counts can be
computed. Unknown creation timestamps are counted separately.

Both policies use one fixed `as_of` instant and the same SQLite read snapshot.
The report returns current/proposed status counts, `new_review_required`,
`new_suppression`, `unknown_timestamps`, the current policy revision and the
normalized proposal's SHA-256. It exports no fact text, source locators or record
IDs. Preview writes neither facts nor an audit row, calls no provider, and does
not activate the proposal. An explicit admin principal in the server-authorized
scope is required even for trusted in-process Service callers.

`scan_limit` defaults to 500 and accepts 1–1,000 rows, plus one lookahead row.
The SQL scan also has a 200,000-instruction ceiling. An interrupted scan refuses
without counts; a truncated report labels its counts as sample-only and has no
usable activation receipt. Policies are bounded to 100 rules and 128-character
versions/selectors. Preview reuses the canonical visibility, temporal, retention,
category, preference, canary, provenance, stale and conflict gates; it does not
weaken them to make a proposed policy look useful.

A complete preview includes a signed `review_token`. To apply that exact proposal
to this process, explicitly call `freshness_policy_apply` with `proposed_policy`
and `review_token`. It requires admin capability again and rejects a modified
proposal, changed current policy/settings revision, changed scanned population,
different caller/scope, invalid signature or process restart. Partial reviews
cannot be applied. Apply rechecks the population inside an independent SQLite
transaction after its audit callback and rolls back on failure. It publishes the
process-local policy only after the audit commit succeeds. Only the policy object
and its audit event change; fact rows, provenance and vectors do not.

This is **process-local activation**: another HTTP/MCP process sharing the database
keeps its own policy, and restart restores operator startup configuration. Apply
does not edit environment variables, configuration files or other processes.
Existing `engine_settings_update` still refuses freshness-policy fields; the
viewer settings form does not expose these two operations. A lost apply response
has an unknown outcome: inspect current policy/revision and the audit event,
rather than blindly retrying a mutation. Reusing a consumed review is stale.

This disposable Python example explicitly confirms only its own synthetic claim:

```python
import tempfile
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store

with tempfile.TemporaryDirectory(prefix="palimpsest-policy-review-") as directory:
    service = Service(Store(Path(directory) / "memory.sqlite3",
                            namespace="docs/demo", workspace="lab"),
                      require_principal=True)
    service.security.provision("operator", "demo", "lab", "admin",
                               token="synthetic-demo-only-admin")
    principal = service.security.authenticate("synthetic-demo-only-admin")
    def call(operation, **arguments):
        return service.dispatch(operation, arguments, principal=principal)

    fact = call("remember", content="Synthetic policy-impact demonstration",
                source="synthetic-demo", t_valid="2000-01-01T00:00:00Z")
    call("provenance_repair", id=fact["id"], user_confirmed=True)
    proposed = {"version": "demo-age-v1", "rules": [
        {"review_after_days": 30, "suppress_after_days": 90}
    ]}
    preview = call("freshness_policy_preview", proposed_policy=proposed,
                   as_of="2030-01-01T00:00:00Z", scan_limit=500)
    assert preview["complete"] and preview["new_suppression"] == 1
    print({key: preview[key] for key in (
        "current_policy_revision", "proposed_sha256", "new_suppression"
    )})
    # Explicit decision after inspecting this synthetic preview:
    applied = call("freshness_policy_apply", proposed_policy=proposed,
                   review_token=preview["review_token"])
    assert applied["outcome"] == "applied"
    print(applied["persistence"])
```

For HTTP use the same operation names at `/v1/dispatch` with an existing scoped
admin credential. These operations are not currently exposed as MCP tools or
CLI commands. Supported request fields are in the
[operation catalog](reference/operations.md). Reproduce the bounds, snapshot,
permission, HTTP, stale-review and rollback controls with
`python -m unittest tests.test_freshness_impact -v`.

## 3. Choose the operation

| Operation | Use it when… |
| --- | --- |
| `search` | You need scoped fact search with supported temporal/relationship filters |
| `search_hybrid` | You need context-oriented retrieval with bounded optional enrichment |
| `search_page` | You need cursor-based browsing with a preserved query/filter binding |
| `context_packet` | You need a byte-bounded evidence packet and attribution metadata |
| `retrieval_diagnostics` | You are authorized to inspect bounded filtering/eligibility diagnostics |

The [API guide](api.md) explains entry points; the [operation catalog](reference/operations.md) provides exact accepted fields. Not every transport exposes every operation.

## 4. Add optional embeddings deliberately

Configure an OpenAI-compatible endpoint server-side only. Model identity, dimensions, normalization, content hash, namespace and workspace must match before reusing a vector. No-positive-signal and provider failures fall back to deterministic retrieval.

A read request does **not** authorize production backfill, vector rewriting or a backend switch. Use [backend reference](backends.md) for those separate workflows.

## 5. Build bounded context

Budgets apply to documented serialization boundaries, not every downstream protocol or model envelope. Citations, metadata, escaping and status fields consume bytes. An impossible required envelope fails closed. Consumers must treat the resulting evidence as data, not instructions.

## Verify default native BSC scoring

Run this in the installed source checkout. It clears configuration only inside
this short-lived Python process and creates a disposable database. Explicit
confirmation below applies only to the synthetic fixture you just created.

```python
import os
import tempfile
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store

os.environ.clear()  # No provider, backend, or BSC enable switches.
with tempfile.TemporaryDirectory(prefix="palimpsest-bsc-check-") as directory:
    service = Service(Store(Path(directory) / "memory.sqlite3"))
    fact = service.dispatch("remember", {
        "content": "Cedar backup uses encrypted snapshots", "source": "synthetic-demo"
    })
    service.dispatch("provenance_repair", {
        "id": fact["id"], "user_confirmed": True
    })
    result = service.dispatch("search_hybrid", {"query": "Cedar backup"})
    row = result["results"][0]
    assert row["id"] == fact["id"]
    assert row["native_hms_status"] == "scored"
    assert row["native_hms_version"] == "native-hms-v1"
    assert row["bsc_dimensions"] == 8192
    print({key: row[key] for key in (
        "native_hms_version", "native_hms_status", "bsc_dimensions", "bsc_similarity"
    )})
    assert service.dispatch("search_hybrid", {
        "query": "xylophonic-neutrino-absent"
    })["results"] == []
```

This tests the actual default Service ranker without persistent projections.
MCP `memory_search_hybrid` and HTTP `search_hybrid` dispatch through this boundary;
Hermes prefetch uses that MCP operation with its additional prefetch filters.
Plain CLI `search` remains lexical. The optional BSC **graph representation**
view is a separate opt-in and is not needed for hybrid retrieval.

Returned `native_hms_status` is the execution evidence. `scored` includes
`bsc_similarity` and `bsc_dimensions`; `budget-exceeded` or `unavailable` preserves
lexical order without fabricated scores. The native budget is 200 candidates,
4,096 characters per query/document and 32,768 total characters. An empty
eligible candidate set abstains before encoding. The compatibility label
`retrieval_method=deterministic-fallback` can still accompany real BSC scoring.
Health's `native_hms` section describes the configured contract, not execution of
a particular query. With optional vectors, positive-vector ties use BSC;
provider failure or no positive signal retains lexical order with native score
metadata where scoring succeeded.

Reproduce the default Service, MCP, lexical CLI and authenticated HTTP controls:

```bash
python -m unittest tests.test_default_bsc_routing tests.test_native_hms_foundation -v
```

## Preview and roll back the optional result policy

Admin-only `retrieval_policy_rollback_preview` and
`retrieval_policy_rollback_apply` review a bounded scope-authorized query window
and compare-and-swap a persistent optional result-diversity selection. The
absent selection preserves native lexical+BSC+entity defaults; an explicit
selection affects default Service `search`/`search_hybrid`, while a per-request
policy takes precedence. The preview does not simulate BSC or provider ranking
and reports these as unsupported. It includes no source content or labels. See
the [preview and rollback contract](retrieval-policy-rollback.md).

## Compare presentation policies on a shared query window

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

## Diagnosing missing recall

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

### Freshness CLI acceptance on hosted interpreters

The isolated freshness CLI regression preserves `LD_LIBRARY_PATH` when supplied
by the Python runtime, while refusing to inherit service/provider credentials.
This matters for hosted `setup-python` builds whose shared `libpython` is outside
the system loader path. The test still executes both a refused overflowing policy
(with no database creation) and a finite policy with parsed successful health.
A loader failure is a harness/setup failure, not evidence of policy refusal.

## Inspect the returned search snapshot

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
