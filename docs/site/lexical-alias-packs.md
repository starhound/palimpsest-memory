# Reviewed lexical alias packs

Alias packs are an **opt-in lexical fallback** for SQLite. They are not the
built-in token equivalences used by [ordinary retrieval](retrieval.md#2-apply-eligibility-before-ranking).
Select exactly one registered version and its matching `aliases` entry through
`expansion_policy`. The [immutable registry](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/lexical_alias_packs.py#L6-L30)
fixes the accepted forms, context and exclusions; each pack allows one alternate.

| `version` | Only permitted `aliases` entry | Forms | Required query context |
| --- | --- | --- | --- |
| `query-expansion-v1` | `postgres-engine` | `postgres`, `postgresql` | `database` |
| `query-expansion-v2` | `workflow-next-action` | `next_action`, `next action` | `ticket` |
| `git-working-tree-v1` | `git-working-tree` | `worktree`, `working tree` | `git` |

All three reject ambiguous target selection and quoted or path targets. Git
requires one lowercase, identifier-bounded occurrence and refuses negated
queries; its fallback also does not rewrite protected or negated evidence.
For example, `git worktree cleanup` with this Service `search_hybrid` payload:

```json
{
  "query": "git worktree cleanup",
  "expansion_policy": {"version": "git-working-tree-v1", "aliases": ["git-working-tree"]}
}
```

With only the eligible statement `Git working tree cleanup preserves tracked
files`, unmodified search abstains. Here explicit hybrid takes the lexical
policy branch: exact search finds no supported row, then the reviewed fallback
can return the original statement with its citation. It does **not** run BSC
or a vector provider. If the exact pass returns eligible evidence, fallback is
skipped. `expansion_retrieval.method` (`exact` or `bounded-query-expansion`) and
`fallback_attempted` report the branch; a valid, unsupported query is distinct
from refusal of `git "worktree" cleanup` or `git not worktree cleanup`.

The two passes share one SQLite snapshot, effective instant and work budget.
The fallback requires a single eligible fact to support the original query in
the reviewed token view, not a fuzzy relationship join. No source text is
changed. A request must have one non-relational clause, at most 32 substantive
terms, at most 2,048 UTF-8 bytes and a result limit of 1–100. By default there
are up to 64 candidates per pass, 1,000,000 shared Python work units and
200,000 shared SQL steps. Work-budget failure is refusal, not empty recall.
Use `search` or `search_hybrid` on a surface that accepts the field;
`as_of` is allowed, but other search policies, `subject_id`, intervals and
`search_page` are not composable with it. `context_packet` can also pass an
expansion policy to lexical attribution, subject to its separate contract.
The structural `search_capabilities` inventory at this revision does not
list the Git version; the actual policy validator and transport schema govern.

The [policy implementation](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/query_expansion.py#L17-L54)
and [shared exact/fallback loop](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/typo_fallback.py#L129-L181)
are exercised by [Postgres tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_query_expansion.py),
[workflow tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_workflow_field_expansion.py)
and [Git tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_git_worktree_alias_pack.py#L14-L63).
The reviewed forms are not a synonym generator, semantic parser, truth claim
or evidence of source independence.
