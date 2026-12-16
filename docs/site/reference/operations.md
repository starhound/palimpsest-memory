# Operation reference

Generated from `contracts.operations.REGISTRY`. These are Service operation names, not a guarantee that every adapter exposes every operation.

Consult deployed MCP discovery for tool names and JSON schemas. Required fields and permissions are only the entry contract; eligibility and state-dependent refusals still apply.

**221 current operations.**

## `attribution_feedback`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `attribution_id`.
- Optional arguments: `factuality`, `note`, `request_id`, `usefulness`.

## `audit_checkpoint`

- Permission: `admin`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `audit_list`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `limit`, `operation`, `since`.

## `audit_verify`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `checkpoint`, `public_key`.

## `backup`

- Permission: `write`; mutating: **true**.
- Principal required: **false**; request replay contract: **false**.
- Required arguments: `destination`, `source`.
- Optional arguments: none.

## `belief_audit`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `fact_id`.
- Optional arguments: none.

## `brain_map`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `query`.
- Optional arguments: `anchor_node`, `include_activity`, `include_bsc`, `limit`, `max_bytes`, `max_edges`, `max_nodes`, `neighborhood_nodes`, `overview_page`.

## `bsc_association_recall`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `relation`, `subject`.
- Optional arguments: `limit`, `prefetch`.

## `bsc_invalidate_projection`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: none.
- Optional arguments: `document_name`, `memory_id`, `projection_id`, `request_id`.

## `bsc_purge_expired`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: none.
- Optional arguments: `request_id`.

## `bsc_put_association`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `relation`, `subject`, `value`.
- Optional arguments: `dimensions`, `expires_at`, `memory_id`, `request_id`, `role`.

## `bsc_put_sequence`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `items`.
- Optional arguments: `dimensions`, `expires_at`, `memory_id`, `request_id`.

## `bsc_query_association`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `candidates`, `relation`, `subject`.
- Optional arguments: `dimensions`, `role`.

## `bsc_query_sequence`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `sequence`.
- Optional arguments: `dimensions`.

## `bsc_rebuild`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `fact_ids`.
- Optional arguments: none.

## `bsc_rebuild_projections`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: none.
- Optional arguments: `request_id`, `scope`.

## `bsc_recover_projections`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: none.
- Optional arguments: `memory_id`, `projection_id`, `request_id`.

## `bsc_sequence_recall`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `episode`.
- Optional arguments: `from_position`, `limit`, `prefetch`.

## `canaries`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `canary_alerts`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `candidate_approve`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `id`.
- Optional arguments: `category`, `request_id`, `source`.

## `candidate_duplicate_dismiss`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `group_id`, `request_id`, `rules_version`.
- Optional arguments: none.

## `candidate_duplicate_groups`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `limit`, `scan_limit`.

## `candidate_enqueue`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `content`, `source`.
- Optional arguments: `agent`, `category`, `deployment`, `expires_at`, `provenance`, `request_id`, `session`, `source_turn_id`.

## `candidate_explain`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: none.

## `candidate_inspect`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: none.

## `candidate_list`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `limit`, `status`.

## `candidate_propose_batch`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `content`, `facts`, `source`.
- Optional arguments: `agent`, `category`, `deployment`, `session`.

## `candidate_reject`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `id`.
- Optional arguments: `error`, `expected_revision`, `request_id`, `review_envelope_sha256`.

## `candidate_retry`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `id`.
- Optional arguments: `request_id`.

## `candidate_review_approve`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `confirmed_content_sha256`, `id`.
- Optional arguments: `category`, `expected_revision`, `request_id`, `review_envelope_sha256`, `source`.

## `candidate_review_preview`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: none.

## `candidate_worker_run`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `limit`, `provider`.

## `capture_consent_history`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `limit`.

## `capture_consent_inspect`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `capture_consent_set`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `denied_categories`, `existing_history`, `expected_version`, `retention`, `source`, `state`.
- Optional arguments: none.

## `clarification_answer`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: `reason`, `request_id`.

## `clarification_defer`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: `due_at`, `reason`, `request_id`.

## `clarification_reopen`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: `reason`, `request_id`.

## `clarification_resolve`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: `reason`, `request_id`.

## `clarifications`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `limit`.

## `code_architecture_preview`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `path`, `snapshot_id`.
- Optional arguments: `limit`.

## `code_architecture_propose`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `manual_statements`, `observation_ids`, `path`, `snapshot_id`.
- Optional arguments: none.

## `code_change_analysis`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `repository`.
- Optional arguments: `base_revision`, `limit`.

## `code_evidence`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `context_lines`, `limit`, `name`, `query`.

## `code_freshness`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `repository`.
- Optional arguments: none.

## `code_graph_walk`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `name`.
- Optional arguments: `depth`, `limit`.

## `code_impact`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `name`.
- Optional arguments: `limit`.

## `code_incoming_calls`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `repository`, `symbol_id`.
- Optional arguments: `depth`, `limit`, `max_bytes`, `offset`, `snapshot`.

## `code_index_repository`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `path`.
- Optional arguments: none.

## `code_index_status`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `path`.
- Optional arguments: none.

## `code_link_memory`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `line`, `memory_id`, `path`, `repository`, `revision`.
- Optional arguments: `relation`.

## `code_memory_links`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `limit`, `memory_id`.

## `code_outgoing_dependencies`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `kinds`, `repository`, `symbol_id`.
- Optional arguments: `depth`, `limit`, `max_bytes`, `offset`, `snapshot`.

## `code_project_overview`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `repository`.
- Optional arguments: `limit`, `max_bytes`.

## `code_references`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `name`.
- Optional arguments: `limit`.

## `code_refresh`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `repository`.
- Optional arguments: none.

## `code_repository_register`

- Permission: `admin`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `alias`, `confirmed`, `expected_revision`, `path`, `request_id`.
- Optional arguments: none.

## `code_repository_unregister`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `confirm`, `path`, `preview_token`.
- Optional arguments: none.

## `code_repository_unregister_preview`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `path`.
- Optional arguments: none.

## `code_review_context`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `base_revision`, `limit`.

## `code_revision_compare`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `from_snapshot_id`, `path`, `to_snapshot_id`.
- Optional arguments: `limit`.

## `code_revision_snapshots`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `path`.
- Optional arguments: `limit`.

## `code_scope_preview`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `path`.
- Optional arguments: none.

## `code_search`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `query`.
- Optional arguments: `limit`.

## `code_symbol`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `name`.
- Optional arguments: `limit`.

## `code_symbol_search`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `repository`.
- Optional arguments: `cursor`, `kind`, `language`, `limit`, `qualified_name_prefix`.

## `code_task_context`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `repository`, `task`.
- Optional arguments: `detail`, `limit`, `max_bytes`.

## `code_untracked_index`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `preview_token`, `repository`, `untracked_paths`.
- Optional arguments: none.

## `code_untracked_preview`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `repository`.
- Optional arguments: `limit`, `offset`, `preview_token`.

## `conflict_explain`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `left`, `right`.
- Optional arguments: none.

## `conflict_history`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `left`, `right`.
- Optional arguments: `limit`.

## `conflict_resolve`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `authority`, `citations`, `confirmed`, `left`, `reason`, `request_id`, `right`, `source_hashes`, `winner`.
- Optional arguments: none.

## `conflict_review`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `limit`.

## `consolidate`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `fact_ids`.
- Optional arguments: `source`.

## `context_packet`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `query`.
- Optional arguments: `as_of`, `budget`, `expansion_policy`, `negative`, `prefetch`.

## `correct`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `content`, `id`, `source`.
- Optional arguments: `request_id`, `t_valid`.

## `correction_batch`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `items`, `source_turn_id`.
- Optional arguments: `confirmed`, `request_id`, `review_hash`.

## `correction_history`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: `limit`.

## `correction_request`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `source_turn_id`.
- Optional arguments: `confirmed`, `request_id`, `review_hash`, `target_id`.

## `credential_create`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `agent`, `deployment`, `role`, `workspace`.
- Optional arguments: none.

## `credential_list`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `credential_revoke`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `credential_id`.
- Optional arguments: none.

## `credential_rotate`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `credential_id`.
- Optional arguments: none.

## `decide`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `action`, `cited_fact_ids`, `outcome_note`.
- Optional arguments: `event_time`, `kind`.

## `doc_sync`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `content_b64`, `expected_revision`, `name`, `sha256`.
- Optional arguments: none.

## `document`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `name`.
- Optional arguments: none.

## `embed_current_memories`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `limit`.
- Optional arguments: `dry_run`, `request_id`.

## `embedding_search`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `query`.
- Optional arguments: `as_of`, `limit`, `prefetch`.

## `engine_settings_read`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `engine_settings_update`

- Permission: `admin`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `changes`, `expected_version`.
- Optional arguments: none.

## `enqueue_clarification`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `question`.
- Optional arguments: `due_at`, `fact_ids`, `links`, `priority`, `reason`, `request_id`.

## `entity_facts`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `name`.
- Optional arguments: none.

## `entity_identity_link`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `canonical_entity_id`, `confirmed`, `mentions`, `request_id`, `review_hash`.
- Optional arguments: none.

## `entity_identity_preview`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `mentions`.
- Optional arguments: none.

## `entity_identity_revoke`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `confirmed`, `link_id`, `reason`, `request_id`.
- Optional arguments: none.

## `episode`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `content`, `kind`.
- Optional arguments: `event_time`, `source`.

## `episodes`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `kind`, `limit`.

## `evaluate`

- Permission: `read`; mutating: **false**.
- Principal required: **false**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `commit`.

## `evidence_append`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `content`, `source`.
- Optional arguments: `memory_ids`, `provenance`, `relation`, `request_id`.

## `evidence_list`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `limit`, `verify`.

## `evidence_verify`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `fact_trust`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `fact_id`.
- Optional arguments: none.

## `filtered_audit`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `category`, `limit`.

## `forget`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `id`.
- Optional arguments: `request_id`.

## `forget_cleanup_process`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `limit`.

## `freshness_policy_apply`

- Permission: `admin`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `proposed_policy`, `review_token`.
- Optional arguments: none.

## `freshness_policy_preview`

- Permission: `admin`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `proposed_policy`.
- Optional arguments: `as_of`, `scan_limit`.

## `freshness_scan`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `as_of`, `limit`.

## `get_uncertainty`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `fact_id`.
- Optional arguments: none.

## `graph_walk`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `fact_id`.
- Optional arguments: `depth`.

## `health`

- Permission: `read`; mutating: **false**.
- Principal required: **false**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `ingest_turn`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `content`, `conversation_id`, `session_id`, `turn_id`.
- Optional arguments: `extractor_version`, `observed_at`, `request_id`, `retention`.

## `inspect`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: none.

## `inspect_context`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `fact_id`, `limit`, `query`.

## `integrity_check`

- Permission: `read`; mutating: **false**.
- Principal required: **false**; request replay contract: **false**.
- Required arguments: `path`.
- Optional arguments: none.

## `intent_route`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `query`.
- Optional arguments: none.

## `knowledge_status`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `learning_feedback`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `attribution_id`, `episode_id`, `factual_confirmation`, `note`, `request_id`, `task_success`, `usefulness`.

## `learning_summary`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `limit`.

## `lifecycle_integrity`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `lifecycle_summary`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `list_facts`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `localize_conflict`

- Permission: `read`; mutating: **false**.
- Principal required: **false**; request replay contract: **false**.
- Required arguments: `content_a`, `content_b`.
- Optional arguments: none.

## `maintenance_report`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `memory_representations`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `fact_ids`.
- Optional arguments: none.

## `merge_agents`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `source_facts`, `target_facts`.
- Optional arguments: none.

## `native_tls_inspect`

- Permission: `admin`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `outcome_feedback`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `episode_id`, `positive`.
- Optional arguments: `magnitude`, `request_id`.

## `plant_canary`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `preference_activate`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: none.

## `preference_expire`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: none.

## `preference_inspect`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: none.

## `preference_list`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `state`.

## `preference_observe`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `content`.
- Optional arguments: `category`, `source`.

## `preference_promote`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: none.

## `prospective_add`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `content`.
- Optional arguments: `due`, `request_id`, `session_id`, `source`.

## `prospective_list`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `as_of`, `due`, `overdue`, `session_id`, `status`.

## `prospective_update`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `id`, `status`.
- Optional arguments: `request_id`, `session_id`.

## `provenance_inspect`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: none.

## `provenance_migrate_imports`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `confirm`, `limit`.
- Optional arguments: `request_id`.

## `provenance_repair`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `id`.
- Optional arguments: `request_id`, `source_hash`, `source_ref`, `source_version`, `user_confirmed`.

## `purge_expired`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `now`.

## `reconsolidate`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `episode_id`.
- Optional arguments: `actor`, `policy_version`, `positive`, `request_id`.

## `reconsolidation_events`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `episode_id`, `limit`.

## `redact`

- Permission: `read`; mutating: **false**.
- Principal required: **false**; request replay contract: **false**.
- Required arguments: `text`.
- Optional arguments: none.

## `rehearse`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `fact_id`.
- Optional arguments: `request_id`, `source`.

## `relay_status`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `remember`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `content`, `source`.
- Optional arguments: `category`, `entities`, `memory_type`, `owner_agent`, `owner_deployment`, `preference_state`, `request_id`, `t_valid`, `visibility`.

## `research_health`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `restore`

- Permission: `write`; mutating: **true**.
- Principal required: **false**; request replay contract: **false**.
- Required arguments: `backup`, `destination`.
- Optional arguments: none.

## `retention_execute`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `confirmed`, `now`, `policy_version`, `preview_hash`, `request_id`.
- Optional arguments: none.

## `retention_preview`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `now`, `policy_version`.

## `retention_receipt`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `request_id`.
- Optional arguments: none.

## `retrieval_attribution`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `query`.
- Optional arguments: `as_of`, `attribution_id`, `event`, `expansion_policy`, `feedback`, `limit`, `negative`, `overlap_end`, `overlap_start`, `prefetch`.

## `retrieval_diagnostics`

- Permission: `diagnostic`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `as_of`, `limit`, `prefetch`, `query`, `scan_limit`.

## `retrieval_policy_compare`

- Permission: `diagnostic`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `left_policy`, `query`, `right_policy`.
- Optional arguments: `as_of`, `candidate_limit`, `limit`, `prefetch`, `sql_step_limit`, `work_limit`.

## `retrieval_policy_rollback_apply`

- Permission: `admin`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `expected_policy_revision`, `review_token`.
- Optional arguments: none.

## `retrieval_policy_rollback_preview`

- Permission: `admin`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `query`, `target_policy`.
- Optional arguments: `as_of`, `candidate_limit`, `limit`, `prefetch`, `sql_step_limit`, `work_limit`.

## `search`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `query`.
- Optional arguments: `as_of`, `diversity_policy`, `expansion_policy`, `limit`, `normalization_policy`, `overlap_end`, `overlap_start`, `prefetch`, `relationship_policy`, `resolve`, `subject_id`, `typo_policy`.

## `search_capabilities`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `search_hybrid`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `query`.
- Optional arguments: `as_of`, `diversity_policy`, `expansion_policy`, `include_evidence_references`, `limit`, `normalization_policy`, `overlap_end`, `overlap_start`, `prefetch`, `relationship_policy`, `resolve`, `subject_id`, `typo_policy`.

## `search_page`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `query`.
- Optional arguments: `as_of`, `cursor`, `expansion_policy`, `limit`, `overlap_end`, `overlap_start`, `prefetch`, `relationship_policy`, `resolve`, `typo_policy`.

## `session_clear`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `session_id`.
- Optional arguments: none.

## `session_close`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `session_id`.
- Optional arguments: none.

## `session_delete`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `session_id`.
- Optional arguments: none.

## `session_expire`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `session_id`.
- Optional arguments: none.

## `session_export`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `session_id`.
- Optional arguments: `limit`.

## `session_export_select`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `session_id`.
- Optional arguments: `include_pins`, `item_ids`, `limit`, `redact_fields`.

## `session_get`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `session_id`.
- Optional arguments: `limit`.

## `session_import`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `document`.
- Optional arguments: `allow_foreign_scope`, `expected_preview_sha256`, `import_as_candidates`, `request_id`, `session_id`.

## `session_import_preview`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `document`.
- Optional arguments: `allow_foreign_scope`, `import_as_candidates`, `request_id`, `session_id`.

## `session_list`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `limit`, `session_id`.

## `session_open`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: none.
- Optional arguments: `request_id`, `session_id`.

## `session_pin`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `content`, `session_id`.
- Optional arguments: none.

## `session_promote`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `session_id`.
- Optional arguments: `content`, `source`.

## `session_put`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `content`, `session_id`.
- Optional arguments: `limit`, `source`.

## `session_signature_verify`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `document`.
- Optional arguments: `signature`.

## `session_unpin`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `content`, `session_id`.
- Optional arguments: none.

## `set_retention`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `expires_at`, `fact_id`.
- Optional arguments: `policy`.

## `set_uncertainty`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `confidence`, `fact_id`.
- Optional arguments: `reason`.

## `source_access_apply`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `acl`, `expected_generation`, `source_id`.
- Optional arguments: none.

## `source_account_disconnect`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `account_id`, `preview_sha256`.
- Optional arguments: none.

## `source_account_disconnect_preview`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `account_id`.
- Optional arguments: none.

## `source_accounts`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `source_acl_update`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `acl`, `source_id`.
- Optional arguments: none.

## `source_attach`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `account_id`, `selection_id`.
- Optional arguments: `label`, `share_with_workspace`.

## `source_authorization`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `authorization_id`.
- Optional arguments: none.

## `source_authorize`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `provider`.
- Optional arguments: none.

## `source_browse`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `account_id`, `kind`.
- Optional arguments: `parent_selection_id`, `repository_selection_id`.

## `source_disconnect`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `source_id`.
- Optional arguments: none.

## `source_disconnect_apply`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `expected_generation`, `preview_sha256`, `source_id`.
- Optional arguments: none.

## `source_disconnect_preview`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `source_id`.
- Optional arguments: none.

## `source_document`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `document_id`.
- Optional arguments: none.

## `source_documents`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `source_id`.
- Optional arguments: none.

## `source_graph`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `source_inspect`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `source_id`.
- Optional arguments: none.

## `source_list`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `source_memory_list`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `state`.

## `source_memory_propose`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `evidence`, `statement`.
- Optional arguments: `extractor`.

## `source_memory_review`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `decision`, `evidence_hash`, `proposal_id`.
- Optional arguments: `visibility`.

## `source_policy_apply`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `expected_generation`, `preview_sha256`, `proposed_policy`, `source_id`.
- Optional arguments: none.

## `source_policy_preview`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `proposed_policy`, `source_id`.
- Optional arguments: none.

## `source_refresh`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `expected_generation`, `source_id`.
- Optional arguments: none.

## `source_refresh_history`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `source_id`.
- Optional arguments: `limit`.

## `source_register`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: `acl`, `label`, `provider`.

## `source_search`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `query`.
- Optional arguments: `limit`, `source_id`.

## `source_upload`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `content_b64`, `expected_generation`, `filename`, `mime_type`, `source_id`.
- Optional arguments: none.

## `source_upload_preview`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `content_b64`, `filename`, `mime_type`.
- Optional arguments: `expected_generation`, `source_id`.

## `stale_inspect`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: none.

## `stale_revalidate`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `id`.
- Optional arguments: `request_id`, `source_hash`, `source_ref`, `source_version`.

## `stale_revalidation_events`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`.
- Optional arguments: `limit`.

## `temporal_normalize`

- Permission: `read`; mutating: **false**.
- Principal required: **false**; request replay contract: **false**.
- Required arguments: `value`.
- Optional arguments: `now`, `timezone`.

## `trace_status`

- Permission: `read`; mutating: **false**.
- Principal required: **false**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `update_preference`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `id`, `state`.
- Optional arguments: none.

## `usefulness_feedback`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `attribution_id`.
- Optional arguments: `factuality`, `note`, `request_id`, `usefulness`.

## `workflow_create`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **true**.
- Required arguments: `name`, `steps`.
- Optional arguments: `request_id`.

## `workflow_list`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: none.
- Optional arguments: none.

## `working_memory_add`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `content`, `session_id`.
- Optional arguments: `limit`, `source`.

## `working_memory_clear`

- Permission: `write`; mutating: **true**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `session_id`.
- Optional arguments: none.

## `working_memory_get`

- Permission: `read`; mutating: **false**.
- Principal required: **true**; request replay contract: **false**.
- Required arguments: `session_id`.
- Optional arguments: `limit`.
