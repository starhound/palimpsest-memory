#!/usr/bin/env python3
"""Rehearse an authority engine upgrade and rollback on DISPOSABLE data only.

The harness never reads a live credential or touches a live OpenSearch index.
It refuses any OpenSearch endpoint that is not a loopback single-node cluster
named ``pal-upgrade-rehearsal`` and generates throwaway MCP tokens per run.

Prerequisites (operator-provided, all disposable):
  * a loopback OpenSearch 3.x node: cluster.name=pal-upgrade-rehearsal,
    plugins.security.disabled=true, cluster.routing.allocation.disk.threshold_enabled=false
  * ``--old-runtime`` and ``--new-runtime``: virtualenv directories that each
    contain the palimpsest-memory distribution under test
  * ``--baseline``: a directory with ``_mapping.json``, ``_settings.json`` and
    ``_search.json`` captured earlier from the default authority index (restored
    into the disposable node under its original index name)

Usage:
  python -I -B scripts/authority_upgrade_rehearsal.py run \\
      --old-runtime OLD --new-runtime NEW --baseline DIR --work DIR
  python -I -B scripts/authority_upgrade_rehearsal.py embed-server PORT
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DIM = 768
MODEL = "nomic-embed-text"
OS_PORT = 19401
EMBED_PORT = 19411
CLUSTER = "pal-upgrade-rehearsal"
PROXYLESS = urllib.request.build_opener(urllib.request.ProxyHandler({}))
SCOPES: dict[str, dict] = {
    # "default" is rewritten from the baseline's own _meta/index name in rehearsal(); "profile" is synthetic.
    "default": dict(namespace="", workspace="", port=19421, index="", candidates="rehearsal-default-candidates-v1"),
    "profile": dict(namespace="rehearsal/profile", workspace="rehearsal-profile", port=19422,
                    index="rehearsal-profile-authority-v1", candidates="rehearsal-profile-candidates-v1"),
}


def adopt_baseline_scope(baseline: Path) -> None:
    (name, body), = json.loads((baseline / "_mapping.json").read_text()).items()
    meta = body["mappings"]["_meta"]
    SCOPES["default"].update(namespace=meta["namespace"], workspace=meta["workspace"], index=name)
# Exactly the production serving flags (see docs/authority-engine-upgrade.md).
PRODUCTION_FLAGS = ["--authority-exact-revision-metadata"]


def vector(text: str) -> list[float]:
    out: list[float] = []
    n = 0
    while len(out) < DIM:
        out += [(b - 127.5) / 127.5 for b in hashlib.sha256(f"{n}:{text}".encode()).digest()]
        n += 1
    out = out[:DIM]
    for word in text.lower().split():
        out[int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big") % DIM] += 3.0
    norm = math.sqrt(sum(x * x for x in out))
    return [x / norm for x in out]


class _Embed(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - signature fixed by the base class
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
        rows = [{"object": "embedding", "index": i, "embedding": vector(t)} for i, t in enumerate(texts)]
        raw = json.dumps({"object": "list", "model": body.get("model", MODEL), "data": rows}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def os_req(method: str, path: str, data: bytes | None = None, ctype: str = "application/json"):
    request = urllib.request.Request(f"http://127.0.0.1:{OS_PORT}{path}", data=data, method=method,
                                     headers={"Content-Type": ctype})
    with PROXYLESS.open(request, timeout=120) as response:
        return json.load(response)


def require_disposable() -> None:
    root = os_req("GET", "/")
    if root.get("cluster_name") != CLUSTER or root["version"]["distribution"] != "opensearch":
        raise SystemExit("refusing: not the disposable rehearsal cluster")


def _complete_response(response: dict, *, search: bool) -> None:
    shards = response.get("_shards")
    if (not isinstance(shards, dict) or type(shards.get("total")) is not int or shards["total"] <= 0
            or type(shards.get("successful")) is not int or shards["successful"] != shards["total"]
            or type(shards.get("failed")) is not int or shards["failed"] != 0
            or type(shards.get("skipped", 0)) is not int or shards.get("skipped", 0) != 0
            or shards.get("failures") or "error" in response
            or response.get("timed_out", search) is not False
            or response.get("terminated_early", False) is not False):
        raise ValueError("incomplete rehearsal response")


def restore(baseline: Path, name_override: str | None = None) -> dict:
    mapping = json.loads((baseline / "_mapping.json").read_text())
    settings = json.loads((baseline / "_settings.json").read_text())
    response = json.loads((baseline / "_search.json").read_text())
    _complete_response(response, search=True)
    hits = response["hits"]["hits"]
    total = response["hits"].get("total")
    if (not isinstance(hits, list) or total != {"value": len(hits), "relation": "eq"}
            or type(total["value"]) is not int):
        raise ValueError("inexact baseline total")
    (name,) = mapping
    if set(settings) != {name}:
        raise ValueError("baseline index mismatch")
    ids = set()
    for hit in hits:
        if (not isinstance(hit, dict) or hit.get("_index") != name or not isinstance(hit.get("_source"), dict)
                or not isinstance(hit.get("_id"), str) or not hit["_id"] or hit["_id"] in ids):
            raise ValueError("invalid or duplicate baseline document")
        ids.add(hit["_id"])
    live = settings[name]["settings"]["index"]
    keep = {k: live[k] for k in ("number_of_shards", "number_of_replicas", "knn", "knn.derived_source",
                                 "merge", "replication") if k in live}
    target = name if name_override is None else name_override
    # Use a conservative concrete-name policy for disposable restore targets.
    if (not isinstance(target, str) or not re.fullmatch(r"[a-z0-9.][a-z0-9._-]{0,254}", target)
            or target == "." or ".." in target):
        raise ValueError("invalid restore index")
    created = os_req("PUT", "/" + target, json.dumps({"settings": {"index": keep},
                                                    "mappings": mapping[name]["mappings"]}).encode())
    if created.get("acknowledged") is not True:
        raise ValueError("restore index creation not acknowledged")
    for offset in range(0, len(hits), 500):
        batch = hits[offset:offset + 500]
        lines = []
        for hit in batch:
            lines += [json.dumps({"create": {"_index": target, "_id": hit["_id"]}}), json.dumps(hit["_source"])]
        result = os_req("POST", "/_bulk?refresh=true", ("\n".join(lines) + "\n").encode(), "application/x-ndjson")
        items = result.get("items")
        if result.get("errors") is not False or not isinstance(items, list) or len(items) != len(batch):
            raise ValueError("incomplete bulk restore")
        for hit, item in zip(batch, items, strict=True):
            row = item.get("create", {})
            if (row.get("status") != 201 or row.get("_index") != target or row.get("_id") != hit["_id"]
                    or "error" in row):
                raise ValueError("unconfirmed restored document")
    response = os_req("GET", f"/{target}/_count")
    _complete_response(response, search=False)
    if type(response.get("count")) is not int or response["count"] != len(hits):
        raise ValueError("restored count mismatch")
    _verify_sources(target, hits)
    return {"index": target, "documents": response["count"], "expected": len(hits)}


def _verify_sources(index: str, hits: list[dict]) -> dict:
    """Verify every original ID, even when later phases add unrelated documents."""
    digest = hashlib.sha256()
    for offset in range(0, len(hits), 500):
        batch = hits[offset:offset + 500]
        body = json.dumps({"ids": [hit["_id"] for hit in batch]}).encode()
        result = os_req("POST", f"/{index}/_mget", body)
        docs = result.get("docs")
        if "error" in result or not isinstance(docs, list) or len(docs) != len(batch):
            raise ValueError("incomplete restore readback")
        for expected, actual in zip(batch, docs, strict=True):
            if (not isinstance(actual, dict) or "error" in actual or actual.get("found") is not True
                    or actual.get("_index") != index or actual.get("_id") != expected["_id"]
                    or not isinstance(actual.get("_source"), dict)):
                raise ValueError("restore identity mismatch")
            source = json.dumps(actual["_source"], sort_keys=True, allow_nan=False)
            if source != json.dumps(expected["_source"], sort_keys=True, allow_nan=False):
                raise ValueError("restore source mismatch")
            digest.update(json.dumps([actual["_id"], actual["_source"]], sort_keys=True).encode() + b"\n")
    return {"documents": len(hits), "sha256": digest.hexdigest()}


def index_state(name: str) -> dict:
    """Content-free structural digest of one index: mapping, relevant settings, counts."""
    mapping = os_req("GET", f"/{name}/_mapping")[name]["mappings"]
    settings = os_req("GET", f"/{name}/_settings")[name]["settings"]["index"]
    os_req("POST", f"/{name}/_refresh")
    count = os_req("GET", f"/{name}/_count")["count"]
    stable = {k: settings.get(k) for k in ("number_of_shards", "number_of_replicas", "knn", "knn.derived_source")}
    return {
        "mapping_sha256": hashlib.sha256(json.dumps(mapping, sort_keys=True).encode()).hexdigest(),
        "settings": stable, "documents": count,
        "fields": sorted(mapping.get("properties", {})),
    }


def single_node_replicas() -> None:
    """A one-node fixture cannot satisfy the authority's all-active-shards writes with replicas=1."""
    names = [n for s in SCOPES.values() for n in (s["index"], s["candidates"])]
    names += [n + "-copy" for n in names]
    os_req("PUT", "/" + ",".join(names) + "/_settings?ignore_unavailable=true",
           json.dumps({"index": {"number_of_replicas": 0}}).encode())


def source_digest(index: str, baseline: Path) -> dict:
    """Digest of the originally restored documents (by id) as they exist now."""
    hits = json.loads((baseline / "_search.json").read_text())["hits"]["hits"]
    return _verify_sources(index, hits)


def server_env(scope: dict, tokens: dict, index: str | None = None) -> dict:
    prefix = "PALIMPSEST_OPENSEARCH_AUTHORITY_"
    return {
        "PATH": "/usr/bin:/bin", "HOME": str(Path(os.environ.get("TMPDIR", "/tmp"))),
        "PALIMPSEST_COGNITION": "1",
        prefix + "URL": f"http://127.0.0.1:{OS_PORT}", prefix + "DIMENSION": str(DIM),
        prefix + "TIMEOUT": "5", prefix + "INDEX": index or scope["index"],
        prefix + "READ_TOKEN": tokens[scope["workspace"]]["read"],
        prefix + "WRITE_TOKEN": tokens[scope["workspace"]]["write"],
        "REMOTE_GPU_EMBEDDING_URL": f"http://127.0.0.1:{EMBED_PORT}", "REMOTE_GPU_EMBEDDING_MODEL": MODEL,
        "REMOTE_GPU_EMBEDDING_ALLOW_REMOTE": "1", "REMOTE_GPU_EMBEDDING_BATCH_SIZE": "8",
        "REMOTE_GPU_EMBEDDING_TIMEOUT": "15",
    }


def serve_argv(runtime: Path, scope: dict, extra: list[str]) -> list[str]:
    return [str(runtime / "bin/python"), "-I", "-B", "-m", "adapters.palimpsest_mcp_http",
            "--storage-backend", "opensearch", "--namespace", scope["namespace"],
            "--workspace", scope["workspace"], "--host", "127.0.0.1", "--port", str(scope["port"]),
            "--max-requests", "8", *extra]


def run_init(runtime: Path, scope: dict, tokens: dict, index: str | None = None,
             candidates: str | None = None) -> str:
    argv = serve_argv(runtime, scope, ["--authority-candidate-index", candidates or scope["candidates"],
                                       "--initialize-authority"])
    done = subprocess.run(argv, cwd=runtime, env=server_env(scope, tokens, index), capture_output=True,
                          text=True, timeout=180, check=False)
    single_node_replicas()
    return f"rc={done.returncode} {(done.stdout + done.stderr).strip().splitlines()[-1:]}"


class Server:
    def __init__(self, label: str, runtime: Path, scope: dict, tokens: dict, work: Path,
                 flags: list[str], index: str | None = None, candidates: str | None = None):
        self.label, self.runtime, self.scope = label, runtime, scope
        self.argv = serve_argv(runtime, scope, [*flags, "--authority-candidate-index",
                                                candidates or scope["candidates"]])
        self.env = server_env(scope, tokens, index)
        self.log = work / f"{label}-{scope['workspace']}.log"
        self.proc: subprocess.Popen | None = None

    def __enter__(self):
        handle = open(self.log, "ab")  # noqa: SIM115 - closed by the child exit
        self.proc = subprocess.Popen(self.argv, cwd=self.runtime, env=self.env, stdout=handle, stderr=handle)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise SystemExit(f"{self.label} exited early; see {self.log}")
            try:
                with PROXYLESS.open(f"http://127.0.0.1:{self.scope['port']}/", timeout=1):
                    pass
            except urllib.error.HTTPError:
                return self
            except OSError:
                time.sleep(0.5)
        raise SystemExit(f"{self.label} did not listen")

    def __exit__(self, *exc):
        assert self.proc is not None
        self.proc.terminate()
        try:
            self.proc.wait(20)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def client_ops(runtime: Path, scope: dict, tokens: dict, marker: str, extra: list[str]) -> dict:
    """Run the authenticated tool suite under ``runtime``'s own client library."""
    env = {"PATH": "/usr/bin:/bin", "HOME": str(Path(os.environ.get("TMPDIR", "/tmp"))),
           "REHEARSAL_TOKENS": json.dumps(tokens[scope["workspace"]])}
    argv = [str(runtime / "bin/python"), "-I", "-B", str(Path(__file__).resolve()), "client-ops",
            "--port", str(scope["port"]), "--namespace", scope["namespace"], "--workspace", scope["workspace"],
            "--marker", marker, *extra]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=300, check=False)
    if done.returncode != 0:
        return {"fatal": "client process failed", "rc": done.returncode}
    try:
        return json.loads(done.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return {"fatal": (done.stdout + done.stderr)[-500:]}


def maintenance_flow(label: str, serving: Path, tooling: Path, tokens: dict, work: Path) -> dict:
    """Run the NEW remote-maintenance tooling against ``serving``: bind, forget, recheck."""
    sys.path.insert(0, str(next((tooling / "lib").glob("python3*/site-packages"))))
    from palimpsest.authority_client import AuthorityClient

    state_root = work / f"maint-{label}"
    state_root.mkdir(mode=0o700, exist_ok=True)
    deployment = work / f"maint-{label}.json"
    scopes = []
    for key, scope in SCOPES.items():
        scopes.append({
            "profile": key, "endpoint": f"http://127.0.0.1:{scope['port']}/mcp",
            "namespace": scope["namespace"], "workspace": scope["workspace"],
            "read_token_env": f"PAL_REH_{key.upper()}_READ", "write_token_env": f"PAL_REH_{key.upper()}_WRITE",
            "policy": {"authorized_by": "rehearsal", "recheck": True, "interval_s": 1, "max_items": 8},
        })
    deployment.write_text(json.dumps({"version": "cognition-remote-maintenance-v1", "scopes": scopes}))
    deployment.chmod(0o600)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(work)}
    for key, scope in SCOPES.items():
        env[f"PAL_REH_{key.upper()}_READ"] = tokens[scope["workspace"]]["read"]
        env[f"PAL_REH_{key.upper()}_WRITE"] = tokens[scope["workspace"]]["write"]

    def tool(command: str, *extra: str, stdin: str | None = None) -> dict:
        argv = [str(tooling / "bin/python"), "-I", "-B", "-m", "palimpsest.domains.cognition.remote_maintenance",
                command, "--deployment", str(deployment), "--state-root", str(state_root), *extra]
        done = subprocess.run(argv, env=env, input=stdin, capture_output=True, text=True, timeout=120, check=False)
        return {"rc": done.returncode, "out": done.stdout.strip()[:1500], "err": done.stderr.strip()[:200]}

    result: dict[str, object] = {}
    with contextlib.ExitStack() as stack:
        for key, scope in SCOPES.items():
            stack.enter_context(Server(f"{label}-maint", serving, scope, tokens, work, PRODUCTION_FLAGS))
        result["validate"] = tool("validate")
        result["status_probe"] = tool("status", "--probe")
        for key, scope in SCOPES.items():
            client = AuthorityClient(f"http://127.0.0.1:{scope['port']}/mcp", scope["namespace"], scope["workspace"],
                                     tokens[scope["workspace"]]["read"], tokens[scope["workspace"]]["write"], timeout=20)
            tag = secrets.token_hex(4)
            ids = [client.remember(f"Mt{tag} maintenance pin {n}", "upgrade-rehearsal",
                                   request_id=f"maint-{tag}-{n}")["id"] for n in (1, 2)]
            payload = json.dumps({"set_id": f"set-{tag}", "ids": ids, "request_id": f"bind-{tag}-0001"})
            result[f"{key}_bind"] = tool("bind", "--profile", key, "--confirm", stdin=payload)
            time.sleep(2)
            result[f"{key}_tick_before_forget"] = tool("tick", "--profile", key)
            revision = client.inspect(ids[0])["revision"]
            client.forget(ids[0], expected_revision=revision)
            time.sleep(2)
            result[f"{key}_tick_after_forget"] = tool("tick", "--profile", key)
            result[f"{key}_status_after"] = tool("status", "--profile", key)
    return result


def ops_main(args) -> None:
    from palimpsest.authority_client import AuthorityClient

    tokens = json.loads(os.environ["REHEARSAL_TOKENS"])
    client = AuthorityClient(f"http://127.0.0.1:{args.port}/mcp", args.namespace, args.workspace,
                             tokens["read"], tokens["write"], timeout=20)
    results: dict[str, object] = {}

    def step(name, fn):
        try:
            results[name] = {"ok": True, "detail": fn()}
        except Exception as exc:  # noqa: BLE001 - report the failure class, never content
            results[name] = {"ok": False, "detail": type(exc).__name__ + ": " + str(exc)[:160]}

    def health(write):
        status = client.health(write=write)
        return {k: status.get(k) for k in ("credential_role", "namespace", "workspace", "embedding_dimension",
                                           "protected_review")} | {"cognition_authority_id": bool(
                                               status.get("cognition_authority_id"))}

    step("health_read", lambda: health(False))
    step("health_write", lambda: health(True))
    step("cognition_identity", lambda: bool(client.cognition_identity()))
    step("browse", lambda: {"returned": len(client.browse(limit=5).get("memories", client.browse(limit=5).get("results", [])))})
    step("search_hybrid", lambda: {"results": len(client.search_hybrid(args.marker + " temporary rehearsal")["results"])})
    state: dict = {}

    def remember():
        out = client.remember(f"{args.marker} rehearsal memory alpha", "upgrade-rehearsal",
                              request_id="rehearsal-" + hashlib.sha256(args.marker.encode()).hexdigest()[:24])
        state.update(id=out["id"], revision=out.get("revision", 1))
        return {"revision": state["revision"]}

    step("remember", remember)
    step("inspect", lambda: {"revision": client.inspect(state["id"])["revision"]})
    step("search_finds_new", lambda: {"found": any(r.get("id") == state["id"] for r in client.search_hybrid(
        args.marker + " rehearsal memory alpha")["results"])})
    step("retention_only_retained", lambda: client.call("memory_inspect", {"id": state["id"], "retention_only": True}))

    def cand():
        out = client._rpc("candidate_capture", {"turn_id": "turn-" + args.marker, "content": args.marker + " proposed fact",
                                                "facts": [args.marker + " proposed fact one"],
                                                "request_id": "cap-" + args.marker}, client._write_token)  # noqa: SLF001
        listing = client.candidate_list(limit=20)
        return {"captured": bool(out), "listed": len(listing.get("candidates", []))}

    step("candidate_propose_and_list", cand)
    step("forget", lambda: {"keys": sorted(client.forget(state["id"], expected_revision=state["revision"]))})
    step("inspect_after_forget_refused", lambda: _must_fail(lambda: client.inspect(state["id"])))
    step("retention_only_forgotten", lambda: client.call("memory_inspect", {"id": state["id"], "retention_only": True}))
    step("search_hides_forgotten", lambda: {"hidden": not any(r.get("id") == state["id"] for r in client.search_hybrid(
        args.marker + " rehearsal memory alpha")["results"])})
    print(json.dumps(results, sort_keys=True))


def smoke_main(args) -> int:
    """Read-only post-cutover probe for ONE running authority; never writes, never prints content."""
    import shlex

    from palimpsest.authority_client import AuthorityClient

    values = {}
    for line in Path(args.env_file).read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, raw = line.split("=", 1)
            parts = shlex.split(raw)
            values[key.strip()] = parts[0] if parts else ""
    prefix = "PALIMPSEST_OPENSEARCH_AUTHORITY_"
    client = AuthorityClient(f"http://127.0.0.1:{args.port}/mcp", args.namespace, args.workspace,
                             values[prefix + "READ_TOKEN"], values[prefix + "WRITE_TOKEN"], timeout=20)
    read, write = client.health(), client.health(write=True)
    result: dict[str, object] = {
        "read_role": read["credential_role"], "write_role": write["credential_role"],
        "explicit_personal_policy": all(h.get("protected_review") is False for h in (read, write)),
        "scope": [read["namespace"], read["workspace"]], "dimension": read["embedding_dimension"],
        "cognition_identity": bool(client.cognition_identity()),
        "search_ok": isinstance(client.search_hybrid("health probe", limit=1).get("results"), list),
    }
    page = client.browse(limit=1)
    rows = page.get("memories") or page.get("results") or []
    if rows:
        proof = client.call("memory_inspect", {"id": rows[0]["id"], "retention_only": True})
        result["retention_only"] = proof == {"id": rows[0]["id"], "retained": True}
    else:
        result["retention_only"] = "no-record-to-probe"
    print(json.dumps(result, sort_keys=True))
    return 0 if (result["retention_only"] in (True, "no-record-to-probe") and result["search_ok"]
                 and result["explicit_personal_policy"] and result["cognition_identity"]) else 1


def _must_fail(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return {"refused": type(exc).__name__}
    raise AssertionError("expected refusal")


_CLIENT_STEPS = {
    "health_read", "health_write", "cognition_identity", "browse", "search_hybrid", "remember", "inspect",
    "search_finds_new", "candidate_propose_and_list", "forget", "inspect_after_forget_refused",
    "search_hides_forgotten", "retention_only_retained", "retention_only_forgotten",
}


def _client_passed(results: dict, *, legacy: bool) -> bool:
    if not isinstance(results, dict) or set(results) != _CLIENT_STEPS:
        return False
    details = {}
    for key, row in results.items():
        refusal = legacy and key.startswith("retention_only_")
        if not isinstance(row, dict) or row.get("ok") is not (not refusal):
            return False
        detail = row.get("detail")
        if refusal:
            if not isinstance(detail, str) or not detail.startswith("AuthorityClientError:"):
                return False
        elif key == "cognition_identity":
            if detail is not True:
                return False
        elif not isinstance(detail, dict):
            return False
        details[key] = detail
    candidate = details["candidate_propose_and_list"]
    if (candidate.get("captured") is not True or type(candidate.get("listed")) is not int
            or candidate["listed"] < 1 or details["search_finds_new"].get("found") is not True
            or details["search_hides_forgotten"].get("hidden") is not True):
        return False
    if legacy:
        return True
    retained, forgotten = details["retention_only_retained"], details["retention_only_forgotten"]
    return (set(retained) == set(forgotten) == {"id", "retained"}
            and isinstance(retained["id"], str) and bool(retained["id"])
            and retained["id"] == forgotten["id"] and retained["retained"] is True
            and forgotten["retained"] is False)


def phase_passed(label: str, phase: dict) -> bool:
    """Grade each serving scope separately; these are not cutover approvals."""
    if (phase.get("restored_documents_unchanged") is not True
            or phase.get("structure_unchanged_vs_after_old_init") is not True):
        return False
    for key in SCOPES:
        if not _client_passed(phase.get(key), legacy=label != "new"):
            return False
        if label == "new":
            smoke = phase.get(key + "_smoke")
            if (not isinstance(smoke, dict) or type(smoke.get("rc")) is not int or smoke["rc"] != 0
                    or not _client_passed(phase.get(key + "_old_client"), legacy=False)):
                return False
    return True


def rehearsal(args) -> int:
    require_disposable()
    adopt_baseline_scope(Path(args.baseline))
    work = Path(args.work).resolve()
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    old, new = Path(args.old_runtime).resolve(), Path(args.new_runtime).resolve()
    tokens = {s["workspace"]: {"read": "r" + secrets.token_hex(24), "write": "w" + secrets.token_hex(24)}
              for s in SCOPES.values()}
    report: dict[str, object] = {"phases": {}}
    phases = report["phases"]
    names = {s: [SCOPES[s]["index"], SCOPES[s]["candidates"]] for s in SCOPES}

    def snap():
        out = {}
        for scope in names:
            for name in names[scope]:
                try:
                    out[name] = index_state(name)
                except Exception:  # noqa: BLE001 - index may not exist yet
                    out[name] = None
        return out

    # Phase 0: default authority index = restored snapshot; run the OLD runtime's init for the rest.
    # Creation must succeed: never adopt state left by an interrupted run.
    phases["restore"] = restore(Path(args.baseline))
    before_init = index_state(SCOPES["default"]["index"])
    phases["old_init"] = {s: run_init(old, SCOPES[s], tokens) for s in SCOPES}
    after_init = snap()
    phases["old_init_changed_restored_default_mapping"] = (
        before_init["mapping_sha256"] != after_init[SCOPES["default"]["index"]]["mapping_sha256"])
    baseline_state = after_init
    baseline_digest = source_digest(SCOPES["default"]["index"], Path(args.baseline))
    phases["restored_digest"] = baseline_digest
    flags = PRODUCTION_FLAGS
    marker = lambda tag: "Rh" + hashlib.sha256((tag + secrets.token_hex(4)).encode()).hexdigest()[:10]  # noqa: E731

    for label, runtime, tag in (("old1", old, "A"), ("new", new, "B"), ("old2", old, "C")):
        phase = {}
        for key in SCOPES:
            scope = SCOPES[key]
            with Server(label, runtime, scope, tokens, work, flags):
                phase[key] = client_ops(runtime, scope, tokens, marker(tag + key), [])
                if label == "new":
                    # An OLD client must keep working against the NEW server too.
                    phase[key + "_old_client"] = client_ops(old, scope, tokens, marker("X" + key), [])
                    env_file = work / f"smoke-{scope['workspace']}.env"
                    env_file.write_text(
                        f"PALIMPSEST_OPENSEARCH_AUTHORITY_READ_TOKEN={tokens[scope['workspace']]['read']}\n"
                        f"PALIMPSEST_OPENSEARCH_AUTHORITY_WRITE_TOKEN={tokens[scope['workspace']]['write']}\n")
                    env_file.chmod(0o600)
                    done = subprocess.run(
                        [str(new / "bin/python"), "-I", "-B", str(Path(__file__).resolve()), "smoke",
                         "--env-file", str(env_file), "--port", str(scope["port"]),
                         "--namespace", scope["namespace"], "--workspace", scope["workspace"]],
                        capture_output=True, text=True, timeout=120, check=False)
                    phase[key + "_smoke"] = {"rc": done.returncode, "out": done.stdout.strip()[-400:],
                                             "err": done.stderr.strip()[-200:]}
        phase["state_after"] = snap()
        phase["restored_documents_unchanged"] = (
            source_digest(SCOPES["default"]["index"], Path(args.baseline)) == baseline_digest)
        phase["structure_unchanged_vs_after_old_init"] = all(
            phase["state_after"][n] is not None and baseline_state[n] is not None
            and phase["state_after"][n]["mapping_sha256"] == baseline_state[n]["mapping_sha256"]
            and (phase["state_after"][n] or {}).get("settings") == (baseline_state[n] or {}).get("settings")
            for n in baseline_state)
        phases[label] = phase

    # New remote-maintenance tooling against the OLD authority (before cutover) and the NEW one (after).
    phases["maintenance_against_old_authority"] = maintenance_flow("old", old, new, tokens, work)
    phases["maintenance_against_new_authority"] = maintenance_flow("new", new, new, tokens, work)

    # Phase: does the NEW engine's --initialize-authority change anything? Use a disposable copy.
    copy = SCOPES["default"]["index"] + "-copy"
    phases["init_copy_restore"] = restore(Path(args.baseline), copy)
    pre = index_state(copy)
    phases["new_init_on_copy"] = run_init(new, SCOPES["default"], tokens, index=copy,
                                          candidates=SCOPES["default"]["candidates"] + "-copy")
    post = index_state(copy)
    phases["new_init_changed_mapping"] = pre["mapping_sha256"] != post["mapping_sha256"]
    phases["new_init_changed_settings"] = pre["settings"] != post["settings"]
    phases["new_init_added_fields"] = sorted(set(post["fields"]) - set(pre["fields"]))
    phases["new_init_documents"] = [pre["documents"], post["documents"]]
    with Server("old-after-new-init", old, SCOPES["default"], tokens, work, flags, index=copy,
                candidates=SCOPES["default"]["candidates"] + "-copy"):
        phases["old_serves_copy_after_new_init"] = client_ops(old, SCOPES["default"], tokens, marker("I"), [])
    report["verdict"] = {label: phase_passed(label, phases[label]) for label in ("old1", "new", "old2")}
    out = work / "rehearsal-report.json"
    out.write_text(json.dumps(report, indent=1, sort_keys=True))
    out.chmod(0o600)
    print(json.dumps(report, indent=1, sort_keys=True))
    return 0 if all(report["verdict"].values()) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--old-runtime", required=True)
    run.add_argument("--new-runtime", required=True)
    run.add_argument("--baseline", required=True)
    run.add_argument("--work", required=True)
    embed = sub.add_parser("embed-server")
    embed.add_argument("port", type=int)
    smoke = sub.add_parser("smoke", help="read-only probe of one running authority (post-cutover)")
    smoke.add_argument("--env-file", required=True)
    smoke.add_argument("--port", type=int, required=True)
    smoke.add_argument("--namespace", required=True)
    smoke.add_argument("--workspace", required=True)
    ops = sub.add_parser("client-ops")
    ops.add_argument("--port", type=int, required=True)
    ops.add_argument("--namespace", required=True)
    ops.add_argument("--workspace", required=True)
    ops.add_argument("--marker", required=True)
    args = parser.parse_args()
    if args.cmd == "embed-server":
        ThreadingHTTPServer(("127.0.0.1", args.port), _Embed).serve_forever()
        return 0
    if args.cmd == "client-ops":
        ops_main(args)
        return 0
    if args.cmd == "smoke":
        return smoke_main(args)
    return rehearsal(args)


if __name__ == "__main__":
    sys.exit(main())
