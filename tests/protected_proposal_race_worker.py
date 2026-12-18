"""Isolated worker process for protected proposal revocation/decision races.

Runs one action against a loopback synthetic fixture server owned by the test
process.  No real OpenSearch endpoint, socket to production, or shared memory
is used; every backend request is an HTTP RPC to the parent's synthetic
fixtures, so CAS linearization is exercised across OS processes.
"""
from __future__ import annotations

import datetime
import json
import os
import signal
import sys
import time
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from palimpsest import opensearch_proposal_review as proposals  # noqa: E402
from palimpsest.native_search_backends import NativeOpenSearchVectorStore, WriteConflict  # noqa: E402
from palimpsest.opensearch_aggregate import OpenSearchAggregate  # noqa: E402
from palimpsest.opensearch_authority import OpenSearchAuthority  # noqa: E402
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry  # noqa: E402
from tests.test_opensearch_authority import Embeddings  # noqa: E402


class RemoteBackend:
    def __init__(self, server_url, index, index_uuid):
        self.server_url = server_url.rstrip("/")
        self.index = index
        self.index_uuid = index_uuid
        self.cluster_uuid = "protected-cluster"
        self.cluster_name = "protected-fixture"
        self.dimension = 2
        self.vector_field = "vector"

    _lifecycle_ack = NativeOpenSearchVectorStore._lifecycle_ack

    def _request(self, method, path, body=None, **kwargs):
        wire_kwargs = {}
        for key, value in kwargs.items():
            if isinstance(value, datetime.datetime):
                wire_kwargs[key] = {"__datetime__": value.isoformat()}
            else:
                wire_kwargs[key] = value
        payload = json.dumps({
            "index": self.index, "method": method, "path": path,
            "body": body, "kwargs": wire_kwargs,
        }).encode("utf-8")
        request = urllib.request.Request(
            self.server_url + "/rpc", data=payload,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.load(response)
        if data.get("__conflict__"):
            raise WriteConflict("remote CAS conflict")
        if "__error__" in data:
            raise RuntimeError(data["__error__"])
        return data["result"]


def main():
    config = json.loads(sys.argv[1])
    if config.get("delay"):
        time.sleep(float(config["delay"]))
    server_url = config["server_url"]
    namespace, workspace = config["namespace"], config["workspace"]
    registry = OpenSearchCredentialRegistry(
        RemoteBackend(server_url, "protected-credentials", "credential-index"),
        namespace, workspace, protected_review=True)
    mode = config["mode"]
    if mode == "decide":
        authority = OpenSearchAuthority(
            RemoteBackend(server_url, "protected-authority", "authority-index"),
            Embeddings(), namespace, workspace)
        aggregates = OpenSearchAggregate(
            RemoteBackend(server_url, "protected-candidates", "candidate-index"),
            namespace, workspace, evidence_key=bytes.fromhex(config["evidence_key_hex"]))
        try:
            principal = registry.authenticate(config["token"], workspace=workspace)
        except Exception as exc:
            print(json.dumps({"outcome": "refused", "code": "unauthorized"
                              if type(exc).__name__ == "AuthenticationError" else "request_denied"}),
                  flush=True)
            return

        def decide():
            try:
                result = proposals.decide(
                    aggregates, authority, config["proposal_id"], "approve",
                    config["review_envelope_sha256"], config["expected_proposal_revision"],
                    config["request_id"], config["confirmed_intent_sha256"],
                    config["confirmed_content_sha256"], None, principal,
                    registry.require_live_protected_capability,
                    lambda p, decision_id: registry.claim_protected_review_decision(
                        p, "proposal_review", decision_id=decision_id))
                return {"outcome": "approved", "target": result["target"],
                        "epoch": result["operation_receipt"]["decision_gate_epoch"]}
            except proposals.ProtectedReviewRefusal as exc:
                return {"outcome": "refused", "code": exc.code}

        kill_at = config.get("kill_at")
        if kill_at == "before_dispatch":
            original_update = aggregates.update

            def kill_before_dispatch(*call_args, **call_kwargs):
                if str(call_kwargs.get("request_id", "")).startswith(
                        "proposal-effect-dispatch:"):
                    os.kill(os.getpid(), signal.SIGKILL)
                return original_update(*call_args, **call_kwargs)

            with patch.object(aggregates, "update", side_effect=kill_before_dispatch):
                outcome = decide()
        elif kill_at == "after_dispatch_before_apply":
            with patch.object(proposals, "_apply_authority_operation",
                              side_effect=lambda *a, **kw: os.kill(os.getpid(), signal.SIGKILL)):
                outcome = decide()
        elif kill_at == "after_apply_before_provenance":
            original_apply = proposals._apply_authority_operation

            def kill_after_apply(*call_args, **call_kwargs):
                original_apply(*call_args, **call_kwargs)
                os.kill(os.getpid(), signal.SIGKILL)

            with patch.object(proposals, "_apply_authority_operation",
                              side_effect=kill_after_apply):
                outcome = decide()
        elif config.get("now"):
            with patch.object(proposals, "_utcnow",
                              return_value=datetime.datetime.fromisoformat(config["now"])):
                outcome = decide()
        else:
            outcome = decide()
    elif mode == "revoke":
        try:
            registry.revoke_capability(config["principal_id"], "proposal_review")
            outcome = {"outcome": "revoked"}
        except Exception as exc:  # report exact cross-process failure class
            outcome = {"outcome": "revoke_error", "error": type(exc).__name__}
    elif mode == "revoke_credential":
        admin = registry.authenticate(config["admin_token"], workspace=workspace)
        try:
            registry.revoke(config["credential_id"], actor=admin)
            outcome = {"outcome": "credential_revoked"}
        except Exception as exc:
            outcome = {"outcome": "revoke_error", "error": type(exc).__name__}
    else:
        outcome = {"outcome": "invalid"}
    print(json.dumps(outcome), flush=True)


if __name__ == "__main__":
    main()
