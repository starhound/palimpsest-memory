<div class="pm-hero" markdown>

<p class="pm-kicker">Evidence-backed agent memory</p>

# Memory that keeps its evidence

<p class="pm-hero__lead">Keep project decisions across conversations. See where an answer came from, correct it when the decision changes, and control which agents can recall it.</p>

<div class="pm-hero__actions" markdown>

[Install Palimpsest](setup-cli.md){ .md-button .md-button--primary } [Try a first memory](first-memory.md){ .md-button }

</div>

<p class="pm-hero__note">One record authority per deployment: local SQLite by default, or a dedicated OpenSearch index in experimental authority mode. Built-in binary ranking and optional learned vectors serve different roles.</p>

</div>

## Using Hermes Agent?

Install Palimpsest from the [Hermes community plugin catalog](https://github.com/NousResearch/hermes-agent/blob/main/plugin-catalog/palimpsest.yaml):

```bash
hermes plugins install palimpsest
```

[Connect your profile](hermes-credentials.md#catalog-install) to a running OpenSearch authority on loopback. If you need a server first, follow the [authority setup guide](opensearch-memory-authority.md).

## Start with your situation

| If you’re here to… | Start here | Check before continuing |
| --- | --- | --- |
| Try memory on one computer | [Guided installation](setup-cli.md) | Choose local SQLite. No embedding endpoint required. |
| Connect a new agent to existing data | [Agent setup](agents.md) | Match the namespace and workspace; don’t initialize another store. |
| Fix a missing memory | [Troubleshooting](troubleshooting.md) | Check eligibility and scope before changing search settings. |
| Share a project with another agent | [Permissioned layers](layers.md) | Give the intended reader access only to the project scope. |
| Change the storage backend | [Migration guide](backend-switching.md#move-sqlite-facts-to-opensearch) | Review the supported subset before scheduling downtime. |
| Upgrade a deployment | [Update and rollback](updating.md) | Check the running service and the installed client separately. |

## What gets remembered?

Palimpsest is a memory **engine**, not a chat log with a search box. It stores
what a client asked to remember, what a reviewer approved, and what a later
caller may legitimately receive—as separate states with different permissions.
The [product tour](product-tour.md) follows one claim from capture to review,
later-session recall, code investigation, outcome feedback and handoff.

<div class="grid cards" markdown>

-   **Durable, reviewed facts**

    Scoped assertions with source linkage, revision history and an inspectable
    review decision—not an unreviewed sentence promoted to truth.

    [Capture and review →](memory.md)

-   **Candidates stay candidates**

    Capture produces proposals and receipts. A proposal becomes context only
    after an explicit approval bound to supported evidence.

    [How review works →](memory.md#capture-review-recall)

-   **Working sessions, kept separate**

    Bounded task state, pins and versioned handoffs for an investigation.
    Resuming work does not silently create durable facts.

    [Sessions and handoffs →](sessions.md)

-   **Eligibility before ranking**

    Retrieval admits eligible evidence first, then orders it. Plain lexical
    search, ordinary hybrid recall and explicit policy routes keep distinct
    contracts.

    [Follow the retrieval route →](retrieval.md)

-   **Code and document evidence**

    Hash-checked repository snippets with revision, path and line identity, and
    cited passages from indexed sources—evidence, not a coverage claim.

    [Code intelligence →](coding.md) · [Connected sources →](sources.md)

-   **One contract, several surfaces**

    The same Service boundary behind Python, HTTP and MCP, plus a workspace
    viewer with read-only defaults that reads an existing engine over
    authenticated HTTP.

    [Agent clients →](agents.md) · [Local viewer →](local-ui.md)

</div>

## Four kinds of memory, four different rules

These distinctions apply to the full **SQLite** engine: a candidate, a source
passage, and a working note are not durable knowledge. OpenSearch authority
admits explicit writes directly; it does not have the SQLite candidate-review
workflow, evidence receipts, or retained prior content.

| Record | What it holds, and the rule that governs it |
| --- | --- |
| **Source turn evidence** | Redacted conversation evidence with identity and a replayable receipt. It is provenance, not an assertion, so it is never returned as ordinary context by itself. [Capture](memory.md) |
| **Candidate** | A proposed claim plus the evidence it claims to rest on. It stays out of ordinary recall until an explicit review binds the exact candidate; caller-supplied text is not authenticated authority. [Capture and review](memory.md) |
| **Durable fact** | A reviewed, scoped assertion with lineage. It may return when eligible for the caller's scope and query; correction and forgetting keep history instead of overwriting it. [Lifecycle](memory.md#correction-and-stale-evidence) |
| **Working session** | Task state, pins and handoff context. It returns only through an explicit session operation or import, and promotion to durable memory is a separate mutation that still follows review policy. [Sessions](sessions.md) |

!!! warning "Do not infer durable memory from activity"
    Indexing a file, storing a vector or writing a session note does not
    authorize recall. See the [promise table](#what-this-project-promises)
    for the boundaries this project asks you to hold.

## Pick the path that matches your situation

| Starting point | What you will do | Start here |
| --- | --- | --- |
| New installation | Create disposable SQLite, review a synthetic fact, test a negative control. | [First-run walkthrough](getting-started.md) |
| Existing service and agent | Connect without creating a second database; verify scoped recall. | [Agent connections](agents.md) |
| Inspect stored evidence | Use the responsive workspace against an existing HTTP engine. | [Workspace guide](local-ui.md) |
| Use documents or repositories | Index selected sources and retrieve cited evidence. | [Connect sources](sources.md) |
| Operate the service | Secure an authenticated endpoint and rehearse recovery. | [Operations](operations.md) |
| Judge quality claims | Separate test, deployment and task-outcome evidence. | [Evidence and limits](evidence.md) |


Engine internals, optional backends and exact operation schemas are deliberately
kept off this page: start with the [engine reading order](engine.md) or go
straight to the [reference](reference/index.md) when you need a contract.

## How a claim earns its way into context

![Lifecycle: source evidence may create a proposal, explicit review may produce an eligible fact, and correction, conflict or forgetting have distinct guarded transitions.](assets/diagrams/lifecycle.svg)

[Open diagram at full size](assets/diagrams/lifecycle.svg) · The steps are explained below.

1. **Capture** records explicit conversation, session and turn identity, redacted
   source evidence and a replayable receipt.
2. **Propose** lets supported explicit directives create pending candidates.
   Ordinary conversation does not become durable knowledge.
3. **Review** inspects the exact claim and its recorded evidence, then approves
   or declines. Caller-provided text is not authenticated authority.
4. **Recall** returns eligible reviewed evidence with citations inside the
   caller's scope; an unrelated negative control abstains.
5. **Correct or forget** moves through guarded transitions that retain lineage
   rather than overwriting the past.

The [capture guide](memory.md) contains a runnable disposable workflow ending in
later-process recall; the [retrieval guide](retrieval.md) explains why an empty
result should be diagnosed before lowering thresholds.

## Two authority modes, one ownership rule

Choose **SQLite** for the default local engine and its full review, evidence, and connector workflows. Choose **OpenSearch authority** for the experimental MCP service that stores records and embeddings together in OpenSearch. It opens no SQLite database and has a narrower operation surface. An external vector **projection** alongside SQLite serves a different purpose: it finds candidates but does not own records.

[Choose a backend →](backends.md) · [Trace retrieval →](retrieval.md) · [Learn how holographic memory and BSC work →](holographic-memory.md)

### The default SQLite deployment

![Architecture: clients enter Service authorization, SQLite owns durable evidence, eligible retrieval returns bounded context, and derived indexes supply candidates only.](assets/diagrams/system.svg)

[Open diagram at full size](assets/diagrams/system.svg) · The steps and boundaries are explained in the text below.

**In SQLite mode**, clients do not write around the authority boundary, and a
vector hit is only a candidate—not permission to return a fact. Derived indexes
stay rebuildable; the local SQLite store owns evidence and admission.
[Walk through the architecture →](architecture.md). In [OpenSearch authority mode](opensearch-memory-authority.md), the OpenSearch index is the durable store, not a derived index, and SQLite is not opened.

## What this project promises

| It provides | Do not infer |
| --- | --- |
| Scoped records, source linkage and revision history | Every stored claim is true or current |
| Deterministic retrieval and optional configured ranking | General semantic recall or a learned memory model |
| Bounded context and citations | Proof that using memory improves every task |
| Default native BSC scoring in ordinary public hybrid recall, plus explicit association and sequence operations | Plain lexical search, policy-specific queries or graph representations prove BSC executed |
| Tests, evaluation reports and recovery checks | Every vendor or boot scenario has passed live acceptance |

## Check before you trust

A returned memory, a passing algebra test and a completed agent task are
different observations, and a lower evidence level never establishes a higher
one. Use [Evidence and limits](evidence.md) to judge a claim, the
[evaluation method](evaluation.md) to see how measurements are produced,
[feature acceptance](feature-acceptance.md) for what a release is claimed to
support, and [handoff validation](handoff-validation.md) for what a handoff
document does and does not carry.

<div class="pm-next" markdown>

**Next:** [Install and first memory](getting-started.md) ·
[Product tour](product-tour.md) · [All guides](guides.md) ·
[Reference](reference/index.md) · [Run and maintain](operations.md)

</div>