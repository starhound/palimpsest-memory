# Session handoff validation

Session handoffs carry untrusted working-session text. A matching SHA-256 detects inconsistency against the hashed body; anyone who can change the body can compute a new hash. It does not establish origin or authority. Imports remain scoped to the authenticated Store and create working items or reviewable candidates, never durable facts automatically. This is a session export/import format, not the [native Hermes final model-request boundary](agents.md#native-bsc-results-at-the-final-request-boundary).

## Reproduce the contract

From the repository root, use the `audit` extra for signature tests and the [development test environment](development.md#contributing) for transport coverage:

```bash
PYTHONPATH=. python -m unittest tests.test_session_handoff tests.test_session_handoff_boundaries tests.test_session_export_selection tests.test_handoff_signatures -v
```

On public base `1466823` with Python 3.14.4, these four modules reported 32 passes with no skips. The fixtures use disposable Stores, synthetic text and test-only keys. Inspect positive selection and replay, refusals, and readback separately: a preview is not an import; a validated hash or signature is not import permission; a candidate identifier is not a recalled fact. Check that replay returns the original candidate IDs without creating more, and that refused or late-failed requests leave no partial batch. These tests do not certify anyone's signing setup, transmission confidentiality, installed-client behavior or human handoff quality.

## Version 1 admission

JSON strings and bytes must be valid bounded UTF-8 with no duplicate object keys or nonfinite numbers. Boolean and floating versions are refused. Direct mapping inputs are checked for serializable finite data too. Encoding/parse failures use fixed `HandoffError` messages without rejected input excerpts.

The envelope, scope, session and item field sets are exact. Each item requires a sequential integer `seq` starting at one, text/source/timestamp fields and a boolean `pinned` value. Unknown extension fields are refused instead of silently copied; negotiate a new format version rather than treating a hash-consistent extra field as trusted metadata.

Session status must be open or closed. Creation timestamps must parse; open sessions have no closure timestamp, and closed sessions require closure at or after creation. Existing timestamp parsing supports legacy SQLite timestamps and compact UTC offsets. These checks do not authenticate the source's claimed times.

Namespace and workspace strings are nonblank, control-free and at most 200 characters. Source fields are nonblank, control-free and at most 4,096 characters. Import request IDs are nonblank, control-free strings of at most 200 characters. Validation precedes session/candidate mutations. Payload text remains untrusted content, not executable instructions.

## Selection and replay

Export responses include `available_item_count` and `truncated` alongside `item_count`; these response fields do not change the version-1 hashed body. Selection is still bounded by the requested limit, not a full session archive. Counts reflect reads made during export and are not a cross-process concurrency snapshot guarantee.

Candidate imports honor explicit request IDs. The stored request payload binds mode, document hash, destination scope, target label and importing actor. Exact replay returns original candidate identifiers without reenqueuing; changed document, target or actor under the same key conflicts. Consent is rechecked before replay. Candidate creation and request persistence share one transaction; late failure leaves neither a partial new batch nor a success ledger. Without an explicit request ID, existing per-item actor/document-derived replay remains supported.

The candidate target label binds idempotency; it does not open a working session or widen scope. Candidate approval remains a separate authenticated action. The regression suite uses disposable real Stores and exported documents; no live memories were modified to establish these behaviors.

## Select and redact before export

`session_export_select` is a read-only export preview. An omitted `item_ids` selects eligible items in the bounded window; an explicit empty array exports no items. Select exact working-memory IDs to keep only those items. Pins are excluded until `include_pins` is explicitly enabled, and pin membership never grants access to a private item. The caller’s current namespace, workspace, visibility and source-access checks still apply. Unknown IDs do not reveal item content.

Use `redact_fields` to replace entire `content`, `source`, or `pinned` fields before hashing. This is explicit field redaction, not automatic secret detection. The self-contained document retains the supported v1 handoff format and receives a new SHA-256 over the resulting redacted body. Its hash verifies integrity, not identity or authentication. Exporting creates no facts and performs no import.

```sh
python -m palimpsest.cli --db /path/to/memory.sqlite3 \
  --namespace team --workspace work session-export-select session-1 \
  --item-ids '["working-memory-id"]' --redact-fields '["source"]'
```

The CLI uses the existing operator-local scope boundary and opens an already initialized database read-only; authenticated MCP and HTTP requests use their server-bound caller. The manifest reports only counts for inaccessible items, excluded pins, unselected items, scan-window omissions and item-limit omissions, plus redacted field names/counts. It never includes the omitted content or rejected selectors. Scanning retains at most 1,000 working items; oversized or invalid item fields are omitted, and the final encoded handoff cannot exceed 262,144 bytes. Empty exports are valid. Unsupported handoff versions remain refused on import.

## Optional detached signatures

A handoff’s SHA-256 remains an integrity check. `session_signature_verify` can additionally verify a detached **Ed25519** signature, using public keys configured by the operator in `PALIMPSEST_HANDOFF_TRUST_KEYS`. Neither an envelope nor a request can supply trusted keys. The engine never loads a private signing key. The `audit` extra provides Ed25519 verification.

The detached envelope has exactly `format: "palimpsest-session-signature"`, integer `version: 1`, `canonical_payload: "session-handoff-canonical-v1"`, `algorithm: "Ed25519"`, a `key_id`, and `signature_b64`. The key ID is lowercase SHA-256 of the 32-byte raw Ed25519 public key. Sign these exact bytes externally: the UTF-8/ASCII prefix `palimpsest-session-handoff-signature-v1` followed by a zero byte, then the complete validated handoff document **including its sha256 field**, serialized as UTF-8 JSON with sorted keys, separators `,` and `:`, and `ensure_ascii=False`. Arrays retain their order. Other algorithms, canonical versions, extra envelope fields and unsupported handoff versions are refused.

The operator trust file has `format: "palimpsest-handoff-trust"`, integer `version: 1`, and a `keys` object mapping each key ID to `{ "algorithm": "Ed25519", "public_key_b64": "RAW_PUBLIC_KEY_BASE64", "revoked": false }`. It contains only public keys. The regular file and its containing directory must belong to the service account or root and must not be group/world writable; final-file symlinks are refused. At most 64 keys and 65,536 encoded bytes are admitted. Set `revoked: true` to revoke a key; verification rereads the operator file on every call. The feature does not activate a signing configuration.

```sh
python -m palimpsest.cli session-signature-verify handoff.json --signature signature.json
```

This CLI command opens no database. Its content-free result is `configured_key_signature_valid` for an accepted configured key, or `unsigned_untrusted` when no signature is supplied. A missing, revoked or unknown key, altered payload, invalid signature or unavailable configuration is refused. The verification result is **not an import authorization token**. Import the original handoff through the existing scope, consent and replay checks; signatures never grant foreign-scope access, memory promotion, or authority to overwrite a session. An unsigned import remains explicitly untrusted input, and repeated verification does not authorize repeated mutations.
