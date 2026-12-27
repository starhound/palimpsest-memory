# Retrieval and optional recall

## Retrieval behavior

Recall is not a single vector lookup. A query longer than 1,024 characters
(up to the 4,096-character ceiling) is first split at paragraph, line,
sentence and word boundaries into at most five bounded chunks of at most
1,024 characters each. For the query, or each chunk, the server:

1. embeds the text with the pinned model;
2. runs a lexical `match` on `content`, a k-NN search on `vector`, and, when
   entities are present, an entity-key filter — all restricted to the current
   namespace, workspace, active state and model;
3. rereads every candidate by ID with realtime `_mget`, discards documents whose
   sequence number or primary term changed, and revalidates shape, scope,
   vector and revision;
4. applies admission: a current lexical hit or actual entity overlap can
   qualify a candidate. Otherwise it needs both a k-NN hit current at
   readback and a recomputed cosine score of at least `0.70`;
5. fuses the surviving rows with BSC and scores them as 30% lexical rank, 40%
   embedding cosine, 20% BSC similarity and 10% entity overlap.

Each retrieval leg asks for at most `min(24, limit * 3)` candidates. For a
chunked query, per-chunk survivors are merged by strongest score per document
revision and re-read once more after the fan-out, so an early chunk cannot
resurrect a revision corrected or forgotten while a later chunk was searched;
repeat mentions do not add score. The weights, semantic floor and window are
provisional. An empty eligible set yields
`insufficient_evidence`; an unavailable embedding service, incomplete search or
failed BSC scoring yields an error, not the same empty result. Health, browse,
inspect and forget do not compute embeddings. There is no threshold setting,
historical `as_of` query, query-expansion policy, retention filter or candidate
review. A record visible in browse may not rank or qualify for a particular query.

## Opt-in current relationship recall

Start the loopback HTTP MCP server with `--storage-backend opensearch` and
`--authority-relationship-recall`. This flag is off by default. When enabled,
`memory_search_hybrid` accepts `relationship_policy: {}` to request the bounded
current-only `relationship-v1` mode. Omitting the policy or passing JSON `null`
keeps ordinary recall. A non-null policy must be a JSON object and cannot be
combined with `as_of`, `overlap_start`, or `overlap_end`.

The mode looks for one connected chain of current records with literal entity
links and lexical support. It is not predicate proof, reviewed identity
resolution, or historical traversal. The response includes the returned rows
and ordered `{id, revision}` selectors for each surviving chain. A witness
outside the row limit contributes only its selector, not its content or bridge
labels. The server rechecks every witness before returning a chain; those
per-record reads are not an atomic snapshot. The response reports truncation
when a bound or failed witness revalidation affects the result. This is a
bounded subset of SQLite relationship recall, not full parity.

For Python, `AuthorityClient.search_relationships(query, policy={})` requests
this mode using the configured read credential. The client checks the scoped
authority, confirms that MCP advertises `relationship_policy`, and validates
that the response is a bounded `relationship-v1` packet. A missing capability
or invalid packet raises `AuthorityClientError` without falling back to ordinary
recall or SQLite. `AuthorityClient.search_hybrid(...)` still requests ordinary
recall. These checks do not prove how much work the backend performed.

## Opt-in current typo recall

Start the OpenSearch MCP HTTP server with `--storage-backend opensearch` and
`--authority-typo-recall`. The flag is off by default. When enabled,
`memory_search_hybrid` accepts a `typo_policy` object, for example:

```json
{"query":"terraformingg","typo_policy":{"version":"typo-fallback-v1","terms":["terraformingg"]}}
```

The policy selects one lowercase ASCII word of 5–24 letters from the query.
The server looks for exact current evidence first. If no exact row survives
validation, it checks a bounded set of single-edit forms for the selected word.
The optional integer limits are `candidate_limit` (1–64) and `max_work`
(1–2,000,000); SQLite's `max_sql_steps` is rejected. Passing `null` or omitting
the policy keeps ordinary recall. A non-null policy cannot be combined with
`as_of`, `overlap_start`, `overlap_end`, or `relationship_policy`.

The native path adds `typo_policy_applied: "typo-fallback-v1"` to the search
envelope, including on abstention, and labels admitted rows as `exact` or
`bounded-typo-fallback`. It uses lexical evidence, not vector
ranking or entailment, and its candidate window is not exhaustive. It rechecks
each admitted record before returning it, without promising an atomic snapshot.
Errors do not fall back to ordinary recall or SQLite. This experimental MCP
mode does not establish full retrieval parity.

Python clients can call `AuthorityClient.search_typos("Cedar bakcup",
policy={"terms": ["bakcup"]})`. The client checks authority scope and read
credentials, then checks discovery and requires the execution marker on the
result. An older or disabled server, a missing marker, or invalid evidence
raises `AuthorityClientError` with no retry as ordinary recall. Existing
`search_hybrid(...)` calls are unchanged. The client checks argument shape,
bounds, and whole-word occurrence locally. The server also checks that the
word is substantive and the query has one clause and at most 32 substantive
terms before issuing an OpenSearch query.

## Literal BSC associations and sequences

With the optional literal BSC service enabled, `AuthorityClient` exposes
`bsc_put_association(...)`, `bsc_query_association(...)`,
`bsc_put_sequence(...)`, and `bsc_query_sequence(...)`. The client verifies its
configured authority scope and dedicated write or read role before calling the
respective native MCP tool. Use a stable `request_id` for a retryable put.
Literal association and sequence queries return the native `result` envelope.
When the service is disabled, calls fail rather than falling back to another
backend.

## Strict policy for linked literal BSC projections

Start the OpenSearch MCP authority with `--authority-literal-bsc-index`,
`--credential-registry-index`, and `--authority-literal-bsc-strict-sources`.
A registry admin uses `memory_bsc_set_source_policy` to attest support and
visibility for an exact current memory revision. Use policy revision `0` for
the first attestation; use the returned policy revision for updates. Passing a
null policy revokes admission. A source revision change invalidates the previous
attestation. Linked sources without an eligible attestation are filtered before
scoring and rechecked before results are returned. Private or agent-scoped
attestations require the matching authenticated agent and deployment.

This policy covers linked literal projections, not ordinary memory recall or
unlinked literals. Use a fresh literal BSC index for a strict deployment rather
than sharing it with a legacy-mode server: legacy-mode projections retain their
previous behavior if served without strict mode. Support fields are operator
attestations, not automatically imported SQLite provenance or visibility.
