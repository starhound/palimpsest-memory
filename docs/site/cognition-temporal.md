# Timeline, episodes and project recall

## Bitemporal timeline

`timeline.put` records a key and a pinned source reference over a half-open valid-time interval. Use timezone-aware ISO timestamps. Omit `expected_revision` for the first write; for a correction, pass the last integer write revision. `timeline.query` accepts `valid_at` and optional `known_at`; `timeline.range` accepts valid and known interval bounds. `timeline.retract` closes current knowledge for a key. Historical queries never bypass present access checks.

A fact's valid time answers when it applied in the world; known time answers when this sidecar learned it. Correcting a fact therefore does not make an old statement current or grant historical access to a now-revoked source. See [working-set example](cognition-working-set.md#a-complete-correction-and-forget-example).

## Episodes and project recall

Append explicit events with `episodes.event_append`; each event has a source `ref`, `episode_key`, `project_key` and `occurred_at`. Then run `episodes.rebuild` before `episodes.recall`. Recall can bound `levels`, `limit`, `project_limit` and `events_per_unit`. Episode summaries are bounded extracts with citations, not generated facts.

Rebuild and recall work only over the pinned working set. They do not infer observations from unbound records. Every returned unit must remain supported by readable, exact source revisions; a blocked member suppresses its whole episode/project, including members past the display limit. For lifecycle behavior see [invalidation and erasure](cognition-lifecycle.md).

## Example sequence

```json
{"events":[{"ref":{"id":"mem-a","revision":"r1"},"episode_key":"release-2025","project_key":"release","occurred_at":"2025-05-01T12:00:00Z"}]}
```

Pass that object to `episodes.event_append` with confirmation, rebuild with `{}`, then call `episodes.recall` with any desired bounds. Use references returned by `bind`; the values above are illustrative only. Read the [operation catalog](cognition-reference.md#operation-catalog) for the complete argument patterns.
