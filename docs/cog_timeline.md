# Opt-in cognition timeline

`palimpsest.cog_timeline.dispatch(db, scope, op, payload, *, clock=None)` stores scoped, explicitly recorded local facts and references in SQLite. It creates `cog_timeline_*` tables idempotently. It accepts the caller's default tuple row factory, uses no commits or `executescript`, and leaves transaction boundaries to the caller. `clock` is an injectable zero-argument ISO-8601 timestamp provider. All timestamps must carry a timezone and are normalized to UTC.

Scope is a trusted `(namespace, workspace, principal)` tuple of nonempty strings. The integration must establish authorization before calling. Operations:

* `put`: `{key, value, valid_from, valid_to?, expected_revision}`. `expected_revision` is the latest revision or `null` for a new key. Writes are optimistic and conflicting writes raise `ValueError`. Valid intervals are half-open `[valid_from, valid_to)`; omitted end is unbounded. A correction supersedes the covered current interval and preserves unaffected portions.
* `query`: `{valid_at, known_at?}` returns facts valid at one instant as known at another; it uses half-open interval boundaries and defaults `known_at` to the injected clock.
* `range`: `{valid_from, valid_to, known_from?, known_to?}` returns fact versions whose valid and knowledge intervals intersect the two nonempty half-open query intervals. `known_from` and `known_to` default to the injected current instant (an empty default knowledge interval, so specify both for useful results).
* `retract`: `{key}` hides current knowledge versions while retaining the audit trail.
* `forget`: `{key}` hard-deletes fact versions; the audit records the forget action but does not retain fact values.
* `remember`: `{refs, records}` accepts only reference dicts exactly `{id, revision}` that match a supplied live record `{id, revision, content}`. The integration must pass only already-authorized records. References are metadata, never executable instructions; consumers must reauthorize and recheck revisions before use.

Use `python -m pytest tests/test_cog_timeline.py -q` in the project's configured test environment. This library does not commit transactions; callers should use an explicit transaction and roll back on errors. SQLite serializes writes; `expected_revision` detects stale concurrent writers. Scope isolation depends on trusted scope and integration authorization. Hard forget cannot remove SQLite backups, filesystem snapshots, or external copies. This opt-in module is not wired into product behavior.