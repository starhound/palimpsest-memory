"""Real public FastMCP registry and authenticated HTTP cursor boundaries."""
import asyncio
import json
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from contracts.operations import REGISTRY
from tests import test_search_pagination as core


def _payload(result):
    if isinstance(result, tuple):
        result = result[0]
    if isinstance(result, dict):
        return result
    return json.loads("".join(block.text for block in result if hasattr(block, "text")))


class PublicPaginationTransportTests(unittest.TestCase):
    setUp = core.SearchPaginationTests.setUp
    fact = core.SearchPaginationTests.fact
    page = core.SearchPaginationTests.page
    mutate = core.SearchPaginationTests.mutate

    def test_real_mcp_registered_tool_schema_pages_and_machine_readable_refusal(self):
        from adapters import palimpsest_mcp as adapter
        scoped = type("Scoped", (), {"dispatch": lambda _, op, args: self.service.dispatch(op, args, principal=self.principal)})()
        async def exercise():
            tools = {tool.name: tool for tool in await adapter.mcp.list_tools()}
            schema = tools["memory_search_page"].inputSchema
            self.assertEqual(set(schema["properties"]), set(REGISTRY["search_page"].args))
            first = _payload(await adapter.mcp.call_tool("memory_search_page", self.args))
            args = dict(self.args, cursor=first["next_cursor"])
            second = _payload(await adapter.mcp.call_tool("memory_search_page", args))
            self.assertEqual(second, self.page(cursor=first["next_cursor"]))
            self.mutate(self.facts[0]["id"], status="deleted")
            denied = _payload(await adapter.mcp.call_tool("memory_search_page", args))
            self.assertEqual(denied["error"]["code"], "cursor_invalid")
            self.assertNotIn("results", denied)
        with patch.object(adapter, "_service", scoped):
            asyncio.run(exercise())

    def test_http_cross_principal_tamper_expiry_scope_and_revocation(self):
        from adapters.global_http import APIHandler, ThreadingHTTPServer
        owner = self.service.security.provision("http-owner", "test", "w", "admin", token="test-owner")
        self.service.security.provision("http-other", "test", "w", "agent", token="test-other")
        handler = type("CursorBoundaryHandler", (APIHandler,), {"service": self.service, "security": self.service.security})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        def request(args, token="test-owner"):
            req = Request("http://127.0.0.1:%s/v1/dispatch" % server.server_port,
                data=json.dumps({"operation": "search_page", "args": args}).encode(),
                headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            try:
                with urlopen(req, timeout=5) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                with exc:
                    return exc.code, json.load(exc)
        try:
            status, first = request(self.args)
            self.assertEqual(status, 200)
            args = dict(self.args, cursor=first["result"]["next_cursor"])
            status, denied = request(args, token="test-other")
            self.assertEqual(status, 409)
            self.assertEqual(denied["error"]["code"], "cursor_invalid")
            self.assertNotIn("result", denied)
            self.assertEqual(request(dict(args, cursor=args["cursor"] + "x"))[0], 409)
            self.assertEqual(request(dict(args, workspace="spoof"))[0], 403)
            self.assertEqual(request(dict(args, principal="spoof"))[0], 403)
            self.assertEqual(request(self.args, token="unknown")[0], 401)
            self.assertEqual(request(self.args, token="test-other")[0], 200)
            with self.store._connection(write=True) as db:
                db.execute("UPDATE search_page_snapshots SET expires=0")
            status, expired = request(args)
            self.assertEqual(status, 409)
            self.assertEqual(expired["error"]["code"], "cursor_invalid")
            principal = self.service.security.authenticate("test-owner")
            self.service.security.revoke(owner["credential_id"], actor=principal)
            self.assertEqual(request(args)[0], 401)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(5)
