# Connected-source workflow validation

This matrix tracks the 23 integration roadmap tickets and the
post-merge diagnostic withdrawal regression. It distinguishes supported,
capability-gated UI behavior from unavailable engine operations. Tests use
synthetic accounts and disposable stores; no live provider consent, production
indexing, or memory approval is asserted.

| Issue | Implemented behavior and principal evidence |
| --- | --- |
| #510 | Existing zero-registration rclone/browser-computer pairing remains the default; CLI pairing and source authorization tests. |
| #511 | Returned account identity is visible during selection and review; account/provider capability tests and workspace browser. |
| #512 | Provider grants are distinguished from selected indexing scope; broad GitHub/GitLab grants remain explicit. |
| #513 | Short-lived opaque authorization context resumes within the same scope; expired/terminal attempts clear it. Whole-view SSO return remains allowlisted. |
| #515 | Account reauthorization explains retained indexed state and separate source actions; workspace browser. |
| #516 | Folder breadcrumbs submit opaque parent selections, never reconstructed paths; account and browser tests. |
| #517 | Multi-selection review resolves overlaps, binds accounts, and clears after account loss/reconnection; cloud-selection browser. |
| #518 | Metadata eligibility distinguishes supported, unsupported, oversized and unknown entries; folder descendants remain partial. Preview performs no ingestion. |
| #519 | Local files have independent names, status and explicit retry; batches are bounded and non-atomic. |
| #520 | File format, parser availability, empty-file and decoded-size failures have separate recovery text. |
| #521 | Request elapsed time and actual returned outcomes are reported without invented stage percentages. |
| #522 | A real invalid-document refresh preserves the prior index/cursor, stores a sanitized failure receipt, and supports explicit whole-source retry. Stale failures cannot overwrite newer success. |
| #523 | Provider modification, check and successful-index times remain separate; failed refreshes retain the last successful index time. |
| #524 | Actual Git change receipts expose bounded paths/totals and separate document, chunk and embedding counters; unchanged inputs reuse representations. |
| #525 | Separate Access and Indexing policy tabs protect drafts. Owner-bound prefix/exclusion previews bind current generation, indexed state and readable impact; explicit CAS apply withdraws excluded evidence without provider fetch or memory approval. Widening requires the next authorized full reconciliation and reuses unchanged embeddings. Policy unit, synthetic browser and disposable real-engine Git browser tests cover the wire contract and refusal paths. |
| #526 | A source/document/revision/chunk/hash-bound reader opens the exact active passage and adjacent context; superseded and withdrawn targets are distinct. |
| #527 | Citation links contain five validated engine identities in the fragment. Exact text/citation copy has a manual fallback. Root routing is one-shot and does not persist resource payloads. |
| #528 | Source search distinguishes readiness, successful no-match, pending, transient failure and authorization withdrawal. Old query/results retain accurate attribution only while authorized. |
| #529 | Source access review uses the additive required-CAS `source_access_apply` operation, backend workspace and caller-readable counts; the historical `source_acl_update` argument contract is preserved. It distinguishes older document grants and independent reviewed-memory visibility; no implicit refresh. |
| #530 | Separate source/account impact previews and explicit apply operations preserve indexed history and reviewed-memory rows. Local account disconnect does not claim provider-side revocation. The selected account is cleared before readback; the settled success receipt is checked after the disconnected option disappears and passive effects complete. |
| #532 | Server-returned repository/ref/fork/commit metadata drives review. A changed selection returns a typed no-op and requires explicit re-browse; selection IDs are never decoded by the client. |
| #533 | Graph navigation preserves exact node and revision identity; explicit return never substitutes a similar label. |
| #534 | Checklist completion follows returned, complete source/document counts and valid revision-bound citations. Actions navigate without implicitly authorizing, indexing or approving. |
| #639 | Session-wide and own authorization refusal invalidate diagnostic preview/download authority. Both capability reads must be explicitly refreshed before preview reopens. Transient failures retain stale data. The committed own-401 sequence binds the actual account response, returns to login, and verifies no automatic capability retry or download. |

Provider account/repository/ref replacement, per-document refresh jobs, provider-side
revocation, and actual third-party account consent are not asserted. Existing
manual or scheduled refresh authorization is preserved and disclosed by policy
review; saving a policy does not itself start a fetch.

Interacting browser coverage includes `test-workspace-overhaul-browser.cjs`,
`test-cloud-selection-browser.cjs`, `test-source-access-review-browser.cjs`,
`test-source-onboarding-browser.cjs`, `test-citation-entry-browser.cjs`,
`test-source-policy-browser.cjs`, `test-source-policy-engine-browser.cjs`,
`test-search-result-retention-browser.cjs`, `test-knowledge-engine-browser.cjs`
and `test-session-denial-browser.cjs`. The real-engine workflow indexes a
synthetic document, checks exact citations and graph return, reviews a proposal,
checks scoped retrieval, and verifies source withdrawal. Session-end tests also
hold a graph response and verify it cannot restore withdrawn evidence.

The prior sphere browser's post-merge teardown race was reproduced in hosted
CI after its assertions passed. It now waits for intercepted representation
requests before closing the context and stopping its fixture; assertions and
failure reporting remain enabled.

Hosted CI, release image validation and deployment are separate gates and are
recorded in the pull request/release, rather than inferred from these local
checks. The twelve approved lifecycle scene baselines remain unchanged.
