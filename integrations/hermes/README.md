# Palimpsest for Hermes

This directory owns the native Palimpsest memory provider and its host setup. `palimpsest install hermes` remains the supported activation entry point; it binds to an existing, scoped OpenSearch authority and verifies the selected profile. Follow the [Hermes setup and credential guide](../../docs/site/hermes-credentials.md) for the exact command and supported host revision. The optional compatibility patch is pinned and must not be applied to an arbitrary checkout.

The provider is bundled in the Palimpsest wheel; this directory is not advertised as a separately published Hermes package. Never distribute profile state or credentials with provider files.

## Gateway receipt compatibility boundary

The isolated host fixture's settlement observer is test-only. It receives a `LaunchCandidate` with a replay identity (owner profile, admission, original DM receipt), but the receipt contains only a text digest, not the original input. The observer is not a provider callback and cannot drive the CLI capture hook. Do not substitute the current event or the session transcript for the original input.

Before enabling any gateway capture, a supported host API must deliver a confirmed completion bound to the owning profile and the exact original DM text (verified against the receipt digest). An integration must reject non-explicit requests, use the exact replay identity rather than an attempt generation for deduplication, and keep automatic consent off unless the scoped writer has an explicit current grant. No gateway capture is installed or enabled here.

Run `python -m unittest tests.test_hermes_gateway_receipt_boundary` from the repository root. Set `PALIMPSEST_HERMES_RECEIPT_FIXTURE` to the isolated host checkout to also inspect the fixture's field contract. That check reads source without executing it or contacting an authority; the CLI callback compatibility check runs without the host fixture.

The synthetic proposal in `tests/test_hermes_gateway_callback_contract.py` is a tests-only fixture, not a supported host API or registered hook. It defaults off and models confirmed completion checked against independently supplied owner and admission values. It checks the SHA-256 digest of the exact UTF-8 input without trimming or normalization and separately requires an explicit `Remember that ` directive. The returned `(profile_id, admission_id, receipt)` identity is stable on exact replay and changes with the admission or receipt; the fixture does not deduplicate writes or establish provenance, delivery, consent, or write authorization. Run it from the repository root with `python -m unittest tests.test_hermes_gateway_callback_contract`.

## Automatic turn capture

On a fresh primary CLI session, the installed provider binds Hermes's completed-turn callback to its profile-scoped OpenSearch authority. This is not enabled for gateway, cron, forks, or subagents. Installation and `auto_approve_background` do not grant capture consent.

The authority must expose `candidate_capture_automatic` on the installed endpoint. Using the profile's write credential, record an explicit `active` / `durable` policy with no denied categories via `capture_consent_set` (use the version returned by `capture_consent_inspect`). The server checks that credential's actor and the exact current grant version before every enqueue or replay. Another actor's grant, a missing grant, or a changed or revoked grant cannot authorize a new attempt. An enqueue already admitted before a concurrent policy change may finish; consent and queue writes are not atomic. Version `501` is reserved for terminal revocation if a grant reaches version `500`. There is no fallback to manual capture.

A completed human turn starting with `Remember that ` followed by a single line of text proposes only the statement after that prefix. This is not general conversation mining and does not call a model. The queue stores the proposed statement and an opaque turn digest, not the original user message, assistant response, transcript, or tool results. Review remains separate: a pending proposal is not recallable memory. Hermes's own session history is unaffected.
