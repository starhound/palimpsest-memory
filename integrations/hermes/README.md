# Palimpsest for Hermes

This directory owns the native Palimpsest memory provider and its host setup. `palimpsest install hermes` remains the supported activation entry point; it binds to an existing, scoped OpenSearch authority and verifies the selected profile. Follow the [Hermes setup and credential guide](../../docs/site/hermes-credentials.md) for the exact command and supported host revision. The optional compatibility patch is pinned and must not be applied to an arbitrary checkout.

The provider is bundled in the Palimpsest wheel; this directory is not advertised as a separately published Hermes package. Never distribute profile state or credentials with provider files.

## Automatic turn capture

On a fresh primary CLI session, the installed provider binds Hermes's completed-turn callback to its profile-scoped OpenSearch authority. This is not enabled for gateway, cron, forks, or subagents. Installation and `auto_approve_background` do not grant capture consent.

The authority must expose its native candidate tools on the installed endpoint. Using the profile's write credential, record an explicit `active` / `durable` policy with no denied categories via `capture_consent_set` (use the version returned by `capture_consent_inspect`). The authority resolves the consent actor from that credential; another actor's grant does not apply. A missing grant, pause, revocation, narrower policy, or unavailable authority stops new capture. Consent is checked on every eligible turn, so changes do not require a Hermes restart.

A completed human turn starting with `Remember that ` followed by a single line of text proposes only the statement after that prefix. This is not general conversation mining and does not call a model. The queue stores the proposed statement and an opaque turn digest, not the original user message, assistant response, transcript, or tool results. Review remains separate: a pending proposal is not recallable memory. Hermes's own session history is unaffected.
