"""Isolated step runner for published-wheel OpenSearch upgrade checks."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.metadata
import json
import os
import re
import secrets
import sys
import tempfile
from contextlib import contextmanager
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener
from urllib.response import addinfourl

INDEX_PREFIX = "palimpsest-upgrade-"
_CLUSTER_NAME = "palimpsest-authority-contract-test"
_NODE_NAME = "disposable-scale64-node"
_OPENSEARCH_VERSION = "3.9.0"
_NAMESPACE_PREFIX = "released-upgrade-"
_WORKSPACE = "single-writer-contract"
_WRITER_LABEL = "released-upgrade-contract"
_FORGET_REQUEST_ID = "f" * 32


def _validate_index_name(index_name):
    if (
        not isinstance(index_name, str)
        or re.fullmatch(rf"{INDEX_PREFIX}[0-9a-f]{{32}}", index_name) is None
    ):
        raise RuntimeError("refusing non-owned OpenSearch index name")


def _validate_cluster_uuid(cluster_uuid):
    if (
        not isinstance(cluster_uuid, str)
        or not 1 <= len(cluster_uuid) <= 128
        or cluster_uuid == "_na_"
        or cluster_uuid.strip() != cluster_uuid
        or any(ord(char) < 33 or ord(char) > 126 for char in cluster_uuid)
    ):
        raise RuntimeError("invalid disposable cluster UUID")


def _validate_port(port):
    if not isinstance(port, str) or re.fullmatch(r"[1-9][0-9]{0,4}", port) is None:
        raise RuntimeError("invalid disposable OpenSearch port")
    number = int(port)
    if not 1 <= number <= 65535:
        raise RuntimeError("invalid disposable OpenSearch port")
    return number


def verify_cluster(backend, expected_cluster_uuid):
    _validate_cluster_uuid(expected_cluster_uuid)
    root = backend._request("GET", "/", root=True)
    version = root.get("version") if isinstance(root, dict) else None
    if (
        not isinstance(version, dict)
        or root.get("name") != _NODE_NAME
        or root.get("cluster_name") != _CLUSTER_NAME
        or root.get("cluster_uuid") != expected_cluster_uuid
        or version.get("distribution") != "opensearch"
        or version.get("number") != _OPENSEARCH_VERSION
    ):
        raise RuntimeError("wrong disposable node identity")


def _index_info(backend, index_name):
    result = backend._request("GET", "")
    if not isinstance(result, dict) or set(result) != {index_name}:
        raise RuntimeError("index identity changed")
    info = result[index_name]
    if not isinstance(info, dict) or info.get("aliases") not in ({}, None):
        raise RuntimeError("index identity changed")
    return info


def _identity_from_info(info):
    settings = info.get("settings")
    index_settings = settings.get("index") if isinstance(settings, dict) else None
    index_uuid = (
        index_settings.get("uuid") if isinstance(index_settings, dict) else None
    )
    if not isinstance(index_uuid, str) or not index_uuid or index_uuid == "_na_":
        raise RuntimeError("index identity changed")
    return index_uuid


def verify_owned(backend, index_name, expected_cluster_uuid, expected_index_uuid):
    _validate_index_name(index_name)
    if backend.index != index_name:
        raise RuntimeError("index identity changed")
    verify_cluster(backend, expected_cluster_uuid)
    if _identity_from_info(_index_info(backend, index_name)) != expected_index_uuid:
        raise RuntimeError("index identity changed")


def _mapping_digest(backend, index_name):
    info = _index_info(backend, index_name)
    mapping = info.get("mappings")
    if not isinstance(mapping, dict):
        raise RuntimeError("authority mapping is unavailable")
    encoded = json.dumps(
        mapping, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def create_index(backend, mapping, expected_cluster_uuid):
    index_name = backend.index
    _validate_index_name(index_name)
    verify_cluster(backend, expected_cluster_uuid)
    missing = backend._request("GET", "", allow_not_found=True)
    error = missing.get("error") if isinstance(missing, dict) else None
    if not (
        isinstance(missing, dict)
        and missing.get("status") == 404
        and isinstance(error, dict)
        and error.get("type") == "index_not_found_exception"
    ):
        raise RuntimeError("refusing to create over an existing or unverifiable index")
    reply = backend._request(
        "PUT",
        "",
        {
            "settings": {
                "index": {
                    "number_of_replicas": 0,
                    "knn": True,
                    "knn.derived_source.enabled": False,
                }
            },
            "mappings": mapping,
        },
    )
    if (
        not isinstance(reply, dict)
        or reply.get("acknowledged") is not True
        or reply.get("index") != index_name
    ):
        raise RuntimeError("disposable index creation not confirmed")
    verify_cluster(backend, expected_cluster_uuid)
    info = _index_info(backend, index_name)
    index_uuid = _identity_from_info(info)
    settings = info["settings"]["index"]
    nested = settings.get("knn.derived_source", {})
    derived = settings.get("knn.derived_source.enabled")
    if isinstance(nested, dict) and "enabled" in nested:
        if "knn.derived_source.enabled" in settings and derived != nested["enabled"]:
            raise RuntimeError("disposable index settings were not preserved")
        derived = nested["enabled"]
    if (
        not isinstance(nested, dict)
        or str(settings.get("number_of_replicas")) != "0"
        or not (settings.get("knn") is True or settings.get("knn") == "true")
        or not (derived is False or derived == "false")
    ):
        raise RuntimeError("disposable index settings were not preserved")
    return index_uuid


class _SyntheticEmbeddings:
    model_id = "released-opensearch-upgrade-2d-v1"

    def __init__(self, batch_type):
        self._batch_type = batch_type

    def embed(self, texts):
        return self._batch_type(
            self.model_id,
            2,
            tuple((1.0, 0.0) for _ in texts),
        )


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


def _import_first(names):
    for name in names:
        try:
            return importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name != name:
                raise
    raise RuntimeError("published release is missing a required module")


def _release_bindings(target, expected_version):
    package = importlib.import_module("palimpsest")
    client_module = importlib.import_module("palimpsest.authority_client")
    batch_module = importlib.import_module("palimpsest.embedding_provider")
    authority_module = _import_first(
        ("palimpsest.opensearch_authority", "palimpsest.domains.opensearch.authority")
    )
    native_module = _import_first(
        (
            "palimpsest.native_search_backends",
            "palimpsest.domains.vectors.native_search_backends",
        )
    )
    adapter_module = importlib.import_module("adapters.opensearch_authority_mcp")
    modules = {
        "palimpsest": package,
        "authority_client": client_module,
        "embedding_provider": batch_module,
        "opensearch_authority": authority_module,
        "native_search_backends": native_module,
        "opensearch_adapter": adapter_module,
    }
    origins = {}
    for name, module in modules.items():
        origin = getattr(module, "__file__", None)
        if not isinstance(origin, str):
            raise RuntimeError(f"published module has no file origin: {name}")
        path = Path(origin).resolve()
        if not path.is_relative_to(target):
            raise RuntimeError(f"published module escaped installed target: {name}")
        origins[name] = str(path)
    installed_version = importlib.metadata.version("palimpsest-memory")
    if installed_version != expected_version:
        raise RuntimeError(
            "published distribution version differs from requested release"
        )
    return {
        "version": installed_version,
        "origins": origins,
        "authority_type": authority_module.OpenSearchAuthority,
        "backend_type": native_module.NativeOpenSearchVectorStore,
        "batch_type": batch_module.EmbeddingBatch,
        "client_type": client_module.AuthorityClient,
        "credentials_type": adapter_module.AuthorityCredentials,
        "app_factory": adapter_module.create_authority_app,
    }


def _backend(backend_type, port, index):
    _validate_index_name(index)
    number = _validate_port(port)
    client = backend_type(
        f"http://127.0.0.1:{number}",
        index,
        2,
        auth_mode="none",
        timeout=10,
    )
    client._tls_opener = build_opener(ProxyHandler({}), _NoRedirect()).open
    return client


def _manifest_path(path):
    target = Path(path).resolve()
    parent = target.parent
    if (
        not parent.is_dir()
        or parent.stat().st_uid != os.getuid()
        or parent.stat().st_mode & 0o077
    ):
        raise RuntimeError("upgrade manifest directory must be private and owned")
    return target


def _save_manifest(path, value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    fd, name = tempfile.mkstemp(prefix=".identity-", dir=path.parent)
    temporary = Path(name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(payload)
            output.flush()
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _load_manifest(path, index, cluster_uuid):
    path = _manifest_path(path)
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise RuntimeError("invalid upgrade identity manifest")
    required = {
        "index",
        "cluster_uuid",
        "index_uuid",
        "mapping_sha256",
        "namespace",
        "workspace",
        "current",
        "forget",
        "forget_request_id",
        "post",
    }
    if not required <= value.keys():
        raise RuntimeError("incomplete upgrade identity manifest")
    if value["index"] != index or value["cluster_uuid"] != cluster_uuid:
        raise RuntimeError("upgrade identity manifest disagrees with requested fixture")
    _validate_index_name(value["index"])
    _validate_cluster_uuid(value["cluster_uuid"])
    if not isinstance(value["index_uuid"], str) or not value["index_uuid"]:
        raise RuntimeError("upgrade index UUID is not pinned")
    if (
        not isinstance(value["mapping_sha256"], str)
        or re.fullmatch(r"[0-9a-f]{64}", value["mapping_sha256"]) is None
    ):
        raise RuntimeError("upgrade mapping digest is invalid")
    return path, value


def _verify_manifest(backend, manifest):
    verify_owned(
        backend,
        manifest["index"],
        manifest["cluster_uuid"],
        manifest["index_uuid"],
    )
    if _mapping_digest(backend, manifest["index"]) != manifest["mapping_sha256"]:
        raise RuntimeError("authority mapping changed during release upgrade")
    verify_owned(
        backend,
        manifest["index"],
        manifest["cluster_uuid"],
        manifest["index_uuid"],
    )


def _store(bindings, backend, namespace, workspace, manifest=None):
    store = bindings["authority_type"](
        backend,
        _SyntheticEmbeddings(bindings["batch_type"]),
        namespace,
        workspace,
    )
    store.verify()
    if manifest is not None:
        _verify_manifest(backend, manifest)
    return store


@contextmanager
def _authenticated_client(bindings, store, namespace, workspace):
    read_token = secrets.token_hex(32)
    write_token = secrets.token_hex(32)
    credentials = bindings["credentials_type"](
        read_token,
        write_token,
        workspace,
        writer_label=_WRITER_LABEL,
    )
    app = bindings["app_factory"](store, credentials)
    endpoint = "http://127.0.0.1:8765/mcp"
    client = bindings["client_type"](
        endpoint,
        namespace,
        workspace,
        read_token,
        write_token,
        timeout=4,
    )

    from starlette.testclient import TestClient

    with TestClient(app, base_url=endpoint, client=("127.0.0.1", 12345)) as transport:

        def local_request(request, *, timeout):
            response = transport.post(
                request.full_url,
                headers=dict(request.header_items()),
                content=request.data,
            )
            headers = Message()
            headers["Content-Type"] = response.headers.get(
                "content-type", "application/json"
            )
            return addinfourl(
                BytesIO(response.content), headers, endpoint, response.status_code
            )

        with patch.object(client._opener, "open", side_effect=local_request):
            yield client


def _active(store, ident, expected_content, expected_revision):
    record = store.inspect(ident)
    if (
        record.get("id") != ident
        or record.get("content") != expected_content
        or record.get("revision") != expected_revision
        or record.get("state", "active") != "active"
    ):
        raise RuntimeError("active synthetic record identity changed")
    return record


def _recall(client, query, ident, revision):
    result = client.search_hybrid(query, limit=8)
    rows = result.get("results") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("authenticated recall returned an invalid envelope")
    matches = [row for row in rows if isinstance(row, dict) and row.get("id") == ident]
    if len(matches) != 1 or matches[0].get("revision") != revision:
        raise RuntimeError(
            "authenticated recall missed exact synthetic record revision"
        )


def _document(backend, manifest, ident):
    _verify_manifest(backend, manifest)
    document = backend._request("GET", f"/_doc/{ident}")
    if (
        not isinstance(document, dict)
        or document.get("found") is not True
        or document.get("_index") != manifest["index"]
        or document.get("_id") != ident
        or not isinstance(document.get("_source"), dict)
    ):
        raise RuntimeError("synthetic authority document identity changed")
    return document["_source"]


def _tombstone(backend, manifest):
    source = _document(backend, manifest, manifest["forget"]["id"])
    if (
        source.get("state") != "forgotten"
        or source.get("revision") != 2
        or "content" in source
        or "vector" in source
    ):
        raise RuntimeError("forgotten synthetic record is not a payload-free tombstone")
    return source


def _check_before_write(bindings, backend, manifest):
    _verify_manifest(backend, manifest)
    store = _store(
        bindings, backend, manifest["namespace"], manifest["workspace"], manifest
    )
    current = _active(
        store,
        manifest["current"]["id"],
        manifest["current"]["content"],
        1,
    )
    _active(store, manifest["forget"]["id"], manifest["forget"]["content"], 1)
    with _authenticated_client(
        bindings, store, manifest["namespace"], manifest["workspace"]
    ) as client:
        _recall(client, current["content"], current["id"], 1)
    _verify_manifest(backend, manifest)
    return {"current_id": current["id"], "current_revision": current["revision"]}


def _write_upgrade(bindings, backend, manifest_path, manifest):
    _verify_manifest(backend, manifest)
    store = _store(
        bindings, backend, manifest["namespace"], manifest["workspace"], manifest
    )
    _active(store, manifest["current"]["id"], manifest["current"]["content"], 1)
    _active(store, manifest["forget"]["id"], manifest["forget"]["content"], 1)
    post_content = f"Amber Kite post-switch record {manifest['index'][-12:]}"
    post_request_id = f"upgrade-post-{manifest['index'][-24:]}"
    with _authenticated_client(
        bindings, store, manifest["namespace"], manifest["workspace"]
    ) as client:
        post = client.remember(
            post_content, "synthetic-upgrade", request_id=post_request_id
        )
        if (
            not isinstance(post, dict)
            or post.get("revision") != 1
            or not isinstance(post.get("id"), str)
        ):
            raise RuntimeError("post-switch record write was not confirmed")
        manifest["post"] = {
            "id": post["id"],
            "content": post_content,
            "request_id": post_request_id,
            "revision": 1,
        }
        _save_manifest(manifest_path, manifest)
        forgotten = client.forget(
            manifest["forget"]["id"],
            expected_revision=1,
            request_id=manifest["forget_request_id"],
        )
        if (
            not isinstance(forgotten, dict)
            or forgotten.get("id") != manifest["forget"]["id"]
            or forgotten.get("status") != "deleted"
            or forgotten.get("revision") != 2
        ):
            raise RuntimeError("post-switch forget was not confirmed")
        _tombstone(backend, manifest)
        _recall(client, post_content, post["id"], 1)
        forgotten_search = client.search_hybrid(manifest["forget"]["content"], limit=8)
        rows = (
            forgotten_search.get("results")
            if isinstance(forgotten_search, dict)
            else None
        )
        if not isinstance(rows, list) or any(
            isinstance(row, dict) and row.get("id") == manifest["forget"]["id"]
            for row in rows
        ):
            raise RuntimeError("forgotten record remained recallable after upgrade")
    _verify_manifest(backend, manifest)
    return {"post_id": manifest["post"]["id"], "forgotten_id": manifest["forget"]["id"]}


def _check_after_write(bindings, backend, manifest):
    if not isinstance(manifest["post"], dict):
        raise RuntimeError("post-switch record identity was not recorded")
    _verify_manifest(backend, manifest)
    store = _store(
        bindings, backend, manifest["namespace"], manifest["workspace"], manifest
    )
    current = _active(
        store, manifest["current"]["id"], manifest["current"]["content"], 1
    )
    post = _active(store, manifest["post"]["id"], manifest["post"]["content"], 1)
    tombstone = _tombstone(backend, manifest)
    if bindings["version"] == "0.22.0":
        if (
            not isinstance(tombstone.get("retention_request_id"), str)
            or not tombstone["retention_request_id"]
            or not isinstance(tombstone.get("retention_receipt"), dict)
        ):
            raise RuntimeError(
                "post-switch forget receipt marker is missing from the backend document"
            )
        with _authenticated_client(
            bindings, store, manifest["namespace"], manifest["workspace"]
        ) as client:
            _recall(client, post["content"], post["id"], 1)
            result = client.forget_receipt(
                manifest["forget"]["id"],
                expected_revision=1,
                request_id=manifest["forget_request_id"],
            )
            if (
                not isinstance(result, dict)
                or result.get("id") != manifest["forget"]["id"]
                or result.get("status") != "deleted"
                or result.get("revision") != 2
                or result.get("request_id") != manifest["forget_request_id"]
            ):
                raise RuntimeError("post-switch forget receipt did not survive reopen")
    else:
        with _authenticated_client(
            bindings, store, manifest["namespace"], manifest["workspace"]
        ) as client:
            _recall(client, post["content"], post["id"], 1)
    _verify_manifest(backend, manifest)
    return {
        "current": {"id": current["id"], "revision": current["revision"]},
        "post": {"id": post["id"], "revision": post["revision"]},
        "forgotten": {
            "id": manifest["forget"]["id"],
            "revision": tombstone["revision"],
        },
    }


def _seed(bindings, backend, index, cluster_uuid, manifest_path):
    verify_cluster(backend, cluster_uuid)
    namespace = _NAMESPACE_PREFIX + index[-24:]
    store = bindings["authority_type"](
        backend,
        _SyntheticEmbeddings(bindings["batch_type"]),
        namespace,
        _WORKSPACE,
    )
    index_uuid = create_index(backend, store._mapping(), cluster_uuid)
    store.verify()
    verify_owned(backend, index, cluster_uuid, index_uuid)
    mapping_sha256 = _mapping_digest(backend, index)
    verify_owned(backend, index, cluster_uuid, index_uuid)
    manifest = {
        "index": index,
        "cluster_uuid": cluster_uuid,
        "index_uuid": index_uuid,
        "mapping_sha256": mapping_sha256,
        "namespace": namespace,
        "workspace": _WORKSPACE,
        "current": {
            "id": None,
            "content": f"Cerulean Orchid current note {index[-12:]}",
            "revision": 1,
        },
        "forget": {
            "id": None,
            "content": f"Cerulean Orchid forget target {index[-12:]}",
            "revision": 1,
        },
        "forget_request_id": _FORGET_REQUEST_ID,
        "post": None,
    }
    _save_manifest(manifest_path, manifest)
    current = store.remember(
        manifest["current"]["content"],
        "synthetic-upgrade",
        request_id=f"upgrade-current-{index[-24:]}",
    )
    manifest["current"]["id"] = current["id"]
    _save_manifest(manifest_path, manifest)
    forgotten = store.remember(
        manifest["forget"]["content"],
        "synthetic-upgrade",
        request_id=f"upgrade-forget-{index[-24:]}",
    )
    manifest["forget"]["id"] = forgotten["id"]
    _save_manifest(manifest_path, manifest)
    _verify_manifest(backend, manifest)
    _active(store, manifest["current"]["id"], manifest["current"]["content"], 1)
    _active(store, manifest["forget"]["id"], manifest["forget"]["content"], 1)
    return {"current_id": current["id"], "forget_id": forgotten["id"]}


def _run_phase(bindings, args):
    if args.phase == "probe":
        return {"status": "imports_verified"}
    if args.phase not in {
        "seed",
        "verify-prewrite",
        "upgrade-write",
        "verify-postwrite",
    }:
        raise RuntimeError("unsupported release upgrade phase")
    port = str(_validate_port(args.port))
    _validate_cluster_uuid(args.cluster_uuid)
    _validate_index_name(args.index)
    manifest_path = _manifest_path(args.manifest)
    backend = _backend(bindings["backend_type"], port, args.index)
    if args.phase == "seed":
        if manifest_path.exists():
            raise RuntimeError("refusing to reuse an existing upgrade manifest")
        return _seed(bindings, backend, args.index, args.cluster_uuid, manifest_path)
    path, manifest = _load_manifest(manifest_path, args.index, args.cluster_uuid)
    if args.phase == "verify-prewrite":
        return _check_before_write(bindings, backend, manifest)
    if args.phase == "upgrade-write":
        return _write_upgrade(bindings, backend, path, manifest)
    if args.phase == "verify-postwrite":
        return _check_after_write(bindings, backend, manifest)
    raise RuntimeError("unsupported release upgrade phase")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-dir", required=True, type=Path)
    parser.add_argument("--expected-version", required=True)
    parser.add_argument(
        "--phase",
        required=True,
        choices=(
            "probe",
            "seed",
            "verify-prewrite",
            "upgrade-write",
            "verify-postwrite",
        ),
    )
    parser.add_argument("--index")
    parser.add_argument("--port")
    parser.add_argument("--cluster-uuid")
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args(argv)
    target = args.target_dir.resolve(strict=True)
    metadata = target.stat()
    if metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        raise RuntimeError("installed wheel target must be private and owned")
    sys.path.insert(0, str(target))
    bindings = _release_bindings(target, args.expected_version)
    before = {"version": bindings["version"], **bindings["origins"]}
    result = _run_phase(bindings, args)
    after_bindings = _release_bindings(target, args.expected_version)
    after = {"version": after_bindings["version"], **after_bindings["origins"]}
    if before != after:
        raise RuntimeError("published release imports changed during phase")
    print(
        json.dumps(
            {
                "version": bindings["version"],
                "before": before,
                "after": after,
                "result": result,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
