# Cognition dashboard and Hermes preview

## Dashboard

The local dashboard Cognition workspace is `/cognition`. It uses existing login and scoped backend. A fresh dashboard can preview and inspect sources without provisioning a sidecar. Preview is capped at eight sources, expires after two minutes, and is bound to validating browser login, credential, workspace and exact ordered revisions. Opening or previewing does not download anything. `PALIMPSEST_COGNITION=0` disables the new host surfaces without changing ordinary recall or explicit CLI use.

Dashboard views can show timeline facts, episodes, procedures, observed outcomes, routing, explicit prefetch and contextual token results when inputs exist. An unbound preview does not invent observations or materialize episodes. The read API does not write feedback, transitions, a binding or token index. Existing SQLite bindings must match the exact selection. Unsafe, hot or oversized sidecars are not repaired by reads. General maintenance is not exposed by this bridge; independently reviewed proposal approval remains separate.

For personal SQLite only, the loopback dashboard can open an existing database with `--cognition-db /absolute/path/to/existing.db`, using the engine's namespace/workspace environment. This allows management through the dashboard's separate admin login and matching source admin credential. It is not an isolation boundary against peers with raw access to your account or files. Use **Preview exact revisions → Review source text → Save this exact working set**. The first successful save creates adjacent `<database>.cognition`; it does not overwrite an existing binding. Changed revisions require a new preview; a missing or revoked source makes the whole selection unavailable. Feedback and transition observations require explicit browser actions. Prefetch reads same-login transition evidence; it is not background retrieval or a push into model context.

Access and opt-ins distinguishes fixed host scope from selected working-set content, and labels unsupported audit/maintenance surfaces unavailable. It does not synthesize a decision or consolidation log from facts or outcomes. The local manager can show pinned MiniLM revision, download size and free-space estimate, then explicitly request download and rebuild for still-authorized bound records. No memory text is sent with model download. A verified matching index and successful contextual query are required to show encoder fingerprint; files or hash index alone do not. Without runtime, model or index, token results need configuration; ordinary recall remains independent.

A single-owner OpenSearch dashboard can perform a read-only preview only when its scoped read role verifies concrete authority identity and advertises `memory_select_retained_revision`, the explicit exact-metadata option. Missing or withdrawn metadata never falls back to inspect-only recall. Requests recheck current evidence but provide neither cross-record transaction nor remote durable bind.

## Hermes

**Opt-in.** An ordinary provider connection does not admit a conversation. Start with `palimpsest_cognition_status` in the private turn. Status does not read memory. The two grants are independent:

| Surface | Authorized result | Required permission |
| --- | --- | --- |
| Dashboard or Desktop preview | Up to eight exact references, not a reusable access handle | Owner preview grant (`cognition-owner.json`) and verified login |
| Private chat evidence | At most eight records and 4 KiB total, read-only; current only unless a session-bound project grant explicitly allows one superseded predecessor | Verified turn, matching scope and separate `cognition-chat.json` grant |

Stock Hermes lacks this turn admission contract. On supported pinned hosts, the base patch covers the in-process path. Relayed Dashboard or Desktop turns require the matching relay patch and a live verified lease. Queued local turns and standalone login support are revision-specific. Group chats and unverified owners are excluded. Never infer identity from prompt text.

Removing the chat grant or changing its generation revokes that grant. Sign-out invalidates the login. Neither grant permits capture, automatic binding or approval. Set `PALIMPSEST_COGNITION=0` to disable host cognition surfaces without disabling ordinary recall or the explicit CLI.

[Preview troubleshooting](troubleshooting.md#hermes-says-preview-unavailable) · [Host setup and revocation](https://github.com/starhound/palimpsest-memory/blob/v0.21.0/integrations/hermes/NATIVE_COGNITION.md) · [Private preview contract](https://github.com/starhound/palimpsest-memory/blob/v0.21.0/integrations/hermes/PRIVATE_PREVIEW.md)
