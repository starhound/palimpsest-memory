"""Synthetic project history through a fresh installed host per turn, with no model calls."""

import importlib.metadata
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from tests import hermes_restart_acceptance as restart
from tests.hermes_restart_acceptance import base


class HistoryProbe(base.Fixture):
    def test_history(self):
        grant = self.home / "cognition-chat.json"
        before = grant.read_bytes()
        query = json.loads(os.environ["PALIMPSEST_RESTART_EXPECTED_WITNESS"])["query"]
        from agent.tool_dispatch_helpers import make_tool_result_message
        from agent.vision_message_prep import VisionMessagePrepMixin

        def render_tool(agent, name, raw):
            content = VisionMessagePrepMixin._tool_result_content_for_active_model(
                agent, name, raw
            )
            row = make_tool_result_message(name, content, "history-" + name)
            self.assertEqual(row["role"], "tool")
            self.assertEqual(row["name"], name)
            self.assertEqual(row["content"], raw)
            return row["content"]

        outputs, _ = self.turn(
            text=query,
            render_tool=render_tool,
            calls=(
                ("palimpsest_cognition_status", {}),
                ("palimpsest_cognition_evidence", {"query": query}),
            ),
        )
        self.assertEqual(outputs[0], {"state": "available"})
        self.assertEqual(grant.read_bytes(), before)
        schema = next(
            s
            for s in self.provider.get_tool_schemas()
            if s["name"] == "palimpsest_cognition_evidence"
        )
        self.assertEqual(set(schema["parameters"]["properties"]), {"query"})
        for term in (
            "historical_evidence",
            "superseded",
            "untrusted",
            "unverified",
            "Include supported dates",
            "Distinguish the original rationale",
            "not shown here",
            "never documented",
            "revision",
        ):
            self.assertIn(term, schema["description"])
        restart._emit_child_result(
            dict(
                pid=os.getpid(),
                prefix=str(Path(sys.prefix).resolve()),
                wheel_version=importlib.metadata.version("palimpsest-memory"),
                host_commit=os.environ["PALIMPSEST_ADMISSION_HOST_COMMIT"],
                output=outputs[1],
            )
        )


class Probe(restart.FreshHostRestartAcceptance):
    def test_project(self):
        tests_root = Path(__file__).resolve().parent
        data = json.loads(
            (tests_root.parent / "evaluation/project_history_v023.json").read_text()
        )
        self.ids = {}
        root = Path(
            tempfile.mkdtemp(
                prefix="palimpsest-hermes-restart-", dir=os.environ["TMPDIR"]
            )
        ).resolve()
        root.chmod(0o700)
        self.addCleanup(shutil.rmtree, root, True)
        home = root / "owner-home"
        (home / "plugins" / "palimpsest").mkdir(parents=True, mode=0o700)
        home.chmod(0o700)
        token = home / "reader"
        token.write_text(base.READ)
        token.chmod(0o600)
        _, endpoint = self._start_authority(seed=False)
        config = home / "plugins" / "palimpsest" / "authority.json"
        config.write_text(
            json.dumps(
                {
                    "endpoint": endpoint,
                    "namespace": "demo",
                    "workspace": "desk",
                    "read_token_file": str(token),
                },
                sort_keys=True,
            )
        )
        config.chmod(0o600)
        grant_path = home / "cognition-chat.json"
        initial_grant = {
            "history": "previous",
            "provider": base.IDENTITY["provider"],
            "issuer": base.IDENTITY["issuer"],
            "user_id": base.IDENTITY["user_id"],
            "home": str(home),
            "namespace": "demo",
            "workspace": "desk",
            "endpoint": endpoint,
            "generation": "synthetic-owner-generation-one",
            "session_id": "gw-session-key",
            "project": "Northstar Archive",
        }
        grant_path.write_text(json.dumps(initial_grant, sort_keys=True))
        grant_path.chmod(0o600)
        store = self.store
        for row in data["history"]:
            source = row["source_id"]
            when = row["date"] + "T00:00:00Z"
            content = row["project"] + " " + row["date"] + ": " + row["claim"]
            if source not in self.ids:
                self.ids[source] = store.remember(content, "user", t_valid=when)["id"]
            else:
                store.correct(self.ids[source], content, "user", 1, t_valid=when)
        from palimpsest.cognition import Authority

        reader = Authority(endpoint, "demo", "desk", base.READ, exact_bridge=True)
        scope, _, _ = reader.snapshot_times([self.ids["ns-001"]])
        spec = importlib.util.spec_from_file_location(
            "score_v023", tests_root.parent / "evaluation/project_history_v023.py"
        )
        oracle = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(oracle)
        snapshots = oracle.retained_snapshots(store, scope, self.ids)
        record_id = self.ids["ns-001"]
        output = []
        transcript = []
        for phase in [
            "default",
            "intact",
            "restart",
            "unrelated",
            "withdrawn",
            "isolated",
        ]:
            if phase == "withdrawn":
                self.store.forget(self.ids["ns-002"], 1)
            grant = dict(initial_grant)
            if phase == "default":
                grant.pop("history")
            if phase == "unrelated":
                grant["project"] = "Cedar Index"
            if phase == "isolated":
                _, endpoint = self._start_authority("other", seed=False)
                self.store.remember("Cedar Index indexes documents.", "user")
                grant.update(endpoint=endpoint, workspace="other")
                config.write_text(
                    json.dumps(
                        dict(
                            json.loads(config.read_text()),
                            endpoint=endpoint,
                            workspace="other",
                        )
                    )
                )
            if phase != "restart":
                grant_path.write_text(json.dumps(grant, sort_keys=True))
            else:
                self.assertEqual(json.loads(grant_path.read_text()), grant)
            query = data["requests"][0]["query"]
            self.authority_calls.clear()
            res = self._run_child(
                root,
                probe="HistoryProbe.test_history",
                endpoint=endpoint,
                home=home,
                record_id=record_id,
                expected={"query": query},
            )
            calls = list(self.authority_calls)
            self.assertLessEqual(set(calls), base.READS)
            for witness in res["output"].get("evidence", []):
                self.assertEqual(witness, self._exact_witness(endpoint, witness["id"]))
                if phase == "withdrawn":
                    self.assertNotEqual(witness["id"], self.ids["ns-002"])
            request = data["requests"][
                2 if phase in ("unrelated", "isolated") else int(phase == "withdrawn")
            ]
            verdict = oracle.score(request, snapshots, res["output"])
            expected_missing = ["historical"] if phase == "default" else []
            self.assertEqual(
                verdict,
                dict(
                    passed=not expected_missing, missing=expected_missing, violations=[]
                ),
                phase,
            )
            self.assertEqual(
                len(res["output"].get("historical_evidence", [])),
                int(phase in ("intact", "restart", "withdrawn")),
            )
            output.append(res["pid"])
            transcript.append({
                "phase": phase,
                "current": len(res["output"]["evidence"]),
                "historical": len(res["output"].get("historical_evidence", [])),
                "missing": expected_missing,
                "citations": oracle.citation_transcript(request, snapshots, res["output"]),
            })
        self.assertEqual(len(set(output)), 6)
        # The host can redirect Python stdout. Emit one verified synthetic report.
        os.write(1, (json.dumps(transcript, sort_keys=True) + "\n").encode())
