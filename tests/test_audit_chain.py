import concurrent.futures
from contextlib import contextmanager, nullcontext
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from palimpsest.audit import checkpoint, initialize
from palimpsest.audit_cli import generate_keys, main
from palimpsest.service import Service
from palimpsest.store import Store


@contextmanager
def temporarily_remove_triggers(db, *names):
    # Corrupt the audit data, not the schema admission contract. Restore the
    # exact DDL so verification reaches hashes/checkpoints instead of failing
    # earlier on missing append-only fences.
    statements = [db.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]
                  for name in names]
    for name in names:
        db.execute('DROP TRIGGER ' + name)
    try:
        yield
    finally:
        for statement in statements:
            db.execute(statement)


class AuditChainTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "memory.db"
        self.store = Store(self.path, namespace="test", workspace="a")

    def event(self):
        return self.store.audit_event(None, "operator", "correct", "fact-1", "ok")

    def test_empty_and_interleaved_scopes(self):
        self.assertTrue(self.store.audit_verify()["valid"])
        self.assertEqual(self.event()["sequence"], 1)
        other = Store(self.path, namespace="test", workspace="b")
        other.audit_event(None, "operator", "forget", "fact-2", "ok")
        self.assertEqual(self.event()["sequence"], 2)
        self.assertEqual(self.store.audit_verify()["event_count"], 2)
        self.assertEqual(other.audit_verify()["event_count"], 1)
        self.assertTrue(self.store.audit_verify()["valid"])
        self.assertFalse(self.store.audit_verify()["anchored"])

    def test_concurrent_events_form_one_unbroken_chain(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: self.event(), range(24)))
        report = self.store.audit_verify()
        self.assertTrue(report["valid"])
        self.assertEqual(report["event_count"], 24)

    def test_chain_is_append_only(self):
        self.event()
        with self.store._connection(write=True) as db:
            for statement in ("DELETE FROM audit_chain", "UPDATE audit_chain SET entry_hash='changed'"):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                    db.execute(statement)

    def test_modified_event_detected_and_not_repaired_on_reopen(self):
        self.event()
        with self.store._connection(write=True) as db:
            with temporarily_remove_triggers(db, "audit_events_no_update"):
                db.execute("UPDATE audit_events SET outcome='forged'")
        reopened = Store(self.path, namespace="test", workspace="a")
        self.assertFalse(reopened.audit_verify()["valid"])

    def test_missing_middle_event_and_unlinked_insert_detected(self):
        self.event(); self.event(); self.event()
        with self.store._connection(write=True) as db:
            with temporarily_remove_triggers(db, "audit_events_no_delete"):
                db.execute("DELETE FROM audit_events WHERE id=2")
        self.assertFalse(self.store.audit_verify()["valid"])

    def test_unlinked_insert_detected(self):
        with self.store._connection(write=True) as db:
            db.execute("""INSERT INTO audit_events(namespace,workspace,principal,operation,resource,outcome)
                          VALUES('test','a','operator','correct','fact-1','ok')""")
        self.assertFalse(self.store.audit_verify()["valid"])

    def test_legacy_history_is_sealed_once(self):
        self.event()
        with self.store._connection(write=True) as db:
            db.execute("DROP TABLE audit_chain")
            db.execute("DELETE FROM schema_meta WHERE key LIKE 'audit_chain_%'")
            # Exercise the legacy audit initializer explicitly on the disposable
            # fixture. Store admission no longer implicitly repairs old schemas.
            initialize(SimpleNamespace(_connection=lambda **kwargs: nullcontext(db)))
        reopened = Store(self.path, namespace="test", workspace="a")
        self.assertTrue(reopened.audit_verify()["valid"])
        self.assertEqual(reopened.audit_verify()["legacy_event_count"], 1)
        before = reopened.audit_verify()
        initialize(reopened)
        self.assertEqual(reopened.audit_verify(), before)

    def test_success_audit_and_replay_commit_once(self):
        service = Service(self.store)
        args = {"content": "follow up", "request_id": "once"}
        service.dispatch("prospective_add", args)
        service.dispatch("prospective_add", args)
        report = self.store.audit_verify()
        self.assertTrue(report["valid"])
        self.assertEqual(report["event_count"], 1)

    def test_audit_failure_rolls_back_mutation_and_replay(self):
        service = Service(self.store)
        with self.store._connection(write=True) as db:
            db.execute("""CREATE TRIGGER reject_chain BEFORE INSERT ON audit_chain
                          BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "audit unavailable"):
            service.dispatch("prospective_add", {"content": "follow up", "request_id": "once"})
        self.assertEqual(service.improvements.prospective_list(), [])
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM requests").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM audit_events").fetchone()[0], 0)

    def test_memory_alterations_link_to_revision_ids_and_content_hashes(self):
        service = Service(self.store)
        first = service.dispatch("remember", {"content": "Use YAML release notes", "source": "test"})
        # Store-level user confirmation keeps the audited operation list exact.
        self.assertEqual(self.store.provenance_repair(first["id"], user_confirmed=True)["classification"], "verified")
        corrected = service.dispatch("correct", {"id": first["id"], "content": "Use JSON release notes", "source": "correction"})
        service.dispatch("forget", {"id": corrected["id"]})
        events = self.store.audit_list()
        self.assertEqual([event["operation"] for event in events], ["forget", "correct", "remember"])
        self.assertEqual(events[1]["resource"], corrected["id"])
        self.assertEqual(events[2]["resource"], first["id"])
        self.assertEqual(events[1]["details"]["content_sha256"], hashlib.sha256(corrected["content"].encode()).hexdigest())
        self.assertNotIn("Use JSON release notes", json.dumps(events))
        self.assertTrue(self.store.audit_verify()["valid"])


@unittest.skipUnless(importlib.util.find_spec("cryptography"), "optional audit extra")
class SignedCheckpointTests(unittest.TestCase):
    setUp = AuditChainTests.setUp
    event = AuditChainTests.event
    def keys(self):
        private = Path(self.temp.name) / "private.pem"
        public = Path(self.temp.name) / "public.pem"
        generate_keys(private, public)
        self.assertEqual(private.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            generate_keys(private, public)
        return private, public

    def test_signature_prefix_and_wrong_key(self):
        private, public = self.keys()
        self.event()
        signed = checkpoint(self.store, private.read_bytes())
        self.event()
        report = self.store.audit_verify(signed, public.read_bytes())
        self.assertTrue(report["valid"])
        self.assertTrue(report["anchored"])
        self.assertEqual(report["anchored_event_count"], 1)
        changed = copy.deepcopy(signed)
        changed["payload"]["event_count"] = 2
        self.assertFalse(self.store.audit_verify(changed, public.read_bytes())["valid"])
        other_private = Path(self.temp.name) / "other-private.pem"
        other_public = Path(self.temp.name) / "other-public.pem"
        generate_keys(other_private, other_public)
        self.assertFalse(self.store.audit_verify(signed, other_public.read_bytes())["valid"])
        self.assertFalse(self.store.audit_verify(signed)["valid"])

    def test_truncated_tail_requires_retained_checkpoint(self):
        private, public = self.keys()
        self.event(); self.event()
        signed = checkpoint(self.store, private.read_bytes())
        with self.store._connection(write=True) as db:
            with temporarily_remove_triggers(db, "audit_events_no_delete", "audit_chain_no_delete"):
                db.execute("DELETE FROM audit_events WHERE id=2")
                db.execute("DELETE FROM audit_chain WHERE event_id=2")
        self.assertTrue(self.store.audit_verify()["valid"])
        report = self.store.audit_verify(signed, public.read_bytes())
        self.assertFalse(report["valid"])
        self.assertEqual(report["reason"], "checkpoint prefix missing")

    def test_rewritten_chain_and_foreign_scope_checkpoint_rejected(self):
        from palimpsest.audit import append
        private, public = self.keys()
        self.event()
        signed = checkpoint(self.store, private.read_bytes())
        with self.store._connection(write=True) as db:
            with temporarily_remove_triggers(db, "audit_events_no_update", "audit_chain_no_delete"):
                db.execute("UPDATE audit_events SET outcome='forged'")
                db.execute("DELETE FROM audit_chain")
                append(db, db.execute("SELECT * FROM audit_events").fetchone())
        self.assertTrue(self.store.audit_verify()["valid"])
        self.assertFalse(self.store.audit_verify(signed, public.read_bytes())["valid"])
        other = Store(self.path, namespace="test", workspace="b")
        self.assertFalse(other.audit_verify(signed, public.read_bytes())["valid"])

    def test_cli_exports_and_verifies_checkpoint_without_overwriting(self):
        private, public = self.keys()
        self.event()
        output = Path(self.temp.name) / "checkpoint.json"
        scope = ["--db", str(self.path), "--namespace", "test", "--workspace", "a"]
        self.assertEqual(main(["checkpoint", *scope, "--private-key", str(private), "--output", str(output)]), 0)
        self.assertEqual(main(["verify", *scope, "--checkpoint", str(output), "--public-key", str(public)]), 0)
        with self.assertRaises(FileExistsError):
            main(["checkpoint", *scope, "--private-key", str(private), "--output", str(output)])

    def test_authenticated_checkpoint_requires_admin_and_no_caller_key_path(self):
        from contracts.operations import UnsupportedArgument
        from palimpsest.security import RoleError
        private, public = self.keys()
        service = Service(self.store, require_principal=True)
        read_record = service.security.provision("reader", "fixture", "a", role="agent")
        admin_record = service.security.provision("admin", "fixture", "a", role="admin")
        reader = service.security.authenticate(read_record["token"], "a")
        admin = service.security.authenticate(admin_record["token"], "a")
        with patch.dict("os.environ", {"PALIMPSEST_AUDIT_SIGNING_KEY": str(private)}):
            with self.assertRaises(RoleError):
                service.dispatch("audit_checkpoint", {}, principal=reader)
            with self.assertRaises(UnsupportedArgument):
                service.dispatch("audit_checkpoint", {"private_key": str(private)}, principal=admin)
            signed = service.dispatch("audit_checkpoint", {}, principal=admin)
        verified = service.dispatch("audit_verify", {
            "checkpoint": signed, "public_key": public.read_text(),
        }, principal=reader)
        self.assertTrue(verified["anchored"])

    def test_http_signing_role_and_verification(self):
        from adapters.global_http import serve
        private, public = self.keys()
        service = Service(self.store)
        service.security.provision("reader", "http", "a", role="agent", token="fixture-reader")
        service.security.provision("admin", "http", "a", role="admin", token="fixture-admin")
        with patch.dict("os.environ", {"PALIMPSEST_NAMESPACE": "test", "PALIMPSEST_AUDIT_SIGNING_KEY": str(private)}):
            server = serve(self.path, "127.0.0.1", 0, None, workspace="a")
            threading.Thread(target=server.serve_forever, daemon=True).start()
            endpoint = f"http://127.0.0.1:{server.server_port}/v1/dispatch"

            def call(operation, args, token):
                request = Request(endpoint, data=json.dumps({"operation": operation, "args": args}).encode(),
                                  headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
                with urlopen(request, timeout=10) as response:
                    return json.load(response)["result"]

            try:
                with self.assertRaises(HTTPError) as denied:
                    call("audit_checkpoint", {}, "fixture-reader")
                self.assertEqual(denied.exception.code, 403)
                denied.exception.close()
                signed = call("audit_checkpoint", {}, "fixture-admin")
                report = call("audit_verify", {"checkpoint": signed, "public_key": public.read_text()}, "fixture-reader")
                self.assertTrue(report["anchored"])
            finally:
                server.shutdown(); server.server_close()

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP extra")
    def test_real_mcp_signs_and_verifies_scoped_checkpoint(self):
        import asyncio
        import os
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        private, public = self.keys()
        self.event()

        async def exercise():
            parameters = StdioServerParameters(command=sys.executable, args=[
                str(Path(__file__).parents[1] / "adapters/palimpsest_mcp.py"),
                "--db", str(self.path), "--namespace", "test", "--workspace", "a",
            ], env={**os.environ, "PALIMPSEST_AUDIT_SIGNING_KEY": str(private)})
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    signed_result = await session.call_tool("memory_audit_checkpoint", {})
                    self.assertFalse(signed_result.isError)
                    signed = signed_result.structuredContent or json.loads(signed_result.content[0].text)
                    verified = await session.call_tool("memory_audit_verify", {
                        "checkpoint": signed, "public_key": public.read_text(),
                    })
                    self.assertFalse(verified.isError)
                    report = verified.structuredContent or json.loads(verified.content[0].text)
                    self.assertTrue(report["anchored"])
                    self.assertEqual(report["event_count"], 1)

        asyncio.run(asyncio.wait_for(exercise(), timeout=30))


if __name__ == "__main__":
    unittest.main()
