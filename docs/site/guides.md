# Use Palimpsest

<div class="pm-lead">Choose the job you need to do, then follow its guide. SQLite is the full local workflow; OpenSearch authority is a narrower, separately operated memory service.</div>

For a clean, disposable first run, use the [quickstart](getting-started.md). If an engine already exists, attach to it instead of initializing another database. The task map below points to the next action—not a promise that every backend or transport supports every feature.

## Pick the task in front of you

| Task | Where to start |
| --- | --- |
| Test a new installation without touching real data | [First memory](first-memory.md) |
| Investigate missing records, credentials or launcher errors | [Troubleshooting](troubleshooting.md) |
| Review potential duplicates and stale facts | [Maintenance](maintenance.md) |
| Move eligible SQLite records to OpenSearch | [Preview and apply](backend-switching.md#move-sqlite-facts-to-opensearch) |
| Save, correct or forget a claim | [Capture, review and lifecycle](memory.md) |
| Inspect a record and explore Atlas | [Workspace UI](local-ui.md) and [workspace workflows](workspace-workflows.md) |
| Connect an account and index selected content | [Source connections](source-connections.md) |
| Retrieve a cited passage for RAG | [Connected sources](sources.md#retrieval-and-citations) |
| Find revision-bound code context | [Code intelligence](coding.md) |
| Connect an agent or fix Hermes authentication | [MCP clients](agents.md#mcp-clients) and [Hermes credentials](hermes-credentials.md) |
| Resume an investigation | [Sessions and handoffs](sessions.md) |
| Record work done by an existing coordinator | [Optional task receipts](autonomous-loop.md) |

## The daily loop

Capture deliberately, inspect the source, review if required, and verify that
scoped recall returns the intended evidence. Cite what you use and record the
outcome separately. On a no-match query, check scope and eligibility before
changing retrieval settings. See [missing recall](retrieval.md#diagnosing-missing-recall).

### When the backend is OpenSearch authority

`palimpsest-mcp-http` defaults to SQLite. With `--storage-backend opensearch`,
it instead serves a bounded loopback MCP surface for one configured
namespace/workspace. This is not a vector projection or a port of the full
SQLite operation catalog. See [OpenSearch authority](opensearch-memory-authority.md).

1. Authenticate with the authorized role, then check `memory_health` for
   `authoritative: true` and the expected scope. Use `memory_browse` and
   `memory_inspect` for current records. `memory_usage` reports process-local
   counters, not memory contents.
2. For recall, send `{"query":"Cedar backup","limit":5}` to
   `memory_search_hybrid`. This combines lexical, dense vector, BSC and entity
   signals. There is no `as_of` argument or caller-selected scope.
3. With the write credential, call `memory_remember` with `content` and
   `source` to commit a memory and its embedding. An optional `request_id`
   supports matching creation replay while the record is still at revision 1.
4. Inspect the exact record before writing. `memory_correct` takes `id`,
   `content`, `source` and `expected_revision`; it replaces the current
   content and vector. `memory_forget` takes `id` and `expected_revision`; it
   leaves a tombstone without searchable content or vector. Supply a stable
   `request_id` to bind a content-free operation receipt atomically with that
   tombstone. After an unknown outcome, call the read-only
   `memory_forget_receipt` with the original `id`, `expected_revision` and
   `request_id` (or read back the target): it never tombstones on a missing or
   invalid receipt and appends no second mutation audit event. Do not invent a
   new ID or blindly retry; an older authority that does not advertise that
   read-only capability stays unconfirmed. On stale revision or unknown
   outcome, inspect before retrying.

Do not use this mode for SQLite's candidate review, historical lineage,
retention preview, connected sources, code indexing or session operations.
Its [standalone OIDC viewer](local-ui.md) is read-only.

### Connect an agent over MCP

Use local stdio for local SQLite or authenticated MCP HTTP for a provisioned
service. Initialize the connection, list tools on the actual server, check
health and try known-positive and unrelated queries. Tool discovery and health
are not proof of context delivery to the model. Check that separately in the
intended client session. The [Hermes adapter](hermes-credentials.md) is separately
scope-bound; its full capture and document flows do not run against authority.

## Disposable capture-to-retention lab

Run this Python block in an environment with Palimpsest installed. It uses
trusted local Service calls against a fresh SQLite file and synthetic text.
It prints the directory for follow-up and never opens the default database.

```python
import hashlib
import json
import tempfile
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store

root = Path(tempfile.mkdtemp(prefix="palimpsest-lifecycle-"))
service = Service(Store(root / "memory.sqlite3", namespace="docs/demo", workspace="lab"))


def call(operation, **args):
    return service.dispatch(operation, args)


statement = "The synthetic Quillbark team uses blue integration databases."
call("candidate_propose_batch", content=statement,
     source="synthetic-conversation:turn-1", facts=[statement])
candidate, = call("candidate_list", status="pending")["results"]
assert candidate["content"] == statement
assert not call("search_hybrid", query="Quillbark")["results"]

approved = call("candidate_review_approve", id=candidate["id"],
                confirmed_content_sha256=hashlib.sha256(statement.encode()).hexdigest(),
                request_id="docs-review-1")
fact_id = approved["memory_id"]
assert statement in json.dumps(call("search_hybrid", query="Quillbark"))
assert not call("search_hybrid", query="xylophonic-neutrino-absent")["results"]

replacement = "The synthetic Quillbark team uses green integration databases."
corrected = call("correct", id=fact_id, content=replacement,
                 source="synthetic-user-correction", request_id="docs-correct-1")
current = json.dumps(call("search_hybrid", query="Quillbark"))
assert replacement in current and statement not in current
history = call("correction_history", id=fact_id)
assert history["events"][0]["new_fact_id"] == corrected["id"]
print("Changed fields:", history["events"][0]["field_diff"]["fields"])
print("Retention preview:", call("retention_preview"))
print("Disposable evidence directory:", root)
```

This fixture confirms one exact known statement. Real batch proposals use
`candidate_review_approve` after explicit evidence review; candidates from
canonical `ingest_turn` use `candidate_approve`. Neither is automatic
promotion. For the CLI turn workflow see [Capture and review](memory.md).

### Review exactly what changed

`correction_history` returns authorized lineage and a bounded `field_diff`
where both revisions allow it. An excerpt compares stored fields, not the
semantic meaning of the claim or an immutable metadata snapshot. Unavailable
content remains unavailable. This lab stops at retention preview; a preview
is not a purge receipt.

### Inspect the lab with the CLI

Replace `/printed/directory` with the directory printed above. Keep the same
namespace and workspace:

```sh
palimpsest-cli --db /printed/directory/memory.sqlite3 --namespace docs/demo --workspace lab search-hybrid Quillbark
palimpsest-cli --db /printed/directory/memory.sqlite3 --namespace docs/demo --workspace lab retention-preview
```

The first should find the green statement, not blue. To correct or forget a
real record, inspect its ID and the evidence first. For deletion beyond recall
suppression, see [retention and cleanup](recovery.md#deletion-limits).

## Troubleshoot the daily loop

- No candidate: check consent, explicit directive support and the capture receipt.
- Approval refused: check the candidate type, exact evidence and reviewing actor.
- Result missing: verify namespace/workspace, provenance, freshness and access.
- Write timed out: read back the exact target before retrying or reporting success.

## Restart an invalidated lexical search snapshot explicitly

`search-page` (`search_page` in Service) is lexical pagination, not hybrid
recall. On `cursor_invalid`, review `error.restart` if supplied, discard the
previous rows, and send a new search without a cursor. The server can suggest
the current validated arguments, not recover the old query from its token.
Do not append rows from the new snapshot to the old result set. A credential
refusal needs separate authorization, not a restart attempt.

### Share lexical snapshot capacity without evicting other readers

A capacity refusal may have no restart guidance. Wait for expiry, narrow the
query or use a suitable supported page size; do not loop on refusal. See
[read overload](read-overload.md) for load boundaries.

## Inspect search-policy compatibility before dispatch

`palimpsest-cli search-capabilities` prints the SQLite compatibility inventory
without opening the database. It checks which policy combinations are
structurally supported, not argument values, authorization or actual recall.
Use the [operation catalog](reference/operations.md) for the exact fields.

## Measure the direct Store BSC contribution

The synthetic direct Store ablation is an optional evaluation, not a live
routing setting or proof of task gain. See [Evaluation](evaluation.md).

## BSC bundle interference experiment

This is a synthetic primitive characterization, not a model or sourced recall
workflow. See [engine techniques](engine-techniques.md) for how to interpret
BSC measurements.

## Next

<div class="pm-next">[How the engine works](engine.md) explains the gates behind these tasks.</div>
