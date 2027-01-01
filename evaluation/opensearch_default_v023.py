"""Default-only public fixture on an isolated OpenSearch authority, not qualification."""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import math
import sys
import uuid
import zipfile
from contextlib import contextmanager
from email import message_from_bytes
from pathlib import Path, PurePosixPath
from time import perf_counter
from unittest.mock import patch

from palimpsest.embedding_provider import EmbeddingBatch

from evaluation import retrieval_development_v023 as dev
from palimpsest import cognition
from palimpsest.domains.cognition import cog_token
from scripts import benchmark_cognition_opensearch as bench

BACKEND = "opensearch/default"
RELEASE_DISTRIBUTION = "palimpsest-memory"
RELEASE_VERSION = "0.22.0"
RELEASE_WHEEL_SHA256 = (
    "493a1b27c52cd3d1c3314c8516824cdf087a13def878aacf70da8a051b4227b9"
)


class LocalEmbeddings:
    """Adapt the pinned public encoder to the authority's vector interface."""

    def __init__(self):
        self.encoder = cog_token.OnnxMiniLMEncoder()
        self.model_id = self.encoder.fingerprint + "|mean-nonspecial-l2"

    def embed(self, texts):
        vectors = []
        for encoding in self.encoder.encode(texts):
            vector = cognition._pooled_embedding(encoding)
            if vector is None:
                raise ValueError("missing MiniLM vector")
            vectors.append(tuple(map(float, vector)))
        return EmbeddingBatch(
            self.model_id, self.encoder.dim, tuple(vectors), provider="local-cpu"
        )


@contextmanager
def disposable_scope(port, cluster, embedder, workspace):
    if (
        type(port) is not int
        or not 0 < port < 65536
        or not cluster
        or cluster == "_na_"
    ):
        raise ValueError("provide the disposable port and cluster UUID")
    name = "palimpsest-quality-" + uuid.uuid4().hex
    backend = bench.NativeOpenSearchVectorStore(
        f"http://127.0.0.1:{port}",
        name,
        cog_token.OnnxMiniLMEncoder.dim,
        auth_mode="none",
    )
    bench.verify_disposable(backend, cluster)
    store = bench.OpenSearchAuthority(backend, embedder, "replay", workspace)
    settings = {
        "number_of_replicas": 0,
        "knn": True,
        "knn.derived_source.enabled": False,
    }
    result = backend._request(
        "PUT", "", {"settings": {"index": settings}, "mappings": store._mapping()}
    )
    if result.get("acknowledged") is not True or result.get("index") != name:
        raise RuntimeError("disposable index creation not confirmed")
    try:
        store.verify()
        yield store
    finally:
        bench.verify_disposable(backend, cluster)
        store.verify()  # Includes the pinned index UUID, not just the cluster name.
        if store._served_index != name or backend.index != name:
            raise RuntimeError("refusing cleanup of a different index")
        if backend._request("DELETE", "").get("acknowledged") is not True:
            raise RuntimeError("disposable cleanup not confirmed")


def seed_scopes(visible, other, corpus):
    keys = {}
    for item in corpus:
        store = visible if item["eligible"] else other
        record = store.remember(item["payload"], "user", t_valid=item["occurred_at"])
        if record["id"] in keys:
            raise ValueError("fixture identities collided")
        keys[record["id"]] = item["id"]
    return keys


def verify_seed(source, keys, corpus, eligible):
    expected = {row["id"]: row for row in corpus if row["eligible"] is eligible}
    ids = [ident for ident, key in keys.items() if key in expected]
    _, records, times = source.snapshot_times(ids)
    if len(records) != len(expected) or {row["id"] for row in records} != set(ids):
        raise RuntimeError("missing fixture records")
    for row in records:
        ident = row["id"]
        item = expected[keys[ident]]
        if row["content"] != item["payload"] or times[ident] != {
            "occurred_at": item["occurred_at"],
            "expires_at": None,
        }:
            raise RuntimeError("fixture content or time mismatch")


def select_default(source, query):
    requested_budget = {"max_ids": dev.LIMIT, "max_bytes": dev.MAX_BYTES}
    result = source.select(query, requested_budget)
    if result == {"status": "unavailable"}:
        return None
    if not isinstance(result, dict):
        raise ValueError("malformed default selection")

    cognition._verify_selection(result, source, source._scope, [], [])
    if result["query"] != query:
        raise ValueError("selection query differs from request")
    _, _, _, expected_budget = cognition._validate_budget(requested_budget)
    _, _, _, selected_budget = cognition._validate_budget(result["budget"])
    if result["budget"] != selected_budget or selected_budget != expected_budget:
        raise ValueError("selection budget differs from request")
    if result["filters"] != cognition._authority_filters():
        raise ValueError("selection filters differ from authority contract")

    refs = result["refs"]
    if refs:
        if cognition.revalidate_selection(source, result)["status"] != "ok":
            raise RuntimeError("selection failed exact revalidation; not scored")
    elif result["truncation"] != "none":
        raise RuntimeError("incomplete empty selection")
    return [r["id"] for r in refs]


def measure(source, case, keys):
    rows = []
    for phase in dev.PHASES:
        start = perf_counter()
        ids = select_default(source, case["query"])
        elapsed = (perf_counter() - start) * 1000
        rows.append(
            dict(
                backend=BACKEND,
                phase=phase,
                case_id=case["id"],
                latency_ms=elapsed,
                returned_ids=[keys[i] for i in ids or ()],
                stale_returns=0,
                unavailable=ids is None,
                discovery="unknown",
            )
        )
    # Attribute misses only if an untimed third request reproduces both results.
    if case["answerable"] and not any(r["unavailable"] for r in rows):
        pools = []
        original = cognition._select_candidates

        def observe(*args, **kwargs):
            pools.append({keys[r["id"]] for r in args[4]})
            return original(*args, **kwargs)

        with patch.object(cognition, "_select_candidates", observe):
            repeat = select_default(source, case["query"])
        if (
            repeat is not None
            and len(pools) == 1
            and all([keys[i] for i in repeat] == r["returned_ids"] for r in rows)
        ):
            stage = "complete" if set(case["expected_ids"]) <= pools[0] else "missing"
            for row in rows:
                row["discovery"] = stage
    return rows


def score_default(rows):
    """Score just this arm; never relax the separate Native matrix contract."""
    data = dev.load_suite()
    expected = {(p, c["id"]) for p in dev.PHASES for c in data["cases"]}
    eligible = {r["id"]: r["eligible"] for r in data["corpus"]}
    groups = {p: {} for p in dev.PHASES}
    for row in rows:
        key = row["phase"], row["case_id"]
        ids, ms = row["returned_ids"], row["latency_ms"]
        if (
            row["backend"] != BACKEND
            or key not in expected
            or not isinstance(ids, list)
            or len(ids) > dev.LIMIT
            or any(not isinstance(i, str) or i not in eligible for i in ids)
            or len(set(ids)) != len(ids)
            or type(ms) not in (int, float)
            or not math.isfinite(ms)
            or ms < 0
            or type(row["stale_returns"]) is not int
            or not 0 <= row["stale_returns"] <= len(ids)
            or type(row["unavailable"]) is not bool
            or (row["unavailable"] and ids)
            or row["discovery"] not in ("unknown", "complete", "missing")
        ):
            raise ValueError("unexpected or invalid OpenSearch observation")
        expected.remove(key)
        groups[key[0]][key[1]] = {
            **row,
            "unauthorized_returns": sum(not eligible[i] for i in ids),
        }
    if expected:
        raise ValueError("missing OpenSearch observations")
    differences = [
        cid
        for cid in sorted(groups["cold"])
        if any(
            groups["cold"][cid][k] != groups["warm"][cid][k]
            for k in ("returned_ids", "unavailable", "stale_returns")
        )
    ]
    return {
        "backend": BACKEND,
        "opensearch/fused": "unsupported",
        "disagreements": differences,
        "runs": {p: dev._report(data["cases"], group) for p, group in groups.items()},
    }


def _record_rows(data, label):
    try:
        rows = list(csv.reader(io.StringIO(data.decode("utf-8"))))
    except (UnicodeDecodeError, csv.Error) as exc:
        raise ValueError(f"invalid {label} RECORD") from exc
    if any(len(row) != 3 or not row[0] for row in rows):
        raise ValueError(f"invalid {label} RECORD row")
    if len({row[0] for row in rows}) != len(rows):
        raise ValueError(f"duplicate {label} RECORD path")
    return {row[0]: row[1:] for row in rows}


def _validate_wheel(wheel):
    wheel = Path(wheel)
    if not wheel.is_file():
        raise ValueError("pinned release wheel is missing")
    artifact = wheel.read_bytes()
    artifact_sha256 = hashlib.sha256(artifact).hexdigest()
    if artifact_sha256 != RELEASE_WHEEL_SHA256:
        raise ValueError("release wheel SHA256 does not match the pinned artifact")

    try:
        archive = zipfile.ZipFile(io.BytesIO(artifact))
    except (OSError, zipfile.BadZipFile) as exc:
        raise ValueError("pinned release wheel is unreadable") from exc
    with archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or any(
            PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts
            for name in names
        ):
            raise ValueError("release wheel has duplicate or unsafe members")
        records = [name for name in names if name.endswith(".dist-info/RECORD")]
        metadata_files = [
            name for name in names if name.endswith(".dist-info/METADATA")
        ]
        if len(records) != 1 or len(metadata_files) != 1:
            raise ValueError("release wheel metadata is ambiguous")
        record_name = records[0]
        wheel_record = _record_rows(archive.read(record_name), "wheel")
        if set(wheel_record) != set(names):
            raise ValueError("release wheel RECORD does not cover every member")
        payloads = {name: archive.read(name) for name in names}
        for name, contents in payloads.items():
            digest, size = wheel_record[name]
            if name == record_name:
                if digest or size:
                    raise ValueError("release wheel RECORD must not hash itself")
                continue
            if not digest.startswith("sha256=") or not size.isdecimal():
                raise ValueError("release wheel RECORD has an unsupported digest")
            expected = base64.urlsafe_b64encode(hashlib.sha256(contents).digest())
            expected = expected.decode("ascii").rstrip("=")
            if digest[7:] != expected or int(size) != len(contents):
                raise ValueError("release wheel payload disagrees with RECORD")

        metadata = message_from_bytes(payloads[metadata_files[0]])
        if (
            metadata.get("Name", "").casefold() != RELEASE_DISTRIBUTION
            or metadata.get("Version") != RELEASE_VERSION
        ):
            raise ValueError("release wheel distribution identity is not pinned")
    return wheel.resolve(), artifact_sha256, payloads, record_name, metadata_files[0]


def bindings(wheel):
    wheel, artifact_sha256, payloads, record_name, metadata_name = _validate_wheel(
        wheel
    )
    runtime = Path(cognition.__file__).resolve().parent.parent
    runtime_module = Path(cognition.__file__).resolve()
    if runtime_module != runtime / "palimpsest" / "cognition.py":
        raise RuntimeError(
            "loaded cognition runtime origin is not the installed release"
        )
    installed_metadata = runtime / metadata_name
    installed_record_path = runtime / record_name
    if not installed_metadata.is_file() or not installed_record_path.is_file():
        raise RuntimeError(
            "loaded cognition runtime origin is not an installed release"
        )

    installed_record = _record_rows(installed_record_path.read_bytes(), "installed")
    expected_names = set(payloads)
    if not expected_names - {record_name} <= set(installed_record):
        raise RuntimeError("installed release RECORD omits wheel members")
    for name, contents in payloads.items():
        target = runtime.joinpath(*PurePosixPath(name).parts)
        if not target.is_file() or target.is_symlink():
            raise RuntimeError("installed release is missing a regular wheel member")
        installed = target.read_bytes()
        if name != record_name:
            digest, size = installed_record[name]
            expected = base64.urlsafe_b64encode(hashlib.sha256(contents).digest())
            if (
                installed != contents
                or digest != "sha256=" + expected.decode("ascii").rstrip("=")
                or size != str(len(contents))
            ):
                raise RuntimeError(
                    "installed release payload differs from the pinned wheel"
                )

    runtime_roots = {
        PurePosixPath(name).parts[0]
        for name in payloads
        if len(PurePosixPath(name).parts) > 1
        and ".dist-info" not in PurePosixPath(name).parts[0]
    }
    for top in runtime_roots:
        root = runtime / top
        found = {
            path.relative_to(runtime).as_posix()
            for path in root.rglob("*")
            if path.is_file()
            and "__pycache__" not in path.parts
            and path.suffix != ".pyc"
        }
        expected = {name for name in payloads if name.startswith(top + "/")}
        if found != expected:
            raise RuntimeError(
                "installed release package inventory differs from the pinned wheel"
            )

    # A valid install on disk is not proof that the bridge imported it.
    for name, module in tuple(sys.modules.items()):
        if module is None or name.partition(".")[0] not in runtime_roots:
            continue
        origin = getattr(module, "__file__", None)
        path = Path(origin).resolve() if origin else None
        if (
            path is None
            or not path.is_relative_to(runtime)
            or path.relative_to(runtime).as_posix() not in payloads
        ):
            raise RuntimeError(
                f"module origin is outside the installed release: {name}"
            )

    adapter = Path(bench.create_authority_app.__code__.co_filename).resolve()
    if (
        adapter != runtime / "adapters/opensearch_authority_mcp.py"
        or bench.Authority is not cognition.Authority
    ):
        raise RuntimeError(
            "OpenSearch adapter or authority origin differs from release"
        )
    bridge = Path(bench.__file__).resolve()
    if (
        bridge
        != Path(__file__).resolve().parents[1]
        / "scripts/benchmark_cognition_opensearch.py"
    ):
        raise RuntimeError("OpenSearch bridge origin differs from replay checkout")
    package = runtime / "palimpsest"
    digest = dev.provenance.file_digest
    return {
        "distribution": RELEASE_DISTRIBUTION,
        "engine_version": RELEASE_VERSION,
        "artifact_path": str(wheel),
        "artifact_sha256": artifact_sha256,
        "runtime_origin": str(runtime_module),
        "adapter_origin": str(adapter),
        "runtime_sha256": dev.provenance.canonical_digest(
            [
                (p.relative_to(package).as_posix(), digest(p))
                for p in sorted(package.rglob("*.py"))
            ]
        ),
        "adapter_sha256": digest(adapter),
        "runner_sha256": digest(__file__),
        "bridge_sha256": digest(bridge),
        "public_runner_sha256": digest(dev.__file__),
        "scorer_sha256": digest(dev.scorer.__file__),
        "fixture_sha256": digest(dev.FIXTURE),
        "model_sha256": cog_token.MINILM_MODEL_SHA256,
        "tokenizer_sha256": cog_token.MINILM_TOKENIZER_SHA256,
    }


def run(port, cluster, *, wheel):
    before = bindings(wheel)
    if hasattr(cognition.Authority, "fused_candidates"):
        raise RuntimeError(
            "revisit backend coverage before running this default-only diagnostic"
        )
    data = dev.load_suite()
    start = perf_counter()
    model = LocalEmbeddings()
    model.embed(["public development readiness"])
    setup = (perf_counter() - start) * 1000
    endpoint = f"http://127.0.0.1:{port}/mcp"
    with (
        disposable_scope(port, cluster, model, "desk") as store,
        disposable_scope(port, cluster, model, "other") as other,
    ):
        keys = seed_scopes(store, other, data["corpus"])
        with bench.bridge(other, endpoint) as control:
            verify_seed(control, keys, data["corpus"], False)
        with bench.bridge(store, endpoint) as source:
            verify_seed(source, keys, data["corpus"], True)
            rows = [r for c in data["cases"] for r in measure(source, c, keys)]
    if bindings(wheel) != before:
        raise RuntimeError("replay inputs changed")
    return {
        "scope": "public-development-only",
        "bindings": before,
        "artifact": {
            "distribution": before["distribution"],
            "version": before["engine_version"],
            "path": before["artifact_path"],
            "sha256": before["artifact_sha256"],
        },
        "engine": {
            "version": before["engine_version"],
            "origin": before["runtime_origin"],
        },
        "opensearch_version": "3.9.0",
        "encoder": model.model_id,
        "setup_ms": setup,
        "observations": rows,
        "controls": "Separate workspaces, not within-workspace private ACLs",
        "timing": "First and repeat requests on a ready in-process MCP bridge, including exact revalidation",
        **score_default(rows),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--cluster-uuid", required=True)
    parser.add_argument("--wheel", required=True, type=Path)
    args = parser.parse_args()
    result = run(args.port, args.cluster_uuid, wheel=args.wheel)
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    if result["disagreements"] or not all(r["passed"] for r in result["runs"].values()):
        raise SystemExit(2)
