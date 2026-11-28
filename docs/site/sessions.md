# Sessions, tasks, and documents

Use working sessions for the state of an investigation: what has been tried,
what remains unresolved, and which context must survive a handoff. Keep durable
project knowledge in reviewed facts and commitments in prospective tasks.

These are full SQLite Service operations, not native OpenSearch authority
tools. An agent's client session, the browser login session and an engine
working session are different things. Export and import move selected engine
working context; they do not reload a client, sync its transcript, or prove
that a model received the imported notes.

## Choose the right record

| Need | Use | Why |
| --- | --- | --- |
| Continue the current task | `session_open`, `session_put`, `session_get` | Bounded working context without automatic durable promotion |
| Keep selected context visible | `session_pin`, `session_unpin` | Explicit pins rather than relying only on recent items |
| Resume elsewhere | `session_export`, `session_import` | Versioned, integrity-checked handoff with scope validation |
| Remember a lasting claim | Capture/review or explicit `session_promote` | Promotion is a separate mutation and still follows eligibility policy |
| Track a commitment | `prospective_add`, `prospective_list`, `prospective_update` | Due dates and explicit statuses are structured fields |
| Update a supported memory document | `document`, `doc_sync` | Revision and hash checks prevent silent overwrites |

These are canonical Service operations. HTTP dispatch uses the same names; MCP
exposes the supported `memory_…` tools. Not every operation has a CLI subcommand.
Consult the [operation catalog](reference/operations.md) for exact fields.

## Try a working session and handoff

Run the following Python in the installed checkout. It uses one disposable
SQLite database, a fixed local scope and synthetic investigation notes. A
trusted local Service has filesystem authority; remote callers instead need
credentials for their server-derived scope.

```python
import tempfile
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store

with tempfile.TemporaryDirectory(prefix="palimpsest-session-demo-") as directory:
    service = Service(Store(Path(directory) / "memory.sqlite3",
                            namespace="docs/demo", workspace="lab"))
    def call(operation, **arguments):
        return service.dispatch(operation, arguments)

    call("session_open", session_id="backup-investigation")
    call("session_put", session_id="backup-investigation",
         content="Checked the synthetic backup fixture; restart test remains.",
         source="synthetic-demo", limit=20)
    call("session_pin", session_id="backup-investigation",
         content="Next: verify the synthetic restart scenario.")
    print(call("session_get", session_id="backup-investigation", limit=20))

    exported = call("session_export", session_id="backup-investigation", limit=20)
    assert not exported["truncated"]
    assert exported["durable_facts_created"] == 0
    preview = call("session_import_preview", document=exported["document"],
                   session_id="backup-resumed", request_id="docs-handoff-1")
    assert preview["status"] == "ready"
    assert preview["target_owned_session_item_count"] == 0
    resumed = call("session_import", document=exported["document"],
                   session_id="backup-resumed", request_id="docs-handoff-1",
                   expected_preview_sha256=preview["preview_sha256"])
    assert resumed["durable_facts_created"] == 0
    print(call("session_get", session_id="backup-resumed", limit=20))
    call("session_close", session_id="backup-investigation")
```

Inspect the imported target and its pins before using it. The envelope carries
format/version, source scope, session state, ordered items,
pin flags and a SHA-256 digest. Inspect `truncated` and `available_item_count`:
a bounded export may contain only part of a session. The maximum document is
262,144 bytes, with at most 1,000 items and 32,768 bytes per item; request limits
can be smaller. Hash integrity does not authenticate the author or establish
that the notes are correct.

`session_import_preview` is a no-write read of the intended target. It reports
target-owned session items and matching candidate counts, duplicate-content
conflicts against the target's current items, and the current consent
requirement/version for candidate imports. It also projects how many existing
working-memory items the import's normal per-item retention limits will expire.
The public session-item count includes active items only. Retention limits apply
to physical working-memory references, including references to forgotten items
that remain until a later cap evicts them; those inactive references consume
capacity but are not counted as active items. The preview simulates their
position in the bounded sequence so it can report active items that would be
expired accurately.
`truncated` is true when existing items will expire, false when none will, and
unknown when the bounded target count cannot establish the result. Counts are
capped at 1,000 rows; `target_counts_truncated` identifies a capped count. A v1
handoff does not carry the source session's total item count, so
`source_truncation` is reported as `unknown`; inspect the original export's
`truncated` field for that fact. Pass the preview's `preview_sha256` as
`expected_preview_sha256` to bind a later import to the document, target,
actor, options, current consent version and preview snapshot. The import
rechecks these values inside its write transaction. This public digest detects
changed inputs; it is not authentication or consent, and candidate consent is
checked again before replay or writes. Legacy imports may omit this optional
field.

The default import creates working-session context. Explicit
`import_as_candidates=true` instead creates reviewable proposals, subject to
current capture consent; it still creates no durable facts. Foreign scope is
refused by default. Explicitly allowing a foreign document never changes the
target store's namespace/workspace or adopts another scope's session. Imports
do not read client home directories or install context into an agent harness.
See [handoff validation](handoff-validation.md) for tested cases and boundaries.

Close or expire a session when work ends; use list/get to inspect state.
Clear/delete and pin/unpin are distinct operations. Session storage is not a
background transcript synchronizer, and closing a session does not certify that
the investigation succeeded.

## Track tasks and outcomes explicitly

`prospective_add` records a commitment with optional due time, source and session
link. `prospective_list` can filter status, due/overdue state and session.
`prospective_update` changes a named task's status. Select the allowed status
from the operation schema; do not infer completion because a similar sentence
appears in a recalled fact.

Preferences and procedural workflows have their own lifecycle operations.
Decisions cite evidence; later outcome/usefulness feedback records an explicit
judgment. A retrieved or pinned item does not automatically count as useful.
See [memory feedback](memory.md#feedback).

## Synchronize supported documents with revision checks

For supported durable memory documents, read the current `document(name)` and
its revision first. Construct the intended content, then call `doc_sync` with
`name`, base64-encoded content, its SHA-256, and `expected_revision`. Inspect the
returned revision. The exact supported names and fields are in the
[operation catalog](reference/operations.md).

A revision mismatch means someone changed the document since your read. Read
again and reconcile the intended edit against the new revision. These document
operations are distinct from session export and do not overwrite an arbitrary
repository file or another client's transcript.

## Handle retries by operation

Only use request IDs where the operation supports them. A supported same-payload
replay must not duplicate the transition; changed-payload reuse conflicts.
`session_import` supports request-ID replay, but many individual session edits
do not. If transport fails after a mutation, treat its outcome as unknown until
you inspect the exact target or supported replay state. Read-only handoff
validation and receipt checks are separate from applying an import.
