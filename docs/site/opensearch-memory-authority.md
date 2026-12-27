# OpenSearch as the authoritative memory backend

`palimpsest-mcp-http --storage-backend opensearch` is the **experimental**
alternative to the default SQLite authority. Choose one authority, not two.
This process opens no SQLite database, runs no SQLite source-refresh scheduler,
and has no local fallback. One versioned OpenSearch document holds each active
record's text, metadata, entity keys and embedding together. Clients speak
Streamable HTTP MCP at `/mcp`; the server speaks OpenSearch REST directly, not
a generic vector gateway. See the pinned [CLI branch](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/adapters/palimpsest_mcp_http.py#L313-L403),
[MCP tool registry](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/adapters/opensearch_authority_mcp.py#L134-L191)
and [storage implementation](https://github.com/starhound/palimpsest-memory/blob/main/palimpsest/opensearch_authority.py#L188-L427).

This is not the same feature as pointing SQLite at a derived OpenSearch vector
projection. In SQLite mode, `PALIMPSEST_NATIVE_VECTOR_BACKEND=opensearch` selects
only a derived index; SQLite remains authoritative. In authority mode
`--storage-backend opensearch` makes OpenSearch authoritative, rejects an
explicit `--db`, and rejects a separate vector selector.

!!! warning "Evaluate before you depend on it"
    This is a bounded core, not SQLite feature parity. Current-evidence
    attribution, operator-managed Git document sync, and the candidate queue
    have narrow opt-in paths. Generic source sync and
    automatic capture from the pinned Hermes CLI, gateway, and TUI are not
    supported as equivalent workflows. Do not
    cut over a live Hermes profile or remove an existing SQLite store until the
    missing integration and migration paths are proven. See
    [Limitations and migration](opensearch-parity-migration.md#limitations-and-migration).

## Choose a task

- [Set up and secure the authority](opensearch-setup.md) — prerequisites, environment, credentials, optional in-process JSON.
- [Initialize, run, and verify](opensearch-deploy.md) — explicit index initialization, MCP service, and disposable-index smoke test.
- [Understand the data model and tools](opensearch-data-model.md) — mapping generations, MCP contracts, revisions, receipts, and lifecycle.
- [Understand retrieval](opensearch-retrieval.md) — hybrid ranking and retrieval behavior.
- [Operate and recover](opensearch-operations.md) — capacity, snapshots, restore checks, troubleshooting, readiness checklist.
- [Assess parity and migrate](opensearch-parity-migration.md) — public-surface classification, contract differences, Hermes capture, and migration safeguards.
- [Configure optional integrations](opensearch-integrations.md) — candidate queue, evidence, and retention.
- [Manage Git documents](opensearch-git.md) — sync, inspect and recover repository content.

[Optional in-process JSON adapter](opensearch-setup.md#optional-in-process-json-adapter){ .pm-bookmark #optional-in-process-json-adapter }
[At a glance: SQLite mode versus OpenSearch authority](opensearch-data-model.md#at-a-glance-sqlite-mode-versus-opensearch-authority){ .pm-bookmark #at-a-glance-sqlite-mode-versus-opensearch-authority }
[What the authority mode actually stores](opensearch-data-model.md#what-the-authority-mode-actually-stores){ .pm-bookmark #what-the-authority-mode-actually-stores }
[Prerequisites](opensearch-setup.md#prerequisites){ .pm-bookmark #prerequisites }
[Configuration](opensearch-setup.md#configuration){ .pm-bookmark #configuration }
[Security model](opensearch-setup.md#security-model){ .pm-bookmark #security-model }
[Initialize the index explicitly](opensearch-deploy.md#initialize-the-index-explicitly){ .pm-bookmark #initialize-the-index-explicitly }
[Start the server](opensearch-deploy.md#start-the-server){ .pm-bookmark #start-the-server }
[Verify: handshake, health, CRUD and readback](opensearch-deploy.md#verify-handshake-health-crud-and-readback){ .pm-bookmark #verify-handshake-health-crud-and-readback }
[Tool and lifecycle reference](opensearch-data-model.md#tool-and-lifecycle-reference){ .pm-bookmark #tool-and-lifecycle-reference }
[Retrieval behavior](opensearch-retrieval.md#retrieval-behavior){ .pm-bookmark #retrieval-behavior }
[Storage choice and capacity planning](opensearch-operations.md#storage-choice-and-capacity-planning){ .pm-bookmark #storage-choice-and-capacity-planning }
[Backup, restore and index lifecycle](opensearch-operations.md#backup-restore-and-index-lifecycle){ .pm-bookmark #backup-restore-and-index-lifecycle }
[Troubleshooting](opensearch-operations.md#troubleshooting){ .pm-bookmark #troubleshooting }
[Limitations and migration](opensearch-parity-migration.md#limitations-and-migration){ .pm-bookmark #limitations-and-migration }
[No full SQLite parity](opensearch-parity-migration.md#no-full-sqlite-parity){ .pm-bookmark #no-full-sqlite-parity }
[Public-only operation classification](opensearch-parity-migration.md#public-only-operation-classification){ .pm-bookmark #public-only-operation-classification }
[Same-name schema differences](opensearch-parity-migration.md#same-name-schema-differences){ .pm-bookmark #same-name-schema-differences }
[Hermes capture contracts](opensearch-parity-migration.md#hermes-capture-contracts){ .pm-bookmark #hermes-capture-contracts }
[Exact audit revision metadata](opensearch-parity-migration.md#exact-audit-revision-metadata){ .pm-bookmark #exact-audit-revision-metadata }
[Historical and interval evidence references: parity blocked](opensearch-parity-migration.md#historical-and-interval-evidence-references-parity-blocked){ .pm-bookmark #historical-and-interval-evidence-references-parity-blocked }
[Opt-in current relationship recall](opensearch-retrieval.md#opt-in-current-relationship-recall){ .pm-bookmark #opt-in-current-relationship-recall }
[Opt-in current typo recall](opensearch-retrieval.md#opt-in-current-typo-recall){ .pm-bookmark #opt-in-current-typo-recall }
[Literal BSC associations and sequences](opensearch-retrieval.md#literal-bsc-associations-and-sequences){ .pm-bookmark #literal-bsc-associations-and-sequences }
[Strict policy for linked literal BSC projections](opensearch-retrieval.md#strict-policy-for-linked-literal-bsc-projections){ .pm-bookmark #strict-policy-for-linked-literal-bsc-projections }
[Operator-managed Git documents](opensearch-git.md#operator-managed-git-documents){ .pm-bookmark #operator-managed-git-documents }
[Migration](opensearch-parity-migration.md#migration){ .pm-bookmark #migration }
[Production readiness checklist](opensearch-operations.md#production-readiness-checklist){ .pm-bookmark #production-readiness-checklist }
[Related](opensearch-integrations.md#related){ .pm-bookmark #related }
[Optional candidate queue](opensearch-integrations.md#optional-candidate-queue){ .pm-bookmark #optional-candidate-queue }
[Structured BSC recall](opensearch-integrations.md#structured-bsc-recall){ .pm-bookmark #structured-bsc-recall }
[Optional evidence index](opensearch-integrations.md#optional-evidence-index){ .pm-bookmark #optional-evidence-index }
[Retention](opensearch-integrations.md#retention){ .pm-bookmark #retention }
