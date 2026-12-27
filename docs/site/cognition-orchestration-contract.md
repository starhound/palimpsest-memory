# Cognitive orchestration contract

**Status: partial opt-in orchestration implementation.** This page specifies the composition contract. The shipped lifecycle engine and `lifecycle_refresh` tool implement only the documented bounded operations; they do not enable discovery, automatically bind working sets, install credentials, or alter default recall. Additional requirements remain **Contract** or **Not shipped**.

Related shipped references: [selection and semantic search](cognition-discovery.md), [working-set binding](cognition-working-set.md), [scale and limits](cognition-scale.md), [dashboard and Hermes](cognition-surfaces.md), and [CLI/Python reference](cognition-reference.md).

## Terms and invariants

- **Scope** is the complete authority identity and authorization boundary: backend/authority identity, namespace, workspace, and any principal/agent/session dimensions required by that surface. Never widen or infer scope from query text, ambient fallback, model output, or a prior selection.
- **Credential** is a secret supplied through the trusted caller/configuration boundary, never a query argument or persisted selection. Bind every credential to its intended authority, scope, and permitted operations. A read grant is not a write/consent grant.
- **Generation** is a monotonically changing authorization/configuration epoch for a grant or source binding. A changed or revoked generation invalidates work created under an earlier one; generations are not interchangeable with record revisions.
- **Exact revision** is the authority-issued immutable revision for a source item. A selected ID without its revision is not admissible evidence. Never substitute a newer revision during refresh or replay.
- **Consent** is an explicit, separately confirmed authorization for a named action, scope, selection digest, and generation. Discovery and selection are read-only proposals; neither implies binding, disclosure, mutation, or refresh consent.
- **32 pins** means the shipped working-set limit of 1–32 distinct `(id, revision)` references. It is not a collection-size cap, retrieval candidate cap, model-context budget, or permission to return 32 items. Each is separately bounded.

Use opaque IDs and revision tokens in receipts. Never include secret values, unauthorized content, or existence-revealing diagnostics in refusal responses.

## State machine

Each transition is atomic from the caller's perspective. A transition either returns its typed success receipt or a typed non-success outcome; partial output must not be represented as success. Any exception, timeout, incomplete page, inconsistent snapshot, authorization ambiguity, or unknown write outcome fails closed (withhold content; do not retry a mutation automatically).

| State | Input and required checks | Success transition | Fail-closed outcomes |
| --- | --- | --- | --- |
| **Uninitialized** | Trusted caller chooses authority, exact scope, credential source, policy, and independent budgets. Verify credential is present and intended for the authority/action. | `discover` → Discovered | `unauthorized`, `unavailable`, `invalid_request` |
| **Discovered** | Bounded read-only discovery under current scope and generation. Candidate signals are not evidence. | `select` → Selected | `absent` only after a complete authorized search; otherwise typed failure |
| **Selected** | Resolve each candidate to exact current revision and eligibility; produce deterministic ordered refs and digest bound to query/policy/scope/generation/backend. | `confirm` → Confirmed | `selection_unavailable`, `selection_changed`, `unauthorized`, `conflict` |
| **Confirmed** | Explicit confirmation covers exact digest, scope, generation, action, and expiry. Revalidate all refs and consent immediately before binding. | `bind` → Bound | Any mismatch refuses whole operation; never silently replace a ref |
| **Bound** | Persist exact refs and digest conditionally; obtain durable receipt. Binding is not permission to disclose without a current evidence read. | `evidence` → Evidence-ready | `conflict`, `unavailable`, `unauthorized`, `unknown_outcome` |
| **Evidence-ready** | Re-read under current scope and generation; require exact revisions and current eligibility; enforce output budgets before disclosure. | Return bounded evidence; remain Bound | Withhold all dependent output on stale, revoked, conflicted, incomplete, or failed validation |
| **Bound / Evidence-ready** | Explicit refresh request with current consent. Discover/select a replacement proposal independently; compare exact revisions and digest. | Return `refresh_proposal`; only a new confirmation can replace binding | Existing binding remains unchanged on any non-success; no silent refresh |
| **Any state** | Revocation, generation change, scope/credential change, consent expiry, forget, or source invalidation. | `Revoked` / `Invalidated`; purge volatile derived output and stop disclosure | No stale cache, automatic reauthorization, or substitute evidence |

### Shipped explicit refresh (bounded lifecycle API)

The opt-in lifecycle engine and `lifecycle_refresh` MCP tool now accept a new
ordered ID selection only with `confirm=true`, a caller request ID, and the
expected current generation. A successful refresh verifies two matching source
snapshots under the existing owner scope and conditionally advances the durable
record revision and generation. It returns the new exact refs; the record stores
only IDs/revisions, request provenance digests and generation metadata, not source
content. Replaying the same request and payload returns the stored receipt;
reusing the request ID with a different payload conflicts. Competing updates,
selection read failures or read skew do not replace pins. Refresh can recover an
invalidated set only by explicit new confirmation, and clears derived material
for the prior generation after the conditional update. It does not change source
records. An optional `Engine(context_ttl_s=N)` now gives a task context a
persisted TTL without a default change. At expiry, `status` and evidence output
withhold all pins; output records the terminal context expiry, unregisters its
schedule and purges owned derived state, but leaves source records untouched.
A later explicit bind can create a new generation. This TTL is not an expiring
consent token. Refresh replay rechecks current owner and exact source revisions,
and repairs derived schedule state after a committed refresh whose follow-up
cleanup was interrupted. The operation still has no proposal/preview phase,
distributed lease, or protection against a source change immediately after
selection; evidence delivery revalidates exact current revisions and withholds
stale content. Forget remains terminal for that set ID.

### Typed outcomes

Success outcomes must include the exact scope identity (non-secret), generation, operation, bounded counts, and relevant digest/revision receipt. Use these distinct outcomes:

- `ok`: complete authorized operation; evidence may be returned only if separately validated.
- `absent`: authoritative, complete search in the requested scope found no eligible match. This is not a statement about other scopes or incomplete sources.
- `unavailable`: search/read could not establish presence or absence (timeout, transport/index failure, unsupported surface, incomplete pagination, or inconsistent snapshot). It must never be collapsed to `absent`.
- `unauthorized`: credential, scope, consent, or grant check failed. Return no content and avoid disclosing whether a hidden item exists.
- `conflict`: exact revision, expected digest, conditional write, or competing current evidence disagrees. Do not pick a winner by recency or score.
- `selection_changed`: selected evidence remains readable but no longer matches the confirmed revision/digest. Require a new selection and confirmation.
- `invalidated`: a formerly bound exact item is confirmed missing, revoked, forgotten, expired, or no longer eligible. Invalidate dependent output; do not substitute.
- `invalid_request`: malformed or out-of-range request; no operation performed.
- `unknown_outcome`: mutation may have committed but its receipt is unavailable. Do not retry blindly; reconcile with an authorized idempotency/receipt read.

A backend error, partial result, timeout, or stale cache is `unavailable`, never `absent`. A complete, authorized current read that proves a formerly pinned revision is gone may be `invalidated`. If current state cannot be proven, preserve the binding and report `unavailable`.

## Independent budgets

A caller must set each budget explicitly or use a documented conservative default for that operation. No one budget substitutes for another. Reject invalid limits before I/O; do not silently clamp caller values unless the API documents that behavior.

| Budget | What it limits | Required accounting |
| --- | --- | --- |
| **Items** | Candidates examined, refs selected, records validated, records returned | Separate each stage; the 32-pin limit applies only to a working set. |
| **Bytes** | Request, persisted metadata, source content read, serialized response | Count UTF-8 bytes at the relevant boundary, including citations/metadata in final envelopes. |
| **Time** | Total operation deadline and each transport/read deadline | Use monotonic time; cancellation/deadline is cooperative unless the underlying operation enforces it. A per-call timeout is not an end-to-end bound. |
| **Fan-out** | Number of authorities, routes, pages, descendants, providers, and revalidation reads | Count before dispatch; no hidden retries or unbounded recursion. |

Record configured and consumed values in non-sensitive receipts. If any budget is exhausted before completeness/currentness is proved, return `unavailable` and withhold evidence. Do not interpret a budget-limited top-k as a complete absence search.

## Revision, consent, conflict, replay

A selection digest must bind the canonical query/filter and policy version, exact scope, backend identity, generation, ordered exact revisions, and applicable item/byte limits. The confirmation must identify that digest and an expiry. At bind and again at evidence disclosure, check current scope, credential validity, grant generation, consent, and every exact revision. Any difference blocks the entire dependent result; never silently drop a stale member and return a different set.

Conflicting evidence is not resolved by latest timestamp, highest similarity, or model judgment. Return a bounded `conflict` receipt referencing the competing opaque IDs/revisions where authorized; require the owning review workflow. Unauthorized conflicts are indistinguishable from unavailable/unauthorized and reveal no details.

Mutating operations require caller-supplied idempotency keys and expected revisions/digests. Replays with the same key and identical payload return the original receipt; same key with different payload is `conflict`. For an unknown write outcome, query the authorized receipt before any retry. Read replay must revalidate current authorization and revisions; a previously successful response is not a durable authorization token.

Revocation or generation change invalidates selections, pending confirmations, bindings where grant semantics require it, and all derived/volatile evidence. Stop future disclosure and clear cached derived content. Revocation cannot retract text already delivered to a model or caller; do not claim retroactive erasure. Source forget and retention controls remain authority-owned.

## Backend and interface mapping

| Surface | Shipped boundary | Contract mapping / gap |
| --- | --- | --- |
| **SQLite** | SQLite is the local evidence/lifecycle authority. Shipped cognition selection is explicit/read-only; bind separately revalidates scope, backend, digest and exact revisions. Source reads enforce eligibility. | Implement orchestration through the existing authorized Store/Service boundary and transactional conditional writes. Recheck exact current rows within a consistent snapshot. Do not bypass scope/visibility or use raw SQL as an authorization path. Contract-level generation, unified budget receipts, and this complete state machine are not claimed as one shipped orchestration API. |
| **OpenSearch** | Optional dedicated authority mode has narrower capabilities. Cognition exact-revision selection requires explicit `--authority-exact-revision-metadata` and `memory_select_retained_revision`; missing/withdrawn metadata fails closed, with no inspect-history fallback. It does not provide SQLite parity or a cross-record transaction. | Bind authority/index identity and read credential scope; validate exact metadata per item. Since there is no cross-record transaction, any partial/uncertain validation is `unavailable` and withholds the whole output. Durable multi-item atomic binding, global generation/consent coordination, and complete cross-record snapshot guarantees are **not shipped**. |
| **CLI / Python** | Shipped CLI accepts bounded JSON input, requires `--confirm` for mutations, and separates selection from binding. Structured refusals and exit codes are documented in the cognition reference. | Parse and validate budgets before opening/dispatching; keep tokens out of args/stdout; require explicit confirmation bound to digest/scope/generation. CLI success is not proof of model-context delivery. Add machine-readable typed outcomes without conflating backend errors with empty results. Unified orchestration command and typed outcome set here are **not shipped**. |
| **Hermes** | Cognition host surfaces are opt-in. Status is memory-free; owner preview and private chat evidence have independent grants. Grant removal/generation change revokes that grant; login sign-out invalidates login. Stock Hermes does not supply the turn-admission contract. | Bind every turn to verified host identity, profile/session, scope, credential and grant generation; check immediately before evidence disclosure. Treat provider install, credential reachability, fresh loader, and actual context delivery as separate gates. Do not infer owner from prompt text or treat ordinary provider connection as consent. A universal shipped orchestration bridge across Hermes surfaces is **not claimed**. |

## Required conformance tests

Use only generated synthetic records, disposable SQLite files, fixture credentials, and a fake/loopback OpenSearch authority. No private payloads, production endpoints, or live cutover. Each test must assert both the typed outcome and that no unauthorized/stale content or partial mutation escaped.

| Test | Setup / adversarial event | Required assertion |
| --- | --- | --- |
| Scope isolation | Same marker in two namespaces/workspaces; request from one scope | Only authorized scope can produce candidate/evidence; no foreign existence leakage. |
| Credential boundary | Missing, wrong, expired, read-only, and ambient credential alternatives | Refuse with no fallback; read credential cannot confirm/write. |
| Generation revocation | Select/confirm, then revoke or increment grant generation before bind and before evidence | Refuse/invalidate; no content; no automatic reauthorization. |
| Exact revision race | Correct or delete one selected record between selection, bind, and disclosure | `selection_changed`/`invalidated`; no substitute revision or partial set. |
| Evidence unavailable vs absent | Compare complete empty authorized search with timeout, incomplete paging, index failure, and snapshot disagreement | Only complete empty search is `absent`; all inability-to-prove cases are `unavailable`. |
| Consent binding | Reuse confirmation for different digest, scope, action, generation, or after expiry | Refuse before write/disclosure. |
| Independent budgets | Exhaust items, bytes, deadline, and fan-out separately; test aggregate output envelope | Correct budget is reported; incomplete work is `unavailable`; no over-budget response. |
| Conflicting evidence | Two authorized current incompatible claims and one unauthorized competing claim | Authorized conflict is not auto-ranked/resolved; unauthorized detail is hidden. |
| Replay/idempotency | Repeat identical mutation; reuse key with altered payload; simulate lost receipt after commit | Same operation returns original receipt; altered payload conflicts; unknown outcome reconciles before retry. |
| Refresh | Change, revoke, or remove a pinned source during refresh proposal | Proposal only; old binding unchanged until new confirmation; no silent replacement. |
| 32-pin separation | More than 32 source records; bind 1/32/33 refs; independently vary collection and model-context budgets | Source search may find beyond a 32-item prefix; 33rd pin rejected; neither corpus size nor context bytes are inferred from pin count. |
| Backend parity limits | Run synthetic SQLite and fixture OpenSearch cases with missing exact metadata and partial reads | SQLite exact checks exercised; OpenSearch fails closed without metadata/atomicity; no SQLite fallback claim. |
| Hermes replay/revoke | Fake host with verified/unverified owner, turn replay, grant revocation, stale loader and failed context delivery | Only verified current grant admits evidence; replay rechecks generation; no claim of context delivery from provider health alone. |

Existing focused evidence includes `tests.test_cognition_discovery`, cognition CLI/reference tests, and Hermes cognition host-hook tests at the checkout revision. These exercise existing slices, **not** this complete orchestration contract. A future implementation must add the above adversarial cases per backend and integration; documentation alone is not conformance evidence.
