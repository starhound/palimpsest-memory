# Cognition { #opt-in-cognition }

<div class="pm-lead">Search finds relevant memories. Cognition lets you choose which versions to work with, then use them to trace events, compare attempts or check a procedure.</div>

**The 32-memory limit applies to one working set, not your collection.** You can search a larger store, select 1–32 readable records and confirm their exact revisions. If a source changes, a new revision does not silently take the old one's place. [See the 40-record experiment](cognition-scale.md).

For example, two release notes may describe different versions of the same procedure. A timeline tells you which note applied on a date. An episode groups what happened during a rollout. A recorded outcome tells you whether a retry worked. None of these is permission to execute a command.

[Try a disposable working set →](cognition-working-set.md#a-complete-correction-and-forget-example){ .md-button .md-button--primary }

## Choose a task

- <span id="dashboard-and-hermes-access"></span> [Dashboard and Hermes access](cognition-surfaces.md): scopes, preview, local binding and host admission.
- <span id="start-from-existing-sources"></span> [Start from existing sources](cognition-working-set.md): safe credential handling and explicit binding.
- <span id="python-api"></span> [Python API](cognition-reference.md#python-api): transactional use of `cog.run`.
- <span id="bounded-read-only-selection"></span> [Bounded read-only selection](cognition-working-set.md#bounded-read-only-selection): explicit candidate selection and revalidation.
- <span id="operations"></span> [Operations](cognition-reference.md#operation-catalog): operation names, inputs and gates.
- <span id="invalidation-and-erasure"></span> [Invalidation and erasure](cognition-lifecycle.md): revocation, stale evidence and local forget.

## Explore the evidence

- [Timeline and episodes](cognition-temporal.md) — distinguish when something happened from when you learned it.
- [Procedures and alternatives](cognition-procedures.md) — check prior outcomes before retrying.
- [Pattern separation](cognition-pattern-separation.md) — compare similar records without merging them.
- [Token search and discovery](cognition-discovery.md) — understand what requires an encoder and what stays lexical.
- [Incident recall and upgrade paths](cognition-incident-recall.md) — bounded, cited orchestration and fail-closed troubleshooting.
- [Operator checks](cognition-operations.md) — see why experimental discovery remains off by default.

## Maturity labels

**Stable** describes the explicit working-set operations documented here. **Opt-in** means the operator or user must deliberately configure, bind or invoke the behavior. **Experimental** describes nonlexical discovery and measured evaluation that has not met its joint target. **Planned** is reserved for work not shipped; it is not a promise or availability statement.

An enabled host surface does not imply native conversation admission, automatic maintenance, model download, source capture, proposal approval, or a durable remote binding. Each is a separate capability and policy decision. Cognition access never grants independently reviewed proposal approval.