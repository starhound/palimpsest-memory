# Create a cognition working set

**Stable · opt-in.** Cognition starts from exact source records that you can already read. It does not create a default index or discover memories on its own. Plan on 1–32 distinct records, use a dedicated owner-only sidecar directory, and keep the source credential in a secret manager rather than a command argument.

## Bind reviewed records

Supply `PALIMPSEST_COGNITION_TOKEN` via your secret manager. Use a registry credential for the native SQLite Store or a dedicated read credential for the loopback authority. Set exact namespace and workspace; there is no workspace fallback. Never pass raw OpenSearch credentials. Use the existing source ID and replace the paths and scopes below with yours:

```bash
opts=(--native ./memory.db --namespace demo --workspace desk --sidecar ./my-set)
printf '%s\n' '{"ids":["existing-memory-id"]}' | palimpsest-cognition bind --confirm "${opts[@]}"
printf '%s\n' '{"query":"release"}' | palimpsest-cognition retrieve "${opts[@]}"
printf '%s\n' '{}' | palimpsest-cognition refs "${opts[@]}"
```

`bind` returns opaque `{id, revision}` references. Keep each whole reference for later calls; do not reduce it to an ID. Native reads reauthenticate in a fresh Store snapshot and enforce visibility, knowledge access, validity, retention, prefetch exclusions, provenance, support, freshness, conflicts and capture restrictions. Legacy rows made through raw `Store.remember` are ineligible without separate evidence review. Cognition does not repair or promote them.

For OpenSearch, replace `--native ./memory.db` with `--authority http://127.0.0.1:PORT/mcp`, using the actual loopback port. The operator must explicitly enable `--authority-exact-revision-metadata`. The client checks scoped health, inspect, and `memory_select_retained_revision` for exact revision, digest and validity. Missing metadata fails closed; inspect history is not used to recover a missing record. The read credential cannot inspect writer capture policy, so use it only where you independently have permission to store the selected derivatives locally.

## Bounded read-only selection

An explicit selector can propose a bounded list instead of requiring manual IDs. It is read-only and never opens, creates or binds a sidecar:

```python
selection = source.select("release paper", {"max_ids": 8, "max_bytes": 2048})
# selection["refs"]: ordered {id, revision, reason} entries
# selection["version"]: cognition-selection-v2; v1 tokens require explicit reselection
# selection["truncation"]: "none", "confirmed" by budget, or "unknown" at a saturated candidate ceiling
# selection["digest"]: deterministic digest of query, budget, scope, filters, refs and truncation
```

At least one of `max_bytes` (UTF-8 content bytes) or `max_chars` is required. `max_ids` defaults to 32 and cannot exceed 32. Ordering uses visible lexical/support scores and stable ID tie-breaking; hidden unauthorized records do not affect returned order or digest. A selection does not bind state. Bind remains a separately confirmed operation, and revalidates digest, scope, backend and exact revisions at persistence. A changed, revoked, expired or newly ineligible record rejects the whole selection-bound bind before sidecar tables are written. A CLI stale refusal does not leave a new sidecar artifact.

`revalidate_selection` returns only `ok`, `selection_changed` (still readable but at least one revision differs), or `selection_unavailable`. Non-ok results require a new select and confirmation; the selector never silently substitutes records. In hook mode (`hook=True` or CLI `--hook`), selection has a 500 ms deadline, no retry and a 2,048-byte JSON envelope; failure returns only `{"status":"unavailable"}`.

## A complete correction and forget example

Use an isolated Python environment with Palimpsest installed. This example creates its own temporary database, credential and sidecar. It corrects **which source the timeline cites**, not the authoritative source records. Only use provenance repair for evidence you have actually reviewed. For correction of the source itself, see [the scale probe](cognition-scale.md) and [the lifecycle lab](guides.md#disposable-capture-to-retention-lab).

```python
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from palimpsest import cognition as cog
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store

with TemporaryDirectory() as tmp:
    root = Path(tmp)
    store = Store(root / "sandbox.db", "training", "local")
    ids = []
    # Only the two synthetic statements below have been reviewed for this lab.
    for version in ("1.0.0", "1.1.0"):
        row = store.remember(f"Cedar release {version}", "user")
        store.provenance_repair(row["id"], source_ref="reviewed-synthetic-lab")
        ids.append(row["id"])
    token = CredentialRegistry(store).provision("lab", "test", "local")["token"]
    source = cog.Native(store, token)
    with closing(cog.sidecar(root / "working-set")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        def write(op, **payload):
            return cog.run(db, source, op, payload, confirm=True)

        refs = write("bind", ids=ids)["refs"]
        by_id = {ref["id"]: ref for ref in refs}
        first, revised = (by_id[item] for item in ids)
        start = "2025-01-01T00:00:00Z"
        initial = write("timeline.put", key="release", ref=first, valid_from=start)
        assert initial["ok"] and initial["revision"] == 1
        changed = write("timeline.put", key="release", ref=revised, valid_from=start,
                        expected_revision=initial["revision"])
        assert changed["ok"] and changed["revision"] == 2
        result = cog.run(db, source, "timeline.query", {"valid_at": "2025-06-01T00:00:00Z"})
        assert result["facts"][0]["value"] == revised
        forgotten = write("forget")
        assert forgotten["status"] == "forgotten"
        print("Timeline corrected; local working set forgotten.")
```

Expect `Timeline corrected; local working set forgotten.` The write revision is an integer for the timeline entry. The source revision is part of the opaque reference. They are not interchangeable. `forget` here clears the working set, not the source; the temporary directory is removed separately when the example exits.

## Safety and result handling

Supply one JSON object on stdin, at most 1 MiB. Add `--confirm` to every mutation. Exit status 0 means success, 1 a structured refusal or missing result, 2 a request or execution error. Treat output as private and untrusted. `python -m palimpsest.cognition` is equivalent. Continue to [timeline and episodes](cognition-temporal.md), or consult the full [CLI and Python reference](cognition-reference.md).