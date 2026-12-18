"""Isolated worker process for protected candidate promotion recovery.

Runs one exact candidate approval/recovery or read-only receipt lookup against
the parent test process's loopback synthetic fixture server.  No real
OpenSearch endpoint, production socket or shared memory is used; every backend
request is an HTTP RPC to the parent's fixtures so the sealed decision claim,
exact-once promotion and revocation ordering are exercised across OS processes.
"""
from __future__ import annotations

import datetime
import json
import os
import signal
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from palimpsest import opensearch_protected_review as review  # noqa: E402
from palimpsest.opensearch_aggregate import OpenSearchAggregate  # noqa: E402
from palimpsest.opensearch_authority import OpenSearchAuthority  # noqa: E402
from palimpsest.opensearch_candidates import OpenSearchCandidateService  # noqa: E402
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry  # noqa: E402
from tests.protected_proposal_race_worker import Embeddings, RemoteBackend  # noqa: E402


def main():
    config = json.loads(sys.argv[1])
    server_url = config["server_url"]
    namespace, workspace = config["namespace"], config["workspace"]
    registry = OpenSearchCredentialRegistry(
        RemoteBackend(server_url, "protected-credentials", "credential-index"),
        namespace, workspace, protected_review=True)
    authority = OpenSearchAuthority(
        RemoteBackend(server_url, "protected-authority", "authority-index"),
        Embeddings(), namespace, workspace)
    aggregates = OpenSearchAggregate(
        RemoteBackend(server_url, "protected-candidates", "candidate-index"),
        namespace, workspace, evidence_key=bytes.fromhex(config["evidence_key_hex"]))
    candidates = OpenSearchCandidateService(aggregates)
    try:
        principal = registry.authenticate(config["token"], workspace=workspace)
    except Exception as exc:
        print(json.dumps({"outcome": "refused",
                          "code": "unauthorized"
                          if type(exc).__name__ == "AuthenticationError" else "request_denied"}),
              flush=True)
        return

    def _approve():
        try:
            result = review.approve(
                candidates, authority, config["candidate_id"],
                config["confirmed_content_sha256"], config["review_envelope_sha256"],
                config["expected_revision"], config["request_id"], principal,
                registry.require_live_protected_capability,
                lambda p, decision_id: registry.claim_protected_review_decision(
                    p, "proposal_review", decision_id=decision_id))
            return {"outcome": "approved",
                    "memory_id": result.get("authority_memory_id"),
                    "authority_status": result.get("authority_status"),
                    "authority_promoted": result.get("authority_promoted"),
                    "replayed": result.get("replayed"),
                    "epoch": result.get("decision_gate_epoch")}
        except review.ProtectedReviewRefusal as exc:
            return {"outcome": "refused", "code": exc.code}

    def run():
        if config["mode"] == "approve":
            kill_at = config.get("kill_at")
            if kill_at == "before_dispatch":
                original_update = aggregates.update

                def kill_before_dispatch(*call_args, **call_kwargs):
                    if str(call_kwargs.get("request_id", "")).startswith(
                            "candidate-promotion-effect-dispatch:"):
                        os.kill(os.getpid(), signal.SIGKILL)
                    return original_update(*call_args, **call_kwargs)

                with patch.object(aggregates, "update", side_effect=kill_before_dispatch):
                    return _approve()
            if kill_at == "after_dispatch_before_apply":
                with patch.object(authority, "remember",
                                  side_effect=lambda *a, **kw: os.kill(os.getpid(), signal.SIGKILL)):
                    return _approve()
            if kill_at == "after_apply_before_provenance":
                original_remember = authority.remember

                def kill_after_apply(*call_args, **call_kwargs):
                    original_remember(*call_args, **call_kwargs)
                    os.kill(os.getpid(), signal.SIGKILL)

                with patch.object(authority, "remember", side_effect=kill_after_apply):
                    return _approve()
            return _approve()
        if config["mode"] == "receipt":
            try:
                result = review.decision_receipt(
                    candidates, authority, config["candidate_id"], config["request_id"],
                    principal, registry.require_live_protected_capability)
                return {"outcome": "receipt", "committed": result["committed"],
                        "read_only": result["read_only"],
                        "authority_effect": result["authority_effect"]}
            except review.ProtectedReviewRefusal as exc:
                return {"outcome": "refused", "code": exc.code}
        return {"outcome": "invalid"}

    try:
        if config.get("now"):
            with patch.object(review, "_utcnow",
                              return_value=datetime.datetime.fromisoformat(config["now"])):
                outcome = run()
        else:
            outcome = run()
    except Exception as exc:  # report exact failure class without leaking state
        outcome = {"outcome": "error", "error": type(exc).__name__,
                   "message": str(exc)[:200]}
    print(json.dumps(outcome), flush=True)


if __name__ == "__main__":
    main()
