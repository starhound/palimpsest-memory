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

## If the panel says “Preview unavailable”

Sign in again, check the selected profile and retry. The panel deliberately
reports the same error for a missing grant, an expired session and a scope
mismatch. A working chat grant does not authorize this panel.

For a new grant, place only the verified provider identity (string fields
`provider`, `user_id`, `org_id`; use an empty organization when absent) in a
private JSON file. Obtain those values from the authenticated provider or
administrator, never a model response. Do not include passwords or tokens.
Run in the intended profile:

```sh
hermes palimpsest cognition grant-preview --confirm < owner-identity.json
```

The command derives the scope and generation and refuses to overwrite a grant.
Test with a known query and check that only IDs and revisions appear. To revoke,
run `hermes palimpsest cognition revoke-preview --confirm` and repeat the query;
the panel must clear the references. Regrant only after verifying the identity
and scope again. Neither operation changes [private chat](NATIVE_COGNITION.md).

## Grant format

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
