"""Refuse incomplete disposable restores, including under optimized Python."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import authority_upgrade_rehearsal as rehearsal


class RestoreChecks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.save("mapping", {"trial": {"mappings": {}}})
        self.save("settings", {"trial": {"settings": {"index": {}}}})
        self.hit = {"_index": "trial", "_id": "one", "_source": {"value": 1}}
        self.shards = dict(total=1, successful=1, failed=0)

    def save(self, key, value):
        (self.root / f"_{key}.json").write_text(json.dumps(value))

    def baseline(self, hits):
        return {"_shards": self.shards, "timed_out": False,
                "hits": {"total": {"value": len(hits), "relation": "eq"}, "hits": hits}}

    def test_empty_index_skips_bulk(self):
        self.save("search", self.baseline([]))
        with patch.object(rehearsal, "os_req", side_effect=[{"acknowledged": True},
                                                          {"count": 0, "_shards": self.shards}]) as rpc:
            self.assertEqual(rehearsal.restore(self.root)["documents"], 0)
            self.assertEqual([call.args[0] for call in rpc.call_args_list], ["PUT", "GET"])

    def test_invalid_baseline_fails_before_create(self):
        for data in (self.baseline([self.hit, self.hit]), dict(self.baseline([]), timed_out=True),
                     self.baseline([dict(self.hit, _index="other")]),
                     dict(self.baseline([]), _shards=dict(self.shards, successful=0)),
                     dict(self.baseline([]), hits={"total": {"value": 1, "relation": "eq"}, "hits": []})):
            with self.subTest(data=data), patch.object(rehearsal, "os_req") as rpc:
                self.save("search", data)
                with self.assertRaises(ValueError):
                    rehearsal.restore(self.root)
                rpc.assert_not_called()

    def test_ambiguous_target_is_rejected_before_create(self):
        self.save("search", self.baseline([]))
        for target in (".", "..", "...", "trial..copy", "trial/other", "a" * 256):
            with self.subTest(target=target), patch.object(rehearsal, "os_req") as rpc:
                with self.assertRaises(ValueError):
                    rehearsal.restore(self.root, target)
                rpc.assert_not_called()

    def test_same_count_wrong_source_or_identity_cannot_pass(self):
        self.save("search", self.baseline([self.hit]))
        item = {"create": {"_index": "trial", "_id": "one", "status": 201}}
        exact = dict(self.hit, found=True)
        for docs in ([], [dict(exact, _source={"value": True})], [dict(exact, _id="other")],
                     [dict(exact, _index="other")], [dict(exact, found=False)], [dict(exact, error={})]):
            with self.subTest(docs=docs), patch.object(rehearsal, "os_req", side_effect=[
                {"acknowledged": True}, {"errors": False, "items": [item]},
                {"count": 1, "_shards": self.shards}, {"docs": docs},
            ]), self.assertRaises(ValueError):
                rehearsal.restore(self.root)

    def test_verified_copy_reads_in_bounded_batches(self):
        hits = [dict(self.hit, _id=str(i)) for i in range(501)]
        self.save("search", self.baseline(hits))
        batches = []

        def rpc(method, path, body=None, *args):
            if method == "PUT":
                return {"acknowledged": True}
            if path == "/copy/_count":
                return {"count": len(hits), "_shards": self.shards}
            if path.startswith("/_bulk"):
                return {"errors": False, "items": [
                    {"create": dict(json.loads(line)["create"], status=201)}
                    for line in body.splitlines()[::2]]}
            self.assertEqual(path, "/copy/_mget")
            ids = json.loads(body)["ids"]
            batches.append(len(ids))
            return {"docs": [dict(self.hit, _index="copy", _id=i, found=True) for i in ids]}

        with patch.object(rehearsal, "os_req", side_effect=rpc):
            self.assertEqual(rehearsal.restore(self.root, "copy")["documents"], 501)
        self.assertEqual(batches, [500, 1])

    def test_existing_default_cannot_bypass_verified_restore(self):
        args = SimpleNamespace(baseline=self.root, work=self.root, old_runtime=self.root, new_runtime=self.root)
        with (
            patch.object(rehearsal, "require_disposable"),
            patch.object(rehearsal, "adopt_baseline_scope"),
            patch.object(rehearsal, "os_req", return_value={"count": 1}),
            patch.object(rehearsal, "restore", side_effect=ValueError("target exists")),
            patch.object(rehearsal, "index_state", side_effect=AssertionError("reused existing index")),
            self.assertRaisesRegex(ValueError, "target exists"),
        ):
            rehearsal.rehearsal(args)

    def test_mismatched_restore_is_not_success(self):
        self.save("search", self.baseline([self.hit]))
        item = {"create": {"_index": "trial", "_id": "one", "status": 201}}
        for reply, count in (({"errors": True}, 1), ({"errors": False, "items": []}, 1),
                             ({"errors": False, "items": [item]}, 0)):
            with self.subTest(reply=reply), patch.object(rehearsal, "os_req", side_effect=[
                {"acknowledged": True}, reply, {"count": count, "_shards": self.shards},
            ]), self.assertRaises(ValueError):
                rehearsal.restore(self.root)
