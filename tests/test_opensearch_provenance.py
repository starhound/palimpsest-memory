import copy
import os
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from unittest.mock import patch

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_aggregate import AggregateConflict, OpenSearchAggregate
from palimpsest.opensearch_provenance import OpenSearchProvenanceService
from tests.test_opensearch_aggregate import Fixture


class SearchFixture(Fixture):
    def _request(self, method, path, body=None, **kwargs):
        if method == "POST" and path in ("/_search", "/_search?allow_partial_search_results=false"):
            terms = {term: value for clause in body["query"]["bool"]["filter"]
                     for term, value in clause.get("term", {}).items()}
            after = body.get("search_after", [None])[0]
            rows = []
            for ident, doc in self.docs.items():
                src = doc["_source"]
                if all((src.get(field) if not field.startswith("payload.") else src.get("payload", {}).get(field.split(".", 1)[1])) == value
                       for field, value in terms.items()):
                    rows.append({"_id": ident, "_index": self.index, "_source": copy.deepcopy(src), "sort": [src["resource_id"]]})
            rows.sort(key=lambda hit: hit["_source"]["resource_id"])
            page = [hit for hit in rows if after is None or hit["sort"][0] > after]
            return {"timed_out": False, "_shards": {"total": 1, "successful": 1, "skipped": 0, "failed": 0},
                    "hits": {"hits": page[:body["size"]], "total": {"relation": "eq", "value": len(rows)}}}
        return super()._request(method, path, body, **kwargs)


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.backend = SearchFixture()
        self.repo = OpenSearchProvenanceService(self.backend, "synthetic-ns", "synthetic-ws")
        self.repo.initialize()

    def test_append_returns_confirmed_evidence_in_both_lookup_layouts(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                backend = SearchFixture()
                repo = OpenSearchProvenanceService(backend, "synthetic-ns", "synthetic-ws")
                if legacy:
                    OpenSearchAggregate(backend, repo.namespace, repo.workspace).initialize()
                repo.initialize()
                mapping = copy.deepcopy(backend.mapping)
                append = partial(repo.append, "ev-1", content="synthetic evidence",
                                 source="doc://fixture", source_id="memory-1", request_id="append-1")
                first = append()
                self.assertEqual((first["id"], first["revision"]), ("ev-1", 1))
                self.assertTrue(first["digest_verified"])
                persisted = copy.deepcopy(next(iter(backend.docs.values())))
                row = persisted["_source"]
                self.assertEqual(row["payload"]["source_id"], "memory-1")
                if legacy:
                    self.assertNotIn("evidence_source_id", row)
                else:
                    self.assertEqual(row["evidence_source_id"], "memory-1")
                self.assertEqual(append(), first)
                self.assertEqual(list(backend.docs.values()), [persisted])
                self.assertEqual(backend.mapping, mapping)

    def test_append_is_idempotent_and_binds_exact_versioned_source(self):
        with patch("sqlite3.connect", side_effect=AssertionError("SQLite forbidden")):
            first = self.repo.append("evidence-1", content="synthetic evidence", source="doc://a",
                                     provenance={"source_hash": "h1", "source_version": "v1"},
                                     source_id="memory-1", request_id="append-1")
            replay = self.repo.append("evidence-1", content="synthetic evidence", source="doc://a",
                                      provenance={"source_hash": "h1", "source_version": "v1"},
                                      source_id="memory-1", request_id="append-1")
        self.assertEqual(first, replay)
        with self.assertRaises(AggregateConflict):
            self.repo.append("evidence-1", content="synthetic evidence", source="doc://a",
                             provenance={"source_hash": "h2", "source_version": "v2"},
                             source_id="memory-1", request_id="append-1")
        self.assertTrue(self.repo.verify()["valid"])

    def test_read_rejects_authoritative_source_mismatch_and_is_scoped(self):
        self.repo.append("evidence-1", content="secret text", source="private://loc",
                         provenance={"source_hash": "h1", "source_version": "v1"},
                         source_id="memory-1", request_id="append-1")
        self.assertEqual(self.repo.read("evidence-1", authoritative_source={"source_id": "memory-1", "source_hash": "h1", "source_version": "v1"})["id"], "evidence-1")
        with self.assertRaises(AggregateConflict):
            self.repo.read("evidence-1", authoritative_source={"source_id": "memory-1", "source_hash": "changed", "source_version": "v1"})
        other = OpenSearchProvenanceService(self.backend, "other-ns", "synthetic-ws")
        with self.assertRaises(ValueError):
            other.read("evidence-1")

    def test_indexed_enumeration_is_stable_verified_and_privacy_bounded(self):
        for n in range(4):
            self.repo.append(f"ev-{n}", content=f"secret-{n}", source=f"secret-ref-{n}",
                             provenance={"source_version": f"v{n}"}, request_id=f"req-{n}")
        page1 = self.repo.list(limit=2)
        page2 = self.repo.list(limit=2, after=page1["next_after"])
        self.assertEqual([r["id"] for r in page1["results"] + page2["results"]], ["ev-0", "ev-1", "ev-2", "ev-3"])
        self.assertNotIn("secret-", repr(page1["results"]))
        self.assertNotIn("secret-ref", repr(page1["results"]))
        self.assertTrue(self.repo.verify()["valid"])

    def _search_response(self, response):
        request = self.backend._request
        return patch.object(self.backend, '_request', side_effect=lambda method, path, *a, **kw:
                            response if path.split('?')[0] == '/_search' else request(method, path, *a, **kw))

    def test_enumeration_requires_complete_bounded_search(self):
        complete = {'timed_out': False, '_shards': {'total': 1, 'successful': 1, 'skipped': 0, 'failed': 0},
                    'hits': {'hits': []}}
        for changes in ({'timed_out': True}, {'timed_out': None}, {'terminated_early': True},
                        {'_shards': None}, {'_shards': {'total': 2, 'successful': 1, 'failed': 0}},
                        {'_shards': {'total': 1, 'successful': 0, 'failed': 1}},
                        {'_shards': {'total': 1, 'successful': 1, 'failed': False}},
                        {'_shards': {'total': 0, 'successful': 0, 'failed': 0}},
                        {'hits': {'hits': [{}] * 501}}, {'error': {}}, {'hits': []}):
            for operation in (self.repo.list, self.repo.verify):
                with self.subTest(changes=list(changes), operation=operation.__name__), \
                        self._search_response({**complete, **changes}) as request:
                    with self.assertRaisesRegex(RuntimeError, 'search'):
                        operation()
                    path, query = next(c.args[1:3] for c in request.call_args_list
                                       if c.args[1].startswith('/_search'))
                    self.assertEqual(path, '/_search?allow_partial_search_results=false')
                    self.assertEqual(query['size'], 500)

    def test_enumeration_validates_trailing_hits_and_readbacks_before_listing(self):
        for ident in ('a', 'b', 'c'):
            self.repo.append(ident, content='body', source='ref', request_id=ident)
        search = self.backend._request('POST', '/_search', {'size': 500, 'query': {'bool': {'filter': []}}})
        tail = search['hits']['hits'][-1]
        tail['_source']['namespace'] = 'wrong-scope'
        with self._search_response(search), self.assertRaisesRegex(RuntimeError, 'scope mismatch'):
            self.repo.list(limit=1)
        doc = self.backend.docs[self.repo.aggregates._doc_id('c')]['_source']
        doc['payload']['content'] = 'corrupt'
        with self.assertRaisesRegex(RuntimeError, 'evidence integrity'):
            self.repo.list(limit=1)
        doc['namespace'] = 'wrong-scope'
        with self._search_response({**search, 'hits': {**search['hits'], 'hits': [*search['hits']['hits'][:-1],
                                                               {**tail, '_source': {**tail['_source'], 'namespace': self.repo.namespace}}]}}):
            with self.assertRaisesRegex(RuntimeError, 'scope'):
                self.repo.verify()

    def test_verify_covers_second_page_and_rejects_omitted_tail(self):
        ids = [f'ev-{n:03}' for n in range(501)]
        for ident in ids:
            self.repo.append(ident, content='fixture body', source='fixture ref', request_id=ident)
        request = self.backend._request

        def search(method, path, body=None, *, omit=False, **kwargs):
            response = request(method, path, body, **kwargs)
            if path.startswith('/_search'):
                response['hits']['total'] = {'relation': 'eq', 'value': len(ids)}
                if omit and body.get('search_after') == [ids[499]]:
                    response['hits']['hits'].clear()
            return response

        self.backend.docs[self.repo.aggregates._doc_id(ids[-1])]['_source']['payload']['content'] = 'altered'
        with patch.object(self.backend, '_request', side_effect=search):
            self.assertEqual(self.repo.verify(), {'valid': False, 'count': len(ids),
                                                 'invalid_ids': ids[-1:], 'content_included': False})
        with patch.object(self.backend, '_request', side_effect=lambda *a, **kw: search(*a, omit=True, **kw)):
            with self.assertRaisesRegex(RuntimeError, 'search'):
                self.repo.verify()

    def test_verify_reports_digest_failure_without_weakening_list(self):
        for ident in ('bad', 'good'):
            self.repo.append(ident, content='private body', source='private://locator', request_id=ident)
        self.backend.docs[self.repo.aggregates._doc_id('bad')]['_source']['payload']['content'] = 'altered'
        self.assertEqual(self.repo.verify(), {'valid': False, 'count': 2,
                                             'invalid_ids': ['bad'], 'content_included': False})
        with self.assertRaisesRegex(RuntimeError, 'evidence integrity'):
            self.repo.list()

    def test_stale_revalidation_stays_suppressed_on_mismatch_and_replays(self):
        self.repo.append("ev", content="evidence", source="ref", provenance={"source_hash": "good", "source_version": "v1"}, request_id="append")
        stale = self.repo.stale_revalidate("ev", source_hash="bad", source_version="v2", request_id="check-1")
        self.assertEqual(stale["outcome"], "superseded")
        self.assertFalse(stale["eligible"])
        self.assertEqual(self.repo.list()["results"], [])
        self.assertEqual(self.repo.stale_revalidate("ev", source_hash="bad", source_version="v2", request_id="check-1"), stale)
        valid = self.repo.stale_revalidate("ev", source_hash="good", source_version="v1", request_id="check-2")
        self.assertEqual(valid["outcome"], "revalidated")
        conflicting_version = self.repo.stale_revalidate("ev", source_hash="good", source_version="v2", request_id="check-3")
        self.assertEqual(conflicting_version["outcome"], "revalidated")
        self.assertTrue(conflicting_version["eligible"])

    def test_stale_revalidation_uses_sqlite_hash_precedence(self):
        self.repo.append("precedence", content="evidence", source="ref",
                         provenance={"source_hash": "same-hash", "source_version": "v1"},
                         request_id="append-precedence")
        result = self.repo.stale_revalidate("precedence", source_hash="same-hash",
                                            source_version="new-version", request_id="hash-wins")
        self.assertEqual(result["outcome"], "revalidated")
        self.assertTrue(result["eligible"])

    def test_stale_evidence_body_is_suppressed_until_current_source_revalidated(self):
        self.repo.append("stale-body", content="private old body", source="private://old",
                         provenance={"source_hash": "old-hash", "source_version": "v1"},
                         request_id="append-stale-body")
        stale = self.repo.stale_revalidate("stale-body", source_hash="new-hash",
                                           request_id="mark-stale")
        self.assertFalse(stale["eligible"])
        with self.assertRaises(AggregateConflict):
            self.repo.read("stale-body")
        # Ineligible enumeration may expose metadata, never body, source locator,
        # or a stale eligibility assertion.
        enumerated = self.repo.list(include_ineligible=True)
        self.assertNotIn("private old body", repr(enumerated))
        self.assertNotIn("private://old", repr(enumerated))
        self.assertNotIn("eligible", repr(enumerated))
        self.repo.stale_revalidate("stale-body", source_hash="old-hash",
                                   request_id="restore-current")
        self.assertEqual(self.repo.read("stale-body")["content"], "private old body")

    def test_list_does_not_expose_an_invalid_or_stale_search_hit(self):
        self.repo.append('ev', content='original', source='ref', provenance={'source_hash': 'good'}, request_id='append')
        search = self.backend._request('POST', '/_search', {'size': 5, 'query': {'bool': {'filter': []}}})
        self.repo.stale_revalidate('ev', source_hash='bad', request_id='revalidate')
        request = self.backend._request
        with patch.object(self.backend, '_request', side_effect=lambda method, path, *a, **kw:
                          search if path.split('?')[0] == '/_search' else request(method, path, *a, **kw)):
            self.assertEqual(self.repo.list()['results'], [])

    def test_concurrent_identical_revalidation_replays_one_event(self):
        self.repo.append("ev-race", content="evidence", source="ref",
                         provenance={"source_hash": "h", "source_version": "v"}, request_id="append-race")
        barrier = threading.Barrier(2)
        def attempt():
            barrier.wait(timeout=5)
            return self.repo.stale_revalidate("ev-race", source_hash="h", source_version="v",
                                              request_id="same-check")
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: attempt(), range(2)))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(len(self.repo.read("ev-race")["events"]), 1)

    def test_concurrent_distinct_appends_and_lifecycle_close(self):
        barrier = threading.Barrier(2)
        def append(i):
            barrier.wait(timeout=5)
            return self.repo.append(f"ev-{i}", content=f"body-{i}", source=f"ref-{i}", request_id=f"r-{i}")
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(append, range(2)))
        self.assertEqual(len({row["id"] for row in rows}), 2)
        self.assertEqual(self.repo.close("ev-0", request_id="close-0")["status"], "closed")
        with self.assertRaises(AggregateConflict):
            self.repo.stale_revalidate("ev-0", source_hash="h", request_id="after-close")
        self.assertTrue(self.repo.verify()["valid"])

_PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT")


@unittest.skipUnless(_PORT, "requires disposable loopback OpenSearch")
class LiveProvenanceTests(unittest.TestCase):
    def setUp(self):
        if not _PORT or not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
            self.fail("PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port")
        self.index = "palimpsest-provenance-contract-" + uuid.uuid4().hex
        self.backend = NativeOpenSearchVectorStore(f"http://127.0.0.1:{int(_PORT)}", self.index, 2)
        root = self.backend._request("GET", "/", root=True)
        self.assertEqual(root["cluster_name"], "palimpsest-authority-contract-test")
        template = "/_index_template/" + self.index
        self.addCleanup(self.backend._request, "DELETE", template, root=True, allow_not_found=True)
        self.assertIs(self.backend._request("PUT", template, {
            "index_patterns": [self.index], "template": {"settings": {"number_of_replicas": 0}},
        }, root=True).get("acknowledged"), True)
        self.addCleanup(self.backend._request, "DELETE", "", allow_not_found=True)
        self.repo = OpenSearchProvenanceService(self.backend, "synthetic-ns", "synthetic-ws")
        with patch("sqlite3.connect", side_effect=AssertionError("SQLite forbidden")):
            self.repo.initialize()

    def test_live_append_verify_revalidate_and_scoped_read(self):
        with patch("sqlite3.connect", side_effect=AssertionError("SQLite forbidden")):
            self.repo.append("live-evidence", content="synthetic body", source="synthetic://source",
                             source_id="memory-1", provenance={"source_hash": "hash-1", "source_version": "rev-1"},
                             request_id="append-1")
            self.assertEqual(self.repo.list()["results"][0]["id"], "live-evidence")
            self.assertTrue(self.repo.verify()["valid"])
            self.assertTrue(self.repo.stale_revalidate("live-evidence", source_hash="hash-1",
                                                       source_version="rev-1", request_id="check-1")["eligible"])
            self.assertEqual(self.repo.read("live-evidence")["content"], "synthetic body")


if __name__ == "__main__":
    unittest.main()
