# Procedural outcomes and counterfactual failure memory

`from palimpsest.cog_practice import dispatch` opts in to a SQLite-backed library. Nothing is registered with the normal Palimpsest recall, CLI, or server by importing it. Procedures and alternatives are descriptions, not commands. The library does not execute text, infer what happened from it, fetch source records, or select a branch to run.

## Integration contract

```python
dispatch(db, (namespace, workspace, principal), op, payload) -> dict
```

- Pass a trusted `sqlite3.Connection` with the default tuple row factory and UTF-8 text decoding, and a trusted three-string scope. Provision a private database and control who can read/write it and its journals and backups. A directly writable database is not a security boundary.
- **Never accept client-supplied `records` or scope as authority.** On every evidence-bearing call the adapter must supply a fresh current list from the authenticated scope: `[{"id": str, "revision": str, "content": str, "metadata"?: object}, …]`. Metadata is ignored. Do not include historical, expired, forgotten, or inaccessible records; there can be at most one record per ID. There is no cross-source atomic snapshot or revocation protocol in this module. If an adapter cannot establish current eligibility, omit the affected evidence or refuse the operation. Do not cache authorized output across changes in permission or source lifecycle.
- A source reference is exactly `{"id": str, "revision": str}`. Each stored procedure or observation binds all of its refs to the exact revision and the SHA-256 of UTF-8 content. A revision mismatch is not rescued by identical content, and inconsistent content under the same revision also fails. Source content and metadata are not copied. Procedure summaries, context, steps, codes, and trace IDs *are* stored; supply non-secret summaries and bind **all** contributing source records. The library checks provenance bindings, not whether the text semantically proves a claimed observation. Submit outcomes only from a trusted observer and use stable attempt IDs.
- Begin the outer transaction before `put_procedure`, `record_outcome`, or `forget`, then commit or roll back yourself. The library uses nested savepoints for writes and does not commit, roll back the outer transaction, or change connection pragmas. The first authorized `put_procedure` idempotently initializes the two `cog_practice_` tables and the context index in the caller's transaction. Reads don't create tables. SQLite errors propagate: treat them as storage failures, not successful abstentions. Use a SQLite build with JSON functions and materialized CTEs for source forget (SQLite 3.38+ standard builds).

## Operations

Requests are JSON objects, with unknown keys rejected. All operations **except `forget`** require `procedure_id`, `version`, and `records`. Identifiers, context facts, and codes are literal non-blank strings up to 256 characters; step text allows up to 2,048. These reject NUL and Unicode surrogates. Maxima: 4,096 live records; 64 distinct source IDs per set of refs (at least one); 32 key/value entries per context or preconditions map; 32 steps per branch (at least one); eight alternatives.

| Operation | Additional payload | Successful result |
| --- | --- | --- |
| `put_procedure` | `procedure`: object below | `{"status":"created"}` or `{"status":"unchanged"}` for exact replay |
| `get_procedure` | None | `{"status":"ok", "procedure":…}`; each alternative gains `kind: "hypothetical"` |
| `record_outcome` | `observation`: object below | `{"status":"recorded"}` or `{"status":"unchanged"}` for exact replay |
| `get_outcome` | `attempt_id`: string | `{"status":"ok", "observation":…}` with `kind: "observed"` |
| `assess` | `context`: object mapping strings to strings | `{"status":"ok", "preconditions_met": bool, "assessment_basis":"authorized_observations", "branches":[…]}` |
| `forget` | **Only** `{"procedure_id":str,"version":str}` or `{"source_id":str,"source_revision"?:str}` | `{"status":"forgotten"}` (idempotent; no existence or count disclosure) |

`procedure` fields:

```json
{
  "refs": [{"id":"plan-note","revision":"r1"}],
  "preconditions": {"material":"paper"},
  "steps": [{"id":"prepare","text":"Prepare a blank label"},
            {"id":"attach","text":"Apply the label"}],
  "alternatives": [{"id":"tie","steps":[{"id":"loop","text":"Tie a label on"}],
                    "on_primary_failure":["label_tore"]}]
}
```

The main branch ID is `primary` and is reserved. Alternative IDs must be unique, and step IDs must be unique within their branch. `on_primary_failure` is optional; if used, it is a list of 1–32 distinct literal codes. It links an alternative to matching unresolved primary failures, not to failures in other branches. An alternative without a trigger remains available as a general hypothesis. Versions are explicit opaque keys, not sorted or auto-selected. Changing any part of a procedure requires a new version. Use the original input shape for a replay; remove output-only `kind` fields before writing.

`observation` fields:

```json
{
  "attempt_id":"attempt-a",
  "context":{"material":"paper","lighting":"lamp"},
  "branch_id":"primary",
  "trace":["prepare"],
  "outcome":"failure",
  "failure_code":"label_tore",
  "refs":[{"id":"failure-note","revision":"r1"}]
}
```

A success must trace all steps in order and cannot carry `failure_code`. A failure requires `failure_code` and a nonempty exact prefix; the final ID is the last attempted step. A success may optionally add `"resolves":"attempt-a"` to link to a **previously recorded, currently authorized** failure in the same scope, version, branch, and exact context. `attempt_id` and `resolves` are local identifiers, not source references. A success without this link is independent; a success on another branch does not close the primary warning. Multiple independent observations may corroborate a resolution. Each attempt ID is immutable and unique within the selected version; exact retries of the same ID do not add evidence.

Contexts are compared by exact key/value map equality, regardless of insertion order. No normalization or similarity is applied; extra keys define a different context. To record an observation, the context must satisfy every procedure precondition by exact key/value match. This checks caller-supplied facts; it does not test the actual environment. A context that fails preconditions can be assessed but has no observed support.

### Scores and retry warnings

`branches` lists primary first, then alternatives in their defined order. Each branch has `branch_id`, `kind` (`primary` or `hypothetical`), `observations` (`kind: "observed"` for each trace), `retry_warnings` (`{attempt_id, failure_code}` objects), `retry_warning_count`, and `score` (`support`, `successes`, `failures`, `success_rate`, `failure_rate`). Support is the number of eligible attempts; rates are the corresponding counts divided by support, or JSON `null` when support is zero. Later resolution clears the warning but does not erase the original failure or its contribution to support. Withdrawing the resolving evidence reopens the warning if the failure remains eligible. If the failure itself is stale or missing, any success that explicitly depends on it is also withheld. Alternatives additionally return `triggered_by` (matching unresolved primary attempt IDs) and `triggered_by_count`. Real traces on an alternative never turn its unobserved implications into facts.

The preview lists are capped at 64 items each; counts include all eligible items in the supplied snapshot. Ordering is by the failure or standalone attempt ID, with linked successes directly after the failure in attempt-ID order, not by time. `get_outcome` can fetch an additional known attempt ID. No eligible evidence is inferred from another context or version. A score is descriptive of **supplied authorized observations only**. It is not a probability estimate for a new attempt, and an empty warning list does not prove it is safe to retry. Partial evidence may change scores or remove warnings; there is deliberately no count of inaccessible or stale attempts.

### Refusals and forget

Missing and unauthorized procedures, observations, or required resolution targets return the same `{"status":"not_found"}`. `{"status":"error","code":…}` distinguishes `unknown_operation`, `invalid_input`, `transaction_required`, `conflict` (changed write under an existing visible identity), `preconditions_not_met`, and `invalid_trace`. No stored texts or unauthorized IDs are echoed in a refusal.

`forget` is a privileged lifecycle call, not a substitute for source ACL checks; use it only after the adapter authorizes the deletion in the exact scope. It needs no `records` snapshot because invalidated source records may already be gone. A procedure-version forget removes its observations. Source forget removes all directly dependent procedures and observations (all revisions unless `source_revision` is supplied), as well as observations of deleted procedures and successes linked to deleted failures. Unrelated versions, branches, and scopes remain intact. Integrators must apply a source privacy deletion to every affected authorized scope and stop issuing the invalidated record as live evidence. This is a logical delete with no tombstone; it does not erase SQLite free pages, journals, or backups or prevent re-creation with newly authorized evidence. Source forget scans reference JSON within the selected scope; there is no global reverse-reference index or cross-store transaction. Assessment is indexed by scope, version, and context, but evaluates the eligible history to compute totals.

## Run the synthetic example

From the repository root, save the following to a script or run it in the pinned interpreter. It only uses an in-memory database. The `records` list is a synthetic authority snapshot, not an example of accepting client records in a real adapter.

```python
import sqlite3
from contextlib import closing

from palimpsest.cog_practice import dispatch

scope = ("example", "desk", "operator")
keys = {"procedure_id": "label-box", "version": "1"}
records = [{"id": name, "revision": "r1", "content": note} for name, note in [
    ("plan", "Prepare and apply a paper label."),
    ("failure", "The paper label tore during preparation under a lamp."),
    ("retry", "A new label was prepared and applied successfully under the same lamp."),
]]
context = {"material": "paper", "lighting": "lamp"}
with closing(sqlite3.connect(":memory:")) as db:
    def call(op, **args):
        return dispatch(db, scope, op, {**keys, "records": records, **args})

    db.execute("BEGIN IMMEDIATE")
    assert call("put_procedure", procedure={
        "refs": [{"id": "plan", "revision": "r1"}],
        "preconditions": {"material": "paper"},
        "steps": [{"id": "prep", "text": "Prepare the label"},
                  {"id": "apply", "text": "Apply the label"}],
        "alternatives": [{"id": "tie", "steps": [{"id": "loop", "text": "Tie a label on"}],
                          "on_primary_failure": ["torn"]}],
    }) == {"status": "created"}
    assert call("record_outcome", observation={
        "attempt_id": "a", "branch_id": "primary", "context": context,
        "outcome": "failure", "failure_code": "torn", "trace": ["prep"],
        "refs": [{"id": "failure", "revision": "r1"}],
    }) == {"status": "recorded"}
    assert call("assess", context=context)["branches"][1]["triggered_by"] == ["a"]
    assert call("record_outcome", observation={
        "attempt_id": "b", "branch_id": "primary", "context": context,
        "outcome": "success", "resolves": "a", "trace": ["prep", "apply"],
        "refs": [{"id": "retry", "revision": "r1"}],
    }) == {"status": "recorded"}
    db.commit()
    primary = call("assess", context=context)["branches"][0]
    assert primary["score"]["failures"] == 1 and not primary["retry_warnings"]
    print(primary["score"])
```

Run the library tests with the pinned interpreter:

```sh
~/.local/share/palimpsest/releases/v0.19.0-c32217a/.venv/bin/python \
  -B -m unittest discover -s tests -p test_cog_practice.py -v
```
