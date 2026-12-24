# Private dashboard preview

`POST /cognition/preview` is relative to the Hermes dashboard plugin router.
It accepts only `{"query":"paper"}` and returns at most eight current `id` and
`revision` pairs under `refs`. It never passes a bearer, source body, or reusable
selection handle to a conversation. This is not admission for CLI or group chat.

Use only on a trusted single-owner dashboard with an interactive Hermes session
provider supporting `verify_session`, the Palimpsest engine available in the
host Python environment, and exact metadata enabled on the scoped authority.
The profile's validated authority configuration must reference a private read
credential directly inside its home. No write credential is needed.

The operator must provision a private (0600) regular file `cognition-owner.json`
in that profile home with exactly these JSON string fields:

- `provider`, `org_id`, `user_id`: the verified session provider, organization
  (empty for providers without an organization), and stable owner subject.
- `home`: the canonical absolute path of this profile home.
- `endpoint`, `namespace`, `workspace`: the exact configured authority scope.
- `generation`: a unique nonempty grant version; rotate on every regrant.

Never populate these fields from a chat request. Remove the file to revoke
access. The route rechecks the grant, credential, provider session and current
source evidence before returning. It cannot retrospectively erase returned
references or detect an identity-provider logout that the configured verifier
still treats as valid. There is no cluster-wide transaction across these reads.
Missing prerequisites and revoked access return the same generic 403.

To run the synthetic ASGI check in a compatible Hermes environment with FastAPI,
MCP 1.x and the native memory store adapter on the import path:

```sh
PALIMPSEST_TEST_DASHBOARD_PREVIEW=1 python -m unittest tests.test_hermes_private_preview
```
