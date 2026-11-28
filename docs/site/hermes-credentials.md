# Hermes managed credentials

The repository includes a scope-bound Hermes provider adapter, not a general
endpoint switcher or a bundled Hermes installation. Generic clients can use
[MCP](agents.md#mcp-clients) without loading the provider. Discover the target
server's tools before relying on any integration: native OpenSearch authority
does not implement the adapter's SQLite capture, document or session flows.

The legacy `palimpsest install hermes` command copies the adapter and a manifest
into the selected Hermes home. It does not validate that the loader activates
it, provision credentials or change the active conversation. Do not confuse
it with the reversible local stdio client installer.

1. Use the compatible Hermes loader and deployment-supported configuration.
   The adapter advertises `bearer_token` and otherwise resolves
   `PALIMPSEST_TOKEN` through the approved profile's secret handling. Keep the
   token in managed configuration, never chat, a URL or a committed client file.
2. Verify the loaded provider and active profile. An explicit provisioned
   credential takes precedence. A valid bound secret scope is authoritative:
   a miss does not borrow ambient credentials or another profile's secret
   source. An unstamped launch mapping is accepted only when both profile
   identities match the adapter's supported default. Older runtimes without
   the scope API retain environment compatibility.
3. For a missing credential, check the active profile's configured secret
   source instead of increasing the timeout or copying a token between profiles.
   Evaluation uses a separate read-only configuration and cannot inherit the
   production credential.

For Hermes loader and secret-source setup use the [Hermes Agent documentation](https://hermes-agent.nousresearch.com/docs).

## Verification limits

Check transport and authenticated health first. Then reload through the
supported Hermes mechanism and try a known eligible query and an unrelated
query in a fresh conversation. Finally verify delivery in the intended model
request if prompt context matters. A fresh subprocess does not refresh a
cached conversation, and passing health does not establish recall or latency.
The optional request hooks described in [Agent clients](agents.md) are source
composition and test evidence, not automatic activation by adapter install.

## RPC response integrity

The provider validates the correlated JSON-RPC response and bounds JSON/SSE
reads. A malformed, oversized or mismatched response is not a successful
operation or necessarily a credential problem. If a mutation fails after being
sent, inspect the exact target or supported replay state before deciding what
to do; the provider does not automatically retry the write. See [Security](security.md)
and the [API overview](api.md).
