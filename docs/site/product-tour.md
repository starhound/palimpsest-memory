# Product tour

A teammate asks, **“What should I do first for Cedar?”** You remember a message about verifying a backup. Should your agent repeat it? In a local SQLite workspace, the answer depends on what happened to that message.

<div class="pm-lab" markdown>

<p class="pm-kicker">Cedar &nbsp; / &nbsp; SQLite recall</p>

Compare three results from the [first-memory walkthrough](first-memory.md). These are selected fields from a disposable example, not a connection to your store.

=== "Before review"

    **Cedar has a proposal, not an approved step.** The source says `Cedar | step:0 | Verify backup`. The engine can show it to a reviewer without giving it to the agent as an answer.

    ```json
    {
      "retrieval_status": "insufficient_evidence",
      "observed_result_count": 0,
      "results": []
    }
    ```

    Check the source and scope before approving. A better search score would not make the proposal eligible.

=== "After approval"

    **The same query now returns “Verify backup.”** A fresh process reads the approved record from the same database. The position comes from `step:0`, not the time of the conversation.

    ```json
    {
      "retrieval_status": "supported",
      "observed_result_count": 1,
      "results": [
        { "episode": "Cedar", "position": 0, "value": "Verify backup" }
      ]
    }
    ```

    In the full output, compare `results[0].citation.fact_id` with the `memory_id` from approval. That match tells you which record supplied the answer.

=== "Different project"

    **Ask about `Unknown` instead.** The approved Cedar step still exists, but there is no eligible step for this project.

    ```json
    {
      "retrieval_status": "insufficient_evidence",
      "abstention_reason": "no_eligible_literal_sequence",
      "observed_result_count": 0
    }
    ```

    An empty answer here is correct. If you expected a result, [check scope and eligibility](troubleshooting.md#a-known-memory-is-missing) before changing ranking settings.

</div>

## Start with a concrete workflow

1. Start with the [SQLite quickstart](getting-started.md) for the full workflow.
2. [Capture a turn](memory.md#capture-review-recall) or [index selected documents](sources.md).
   Inspect a candidate and its source, then explicitly approve or reject it.
3. Search for the approved claim and try an unrelated query. Open the record
   or citation instead of trusting a result count.
4. Correct a changed claim or withdraw outdated evidence. Check current recall
   and authorized history separately. Forgetting and physical retention cleanup
   are distinct actions.

The [disposable lifecycle lab](guides.md#disposable-capture-to-retention-lab)
lets you try this without opening your usual database.

## Understand the kinds of memory

| You have… | Keep it as… |
| --- | --- |
| An indexed file or a captured turn | Source evidence |
| A claim that still needs validation | A pending proposal |
| A reviewed assertion | Durable memory with its evidence and lifecycle |
| Notes for resuming an investigation | [Working session](sessions.md), with explicit pins and export |
| A commitment with a status or deadline | [Prospective task](sessions.md#track-tasks-and-outcomes-explicitly) |

## Native holographic retrieval and BSC

SQLite has native BSC hybrid recall without a model API. It also has a lexical
search surface, which is not the same as hybrid recall. Dense vector backends
are optional in that SQLite workflow; the native OpenSearch authority mode
requires embeddings and combines lexical, vector, BSC and entity signals.
Literal role/episode examples show narrowly scoped capabilities, not automatic
inference from arbitrary prose. See [Retrieval](retrieval.md) and [Engine](engine.md).

## Ground an agent in a repository

[Preview and index a Git checkout](coding.md), then ask for bounded task
context. Check revision, path and line against the current file. For questions
about documents, [search selected source passages](sources.md#retrieval-and-citations)
instead. Neither kind of indexing creates a reviewed durable memory. Give the
[agent client](agents.md) only the scope and operations it needs.

## Inspect memory visually

Start in Library or Search and open a record. The full workspace's
[Atlas](brain-map.md) can open that exact record in its authorized snapshot.
Spatial proximity, stored connections and recall animation are different types
of information. If the snapshot is partial, do not interpret absence as proof.
The [authority viewer](local-ui.md) supplies browsing, search and inspection, not
full Atlas data or write actions.

## Add optional services only when needed

- Use local CLI or MCP stdio for a trusted local SQLite checkout. Use
  authenticated HTTP/MCP for shared clients, and the UI if you want interactive
  inspection. SSO, source management and connector authorizations are separate.
- Choose [OpenSearch authority](opensearch-memory-authority.md) when OpenSearch
  itself must be the current-record store. This is a bounded MCP workflow, not
  SQLite's candidate, historical, source, code and session surfaces on a new
  backend. A vector destination is not automatically the authority.
- [Hermes integration](agents.md#hermes-provider) and
  [the local task receipt ledger](autonomous-loop.md) are opt-in. A fixture or
  feature demonstration does not turn on prompt injection, background capture,
  scheduled indexing or an autonomous runner.

## Know what to verify

Read back the exact write, then try both expected recall and a no-match control.
For sources and code, verify the cited revision. For agent clients, successful
health and tool discovery do not demonstrate delivery into the current model
prompt. For evaluation boundaries see [Evidence](evidence.md).
