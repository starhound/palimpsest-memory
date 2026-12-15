# Palimpsest for Hermes

For a new Hermes profile, install the [community memory plugin](https://github.com/NousResearch/hermes-agent/blob/main/plugin-catalog/palimpsest.yaml) from the Hermes catalog:

```bash
hermes plugins install palimpsest
```

[Configure the profile and verify recall](../../docs/site/hermes-credentials.md#catalog-install). The catalog uses a reviewed commit, not this branch. If you already use the managed installer, keep using it for upgrades.

## 0.19.0 native provider

Upgrade the authority first, then reinstall the generated plugin using the same scoped settings. Restart the host after draining active turns. Check [native selection and recovery](../../docs/memory-quality.md). Both managed targets share one scan on legacy authorities. New authorities filter by exact source without relaxing overall capacity limits. Prefetch and `palimpsest_recall` support [bounded query expansion, time and relationship evidence](../../docs/site/retrieval.md). [Layers](../../docs/layers.md) are separate opt-in host tools, not implicit cross-profile access.

This directory owns the native Palimpsest memory provider and its host setup. `palimpsest install hermes` is the alternative for managed installations; it binds to an existing, scoped OpenSearch authority and verifies the selected profile. Follow the [Hermes setup and credential guide](../../docs/site/hermes-credentials.md) for the exact command and supported host revision. The optional compatibility patch is pinned and must not be applied to an arbitrary checkout.

The provider is bundled in the Palimpsest wheel; this directory is not advertised as a separately published Hermes package. Never distribute profile state or credentials with provider files.

## Gateway receipt compatibility boundary

The isolated host fixture's settlement observer is test-only. It receives a `LaunchCandidate` with a replay identity (owner profile, admission, original DM receipt), but the receipt contains only a text digest, not the original input. The observer is not a provider callback and cannot drive the CLI capture hook. Do not substitute the current event or the session transcript for the original input.

Before enabling any gateway capture, a supported host API must deliver a confirmed completion bound to the owning profile and the exact original DM text (verified against the receipt digest). An integration must reject non-explicit requests, use the exact replay identity rather than an attempt generation for deduplication, and keep automatic consent off unless the scoped writer has an explicit current grant.

## Shipped gateway capture consumer

`integrations/hermes/authority.py` (deployed as the plugin's `__init__.py`) now carries the consumer half of that contract as `GatewayCompletionV1`, `GatewayReceiptV1`, `GatewayCommitEvidence` and `GatewayTurnCapture`. It is default off: constructing it without `enabled=True` refuses every completion, and installation never arms it. A capture is accepted only for an exact version-1 envelope whose profile matches the bound owner, whose receipt binds the exact admitted UTF-8 bytes (no trimming, padding, normalization or projection), whose evidence names two distinct committed transcript rows with matching user and assistant digests, and whose final-text delivery is confirmed. Streaming, media, group, synthetic and non-Telegram paths are refused.

The consumer then reads the profile writer's own consent through the authenticated `capture_consent_inspect` and requires `capture-consent-v1`, `explicit: true`, `active`, `durable`, no denied categories, the bound actor and the configured scope. Only then does it call `candidate_capture_automatic` with the inspected actor and version, a turn identity derived from profile plus admission and a replay identity derived from that identity, the receipt digest, the committed reply digest and the session. Exact replays return the same single pending candidate; changed bytes under one admission are refused by the authority's create binding; a distinct admission is a distinct turn. There is no manual capture, approval, store or SQLite path on any failure, and an unverified write is reported as refused rather than success.

Tests: `python -m unittest tests.test_hermes_gateway_capture`.

The directory also ships `integrations/hermes/plugin/`, a generated, self-contained plugin directory for the Hermes plugin catalog; it reads the same authority settings from Hermes' secret scope (`PALIMPSEST_AUTHORITY_ENDPOINT`, `..._NAMESPACE`, `..._WORKSPACE`, `PALIMPSEST_READ_TOKEN`, `PALIMPSEST_WRITE_TOKEN`) when the profile has no `authority.json`. Regenerate it with `python scripts/build_hermes_plugin.py`; a test fails if it drifts.

**Host producer:** the additive host contract now exists — `hermes.committed_turn.v1` with `MemoryProvider.on_committed_turn`, implemented in the Hermes tree at `9903903a6c903ec9bdf55aa035513e714d2e9b5e`. This provider declares `committed_turn_capture_api_version = 1` and consumes it, so automatic capture is reachable on the surfaces that contract covers (gateway final delivery for Telegram, the Webapp `local` adapter and `api_server`, plus CLI stdout). It is not reachable where the host cannot prove delivery: TUI has no display-ack receipt, restart replay of a settled admission emits no capture, and decorated/footer deliveries are refused rather than guessed. A host without the callback is unaffected because it never invokes it.

Run `python -m unittest tests.test_hermes_gateway_receipt_boundary` from the repository root. Set `PALIMPSEST_HERMES_RECEIPT_FIXTURE` to the isolated host checkout to also inspect the fixture's field contract. That check reads source without executing it or contacting an authority; the CLI callback compatibility check runs without the host fixture.

The synthetic proposal in `tests/test_hermes_gateway_callback_contract.py` is a tests-only fixture, not a supported host API or registered hook. It defaults off and models confirmed completion checked against independently supplied owner and admission values. It checks the SHA-256 digest of the exact UTF-8 input without trimming or normalization and separately requires an explicit `Remember that ` directive. The returned `(profile_id, admission_id, receipt)` identity is stable on exact replay and changes with the admission or receipt; the fixture does not deduplicate writes or establish provenance, delivery, consent, or write authorization. Run it from the repository root with `python -m unittest tests.test_hermes_gateway_callback_contract`.

## Automatic turn capture

Automatic capture is not supported through the pinned Hermes CLI, gateway, or TUI. The pinned CLI runs through the gateway and supplies author metadata even on a human turn. The installed provider rejects non-null author metadata: a non-bot marker is attribution, not proof of an authorized capture. A disposable integration probe completed a CLI reply with the provider active and the scoped writer's grant enabled, but did not enqueue a candidate.

The isolated provider acceptance test drives a primary CLI-shaped callback through Hermes's `MemoryManager.sync_all`; it does not launch a real CLI turn. On that callback path, the session ID must match the binding it snapshots. Shutdown clears the binding, and reinitialization clears it until the new binding is ready. An initializer superseded by either transition cannot publish its binding. A callback that already snapshotted a matching old binding may still finish on that binding; shutdown and reinitialization do not cancel it or redirect it to the new client. A session ID change without provider reinitialization leaves capture off for the new ID. This path is not enabled for TUI, gateway, cron, forks, or subagents. Installation and `auto_approve_background` do not grant capture consent.

Availability checks validate local configuration, not remote health. The provider reports unavailable while initializing or after shutdown; a probe started before either transition cannot overwrite the current diagnostics. Store selection is separate: missing authority configuration permits the built-in store, but invalid configuration fails closed.

The authority must expose `candidate_capture_automatic` on the installed endpoint. Using the profile's write credential, record an explicit `active` / `durable` policy with no denied categories via `capture_consent_set` (use the version returned by `capture_consent_inspect`). The server checks that credential's actor and the exact current grant version before every enqueue or replay. Another actor's grant, a missing grant, or a changed or revoked grant cannot authorize a new attempt. An enqueue already admitted before a concurrent policy change may finish; consent and queue writes are not atomic. Version `501` is reserved for terminal revocation if a grant reaches version `500`. There is no fallback to manual capture.

On the eligible callback path, `Remember that ` followed by a single line of text proposes only the statement after that prefix. This is not general conversation mining and does not call a model. The queue stores the proposed statement and an opaque turn digest, not the original user message, assistant response, transcript, or tool results. Review remains separate: a pending proposal is not recallable memory. Hermes's own session history is unaffected.

## Catalog updates

Hermes takes catalog plugins at an exact commit a maintainer reviewed, and a listed plugin must not update itself. A release therefore only produces a *proposal*: `python scripts/publish_client_updates.py propose --tag vX.Y.Z --output <dir>` verifies the tag (versions agree and the generated plugin equals its sources) and writes `hermes-catalog/palimpsest.yaml`, the entry for a pull request to `NousResearch/hermes-agent`. The tool opens no pull request.

- **Pending catalog review is not delivery.** Until a maintainer merges the entry and the catalog is republished, no Hermes install can see the new version. After that, the user runs `hermes plugins update palimpsest`.
- **Unattended updates** are Hermes' own opt-in switch, `hermes plugins auto-update on` (`plugins.auto_apply`, host-wide, off by default). Hermes still refuses a widened pin or new capabilities unattended. Palimpsest never sets it.
- **Not updated by this path:** installs made with `palimpsest install hermes`, `--legacy-hermes`, a hand copy, or a Git URL / `--ref`. Re-run `palimpsest install hermes` with the same profile and authority options for those.
- The profile's `authority.json`, token references and `memory.provider` live in the Hermes home and are not part of the catalog payload; an update replaces only the plugin's generated files (verified in an isolated home).

`python scripts/publish_client_updates.py status --proposal <dir>` reads only public state (the published catalog and `main`'s marketplace file) and reports `not_listed`, `listed_other_commit` or `listed_at_release`. It never reports that users received an update, because only a client's own install record can show that.

Tests: `python -m unittest tests.test_client_updates`. Set `PALIMPSEST_CLIENT_UPDATE_HOSTS=1` to also drive the real `claude` and `hermes` executables in disposable config directories.
