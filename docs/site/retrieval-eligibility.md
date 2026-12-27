# Eligibility and freshness

Find out why a visible record may be excluded before ranking.

## Apply eligibility before ranking { #2-apply-eligibility-before-ranking }

1. **Admit the request.** Service resolves the operation, validates required and
   accepted fields and enforces the principal's permission. Transport errors,
   invalid arguments and authorization denials are not abstention. Remote
   callers cannot select arbitrary scope with search arguments; trusted-local
   CLI/Store scope comes from the database and invocation. SQLite searches
   cover the current namespace and its workspace plus same-namespace `global`
   rows, subject to visibility, agent/deployment ownership and source access.
2. **Generate a bounded lexical window.** SQLite tokenizes, case-folds, drops
   function words, and applies small built-in aliases and equivalences (for
   example `db`→`database`, `owns`→`owner`). Up to 64 unique candidate terms
   become quoted FTS5 `OR` terms with suffix prefix-matching for terms of at
   least four characters. Quoting here is SQL query construction, not a user
   phrase-search language. FTS matches are ordered by `-bm25(memory_fts)`
   descending then ID, with a normal SQL cap of `min(1000, max(64, 4 × limit))`
   for the Store search being run. A prefix hit alone is not support.
3. **Check each revision and packet.** SQL screens state, temporal validity,
   retention, category, preference state, canaries and prefetch (which excludes
   operational rows). The Store then checks canonical term overlap, provenance
   and stale state, unresolved conflicts and resolved alternatives, the stored
   support score (default threshold `0.5`, version `support-v1`), and the age
   policy. A correction's predecessor needs valid lineage and an applicable
   historical interval; an `as_of` read does not revive forgotten or otherwise
   permanently excluded rows. Independent interval retrieval uses half-open
   overlap and does not join entity witnesses.
4. **Require query support.** A seed and its eligible connected witnesses must
   cover all substantive terms of at least one recognized clause. An explicit
   second question can be separately supported; unrelated FTS hits cannot be
   pooled, and modifiers in a single clause cannot be dropped. A query with no
   substantive terms returns no ordinary evidence. `negative` is a separate
   lexical exclusion on `retrieval_attribution`/`context_packet`, not a general
   `search_hybrid` argument or a natural-language negation engine.

Source: [operation validation](https://github.com/starhound/palimpsest-memory/blob/1466823/contracts/operations.py#L191-L216),
[Service permission boundary](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/service.py#L670-L710),
[Store scope/gates](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/store.py#L1059-L1098),
[FTS window](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/store.py#L1565-L1672),
[query and provenance support](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/retrieval.py#L25-L127),
[support decision](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/retrieval.py#L197-L236).
Tests: [missing predicate and connected support](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_query_support.py),
[intervals](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_temporal_intervals.py),
[scope isolation](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_session_scope_isolation.py).

### Entity matches and relationship branches { #entity-matches-and-relationship-branches }

Plain SQLite retrieval has **no independent entity-only seed scan**. On a
recognized relation query (terms such as `owner`, `team` or `manager`), an
eligible lexical seed may add one-hop evidence through a shared non-query
entity label or a separately reviewed identity link. Regular lookup caps label
bridges at eight and related rows at 128, and separately bounds identity work.
Neighbors must pass the same admission and actually add support; the response
can report `entity-neighbor`, `entity_bridge`, `identity_provenance` and
`query_support_evidence_ids`. Ambiguous seeds can require a `subject_id` from
the returned `subject_disambiguation` candidates (at most 16). An arbitrary ID
does not authorize lookup. Native hybrid also uses a distinct **entity rank
feature** even when no relationship traversal ran.

For more than one hop, opt in to `relationship_policy`: `relationship-v1`
defaults to two hops (maximum three); `relationship-interval-v1` requires an
overlap bound and chain witnesses that share a valid time intersection. This is
bounded lexical/typed-entity evidence, not proof of a predicate or free graph
traversal. The standalone graph inspection/visualization tools are not extra
candidate lanes. See [Store neighbor and clause admission](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/store.py#L1683-L1959),
[relationship defaults](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/relationship_policy.py#L1-L35),
[relationship tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_relationship_retrieval.py)
and [bounded multihop tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_multihop_relationships.py).

### Configure age thresholds safely { #configure-age-thresholds-safely }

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

### Preview freshness rule overlap without opening SQLite { #preview-freshness-rule-overlap-without-opening-sqlite }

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

### Compare impact and review a process-local change { #compare-impact-and-review-a-process-local-change }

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


## Freshness CLI acceptance on hosted interpreters { #freshness-cli-acceptance-on-hosted-interpreters }

The isolated freshness CLI regression preserves `LD_LIBRARY_PATH` when supplied
by the Python runtime, while refusing to inherit service/provider credentials.
This matters for hosted `setup-python` builds whose shared `libpython` is outside
the system loader path. The test still executes both a refused overflowing policy
(with no database creation) and a finite policy with parsed successful health.
A loader failure is a harness/setup failure, not evidence of policy refusal.

[← Retrieval](retrieval.md) · [Next: Ranking and context budgets →](retrieval-ranking.md)
