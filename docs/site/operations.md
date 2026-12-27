# Run and maintain

<div class="pm-lead">Operate the authority you already have: identify its backend and scope, verify a real read, then make only the change your evidence supports.</div>

New local install? Use [Route A](getting-started.md#route-a-new-local-engine). Existing service? [Attach a client](getting-started.md#route-b-attach-hermes-to-an-existing-service) rather than creating a second store. For a failure, use the [diagnosis table](#diagnose-before-changing-state); for a planned change, follow the sequence below.

## Install → secure → verify → recover

| Stage | Guide | Required check |
| --- | --- | --- |
| Run the engine | [Deployment](deployment.md) | Expected commit, database identity, health and actual client recall |
| Update an installation | [Choose an update path](updating.md) | Installed artifact and running service verified separately |
| Expose a viewer | [Local UI](local-ui.md) | Login, scoped results, negative control and unauthenticated refusal |
| Establish access boundaries | [Security and privacy](security.md) | Credential-bound scope and no bypass through proxy headers |
| Protect the data | [Backup and recovery](recovery.md) | Identity-bound restore and target admission on an isolated copy |
| Compare offline evidence | [Snapshot verification](snapshot-verification.md) | Bounded comparison without treating a snapshot as current authority |

## Set up the right process

For a new disposable installation use [Route A](getting-started.md#route-a-new-local-engine); for an existing service, attach the client rather than initializing another database. Record the pinned code revision, database path or concrete authority index, process owner, configured namespace/workspace, credential role, listener and transport. JSON HTTP, MCP HTTP and the browser are separate endpoints. The SQLite workspace viewer takes a JSON HTTP backend; the separate OpenSearch authority bridge calls its fixed loopback MCP endpoint. Use the [transport support map](api.md#transport-and-support-map) before pointing a client at either.

Bind to loopback by default and use the deployment's approved authenticated relay/TLS boundary. Keep credentials in supported secret inputs, not process arguments or checked-in configuration. Changing a bootstrap token does not rotate credentials already stored in an existing registry. Provision and revoke through the documented credential operations with operator authorization. Optional SQLite browser elevation can tune two live timeouts; neither viewer can switch authority or administer an OpenSearch index.

## Check health and actual recall

On the JSON HTTP service host, with the intended credential already supplied:

```bash
python - <<'PY'
import json, os, urllib.request, urllib.error
base = "http://127.0.0.1:15400"
headers = {"Authorization": "Bearer " + os.environ["PALIMPSEST_TOKEN"],
           "Content-Type": "application/json"}
for path, body in [("/v1/health", None), ("/v1/dispatch", {
        "operation": "search", "args": {"query": "Quillbark", "limit": 5}})]:
    request = urllib.request.Request(base + path, headers=headers,
        data=None if body is None else json.dumps(body).encode())
    with urllib.request.urlopen(request, timeout=15) as response:
        print(json.load(response))
try:
    with urllib.request.urlopen(base + "/v1/health", timeout=15):
        raise RuntimeError("Unauthenticated health unexpectedly accepted")
except urllib.error.HTTPError as error:
    status = error.code
    error.close()
    assert status == 401, status
    print("Unauthenticated health: 401")
PY
```

The probe keeps credentials out of process arguments and checks unauthenticated refusal with 401. The positive query requires a reviewed fixture in that credential's scope; the standalone lab's database is not automatically the service's database. Also query an unrelated synthetic phrase and check that it returns no results. Compare version/commit (when stamped), database identity and integrity with independently recorded expectations. Health is not proof of useful recall, remote index readiness, reboot persistence or recoverability. Check MCP initialization and the actual Hermes session separately via [Route B](getting-started.md#route-b-attach-hermes-to-an-existing-service).

For OpenSearch authority, use the [authenticated MCP probe](opensearch-memory-authority.md#verify-handshake-health-crud-and-readback), not the JSON example. `memory_health` checks mapping and configured scope, not embedding availability, application release identity, recovery or client prompt delivery. Verify read access and write refusal with the read bearer. Test vector-on-write and readback only in a disposable authorized index.

## Diagnose before changing state

| Observation | Safe next check | Do not |
| --- | --- | --- |
| Connection refused | Listener/process, loopback host, port and relay ownership | Start a second engine on an assumed default database |
| 401 or 403 | Credential registry, active profile and server-bound scope | Borrow another profile token or spoof scope headers |
| Healthy but empty search | Exact database identity, scoped inventory, provenance and eligibility diagnostics | Lower thresholds or mark all facts confirmed |
| Viewer 503 | Authenticated backend health and bounded inventory limits | Treat provider failure as a successful empty inventory |
| Write timeout/invalid response | Stable request ID, receipt and lineage for the original request | Replay with a new ID merely because the response was lost |
| Schema admission refused | Preserve artifacts; test the approved migration on an isolated restore | Delete checkpoints, replace keys or initialize over the only copy |
| Optional backend unavailable | Explicit backend diagnostics and projection identity | Assume SQLite evidence was lost or certify remote deletion |

Local diagnosis uses an explicitly selected database and scope:

```bash
palimpsest-cli --db "$DEMO_DB" health
palimpsest-cli --db "$DEMO_DB" lifecycle-integrity
palimpsest-cli --db "$DEMO_DB" retrieval-diagnostics --query Quillbark --trusted-local-diagnostics
```

These are local filesystem-authority commands, not a remote authorization boundary. The explicit `--trusted-local-diagnostics` flag grants local diagnostic authority; without it the diagnostic call refuses. Use it only on a database you are authorized to inspect. Use the [missing-recall checklist](retrieval.md#diagnosing-missing-recall) and [credential guide](hermes-credentials.md) to separate evidence exclusion from transport failure. Diagnostics are bounded; absence from a sample is not proof of absence from storage.

## Diagnostics and telemetry

| Signal | What it counts or verifies | Where it exists and what it cannot tell you |
| --- | --- | --- |
| SQLite `health` and viewer inventory | `health` includes database-wide active facts, episodes, entities, low-trust rows, planted canaries and cross-workspace canary retrieval log matches; audit and pending prospective-work counts are workspace-scoped. `list_facts`/viewer inventory are a different population: authorized active records, not eligible recall. | `palimpsest/store.py`, `palimpsest/service.py`, `adapters/local_ui_inventory.py`. Neither the legacy backup metadata counters nor a viewer cache prove restore readiness or live traffic. |
| SQLite lifecycle / completeness | `lifecycle_summary` and `maintenance_report` count rows and lifecycle categories in the configured namespace/workspace, not first-class authorization-filtered recall. `lifecycle_integrity` reports local, principal-visible memory-anchored findings and cleanup backlog; it does not query remote vector stores. | `palimpsest/store.py`; inspect the scope and coverage before exporting. A bounded `opensearch-drift-audit` samples SQLite-backed OpenSearch materialization evidence, not the separate authority index or a deletion certificate (`palimpsest/opensearch_drift.py`, `palimpsest/cli.py`). |
| SQLite retrieval diagnostics / research health | Diagnostics explain bounded eligibility/exclusions for a query (remote diagnostic permission, or explicit trusted-local access); `research_health` is a bounded core read probe plus last observed optional-component state (`unknown`, `disabled`, `available`, `unavailable`). | `palimpsest/filter_diagnostics.py`, `palimpsest/service.py`, `palimpsest/research.py`. Neither is an external probe of every configured destination. |
| SQLite native trace | Selected operation, local elapsed time, outcome, result/evidence count when present, sanitized error type and limited argument shape (such as query length). | `palimpsest/tracing.py`: bounded in-process samples; optional JSONL via `PALIMPSEST_TRACE_PATH`, disabled by `PALIMPSEST_TRACE_ENABLED=0`. `trace_status` reports sink, operations and dropped writes, not the full snapshot. No external exporter; protect and rotate any local trace file. |
| SQLite scope aggregate metrics | Outermost observed retrieval outcomes; stale suppressions deduplicated per row/reason within a retrieval; new commits versus failed attempts for `remember`, `correct`, `forget`, `retention_execute` (replays are not new successes). Internal lifecycle counters distinguish attempts/replays from known Service-owned commits. | `palimpsest/observability.py`, `palimpsest/research.py`, `palimpsest/service.py`: in memory per collector. `ResearchLayer.observability_snapshot` requires authenticated scope-admin composition or explicit trusted-local access; not a registry operation, MCP export or `/metrics` endpoint. No durable totals, blanket coverage of direct Store writes, or record census. |
| SQLite activity | Response-local lifecycle observations (opt-in header) and bounded collection/graph subscription observations. These distinguish observed responses, mutation signals and gaps, not all requests or all durable commits. | `palimpsest/lifecycle_activity.py`, `palimpsest/graph_activity.py`, `palimpsest/collection_stream.py`, `adapters/global_http.py`. See [graph activity](graph-activity.md) for flags and coverage; early admissions/refusals and other processes are not a complete event stream. |
| OpenSearch `memory_usage` | Calls, ok/empty/errors and rounded mean ms for `prefetch`, `search`, `browse`, `inspect`, `remember`, `correct`, `forget`. `empty` is search/prefetch only. Counts start after role checks; excludes health, usage itself, rejected arguments/auth/admission before execution. | `palimpsest/authority_usage.py`, `adapters/opensearch_authority_mcp.py`: per app/process, reset on restart. Five-minute buckets approximate last hour/24 hours; `since_start` is a process total. No per-user totals, percentiles, persistent exporter or proof of unique writes; a successful creation replay can count as a call. |
| OpenSearch write audit | `started`, `confirmed` (with record ID/revision), `not_confirmed` log events for authorized write attempts entering execution. | `adapters/opensearch_authority_mcp.py` logger `palimpsest.authority.audit`; label identifies configured credential, not a person. No SQLite audit chain, lifecycle aggregates, native SQLite trace or receipt-based retention in this mode. The [authority viewer](api.md#transport-and-support-map) does not expose `memory_usage` as a dashboard counter. |

## Export a content-free local incident bundle

On a host where you already have authorized local administrative filesystem access, explicitly consent to export aggregate diagnostics from an **existing** local database:

```bash
python -m palimpsest.cli --db "$DEMO_DB" operator-bundle --trusted-local-admin-consent > incident.json
```

`operator-diagnostics-v1` includes interpreter/SQLite versions, a validated installed-distribution version when present, six database-global aggregate counters, and a SHA-256 fingerprint of **only** the exported `read_only`, `initialize` and allowlisted journal-mode configuration. It never hashes raw configuration, credentials or private paths. An unpackaged source checkout reports `installed_distribution: null` and `distribution_status: not_installed`; an installed version is not source, running-service or release identity. The counters are `active_facts`, `episodes`, `entities`, `low_trust_facts`, `canaries_planted` and `canary_leaks`. These are existing Store health observations, not a transactional census or scoped recall result.

Consent is required before database access in both the command and its helper. This is a **trusted-local filesystem authority** assertion, not authenticated remote administrator identity. Global `--namespace`/`--workspace` arguments do not narrow these database-global counters. Do not grant another user filesystem access to obtain a bundle. There is deliberately no HTTP/MCP operation or browser export.

The command opens SQLite read-only with initialization disabled: no creation, migration, provider initialization, network probes, memory export or diagnostic audit writes. Memory text, query text, record IDs, database identity, source references, scope names, credentials, environment, endpoints, paths and arbitrary exception messages are excluded. Counts can still be sensitive; protect and review `incident.json` before sharing it. The fingerprint is a reproducibility aid, not authenticity, deployment compatibility or recovery evidence.

Exit **0** means the selected local evidence was collected and validated, not that the application or live adapters are healthy. `live_adapters_verified` is always false. Exit **2** with JSON `status: partial` retains available runtime evidence and fixed codes (`store_unavailable`, `store_invalid`, `package_version_unavailable`), never substitutes zero counts for an unavailable source, and never retries. Unavailable/invalid Store evidence has `store: null` and `configuration: null`. Missing consent is an argument refusal with no bundle. The artifact has fixed keys, bounded integer counters and bounded codes; collection uses existing schema-admitted Store health and does not promise constant work or latency on large databases. No automatic repair, deployment, ingestion or promotion follows an export.

## Rehearse backup and recovery

Use `python -m palimpsest.recovery_drill`, not the disabled CLI `backup`/`restore` compatibility commands. With an absolute source path and independently trusted database identity, choose new protected destinations:

```bash
python -m palimpsest.recovery_drill backup "$DEMO_DB" "$DEMO_DIR/backup.sqlite3" \
  --evidence "$DEMO_DIR/backup-evidence.json" --expected-database-id "$EXPECTED_DATABASE_ID"
python -m palimpsest.recovery_drill restore-drill "$DEMO_DIR/backup.sqlite3" "$DEMO_DIR/restore.sqlite3" \
  --evidence "$DEMO_DIR/backup-evidence.json" --expected-database-id "$EXPECTED_DATABASE_ID"
```

Set `EXPECTED_DATABASE_ID` from independently trusted inventory, not a guessed identifier or a freshly generated replacement. The recovery unit includes required capture/attribution keys and identity-bound evidence. Protect the entire unit; do not upload it as documentation evidence. Verify target Store/Service admission and scoped positive/negative recall on the isolated restore. Keep live writers and cutover ownership explicit, and reconcile post-backup corrections/forgetting before any authorized promotion. See [complete recovery requirements](recovery.md). A SQLite integrity pass alone is not a recovery drill.

## Before an upgrade

Pin the exact target and preserve the working image and configuration. Rehearse
against an isolated restore, establish writer ownership before cutover, and
reconcile any writes accepted since the backup before rollback.

| Mode | Restore test | Post-cutover check |
| --- | --- | --- |
| SQLite authority | Restore the database, required key sidecars, and identity-bound evidence; verify schema admission and scope. | Verify the configured JSON HTTP or MCP transport and the real client separately. |
| OpenSearch authority | Restore the authoritative index via operator-managed snapshots; verify identity, mapping, scope, model and vector dimension. The index is the system of record, not a projection. | Test the loopback MCP service with the intended read/write roles; verify positive recall, abstention, and revision-guarded writes on disposable data. |

See the [complete upgrade procedure](deployment.md#upgrade-procedure). An active or enabled service is **not** a successful reboot test. An unknown mutation outcome is **not** permission to replay it blindly.

!!! warning "A projection is not an authority"
    Do not switch backends, backfill production vectors, purge retention data or certify deletion merely because a health/readiness probe passed. [Backend reference](backends.md) documents those separate gates.

## Bounded JSON HTTP admission

Use this comparison when sizing a single listener. Worker limits are not a
database workload budget or reserved capacity for a tenant.

| Boundary | SQLite JSON HTTP | SQLite MCP HTTP | OpenSearch authority MCP |
| --- | --- | --- | --- |
| Shared admission | `--max-workers` (32 handlers) | `--max-requests` (32 ASGI requests) | Same MCP request cap, plus loopback check |
| Canonical dispatch | `--max-read-workers` / `--max-write-workers` (16/4, no wait) | Shared 32 synchronous workers, read/write 16/4, opt-in waiters | Separate AnyIO limiter keyed to `--max-requests`; no SQLite lane/queue contract |
| Encoded POST body | `--max-body-bytes` (1 MiB), fixed-length framing; stricter route caps | `--max-body-bytes` (1 MiB), cumulative ASGI chunks | Same MCP byte policy |
| Body-read allowance | `--body-timeout` (10 s) | `--body-timeout` (10 s) | Same MCP allowance |
| CLI shutdown | [Signal drain on by default](global-http-shutdown.md) | [Opt-in supervised drain](mcp-http-shutdown.md) | No supervised drain |

Source: `adapters/global_http.py`, `adapters/http_admission.py`,
`adapters/palimpsest_mcp_http.py`, `adapters/mcp_http_admission.py`,
`adapters/mcp_execution.py`, `adapters/opensearch_authority_mcp.py`.

The `adapters.global_http` listener admits at most **32 simultaneous handler slots**
by default. Operators can set `--max-workers 1` through `--max-workers 256`, or pass
`max_workers=...` to `serve`. Invalid limits refuse before database creation.
For example, using a disposable local database and a server-side `PALIMPSEST_TOKEN`:

```bash
python -m adapters.global_http --db "$DEMO_DB" --host 127.0.0.1 --port 15400 --max-workers 16
```

There is **no application waiting queue**, and admission happens before constructing
an HTTP handler, authenticating a caller, reading a body or dispatching an operation.
Overflow gets a fixed, content-free HTTP 503 `overloaded` / `request not admitted`
response and a closed connection; a nonreading overflow peer gets at most a 100 ms
response-write budget. The kernel listen backlog is separate, not an application
queue. Handler completion, idle-peer disconnect and thread-start failure return
the slot. This bounds simultaneous admitted handlers, **not** SQLite work, total
process threads/memory or the duration of admitted requests. Request body bytes
have a separate bound described below.

A completely received overload response certifies that this attempt was not
dispatched. Read callers may explicitly try later; the server does not retry any
operation. Do not automatically retry writes, and never interpret a missing response,
timeout or connection reset as non-admission: an admitted mutation's outcome can be
unknown and needs readback/idempotency reconciliation. Overload responses expose no
principal, queued content or request details; unauthenticated overflow can receive
the same 503 before ordinary credential checks resume with available capacity.

### Independent authenticated dispatch limits

Within the shared handler ceiling, JSON HTTP now independently bounds active
canonical read dispatches (**16** by default) and mutation dispatches (**4** by
default). Set `--max-read-workers` and `--max-write-workers`, or matching
`serve(..., max_read_workers=..., max_write_workers=...)` keyword arguments; each
accepts an integer from 1 through 256 and refuses invalid values before SQLite
creation. For example:

```bash
python -m adapters.global_http --db "$DEMO_DB" --host 127.0.0.1 --port 15400 \
  --max-workers 32 --max-read-workers 16 --max-write-workers 4
```

GET health and POST canonical dispatch share these limits. Classification uses the
canonical operation registry's `mutating` flag, including aliases—not HTTP method,
caller arguments or a duplicated operation allowlist. Reads may still produce
canonical audit/derived state; a read slot is not a claim of read-only SQLite access.
After authentication, identity/body checks and before Service dispatch, a saturated
lane returns the same fixed content-free 503 with **zero waiting queue**. Ordinary
unauthenticated requests still get 401 when a shared handler slot is available.
An available opposite lane can continue; successful return, contract refusal and
exceptions release the dispatch slot. No refused call is dispatched or retried.
The earlier missing-response/unknown-mutation-outcome warning still applies.

### Global HTTP signal shutdown

`adapters.global_http` handles SIGINT and SIGTERM by fencing new handler
admissions, stopping the listener, and waiting up to five seconds for handlers
already admitted. Set `--shutdown-timeout` from 0 through 300 seconds to change
that request-drain allowance. The signal callback only sets a lock-free flag;
normal main-thread control flow stops the listener and waits. The listener runs
on a separate thread so `BaseServer.shutdown()` never waits on itself. See the
[global HTTP shutdown contract](global-http-shutdown.md) for timeout,
resource and unknown-mutation details. MCP HTTP has a separate opt-in signal
path; see [MCP HTTP signal shutdown](mcp-http-shutdown.md) for its grace period,
worker cleanup and response semantics.

For the single default CLI listener, these nested limits provide a measured
service boundary of at most **32 active handler threads**, including up to 16
read and 4 write dispatches, and at most **32 MiB of encoded request bodies**
buffered across those handlers (1 MiB each). The dispatch lanes do not add worker
threads beyond the handler cap. This is an input/concurrency envelope, not a hard
RSS limit: JSON decoding, response size, SQLite pages, idle sockets, and other
process-owned threads have separate costs.

Concurrent idempotency checks must explicitly configure enough mutation slots for
their entire admitted cohort; six contenders against the default four slots can
correctly receive 503 rather than six replay results. The retry regression admits
all six together before entering the real transaction path and verifies identical
results, one mutation and one request receipt, without changing service defaults
or automatically resubmitting an overloaded write.

These are **dispatch concurrency limits, not dedicated thread pools or reserved
handler capacity**: the shared handler ceiling can still refuse either class;
authentication, body parsing, subscription endpoints, telemetry and response writes
remain outside the per-lane dispatch bound. The dedicated source OAuth secret routes
use the write lane after their own admin/body checks (`adapters/source_auth_transport.py`).
Dispatch slots release before response
serialization, while the shared handler slot lasts until connection handling ends.
These lanes do not add an admitted-operation deadline or a hard aggregate process
RSS ceiling. The listener's handler, dispatch, body and queue bounds compose at
the service boundary; MCP uses separate controls described below. Disposable
authenticated real-socket tests
cover same-lane saturation, opposite-lane progress, alias refusal and recovery;
these are contract controls, not production-load, latency, model-task-benefit,
new release or deployment claims.

### Bounded request bodies and unambiguous framing

JSON HTTP POST routes have a **1,048,576-byte (1 MiB)** default body ceiling.
Set `--max-body-bytes` or `serve(..., max_body_bytes=...)` to an integer from
1 through 16,777,216; invalid limits refuse before SQLite creation. For example:

```bash
python -m adapters.global_http --db "$DEMO_DB" --host 127.0.0.1 --port 15400 \
  --max-body-bytes 262144
```

After authentication and identity-header checks, the listener requires exactly
one positive `Content-Length` consisting of one through eight ASCII decimal
digits (surrounding space/tab allowed). Missing, signed, zero, duplicated,
comma-joined, nondecimal or longer length fields and **any** `Transfer-Encoding`
are refused before a body read. Chunked requests are not supported. The fixed
HTTP 400 response is `invalid_body` / `invalid request body framing`; an incomplete
body detected at EOF gets the same refusal before JSON parsing or dispatch.
Valid declared lengths above the configured ceiling receive a fixed HTTP 413
`body_too_large` / `request body exceeds limit`, before reading the body. Both
subscription routes retain their stricter 16,384-byte ceiling, or the configured
ceiling if lower; their oversize status is now 413, not the prior generic 400.
Source OAuth secret routes have their own initial 16,384-byte length check,
then use the common bounded reader (which still enforces a lower configured limit).
These framing refusals close the connection, expose no request/identity content,
make no Service call, and do not retry. Wrong credentials still receive 401 before
body inspection when handler capacity is available. Valid JSON at the exact
byte boundary remains accepted; normal Service validation and scope gates follow.

The byte ceiling applies to bounded incremental buffered reads and encoded request
bytes, **not** decoded JSON-object size, request headers, kernel/TLS/proxy buffers,
whole-process memory or total bytes sent by a peer. HTTP admission ceilings remain
in force. MCP HTTP has a separate authenticated request, connection, body and
worker boundary described below.

### Total admitted-body read deadline

JSON HTTP POST routes allow **10 seconds** by default to finish an admitted body
read. Configure `--body-timeout` or `serve(..., body_timeout=...)` with finite
numeric seconds from **0.05 through 300**; booleans, nonnumbers, NaN, infinity and
out-of-range values refuse before SQLite creation. For example:

```bash
python -m adapters.global_http --db "$DEMO_DB" --host 127.0.0.1 --port 15400 \
  --max-body-bytes 262144 --body-timeout 5
```

The monotonic deadline starts **after authentication, identity and framing/byte
admission**, immediately before reading body bytes. Each bounded `read1` receives
only the remaining allowance; partial/trickling input cannot renew the total
budget. Already buffered bytes are also checked against that deadline. An idle
or trickling admitted body receives fixed HTTP **408** `body_timeout` /
`request body deadline exceeded`, with no request/identity content, no Service
call and a closed connection. EOF-short bodies still receive 400 `invalid_body`;
oversize framing still receives 413 before reads; wrong credentials still receive
401 before body inspection when handler capacity is available. Both subscription
POST routes use this same body-read deadline and retain their stricter byte caps.
The prior socket timeout is restored on success, timeout and incomplete input.
Connection handling completion releases the shared handler slot, permitting a
subsequent valid authenticated request.

This bounds the **body-reading phase**, not headers, authentication, JSON decoding,
Service dispatch, response writes or the entire request. Timeout refusal delivery
and slot cleanup are subject to OS scheduling and response-write progress; this is
not a global process-memory/thread bound, hard real-time guarantee, graceful drain,
MCP deadline, fairness policy or nonzero queue. A completely received 408 means
this attempt did not reach Service dispatch; **a missing response still leaves a
possible mutation outcome unknown**. Never automatically retry a write on a
socket timeout. Real disposable socket/CLI controls demonstrate idle/trickle
refusal, unchanged valid/auth/framing paths and recovery. Versioned observations
are synthetic contract evidence, not production-load, comparative model-task or
end-to-end relay latency benefit.

## Bounded MCP HTTP request admission

The separate `adapters.palimpsest_mcp_http` listener now admits at most **32
in-flight HTTP requests** per application by default. Configure `--max-requests`
or `create_app(service, max_requests=...)` with an integer from **1 through 256**.
Invalid configuration refuses before application construction; the CLI validates
before creating database directories or opening SQLite. For an already provisioned
disposable database (the MCP listener does not bootstrap credentials):

```bash
python -m adapters.palimpsest_mcp_http --db "$DEMO_DB" --host 127.0.0.1 --port 15300 \
  --max-requests 16
```

One shared **nonwaiting** admission gate covers all HTTP methods, including
initialization, tool listing, tool calls and streaming requests. It runs before
the inner authentication middleware, body consumption, MCP parsing or Service
dispatch. A saturated gate returns fixed, content-free HTTP **503**
`overloaded` / `request not admitted`, regardless of the presented credential;
no body is consumed and no refused request reaches the inner application. With
capacity available, ordinary invalid credentials still receive 401 and forged
scope headers 403. Authentication, per-dispatch live revocation, roles and
server-derived scope remain unchanged. No principal, queue contents, request text
or mutation counters are exposed by overload responses.

The CLI configures Uvicorn with `limit_concurrency=max_requests+2` and caps the
listener's owned HTTP protocol connections at `max_requests+1`. One extra
connection above the app request limit is allowed at the protocol layer;
Uvicorn's counter has another slot because it also observes the ASGI task.
The app gate still admits at most `max_requests` requests. Excess sockets may
close before HTTP parsing; a server-level 503 need not have the app JSON body.
With defaults, one SQLite MCP HTTP process
admits at most 32 requests, owns at most 33 HTTP connections, accumulates at most
32 MiB in encoded POST body buffers across those slots, and runs at most 32
canonical synchronous tool workers total (shared cap, with 16 reads and 4 writes
by default). Body replay makes one additional bounded bytes copy while each
request is parsed; JSON objects and ASGI/parser frame allocations have separate
size overhead. The worker and request counts are nested bounds, not additive.

A slot lasts until the **inner ASGI application returns**, including response
sends and long-lived streams; successful return, propagated exceptions and
cancellation release it in `finally`. A peer disconnect releases capacity only
when the inner application observes it and exits. A disconnect or cancellation
is **not** proof that a dispatched mutation rolled back. Non-HTTP ASGI lifecycle
messages bypass the gate, and separate application instances have separate limits.
This gate does not cancel operations, create an application waiting queue, retry
requests, or add stdio admission. Body-byte and read-duration limits are separate
controls. The configured figures above bound service requests, worker threads,
and HTTP connections for the single CLI listener; they do not establish a hard
process RSS or response-size ceiling. Kernel listen backlog/proxy buffers,
rejected-response writes and blocked event-loop work remain outside these
application counters. Multiple embedded server instances have separate limits
whose ceilings add. Slow admitted requests/streams can occupy all slots.

Source: `adapters/palimpsest_mcp_http.py`, `adapters/mcp_http_admission.py` and
`adapters/http_admission.py`. OpenSearch authority uses the same HTTP request/body
controls after its loopback guard, but `adapters/opensearch_authority_mcp.py` uses
its own AnyIO limiter sized by `max_requests`, not SQLite's canonical worker
lanes, queues or supervised drain.

A **completely received** overload response means this attempt did not enter the
inner application. Read callers may explicitly try later, but the server does
not retry. Never automatically replay writes or treat a missing response as
non-admission: use supported idempotency/readback reconciliation for unknown
mutation outcomes. Synthetic authenticated ASGI tests exercise initialize →
list → call, cancellation and auth/scope boundaries; a real loopback CLI/socket
control demonstrates held-body saturation, disconnect and recovery. These are
contract controls, not production-load, memory/RSS, relay-latency, model-task
benefit, runtime activation or deployment evidence.

## Bounded authenticated MCP POST bodies

MCP HTTP now buffers at most **1 MiB of encoded POST body** by default before
passing the complete body to MCP/JSON parsing. Set `--max-body-bytes` or
`create_app(service, max_body_bytes=...)` to a strict integer **1..16777216**.
Configuration is validated before app construction; CLI validation happens before
creating directories or opening SQLite. For an already provisioned disposable DB:

```bash
python -m adapters.palimpsest_mcp_http --db "$DEMO_DB" --host 127.0.0.1 --port 15300 \
  --max-requests 16 --max-body-bytes 1048576
```

The shared request ceiling still runs first. With capacity available, credential
and forged-scope rejection run **before body consumption** (401/403 unchanged).
Then cumulative **bytes**, not characters or caller-declared Content-Length, are
checked across incoming ASGI chunks. Exact-boundary bodies reach the unchanged
MCP protocol; an oversized body receives fixed content-free HTTP **413**,
`body_too_large` / `request body exceeds limit`, before MCP parsing or any Service
call. The overflowing chunk is not appended; remaining chunks are not drained by
this middleware. It does not trust Content-Length to authorize a larger payload.
Framing and transport buffering remain the ASGI server/proxy's responsibility.

A disconnect or cancellation during this pre-parser buffer does not invoke the
inner MCP app and returns the outer shared slot on exit. The original receive
channel remains available after the single complete-body replay, preserving
stream disconnect handling. GET/DELETE and non-HTTP lifecycle messages bypass
this body buffer, not the existing authentication/shared admission boundaries.

This is an **encoded input-buffer bound**, not a process RSS, incoming ASGI-frame,
proxy/socket/header, decompression, JSON object, response, or elapsed-time bound.
The ASGI server can already have allocated an oversized chunk before delivering
it; accepted body replay also makes a bounded bytes copy. Slow admitted bodies
can still hold all shared slots. Synchronous canonical tool functions now use
the separate bounded worker boundary described below, rather than running directly
on the event loop. Independent canonical read/write worker quotas are described
below; the real mixed-lane aggregate ceiling is measured there. Bounded queues
and the separate body-read deadline are described below. These controls do not
promise a hard process RSS or response-size ceiling.

A completely received 413 proves this attempt did not enter MCP/Service. Missing
mutation responses remain unknown; neither this middleware nor the server blindly
retries writes. Synthetic tests exercise authenticated initialize → list → call,
UTF-8/chunk overflow with zero dispatch, exact-boundary write/replay/conflict,
auth-first refusal, disconnect/cancellation and real CLI/socket 200/413/200/401.
This is contract evidence, not production-load/RSS, relay-latency, comparative
model-task benefit, runtime activation or deployment proof.

## Bounded synchronous MCP tool execution

Canonical **stdio and HTTP MCP** registrations run synchronous tool functions in
AnyIO worker threads, retaining their original signatures, validation, output
conversion and Service authorization. Async functions remain on the event loop.
Each `StrictFastMCP` instance allows at most **32 admitted synchronous executions**,
shared across tools and principals, with **no application waiting-admission queue**.
Within that shared ceiling, canonical synchronous tools have independent
**16-read / 4-write** admission quotas. Classification comes from the canonical
operation registry (all constituents for compound tools), never a caller-facing
`readOnlyHint`. Aliases use their canonical operation; unknown custom synchronous
tools retain the shared-only ceiling and async tools retain their original path.
These are startup-only per-instance worker quotas, not reserved HTTP handler slots.
Configure the server environment **before starting either stdio or HTTP MCP**:

```bash
PALIMPSEST_MCP_EXECUTION_WORKERS=5 \
PALIMPSEST_MCP_EXECUTION_READS=3 \
PALIMPSEST_MCP_EXECUTION_WRITES=2 \
python -m adapters.palimpsest_mcp_http --db ./private/memory.sqlite3
```

Omitted values retain defaults **32 / 16 / 4** respectively. Every value must be
a canonical ASCII decimal integer **1–256**, without signs, spaces or leading
zeros; each lane must be at most the shared worker ceiling. Lowering the shared
ceiling can therefore require explicitly lowering both lane values. Invalid
configuration refuses during module startup, before directory/SQLite creation,
with a fixed message that does not echo the supplied value. Both transports use
the same constructor; quotas are frozen when that server is constructed. Changing
the environment later does not replace active reservations. Deploy using the
server process environment, not tool arguments; no live restart is implied here.
A full write lane does not consume read-lane capacity
and vice versa, but the shared HTTP/request boundary and SQLite still apply.
These worker ceilings are separate from HTTP `--max-requests`.

Optional FIFO waiters are independent of worker slots and disabled by default:

| Server environment (prefix `PALIMPSEST_MCP_EXECUTION_`) | Default | Accepted range |
| --- | --- | --- |
| `READ_QUEUE`, `WRITE_QUEUE` | `0` | `0`–`256` pending waiters per lane |
| `READ_QUEUE_TIMEOUT_MS`, `WRITE_QUEUE_TIMEOUT_MS` | `1000` | `1`–`30000` ms per wait |

These use the same strict ASCII decimal format. A waiting call holds no worker
slot but can occupy an HTTP request slot. A full queue, elapsed wait or terminal
fence can refuse before invocation; the wait deadline is not a worker execution
deadline. Queues do not add cross-lane fairness or retry policy. See
`adapters/mcp_execution.py` and `adapters/palimpsest_mcp.py`.

Canonical read saturation returns the fixed MCP tool error `read not admitted;
caller may retry; no tool invocation` before invoking the function. This advises
that a later read request is safe; the server does not retry automatically.
Write and unknown-tool refusals keep the fixed `execution not admitted;
no tool invocation` message. These are MCP error envelopes, not HTTP 503, and
disclose no other caller's arguments or queue contents.

AnyIO copies the request context into the worker, where the existing HTTP wrapper
re-authenticates and authorizes every dispatch. An authenticated disposable WAL
fixture demonstrates an unrelated health tool completing while a write tool is
held before mutation, followed by successful write and same-ID replay of one row;
401 and forged-scope 403 remain unchanged. Thread handoff does not replace SQLite
locking: rollback-journal contention, middleware credential reads, schema checks,
JSON validation and serialization can still delay the event loop or other work.
This is not a guarantee of independent read/write database progress.
Store transactions and SQLite TEMP triggers are thread-local: trusted-local
composition must open an outer transaction inside the dispatched worker, not
around an MCP call on the event-loop thread. MCP does not transport a caller
SQLite connection or provide a network-spanning transaction. Worker-owned
fixtures retain attribution-failure rollback, audit rollback and recovery checks.

Cancelling an active async waiter does **not** stop its synchronous worker or free
either its shared or lane slot early. Both are released only when that worker
actually finishes, including on exceptions. Cancellation before worker entry
releases both reservations and prevents a delayed invocation. Lane overflow also
returns its temporary shared reservation without invoking the tool. No operation is automatically
retried. A missing/cancelled mutation response remains **unknown**, not rolled back;
reconcile through supported request IDs and readback. A fully received fixed
execution-overload refusal proves only that this attempt did not invoke the tool.

This is a per-server submitted-work bound, not a hard process RSS, hard deadline,
graceful drain, fairness or nonzero-queue guarantee. Separate server instances
have separate quotas; AnyIO can retain idle threads. Async custom tools
are not counted by this synchronous boundary. These are finite per-server
request/worker/queue limits, not a process RSS or hard-deadline promise. Synthetic
concurrency/authority/replay evidence does not establish
production-load performance, relay latency, model-task benefit or deployment.
Hard process RSS remains outside the worker/request ceiling; bounded FIFO
read/write queues are opt-in and independently configured. Graceful
draining is covered separately by the MCP shutdown lifecycle. Startup quota
configuration does not add automatic retries. Nondefault authenticated
MCP read/write saturation, opposite-lane progress, replay, row counts, 401/403 and
recovery are exercised in isolated subprocesses; see
`tests/test_mcp_read_queue.py`, `tests/test_mcp_write_queue.py` and
`tests/test_mcp_queue_drain.py` for queue behavior.

## Total authenticated MCP body-read deadline

The separate MCP HTTP listener allows **10 seconds** by default to finish reading
an authenticated POST body. Configure `--body-timeout` or
`create_app(service, body_timeout=...)` with finite numeric seconds from **0.05
through 300**. Booleans, nonnumbers, NaN, infinity and out-of-range values refuse
before app construction; CLI validation precedes directory/SQLite creation.
For an already provisioned disposable database:

```bash
python -m adapters.palimpsest_mcp_http --db "$DEMO_DB" --host 127.0.0.1 --port 15300 \
  --max-requests 16 --max-body-bytes 1048576 --body-timeout 5
```

The shared request ceiling remains first, followed by credential and forged-scope
checks: 401/403 still happen **without consuming the body** when capacity is
available. Immediately before the first body receive, one monotonic deadline is
created. Every chunk uses the remaining allowance, including a post-receive check
for already-buffered/non-yielding input; trickling cannot renew the total budget.
An idle, trickling or late completed body receives fixed, content-free HTTP **408**
`body_timeout` / `request body deadline exceeded`, before MCP parsing or any
Service call. The unfinished receive is cancelled on deadline expiry, no remainder
is drained by this middleware, and exit returns the outer request slot. The byte
limit still gives 413 for an oversized chunk received within the budget. External
request cancellation still propagates; a disconnect is not retried.

The deadline ends when the bounded body buffer is complete. MCP parsing, Service
dispatch, response sends, subsequent stream/disconnect receives, authentication,
headers and GET/DELETE/lifespan are **not** covered by this body-read budget.
Transport/proxy connection reuse and buffering remain server responsibilities.
Event-loop blocking, scheduling, receive cancellation and response-write progress
can delay timeout delivery/slot release: this is not a hard real-time or global
resource guarantee. A completely received 408 certifies this attempt did not reach
Service dispatch; **a missing response leaves mutation outcome unknown**. No
automatic write retries are introduced. Independent synchronous canonical MCP
worker lanes are described above; configurable worker bounds, bounded read/write
queues and mixed-lane aggregate request/worker ceilings have focused tests.
These controls do not establish a hard process RSS or response-size ceiling.

Disposable authenticated ASGI and actual CLI/socket tests cover default/invalid
configuration, trickle and idle refusal, zero-dispatch/zero-row timeout, initialize
→ list → write/replay, auth/scope-first rejection and slot recovery. See
`tests/test_mcp_http_admission.py` and `tests/test_http_body_deadline.py`.

## Complete PR test discovery

PRs compare the tested merge tree with its base before installing dependencies.
`scripts/pr_lanes.py` combines the checks for every changed path. Each required
job reports its decision; a green routing decision is not a claim that the
underlying integration suite ran. Lint and the final PR base check still run.

- Documentation changes run documentation checks without provisioning Chrome,
  live OpenSearch, or the Hermes checkout.
- A change to one ordinary Python test runs the affected tests. Integration
  tests also activate their matching job. An isolated browser test runs in the
  browser job, not the backend matrix.
- Product changes select their consumers and relevant integration checks. For
  example, an OpenSearch conflict change gets live coverage while an isolated
  Codex change does not need a cluster.
- Changes to shared infrastructure, workflows, or dependency manifests, unknown
  paths, deletion or rename, missing diff evidence, and manual validation use
  the broad checks. The release suite is not filtered by PR paths.

A `v*` tag invokes full browser, live OpenSearch, benchmark, isolation and
native Hermes validation at the same revision before release packaging. The
release job runs serial discovery, OpenClaw tests, the evaluation suite and
strict documentation checks. The separate promotion evidence requirements
still apply. For a full pre-release run without a tag, dispatch the individual
validation workflows; manual runs ignore PR selection.

Full PR discovery uses Python 3.14 and two subprocess cohorts, with whole
modules kept together and every test from ordinary `unittest discover -s tests`
retained, including existing duplicate executions. The coordinator and both
workers independently discover the full inventory; each worker must match its
planned IDs and write a complete result. Any import error, assertion failure,
unexpected success, missing receipt, changed inventory or worker failure refuses
success. Explicit unittest skips and expected failures remain visible.

```bash
PYTHONPATH=. python scripts/run_discovery.py --workers 2 --deadline 870 \
  --report .palimpsest/discovery-result.json
```

The executable explicitly resolves its own checkout as the import root in both
the coordinator and fresh worker interpreters. It does not require an inherited
`PYTHONPATH` or the caller working directory to find source-only `tests`,
`evaluation`, and `scripts` helpers; the example still sets `PYTHONPATH=.`
explicitly for consistency with other repository scripts. A regression runs
the real executable from an unrelated directory with `PYTHONPATH` removed and
checks that helper and engine imports resolve to this exact checkout.

Use a new report path for each attempt; existing evidence is not overwritten.
The monotonic 870-second execution budget includes discovery and worker waits;
the existing CI step still has its unchanged 15-minute deadline. The coordinator
kills and reaps unfinished worker process groups on failure or deadline. Module
fixtures retain ordinary unittest behavior within a cohort; this does **not**
prove process-global interactions between different cohorts. Canonical release
acceptance retains full **serial** discovery. Evaluation, transport adapters,
prerequisite/security checks, browser, documentation and lint gates remain
separate. Cohort execution is CI throughput repair, not engine
latency, task-benefit, deployment or a guaranteed completion-time claim.

## Next

[Deploy a service →](deployment.md) · [Review security →](security.md) · [Rehearse restore →](recovery.md)

The historical Python constructor import `adapters.global_http.ThreadingHTTPServer` remains available as an alias of `BoundedHTTPServer`, with the same default 32-slot admission ceiling. Importing the old name does not restore unbounded request threads. Existing two-positional-argument construction is preserved.

### Socket-admission verification ordering

The disposable MCP CLI socket saturation check waits for an actual HTTP
`100 Continue` response to an authenticated `Expect: 100-continue` request
before sending its partial body and issuing the competing request. This proves
the held connection has reached body admission instead of racing a new socket
against keep-alive probes. The next request must immediately return the unchanged
content-free 503; disconnect must restore successful initialization within the
original five-second recovery budget, and unauthenticated requests still return
401. This fixture synchronization does not change production admission, body
deadlines, credentials, mutation retry policy or resource ceilings.

## Bounded MCP embedding-host drain

An embedding host can explicitly terminally fence canonical synchronous MCP
reads/writes and wait for their **real worker completion** without cancelling a
mutation or replaying it:

```python
finished = await server.drain_execution(timeout_ms=1000)
# True: all admitted canonical synchronous workers have finished.
# False: deadline exhausted; active mutations MAY still commit. Do not retry.
```

For the existing opt-in HTTP lifespan fence:

```python
app = server.streamable_http_app(drain_on_exit=True, drain_timeout_ms=1000)
```

The deadline must be a strict integer from 0 through 30000 milliseconds; invalid
configuration refuses before app creation or changing admission. Zero is an
immediate occupancy check. Opted-in lifespan exit now waits up to 1000 ms by
default and emits a fixed content-free warning on timeout. Cancellation shielding
is confined to this finite wait. Pending/new canonical synchronous calls refuse;
admitted-but-not-started calls retain occupancy until their cancellation/refusal
cleanup. A timeout leaves real worker occupancy intact and never means rollback,
confirmed failure, or permission to retry. Repeated drains remain terminal and can
observe later completion. The worker deadline itself is not changed.

Without `drain_on_exit=True`, lifecycle/registry reuse stays unchanged. Custom
and asynchronous tools are outside this canonical synchronous fence and wait.
This is embedding-host lifecycle support, separate from CLI signal
orchestration. It does not promise hard cancellation or rollback, cross-lane
fairness or a process-wide resource ceiling. The opted-in MCP HTTP CLI has its
own total process supervisor; see [MCP HTTP signal shutdown](mcp-http-shutdown.md).
Authenticated synthetic MCP tests demonstrate bounded timeout,
queued/new refusal and one actual active commit; they do not demonstrate
production activation or representative multi-session agent benefit.
