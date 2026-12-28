# Incident recall with exact evidence

**Opt-in, bounded, read-only orchestration.** This workflow explains how an
application can assemble a cited incident history from records it is already
authorized to read. It is not automatic memory injection, a source-writing
workflow, or a complete orchestration service. Default recall is unchanged.

## End-to-end shape

1. **Establish authority and scope.** Construct a native SQLite source with a
   registry credential, or an OpenSearch authority with its scoped read
   credential and exact-revision metadata enabled. Choose namespace/workspace
   from trusted application configuration, not query text or model output.
2. **Select a bounded starting point.** Use `source.select(query, budget)` for
   each named route. Selection is read-only and returns ordered `{id, revision}`
   references plus a digest; it does not bind a working set. The 1–32 binding
   limit is not a search-corpus or model-context limit.
3. **Coordinate only when explicitly enabled.** The opt-in
   `domains.cognition.orchestration.coordinate` composes named routes, exact
   revisions, a caller-provided evidence graph and recheck callback under
   candidate, byte, depth, fan-out and time limits. Its result is producer-bound.
   Do not construct a graph or recheck callback from untrusted input.
4. **Inspect a content-free receipt.** Pass the exact intact coordinator result
   and its source selection to `selection_receipt`. It revalidates route
   selections and cited references. A successful receipt reports route
   coverage, cited IDs/revisions, available scores, producer-bound budget
   counters, and trusted refresh/consolidation receipts when present. It does
   not contain evidence bodies or hidden reasoning and does not prove delivery
   to a model.
5. **Deliver only current evidence.** The trusted caller separately reads and
   presents evidence under its application policy. Recheck the exact current
   revisions immediately before disclosure. A receipt is not a reusable access
   token, a binding, or consent for another operation.

A synthetic, disposable end-to-end example is exercised by
`tests.test_cognition_receipts.ReceiptTests.test_real_native_producer_receipt_revalidates_transitive_citations`:
three synthetic incident/correction/success records are selected, traversed,
revalidated, and projected into a receipt; a separate refresh is recorded; then
the test verifies inspection did not mutate source tables. Run it with:

```sh
PYTHONPATH="$PWD" python -P -B \
  -m unittest tests.test_cognition_receipts.ReceiptTests.test_real_native_producer_receipt_revalidates_transitive_citations -v
```

The test module itself remains in the source checkout, but its Palimpsest imports
can be resolved from an isolated installed wheel by putting that target before
the checkout in `PYTHONPATH`:

```sh
TARGET="$(mktemp -d)"
python scripts/build_release_python.py --output-dir "$TARGET/dist"
python -m pip install --no-index --no-deps --target "$TARGET/pkg" "$TARGET"/dist/*.whl
TARGET="$TARGET/pkg"
PYTHONPATH="$TARGET:$PWD" python -P -c 'import palimpsest; print(palimpsest.__file__)'
PYTHONPATH="$TARGET:$PWD" python -P -B \
  -m unittest tests.test_cognition_receipts.ReceiptTests.test_real_native_producer_receipt_revalidates_transitive_citations -v
```

The documented command was verified against the source and against the locally
built 0.21.0 wheel installed into a disposable target. The wheel build/install
smoke checks validate package contents and CLI startup; this does not claim a
published 0.22 package, installed-client, live OpenSearch, native prompt-delivery,
or production qualification. The full receipt suite also tests stale/unrelated
citations, revocation, denial, malformed telemetry and privacy withholding.

## Troubleshooting

| Observation | Meaning and safe response |
| --- | --- |
| `unavailable` | The system could not prove current authorized evidence: timeout, outage, incomplete route/page, read skew, revocation, stale revision, malformed producer result, or failed recheck. Do not reinterpret as no match. Withhold the dependent evidence and receipt fields; retry only a read after checking service and authorization. Never blindly retry a mutation. |
| `incomplete` | Some route, traversal, or budget could not establish completeness. Treat returned material as incomplete; do not claim absence or a complete incident chain. Narrow the query or increase a permitted budget deliberately, then run a new selection. |
| `unsupported` | No eligible route was available, including the coordinator's explicit non-opt-in path. It is not an empty authoritative search. Check that the feature was deliberately enabled and the requested route exists. |
| Stale selection / changed binding | A source revision, digest, generation, scope, or eligibility changed. Discard the old selection and dependent output; select again and require fresh explicit confirmation before any bind or refresh. Never replace a pinned revision silently. |
| OpenSearch exact revision unavailable | Confirm the operator explicitly enabled `--authority-exact-revision-metadata` and exposes `memory_select_retained_revision`. Missing/withdrawn metadata fails closed; there is no SQLite fallback or inspect-history substitute. |
| Opt-out | Do not call the coordinator, or pass no enabled orchestration path; the coordinator's default is `opted_in=False` and returns `unsupported` without selecting. `PALIMPSEST_COGNITION=0` disables host cognition surfaces, but does not disable ordinary recall or an explicitly invoked CLI/API. Keep those separate controls explicit. |
| Receipt fields disappear | This is intentional fail-closed withdrawal when the exact producer result, selected refs, citations, or ancillary receipt cannot be validated. Do not replace missing scores with zero, infer coverage, or construct a receipt from caller-supplied fields. |

Revocation stops future authorized disclosure but cannot retract text already
sent to a caller or model. Current-source rechecks are point-in-time checks, not
a distributed lock. See [consent and invalidation](cognition-lifecycle.md),
[orchestration contract](cognition-orchestration-contract.md), and
[receipt projection details](cognition-receipts.md).

## Maturity, boundaries and backend differences

| Capability | Maturity | SQLite native | OpenSearch authority | Hermes / host surfaces |
| --- | --- | --- | --- | --- |
| Explicit selection and current exact-revision checks | Stable, opt-in | Fresh authorized Store snapshots | Requires exact-revision metadata; no cross-record transaction | Separate owner-preview and private-chat grants; ordinary provider health is not admission |
| Bounded coordinator and content-free receipt helper | Opt-in API building blocks; not a universal orchestration bridge | Can use trusted source and graph callbacks | Partial read failures withhold whole output; no atomic cross-record snapshot | No general automatic turn admission or prompt-delivery guarantee |
| Binding / refresh | Explicit lifecycle operation | Local durable sidecar with conditional updates | Preview only; no remote durable sidecar writes | No automatic binding; separate explicit consent is required |
| Discovery / learned retrieval | Experimental, quality target not met; disabled by default | Optional explicit routes | Different capability and ranking; not parity with SQLite | No automatic model download or capture promotion |

The independent blind synthetic Native evaluation remains below its quality
gate: recall@5 was 60% cold and warm against an 85% threshold. This is not a
production qualification or a reason to enable retrieval by default. Crash,
restart, restore and acknowledged-write qualification gates also remain tracked
separately in the repository's `docs/qualification-80.md` evidence note.

Security invariants: use trusted authority, scope, credential, graph and
callbacks; keep credentials out of requests and output; never widen scope or
fall back between backends; validate exact revisions before disclosure; suppress
the whole dependent result on uncertainty; and expose only allowlisted,
content-free receipt fields. Independent budgets are not interchangeable:
candidates, bytes, depth, fan-out and deadline are separately enforced. The
coordinator currently defaults to depth 4, fan-out 8, 65,536 bytes and 250 ms;
configured `Limits` can impose different bounds. The working-set cap of 32,
OpenSearch selector ceiling of 20 hits, CLI 1 MiB input limit, and Hermes
private-chat limits are separate boundaries; consult [scale and limits](limits.md)
for surface-specific values.

## Upgrade from 0.21.0

The current documented stable upgrade target remains 0.21.0; this page does not
announce a 0.22 release. For a future authorized 0.21-to-0.22 upgrade, follow
the version-specific [update procedure](updating.md) only after the candidate is
published and its assets verified. Rehearse on an isolated restored copy, retain
the previous runtime and backups, and keep all cognition and host grants opted
out unless separately reviewed. Do not assume that updating the wheel updates a
Hermes plugin, running service, browser client, or authority schema. Verify the
installed package/import path, expected scope, known-record recall, exact
revision refusal after a synthetic change, denial after revocation, and each
client's separately refreshed loader. No cognition migration or authority
ownership transfer is implied; do not initialize or migrate a live authority as
part of this guide. See the [0.21 update instructions](updating.md#upgrading-to-0210)
and [backend parity limits](opensearch-cognition-parity.md).
