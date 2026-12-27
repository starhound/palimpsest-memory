---
title: Overview
hide:
  - navigation
  - toc
  - path
---

<div class="pm-hero" markdown>
<div markdown>
<p class="pm-kicker">Palimpsest Memory &nbsp; / &nbsp; Documentation</p>

# Give your agent a memory you can trace. { #memory-that-keeps-its-evidence }

<p class="pm-intro">Keep project decisions across conversations. Check the source behind a recalled fact, correct it when plans change, and choose who can see it.</p>

<div class="pm-actions" markdown>

[Install Palimpsest →](setup-cli.md){ .md-button .md-button--primary } [Take the tour](product-tour.md){ .md-button }

</div>
</div>

![Three layers of one SQLite memory: a source turn, a reviewed claim, and a citation that leads back to the source.](assets/diagrams/trace.svg)

</div>

<div class="pm-paths" markdown>

## Where are you starting? { #start-with-your-situation }

-   [Try your first memory](first-memory.md)

    Use a temporary SQLite database. See why a proposal stays out of search until you approve it.

-   [Connect an agent](agents.md)

    Point a client at an existing service. Check the workspace and permissions before the first write.

-   [Run a service](operations.md)

    Choose a deployment, test a backup, or update an installation without losing your records.

</div>

<div class="pm-example" markdown>
<div markdown>
<p class="pm-kicker" id="what-gets-remembered">Worked example &nbsp; / &nbsp; SQLite</p>

## From a note to a citation { #how-a-claim-earns-its-way-into-context }

A teammate asks, **“What’s the first step for Cedar?”** The answer depends on what has been reviewed, not just what matches the words.

[Run this example in a terminal →](first-memory.md)

</div>
<div class="pm-trace" markdown>

1. **Capture** · `Cedar | step:0 | Verify backup`<br>
   The source is recorded. The proposal is still pending.
2. **Review** · Check the exact claim<br>
   Approve it only if the source supports it.
3. **Recall** · Verify backup<br>
   A later session can retrieve the approved step in scope. An unrelated query still gets no answer.

</div>
</div>

<div class="pm-index" markdown>
<div markdown>

## Find a guide { #pick-the-path-that-matches-your-situation }

- [Set up Hermes Agent](hermes-credentials.md#catalog-install){ #using-hermes-agent }
- [Use the local search interface](local-ui.md)
- [Diagnose a missing memory](troubleshooting.md)
- [Update an installation](updating.md)
- [Compare storage backends](backends.md)
- [Browse all guides](guides.md)

</div>
<div markdown>

## Understand the engine { #four-kinds-of-memory-four-different-rules }

- [What gets remembered](memory.md#capture-review-recall)
- [How retrieval ranks evidence](retrieval.md)
- [How opt-in cognition works](cognition.md)
- [Compare capabilities](capabilities.md) · [Check limits](limits.md) · [Glossary](glossary.md)
- [What the benchmarks establish](evidence.md){ #check-before-you-trust }
- [Explore the API reference](reference/index.md)
- [Filter the operation catalog](reference/operations.md)

</div>
</div>

## Which store owns the records? { #two-authority-modes-one-ownership-rule }

<span id="the-default-sqlite-deployment"></span>**SQLite** is the default for local review, evidence and connectors. It works without an embedding service. An optional vector index can suggest matches, but SQLite still decides what a caller can see.

**[OpenSearch authority](opensearch-memory-authority.md)** stores records and embeddings together without SQLite. This experimental mode accepts explicit writes directly and does not offer the same review workflow. [Compare storage modes →](backends.md){ #what-this-project-promises }