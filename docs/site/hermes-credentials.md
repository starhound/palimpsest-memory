# Hermes managed credentials

The production provider resolves credentials in the default profile without writing tokens into `os.environ`. Explicit server configuration still takes precedence. With an active Hermes secret scope, the stamped default-profile mapping is authoritative: missing keys do not fall back to ambient credentials or trigger another profile's source. A foreign or unstamped scope is refused for this production-only provider.

Without an active scope, the provider verifies the current Hermes home is `/data`, uses the supported scoped-secret lookup, and, if absent, hydrates the default profile's configured external secret source through Hermes' native API. Hydration is cached and controlled by Hermes; the adapter does not invent a credential command, parse another profile's configuration, or persist source output. Runtime lookup failures fail closed. Older standalone Hermes without secret-scope APIs retains process-environment compatibility.

Evaluation configuration does not invoke production-source hydration. Evaluation credentials remain explicit and isolated; inherited production credentials are still refused at an evaluation endpoint. No authentication error causes a mutation retry. HTTP error response bodies are closed without reading or exposing them.

Configure managed secrets in hPanel → Hermes Agent → Dashboard → Environment, or the deployment's existing supported secret-source configuration. Do not edit shell startup files or managed `.env` files as a persistence workaround. Missing credentials are not fixed by increasing a network timeout.

## Verification limits

The credential issue was reproduced with a fresh actual Hermes loader: inherited-only provider had no token and could not authenticate; the candidate initialized and read deployed health via the configured source, while the raw token environment variable remained absent. This proves fresh-instance credential resolution, not hot reload of an existing conversation. Existing sessions cache provider modules and need a supported session/runtime refresh before installed changes are used. No tool schemas or active prompts are monkeypatched.

The intermittent first recall timeout remains a separate latency defect. Passing authentication does not establish cold-start or percentile recall latency. Negative tests use synthetic credentials and preserve foreign-scope, evaluation, source-failure and no-replayed-write boundaries.

## RPC response integrity

The next transport hardening slice requires JSON-RPC 2.0 responses to carry the exact integer request ID and exactly one result or error field. Result payloads must be objects; protocol errors use fixed local diagnostics rather than raw server error messages. This is correlation and format validation, not server-origin authentication.

Response reads request at most 4 MiB plus one detection byte and reject oversized bodies before parsing. UTF-8 decoding is strict; duplicate JSON keys and nonfinite numbers are refused rather than repaired. This bound limits accepted response bytes, not the server's work or total socket duration.

For bounded SSE responses, keepalives and well-formed notifications may precede a single response. Multiline data fields are joined according to SSE framing. More than one response frame is ambiguous and refused; an arbitrary first frame is never treated as the answer. This parser processes a completed bounded response and does not claim to support indefinite streaming connections. Mutations retain the no-automatic-retry policy, including when response validation fails after a possible server commit.
