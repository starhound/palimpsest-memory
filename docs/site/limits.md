# Scale and limits

**32 is a working-set limit, not a database size.** Ordinary search can look for a record outside the set. A bound cognition operation cannot silently add that record. Choose a new set and confirm its revisions when the task changes.

## Evidence budgets

| Boundary | Limit | What to change |
| --- | --- | --- |
| Stored records | No collection-wide 32-record limit | Plan for disk, index growth, backups and latency. Measure with representative data. |
| Cognition binding | 1–32 distinct readable IDs, fixed per set | Lower `max_ids` for selection. The selector also requires `max_chars` or `max_bytes`. Do not truncate an evidence chain and present it as complete. |
| OpenSearch cognition selector | At most 20 search hits per request, or fewer if `max_ids` is smaller | Narrow the question. This is not the manual bind ceiling. |
| Local dashboard preview | Up to 8 sources for two minutes | Preview again before saving if the view expires or a revision changes. |
| Hermes private preview | Up to 8 exact references | A separate owner grant is required. The response is not a reusable permission. |
| Hermes private chat | Up to 8 records and 4 KiB per evidence response, query up to 512 characters, up to 8 calls per admitted turn | Ask a narrower question. A new call still checks scope and current evidence. |
| Cognition CLI | One JSON object up to 1 MiB on stdin | Submit a smaller request. A larger input budget would not increase the number of IDs. |
| Opt-in coordinator | Default depth 4, fan-out 8, 65,536 bytes, 250 ms; candidate budget supplied per request and capped by `Limits` | Narrow routes or configure trusted limits deliberately. An incomplete budget is not evidence of absence. |

[Working-set measurements and design tradeoffs](cognition-scale.md) · [Cognition overview](cognition.md)

## Ranking and service budgets

**Native BSC scoring** admits at most 200 candidates, 4,096 characters per query or document and 32,768 characters in total. These are scoring limits, not storage limits. On the native-only route, look for `native_hms_status` before interpreting lexical fallback. [Trace the scoring path](architecture-request-paths.md).

**HTTP defaults** protect other callers from a slow upload or busy client. Both JSON and MCP listeners default to 32 admitted handlers or requests, 1 MiB encoded bodies and a 10-second body allowance. These are configurable and independent of working sets. A route can impose a smaller budget. SQLite dispatch defaults to 16 read and 4 write slots; the OpenSearch MCP adapter does not inherit those SQLite queues.

For exact flags and refusal behavior, see [JSON limits](operations-http-admission.md), [MCP request limits](operations-mcp-admission.md) and [tool execution](operations-mcp-execution.md). Never interpret a capacity refusal as a successful search with no hits.
