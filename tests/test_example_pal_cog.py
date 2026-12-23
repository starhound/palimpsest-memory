from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from palimpsest.security import CredentialRegistry
from palimpsest.store import Store

MODULE_PATH = Path(__file__).parents[1] / "examples" / "hermes-pal-cog" / "pal_cog.py"
spec = importlib.util.spec_from_file_location("example_pal_cog", MODULE_PATH)
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class FakeAuthorityClient:
    def __init__(self, endpoint, namespace, workspace, read_token, write_token=None):
        self.args = (endpoint, namespace, workspace, read_token, write_token)
        self.calls = []

    def health(self, *, write=False):
        self.calls.append(("health", write))
        return {"status": "ok", "namespace": "fixture-ns", "workspace": "fixture-ws",
                "credential_role": "write" if write else "read", "protected_review": True,
                "proposal_contract": "opensearch-memory-proposal-v1"}

    def candidate_list(self, *, state="pending", limit=20, after=None):
        self.calls.append(("candidate_list", state, limit, after))
        return {"results": [], "after": None}

    def candidate_inspect(self, candidate_id):
        self.calls.append(("candidate_inspect", candidate_id))
        return {"candidate_id": candidate_id, "status": "pending"}

    def capture_consent_inspect(self):
        self.calls.append(("capture_consent_inspect",))
        return {"explicit": True, "state": "active", "retention": "durable",
                "denied_categories": [], "version": 2}

    def submit_memory_proposal(self, **kwargs):
        self.calls.append(("submit_memory_proposal", kwargs))
        return {"proposal_id": "synthetic-proposal", "status": "pending", "applied": False}


class ExamplePalCogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        hermes = self.root / "hermes"
        (hermes / "profiles" / "fixture-profile").mkdir(parents=True)
        self.read_token = self.root / "read.token"
        self.write_token = self.root / "write.token"
        self.read_token.write_text("synthetic-read\n", encoding="utf-8")
        self.write_token.write_text("synthetic-write\n", encoding="utf-8")
        self.read_token.chmod(0o600)
        self.write_token.chmod(0o600)
        sidecar_root = self.root / "sets"
        sidecar_root.mkdir(mode=0o700)
        sidecar_root.chmod(0o700)
        self.env = {
            "PAL_COG_HERMES_ROOT": str(hermes),
            "PAL_COG_HERMES_HOME": str(hermes / "profiles" / "fixture-profile"),
            "PAL_COG_AUTHORITY": "http://127.0.0.1:1/mcp",
            "PAL_COG_NAMESPACE": "fixture-ns",
            "PAL_COG_WORKSPACE": "fixture-ws",
            "PAL_COG_READ_TOKEN_FILE": str(self.read_token),
            "PAL_COG_WRITE_TOKEN_FILE": str(self.write_token),
            "PAL_COG_SIDECAR_ROOT": str(self.root / "sets"),
        }

    def test_help_is_available_without_configuration(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as raised:
            module.main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("pending", out.getvalue())
        self.assertIn("select", out.getvalue())

    def test_status_checks_real_read_authority_and_profile(self):
        with patch.object(module, "AuthorityClient", FakeAuthorityClient, create=True):
            result = module.status(self.env)
        self.assertEqual(result["profile"], "fixture-profile")
        self.assertTrue(result["authority_checked"])

    def test_pending_and_inspect_use_public_client_methods(self):
        instances = []

        class Capture(FakeAuthorityClient):
            def __init__(self, *args):
                super().__init__(*args)
                instances.append(self)

        with patch.object(module, "AuthorityClient", Capture, create=True):
            listed = module.operator_call("pending", {}, env=self.env)
            inspected = module.operator_call("inspect", {"id": "candidate-fixture"}, env=self.env)
        self.assertEqual(listed["results"], [])
        self.assertEqual(inspected["candidate_id"], "candidate-fixture")
        self.assertIn(("candidate_list", "pending", 20, None), instances[0].calls)
        self.assertIn(("candidate_inspect", "candidate-fixture"), instances[1].calls)

    def test_propose_requires_consent_and_only_submits_pending_proposal(self):
        instances = []

        class Capture(FakeAuthorityClient):
            def __init__(self, *args):
                super().__init__(*args)
                instances.append(self)

        payload = {"operation": "add", "intent": "Remember a synthetic preference",
                   "content": "Synthetic fixture preference.", "source": "operator:explicit",
                   "category": "preference", "request_id": "fixture-request-001"}
        with patch.object(module, "AuthorityClient", Capture, create=True):
            result = module.operator_call("propose", payload, confirm=True, env=self.env)
        self.assertEqual(result["status"], "pending")
        self.assertFalse(result["applied"])
        self.assertIn(("capture_consent_inspect",), instances[0].calls)
        self.assertEqual(instances[0].calls[-1][0], "submit_memory_proposal")

    def test_propose_refuses_without_explicit_active_consent(self):
        class Denied(FakeAuthorityClient):
            def capture_consent_inspect(self):
                return {"explicit": False, "state": "legacy", "retention": "durable",
                        "denied_categories": [], "version": 0}

            def submit_memory_proposal(self, **kwargs):
                raise AssertionError("must not submit when consent is absent")

        with patch.object(module, "AuthorityClient", Denied, create=True):
            with self.assertRaises(module.Refusal):
                module.operator_call("propose", {"operation": "add", "intent": "x",
                    "content": "synthetic", "source": "operator:explicit",
                    "request_id": "fixture-request-002"}, confirm=True, env=self.env)

    def test_confirmation_is_required_only_for_mutating_proposal_and_bind(self):
        with self.assertRaises(module.Refusal):
            module.operator_call("propose", {}, env=self.env)
        with self.assertRaises(module.Refusal):
            module.operator_call("pending", {}, confirm=True, env=self.env)

    def test_set_label_selects_distinct_profile_scoped_sidecar(self):
        one = module.set_path(self.env, "one")
        two = module.set_path(self.env, "two")
        self.assertNotEqual(one, two)
        other = Path(self.env["PAL_COG_HERMES_HOME"]).with_name("fixture")
        other.mkdir()
        self.assertNotEqual(one, module.set_path(
            {**self.env, "PAL_COG_HERMES_HOME": str(other)}, "profile-one"))
        self.assertIn("fixture-profile", str(one))
        with self.assertRaises(module.Refusal):
            module.set_path(self.env, "../escape")

    def test_real_cognition_main_subprocess_select_bind_refs(self):
        db_path = self.root / "authority.sqlite3"
        store = Store(db_path, namespace="fixture-ns", workspace="fixture-ws")
        row = store.remember("Synthetic release fixture evidence.", "operator", category="general")
        store.provenance_repair(row["id"], source_ref="synthetic-fixture")
        actor = CredentialRegistry(store).provision("fixture-agent", "fixture-deploy", "fixture-ws")
        self.env["PAL_COG_NATIVE_DB"] = str(db_path)
        self.env["PAL_COG_READ_TOKEN_FILE"] = str(self.root / "native.token")
        token_path = Path(self.env["PAL_COG_READ_TOKEN_FILE"])
        token_path.write_text(actor["token"] + "\n", encoding="utf-8")
        token_path.chmod(0o600)

        def cli(args, payload=None):
            if payload is not None:
                args = [*args, "--payload", json.dumps(payload)]
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = module.main(args, env=self.env)
            return code, out.getvalue(), err.getvalue()

        code, out, err = cli(["select", "--query", "release", "--max-ids", "2", "--max-bytes", "512"])
        self.assertEqual((code, err), (0, ""))
        selection = json.loads(out)
        self.assertEqual([item["id"] for item in selection["refs"]], [row["id"]])
        from palimpsest import cognition as cognition_module
        adapter = cognition_module.Native(Store(db_path, namespace="fixture-ns", workspace="fixture-ws",
                                                read_only=True, initialize=False), actor["token"])
        cognition_module.validate_bind_selection(adapter, [row["id"]], selection)
        request_file = self.root / "bind.json"
        request_file.write_text(json.dumps({"ids": [row["id"]], "selection": selection}), encoding="utf-8")
        request_file.chmod(0o600)
        code, out, err = cli(["bind", "--confirm", "--request-file", str(request_file)])
        self.assertEqual((code, err), (0, ""))
        bound = json.loads(out)
        self.assertEqual(bound["refs"][0]["id"], row["id"])
        code, out, err = cli(["refs"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["refs"][0]["id"], row["id"])


if __name__ == "__main__":
    unittest.main()
