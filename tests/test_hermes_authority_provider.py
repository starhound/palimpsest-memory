"""Palimpsest owns Hermes' built-in memory: provider load, authority CRUD, recall.

What is REAL here: Hermes' ``MemoryProvider`` contract and plugin loader
(``plugins.memory.load_memory_provider``), the host hook
(``tools.memory_provider_store``), ``tools.memory_tool.make_memory_store`` and its tool
entry point, ``tools.memory_tool_store.MemoryStore``, Palimpsest's own
``authority_client.AuthorityClient``, this repository's provider and store modules laid out
exactly as the installer deploys them, and an HTTP JSON-RPC transport.

What is SYNTHETIC: the authority itself. ``SyntheticAuthority`` keeps memory in a dict and
scores recall with a small hashed-token "embedding"; it enforces the reviewed tool surface
(read/write credential roles, exact scope in ``memory_health``, unknown argument rejection,
revision compare-and-swap) so the transport, credential and CAS paths are exercised for
real. ``test_store_against_the_real_authority_surface`` repeats the round trip against the
repository's actual ``create_authority_app`` when the MCP extra is installed.

Run with::

    PALIMPSEST_HERMES_SOURCE=/path/to/hermes-agent \\
        python -m pytest tests/test_hermes_authority_provider.py

The Hermes checkout must be importable (its own dependencies and the shipped provider-store
compatibility patch installed). Generic discovery can skip without this fixture; the dedicated
Hermes native integration workflow requires this suite and rejects skips.
"""
from __future__ import annotations

import json
import hashlib
import math
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
HERMES_SOURCE = Path(os.environ.get("PALIMPSEST_HERMES_SOURCE", REPO / ".ci-hermes-source"))

if HERMES_SOURCE.is_dir() and str(HERMES_SOURCE) not in sys.path:
    sys.path.insert(0, str(HERMES_SOURCE))

try:  # Hermes' own store, hook, tool and loader — the surfaces this provider integrates with.
    from agent.memory_provider import MemoryProvider
    from plugins.memory import load_memory_provider
    from tools import memory_tool
    from tools.memory_provider_store import UnavailableMemoryStore
    from tools.memory_tool_store import ENTRY_DELIMITER, MemoryStore

    from adapters.hermes_authority import PalimpsestProvider
    from adapters.hermes_authority_store import (
        AuthorityConfigError, PalimpsestMemoryStore, load_authority_settings, read_token_file)

    HERMES_IMPORT_ERROR = ""
except Exception as exc:  # noqa: BLE001 - a checkout without its dependencies is a skip
    HERMES_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

READ_TOKEN = "r" * 40
WRITE_TOKEN = "w" * 40
NAMESPACE = "agent/default"
WORKSPACE = "profile"
DIMENSION = 8

_MEMORY_TOOL_ARGS = {
    "memory_health": set(),
    "memory_usage": set(),
    "memory_browse": {"limit", "offset"},
    "memory_inspect": {"id"},
    "memory_remember": {"content", "source", "category", "request_id"},
    "memory_correct": {"id", "content", "source", "expected_revision"},
    "memory_forget": {"id", "expected_revision", "request_id"},
    "memory_forget_receipt": {"id", "expected_revision", "request_id"},
    "memory_search_hybrid": {"query", "limit", "prefetch"},
}
_WRITE_TOOLS = frozenset({"memory_remember", "memory_correct", "memory_forget"})


class ToolError(Exception):
    """A refusal the authority reports inside a successful JSON-RPC envelope."""


_STOPWORDS = frozenset(
    "the a an is are was were be been when what which who how why of to for in on at and or it "
    "this that these those do does did with from by as".split())


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", str(text).lower())


def _significant(text: str) -> set[str]:
    return {token for token in _tokens(text) if token not in _STOPWORDS}


def _embed(text: str) -> list[float]:
    """Deterministic 8-bucket hashed embedding; stands in for the authority's model."""
    vector = [0.0] * DIMENSION
    for token in _tokens(text):
        bucket = int.from_bytes(hashlib.blake2b(token.encode(), digest_size=8).digest(), "big")
        vector[bucket % DIMENSION] += 1.0
    return vector


def _cosine(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right))
    if not dot:
        return 0.0
    norm = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    return dot / norm if norm else 0.0


class SyntheticAuthority:
    """In-memory stand-in for the OpenSearch authority, served over real HTTP."""

    def __init__(self, *, read_token: str = READ_TOKEN, write_token: str = WRITE_TOKEN,
                 namespace: str = NAMESPACE, workspace: str = WORKSPACE):
        self.read_token, self.write_token = read_token, write_token
        self.namespace, self.workspace = namespace, workspace
        self.rows: dict[str, dict] = {}
        self.sequence = 0
        self.embedding_calls = 0
        self.calls: list[tuple[str, str, dict]] = []
        self.requests: list[dict] = []
        self.before_write: Callable[[], None] | None = None  # one-shot: a concurrent writer acts
        self._next = 0
        self._server = None
        self._thread = None

    # -- seeded state -------------------------------------------------------

    def seed(self, content: str, *, source: str = "hermes-builtin:memory",
             category: str = "general") -> dict:
        return self.remember(content, source, category)

    def role_for(self, authorization: str) -> str:
        for role, token in (("write", self.write_token), ("read", self.read_token)):
            if authorization == "Bearer " + token:
                return role
        return ""

    # -- authority operations ----------------------------------------------

    def _public(self, row: dict) -> dict:
        return {"id": row["id"], "namespace": self.namespace, "workspace": self.workspace,
                "revision": row["revision"], "updated_at": row["updated_at"],
                "content": row["content"], "source": row["source"],
                "category": row["category"], "entities": [], "status": "active"}

    def _touch(self, row: dict) -> None:
        self.sequence += 1
        row["updated_at"] = f"{self.sequence:08d}"

    def remember(self, content: str, source: str, category: str = "general",
                 request_id: str | None = None) -> dict:
        if not isinstance(content, str) or not content or len(content) > 4096:
            raise ToolError("content must be a non-empty bounded string")
        if request_id is not None:
            for row in self.rows.values():
                if row.get("request_id") == request_id:
                    if row["content"] != content:
                        raise ToolError("request id is already bound")
                    return self._public(row)
        self._next += 1
        ident = hashlib.sha256(f"{self.workspace}:{self._next}".encode()).hexdigest()
        row = {"id": ident, "content": content, "source": source, "category": category,
               "revision": 1, "request_id": request_id, "vector": _embed(content)}
        self.embedding_calls += 1
        self._touch(row)
        self.rows[ident] = row
        return self._public(row)

    def _at_revision(self, ident: str, expected_revision) -> dict:
        if type(expected_revision) is not int or expected_revision < 1:
            raise ToolError("expected_revision must be a positive integer")
        row = self.rows.get(ident)
        if row is None or row.get("forgotten"):
            raise ToolError("memory not available")
        if row["revision"] != expected_revision:
            raise ToolError("memory revision changed; inspect before retrying")
        return row

    def correct(self, ident: str, content: str, source: str, expected_revision: int) -> dict:
        row = self._at_revision(ident, expected_revision)
        if not isinstance(content, str) or not content or len(content) > 4096:
            raise ToolError("content must be a non-empty bounded string")
        row.update(content=content, source=source, revision=row["revision"] + 1,
                   vector=_embed(content))
        self.embedding_calls += 1
        self._touch(row)
        return self._public(row)

    def forget(self, ident: str, expected_revision: int, request_id: str | None = None) -> dict:
        row = self.rows.get(ident)
        if request_id is not None:
            token = hashlib.sha256(json.dumps((self.namespace, self.workspace, request_id),
                                              separators=(',', ':')).encode()).hexdigest()
            if row is not None and row.get("forgotten") and row.get("forget_request_id") == token:
                receipt = row["forget_receipt"]
                if receipt.get("expected_revision") != expected_revision:
                    raise ToolError("memory not available")
                return self._forget_result(ident, request_id, receipt)
        row = self._at_revision(ident, expected_revision)
        row["forgotten"] = True
        self._touch(row)
        revision = row["revision"] + 1
        result = {"id": ident, "status": "deleted", "revision": revision}
        if request_id is not None:
            def digest(*items):
                return hashlib.sha256(json.dumps(items, separators=(',', ':')).encode()).hexdigest()
            version, actor = 'opensearch-forget-v1', 'synthetic-writer'
            scope = {'namespace': self.namespace, 'workspace': self.workspace}
            token = digest(self.namespace, self.workspace, request_id)
            receipt = {
                'contract_version': version, 'operation': 'forget', 'scope': scope,
                'target': ident, 'expected_revision': expected_revision, 'revision': revision,
                'actor': actor, 'digest': digest(version, 'forget', self.namespace, self.workspace,
                                                ident, expected_revision, revision, actor, token),
            }
            row['forget_request_id'], row['forget_receipt'] = token, receipt
            result.update(request_id=request_id, receipt=receipt)
        return result

    @staticmethod
    def _forget_result(ident: str, request_id: str, receipt: dict) -> dict:
        return {"id": ident, "status": "deleted", "revision": receipt["revision"],
                "request_id": request_id, "receipt": dict(receipt)}

    def forget_receipt(self, ident: str, expected_revision: int, request_id: str) -> dict:
        row = self.rows.get(ident)
        if not isinstance(row, dict) or not row.get("forgotten"):
            raise ToolError("memory not available")
        if type(expected_revision) is not int or expected_revision < 1:
            raise ToolError("expected_revision must be a positive integer")
        def digest(*items):
            return hashlib.sha256(json.dumps(items, separators=(',', ':')).encode()).hexdigest()
        token = digest(self.namespace, self.workspace, request_id)
        receipt = row.get('forget_receipt')
        if (row.get('forget_request_id') != token or not isinstance(receipt, dict)
                or receipt.get('target') != ident
                or receipt.get('expected_revision') != expected_revision
                or receipt.get('revision') != row.get('revision')
                or receipt.get('scope') != {'namespace': self.namespace, 'workspace': self.workspace}
                or receipt.get('actor') != 'synthetic-writer'
                or receipt.get('digest') != digest('opensearch-forget-v1', 'forget',
                                                   self.namespace, self.workspace, ident,
                                                   expected_revision, expected_revision + 1,
                                                   'synthetic-writer', token)):
            raise ToolError("memory not available")
        return self._forget_result(ident, request_id, receipt)

    def inspect(self, ident: str) -> dict:
        return self._public(self._at_revision(ident, self.rows[ident]["revision"]))

    def active(self) -> list[dict]:
        return [row for row in self.rows.values() if not row.get("forgotten")]

    def browse(self, limit: int = 20, offset: int = 0) -> dict:
        if type(limit) is not int or not 1 <= limit <= 25 or type(offset) is not int or not 0 <= offset <= 1000:
            raise ToolError("invalid browse window")
        ordered = sorted(self.active(), key=lambda row: (-int(row["updated_at"]), row["id"]))
        page = ordered[offset:offset + limit]
        more = len(ordered) > offset + limit and offset + limit <= 1000
        return {"results": [self._public(row) for row in page],
                "next_offset": offset + limit if more else None}

    def search(self, query: str, limit: int = 5, prefetch: bool = False) -> dict:
        if not isinstance(query, str) or not query.strip():
            raise ToolError("query is required")
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ToolError("limit must be 1 through 20")
        self.embedding_calls += 1
        query_vector = _embed(query)
        wanted = _significant(query)

        def rank(row):
            # Hybrid like the real surface: vector cosine plus lexical evidence.
            overlap = len(wanted & _significant(row["content"])) / len(wanted) if wanted else 0.0
            return 0.5 * _cosine(query_vector, row["vector"]) + 0.5 * overlap

        scored = [(value, row) for row in self.active() for value in [rank(row)] if value > 0]
        scored.sort(key=lambda pair: (-pair[0], pair[1]["id"]))
        results = [{**self._public(row), "score": round(value, 6)}
                   for value, row in scored[:limit]]
        return {"results": results,
                "retrieval_status": "supported" if results else "insufficient_evidence",
                "abstention_reason": None if results else "no_eligible_evidence"}

    # -- HTTP --------------------------------------------------------------

    def dispatch(self, role: str, tool: str, arguments: dict, request_id) -> dict:
        if tool not in _MEMORY_TOOL_ARGS:
            raise ToolError("unsupported memory operation or arguments in OpenSearch authority mode")
        if not isinstance(arguments, dict) or set(arguments) - _MEMORY_TOOL_ARGS[tool]:
            raise ToolError("unsupported memory operation or arguments in OpenSearch authority mode")
        if not role:
            raise ToolError("unauthorized")
        if tool == "memory_health":
            return {"status": "ok", "engine": "Palimpsest", "memory_backend": "opensearch",
                    "authoritative": True, "schema": "synthetic-authority-v1",
                    "namespace": self.namespace, "workspace": self.workspace,
                    "embedding_dimension": DIMENSION, "credential_role": role}
        if tool in _WRITE_TOOLS:
            if role != "write":
                raise ToolError("write credential required")
            if self.before_write is not None:
                hook, self.before_write = self.before_write, None
                hook()
            if tool == "memory_remember":
                return self.remember(**arguments)
            if tool == "memory_correct":
                return self.correct(arguments["id"], arguments["content"], arguments["source"],
                                    arguments["expected_revision"])
            return self.forget(arguments['id'], arguments['expected_revision'], arguments.get('request_id'))
        if tool == "memory_usage":
            return {"status": "ok"}
        if tool == "memory_forget_receipt":
            if role != "write":
                raise ToolError("write credential required")
            return self.forget_receipt(arguments['id'], arguments['expected_revision'],
                                       arguments['request_id'])
        if tool == "memory_browse":
            return self.browse(**arguments)
        if tool == "memory_inspect":
            return self.inspect(**arguments)
        if tool == "memory_search_hybrid":
            return self.search(**arguments)
        raise ToolError("unsupported memory operation")

    def start(self) -> str:
        authority = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002 - stdlib signature
                return

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                authorization = self.headers.get("Authorization", "")
                try:
                    request = json.loads(raw)
                except ValueError:
                    self.send_error(400)
                    return
                authority.requests.append(request)
                role = authority.role_for(authorization)
                tool = (request.get("params") or {}).get("name", "")
                arguments = (request.get("params") or {}).get("arguments") or {}
                authority.calls.append((role, tool, dict(arguments)))
                if self.path != "/mcp":
                    self.send_error(404)
                    return
                payload = {"jsonrpc": "2.0", "id": request.get("id")}
                try:
                    if request.get('method') == 'tools/list' and role == 'write':
                        payload['result'] = {'tools': [
                            {'name': 'memory_forget', 'annotations': {'readOnlyHint': False},
                             'inputSchema': {
                                 'required': ['id', 'expected_revision'],
                                 'additionalProperties': False,
                                 'properties': {
                                     'id': {'type': 'string'},
                                     'expected_revision': {'type': 'integer'},
                                     'request_id': {'anyOf': [{'type': 'string'}, {'type': 'null'}]},
                                 },
                             }},
                            {'name': 'memory_forget_receipt',
                             'annotations': {'readOnlyHint': True},
                             'inputSchema': {
                                 'required': ['id', 'expected_revision', 'request_id'],
                                 'additionalProperties': False,
                                 'properties': {
                                     'id': {'type': 'string'},
                                     'expected_revision': {'type': 'integer'},
                                     'request_id': {'type': 'string'},
                                 },
                             }},
                        ]}
                    else:
                        payload["result"] = {"structuredContent": authority.dispatch(
                            role, tool, arguments, request.get("id"))}
                except ToolError as exc:
                    payload["result"] = {"isError": True,
                                         "content": [{"type": "text", "text": str(exc)}]}
                raw_response = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw_response)))
                self.end_headers()
                self.wfile.write(raw_response)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{self._server.server_port}/mcp"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(5)
        self._server = self._thread = None

    # -- assertions helpers -------------------------------------------------

    def write_calls(self) -> list[tuple[str, str, dict]]:
        return [call for call in self.calls if call[1] in _WRITE_TOOLS]

    def contents(self) -> list[str]:
        return [row["content"] for row in self.active()]

    def snapshot(self) -> dict[str, tuple[int, str]]:
        return {row["id"]: (row["revision"], row["content"]) for row in self.active()}


@unittest.skipIf(HERMES_IMPORT_ERROR, f"Hermes checkout unavailable: {HERMES_IMPORT_ERROR}")
class HermesAuthorityTests(unittest.TestCase):
    """Base fixture: a disposable profile, the deployed plugin layout, a synthetic authority."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="palimpsest-hermes-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = self.root / "profile"
        (self.home / "plugins" / "palimpsest").mkdir(parents=True)
        (self.home / "palimpsest" / "credentials").mkdir(parents=True)
        self.environment = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.authority = SyntheticAuthority()
        self.endpoint = self.authority.start()
        self.addCleanup(self.authority.stop)
        self.write_config()
        self.write_tokens()
        self.install_plugin()

    # -- profile files ------------------------------------------------------

    def write_config(self, *, endpoint=None, namespace=NAMESPACE, workspace=WORKSPACE,
                     auto_approve=True, write_credential=True, extra=None) -> None:
        config = {
            "endpoint": endpoint or self.endpoint,
            "namespace": namespace,
            "workspace": workspace,
            "hermes_home": str(self.home.resolve()),
            "read_token_file": str(self.home / "palimpsest" / "credentials" / "read.token"),
            "auto_approve_background": auto_approve,
        }
        if write_credential:
            config["write_token_file"] = str(self.home / "palimpsest" / "credentials" / "write.token")
        config.update(extra or {})
        self._write(self.home / "plugins" / "palimpsest" / "authority.json",
                    json.dumps(config), 0o600)

    def write_tokens(self, read_token=READ_TOKEN, write_token=WRITE_TOKEN) -> None:
        self._write(self.home / "palimpsest" / "credentials" / "read.token", read_token, 0o600)
        self._write(self.home / "palimpsest" / "credentials" / "write.token", write_token, 0o600)

    def write_hermes_config(self) -> None:
        self._write(self.home / "config.yaml",
                    "memory:\n  provider: palimpsest\n  provider_store: true\n"
                    "  memory_enabled: true\n  user_profile_enabled: true\n", 0o600)

    @staticmethod
    def _write(path: Path, text: str, mode: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)

    def install_plugin(self) -> None:
        """Lay out the plugin exactly as the installer deploys it."""
        plugin = self.home / "plugins" / "palimpsest"
        shutil.copyfile(REPO / "integrations" / "hermes" / "authority.py", plugin / "__init__.py")
        shutil.copyfile(REPO / "integrations" / "hermes" / "authority_store.py",
                        plugin / "hermes_authority_store.py")
        for name in ('authority_client.py', 'relationship_policy.py'):
            shutil.copyfile(REPO / 'palimpsest' / name, plugin / name)

    # -- host entry points --------------------------------------------------

    def provider(self):
        provider = load_memory_provider("palimpsest", register_skills=False)
        self.assertIsNotNone(provider, "the deployed plugin did not load")
        return provider

    def assert_deployed(self, instance, name):
        """The object came from the deployed plugin copy Hermes loaded, not the source tree."""
        self.assertEqual(type(instance).__name__, name)
        self.assertEqual(type(instance).__module__.split(".")[0], "_hermes_user_memory")

    def make_store(self, **limits):
        self.write_hermes_config()
        return memory_tool.make_memory_store(
            hermes_home=str(self.home),
            memory_char_limit=limits.get("memory_char_limit", 2200),
            user_char_limit=limits.get("user_char_limit", 1375),
            memory_enabled=True, user_profile_enabled=True,
            memory_config={"provider": "palimpsest", "provider_store": True})

    def invoke(self, store, **arguments):
        return json.loads(memory_tool.memory_tool(store=store, **arguments))

    def assert_no_memory_file(self):
        self.assertFalse((self.home / "memories" / "MEMORY.md").exists())
        self.assertFalse((self.home / "memories" / "USER.md").exists())


class ProviderLoadTests(HermesAuthorityTests):
    def test_real_plugin_load_and_host_hook_build_the_authority_store(self):
        provider = self.provider()
        self.assertIsInstance(provider, MemoryProvider)
        self.assert_deployed(provider, "PalimpsestProvider")
        self.assertEqual(provider.name, "palimpsest")
        self.assertTrue(provider.is_available())
        self.assertEqual(provider.unavailable_reason(), "")

        provider.initialize("session-1", hermes_home=str(self.home), platform="test")
        store = provider.create_memory_store(
            hermes_home=str(self.home), memory_char_limit=2200, user_char_limit=1375,
            memory_enabled=True, user_profile_enabled=True)
        self.assertIsInstance(store, MemoryStore)
        self.assert_deployed(store, "PalimpsestMemoryStore")
        store.load_from_disk()
        self.assertEqual((store.memory_entries, store.user_entries), ([], []))

        # The host's own factory resolves the same provider through plugins.memory and
        # adopts the store it returns; no MEMORY.md is created anywhere.
        hosted = self.make_store()
        self.assertIsInstance(hosted, MemoryStore)
        self.assert_deployed(hosted, "PalimpsestMemoryStore")
        hosted.load_from_disk()
        self.assert_no_memory_file()

        # The config-driven route the gateway and ``/memory`` use (no injected config):
        # config.yaml's memory.provider/provider_store alone must select this store.
        from tools.memory_tool import load_on_disk_store

        configured = load_on_disk_store()
        self.assert_deployed(configured, "PalimpsestMemoryStore")
        self.assertEqual(configured.memory_entries, [])
        self.assert_no_memory_file()

    def test_copied_plugin_config_is_rejected_before_foreign_token_read(self):
        other = self.root / "profile-b"
        (other / "plugins" / "palimpsest").mkdir(parents=True)
        shutil.copytree(self.home / "plugins" / "palimpsest",
                        other / "plugins" / "palimpsest", dirs_exist_ok=True)
        # B's config points at A's token files, but home binding must reject before opening them.
        from adapters.hermes_authority_store import AuthorityConfigError, load_authority_settings
        with mock.patch("adapters.hermes_authority_store.read_token_file",
                        side_effect=AssertionError("foreign token read")):
            with self.assertRaisesRegex(AuthorityConfigError, "different Hermes home"):
                load_authority_settings(other)

    def test_no_ambient_credentials_or_private_topology(self):
        (self.home / "plugins" / "palimpsest" / "authority.json").unlink()
        with mock.patch.dict(os.environ, {"PALIMPSEST_TOKEN": "e" * 40,
                                          "PALIMPSEST_NAMESPACE": "ambient",
                                          "PALIMPSEST_ENDPOINT": self.endpoint}):
            provider = self.provider()
            self.assertFalse(provider.is_available())
            self.assertIn("no Palimpsest authority configuration", provider.unavailable_reason())
            self.assertIsNone(provider.create_memory_store(
                hermes_home=str(self.home), memory_char_limit=2200, user_char_limit=1375,
                memory_enabled=True, user_profile_enabled=True))
            store = self.make_store()
            self.assertNotEqual(type(store).__name__, "PalimpsestMemoryStore")  # built-in store

        for source in (REPO / "integrations" / "hermes" / "authority.py",
                       REPO / "integrations" / "hermes" / "authority_store.py"):
            text = source.read_text()
            for forbidden in ("15302", "15300", "/home/", "Path.home()", "os.environ.get('PALIMPSEST"):
                self.assertNotIn(forbidden, text, f"{source.name} carries private topology")

    def test_environment_settings_load_and_file_settings_take_precedence(self):
        settings_path = self.home / "plugins" / "palimpsest" / "authority.json"
        settings_path.unlink()
        environment = {
            "PALIMPSEST_AUTHORITY_ENDPOINT": self.endpoint,
            "PALIMPSEST_AUTHORITY_NAMESPACE": "env-namespace",
            "PALIMPSEST_AUTHORITY_WORKSPACE": "env-workspace",
            "PALIMPSEST_READ_TOKEN": "e" * 40,
            "PALIMPSEST_WRITE_TOKEN": "f" * 40,
        }
        with mock.patch.dict(os.environ, environment, clear=False):
            settings = load_authority_settings(self.home)
        self.assertEqual((settings.endpoint, settings.namespace, settings.workspace),
                         (self.endpoint, "env-namespace", "env-workspace"))
        self.assertEqual((settings.read_token, settings.write_token), ("e" * 40, "f" * 40))
        self.assertTrue(settings.writable)

        self.write_config()
        with mock.patch.dict(os.environ, environment, clear=False):
            settings = load_authority_settings(self.home)
        self.assertEqual((settings.namespace, settings.workspace), (NAMESPACE, WORKSPACE))
        self.assertIsNone(settings.read_token)
        self.assertIsNone(settings.write_token)

    def test_partial_environment_configuration_names_missing_variable_without_token(self):
        (self.home / "plugins" / "palimpsest" / "authority.json").unlink()
        env = {"PALIMPSEST_AUTHORITY_ENDPOINT": self.endpoint,
               "PALIMPSEST_AUTHORITY_NAMESPACE": "env-namespace",
               "PALIMPSEST_READ_TOKEN": "SENSITIVE_ENV_TOKEN_VALUE"}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(AuthorityConfigError) as caught:
                load_authority_settings(self.home)
        self.assertIn("PALIMPSEST_AUTHORITY_WORKSPACE", str(caught.exception))
        self.assertNotIn("SENSITIVE_ENV_TOKEN_VALUE", str(caught.exception))

    def test_environment_authority_rejects_non_loopback_and_never_echoes_token(self):
        (self.home / "plugins" / "palimpsest" / "authority.json").unlink()
        env = {"PALIMPSEST_AUTHORITY_ENDPOINT": "https://example.com/mcp",
               "PALIMPSEST_AUTHORITY_NAMESPACE": "env-namespace",
               "PALIMPSEST_AUTHORITY_WORKSPACE": "env-workspace",
               "PALIMPSEST_READ_TOKEN": "SENSITIVE_ENV_TOKEN_VALUE"}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(AuthorityConfigError) as caught:
                load_authority_settings(self.home)
        self.assertIn("PALIMPSEST_AUTHORITY_ENDPOINT", str(caught.exception))
        self.assertNotIn("SENSITIVE_ENV_TOKEN_VALUE", str(caught.exception))

    def test_environment_configuration_drives_provider_and_store(self):
        (self.home / "plugins" / "palimpsest" / "authority.json").unlink()
        env = {"PALIMPSEST_AUTHORITY_ENDPOINT": self.endpoint,
               "PALIMPSEST_AUTHORITY_NAMESPACE": NAMESPACE,
               "PALIMPSEST_AUTHORITY_WORKSPACE": WORKSPACE,
               "PALIMPSEST_READ_TOKEN": READ_TOKEN,
               "PALIMPSEST_WRITE_TOKEN": WRITE_TOKEN}
        with mock.patch.dict(os.environ, {**env, "HERMES_HOME": str(self.home)}, clear=True):
            provider = self.provider()
            self.assertTrue(provider.is_available())
            provider.initialize("session-env", hermes_home=str(self.home), platform="test")
            store = provider.create_memory_store(
                hermes_home=str(self.home), memory_char_limit=2200, user_char_limit=1375,
                memory_enabled=True, user_profile_enabled=True)
            store.load_from_disk()
            self.assertEqual((store.memory_entries, store.user_entries), ([], []))

    def test_settings_and_credentials_are_validated_against_the_profile(self):
        settings = load_authority_settings(self.home)
        self.assertEqual((settings.namespace, settings.workspace), (NAMESPACE, WORKSPACE))
        self.assertTrue(settings.writable and settings.auto_approve_background)
        self.assertEqual(read_token_file(settings.read_token_file), READ_TOKEN)

        token = self.home / "palimpsest" / "credentials" / "read.token"
        os.chmod(token, 0o644)
        with self.assertRaises(AuthorityConfigError):
            read_token_file(token)
        os.chmod(token, 0o600)
        self.assertEqual(read_token_file(token), READ_TOKEN)

        outside = self.root / "elsewhere.token"
        self._write(outside, READ_TOKEN, 0o600)
        self.write_config(extra={"read_token_file": str(outside)})
        with self.assertRaises(AuthorityConfigError):
            load_authority_settings(self.home)
        self.write_config(extra={"token": READ_TOKEN})
        with self.assertRaises(AuthorityConfigError):
            load_authority_settings(self.home)


class MemoryCrudTests(HermesAuthorityTests):
    def test_memory_tool_crud_round_trip_against_the_authority(self):
        store = self.make_store()
        store.load_from_disk()
        self.assertTrue(store.add("memory", "Release trains leave on Thursday.")["success"])
        self.assertTrue(self.invoke(store, action="add", target="user",
                                    content="Prefers tea over coffee.")["success"])

        rows = {row["content"]: row for row in self.authority.active()}
        self.assertEqual(rows["Release trains leave on Thursday."]["source"], "hermes-builtin:memory")
        self.assertEqual(rows["Release trains leave on Thursday."]["category"], "general")
        self.assertEqual(rows["Prefers tea over coffee."]["source"], "hermes-builtin:user")
        self.assertEqual(rows["Prefers tea over coffee."]["category"], "user_pref")
        self.assertEqual(rows["Release trains leave on Thursday."]["revision"], 1)

        ident = rows["Release trains leave on Thursday."]["id"]
        patched = store.patch("memory", "Thursday", "Friday")
        self.assertTrue(patched["success"], patched)
        row = self.authority.rows[ident]
        self.assertEqual((row["content"], row["revision"]),
                         ("Release trains leave on Friday.", 2))
        self.assertIn("patched_entry_after", patched)

        self.assertTrue(store.remove("user", "tea")["success"])
        self.assertEqual(self.authority.contents(), ["Release trains leave on Friday."])

        reloaded = self.make_store()
        reloaded.load_from_disk()
        self.assertEqual(reloaded.memory_entries, ["Release trains leave on Friday."])
        self.assertEqual(reloaded.user_entries, [])
        self.assert_no_memory_file()

    def test_library_pagination_is_bounded_and_complete(self):
        for index in range(30):
            self.authority.seed(f"Seeded memory number {index:02d}.")
        store = self.make_store(memory_char_limit=6000)
        store.load_from_disk()
        self.assertEqual(len(store.memory_entries), 30)
        self.assertGreaterEqual(len([call for call in self.authority.calls
                                     if call[1] == "memory_browse"]), 2)

    def test_batch_shape_applies_one_change_or_refuses_without_queueing(self):
        store = self.make_store()
        store.load_from_disk()
        self.assertTrue(store.apply_batch("memory", [{"action": "add",
                                                      "content": "Batch entry."}])["success"])
        self.assertTrue(store.add("memory", "Second entry.")["success"])
        self.assertTrue(store.add("memory", "Third entry.")["success"])
        before, writes = self.authority.snapshot(), len(self.authority.write_calls())
        self.assertEqual(len(before), 3)

        # Two removals cannot be expressed by the authority's single-record CAS: refuse,
        # write nothing, and do not queue the work for a later replay.
        refused = store.apply_batch("memory", [
            {"action": "remove", "old_text": "Batch entry."},
            {"action": "remove", "old_text": "Second entry."},
        ])
        self.assertFalse(refused["success"])
        self.assertIn("one add, edit or removal at a time", refused["error"])
        self.assertEqual(self.authority.snapshot(), before)
        self.assertEqual(len(self.authority.write_calls()), writes)

        # A remove + add + patch triple is refused for the same reason.
        triple = store.apply_batch("memory", [
            {"action": "remove", "old_text": "Batch entry."},
            {"action": "add", "content": "One."},
            {"action": "add", "content": "Two."},
        ])
        self.assertFalse(triple["success"])
        self.assertEqual(self.authority.snapshot(), before)
        self.assertEqual(len(self.authority.write_calls()), writes)

    def test_budget_duplicate_and_empty_content_are_refused_before_any_write(self):
        store = self.make_store(memory_char_limit=70, user_char_limit=40)
        store.load_from_disk()
        self.assertTrue(store.add("memory", "x" * 40)["success"])
        writes = len(self.authority.write_calls())
        over = store.add("memory", "y" * 40)
        self.assertFalse(over["success"])
        self.assertIn("exceed the limit", over["error"])
        self.assertEqual(over["current_entries"], ["x" * 40])
        self.assertEqual(len(self.authority.write_calls()), writes)

        duplicate = store.add("memory", "x" * 40)
        self.assertTrue(duplicate["success"])
        self.assertIn("already exists", duplicate["message"])
        self.assertEqual(len(self.authority.write_calls()), writes)
        self.assertFalse(self.invoke(store, action="add", target="memory", content="")["success"])
        self.assertEqual(self.authority.contents(), ["x" * 40])

    def test_duplicate_contents_refuse_the_edit_without_writing(self):
        self.authority.seed("Same fact.")
        self.authority.seed("Same fact.")
        store = self.make_store()
        store.load_from_disk()
        self.assertEqual(store.memory_entries, ["Same fact."])
        refused = store.patch("memory", "Same", "Other")
        self.assertFalse(refused["success"])
        self.assertIn("identical content", refused["error"])
        self.assertEqual(self.authority.write_calls(), [])
        self.assertEqual(self.authority.contents(), ["Same fact.", "Same fact."])

    def test_preexisting_duplicates_report_an_honest_unresolvable_error(self):
        self.authority.seed("Same fact.")
        self.authority.seed("Same fact.")
        store = self.make_store()
        store.load_from_disk()

        # The old advice ("remove one with memory(action=remove)") cannot work: every
        # mutation, removal included, is refused while two identical contents exist, and
        # the tool has no way to choose between the records. Say so instead of pointing at
        # an action that is itself refused.
        refused = store.remove("memory", "Same fact.")
        self.assertFalse(refused["success"])
        self.assertIn("identical content", refused["error"])
        self.assertIn("directly in the Palimpsest authority", refused["error"])
        self.assertNotIn("memory(action=remove)", refused["error"])
        self.assertEqual(self.authority.write_calls(), [])
        self.assertEqual(self.authority.contents(), ["Same fact.", "Same fact."])

    def test_patch_to_existing_content_is_refused_not_silently_forgotten(self):
        self.authority.seed("Alpha fact.")
        self.authority.seed("Beta fact.")
        store = self.make_store(memory_char_limit=4000)
        store.load_from_disk()
        self.assertEqual(sorted(store.memory_entries), ["Alpha fact.", "Beta fact."])
        before = self.authority.snapshot()

        # The patched entry would become identical to another record. A set diff reads that
        # as a lone removal and would silently forget the edited record.
        refused = store.patch("memory", "Alpha fact.", "Beta fact.")
        self.assertFalse(refused["success"], refused)
        self.assertIn("identical content", refused["error"])
        self.assertEqual(self.authority.snapshot(), before)
        self.assertEqual(self.authority.write_calls(), [])
        self.assertEqual(sorted(self.authority.contents()),
                         ["Alpha fact.", "Beta fact."])

    def test_remove_plus_append_cannot_masquerade_as_one_correction(self):
        self.authority.seed("Alpha fact.")
        self.authority.seed("Beta fact.")
        store = self.make_store(memory_char_limit=4000)
        store.load_from_disk()
        before = self.authority.snapshot()
        writes = len(self.authority.write_calls())

        # Exactly one removed and one added with an unchanged length, but the surviving
        # prefix shifts: this is a removal plus an append, not an in-place correction.
        def remove_first_and_append(entries, limit):
            return [*entries[1:], "Gamma fact."], "Moved."

        refused = store._mutate("memory", remove_first_and_append)
        self.assertFalse(refused["success"], refused)
        self.assertIn("one add, edit or removal at a time", refused["error"])
        self.assertEqual(self.authority.snapshot(), before)
        self.assertEqual(len(self.authority.write_calls()), writes)

    def test_library_past_the_old_managed_entry_guard_can_still_be_pruned(self):
        for index in range(1001):
            self.authority.seed(f"Seeded memory number {index:04d}.")
        store = self.make_store(memory_char_limit=40000)
        store.load_from_disk()
        self.assertEqual(len(store.memory_entries), 1001)

        # 1001 managed entries are fully enumerable in the authority's browse window, so
        # the old 1000-entry guard made every write permanently impossible. Pruning works.
        removed = store.remove("memory", "Seeded memory number 0000.")
        self.assertTrue(removed["success"], removed)
        self.assertNotIn("Seeded memory number 0000.", self.authority.contents())
        self.assertEqual(len(self.authority.active()), 1000)

    def test_refuses_an_add_that_would_fill_the_unverifiable_last_browse_page(self):
        from adapters.hermes_authority_store import BROWSE_LIMIT, MAX_BROWSE_OFFSET

        for index in range(MAX_BROWSE_OFFSET + BROWSE_LIMIT - 1):
            self.authority.seed(f"Seeded memory number {index:04d}.")
        store = self.make_store(memory_char_limit=40000)
        store.load_from_disk()
        self.assertEqual(len(store.memory_entries), MAX_BROWSE_OFFSET + BROWSE_LIMIT - 1)
        before = len(self.authority.write_calls())
        result = store.add("memory", "An entry past the safely enumerable window.")
        self.assertFalse(result["success"], result)
        self.assertIn("browse", result["error"])
        self.assertEqual(len(self.authority.write_calls()), before)
        self.assertTrue(store.remove("memory", "Seeded memory number 0000.")["success"])

    def test_explicit_approval_refuses_a_multi_op_batch_before_staging(self):
        store = self.make_store()
        store.load_from_disk()
        self.assertTrue(store.add("memory", "Alpha fact.")["success"])
        self.assertTrue(store.add("memory", "Beta fact.")["success"])
        before = self.authority.snapshot()
        writes = len(self.authority.write_calls())
        pending_dir = self.home / "pending" / "memory"

        # Explicit memory.write_approval runs _pin_matched_entries -> resolve_batch_entries
        # before persisting the pending record. A batch the store cannot replay must be
        # refused there, not reported as staged and left for an approval that will fail.
        with mock.patch("tools.write_approval.write_approval_enabled", return_value=True), \
                mock.patch("tools.write_approval._prompt_inline_memory_approval",
                           return_value=None):
            result = self.invoke(store, action="batch", target="memory", operations=[
                {"action": "remove", "old_text": "Alpha fact."},
                {"action": "add", "content": "Gamma fact."},
            ])
        self.assertFalse(result["success"], result)
        self.assertIn("one add, edit or removal at a time", result["error"])
        self.assertEqual(self.authority.snapshot(), before)
        self.assertEqual(len(self.authority.write_calls()), writes)
        self.assertFalse(pending_dir.exists() and any(pending_dir.iterdir()),
                         "an unreplayable batch was staged for approval")

    def test_explicit_approval_still_stages_a_single_operation(self):
        store = self.make_store()
        store.load_from_disk()
        with mock.patch("tools.write_approval.write_approval_enabled", return_value=True), \
                mock.patch("tools.write_approval._prompt_inline_memory_approval",
                           return_value=None):
            result = self.invoke(store, action="batch", target="memory",
                                 operations=[{"action": "add", "content": "Approved fact."}])
        self.assertTrue(result.get("staged"), result)
        self.assertEqual(len(list((self.home / "pending" / "memory").glob("*.json"))), 1)
        self.assertEqual(self.authority.contents(), [])

    def test_revision_conflict_fails_closed_without_a_file_fallback(self):
        store = self.make_store()
        store.load_from_disk()
        self.assertTrue(store.add("memory", "Alpha fact.")["success"])
        ident = next(iter(self.authority.active()))["id"]

        # A concurrent writer commits between this store's read and its CAS write.
        interfered = []

        def concurrent_writer():
            self.authority.correct(ident, "Someone else fact.", "hermes-builtin:memory", 1)
            interfered.append(True)

        self.authority.before_write = concurrent_writer
        conflict = store.patch("memory", "Alpha", "Gamma")
        self.assertEqual(interfered, [True], "the race was not exercised")
        self.assertFalse(conflict["success"])
        self.assertIn("could not confirm", conflict["error"])
        self.assertEqual(self.authority.contents(), ["Someone else fact."])
        self.assertEqual(self.authority.rows[ident]["revision"], 2)
        self.assertEqual(store.memory_entries, ["Alpha fact."])
        self.assert_no_memory_file()

        # A stale store re-reads before editing, so it targets the current text, never a
        # version it still remembers.
        stale = store.patch("memory", "Someone else", "Delta")
        self.assertTrue(stale["success"], stale)
        self.assertEqual(self.authority.rows[ident]["content"], "Delta fact.")

    def test_scope_and_credential_failures_never_reach_disk(self):
        # Wrong scope: memory_health refuses the client before any mutation is sent.
        self.write_config(namespace="agent/other")
        store = self.make_store()
        store.load_from_disk()
        self.assertEqual((store.memory_entries, store.user_entries), ([], []))
        self.assertFalse(store.add("memory", "Scoped entry.")["success"])
        self.assertEqual(self.authority.write_calls(), [])

        # Read-only profile: reads work, the write path and unattended repair are refused.
        self.write_config(write_credential=False)
        read_only = self.make_store()
        read_only.load_from_disk()
        self.assertFalse(read_only.allows_unattended_maintenance())
        self.assertFalse(read_only.add("memory", "Read-only entry.")["success"])
        self.assertEqual(self.authority.write_calls(), [])
        self.assert_no_memory_file()

        # Unsafe credential file: the host fails closed instead of using MEMORY.md.
        self.write_config()
        os.chmod(self.home / "palimpsest" / "credentials" / "read.token", 0o644)
        unavailable = self.make_store()
        self.assertIsInstance(unavailable, UnavailableMemoryStore)
        self.assertFalse(unavailable.add("memory", "Never stored.")["success"])
        self.assert_no_memory_file()

        # Authority unreachable: refuse, report, and do not touch MEMORY.md.
        self.write_config()
        os.chmod(self.home / "palimpsest" / "credentials" / "read.token", 0o600)
        outage_store = self.make_store()
        self.authority.stop()
        outage = outage_store.add("memory", "Unreachable entry.")
        self.assertFalse(outage["success"])
        self.assertIn("could not confirm", outage["error"])
        self.assert_no_memory_file()

    def test_unattended_maintenance_follows_the_install_policy(self):
        self.write_config(auto_approve=False)
        self.assertFalse(self.make_store().allows_unattended_maintenance())
        self.write_config()
        self.assertTrue(self.make_store().allows_unattended_maintenance())


class RecallTests(HermesAuthorityTests):
    def provider_with_memory(self):
        self.authority.seed("The deploy window is Thursday at 14:00 UTC for the payments "
                            "service.", source="hermes-builtin:memory")
        self.authority.seed("Tea is preferred over coffee in the morning.")
        self.authority.seed("The office cat is named Marble.")
        provider = self.provider()
        provider.initialize("session-recall", hermes_home=str(self.home), platform="test")
        return provider

    def test_prefetch_recalls_via_synthetic_embeddings_and_reports_status(self):
        provider = self.provider_with_memory()
        baseline = self.authority.embedding_calls
        text = provider.prefetch("when is the deploy window?", session_id="s")
        self.assertIn("deploy window", text)
        self.assertIn("RECALLED CONTEXT", text)
        lines = [line for line in text.splitlines() if line.startswith("- [")]
        self.assertGreaterEqual(len(lines), 1)
        self.assertEqual(provider.recall_status().count, len(lines))
        self.assertIn("deploy window", lines[0])  # strongest vector match is first
        searches = [call for call in self.authority.calls if call[1] == "memory_search_hybrid"]
        self.assertEqual(searches[-1][2]["query"], "when is the deploy window?")
        self.assertTrue(searches[-1][2]["prefetch"])
        self.assertLessEqual(searches[-1][2]["limit"], 5)
        self.assertGreater(self.authority.embedding_calls, baseline)

        # The strongest vector match is the deploy memory, not an unrelated one.
        response = self.authority.search("deploy window", limit=3)
        self.assertIn("deploy window", response["results"][0]["content"])

    def test_trivial_prompts_skip_recall(self):
        provider = self.provider_with_memory()
        calls = len(self.authority.calls)
        self.assertEqual(provider.prefetch("thanks", session_id="s"), "")
        self.assertEqual(provider.recall_status().count, 0)
        self.assertEqual(len(self.authority.calls), calls)

    def test_recall_proves_exact_scope_and_credential_role_before_searching(self):
        self.authority.seed("The deploy window is Thursday at 14:00 UTC.")

        def searches():
            return len([call for call in self.authority.calls
                        if call[1] == "memory_search_hybrid"])

        # A namespace that does not match the authority's own health report must not be
        # searched: the provider's recall path used to skip memory_health entirely.
        self.write_config(namespace="agent/other")
        provider = self.provider()
        assert provider is not None
        provider.initialize("scope", hermes_home=str(self.home), platform="test")
        baseline = searches()
        self.assertEqual(provider.prefetch("when is the deploy window?", session_id="s"), "")
        self.assertEqual(provider.recall_status().count, 0)
        payload = json.loads(provider.handle_tool_call("palimpsest_recall",
                                                       {"query": "deploy window"}))
        self.assertEqual(payload["results"], [])
        self.assertIn("error", payload)
        self.assertEqual(searches(), baseline, "a mis-scoped recall searched anyway")

        # A write credential placed in the read-token file must not be used for recall.
        self.write_config()
        self.write_tokens(read_token=WRITE_TOKEN, write_token=READ_TOKEN)
        provider = self.provider()
        assert provider is not None
        provider.initialize("role", hermes_home=str(self.home), platform="test")
        baseline = searches()
        self.assertEqual(provider.prefetch("when is the deploy window?", session_id="s2"), "")
        payload = json.loads(provider.handle_tool_call("palimpsest_recall",
                                                       {"query": "deploy window"}))
        self.assertEqual(payload["results"], [])
        self.assertIn("error", payload)
        self.assertEqual(searches(), baseline, "a write-role credential was used for recall")

    def test_recall_tool_and_queued_prefetch(self):
        provider = self.provider_with_memory()
        payload = json.loads(provider.handle_tool_call("palimpsest_recall",
                                                       {"query": "deploy window", "limit": 2}))
        self.assertGreaterEqual(payload["count"], 1)
        self.assertEqual(payload["results"][0]["revision"], 1)
        self.assertIn("deploy window", payload["results"][0]["content"])
        bad = json.loads(provider.handle_tool_call("palimpsest_recall", {"query": "x", "limit": 99}))
        self.assertIn("limit", bad["error"])
        with self.assertRaises(NotImplementedError):
            provider.handle_tool_call("unknown_tool", {})

        provider.queue_prefetch("deploy window", session_id="queued")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and "queued" not in provider._recall_cache:
            time.sleep(0.01)
        self.assertIn("queued", provider._recall_cache)
        searches = len([call for call in self.authority.calls if call[1] == "memory_search_hybrid"])
        text = provider.prefetch("deploy window", session_id="queued")
        self.assertIn("deploy window", text)
        self.assertEqual(len([call for call in self.authority.calls
                              if call[1] == "memory_search_hybrid"]), searches)


@unittest.skipIf(HERMES_IMPORT_ERROR, f"Hermes checkout unavailable: {HERMES_IMPORT_ERROR}")
class RealAuthorityTests(HermesAuthorityTests):
    def test_store_against_the_real_authority_surface(self):
        try:
            import uvicorn
            from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
        except ModuleNotFoundError as error:
            if error.name and error.name.split(".")[0] in {"mcp", "uvicorn"}:
                self.skipTest("install the MCP extra (mcp<2, uvicorn) to exercise the real "
                              "authority surface")
            raise
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

        scope = (NAMESPACE, WORKSPACE)
        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), *scope)
        authority.initialize()
        app = create_authority_app(authority, AuthorityCredentials(READ_TOKEN, WRITE_TOKEN, scope[1]))
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            host, port = listener.getsockname()
            server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="critical"))
            task = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            task.start()
            try:
                deadline = time.monotonic() + 5
                while not server.started and task.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(server.started, "disposable authority listener did not start")
                self.write_config(endpoint=f"http://{host}:{port}/mcp")

                store = self.make_store()
                store.load_from_disk()
                self.assertTrue(store.add("memory", "Orchid release notes are approved.")["success"])
                self.assertEqual(store.memory_entries, ["Orchid release notes are approved."])

                provider = self.provider()
                provider.initialize("session-real", hermes_home=str(self.home))
                self.assertIn("Orchid", provider.prefetch("Orchid release", session_id="s"))

                self.assertTrue(store.patch("memory", "approved", "signed off")["success"])
                self.assertTrue(store.remove("memory", "Orchid")["success"])
                reloaded = self.make_store()
                reloaded.load_from_disk()
                self.assertEqual(reloaded.memory_entries, [])
                self.assert_no_memory_file()
            finally:
                server.should_exit = True
                task.join(5)
                self.assertFalse(task.is_alive(), "disposable authority listener did not stop")


if __name__ == "__main__":
    unittest.main()