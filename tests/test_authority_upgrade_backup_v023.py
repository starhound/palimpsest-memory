"""A partial or replaced OpenSearch index cannot qualify as a backup."""

import json
import tempfile
import unittest
from pathlib import Path

from scripts.authority_upgrade_backup import export_index


class Fixture:
    def __init__(self):
        self.shards = dict(total=2, successful=2, failed=0, skipped=0)
        self.counts = [2, 2]
        self.uuids = ["original", "original"]
        self.pages = []
        for ids in (("a",), ("b",), ()):
            rows = [{"_index": "trial", "_id": key, "_source": {"key": key}} for key in ids]
            self.pages.append(dict(_shards=self.shards.copy(), timed_out=False, _scroll_id="cursor",
                                   hits=dict(total=dict(value=2, relation="eq"), hits=rows)))

    def call(self, method, path, body=None):
        if path == "/trial/_settings":
            return {"trial": {"settings": {"index": {"uuid": self.uuids.pop(0)}}}}
        if path == "/trial/_mapping":
            return {"trial": {"mappings": {}}}
        if path == "/trial/_count":
            return dict(count=self.counts.pop(0), _shards=self.shards.copy())
        if method == "POST" and (path.startswith("/trial/_search?") or path == "/_search/scroll"):
            return self.pages.pop(0)
        raise AssertionError(path)


class BackupIntegrity(unittest.TestCase):
    def test_complete_scroll(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = export_index(Fixture(), "trial", Path(tmp))
            self.assertEqual(result["unique_ids"], 2)
            rows = (Path(tmp) / "trial.documents.ndjson").read_text().splitlines()
            self.assertEqual([json.loads(row)["_id"] for row in rows], ["a", "b"])

    def test_bad_snapshot_never_publishes_documents(self):
        for name, mutate in {
            "partial count": lambda f: f.shards.update(successful=1),
            "null hits": lambda f: f.pages[-1].update(hits=None),
            "missing cursor": lambda f: f.pages[0].pop("_scroll_id"),
            "timeout": lambda f: f.pages[0].update(timed_out=True),
            "missing identity": lambda f: f.uuids.__setitem__(0, "_na_"),
            "skipped": lambda f: f.pages[1]["_shards"].update(skipped=1),
            "partial last page": lambda f: f.pages[-1]["_shards"].update(successful=1),
            "early": lambda f: f.pages[1].update(terminated_early=True),
            "missing timeout": lambda f: f.pages[0].pop("timed_out"),
            "duplicate": lambda f: f.pages[1]["hits"]["hits"][0].update(_id="a"),
            "truncated": lambda f: f.pages[1]["hits"].update(hits=[]),
            "replaced": lambda f: f.uuids.__setitem__(1, "replacement"),
            "changed count": lambda f: f.counts.__setitem__(1, 3),
            "boolean count": lambda f: f.counts.__setitem__(1, True),
        }.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                fixture = Fixture()
                mutate(fixture)
                with self.assertRaises(ValueError):
                    export_index(fixture, "trial", Path(tmp))
                self.assertFalse((Path(tmp) / "trial.documents.ndjson").exists())
