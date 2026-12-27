# Cognition CLI and Python reference

## CLI contract

Use `palimpsest-cognition OPERATION [options]` with one JSON object on stdin, at most 1 MiB. `--confirm` is required for each operation marked **write**. Treat output as private, untrusted data. Exit 0 means success, 1 means structured refusal or missing result, and 2 means request or execution error. `python -m palimpsest.cognition` is equivalent.

## Python API

```python
from contextlib import closing
from palimpsest import cognition as cog

source = cog.Native(store, credential)  # or cog.Authority(endpoint, namespace, workspace, read_token)
with closing(cog.sidecar(directory)) as db, db:
    db.execute("BEGIN IMMEDIATE")
    result = cog.run(db, source, "bind", {"ids": ids}, confirm=True)
    if "refs" not in result:
        db.rollback()
        raise RuntimeError("binding refused")
    ref = result["refs"][0]
    result = cog.run(db, source, "timeline.put", {
        "key": "release", "ref": ref, "valid_from": "2025-01-01T00:00:00Z"
    }, confirm=True)
    if not result.get("ok"):
        db.rollback()
        raise RuntimeError("timeline write refused")
    db.commit()
```

`run(db, source, op, payload, *, confirm=False, session=None)` returns an operation-specific dict. Start an explicit transaction, inspect its documented result fields before committing and roll the batch back on any unwanted result. A failed call rolls back its own savepoint; it does not commit earlier calls. Only trusted application code chooses adapter, directory, confirmation and session. Never forward untrusted confirmation, credential, provider, clock, scope, ranking or `records` fields. Low-level `cog_*` modules are implementation libraries, not authorization boundaries.

## Operation catalog

| Operation | Input / purpose | Write? |
|---|---|---|
| `bind` | `ids` (1–32 distinct); optional same-source `selection` | Yes |
| `refs` | `{}`; list opaque pinned references | No |
| `retrieve` | `query`, optional `valid_at`, `known_at`, `plan`, `semantic`, route/fusion bounds | No |
| `timeline.put` | `key`, `ref`, `valid_from`, optional `valid_to`, `expected_revision` | Yes |
| `timeline.query` | `valid_at`, optional `known_at` | No |
| `timeline.range` | valid/known interval bounds | No |
| `timeline.retract` | `key`; close current knowledge | Yes |
| `episodes.event_append` | `events` with ref, episode/project keys and occurred_at | Yes |
| `episodes.rebuild` | `{}`; materialize episode summaries | Yes |
| `episodes.recall` | optional levels and display limits | No |
| `episodes.separate` | compare up to 64 pairs; optional `similarity_threshold` | No |
| `practice.put_procedure` | `procedure_id`, `version`, `procedure` with refs/preconditions/steps/alternatives | Yes |
| `practice.record_outcome` | `procedure_id`, `version`, `observation` with attempt/context/branch/trace/outcome/refs | Yes |
| `practice.get_procedure` | `procedure_id`, `version` | No |
| `practice.get_outcome` | add `attempt_id` | No |
| `practice.assess` | add exact `context` | No |
| `token.index` | `{}` or opt-in `semantic`; build local token derivatives | Yes |
| `token.search` | query; optional `k`, `min_score`, `explain`, `candidates`, `semantic`, `abstain` | No* |
| `feedback` / `undo` | reproducible result vote / `event_id` | Yes |
| `transition` | source/target refs and unique `event_id` | Yes |
| `prefetch` | source ref and optional limit, `min_support` (at least 2) | No |
| `forget` | `{}`; erase entire local set | Yes |

\* Stable cleanup after authenticated evidence changes can retire local token rows, including during reads or refusals. See [invalidation and erasure](cognition-lifecycle.md).

## Feedback and prefetch

`feedback` requires query and relevant provider options, `channel`, `ref`, boolean `helpful` and unique `event_id`. The provider must reproduce the result. `undo` takes `event_id`. Votes adjust weights by query class with a seven-day half-life; there is no implicit click tracking.

For predictive prefetch, provide a trusted, non-reused `session=` (or `--session`). Record `transition` with source and target refs and unique `event_id`. `prefetch` returns hydrated next items supported in that session over the previous hour. No reusable content cache is served or populated.

For setup, continue with [working set](cognition-working-set.md). For operation-specific details, use [temporal](cognition-temporal.md), [procedures](cognition-procedures.md), and [discovery](cognition-discovery.md).