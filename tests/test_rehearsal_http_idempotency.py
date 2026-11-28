import json, tempfile, threading, unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from adapters.global_http import serve


class RehearsalHTTPIdempotencyTests(unittest.TestCase):
    """Cross-adapter acceptance gate: rehearse request_id semantics over the real HTTP adapter."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        srv = serve(Path(self._tmp.name) / "m.sqlite3", "127.0.0.1", 0, "test-token")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.url = "http://127.0.0.1:%d/v1/dispatch" % srv.server_port
        self.headers = {"Authorization": "Bearer test-token", "X-Palimpsest-Agent": "codex", "Content-Type": "application/json"}

    def _post(self, operation, args):
        req = Request(self.url, data=json.dumps({"operation": operation, "args": args}).encode(), headers=self.headers)
        try:
            with urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read())
            finally:
                exc.close()

    def _fact(self, content):
        status, body = self._post("remember", {"content": content, "source": "test"})
        self.assertEqual(status, 200)
        return body["result"]["id"]

    def _verified_fact(self, content):
        # Fresh rows carry explicit legacy provenance; conflict_resolve refuses
        # unsupported claims, so repair over the same HTTP surface first.
        fact_id = self._fact(content)
        status, body = self._post("provenance_repair", {"id": fact_id, "user_confirmed": True})
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["repair_applied"])
        self.assertEqual(body["result"]["classification"], "verified")
        return fact_id

    def _count(self, fact_id):
        status, body = self._post("belief_audit", {"fact_id": fact_id})
        self.assertEqual(status, 200)
        return body["result"]["rehearsal"]["count"]

    def test_same_request_id_replays_equivalent_result_without_second_event(self):
        fact_id = self._fact("http rehearsal replay fact")
        args = {"fact_id": fact_id, "source": "explicit", "request_id": "http-reh-1"}
        s1, first = self._post("rehearse", args)
        s2, second = self._post("rehearse", args)
        self.assertEqual((s1, s2), (200, 200))
        self.assertEqual(first, second)
        self.assertEqual(self._count(fact_id), 1)

    def test_changed_payload_with_same_request_id_conflicts_with_409_and_no_side_effect(self):
        a = self._fact("http rehearsal conflict alpha")
        b = self._fact("http rehearsal conflict beta")
        self.assertEqual(self._post("rehearse", {"fact_id": a, "source": "explicit", "request_id": "http-reh-2"})[0], 200)
        for changed in ({"fact_id": b, "source": "explicit"}, {"fact_id": a, "source": "other"}):
            status, body = self._post("rehearse", dict(changed, request_id="http-reh-2"))
            self.assertEqual(status, 409)
            self.assertEqual(body["error"]["code"], "idempotency_conflict")
        self.assertEqual(self._count(a), 1)
        self.assertEqual(self._count(b), 0)

    def test_conflict_resolve_same_request_id_replays_same_group_and_changed_payload_conflicts(self):
        left = self._verified_fact("http conflict resolve left")
        right = self._verified_fact("http conflict resolve right")
        args = {"left": left, "right": right, "winner": right, "authority": "user", "confirmed": True, "request_id": "http-cr-1"}
        status, review = self._post("conflict_explain", {"left": left, "right": right})
        self.assertEqual(status, 200)
        args.update(reason="User reviewed both alternatives", citations=["test"],
                    source_hashes={k:v["evidence_hash"] for k,v in review["result"]["source_evidence"].items()})
        s1, first = self._post("conflict_resolve", args)
        s2, second = self._post("conflict_resolve", args)
        self.assertEqual((s1, s2), (200, 200))
        self.assertEqual(first, second)  # includes the generated conflict_group
        status, body = self._post("conflict_resolve", dict(args, winner=left))
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "idempotency_conflict")

    def test_stale_revalidate_same_request_id_replays_and_changed_payload_conflicts(self):
        fact = self._fact("http stale revalidate fact")
        args = {"id": fact, "source_ref": "turn:1", "request_id": "http-sr-1"}
        s1, first = self._post("stale_revalidate", args)
        s2, second = self._post("stale_revalidate", args)
        self.assertEqual((s1, s2), (200, 200))
        self.assertEqual(first, second)
        status, body = self._post("stale_revalidate", dict(args, source_hash="different"))
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "idempotency_conflict")


if __name__ == "__main__":
    unittest.main()
