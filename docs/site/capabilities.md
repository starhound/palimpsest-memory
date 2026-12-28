# What works where?

Choose a **store** first and a **client** second. MCP is a protocol, not a storage mode. Seeing a tool name in a client does not tell you which database it uses.

## Feature labels

- **Stable** — a supported baseline in the released product. This does not certify a particular deployment.
- **Opt-in** — requires configuration or explicit consent. This describes activation, not quality.
- **Experimental** — available to try, with limitations on behavior or validation. It can also be opt-in.
- **Planned** — design direction only. Do not depend on it; no delivery date is implied.

## Storage contracts

| Task | SQLite · Stable baseline | OpenSearch authority · Experimental |
| --- | --- | --- |
| Save a fact | Local Store or authorized Service operation | Dedicated MCP write with embedding; no SQLite fallback |
| Review a captured turn | [Capture and approve](memory.md) | No equivalent SQLite review workflow; check the deployment's explicit capture policy |
| Find a match | Lexical search or native hybrid; learned reranking is opt-in | Lexical and dense candidates, current-document checks and fusion |
| Correct or forget | Preserve lineage and check cleanup obligations | Supply the expected revision; reconcile uncertain writes before retrying |
| Investigate history | Inspect evidence and correction history | Only available retained evidence; not the same history API |
| Explore graph or connected sources | Local workspace with appropriate access | Not supplied by the read-only viewer bridge |
| Use cognition | Opt-in native source with a registry credential | Opt-in scoped read access and exact revision metadata; no remote sidecar writes |
| Coordinate cited incident evidence | Opt-in API building blocks; exact-revision selection and content-free receipt, not a universal agent workflow | Exact metadata required; partial reads fail closed; no cross-record transaction or SQLite fallback |

## Client contracts

| Entry point | What success looks like | What it does not prove |
| --- | --- | --- |
| [CLI](first-memory.md) | A new process reads the expected citation | A running agent uses that database |
| [Local workspace](local-ui.md) | The correct scope shows a record and its evidence | A browser login grants native chat access |
| [MCP client](agents.md) | Tool discovery and an authenticated read against the intended server | All [Service operations](reference/operations.md) are exposed |
| [Hermes provider](hermes-credentials.md) | Ordinary recall returns authorized evidence | Chat cognition or private preview is enabled |
| [Hermes private cognition](cognition.md) · Opt-in | An admitted owner turn returns bounded, read-only evidence | Permission to capture, bind or approve anything |
| [Incident recall](cognition-incident-recall.md) · Opt-in API building blocks | A producer-bound receipt reports validated citations and budgets | Complete orchestration, automatic delivery, or production quality |
| [HTTP and Python](api.md) | The requested operation accepts the caller and returns its documented envelope | Identical defaults across adapters |

For example, a green MCP health result plus an empty viewer is a reason to compare credentials, scope and backend, not to import another copy of the data. [Diagnose a missing record](troubleshooting.md#a-known-memory-is-missing).

See [limits](limits.md), [measured acceptance](feature-acceptance.md) and [the proposed scale design](cognition-scale.md) before choosing an experimental path.
