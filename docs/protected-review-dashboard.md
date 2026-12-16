# Standalone protected review dashboard

This source-checkout dashboard is opt-in and loopback-only. It is not mounted in the
Hermes/native or local UI, not a package entry point, and not deployment approval.
It targets the protected SQLite authority accepted at
`55f658e6f3b677980f8302cda2bc050062874a5b`. It adds no approval or general write
operation to the agent. It uses the real protected `candidate_review_preview`,
`candidate_review_approve`, and `candidate_reject` operations. The separate
readback projects the original reviewer's immutable authority event in a single,
live-authorized read snapshot; it never repeats a decision to recover a receipt.

## Security boundary

Use only an independently administered reviewer domain. The operator must run the
service under a dedicated unprivileged reviewer service UID, list **every** agent
UID in the trusted launch configuration, exclude agents with root or equivalent
capabilities, and keep the authority directory, review credentials and TLS key
private to that UID. Do not start it in an agent environment, even temporarily.
The launcher refuses root, a declared shared UID, or a symlink/untrusted writable
directory ancestor before it reads credentials.
The test harness uses two numeric UIDs and private mount, network and PID namespaces.

Use a fresh reviewer browser profile under an independently trusted OS/device or
VM, with no shared automation, session bus, debug endpoint, or credential store.
Trust the review certificate through the reviewer-only trust store. Do not use
shared localhost, a public tunnel, an agent-controlled reverse proxy, or a port
number as an isolation boundary: browser cookies are host-scoped, not port-scoped.
No live browser/IdP or reviewer-device configuration was qualified by the tests.

One listener maps a single trusted project and authority label to the authority's
exact namespace/workspace. Projects must have distinct authority grant scopes;
renaming the dashboard label does not create a new project. Sign-in uses
high-entropy one-time operator-issued codes, not MCP tokens or client-supplied
roles. Codes last five minutes in memory; browser sessions last 15 minutes.
Only the public page and static assets load signed out. API reads use same-origin
Fetch Metadata and session-bound CSRF; decisions also require exact HTTPS Origin
and a distinct request key. Do not move sign-in codes through an agent, logs,
URLs, browser automation outside the trusted domain, or shared chat. Protected
operator access is a prerequisite, not replaced by a login form.

## Local invocation

From the accepted source checkout, as the dedicated reviewer system user, use a
trusted launch configuration:

```sh
python -m adapters.protected_review_dashboard \
  --agent-uid <actual-agent-uid> --private-dir <private-reviewer-directory> \
  --port <loopback-port> --namespace <namespace> --workspace <workspace> \
  --project <operator-bound-project> --authority-id <operator-bound-authority>
```

The directory must already hold a provisioned protected SQLite `authority.sqlite3`,
`tls.crt`, `tls.key`, and `reviewer-credentials.json` (JSON array of dedicated
protected reviewer authority tokens). The CLI refuses unsafe ownership/modes or
an existing `review-signin-codes.json`; supervise the lifecycle and retire expired
code files under the same dedicated custody. Input paths are not HTTP routes.
On launch only the loopback review URL is printed. The codes file is restricted to
the reviewer user; a trusted operator hands each code directly to its intended
reviewer. Production identity-provider enrollment and packaging are not included.

## Decision and readback

Preview an explicit proposal ID. Compare the exact text and source, verified
proposer and scope, revision and authority expiry. The escaped view makes hidden
Unicode controls and line endings visible. Approve or reject that one shown
revision. If it changes, refresh it deliberately, compare the new version and
make another explicit decision. A revoked grant or expired preview cannot be
used. On a lost response the dashboard reads the receipt and never re-POSTs the
decision. A missing receipt is not proof that nothing committed. Use the Receipt
button for a later authorized read, including after signing back in.

This is an adapter to the accepted authority, not a new implementation of the
proposed `palimpsest-trusted-capture-review/v1` protocol from `50e5cf8`. In
particular, the accepted authority defines revision digests, timestamps, a
300-second preview, and optional proposal expiry. The browser token is an opaque
session-local pointer to the authority envelope; no client revision or reviewer
identity is accepted. Same-session exact request replay reads the immutable
receipt, and after a service restart readback requires a new sign-in. No timing
side-channel, production deployment or cross-backend qualification is claimed.

## Verification

```sh
python -m unittest tests.test_protected_review_dashboard_authority \
  tests.test_protected_review_dashboard_http -v
PALIMPSEST_REVIEW_CHROME=/usr/bin/google-chrome-stable \
  python -m unittest tests.test_protected_review_dashboard_browser -v
PALIMPSEST_REVIEW_PY_ROOT=<relocatable-python-root> \
PALIMPSEST_REVIEW_PLAYWRIGHT_PATH=<matching-playwright-site-packages> \
  sh tests/run_protected_review_dashboard_isolated.sh
```

The browser suite requires Python Playwright. It uses a disposable self-signed
certificate and an isolated headless Chrome profile. The Linux UID fixture
requires non-interactive sudo, `unshare`, `setpriv`, `mount`, `chroot`, `ip`,
OpenSSL and Chrome installed under `/opt/google/chrome`; test UIDs do not need
accounts. It creates its database, keys, code and browser profile in a private
tmpfs and checks process and fixture teardown. Set `PALIMPSEST_REVIEW_EVIDENCE`
to an existing path to collect synthetic browser screenshots.
