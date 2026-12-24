"""Server-side projection for the Hermes memory insights panel (synthetic data only).

``fastapi`` is not part of the pinned engine environment, so a minimal stand-in
supplies the five names the bridge imports; the route functions under test are
the real ones.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "integrations" / "hermes" / "ui" / "dashboard" / "plugin_api.py"

SENTINEL_CONTENT = "SENTINEL-OLD-CONTENT-must-not-leak"
SENTINEL_GROUP = "conflictgroup0123456789abcdef0123456789"
SENTINEL_EVENT = "SENTINEL-EVENT-CORRECTION-HISTORY"
ID = "a" * 32


class FakeHTTPException(Exception):
    def __init__(self, status_code, detail=None, headers=None):
        super().__init__(detail)
        self.status_code = status_code


def _load():
    fastapi = types.ModuleType("fastapi")

    class Router:
        def get(self, *_a, **_k):
            return lambda fn: fn
        post = get

    fastapi.Request = object
    fastapi.APIRouter = Router
    fastapi.HTTPException = FakeHTTPException
    fastapi.Query = lambda default=None, **_k: default
    fastapi.Response = type("Response", (), {"__init__": lambda self: setattr(self, "headers", {})})
    responses = types.ModuleType("fastapi.responses")
    responses.HTMLResponse = lambda content, status_code=200, headers=None: types.SimpleNamespace(
        body=content, status_code=status_code, headers=headers)
    saved = {k: sys.modules.get(k) for k in ("fastapi", "fastapi.responses")}
    sys.modules["fastapi"], sys.modules["fastapi.responses"] = fastapi, responses
    try:
        spec = importlib.util.spec_from_file_location("palimpsest_ui_plugin_api_under_test", API)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value
    return module


class Client:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def call(self, tool, arguments):
        self.calls.append((tool, dict(arguments)))
        answer = self.answers[tool]
        if isinstance(answer, Exception):
            raise answer
        return answer


class InsightApiTests(unittest.TestCase):
    def setUp(self):
        self.api = _load()

    def bind(self, answers):
        client = Client(answers)
        self.api._client = lambda response: client
        return client

    def resp(self):
        return types.SimpleNamespace(headers={})

    def test_browse_rows_use_a_field_allowlist_and_human_conflict_label(self):
        row = {"id": ID, "content": "Prefers tea", "category": "preference", "source": "hermes-native", "revision": 3,
               "updated_at": "2026-12-01T10:00:00Z", "entities": ["tea"], "namespace": "ns", "workspace": "ws",
               "conflict_status": "unresolved", "conflict_group": SENTINEL_GROUP,
               "conflict_events": [{"note": SENTINEL_EVENT}], "history": [{"content": SENTINEL_CONTENT}],
               "embedding": [0.1], "secret_token": "SENTINEL-TOKEN"}
        self.bind({"memory_browse": {"results": [row], "next_offset": 20, "debug": "raw diagnostics"}})
        out = self.api.library(self.resp(), 0)
        blob = json.dumps(out)
        for leaked in (SENTINEL_GROUP, SENTINEL_EVENT, SENTINEL_CONTENT, "SENTINEL-TOKEN", "raw diagnostics", "conflict_group"):
            self.assertNotIn(leaked, blob)
        self.assertEqual(out["results"][0]["conflict"], "Conflicting memory under review")
        self.assertEqual(out["results"][0]["revision"], 3)
        self.assertEqual(out["next_offset"], 20)
        self.assertNotIn("namespace", out["results"][0])

    def test_unknown_conflict_state_is_generic_not_raw(self):
        self.bind({"memory_browse": {"results": [{"id": ID, "content": "x", "conflict_status": "RAW-STATE-xyz"}]}})
        out = self.api.library(self.resp(), 0)
        self.assertEqual(out["results"][0]["conflict"], "Conflict state recorded")
        self.assertNotIn("RAW-STATE", json.dumps(out))

    def test_search_keeps_only_returned_evidence_and_summarises_provenance(self):
        row = {"id": ID, "content": "Tea", "revision": 2, "updated_at": "2026-12-01T10:00:00Z",
               "lexical_rank": 1, "embedding_score": 0.5, "bsc_similarity": 0.2, "entity_score": 1.0,
               "retrieval_method": "opensearch-lexical+vector+bsc+entity-v1", "native_hms_status": "scored"}
        graph = {"version": "v", "truncated": True, "edges": [{"relation": "evidence_for",
                 "record": {"id": ID, "revision": 2, "content_sha256": "SENTINEL-HASH"},
                 "evidence": {"id": "SENTINEL-EVIDENCE-ID", "revision": 1, "stale_status": "current", "review_status": "unreviewed"}}]}
        client = self.bind({"memory_search_hybrid": {"results": [row], "retrieval_status": "supported",
                            "abstention_reason": None, "source_provenance": graph, "relationship_retrieval": {"chains": ["x"]},
                            "retrieval_metadata_version": "SENTINEL-VERSION", "debug_reason": "SENTINEL-REASON"}})
        out = self.api.search({"query": " tea "}, self.resp())
        self.assertEqual(client.calls, [("memory_search_hybrid", {"query": "tea", "limit": 15})])
        self.assertEqual(out["retrieval_status"], "supported")
        self.assertEqual(out["results"][0]["lexical_rank"], 1)
        self.assertEqual(out["evidence"], {"records": {ID: [{"revision": 2, "stale_status": "current",
                                                             "review_status": "unreviewed"}]}, "truncated": True})
        blob = json.dumps(out)
        for leaked in ("SENTINEL-HASH", "SENTINEL-EVIDENCE-ID", "relationship_retrieval", "native_hms_status"):
            self.assertNotIn(leaked, blob)

    def test_search_without_provenance_reports_no_evidence_key(self):
        self.bind({"memory_search_hybrid": {"results": [], "retrieval_status": "insufficient_evidence",
                                            "abstention_reason": "no_eligible_evidence"}})
        out = self.api.search({"query": "nothing"}, self.resp())
        self.assertEqual(out["results"], [])
        self.assertEqual(out["abstention_reason"], "no_eligible_evidence")
        self.assertNotIn("evidence", out)

    def test_numeric_signal_projection_rejects_nonfinite_values_and_booleans(self):
        row = self.api._public_row({"id": ID, "content": "x", "embedding_score": float("nan"),
                                   "entity_score": float("inf"), "bsc_similarity": True})
        self.assertNotIn("embedding_score", row)
        self.assertNotIn("entity_score", row)
        self.assertNotIn("bsc_similarity", row)

    def test_evidence_status_strings_are_enum_allowlisted(self):
        out = self.api._public_evidence({"edges": [{"record": {"id": ID, "revision": 1},
            "evidence": {"stale_status": "SENTINEL-PRIVATE", "review_status": ["unreviewed"]}}]})
        self.assertEqual(out["records"][ID][0],
                         {"revision": 1, "stale_status": "unknown", "review_status": "unknown"})
        self.assertNotIn("SENTINEL-PRIVATE", json.dumps(out))

    def test_inspect_projects_only_validated_revision_and_date_from_snapshots(self):
        record = {"id": ID, "content": "Current", "category": "preference", "source": "hermes-native", "revision": 4,
                  "updated_at": "2026-12-05T10:00:00+00:00", "conflict_status": "resolved",
                  "conflict_group": SENTINEL_GROUP,
                  "history": [  # real-shaped snapshots written by a correction
                      {"revision": 1, "updated_at": "2026-12-01T10:00:00+00:00", "content": SENTINEL_CONTENT,
                       "source": "hermes-native", "category": "preference"},
                      {"revision": 2, "updated_at": "2026-12-02T10:00:00Z", "content": SENTINEL_CONTENT,
                       "source": "SENTINEL-SOURCE", "category": "preference"},
                      {"revision": "3", "updated_at": "2026-12-03T10:00:00Z", "content": SENTINEL_CONTENT},
                      {"revision": 3, "updated_at": "not a date", "content": SENTINEL_CONTENT},
                      {"note": SENTINEL_EVENT}, "garbage"]}
        client = self.bind({"memory_inspect": record})
        out = self.api.inspect(self.resp(), ID)
        self.assertEqual(client.calls, [("memory_inspect", {"id": ID})])
        self.assertEqual(out["revisions"], [{"revision": 1, "updated_at": "2026-12-01T10:00:00+00:00"},
                                            {"revision": 2, "updated_at": "2026-12-02T10:00:00Z"}])
        self.assertEqual(out["revisions_unreadable"], 4)
        self.assertEqual(out["conflict"], "Conflict resolved")
        blob = json.dumps(out)
        for leaked in (SENTINEL_CONTENT, SENTINEL_GROUP, SENTINEL_EVENT, "SENTINEL-SOURCE", "history"):
            self.assertNotIn(leaked, blob)
        for revision in out["revisions"]:
            self.assertEqual(set(revision), {"revision", "updated_at"})

    def test_inspect_without_history_has_empty_list_and_no_unreadable_count(self):
        self.bind({"memory_inspect": {"id": ID, "content": "c", "revision": 1, "updated_at": "2026-12-01T00:00:00Z"}})
        out = self.api.inspect(self.resp(), ID)
        self.assertEqual(out["revisions"], [])
        self.assertNotIn("revisions_unreadable", out)

    def test_inspect_rejects_malformed_identifiers_before_any_authority_call(self):
        client = self.bind({"memory_inspect": {}})
        for bad in ("", "short", "A" * 32, "../" + "a" * 30, ID + "\n", "g" * 32):
            with self.assertRaises(FakeHTTPException) as caught:
                self.api.inspect(self.resp(), bad)
            self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(client.calls, [])

    def test_inspect_failure_is_a_generic_503_without_detail(self):
        self.bind({"memory_inspect": RuntimeError("SENTINEL-INTERNAL private endpoint token=abc")})
        with self.assertRaises(FakeHTTPException) as caught:
            self.api.inspect(self.resp(), ID)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertNotIn("SENTINEL", str(caught.exception))

    def test_health_and_usage_are_allowlisted(self):
        self.bind({"memory_health": {"status": "ok", "namespace": "ns", "workspace": "ws", "embedding_dimension": 768,
                                     "credential_role": "read", "browse_sources": True, "endpoint": "PRIVATE-ENDPOINT",
                                     "index": "SENTINEL-INDEX"},
                   "memory_usage": {"schema": "palimpsest-usage-v1", "started_at": "2026-12-15T00:00:00+00:00",
                                    "bucket_seconds": 300, "debug": "SENTINEL-DEBUG",
                                    "windows": {"last_hour": {"search": {"calls": 2, "ok": 1, "empty": 1, "errors": 0, "mean_ms": 12,
                                                                         "extra": "SENTINEL-X"},
                                                              "candidate_capture": {"calls": 9}}}}})
        health = self.api.health(self.resp())
        usage = self.api.usage(self.resp())
        self.assertEqual(health["embedding_dimension"], 768)
        self.assertEqual(health["status"], "ok")
        self.assertNotIn("namespace", health)
        self.assertNotIn("workspace", health)
        self.assertEqual(usage["windows"]["last_hour"]["search"],
                         {"calls": 2, "ok": 1, "empty": 1, "errors": 0, "mean_ms": 12})
        self.assertNotIn("candidate_capture", usage["windows"]["last_hour"])
        blob = json.dumps([health, usage])
        for leaked in ("SENTINEL", "PRIVATE-ENDPOINT"):
            self.assertNotIn(leaked, blob)

    def test_cognition_status_preserves_existing_probe_and_falls_back_generically(self):
        response = self.resp()
        original = self.api._settings_module
        try:
            self.api._settings_module = lambda: types.SimpleNamespace(
                native_cognition_status=lambda: {"state": "needs_configuration", "reason": "SENTINEL-PRIVATE"})
            self.assertEqual(self.api.cognition_status(response), {"state": "needs_configuration"})
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.api._settings_module = lambda: (_ for _ in ()).throw(RuntimeError("private detail"))
            self.assertEqual(self.api.cognition_status(response), {"state": "unavailable"})
        finally:
            self.api._settings_module = original

    def test_only_read_tools_are_ever_forwarded(self):
        client = self.bind({"memory_browse": {"results": []}, "memory_search_hybrid": {"results": []},
                            "memory_health": {}, "memory_usage": {}, "memory_inspect": {"id": ID, "content": "c"}})
        self.api.library(self.resp(), 0)
        self.api.search({"query": "q"}, self.resp())
        self.api.health(self.resp())
        self.api.usage(self.resp())
        self.api.inspect(self.resp(), ID)
        self.assertEqual({tool for tool, _ in client.calls},
                         {"memory_browse", "memory_search_hybrid", "memory_health", "memory_usage", "memory_inspect"})

    def test_html_view_goes_through_the_allowlist(self):
        self.bind({"memory_browse": {"results": [{"id": ID, "content": "<b>x</b>", "category": "c", "revision": 1,
                                                  "conflict_group": SENTINEL_GROUP}]}})
        page = self.api.view(self.resp(), 0)
        self.assertNotIn(SENTINEL_GROUP, page.body)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", page.body)


if __name__ == "__main__":
    unittest.main()
