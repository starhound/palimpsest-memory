# Use the workspace UI

The standalone viewer is separate from the Hermes WebUI extension. It reads the
existing engine through authenticated HTTP. Its normal viewer session cannot
mutate memory; it never opens SQLite directly or starts another engine. Optional
administration requires a server-reported management capability. Configured SSO
roles/groups or a separate local admin code can enable it, as described below.
The responsive workspace includes inventory, search, readable evidence
inspectors, projects, lifecycle, system information and the default orbitable 3D
sphere. The Review inbox and Integrations add explicit reviewed writes under the
separate management session. Provider logos and typography are served locally.
See [connected sources and document RAG](sources.md) for provider authorization,
selected repository/document indexing, scheduled freshness and memory proposals.

**Path:** start the existing engine → start the viewer → read the private login code → sign in → search → inspect evidence details.

For engine setup see [Deployment](deployment.md); for understanding an empty result see [Retrieval](retrieval.md#diagnosing-missing-recall).

## Reading preferences and session navigation

**Settings → Appearance** offers System, Light and Dark. System follows the
device preference. The choice belongs to this signed-in browser session and
resets at sign-out. In the library, Comfortable and Compact density change row
spacing while retaining statement text size, expanded rows and usable controls.
The inspector-surface preference offers ambient or opaque reading panels on the
sphere without changing its point colors, depth, camera or stored connections.

Pin up to six existing workspace destinations for this browser session. The
manager opens in the workspace content area while keeping the current view
mounted underneath; closing returns to that task. Reorder or remove a pin
without navigating. A pin contains only an allowlisted destination slug, and
sign-out clears the pin preference. Pins do not store record IDs, search queries
or statement text.

Contextual help explains settings conflicts, expired administration and missing
project aliases in a side panel. Closing restores focus and the current draft.
The steps can return to the existing task or open a shipped public guide; they
cannot reload values, apply settings, register a repository or change access.
A missing topic uses the nearest supported guide and says so.

## Explicit repository metadata confirmation

In **Projects**, select an operator-configured alias, enable the separate local
administrator session in **Settings**, then choose **Preview repository**. For a
Git-root preview with a HEAD revision, review the alias, server-derived namespace
and workspace, and exact revision. Select **Confirm metadata-only registration
for this alias and HEAD**, then **Register repository metadata**. Ordinary local
login alone cannot register; the existing authenticated, CSRF-protected viewer
proxy calls `code_repository_register` and records an auditable receipt.

The preview and confirmation are HEAD-only point-in-time observations, not a
binding of dirty source bytes or future filesystem state. A changed HEAD is
refused: obtain a new preview and explicitly confirm the new revision. Directory
previews without a Git-root HEAD deliberately have no registration control.
Success is labeled **Registered metadata only; not indexed.** Source-file reads,
indexing, content ingestion and memory approval remain separate operations.

The Projects screen also shows a workspace workflow ledger. It records only
successful UI responses observed in the current browser session, plus explicit
failed or unknown outcomes. Each gate remains unknown until its own operation
returns; inspecting an existing index does not imply registration, and setting
up provider authorization does not imply indexing. The ledger can span separate
repository and document sources, so it does not claim that unrelated receipts
form one provenance chain. It stores opaque IDs, operation names and revision or
evidence hashes, not task text or source passages. Logout clears the ledger.

A synchronous pending guard prevents double submission. Closing the dialog does
not cancel an in-flight write; reopening the same alias/revision in the mounted
Projects view retains its pending, completed or unknown state. A transport error
may occur after a commit: the UI reports **outcome unknown** and does not retry.
Ask an operator to reconcile that request rather than opening a new session to
repeat it. Attempt tracking is transient component memory, not a durable recovery
ledger; navigation/reload does not establish whether a prior request committed.
Admin revocation removes confirmation controls after refusal; logout clears the
view. Alias-only browser input cannot select filesystem paths or server scope.

The executable isolated workflow is `cd ui && npm ci --ignore-scripts && npm run
build && PALIMPSEST_TEST_PYTHON=/path/to/python3.14 node test-registration-confirmation.cjs`. It starts disposable Store/HTTP/viewer
instances and Chromium, not production ingestion. Source/browser verification is
separate from deployed UI availability and representative human task benefit.

## Find your way around

- **Overview** shows the current scoped active inventory, pending candidates and
  maintenance findings. Its category/provenance summaries have exact-count tables.
- **All memories** filters stored records. **Search** returns eligible evidence; inspect a result for its source,
  provenance and recorded history. Stored membership does not guarantee recall.
- **Brain map** opens the orbitable 3D sphere. Memory, repository and document
  points retain distinct markers; hues and depth help distinguish connections.
  The 2D overview and query snapshot are separate views. The **BSC lab** uses
  explicit synthetic operands to explain bit operations; it does not display
  live memory vectors.
- **Integrations** lists provider capabilities and connection requirements.
  Connect an individually authorized account or an operator-approved profile,
  select its returned repository/document scope, then index its evidence.
  Source details show the indexed revision and returned refresh/reuse metrics;
  missing metrics stay unreported. Indexing does not automatically save memories.
- **Review inbox** compares a proposed statement with its exact source evidence.
  For captured conversation candidates it shows the immutable source span beside
  the proposed statement, source and statement hashes, and captured/current
  consent when reported. A missing consent value remains unreported; the UI does
  not infer an affirmative grant. The separate admin session is required to
  inspect another principal's candidate and make an explicit decision. Saving
  requires an exact statement hash and backend source/consent revalidation;
  source-derived memory visibility starts private. A successful decision still
  needs a separate eligible-recall request before the Recall gate is complete.
  It also shows authorized unresolved source-support changes and conservative
  duplicate groups. Support changes are non-actionable hash/revision notices;
  exact duplicate-group dismissal hides only that reviewed membership and does
  not change candidate or memory state.

- **Lifecycle** separates historical lifecycle counts from the active inventory
  and reports maintenance findings. **System** shows the serving version, commit,
  reported native scoring mode and current capability checks.
- **Settings** shows effective configuration. Its separate management login is
  distinct from whether the engine offers editable numeric tuning; unavailable
  tuning remains disabled after a successful login.

On narrow screens the bottom navigation opens Workspace, Review and Atlas;
**More** contains the other sections. The toolbar Account menu and workspace footer provide snapshot refresh and
sign-out. Tablet layouts use a Sections drawer; Escape closes a drawer or open
menu and restores its control.

## Follow evidence through the workspace

The Library has removable applied-filter chips and exact lifecycle facets, a
10/25/50/100-record page-size control, expandable statements, and a read-only
comparison of two returned records. Comparison displays returned values without
choosing a winner. A failed collection read retains prior rows as stale and
disables their actions until a fresh read succeeds; permission refusal withdraws
protected rows.

The inspector provides bounded Previous/Next navigation through the current
returned page or search results. It cancels superseded detail reads, keeps focus
on the same navigation control, and preserves the calling list's filters and
page. Local provenance/history filters do not call the engine. Copy actions are
explicit, safe returned HTTP(S) locators open separately, and timestamps retain
raw values when their timezone is not reported. Correction diffs retain their
engine-reported basis and truncation limits.

**Show this record in the sphere** requests that exact memory ID in the completed
authorized snapshot and uses the existing frame-selection camera action. A
missing record or failed snapshot produces an explicit unavailable result; it
never chooses a similar point. **Return to inspected record** restores the
calling section and re-reads that exact ID.

Search reports returned results and its limit separately from stored inventory.
Keyboard movement stays within those returned IDs. Its recent-query picker is
private browser memory only: choosing a query fills the input without submitting
it. Clear, sign-out, access denial, and scope replacement remove that history.
**Filter inventory by this phrase** is a separate explicit action that applies a
text filter to active inventory; it does not reproduce recall eligibility,
ranking, or scores. **Browse stored inventory** opens the general active Library.

Review queues retain individual exact-evidence decisions. Source proposal groups
use source/document/engine-revision identifiers, and missing bindings remain
separate rather than being joined by title. Filtering a group shows its selected
and remaining population. Queue summaries retain reported bounds and unknown
values. On phones, Queue and Details panes preserve their mounted context;
source-support notices can inspect the exact reported memory and return to that
same notice. Indexing and grouping never authorize saving a memory.

## Navigation, scope, and session state

**Quick find**, `Ctrl+K` on Windows/Linux, or `⌘K` on macOS opens the same section
picker. Type a section name, use the arrow keys and Enter, or click a result.
Search is the initial result; choosing it focuses the query field. Escape returns
focus to the opener. The picker contains navigation destinations, not privileged
commands. The shortcut hint is hidden while another modal owns keyboard input.

The skip link moves keyboard focus to the main workspace. Explicit section
changes focus the destination heading once; refresh does not move focus away
from an input. Browser Back, Forward, and reload restore an allowlisted section
route such as `#/integrations`. Routes contain no search text, record IDs, source
paths, tokens, or provider callback state. Only that section route is retained
in tab-scoped session storage for an engine SSO return; it never replays a write.

The scope disclosure includes both namespace and workspace on every viewport.
**Copy scope** copies only that pair. It is an informational label; changing it
does not change the serving credential or grant access. The snapshot disclosure
shows the last successful server timestamp with a date, timezone and relative
age. When the server omits it, the browser's successful receipt time is labeled
as such. Pending and failed refreshes retain the previous successful snapshot.

## Review settings drafts before applying

Settings shows human-readable labels, units, reported bounds, current effective
values, and process/restart behavior. Operator keys remain available in a detail
disclosure. A read-only or expired management session cannot edit controls.
Configured SSO administration links to the existing engine login; local-code
administration uses the separate code field. A successful engine sign-in alone
does not imply a management grant. Reloading capability state never repeats a
settings write.

Each edited numeric value is checked for its reported type, finiteness, integer
requirement, and bounds. Inline errors describe the affected field. The review
summary includes only validated changed values; resetting one draft retains the
others. **Apply numeric tuning** sends only those changes with the current
expected version, then reads effective values back. A draft is cleared only when
that read confirms its submitted value. Failed or uncertain outcomes retain
unconfirmed drafts and require review before an explicit retry.

Leaving Settings with unapplied drafts offers Stay, Keep drafts and leave, or
Discard drafts and leave. Drafts remain in browser memory only. An in-flight
write must settle before leaving through this guard. Closing/reloading the tab
uses the browser's unsaved-changes warning; no automatic submission occurs.
Logout, access denial, and scope replacement clear private session context.

## Read lifecycle counts in their proper scope

Lifecycle displays stable provenance, freshness, conflict, and event categories.
An explicit zero remains zero. Missing, invalid, or unsupported values stay
**Not reported**; partial groups explain their coverage without implying a
storage inconsistency. Historical lifecycle and maintenance aggregates remain
separate from active-library inventory and from eligible recall.

The local snapshot label uses the overview's own sample timestamp, with local
date/time, timezone and a machine-readable time value. Refresh keeps the previous
successful time beside the counts until a new overview succeeds. A missing or
invalid server timestamp stays unavailable; the browser does not invent one.

**Active library drill-downs** appears only for a positively reported exact
active-filter contract with complete count-consistent facets. Choosing a state
opens its read-only inventory filter and retains the originating facet/count
separately from current returned page sizes. Results may span multiple pages or
change after the originating snapshot. Maintenance totals can include historical
records; their **general active library** links explicitly make no promise to
filter that historical count. Navigation does not repair, revalidate, forget,
refresh a record, approve a proposal, or widen scope.

## Understand System checks and diagnostic privacy

System groups reported capabilities into **Configured**, **Currently active**,
and **Available to this session**. A configured adapter does not prove a running
service or an authorized provider account. Missing values remain **Not reported**;
explicit unknown classifications remain **Unknown**.

Source-service and provider-account reads are independent. Each has its own last
successful check time and retry control. A failure retains any prior result as
stale for transient failures without converting it into a negative capability,
and the other response remains available. Authorization refusal withdraws prior
check data and invalidates pending reads; it never keeps privileged account state
as a stale result. Reads started before a cleared authorization context cannot
restore their delayed payloads. Retry is explicit. A diagnostic preview is also
withdrawn on authorization refusal. It becomes available again only after both
capability checks succeed through explicit fresh reads; a stale preview cannot
be downloaded during that interval. Transient service failures still retain
their prior results as stale.
An explicit capability check returning HTTP 401 clears the diagnostic and its
download action and returns the viewer to sign-in without automatically retrying
either capability check.

**Preview diagnostic JSON** freezes the exact reviewed payload before any file is
created. It lists its fields and shows the JSON that **Confirm diagnostic
download** will write to a timestamped filename. Cancel creates no download.
A strict field/value allowlist excludes credentials, provider tokens, account
identities, source content, filesystem paths, raw errors, and arbitrary nested
capability data. Null indicates a missing or excluded value. A diagnostic is a
point-in-time report, not proof of deployment or successful account indexing.

**Help** is reachable in the desktop navigation, mobile More menu, and sign-in
screen. It explains shortcuts, scope, safe next steps, and the distinct Empty,
Unavailable, Unknown, and Not reported states, with links to these maintained
guides.

## Start on loopback

Install the package, configure the existing backend credential securely in the
launch environment as `PALIMPSEST_TOKEN`, then run:

```bash
palimpsest-ui --backend http://127.0.0.1:15400 --port 17840
# Source checkout alternative:
python -m adapters.local_ui --backend http://127.0.0.1:15400 --port 17840
```

The backend origin must be explicit IPv4 loopback HTTP. Disable public access to
the backend itself; the viewer is not a general-purpose remote proxy. The viewer
exposes enumerated inspection, source and review routes with the principal's
existing namespace/workspace; a browser cannot choose arbitrary backend operations
or impersonate another principal.

Open `http://127.0.0.1:17840`. Obtain a **one-time local UI code**, not the
provider token, from `~/.local/state/palimpsest-ui/login-code` on the viewer host.
The file is private (0600), rotates after a successful login and is removed on
normal shutdown. Never send the provider token to a browser or paste secrets
into chat. No third-party scripts, CDN, analytics or external fonts are loaded.

For another computer, forward the loopback listener through SSH:

```bash
ssh -N -L 17840:127.0.0.1:17840 memory-host
```

Read the local UI code over a separate SSH session on that host. This requires
host access; no default password or remotely delivered bootstrap secret exists.
Sessions expire after one hour and restarting the viewer revokes all sessions.
Explicit sign-out revokes the current server-side session. The in-memory session
cap is 16; reaching it clears existing sessions. Ten login attempts per minute
are permitted globally, so this is a small trusted-host viewer, not a public
multi-user login service.

## Optional direct LAN HTTPS

Non-loopback binding is refused without a certificate and key. Bind an explicit
IPv4 host address, not `0.0.0.0`. Example (replace documentation address and paths):

```bash
palimpsest-ui --listen 192.0.2.20 --port 17840 \
  --cert /private/path/viewer-cert.pem --key /private/path/viewer-key.pem
```

Use a certificate trusted by your devices and matching the IP address. If using
a self-signed certificate, verify its SHA-256 fingerprint over a trusted SSH
channel before trusting it in the browser. TLS sessions use `Secure`, `HttpOnly`,
`SameSite=Strict` cookies. Plain loopback sessions omit `Secure` so SSH forwarding
works without terminating TLS. Keep LAN access restricted by the host firewall;
no public port forwarding is needed or recommended. The listener accepts the
exact configured IP/port Host and matching Origin, not arbitrary reverse proxies.

The server is standard-library Python and makes bounded outbound calls to the
local provider, without proxy-environment inheritance or redirect following.
Four concurrent provider calls are permitted; provider failures are explicit
503 errors, never successful empty searches. Memory text is rendered with
`textContent`, not HTML. Results are not truth adjudication or executable advice.
Private responses are `no-store`; access logging is disabled to avoid query logs.

## Optional administration and effective settings

The **Settings** view reads effective engine state: configured provider/backend,
dimensions, cache counts and supported tuning values. Model identity, endpoints,
credentials and filesystem paths are hidden. Ordinary authenticated viewers can
inspect this inventory but cannot apply changes.

For supported administration, the operator supplies a dedicated admin backend
credential as `PALIMPSEST_UI_ADMIN_TOKEN` in the viewer's private launch
environment, then explicitly enables a separate code file:

```bash
palimpsest-ui --backend http://127.0.0.1:15400 --port 17840 \
  --admin-code-file /absolute/private/viewer-admin-code
```

Keep `PALIMPSEST_TOKEN` as the ordinary viewer backend credential. Both tokens
stay on the host. After normal viewer login, unlock administration with the
separate local admin code. The admin file must be new, private and distinct from
the normal viewer code. The privileged backend independently enforces admin
permissions; a browser flag does not grant them.

Supported updates are the live remote-GPU embedding provider's timeout and
recovery timeout. Changes use an expected settings version, append an audit event
and read back effective values; stale versions require a reload. They are
process-local and restart restores operator configuration. An unavailable
provider or read-only store cannot accept tuning. Model, endpoint, credentials,
batch size, backend selection and freshness policy are not editable here.
Repository directory preview is a separate admin action described under
[project evidence](#preview-an-operator-allowed-repository); it does not register
or index a repository. Candidate approval, correction and retention purge are
not dashboard actions.

### Git revision observations in alias previews

For an allowed alias pointing to an exact Git root with a committed HEAD,
`POST /api/project-preview` with `{"project":"demo"}` also returns `revision`,
`revision_binding: "head-only"` and `dirty_worktree_bound: false`. This is the
same separately authenticated administrator/CSRF-protected preview used by the
Projects screen; credentials and server paths remain server-side. The additional
revision fields are displayed in the confirmation dialog and available in the API response. Plain directories, unborn repositories and nested
folders retain the existing directory-only response without revision fields.

Git metadata collection uses a fixed read-only command, isolated Git environment,
one one-second deadline and a 128-byte output cap; timed-out/oversized children
are killed and reaped. Existing startup directory-identity checks run before and
after the observation. These are point-in-time checks, not an atomic filesystem
snapshot or permission for a later write. HEAD does **not** attest uncommitted
files, source readability, package origin, installation or runtime behavior.
Preview does not register, index, ingest or approve anything. A separate explicit
metadata-registration API and explicit Projects confirmation control are described below.
Isolated authenticated browser verification is not production deployment.

```bash
PYTHONPATH=. python -m unittest tests.test_local_ui_registration_preview -v
```

## TLS peer refusal boundary

TLS handshakes run in individual request threads, not in the accept loop. A peer
that closes before its handshake, sends plaintext to HTTPS, resets the connection
or exceeds the existing 25-second socket timeout is refused before HTTP handling.
The request-thread cleanup closes its socket without an application traceback;
no browser session, login-code rotation or backend dispatch occurs for that peer.
TLS minimum version, timeout, origin checks, login rate limits and cookie policy
are unchanged. Unexpected internal handshake errors and errors after the handshake
still reach the server error handler; this is not blanket traceback suppression.

This is a narrow source-level lifecycle fix, not connection/thread admission,
a load/DoS guarantee, production deployment or evidence that all errors are quiet.
The real-socket regression command is:

```bash
PYTHONPATH=. python -m unittest tests.test_local_ui_tls_refusal tests.test_local_ui -v
```

## Service operation

Use a dedicated existing host account, private environment file or secret
manager and a systemd service executing the pinned checkout/package. The service
needs its code file directory writable; private certificates and provider
credentials must remain readable only by its account. Set `Restart=on-failure`,
`UMask=0077`, `NoNewPrivileges=yes`, and reasonable memory/thread limits. Enabling
a service is not a successful reboot-persistence test: verify login, positive
and negative search after installation and check separately after an authorized
reboot. Do not restart the engine merely to install this viewer.

No automatic truth correction, conflict resolution, approval, forget, retention
purge or memory mutation controls are provided. Those require their own explicit
engine workflows and authorization.

<div class="pm-next" markdown>
[← Task guides](guides.md) [Understand search results →](retrieval.md) [Secure the service](security.md)
</div>

## Dashboard sections

The React viewer includes these sections:

- **Overview:** actual scoped active counts, SVG creation-month and
  category/provenance distributions, candidate and maintenance totals.
  Charts count current scoped active survivors, not historical database growth.
  Each chart has a keyboard-expandable exact-count table alternative.
- **All memories:** paginated active scoped inventory, text/category/provenance
  filters, and a keyboard-accessible record inspector. No search query is needed.
- **Search:** context-eligible retrieval, separate from inventory inspection.
- **Brain map:** the default progressive 3D inventory atlas with query highlighting,
  recorded activity, an accessible selector and separate 2D/query evidence views.
  See the [atlas workflow and admission limits](brain-map.md#entire-collection-3d).
- **Projects:** server-configured aliases for bounded indexed counts, graph
  coverage and hash-checked file citations; task source context and resolved test suggestions, with explicit partial/stale labels.
- **Lifecycle:** scoped aggregates including historical records, provenance,
  freshness labels, conflict state and explicit evidence events.
- **System:** SQLite authority, configured retrieval backend, vector availability,
  version/commit, database identity, count universes and inspection limits.

The `health.active_facts` count is database-wide, while the inventory is scoped
to the server credential. These numbers can legitimately differ. Inventory is
not a guarantee that every displayed claim is eligible for model context or true.
Deleted/historical contents, canaries, other scopes, raw sources and credentials
are not exposed. Aggregates with historical rows are labelled separately.

Inventory uses a bounded 4 MiB / 10,000-record read, cached for ten seconds and
then filtered/paginated locally in the authenticated viewer backend. An explicit
collection refresh bypasses that cache before paging, so a superseded or revoked
record is not carried into the refreshed map. Exceeding the inventory bound fails
explicitly; it never presents a truncated list as complete.
Separate engine reads are sampled, not an atomic cross-operation snapshot.
Reloading refreshes from the engine; no made-up trend history is displayed.

Creation months use the actual stored `created_at` field, normalized to UTC;
timezone-free dates are treated as UTC. Missing/invalid dates have an explicit
`unknown` bucket. Unobserved months are omitted, not interpolated or filled with
invented zeroes. Category and provenance use `category` and `provenance_status`
from the same complete active inventory snapshot, including unknown labels.
Each distribution totals that snapshot's active count, not database-wide health
counts or historical lifecycle counts. These are current survivors grouped by
their creation date, not past database size, ingestion rate, or proof of truth.
Charts adapt to mobile, have keyboard-scrollable regions for large distributions,
and introduce no animation; existing view transitions respect reduced motion.

The bounded insights handoff bundle is committed in `ui/dist/`; see
`ui/README.md` for isolated build/test commands. Installing it into the packaged
adapter assets is a separate integration step, not performed by this slice.
The normal insights session is read-only. Separately configured administration
can adjust supported process-local tuning; it does not approve memory or index
repositories.

Frontend source and reproducible build/test commands are in `ui/README.md`.
The production UI serves bundled local assets; building it requires Node, but
running it does not. Transitions respect `prefers-reduced-motion`.

## Read-only project evidence

First explicitly index a trusted server-accessible repository using the existing
CLI or authenticated engine operation, in the same namespace/workspace as the
viewer credential. Indexing is an operator write; this dashboard does not perform it.
Start the viewer with an explicit allowlist (up to 50 unique aliases):

```bash
palimpsest-ui --backend http://127.0.0.1:15400 --port 17840 \
  --repository app=/srv/projects/app --repository library=/srv/projects/library
```

Sign in from a fresh browser, choose **Projects**, select an alias, then
**Inspect project**. The fixed proxy calls `code_project_overview` with at most
10 sampled files and a 6,000-byte serialized-object budget. The backend still
requires that this repository was explicitly indexed in the credential scope;
a configured alias is not authorization. Browsers cannot provide paths, scope,
operation names, refresh requests, file contents or alternative budgets.

The view shows indexed revision/current HEAD, file/symbol/module counts,
languages, resolved/unresolved structural edge counts, and file/line/hash
citations. Counts describe the index, not present truth or inferred architecture.
Only sampled citations are hash-checked. Modified or missing sampled files are
withheld and the view is labeled partial; HEAD equality is not exhaustive
worktree freshness proof. No implicit refresh, repository registration, source
execution, project-memory proposal or approval is performed. Use the reviewed
memory workflow separately; invalidated source links do not automatically erase
approved memories.

This is a read-only inspection slice, not a complete project-authoring dashboard:
arbitrary graph traversal and reviewed-memory controls remain separate acceptance
work. Explicit repository metadata confirmation is described above. Isolated browser acceptance is not
installation in the hosted Hermes UI or production activation.

### Find task source context

In **Projects**, select the configured alias, enter a function name or a bounded
code task in **Project task**, and choose **Find project context**. The authenticated
`/api/project-context` proxy calls the existing `code_task_context` operation with
fixed compact detail, at most five results and a 6,000-byte serialized context
object budget (not a cap on the HTTP envelope). Only the alias and a nonempty task
of at most 200 characters are accepted; paths, scope, operation and budgets cannot
be supplied by the browser. Tasks are queries, never executed shell commands.

The view renders literal source snippets with file/line/revision/SHA-256 citations,
plus resolved structural test references. Suggested tests have **not** been run.
Candidate-local freshness is not exhaustive: changed files are withheld without
refreshing the index, and an unrelated query returns an explicit no-evidence state.
Authenticated task-context reads do not honor legacy automatic-refresh settings;
operators must use the separately authorized `code_refresh` operation. This also
applies to authenticated HTTP/MCP clients. Legacy unauthenticated in-process callers
retain their existing opt-in auto-refresh policy. Read requests can still append
normal audit metadata; this is not a byte-preserving database inspection mode.

This source slice passed an isolated real-browser/HTTP fixture, not production
activation or a model task-benefit comparison. Review/approval and arbitrary graph
navigation remain unimplemented in the dashboard. See `ui/README.md` for the
executable fixture and prespecified loopback measurements.

### Preview an operator-allowed repository

An operator may configure an alias with `--repository NAME=/absolute/path` before
indexing. In **Settings**, unlock the separately provisioned local admin capability
(the existing `--admin-code-file` and server-side `PALIMPSEST_UI_ADMIN_TOKEN` setup);
then return to **Projects**, select the alias and choose **Preview allowed repository**.
An ordinary read-only browser session cannot preview. Never enter the engine token
in the browser. The fixed `POST /api/project-preview` accepts only `{"project":"NAME"}`
with the existing authenticated cookie, same-origin and `X-Palimpsest-UI: 1` controls.

The result shows the alias, point-in-time directory readability, and namespace and
workspace read from the configured **admin** backend credential's authenticated
health response. No path or scope can be supplied by the browser. This does not
prove the viewer read credential has the same scope; operators must deliberately
align credentials before indexing or inspecting a project. No directory contents,
source files are read. An available Git-root HEAD is observed with bounded Git
output and deadline; this is not dirty-worktree freshness. No repository registration, indexing,
source execution or memory approval takes place; the two `*_performed` flags report
this request's behavior, **not** whether a repository was previously registered.

Every absolute path component is opened through no-follow directory descriptors.
Device/inode identities must match the viewer's startup observation both before
and after the bounded backend health call. Symlinks, directory replacements,
unreadable targets and missing startup identities refuse with a fixed error and
no path/provider detail. All descriptors close. A target unavailable at startup
stays unavailable until an explicit operator restart/reconfiguration. This is a
point-in-time preview, not a lock, exhaustive Git validity check, source-readability guarantee
or authority for a future write. A later registration operation must independently
revalidate identity, permissions, scope, CSRF, audit and replay semantics.

Explicit metadata registration is available through the separate authenticated API
below and the explicit Projects confirmation control described above. #266 source
closure remains gated on all applicable exact-head acceptance checks.
The preview has isolated real HTTP/viewer/Chromium acceptance and a reviewable
`ui/reviews/repository-preview/` desktop/mobile fixture; it is not yet a production
release or human visual approval. Run the focused gate with Python 3.14:

```bash
PYTHONPATH=. python -m unittest tests.test_local_ui_registration_preview tests.test_local_ui_projects tests.test_local_ui_context tests.test_admin_settings tests.test_admin_settings_adversarial tests.test_local_ui
cd ui && npm test
```

### Recovering a stopped overview renderer

If the frame-budget fallback stops graphics, the complete authorized overview
remains in the text alternative. **Use graph table** opens and focuses that
alternative. **Refresh overview** performs a new authenticated read and explicitly
restarts graphics after successful admission, even when the stored graph is
unchanged. It clears old query highlighting and recorded search receipts while
retaining the typed query; a refresh is not a new retrieval event. Unchanged
background snapshot polls do not silently restart a failed renderer. The existing
layout/frame deadlines, scope and authentication checks remain in force.

This behavior is covered through a disposable authenticated Service/HTTP/viewer
and Chromium, including unchanged graph/geometry, table keyboard access,
inspection, desktop/mobile and session revocation. The frame-failure input uses
synthetic animation-frame timestamps, not a production load or latency study.

## Explicit metadata registration API

After authenticating both the ordinary viewer session and its separate operator
admin capability, preview an operator-configured alias and explicitly confirm
its returned Git HEAD. The endpoint accepts **only** these four fields:

```http
POST /api/project-register
Content-Type: application/json
X-Palimpsest-UI: 1

{"project":"demo","expected_revision":"<exact revision from project-preview>","confirmed":true,"request_id":"<new stable 16-128 ASCII alphanumeric-or-hyphen ID>"}
```

Use the authenticated same-origin session cookie; never put the engine bearer
in browser code. The JSON above illustrates the fields, not literal valid hash
or request-ID values. An executable isolated real-HTTP example and negative
controls are in:

```bash
PYTHONPATH=. python -m unittest tests.test_repository_registration_http tests.test_repository_registration_core -v
```

The server resolves `project` against its startup allowlist, rechecks no-follow
directory identities, and sends the fixed server path to the admin-authenticated
engine `code_repository_register` operation. Anonymous, ordinary read-only,
CSRF-invalid and arbitrary browser paths cannot register. The engine checks
admin role, server workspace, literal root directory and an isolated bounded
Git HEAD observation before committing. Git output is capped at 128 bytes with
a one-second observation deadline; this is not a whole-HTTP latency guarantee.

The response contains a registration ID, alias, revision, creation time,
`state=registered_not_indexed`, `revision_binding=head-only`,
`dirty_worktree_bound=false`, and `indexing_performed=false`. No repository path
or source text is returned. Registration creates neither code-index rows nor
memory facts, and does not refresh, ingest, approve or execute repository code.
The binding is an actor/scoped historical path-hash and HEAD observation, **not**
an immutable inode reservation, dirty-content snapshot, source-readability proof
or future ingestion authority. Directory/HEAD checks are point-in-time, not an
atomic filesystem lock.

A required request ID binds the effective payload to server namespace/workspace
and actor. Identical replay returns the original historical result without
another audit or Git observation; it does not renew current HEAD authority.
Changed payload or another actor under the same key conflicts. A different key
may reconfirm the same metadata row and creates its own confirmation audit.
Alias collisions with a different path are refused within the same actor/scope.

The versioned registration tables/checkpoints are created lazily **only inside
the first successful explicit registration transaction**. Routine Store/Service
startup does not create them, migrate production data or require their presence
for other operations. Registration itself refuses partial, unknown or tampered
registration schema before observation or writes. Checkpoints bind the core
database identity; registration/checkpoint UPDATE, DELETE and SQLite REPLACE
are fenced. Metadata, checkpoint creation, original receipt and one success
audit commit or roll back together, including caller-owned rollback. The
recovery dependency is the authoritative SQLite database; no new key sidecar is
introduced. Isolated backup/restore verifies integrity, database identity and
original receipt replay; this is not authorization to migrate a production DB.

An uncertain backend outcome is not retried and does not claim no registration
occurred. A late session/path change can suppress a response after a commit;
inspect the scoped audit before any deliberate retry. Original confirmed
request-ID replay is historical readback, not a general automatic-retry policy.

This slice deliberately exposes Service/HTTP and the viewer proxy, **not** a new
MCP/Hermes tool or CLI command. Existing MCP discovery is unchanged. The Projects
confirmation control has isolated authenticated browser coverage; neither that
coverage nor the API alone certifies deployment. The synthetic
loopback contract measurements in

The review panel reads current capture consent separately from the historical source explanation. A consent change does not rewrite that explanation; approval checks the current policy again. Workflow receipts clear on sign-out or authentication refusal, and late responses from an earlier session cannot populate the new session’s ledger.
