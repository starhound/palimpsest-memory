#!/usr/bin/env python3
"""Human CLI over the same Service boundary as MCP."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from palimpsest.service import Service
from palimpsest.store import Store  # noqa: F401 - retained import seam for embedders/tests


def build_parser():
    from palimpsest.search_capabilities import compatibility_help

    ap = argparse.ArgumentParser(prog="palimpsest")
    ap.add_argument(
        "--db", default=str(Path.home() / ".local/share/palimpsest/memory.sqlite3")
    )
    ap.add_argument("--namespace", default="cloud-hermes/default")
    ap.add_argument("--workspace", default="global")
    sub = ap.add_subparsers(dest="op", required=True)
    p = sub.add_parser(
        "session-signature-verify",
        help="Verify a detached handoff signature using configured operator public keys; no database",
    )
    p.add_argument("document", help="Path to a bounded handoff JSON file")
    p.add_argument(
        "--signature",
        help="Path to the detached signature JSON; absent means unsigned untrusted input",
    )
    p = sub.add_parser(
        "session-export-select",
        help="Preview a selected, field-redacted session handoff without writes",
    )
    p.add_argument("session_id")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--item-ids", type=json.loads, help="JSON item ID array; [] exports no items")
    p.add_argument("--redact-fields", type=json.loads, help="JSON array of content, source and/or pinned")
    p.add_argument("--include-pins", action="store_true")
    sub.add_parser(
        "search-capabilities",
        help="Read offline structural policy compatibility; no database/provider access",
    )
    p = sub.add_parser(
        "service-mode-read",
        help="Read authenticated operator service-mode configuration",
    )
    p.add_argument("--token", default=os.environ.get("PALIMPSEST_TOKEN", ""))
    p = sub.add_parser(
        "service-mode-configure", help="Set operator mode; restart required"
    )
    p.add_argument("--token", default=os.environ.get("PALIMPSEST_TOKEN", ""))
    p.add_argument(
        "--desired-mode", choices=["normal", "degraded_read_only"], required=True
    )
    p.add_argument("--reason", required=True)
    p.add_argument("--expected-revision", type=int, required=True)
    p = sub.add_parser(
        "freshness-policy-preview",
        help="Inspect freshness rule overlaps offline; no database/provider access",
    )
    p.add_argument(
        "--policy",
        type=json.loads,
        required=True,
        help="Explicit freshness policy JSON; does not activate it",
    )
    p = sub.add_parser(
        "ingest-turn",
        help="Capture explicit source evidence as a pending candidate; never auto-approve",
    )
    for field in ("conversation_id", "session_id", "turn_id", "content"):
        p.add_argument(field)
    p.add_argument("--observed-at")
    p.add_argument("--retention", choices=["durable"], default="durable")
    p.add_argument("--extractor-version", default="explicit-v1")
    p.add_argument("--request-id")
    p = sub.add_parser(
        "candidate-list", help="Read pending candidates for explicit local review"
    )
    p.add_argument("--status", default="pending")
    p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("candidate-inspect")
    p.add_argument("id")
    p = sub.add_parser(
        "candidate-approve",
        help="Explicitly promote one reviewed receipt-bound candidate",
    )
    p.add_argument("id")
    p.add_argument("--source")
    p.add_argument("--category")
    p.add_argument("--request-id")
    p = sub.add_parser(
        "candidate-reject",
        help="Explicitly reject a reviewed candidate without promotion",
    )
    p.add_argument("id")
    p.add_argument("--error", default="")
    p.add_argument("--request-id")
    p = sub.add_parser("candidate-explain")
    p.add_argument("id")
    p = sub.add_parser("candidate-duplicate-groups")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--scan-limit", type=int, default=200)
    sub.add_parser("capture-consent-inspect")
    p = sub.add_parser("capture-consent-history")
    p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("capture-consent-set")
    p.add_argument("--state", choices=["active", "paused", "revoked"], required=True)
    p.add_argument(
        "--denied-category", dest="denied_categories", action="append", default=[]
    )
    p.add_argument("--retention", choices=["durable", "no_capture"], required=True)
    p.add_argument(
        "--existing-history", choices=["retain", "separate_erasure"], required=True
    )
    p.add_argument("--source", required=True)
    p.add_argument("--expected-version", type=int, required=True)
    p = sub.add_parser("remember")
    p.add_argument("content")
    p.add_argument("--source", required=True)
    p.add_argument("--category", default="general")
    p = sub.add_parser(
        'entity-identity-preview',
        help='Read exact visible source mentions before explicit identity review',
    )
    p.add_argument('--mentions', type=json.loads, required=True)
    p = sub.add_parser(
        'entity-identity-link',
        help='Explicitly link reviewed source mentions using a current preview hash',
    )
    p.add_argument('--mentions', type=json.loads, required=True)
    p.add_argument('--canonical-entity-id', required=True)
    p.add_argument('--review-hash', required=True)
    p.add_argument('--request-id', required=True)
    p.add_argument('--confirmed', action='store_true')
    p = sub.add_parser('entity-identity-revoke', help='Revoke one reviewed entity link')
    p.add_argument('--link-id', required=True)
    p.add_argument('--reason', required=True)
    p.add_argument('--request-id', required=True)
    p.add_argument('--confirmed', action='store_true')
    p = sub.add_parser("search", epilog=compatibility_help("search"))
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--as-of")
    p.add_argument("--overlap-start")
    p.add_argument("--overlap-end")
    p.add_argument(
        "--relationship-policy",
        type=json.loads,
        help="Opt-in bounded relationship policy JSON; no interval joins",
    )
    p.add_argument('--subject-id', help="Select one visible direct subject candidate before relationship expansion")
    p = sub.add_parser(
        "search-hybrid",
        help="Read native BSC hybrid evidence from an existing local database",
        epilog=compatibility_help("search_hybrid"),
    )
    p.add_argument("query")
    p.add_argument("--limit", type=int, choices=range(1, 21), default=5)
    p.add_argument("--prefetch", action="store_true")
    p.add_argument("--as-of")
    p.add_argument('--subject-id', help="Select one visible direct subject candidate before relationship expansion")
    p = sub.add_parser("temporal-normalize")
    p.add_argument("value")
    p.add_argument("--now")
    p.add_argument("--timezone")
    p = sub.add_parser("search-page", epilog=compatibility_help("search_page"))
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--cursor")
    p.add_argument("--as-of")
    p.add_argument("--prefetch", action="store_true")
    p = sub.add_parser("correct")
    p.add_argument("id")
    p.add_argument("content")
    p.add_argument("--source", required=True)
    p.add_argument("--t-valid")
    p.add_argument("--request-id")
    p = sub.add_parser("correction_history")
    p.add_argument("id")
    p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("correction-request")
    p.add_argument("source_turn_id")
    p.add_argument("--target-id")
    p.add_argument("--review-hash")
    p.add_argument("--request-id")
    p.add_argument("--confirmed", action="store_true")
    p = sub.add_parser("forget")
    p.add_argument("id")
    p.add_argument("--request-id")
    p = sub.add_parser("forget-cleanup-process")
    p.add_argument("--limit", type=int, default=100)
    p = sub.add_parser("retention-preview")
    p.add_argument("--now")
    p.add_argument("--policy-version", default="retention-purge-v1")
    p = sub.add_parser("retention-execute")
    p.add_argument("--now", required=True)
    p.add_argument("--policy-version", required=True)
    p.add_argument("--preview-hash", required=True)
    p.add_argument("--request-id", required=True)
    p.add_argument("--confirmed", action="store_true")
    p = sub.add_parser("retention-receipt")
    p.add_argument("--request-id", required=True)
    p.add_argument(
        "--authority-endpoint",
        help="Read from an explicit loopback OpenSearch MCP URL instead of the local database",
    )
    p = sub.add_parser("inspect")
    p.add_argument("id")
    p = sub.add_parser("provenance-inspect")
    p.add_argument("id")
    p = sub.add_parser("provenance-repair")
    p.add_argument("id")
    p.add_argument("--source-ref")
    p.add_argument("--source-hash")
    p.add_argument("--source-version")
    p.add_argument("--user-confirmed", action="store_true")
    p.add_argument("--request-id")
    p = sub.add_parser("bsc-sequence-recall")
    p.add_argument("--from-position", type=int, default=0)
    p.add_argument("episode")
    p.add_argument("--limit", type=int, default=32)
    p.add_argument("--prefetch", action="store_true")
    p = sub.add_parser("bsc-association-recall")
    p.add_argument("subject")
    p.add_argument("relation")
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--prefetch", action="store_true")
    p = sub.add_parser("bsc-rebuild")
    p.add_argument("fact_ids", nargs="+")
    p = sub.add_parser("bsc-put-association")
    p.add_argument("subject")
    p.add_argument("relation")
    p.add_argument("value")
    p.add_argument("--role")
    p.add_argument("--memory-id")
    p.add_argument("--dimensions", type=int, default=8192)
    p.add_argument("--expires-at")
    p.add_argument("--request-id")
    p = sub.add_parser("bsc-query-association")
    p.add_argument("subject")
    p.add_argument("relation")
    p.add_argument("--candidates", nargs="+", required=True)
    p.add_argument("--role")
    p.add_argument("--dimensions", type=int, default=8192)
    p = sub.add_parser("bsc-put-sequence")
    p.add_argument("items", nargs="+")
    p.add_argument("--memory-id")
    p.add_argument("--dimensions", type=int, default=8192)
    p.add_argument("--expires-at")
    p.add_argument("--request-id")
    p = sub.add_parser("bsc-query-sequence")
    p.add_argument("sequence", nargs="+")
    p.add_argument("--dimensions", type=int, default=8192)
    p = sub.add_parser("bsc-invalidate-projection")
    p.add_argument("--projection-id")
    p.add_argument("--memory-id")
    p.add_argument("--document-name")
    p.add_argument("--request-id")
    p = sub.add_parser("bsc-rebuild-projections")
    p.add_argument("--scope")
    p.add_argument("--request-id")
    p = sub.add_parser("bsc-purge-expired")
    p.add_argument("--request-id")
    p = sub.add_parser("bsc-recover-projections")
    p.add_argument("--projection-id")
    p.add_argument("--memory-id")
    p.add_argument("--request-id")
    p = sub.add_parser(
        "operator-bundle",
        help="Export content-free incident JSON from an existing local DB; explicit local admin consent required",
    )
    p.add_argument(
        "--trusted-local-admin-consent",
        action="store_true",
        required=True,
        help="Assert authorized local filesystem administration and consent to export aggregate diagnostics",
    )
    sub.add_parser("health")
    sub.add_parser("lifecycle-integrity")
    p = sub.add_parser(
        "opensearch-drift-audit",
        help="Read a bounded OpenSearch materialization sample; no repair or backfill",
    )
    p.add_argument("--sample-limit", type=int, default=50)
    p.add_argument(
        "--trusted-local-admin-consent",
        action="store_true",
        required=True,
        help="Assert authorized local filesystem administration for this read-only audit",
    )
    p = sub.add_parser("retrieval-diagnostics")
    p.add_argument("--scan-limit", type=int, default=200)
    p.add_argument(
        "--query", help="Bounded direct-FTS policy sample; omit for scoped inventory"
    )
    p.add_argument(
        "--limit",
        type=int,
        default=5,
        help="Selection limit within the diagnostic sample",
    )
    p.add_argument("--prefetch", action="store_true")
    p.add_argument("--as-of")
    p.add_argument(
        "--trusted-local-diagnostics",
        action="store_true",
        help="Explicitly trust local operator DB access; writes strict access audit only",
    )
    p = sub.add_parser("evaluate")
    p.add_argument("--commit")
    p = sub.add_parser("backup")
    p.add_argument("source")
    p.add_argument("destination")
    p = sub.add_parser("restore")
    p.add_argument("source")
    p.add_argument("destination")
    p = sub.add_parser("integrity-check")
    p.add_argument("path")
    p = sub.add_parser("code_index_repository")
    p.add_argument("path")
    p = sub.add_parser(
        "code_scope_preview", help="Preview bounded tracked-file scope without indexing"
    )
    p.add_argument("path")
    p = sub.add_parser("code_untracked_preview", help="Informational preview of safe untracked paths (does not authorize a later CLI process)")
    p.add_argument("repository")
    p = sub.add_parser("code_untracked_index", help="Review and explicitly index selected untracked paths in one CLI process")
    p.add_argument("repository"); p.add_argument("--untracked-path", action="append", required=True, dest="untracked_paths")
    p.add_argument("--confirm", action="store_true", help="Confirm these exact paths against the fresh in-process preview")
    p = sub.add_parser("code_project_overview"); p.add_argument("repository"); p.add_argument("--limit",type=int,default=10); p.add_argument("--max-bytes",type=int,default=6000)
    p = sub.add_parser("code_task_context"); p.add_argument("repository"); p.add_argument("task"); p.add_argument("--limit",type=int,default=10); p.add_argument("--max-bytes",type=int,default=12000); p.add_argument("--detail",choices=["compact","expanded"],default="compact")
    for op in ("code_freshness","code_refresh"):
        p=sub.add_parser(op); p.add_argument("repository")
    p=sub.add_parser("code_change_analysis"); p.add_argument("repository"); p.add_argument("--base-revision",default="HEAD"); p.add_argument("--limit",type=int,default=20)
    return ap


def payload_for(args):
    if args.op == 'session-export-select':
        return {
            key: getattr(args, key)
            for key in ('session_id', 'limit', 'item_ids', 'redact_fields', 'include_pins')
        }
    if args.op == "service-mode-read":
        return {}
    if args.op == "service-mode-configure":
        return {
            "desired_mode": args.desired_mode,
            "reason": args.reason,
            "expected_revision": args.expected_revision,
        }
    if args.op == "ingest-turn":
        return {
            k: getattr(args, k)
            for k in (
                "conversation_id",
                "session_id",
                "turn_id",
                "content",
                "observed_at",
                "retention",
                "extractor_version",
                "request_id",
            )
        }
    if args.op == "retrieval-diagnostics":
        return {
            k: getattr(args, k)
            for k in ("scan_limit", "prefetch", "as_of", "query", "limit")
        }
    if args.op == "correction-request":
        return {
            k: getattr(args, k)
            for k in (
                "source_turn_id",
                "target_id",
                "confirmed",
                "review_hash",
                "request_id",
            )
        }
    if args.op == "candidate-list":
        return {"status": args.status, "limit": args.limit}
    if args.op == "candidate-reject":
        return {k: getattr(args, k) for k in ("id", "error", "request_id")}
    if args.op == "candidate-approve":
        return {
            k: getattr(args, k)
            for k in ("id", "source", "category", "request_id")
            if getattr(args, k) is not None
        }
    if args.op in {"candidate-inspect", "candidate-explain"}:
        return {"id": args.id}
    if args.op == "candidate-duplicate-groups":
        return {"limit": args.limit, "scan_limit": args.scan_limit}
    if args.op == "capture-consent-set":
        return {
            k: getattr(args, k)
            for k in (
                "state",
                "denied_categories",
                "retention",
                "existing_history",
                "source",
                "expected_version",
            )
        }
    if args.op == "capture-consent-history":
        return {"limit": args.limit}
    if args.op == "bsc-sequence-recall":
        return {
            k: getattr(args, k)
            for k in ("episode", "limit", "prefetch", "from_position")
        }
    if args.op == "bsc-association-recall":
        return {
            k: getattr(args, k) for k in ("subject", "relation", "limit", "prefetch")
        }
    if args.op == "bsc-rebuild":
        return {"fact_ids": args.fact_ids}
    if args.op == "bsc-put-association":
        return {
            k: getattr(args, k)
            for k in ("subject", "relation", "value", "role", "memory_id", "dimensions", "expires_at", "request_id")
            if getattr(args, k) is not None
        }
    if args.op == "bsc-query-association":
        return {
            k: getattr(args, k)
            for k in ("subject", "relation", "candidates", "role", "dimensions")
            if getattr(args, k) is not None
        }
    if args.op == "bsc-put-sequence":
        return {
            k: getattr(args, k)
            for k in ("items", "memory_id", "dimensions", "expires_at", "request_id")
            if getattr(args, k) is not None
        }
    if args.op == "bsc-query-sequence":
        return {
            k: getattr(args, k)
            for k in ("sequence", "dimensions")
            if getattr(args, k) is not None
        }
    if args.op == "bsc-invalidate-projection":
        return {
            k: getattr(args, k)
            for k in ("projection_id", "memory_id", "document_name", "request_id")
            if getattr(args, k) is not None
        }
    if args.op == "bsc-rebuild-projections":
        return {
            k: getattr(args, k)
            for k in ("scope", "request_id")
            if getattr(args, k) is not None
        }
    if args.op == "bsc-purge-expired":
        return {
            k: getattr(args, k)
            for k in ("request_id",)
            if getattr(args, k) is not None
        }
    if args.op == "bsc-recover-projections":
        return {
            k: getattr(args, k)
            for k in ("projection_id", "memory_id", "request_id")
            if getattr(args, k) is not None
        }
    if args.op == "remember":
        return {
            "content": args.content,
            "source": args.source,
            "category": args.category,
        }
    if args.op == "search":
        return {
            "query": args.query,
            "limit": args.limit,
            "as_of": args.as_of,
            **({"subject_id": args.subject_id} if args.subject_id is not None else {}),
            **(
                {"relationship_policy": args.relationship_policy}
                if args.relationship_policy is not None
                else {}
            ),
            **{
                k: getattr(args, k)
                for k in ("overlap_start", "overlap_end")
                if getattr(args, k) is not None
            },
        }
    if args.op == "search-hybrid":
        return {
            k: getattr(args, k)
            for k in ("query", "limit", "prefetch", "as_of", "subject_id")
            if getattr(args, k) is not None
        }
    if args.op == 'entity-identity-preview':
        return {'mentions': args.mentions}
    if args.op == 'entity-identity-link':
        return {
            k: getattr(args, k)
            for k in ('mentions', 'canonical_entity_id', 'review_hash', 'confirmed', 'request_id')
        }
    if args.op == 'entity-identity-revoke':
        return {
            k: getattr(args, k)
            for k in ('link_id', 'reason', 'confirmed', 'request_id')
        }
    if args.op == "temporal-normalize":
        return {k: getattr(args, k) for k in ("value", "now", "timezone")}
    if args.op == "search-page":
        return {
            k: getattr(args, k)
            for k in ("query", "limit", "cursor", "as_of", "prefetch")
        }
    if args.op == "correct":
        return {
            "id": args.id,
            "content": args.content,
            "source": args.source,
            "t_valid": args.t_valid,
            "request_id": args.request_id,
        }
    if args.op == "correction_history":
        return {"id": args.id, "limit": args.limit}
    if args.op == "forget":
        return {"id": args.id, "request_id": args.request_id}
    if args.op == "forget-cleanup-process":
        return {"limit": args.limit}
    if args.op == "retention-preview":
        return {"now": args.now, "policy_version": args.policy_version}
    if args.op == "retention-execute":
        return {
            k: getattr(args, k)
            for k in (
                "now",
                "policy_version",
                "preview_hash",
                "request_id",
                "confirmed",
            )
        }
    if args.op == "retention-receipt":
        return {"request_id": args.request_id}
    if args.op in ("inspect", "provenance-inspect"):
        return {"id": args.id}
    if args.op == "provenance-repair":
        return {"id":args.id,"source_ref":args.source_ref,"source_hash":args.source_hash,"source_version":args.source_version,"user_confirmed":args.user_confirmed,"request_id":args.request_id}
    if args.op == "evaluate": return {"commit": args.commit} if args.commit else {}
    if args.op == "backup": return {"source": args.source, "destination": args.destination}
    if args.op == "restore": return {"backup": args.source, "destination": args.destination}
    if args.op == "integrity-check": return {"path": args.path}
    if args.op == "code_index_repository": return {"path":args.path}
    if args.op == "code_scope_preview": return {"path":args.path}
    if args.op == "code_untracked_preview": return {"repository":args.repository}
    if args.op == "code_untracked_index": return {"repository":args.repository,"untracked_paths":args.untracked_paths}
    if args.op == "code_project_overview": return {"repository":args.repository,"limit":args.limit,"max_bytes":args.max_bytes}
    if args.op == "code_task_context": return {"repository":args.repository,"task":args.task,"limit":args.limit,"max_bytes":args.max_bytes,"detail":args.detail}
    if args.op in ("code_freshness","code_refresh"): return {"repository":args.repository}
    if args.op == "code_change_analysis": return {"repository":args.repository,"base_revision":args.base_revision,"limit":args.limit}
    return {}


def _validate_authority_retention_receipt(receipt, namespace, workspace, request_id):
    from palimpsest.opensearch_authority import (
        _ID,
        _RETENTION_BATCH_MAX,
        _RETENTION_VERSION,
    )
    from palimpsest.temporal import aware_timestamp

    if (receipt.keys() != {'contract_version', 'scope', 'request_id', 'status', 'counts',
                          'receipt_digest', 'receipts'}
            or receipt['contract_version'] != _RETENTION_VERSION
            or receipt['scope'] != {'namespace': namespace, 'workspace': workspace}
            or receipt['request_id'] != request_id):
        raise ValueError('invalid retention receipt')
    counts, rows = receipt['counts'], receipt['receipts']
    if (not isinstance(counts, dict) or counts.keys() != {'tombstoned', 'expected'}
            or not isinstance(rows, list) or len(rows) > _RETENTION_BATCH_MAX
            or type(counts['tombstoned']) is not int or counts['tombstoned'] != len(rows)):
        raise ValueError('invalid retention receipt counts')
    expected, digest = counts['expected'], receipt['receipt_digest']
    if not rows:
        if expected is not None or digest is not None or receipt['status'] != 'not_found':
            raise ValueError('invalid empty retention receipt')
        return
    if (type(expected) is not int or not len(rows) <= expected <= _RETENTION_BATCH_MAX
            or not isinstance(digest, str) or len(digest) != 64 or not _ID.fullmatch(digest)
            or receipt['status'] != ('applied' if len(rows) == expected else 'partial')):
        raise ValueError('invalid retention receipt binding')
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != {'id', 'revision', 'expires_at'}
                or not isinstance(row['id'], str) or not _ID.fullmatch(row['id']) or row['id'] in seen
                or type(row['revision']) is not int or row['revision'] < 1):
            raise ValueError('invalid retention receipt row')
        aware_timestamp(row['expires_at'], 'expires_at')
        seen.add(row['id'])


def main():
    if sys.argv[1:2] in (['setup'], ['migrate']):
        from .installer import main as manage
        return manage(sys.argv[1:])
    parser = build_parser()
    args = parser.parse_args()
    if args.op == "retention-receipt" and args.authority_endpoint is not None:
        from palimpsest.authority_client import AuthorityClient, AuthorityClientError

        try:
            client = AuthorityClient(
                args.authority_endpoint, args.namespace, args.workspace,
                read_token=os.environ.get("PALIMPSEST_OPENSEARCH_AUTHORITY_READ_TOKEN", ""),
            )
            client.health()  # Verify exact authority scope and dedicated read role first.
            out = client.retention_receipt(args.request_id)
            _validate_authority_retention_receipt(out, args.namespace, args.workspace, args.request_id)
        except (AuthorityClientError, ValueError):
            sys.exit("error: OpenSearch retention receipt unavailable or unconfirmed")
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    if args.op == "session-signature-verify":
        from palimpsest.handoff_signatures import read_input, verify
        try:
            out = verify(read_input(args.document, 262144),
                         read_input(args.signature, 2048) if args.signature else None)
        except (ValueError, OSError):
            parser.error("handoff signature input unavailable or invalid; no authority granted")
        print(json.dumps(out, indent=2))
        return
    if args.op == "code_scope_preview":
        from palimpsest.code_index import CodeIndex

        out = CodeIndex.filesystem_scope_preview(args.path)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    if args.op == "code_untracked_preview":
        from palimpsest.code_index import CodeIndex
        try:
            out = CodeIndex.filesystem_untracked_preview(args.repository)
        except (
            ValueError,
            OSError,
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
        ) as exc:
            sys.exit(f"error: {exc}")
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    if args.op == "freshness-policy-preview":
        from palimpsest.freshness import FreshnessPolicy

        try:
            out = FreshnessPolicy(args.policy).preview()
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    if args.op == "operator-bundle":
        from palimpsest.operator_diagnostics import bundle

        out = bundle(
            args.db, trusted_local_admin_consent=args.trusted_local_admin_consent
        )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        if out["status"] != "complete":
            sys.exit(2)
        return
    if args.op == "search-capabilities":
        from palimpsest.search_capabilities import capabilities

        print(json.dumps(capabilities(), indent=2, ensure_ascii=False))
        return
    if args.op in {"backup", "restore"}:
        from palimpsest.recovery import refuse_legacy_recovery

        try:
            refuse_legacy_recovery(args.op)
        except ValueError as exc:
            sys.exit(f"error: {exc}")
    if args.op == "retrieval-diagnostics":
        # Existing DB only; no auxiliary schema initialization or backfill.
        try:
            store = Service.open_database(
                args.db,
                namespace=args.namespace,
                workspace=args.workspace,
                initialize=False,
            ).store
            if store.read_only:
                sys.exit(
                    "error: retrieval diagnostics are unavailable in degraded read-only mode"
                )
            out = store.retrieval_diagnostics(
                **payload_for(args), trusted_local=args.trusted_local_diagnostics
            )
        except Exception:
            # Audit failures stay fail-closed without retry or exception text.
            # SystemExit retains the internal context but renders no traceback.
            sys.exit(
                "error: diagnostic_failed: retrieval diagnostics failed; no counts available"
            )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    if args.op == "temporal-normalize":
        from palimpsest.temporal import normalize

        try:
            out = normalize(**payload_for(args))
        except ValueError as e:
            sys.exit(f"error: {e}")
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    if args.op == "search-page":
        # Opt-in snapshot metadata only; do not migrate/backfill memory on reopen.
        store = Service.open_database(
            args.db,
            namespace=args.namespace,
            workspace=args.workspace,
            initialize=False,
        ).store
        if store.read_only:
            sys.exit(
                "error: search-page materializes cursor state and is unavailable in degraded read-only mode"
            )
        from palimpsest.search_pagination import CursorError, search_page

        try:
            out = search_page(store, **payload_for(args))
        except CursorError as e:
            print(
                json.dumps({"error": e.as_error()}, ensure_ascii=False), file=sys.stderr
            )
            sys.exit(1)
        except (ValueError, PermissionError) as e:
            sys.exit(f"error: {e}")
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    if args.op == "correction-request":
        # This operation needs only the existing capture/lifecycle schema.
        # Do not initialize/backfill a DB (or initialize auxiliary Service
        # layers) merely to abstain, preview, or reject an ambiguous request.
        store = Service.open_database(
            args.db,
            namespace=args.namespace,
            workspace=args.workspace,
            initialize=False,
            force_read_only=not args.confirmed,
        ).store
        if args.confirmed and store.read_only:
            sys.exit(
                "error: confirmed correction writes are disabled in degraded read-only mode"
            )
        try:
            out = store.correction_request(**payload_for(args))
        except ValueError as e:
            sys.exit(f"error: {e}")
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    if args.op == "opensearch-drift-audit":
        if not Path(args.db).is_file():
            sys.exit("error: existing memory database required")
        from palimpsest.native_search_backends import (
            native_vector_backend_from_environment,
        )
        from palimpsest.opensearch_drift import (
            audit_materializations,
            configured_embedding_model_id,
        )

        store = Store(
            args.db,
            namespace=args.namespace,
            workspace=args.workspace,
            read_only=True,
            initialize=False,
        )
        backend = native_vector_backend_from_environment()
        try:
            out = audit_materializations(
                store,
                backend,
                sample_limit=args.sample_limit,
                expected_model_id=configured_embedding_model_id(),
            )
        except ValueError as e:
            sys.exit(f"error: {e}")
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    review_read = args.op in {
        "inspect", "provenance-inspect", "correction_history", "session-export-select"
    }
    if review_read and not Path(args.db).is_file():
        sys.exit("error: existing memory database required")
    if (
        args.op
        in {
            "search-hybrid",
            "bsc-rebuild",
            "bsc-association-recall",
            "bsc-sequence-recall",
            "candidate-list",
            "candidate-inspect",
            "candidate-approve",
            "candidate-reject",
        }
        and not Path(args.db).is_file()
    ):
        sys.exit("error: existing memory database required")
    read_only = review_read or args.op in {
        "search-hybrid",
        "candidate-list",
        "candidate-inspect",
        "bsc-association-recall",
        "bsc-sequence-recall",
        "candidate-explain",
        "lifecycle-integrity",
        "candidate-duplicate-groups",
    }
    initialization = (
        {"initialize": False}
        if review_read
        or args.op in {"bsc-rebuild", "candidate-approve", "candidate-reject"}
        else {}
    )
    if args.op in {"service-mode-read", "service-mode-configure"}:
        svc = Service.open_database(
            args.db,
            namespace=args.namespace,
            workspace=args.workspace,
            initialize=False,
            force_read_only=True,
        )
        try:
            principal = svc.security.authenticate(args.token, workspace=args.workspace)
        except Exception:
            sys.exit("error: unauthorized")
        try:
            if args.op == "service-mode-read":
                out = svc.service_mode_read(principal)
            else:
                out = svc.configure_service_mode(
                    **payload_for(args), principal=principal
                )
        except (ValueError, PermissionError) as exc:
            sys.exit(f"error: {getattr(exc, 'code', 'invalid_request')}: {exc}")
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    svc = Service.open_database(
        args.db,
        namespace=args.namespace,
        workspace=args.workspace,
        force_read_only=read_only,
        **initialization,
    )
    principal = None
    try:
        if args.op == "code_untracked_index":
            if not args.confirm:
                parser.error("code_untracked_index requires --confirm")
            preview = svc.dispatch("code_untracked_preview", {
                "repository": args.repository, "offset": 0, "limit": 100,
            })
            pages = [preview]
            while preview["next_offset"] is not None:
                preview = svc.dispatch("code_untracked_preview", {
                    "repository": args.repository,
                    "offset": preview["next_offset"],
                    "limit": 100,
                    "preview_token": preview["preview_token"],
                })
                pages.append(preview)
            selected = args.untracked_paths
            displayed = {item["path"] for page in pages for item in page["eligible_paths"]}
            if len(set(selected)) != len(selected) or not set(selected) <= displayed:
                raise ValueError("every selected path must appear in the fresh in-process preview")
            out = {
                "reviewed_preview": {
                    "revision": pages[0]["revision"],
                    "policy_fingerprint": pages[0]["policy_fingerprint"],
                    "eligible_count": pages[0]["eligible_count"],
                    "excluded_counts": pages[0]["excluded_counts"],
                    "selected_paths": selected,
                    "confirmed": True,
                    "confirmation_scope": "current_path_list_and_repository_revision",
                    "read_only": True,
                }
            }
            out["index_result"] = svc.dispatch("code_untracked_index", {
                "repository": args.repository,
                "untracked_paths": selected,
                "preview_token": pages[-1]["preview_token"],
            })
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return
        out = svc.dispatch(args.op.replace("-", "_"), payload_for(args), principal=principal)
    except ValueError as e:
        sys.exit(f"error: {e}")
    print(json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
