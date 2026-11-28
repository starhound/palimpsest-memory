"""Public source operations; normalized connector ingestion stays internal."""

READS = {
    "knowledge_status": (set(), set()),
    "source_accounts": (set(), set()),
    "source_upload_preview": (
        {"filename", "mime_type", "content_b64", "source_id", "expected_generation"},
        {"filename", "mime_type", "content_b64"},
    ),
    "source_disconnect_preview": ({"source_id"}, {"source_id"}),
    "source_account_disconnect_preview": ({"account_id"}, {"account_id"}),
    "source_policy_preview": ({"source_id", "proposed_policy"}, {"source_id", "proposed_policy"}),
    "source_list": (set(), set()),
    "source_inspect": ({"source_id"}, {"source_id"}),
    "source_refresh_history": ({"source_id", "limit"}, {"source_id"}),
    "source_documents": ({"source_id"}, {"source_id"}),
    "source_document": ({"document_id"}, {"document_id"}),
    "source_search": ({"query", "source_id", "limit"}, {"query"}),
    "source_memory_list": ({"state"}, set()),
    "source_graph": (set(), set()),
}
ATOMIC_WRITES = {
    "source_register": ({"provider", "label", "acl"}, set()),
    "source_upload": (
        {"source_id", "expected_generation", "filename", "mime_type", "content_b64"},
        {"source_id", "expected_generation", "filename", "mime_type", "content_b64"},
    ),
    "source_disconnect": ({"source_id"}, {"source_id"}),
    "source_disconnect_apply": (
        {"source_id", "expected_generation", "preview_sha256"},
        {"source_id", "expected_generation", "preview_sha256"},
    ),
    "source_account_disconnect": (
        {"account_id", "preview_sha256"},
        {"account_id", "preview_sha256"},
    ),
    "source_policy_apply": (
        {"source_id", "expected_generation", "preview_sha256", "proposed_policy"},
        {"source_id", "expected_generation", "preview_sha256", "proposed_policy"},
    ),
    "source_acl_update": (
        {"source_id", "acl"},
        {"source_id", "acl"},
    ),
    "source_access_apply": (
        {"source_id", "acl", "expected_generation"},
        {"source_id", "acl", "expected_generation"},
    ),
    "source_memory_propose": (
        {"statement", "evidence", "extractor"},
        {"statement", "evidence"},
    ),
    "source_memory_review": (
        {"proposal_id", "decision", "evidence_hash", "visibility"},
        {"proposal_id", "decision", "evidence_hash"},
    ),
}
CONNECTOR_WRITES = {
    "source_authorization": ({"authorization_id"}, {"authorization_id"}),
    "source_browse": (
        {"account_id", "kind", "repository_selection_id", "parent_selection_id"},
        {"account_id", "kind"},
    ),
    "source_attach": (
        {"account_id", "selection_id", "label", "share_with_workspace"},
        {"account_id", "selection_id"},
    ),
    "source_refresh": (
        {"source_id", "expected_generation"},
        {"source_id", "expected_generation"},
    ),
    "source_authorize": ({"provider"}, {"provider"}),
}
ALL = frozenset(READS) | frozenset(ATOMIC_WRITES) | frozenset(CONNECTOR_WRITES)
RAW = {
    name: (args, required, name not in READS, True)
    for name, (args, required) in (READS | ATOMIC_WRITES | CONNECTOR_WRITES).items()
}


def argument_metadata(argument):
    """Typed public source fields, shared by generated MCP and HTTP tooling."""
    text = argument("string")
    generation = argument("integer", (("minimum", 0),))
    grants = argument(
        "array",
        (
            ("maxItems", 256),
            (
                "items",
                argument(
                    "object",
                    (
                        (
                            "properties",
                            tuple(
                                (name, text)
                                for name in ("agent", "deployment", "workspace")
                            ),
                        ),
                        ("additionalProperties", False),
                    ),
                ),
            ),
        ),
    )
    fields = {
        name: {field: text for field in args}
        for name, (args, _) in (READS | ATOMIC_WRITES | CONNECTOR_WRITES).items()
    }
    source_policy = argument(
        "object",
        (
            ("additionalProperties", False),
            (
                "properties",
                (
                    ("version", argument("integer", (("minimum", 1), ("maximum", 1)))),
                    (
                        "include_prefixes",
                        argument(
                            "array",
                            (("maxItems", 32), ("items", argument("string", (("maxLength", 256),)))),
                        ),
                    ),
                    (
                        "exclude_patterns",
                        argument(
                            "array",
                            (("maxItems", 32), ("items", argument("string", (("maxLength", 256),)))),
                        ),
                    ),
                ),
            ),
            ("required", ("version", "include_prefixes", "exclude_patterns")),
        ),
    )
    for name in ("source_policy_preview", "source_policy_apply"):
        fields[name]["proposed_policy"] = source_policy
    fields["source_policy_apply"]["expected_generation"] = generation
    fields["source_policy_apply"]["preview_sha256"] = argument(
        "string", (("pattern", "^[0-9a-f]{64}$"),)
    )
    for name in ("source_upload", "source_refresh", "source_disconnect_apply"):
        fields[name]["expected_generation"] = generation
    fields["source_upload_preview"]["filename"] = argument(
        "string", (("minLength", 1), ("maxLength", 255))
    )
    fields["source_upload_preview"]["mime_type"] = argument(
        "string", (("maxLength", 200),)
    )
    fields["source_upload_preview"]["content_b64"] = argument(
        "string", (("maxLength", 960_000),)
    )
    fields["source_upload_preview"]["source_id"] = argument(
        "string", (("minLength", 1),)
    )
    fields["source_upload_preview"]["expected_generation"] = generation
    fields["source_access_apply"]["expected_generation"] = generation
    fields["source_search"]["limit"] = argument(
        "integer", (("minimum", 1), ("maximum", 50))
    )
    fields["source_refresh_history"]["limit"] = argument(
        "integer", (("minimum", 1), ("maximum", 20))
    )
    for name in ("source_register", "source_acl_update", "source_access_apply"):
        fields[name]["acl"] = grants
    fields["source_register"]["provider"] = argument("string", (("enum", ("local",)),))
    fields["source_memory_list"]["state"] = argument(
        "string", (("enum", ("pending", "approved", "rejected", "stale", "all")),)
    )
    fields["source_memory_review"]["decision"] = argument(
        "string", (("enum", ("approve", "reject")),)
    )
    fields["source_memory_propose"]["evidence"] = argument(
        "array",
        (
            ("minItems", 1),
            ("maxItems", 20),
            (
                "items",
                argument(
                    "object",
                    (
                        ("properties", (("chunk_id", text),)),
                        ("required", ("chunk_id",)),
                        ("additionalProperties", False),
                    ),
                ),
            ),
        ),
    )
    fields["source_attach"]["share_with_workspace"] = argument("boolean")
    fields["source_memory_review"]["visibility"] = argument(
        "string", (("enum", ("private", "workspace")),)
    )
    return fields
