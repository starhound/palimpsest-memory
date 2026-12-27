# Run and maintain

<div class="pm-lead">Operate the authority you already have: identify its backend and scope, verify a real read, then make only the change your evidence supports.</div>

<div class="pm-jumps" markdown>

- [Choose the install or update path](#install-secure-verify-recover)
- [Check health and actual recall](#check-health-and-actual-recall)
- [Diagnose before changing state](#diagnose-before-changing-state)
- [Rehearse backup and recovery](#rehearse-backup-and-recovery)
- [Before an upgrade](#before-an-upgrade)

</div>

[Choose a deployment](deployment-patterns.md) · [Check service defaults](limits.md#ranking-and-service-budgets)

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

## Choose a guide

- **[JSON HTTP admission](operations-http-admission.md)** — Set connection, dispatch and body limits for the JSON adapter.
- **[MCP request admission](operations-mcp-admission.md)** — Bound MCP connections, POST size and body read time.
- **[MCP execution and drain](operations-mcp-execution.md)** — Bound synchronous tools and stop an embedding host without accepting more work.
- **[PR test discovery](operations-pr-discovery.md)** — Check which suites ran and how socket admission is verified.

[Open section: Bounded JSON HTTP admission →](operations-http-admission.md#bounded-json-http-admission){ .pm-bookmark #bounded-json-http-admission }
[Open section: Independent authenticated dispatch limits →](operations-http-admission.md#independent-authenticated-dispatch-limits){ .pm-bookmark #independent-authenticated-dispatch-limits }
[Open section: Global HTTP signal shutdown →](operations-http-admission.md#global-http-signal-shutdown){ .pm-bookmark #global-http-signal-shutdown }
[Open section: Bounded request bodies and unambiguous framing →](operations-http-admission.md#bounded-request-bodies-and-unambiguous-framing){ .pm-bookmark #bounded-request-bodies-and-unambiguous-framing }
[Open section: Total admitted-body read deadline →](operations-http-admission.md#total-admitted-body-read-deadline){ .pm-bookmark #total-admitted-body-read-deadline }
[Open section: Bounded MCP HTTP request admission →](operations-mcp-admission.md#bounded-mcp-http-request-admission){ .pm-bookmark #bounded-mcp-http-request-admission }
[Open section: Bounded authenticated MCP POST bodies →](operations-mcp-admission.md#bounded-authenticated-mcp-post-bodies){ .pm-bookmark #bounded-authenticated-mcp-post-bodies }
[Open section: Total authenticated MCP body-read deadline →](operations-mcp-admission.md#total-authenticated-mcp-body-read-deadline){ .pm-bookmark #total-authenticated-mcp-body-read-deadline }
[Open section: Bounded synchronous MCP tool execution →](operations-mcp-execution.md#bounded-synchronous-mcp-tool-execution){ .pm-bookmark #bounded-synchronous-mcp-tool-execution }
[Open section: Bounded MCP embedding-host drain →](operations-mcp-execution.md#bounded-mcp-embedding-host-drain){ .pm-bookmark #bounded-mcp-embedding-host-drain }
[Open section: Complete PR test discovery →](operations-pr-discovery.md#complete-pr-test-discovery){ .pm-bookmark #complete-pr-test-discovery }
[Open section: Socket-admission verification ordering →](operations-pr-discovery.md#socket-admission-verification-ordering){ .pm-bookmark #socket-admission-verification-ordering }

## Next

[Deploy a service →](deployment.md) · [Review security →](security.md) · [Rehearse restore →](recovery.md)
