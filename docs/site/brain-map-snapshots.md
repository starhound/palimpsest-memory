# 2D overview and snapshots

Connect to the viewer and distinguish the authorized inventory from one query result.

## Memory overview (2D) and cross-client SSE { #memory-overview-2d-and-cross-client-sse }

Select **Memory overview (2D)** for the earlier paged evidence projection.
It browses current eligible authorized memories without a query, including
disconnected records. The limits in this section apply to that 2D view.
Enter an optional **Highlight a query**: returned evidence stays colored while
other displayed nodes remain gray and keep their positions. The complete text
alternative stays available; gray does not mean false or unimportant.

**Live snapshot updates** refreshes the current visible-tab window every five
seconds. New stored links can appear, but this is **not** a continuous cross-client
event stream. **Observe one search** overlays actual recorded citation receipts
without replacing the atlas. Reduced motion disables its one-shot pulses.

**Cross-client live stream** is a separate opt-in authenticated SSE channel, not
snapshot polling. With server-side `PALIMPSEST_ACTIVITY_STREAM=1` on HTTP/MCP
processes sharing the same local database, returned search evidence from another
Service client can pulse the currently authorized memory-to-citation edge. Newly
stored or removed links refresh the window. The viewer rechecks authorization,
source binding, expiry and forgetting before each frame. Private/hidden activity
is not broadcast across scopes. Query text, actor, content and bearer never enter
receipts. Reduced motion disables pulses.

The derived hash-only local journal keeps at most1,024 short-lived receipts;
leases last60seconds (four per bearer,32 per engine process). Viewer SSE sessions
rotate after45seconds, close on hiding/navigation/logout, disclose gaps and never
claim complete history or replay. Failed writes or replays are not new commits.
This is real cross-process event receipt delivery with bounded journal-tail waits
and periodic lifecycle reauthorization, not zero-latency kernel push or internal
neural traversal. Enable the checkbox to select SSE; snapshot polling is then
suspended. A refused stream clears its graph and requires an explicit retry.

This is a bounded collection, not a claim of an exhaustive single canvas: the
viewer reads at most twenty source records plus lookahead and displays at most
120 nodes / 240 edges / 50,000 serialized bytes per window. Follow
`overview.next_page` exactly; `overview_page` is a scoped source position rather
than a page number. Complete groups continue when display limits fill. Individually
oversized groups have a direct authorized inspection action. Concurrent writes
can shift live windows; this is not stable snapshot pagination. Scope, retention,
provenance and revision eligibility still apply before graph admission.

The API/MCP form is `brain_map(query="", overview_page=1)`. Nonempty queries retain
the query-bound behavior below. All previous query-specific controls and their
original keyboard/inspector/failure protections are available under the explicit
**Query snapshot** view. The remainder of this page documents those accumulated
query-snapshot milestones; their query-entry instructions are not the default
atlas entry experience anymore.

The real disposable browser gate is `cd ui && node test-brain-polish.cjs`.
It covers disconnected overview, gray relevance with unchanged geometry, newly
stored links and immediate authorized inspection after its authorized graph response invalidates the stale inventory cache,
actual recorded receipts, forget/revoke, reduced motion and desktop/mobile widths.
This source change still requires exact-head hosted checks and guarded production
release acceptance; it does not claim that the new overview is already deployed.

## Query snapshot contract { #query-snapshot-contract }

`brain_map` is a read-only, authenticated source-level API preview. It returns only
current lexical survivors of the authoritative Store's scope, visibility,
provenance, retention, conflict and freshness rules. It does not inventory every
memory or include excluded nodes for lifecycle inspection. Counts describe only
the returned graph, never hidden inventory. `exhaustive` is always false.

## Use an existing authenticated server { #use-an-existing-authenticated-server }

With the server's supported `PALIMPSEST_TOKEN` available only in your shell:

```bash
curl --fail-with-body http://127.0.0.1:15400/v1/dispatch \
  -H "Authorization: Bearer $PALIMPSEST_TOKEN" \
  -H 'Content-Type: application/json' \
  --data '{"operation":"brain_map","args":{"query":"your reviewed project","limit":10,"max_nodes":100,"max_edges":200,"max_bytes":12000}}'
```

The MCP HTTP tool is `memory_brain_map` with the same arguments. Authenticate
through the credential registry; loopback grants no authority. Principal-free
stdio calls deliberately refuse this operation. It is not yet exposed by a
standalone CLI command, the cached Hermes provider or an implicit source-ingestion action.

## Contract and boundaries { #contract-and-boundaries }

- Node types emitted now: `memory` (authorized ID and 160-character preview),
  `entity` (recorded tag, not inferred identity), `citation` (the recorded
  provenance content hash, not an independently authenticated source document).
- IDs hash the server namespace, record workspace, node type and recorded
  identifier. Stable IDs do not authorize access; every query is filtered anew.
- Ordinary edges are `basis=recorded`: memory-to-tag or memory-to-provenance.
  No similarity edges or live paths are synthesized. The optional computed BSC
  attachment below is a separate edge type.
- Default `representations.experimental_bsc=unavailable` means no BSC nodes are
  requested/emitted. Opt in with `include_bsc=true` to compute an
  `experimental_bsc` node from each surviving memory's **complete** content.
  This uses the existing deterministic `holographic.encode_text` (8192 bits,
  `encoding=bsc-encode-text-v1`), returning fixed-width lowercase `vector_hex`
  and the admitted content hash. This is a Binary Spatter Code, not a learned
  embedding, confidence score, stored vector or proof retrieval used BSC.
  Its memory edge is `relation=experimental_encoding`,
  `basis=computed_on_request`; `retrieval_used=false` and `live_activity=false`.
  The representation ID binds scope, memory ID, encoding policy and content hash.
- Opt-in source work is capped at 1024 UTF-8 bytes per survivor, at most 20
  survivors. Longer content remains visible as ordinary admitted memory with
  `bsc_status=source_limit`, without encoding a misleading truncated prefix.
  Returned metadata declares `source_max_bytes=1024`. Node/edge/byte caps also
  charge the complete representation; an oversized whole group is omitted.
  Default queries never invoke the BSC encoder. The bool flag refuses null,
  integer and string coercions. Vectors remain sensitive derived recall data,
  not privacy-safe telemetry. There is no persistence, backfill or provider call.
- Hard accepted ranges: `limit` 1–20, `max_nodes` 2–200, `max_edges` 1–400,
  `max_bytes` 1800–50000. Booleans/non-integers refuse. Query is nonempty and at
  most 8192 UTF-8 bytes. Defaults are 10/100/200/12000.
- A whole memory plus its citation/tag associations is omitted when it cannot
  fit; `truncated=true` reports such omissions. This is not exhaustive paging.
  At most `limit` survivor groups and `max_edges+1` tag rows per group are read.
  These are graph-projection bounds, not a new total SQL/recall latency budget.
- The byte cap covers UTF-8 `json.dumps(result)` with its default ASCII escaping,
  including graph metadata/counts. It does **not** cover HTTP/MCP envelopes,
  final model prompts, upstream caller allocation or the cost of Store search.
- No provider calls, backfill, new consent, promotion or production ingestion.
  Current eligible graph data can still be sensitive: handle the authenticated
  result like ordinary scoped recall, not public telemetry.

## Verification and maturity { #verification-and-maturity }

The sphere is an inspection of authorized engine evidence. SQLite stores the
memory records and provenance. The sphere projects the BSC representation and
adds recorded links, actual recall ranks, and observed activity as independent
layers. It does not show the physical database layout or every step of retrieval.
See [Architecture](architecture.md) for the storage and retrieval path.

The current source includes the metadata lens, bounded renderer, and short viewer
replay described here. Source acceptance, a green PR, a tagged release, and
deployment are separate states. Check the running dashboard's version and
commit against the release notes when comparing it with the design.


## Viewer single sign-on { #viewer-single-sign-on }

Where configured, the viewer offers Authentik OIDC code+PKCE login and keeps local
recovery login in a disclosure. Sessions use opaque HttpOnly cookies and a fixed
lifetime of at most eight hours. Administration requires separate elevation.
Sign-out is local rather than global IdP logout; disabling an IdP user does not
revoke an existing local session before expiry. See the repository guide
`docs/viewer-authentik.md` for setup. Engine login and third-party source
connection authorization are separate.

[← Memory atlas](brain-map.md) · [Next: Graph rendering and recovery →](brain-map-rendering.md)
