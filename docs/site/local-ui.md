# Use the workspace UI

The standalone workspace UI is a client of an existing engine, not a Hermes
extension or a second memory store. First check which engine scope you signed
into. Two views can legitimately show different records if their backends or
scopes differ.

| UI mode | What to use it for |
| --- | --- |
| `palimpsest-ui` with the SQLite-backed HTTP service | Browse, search, inspect evidence and explore the Atlas. Review and source changes need separately enabled authority. |
| Standalone OpenSearch authority viewer | OIDC sign-in for exactly one configured subject in one private workspace. Browse, hybrid search and inspect active records. It is read-only even if you have a write credential elsewhere. Historical aggregates, review, source management and Atlas representation/graph operations are not supplied by this backend. |

## Start on loopback

With `palimpsest-global` already running locally and an authorized
`PALIMPSEST_TOKEN` supplied securely to the viewer's launch environment:

```sh
palimpsest-ui --backend http://127.0.0.1:15400 --port 17840
```

From a source checkout use `python -m adapters.local_ui` with the same flags.
The backend origin must be IPv4 loopback HTTP. Open `http://127.0.0.1:17840`
and enter the one-time code from `~/.local/state/palimpsest-ui/login-code` on
that host. The code rotates on successful sign-in; never enter the engine
bearer token in the browser. This is a trusted-host workflow, not public signup.

## Optional direct LAN HTTPS

Use the operator-provided HTTPS dashboard and a trusted certificate. Do not
continue past a certificate warning. On an OIDC-enabled origin, use its
configured SSO sign-in, for example with Authentik as the identity provider.
The operator configures the permitted subjects and the callback origin;
choosing a different provider or URL in the browser does not change scope.
OIDC is a sign-in option for the full UI and mandatory for the authority
viewer. The authority bridge is `python -m adapters.authority_viewer`, not an
OpenSearch option to `palimpsest-ui`. Provider consents for Drive, GitHub and
other sources are separate.
See [deployment](deployment.md) and [security](security.md) for setup boundaries.

### TLS peer refusal boundary

If the browser refuses the origin, stop and ask the operator to verify the
hostname and trust chain. A TLS refusal is not an empty workspace or a reason
to send a bearer token through another origin.

<a id="dashboard-sections"></a>

## Find your way around

- Start in **Overview** or **System** to confirm engine, workspace and available
  capabilities. An unavailable result is not a zero count.
- Use **Library** to browse active records or **Search** to ask for ranked
  evidence. Open **Inspect record** and verify its ID, statement and any
  provenance. Missing history or citation fields should stay missing.
- On the full workspace, open **Memory space** (Atlas on mobile) to explore the
  current authorized snapshot. Start from an inspected record to select its
  exact ID. Use **Return to inspected record** to return to the evidence. A
  missing node is not replaced with a similar statement.
- Use **Integrations** for source passages and **Review inbox** for proposals,
  not to edit an arbitrary fact. See [workspace workflows](workspace-workflows.md).

## Follow evidence through the workspace

From a search result follow an exact citation, compare the text with the claim,
and go back to the original inspection context. In Atlas, a BSC neighbor is a
similar representation, a stored edge is a recorded relationship, and a live
signal is observed retrieval activity. None is approval or proof of truth.
Partial snapshots and missing codes limit what you can infer. See [Brain map](brain-map.md)
and [Graph activity](graph-activity.md).

## Navigation, scope, and session state

Navigation restores views, not authorization. Private selections, result
context and drafts belong to the current session. Sign out when finished.
After expired or refused access, sign in and reload before using an earlier
result; a refused mutation is not queued for replay.

### Reading preferences and session navigation

Reading preferences affect presentation, not access or stored records. Use
browser history to return to a view and reopen exact record or citation
context when the session no longer has it.

## Optional administration and effective settings

Sign-in alone does not grant management. On the full UI a configured OIDC
management group or role can unlock source changes; an operator can instead
provision a separate management code. Use the capability shown by the UI for
the particular action. The authority viewer exposes no management path.

## Review settings drafts before applying

Settings distinguish loaded values from unsaved changes. Review any supported
changes before applying; reload and reconcile if the expected version changed.
See [settings authorization](admin-settings-authorization.md).

## Read lifecycle counts in their proper scope

Active Library counts and historical Lifecycle aggregates may come from
separate reads with different definitions. Treat partial or unavailable counts
as such. A general Library fallback is not an exact historical drilldown.

## Understand System checks and diagnostic privacy

Use **System** to distinguish reported capability from a successful readiness
check. Review the diagnostic preview before downloading when that action is
available. Do not add credentials or source content to a support report.

## Read-only project evidence

On the full workspace, **Projects** can inspect already indexed, allowed
repositories. Browser reads do not accept arbitrary local paths. For task
context and Git freshness use [Code intelligence](coding.md).

### Explicit repository metadata confirmation

A preview is not registration, and metadata registration is not indexing. An
operator-allowed alias and separate confirmation are required where registration
is offered. Recheck the preview if the observed revision or access changes.
Use the [API catalog](reference/operations.md) for the supported operations.
