"""Internal historical evidence join against synthetic and disposable OpenSearch."""
from copy import deepcopy
from unittest.mock import patch

from tests.test_opensearch_retrieval_provenance import (
    LiveRetrievalContract,
    OpenSearchFixture,
    RetrievalContract,
    RetrievalEvidenceFixture,
)


class TemporalJoinChecks(RetrievalContract):
    first = '2026-01-01T00:00:00Z'
    boundary = '2026-02-01T00:00:00Z'

    def remember(self):
        return self.authority.remember('Silver Orchid is a synthetic project.', 'fixture', t_valid=self.first)

    def correct(self, row):
        return self.authority.correct(row['id'], row['content'], 'corrected', 1, t_valid=self.boundary)

    def join(self, rows, **selectors):
        return self.provenance._recall_temporal_graph(self.authority, rows, **selectors)

    def check_same_content_revisions_and_body_reads(self):
        old = self.remember()
        self.append('old', row=old)
        new = self.correct(old)
        self.append('new', row=new)
        self.append('wrong-hash', row=old, source_hash='0' * 64)
        self.append('closed', row=old)
        self.provenance.close('closed', request_id='close')
        self.append('stale', row=old)
        self.provenance.stale_revalidate('stale', source_hash='0' * 64, request_id='drift')
        for selectors, expected in (
            ({'overlap_end': self.boundary}, {'old': 1}),
            ({'as_of': self.boundary}, {'new': 2}),
            ({'overlap_start': self.first, 'overlap_end': '2026-03-01T00:00:00Z'}, {'old': 1, 'new': 2}),
        ):
            with self.subTest(selectors=selectors):
                graph = self.join([new, old], **selectors)
                self.assertFalse(graph['truncated'])
                self.assertEqual({edge['evidence']['id']: edge['record']['revision'] for edge in graph['edges']},
                                 expected)
                for edge in graph['edges']:
                    self.assertEqual(edge['record']['content_sha256'], self.source_hash(old))
                    self.assertEqual(edge['evidence']['review_status'], 'unreviewed')
                for private in ('private evidence body', 'private://locator', "'approved'"):
                    self.assertNotIn(private, repr(graph))

        for source_version in ('1', '2'):
            result = self.call('memory_evidence_read', {'id': 'old', 'source_id': old['id'],
                'source_hash': self.source_hash(old), 'source_version': source_version}, writer=True)
            self.assertTrue(result['isError'])
            self.assertNotIn('private evidence body', repr(result))
        self.assertFalse(self.call('memory_evidence_read', {'id': 'new', 'source_id': new['id'],
            'source_hash': self.source_hash(new), 'source_version': '2'}, writer=True)['isError'])

    def check_rechecks_validity_after_realtime_evidence_read(self):
        old = self.remember()
        self.append('old', row=old)
        backend = self.provenance.backend
        request = backend._request

        def correct_during_read(method, path, *args, **kwargs):
            response = request(method, path, *args, **kwargs)
            if path == '/_mget?realtime=true':
                self.correct(old)
            return response

        with patch.object(backend, '_request', side_effect=correct_during_read):
            self.assertEqual(self.join([old], as_of=self.boundary)['edges'], [])
        self.assertEqual(len(self.join([old], as_of=self.first)['edges']), 1)

    def check_parent_retention_and_forget_override_historical_validity(self):
        old = self.remember()
        self.append('old', row=old)
        new = self.correct(old)
        self.assertEqual(len(self.join([old], as_of=self.first)['edges']), 1)
        retained = self.authority.set_retention(old['id'], '2030-01-01T00:00:00Z', expected_revision=new['revision'])
        with patch('palimpsest.opensearch_authority._now', return_value='2030-01-01T00:00:00Z'):
            self.assertEqual(self.join([old], as_of=self.first)['edges'], [])
        self.authority.forget(old['id'], retained['revision'])
        self.assertEqual(self.join([old], as_of=self.first)['edges'], [])

    def check_evidence_absence_cannot_carry_a_document_body(self):
        row = self.remember()
        for evidence_id in ('a-present', 'z-second'):
            self.append(evidence_id, row=row)
        backend = self.provenance.backend
        request = backend._request
        second = self.provenance.aggregates._doc_id('z-second')

        def respond(method, path, *args, **kwargs):
            response = request(method, path, *args, **kwargs)
            if path != '/_mget?realtime=true':
                return response
            documents = []
            for doc in response['docs']:
                if doc['_id'] != second:
                    documents.append(doc)
                    continue
                self.assertIs(doc['found'], True)
                self.assertIn('_source', doc)
                missing = {'_index': doc['_index'], '_id': second, 'found': False}
                if mode == 'contradictory':
                    missing['_source'] = doc['_source']
                elif mode == 'null-body':
                    missing['_source'] = None
                elif mode == 'fields':
                    missing['fields'] = {}
                documents.append(missing)
            self.assertEqual(len(documents), 2)
            return {**response, 'docs': documents}

        for project in (lambda: self.provenance.recall_graph(self.authority, [row]),
                        lambda: self.join([row], as_of=self.first)):
            self.assertEqual([edge['evidence']['id'] for edge in project()['edges']], ['a-present', 'z-second'])
            with patch.object(backend, '_request', side_effect=respond):
                mode = 'absent'
                self.assertEqual([edge['evidence']['id'] for edge in project()['edges']], ['a-present'])
                for mode in ('contradictory', 'null-body', 'fields'):
                    with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, 'invalid evidence readback'):
                        project()

    def check_flagged_temporal_recall_returns_reference_only_edges(self):
        old = self.authority.remember('Copper Orchid is a synthetic project.', 'fixture',
                                      t_valid=self.first)
        self.append('old-ref', row=old)
        new = self.correct(old)
        response = self.search(as_of=self.first, include_evidence_references=True)
        self.assertEqual([(row['id'], row['revision']) for row in response['results']],
                         [(old['id'], 1)])
        references = response['temporal_evidence_references']
        self.assertEqual(references['version'], 'opensearch-temporal-evidence-references-v1')
        self.assertEqual(references['policy'], 'already-recalled-revision-v1')
        self.assertIs(references['bodies'], False)
        self.assertFalse(references['truncated'])
        self.assertEqual(references['edges'], [{'record': {'id': old['id'], 'revision': 1,
                                                           'content_sha256': self.source_hash(old)},
                                                'evidence': {'id': 'old-ref', 'revision': 1,
                                                             'stale_status': 'current',
                                                             'review_status': 'unreviewed'}}])
        for private in ('private evidence body', 'private://locator', 'approved'):
            self.assertNotIn(private, repr(response))

        selectors_to_old = ({'as_of': self.first},
                            {'overlap_start': self.first, 'overlap_end': self.boundary})
        interval = self.search(**selectors_to_old[1], include_evidence_references=True)
        self.assertEqual(interval['temporal_evidence_references']['edges'], references['edges'])

        successor = self.search(as_of=self.boundary, include_evidence_references=True)
        self.assertIn((new['id'], 2), [(row['id'], row['revision']) for row in successor['results']])
        self.assertEqual(successor['temporal_evidence_references']['edges'], [])

        expiry = '2099-01-01T00:00:00Z'
        self.authority.set_retention(old['id'], expiry, expected_revision=new['revision'])
        with patch('palimpsest.opensearch_authority._now', return_value=expiry):
            for selectors in selectors_to_old:
                expired = self.search(**selectors, include_evidence_references=True)
                self.assertEqual(expired['results'], [])
                self.assertEqual(expired['temporal_evidence_references']['edges'], [])
                self.assertNotIn('private evidence body', repr(expired))

        self.provenance.review('old-ref', decision='rejected', request_id='reject-temporal',
                               actor='reviewer-1')
        for selectors in selectors_to_old:
            rejected = self.search(**selectors, include_evidence_references=True)
            self.assertEqual([(row['id'], row['revision']) for row in rejected['results']], [(old['id'], 1)])
            self.assertEqual(rejected['temporal_evidence_references']['edges'], [])
        self.assertNotIn('temporal_evidence_references', self.search(as_of=self.first))

    def check_flagged_references_refuse_untemporal_and_policy_combinations(self):
        from starlette.testclient import TestClient

        from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app

        app = create_authority_app(self.authority, AuthorityCredentials(self.reader, self.writer, 'workspace'),
                                   provenance_service=self.provenance, enable_relationship_recall=True,
                                   enable_native_typo_recall=True)
        with TestClient(app, base_url='http://127.0.0.1:15302', client=('127.0.0.1', 12345)) as client:
            def refused(arguments):
                response = client.post('/mcp', headers={
                    'Accept': 'application/json, text/event-stream',
                    'Authorization': 'Bearer ' + self.reader},
                    json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                          'params': {'name': 'memory_search_hybrid',
                                     'arguments': {'query': 'Copper Orchid', **arguments}}}).json()['result']
                self.assertTrue(response['isError'], response)
                self.assertNotIn('temporal_evidence_references', repr(response))
                return repr(response)

            self.assertIn('include_evidence_references', refused({'include_evidence_references': True}))
            refused({'as_of': self.first, 'include_evidence_references': True, 'relationship_policy': {}})
            refused({'as_of': self.first, 'include_evidence_references': True,
                     'typo_policy': {'version': 'typo-fallback-v1', 'terms': ['orchid']}})


class SyntheticTemporalJoinTests(TemporalJoinChecks):

    test_missing_evidence_with_body = TemporalJoinChecks.check_evidence_absence_cannot_carry_a_document_body
    test_same_content_revisions_and_body_reads = TemporalJoinChecks.check_same_content_revisions_and_body_reads
    test_rechecks_validity = TemporalJoinChecks.check_rechecks_validity_after_realtime_evidence_read
    test_retention_and_forget = TemporalJoinChecks.check_parent_retention_and_forget_override_historical_validity
    test_flagged_references = TemporalJoinChecks.check_flagged_temporal_recall_returns_reference_only_edges
    test_flagged_reference_refusals = TemporalJoinChecks.check_flagged_references_refuse_untemporal_and_policy_combinations

    def setUp(self):
        self.initialize(OpenSearchFixture(), RetrievalEvidenceFixture())

    def test_private_projection_contains_only_exact_references_for_selected_rows(self):
        query = 'Silver Orchid'
        old = self.remember()
        new = self.correct(old)
        other = self.remember()
        for row in (old, new, other):
            evidence_id = f"{row['id']}-{row['revision']}"
            self.provenance.append(evidence_id, content='synthetic evidence', source='fixture:locator',
                request_id=evidence_id, source_id=row['id'],
                provenance={'source_hash': self.source_hash(row), 'source_version': str(row['revision']),
                            'visibility': 'public', 'owner_agent': 'claimed', 'review_status': 'approved'})
            self.provenance.stale_revalidate(evidence_id, source_hash=self.source_hash(row), request_id='revalidate')
        for point, start, limit in ((self.first, None, 1), (None, self.first, 3), (self.boundary, None, 2)):
            with self.subTest(point=point, start=start):
                rows = self.authority.search(query, limit=limit, as_of=point, overlap_start=start)
                before = deepcopy(rows)
                self.assertEqual(len(rows), limit)
                expected = [{'record': {'id': row['id'], 'revision': row['revision'],
                                        'content_sha256': self.source_hash(row)},
                             'evidence': {'id': f"{row['id']}-{row['revision']}", 'revision': 2}} for row in rows]
                projection = self.provenance._recall_temporal_references(self.authority, rows,
                                                                        as_of=point, overlap_start=start)
                self.assertEqual(projection, {'edges': sorted(expected, key=lambda edge: edge['evidence']['id']),
                                              'truncated': False})
                self.assertEqual(rows, before)
                self.assertEqual(self.authority.search(query, limit=limit, as_of=point, overlap_start=start), before)

    def test_private_projection_propagates_incomplete_readbacks_without_partial_references(self):
        old = self.remember()
        self.append('first', row=old)
        self.append('second', row=old)
        self.correct(old)
        rows = self.authority.search('Silver Orchid', as_of=self.first)
        before = deepcopy(rows)
        project = self.provenance._recall_temporal_references
        self.assertEqual([edge['evidence']['id'] for edge in project(self.authority, rows, as_of=self.first)['edges']],
                         ['first', 'second'])
        for backend, damage, message in (
            (self.provenance.backend, lambda docs: docs.pop(), 'OpenSearch evidence readback was incomplete'),
            (self.authority.backend, lambda docs: docs.clear(), 'OpenSearch recall readback was incomplete'),
            (self.authority.backend, lambda docs: docs[0]['_source'].pop('workspace'),
             'invalid temporal authority readback'),
        ):
            request = backend._request

            def incomplete(method, path, *args, request=request, damage=damage, **kwargs):
                response = request(method, path, *args, **kwargs)
                if path == '/_mget?realtime=true':
                    damage(response['docs'])
                return response

            with self.subTest(message=message), patch.object(backend, '_request', side_effect=incomplete):
                with self.assertRaisesRegex(RuntimeError, f'^{message}$'):
                    project(self.authority, rows, as_of=self.first)
            self.assertEqual(rows, before)

    def test_private_projection_distinguishes_missing_parent_from_malformed_readback(self):
        first, second = self.remember(), self.remember()
        self.append('first', row=first)
        self.append('second', row=second)
        rows = self.authority.search('Silver Orchid', as_of=self.first)
        before = deepcopy(rows)
        backend = self.authority.backend
        request = backend._request

        def project():
            result = self.provenance._recall_temporal_references(self.authority, rows, as_of=self.first)
            return [edge['evidence']['id'] for edge in result['edges']]

        def replace_second(fields):
            def respond(method, path, *args, **kwargs):
                response = request(method, path, *args, **kwargs)
                if path == '/_mget?realtime=true' and response['docs'][0]['_id'] == second['id']:
                    response['docs'][0] = {'_id': second['id'], '_index': backend.index, **fields}
                return response
            return respond

        self.assertEqual(project(), ['first', 'second'])
        with patch.object(backend, '_request', side_effect=replace_second({'found': False})):
            self.assertEqual(project(), ['first'])
        for fields in ({'found': False, '_source': []}, {'found': False, '_source': None}, {'found': False, 'fields': {}},
                       {'found': False, '_source': {}}, {'found': False, '_index': 'other'}):
            with self.subTest(fields=fields), patch.object(backend, '_request', side_effect=replace_second(fields)):
                with self.assertRaisesRegex(RuntimeError, '^invalid OpenSearch recall readback$'):
                    project()
        self.assertEqual(rows, before)

    def test_historical_references_omit_owner_claims_and_stale_binding_cannot_read_body(self):
        old = self.remember()
        claims = {'visibility': 'private', 'owner_agent': 'claimed-agent',
                  'owner_deployment': 'claimed-deployment'}
        binding = {'source_id': old['id'], 'source_hash': self.source_hash(old), 'source_version': '1'}
        appended = self.call('memory_evidence_append', {
            'id': 'claimed', 'content': 'synthetic evidence body', 'source': 'fixture:claim',
            'request_id': 'claimed', 'provenance_data': claims, **binding,
        }, writer=True)
        self.assertFalse(appended['isError'], appended)
        saved = self.provenance._verified_row('claimed')['payload']['provenance']
        self.assertEqual({key: saved[key] for key in claims}, claims)
        self.correct(old)
        graph = self.join([old], as_of=self.first)
        self.assertEqual([edge['evidence']['id'] for edge in graph['edges']], ['claimed'])
        for key, value in claims.items():
            self.assertNotIn(key, repr(graph))
            self.assertNotIn(value, repr(graph))
        read = self.call('memory_evidence_read', {'id': 'claimed', **binding}, writer=True)
        self.assertTrue(read['isError'], read)
        self.assertNotIn('synthetic evidence body', repr(read))

    def test_same_record_revisions_share_one_retention_decision(self):
        old = self.remember()
        middle = self.correct(old)
        tip = self.authority.correct(old['id'], old['content'], 'third', middle['revision'],
                                     t_valid='2026-03-01T00:00:00Z')
        self.append('first', row=old)
        self.append('second', row=middle)
        expiry = '2099-01-01T00:00:00Z'
        self.authority.set_retention(old['id'], expiry, expected_revision=tip['revision'])
        backend = self.authority.backend
        evidence = self.provenance.backend
        with (patch('palimpsest.opensearch_authority._now',
                    side_effect=['2098-12-31T23:59:59Z', expiry]) as clock,
              patch.object(backend, '_request', wraps=backend._request) as requests,
              patch.object(evidence, '_request', wraps=evidence._request) as evidence_requests):
            graph = self.join([old, middle], overlap_start=self.first)
        self.assertEqual([(edge['evidence']['id'], edge['record']['revision']) for edge in graph['edges']],
                         [('first', 1), ('second', 2)])
        clock.assert_called_once_with()
        self.assertEqual([call.args for call in requests.call_args_list if call.args[1].startswith('/_mget')],
                         [('POST', '/_mget?realtime=true', {'ids': [old['id']]})])
        for call in requests.call_args_list + evidence_requests.call_args_list:
            method, path = call.args[:2]
            self.assertTrue(method == 'GET' or (method == 'POST' and path in (
                '/_mget?realtime=true', '/_search?allow_partial_search_results=false')), (method, path))
        with patch('palimpsest.opensearch_authority._now', return_value=expiry):
            self.assertEqual(self.join([old, middle], overlap_start=self.first)['edges'], [])

    def test_rejected_review_suppresses_temporal_provenance_edge(self):
        old = self.remember()
        self.append('rejected-temporal', row=old)
        self.provenance.review('rejected-temporal', decision='rejected', request_id='reject-temporal', actor='reviewer-1')
        self.assertEqual(self.join([old], as_of=self.first)['edges'], [])

    def test_historical_join_rejects_incomplete_discovery_before_authorization(self):
        old = self.remember()
        self.append('old', row=old)
        self.correct(old)
        backend = self.provenance.backend
        request = backend._request

        def incomplete(method, path, *args, **kwargs):
            response = request(method, path, *args, **kwargs)
            if path.startswith('/_search'):
                response['_shards'] = {'total': 2, 'successful': 1, 'failed': 0}
            return response

        with (patch.object(backend, '_request', side_effect=incomplete),
              patch.object(self.authority, '_recall_docs') as read_authority):
            with self.assertRaisesRegex(RuntimeError, 'search was incomplete'):
                self.join([old], as_of=self.first)
            read_authority.assert_not_called()

    def test_mcp_withholds_exact_retained_evidence_without_visibility_policy(self):
        old = self.authority.remember('Copper Orchid is a synthetic project.', 'fixture', t_valid=self.first)
        evidence_id = 'historical-only-fixture'
        self.append(evidence_id, row=old)
        self.correct(old)
        graph = self.join([old], as_of=self.first)
        self.assertEqual([(edge['evidence']['id'], edge['record']['revision'],
                           edge['record']['content_sha256']) for edge in graph['edges']],
                         [(evidence_id, 1, self.source_hash(old))])

        with (patch.object(self.provenance, 'recall_graph', wraps=self.provenance.recall_graph) as current,
              patch.object(self.provenance, '_recall_temporal_graph', wraps=self.provenance._recall_temporal_graph) as history,
              patch.object(self.provenance, '_recall_temporal_references',
                           wraps=self.provenance._recall_temporal_references) as projection):
            for selectors in ({'as_of': self.first}, {'overlap_end': self.boundary}):
                with self.subTest(selectors=selectors):
                    response = self.search(**selectors)
                    self.assertEqual([(row['id'], row['revision']) for row in response['results']],
                                     [(old['id'], 1)])
                    self.assertNotIn('source_provenance', response)
                    for private in (evidence_id, 'private evidence body', 'private://locator'):
                        self.assertNotIn(private, repr(response))
            current.assert_not_called()
            history.assert_not_called()
            projection.assert_not_called()

    def test_scope_selectors_and_row_budget_checked_before_lookup(self):
        old = self.remember()
        with patch.object(self.provenance, '_recall_candidates') as lookup:
            for field in ('namespace', 'workspace'):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    self.join([{**old, field: 'other'}], as_of=self.first)
                with patch.object(self.authority, field, 'other'), self.assertRaises(ValueError):
                    self.join([old], as_of=self.first)
            with self.assertRaises(ValueError):
                self.join([])
            with self.assertRaises(ValueError):
                self.join([old], as_of=self.first, overlap_end=self.boundary)
            with self.assertRaises(ValueError):
                self.join([old] * 101, as_of=self.first)
            lookup.assert_not_called()

    def test_realtime_evidence_readback_rejects_scope_mismatch(self):
        old = self.remember()
        self.append('old', row=old)
        self.correct(old)
        self.assertEqual([edge['evidence']['id'] for edge in
                          self.join([old], as_of=self.first)['edges']], ['old'])
        backend = self.provenance.backend
        request = backend._request

        for field in ('namespace', 'workspace'):
            def wrong_scope(method, path, *args, field=field, **kwargs):
                response = request(method, path, *args, **kwargs)
                if path == '/_mget?realtime=true':
                    doc, = response['docs']
                    response = {**response, 'docs': [{
                        **doc, '_source': {**doc['_source'], field: 'other'},
                    }]}
                return response

            with self.subTest(field=field), patch.object(backend, '_request', side_effect=wrong_scope):
                with self.assertRaisesRegex(RuntimeError, '^invalid scoped evidence readback$'):
                    self.join([old], as_of=self.first)

    def test_candidate_overflow_is_reported_without_scanning_past_cap(self):
        old = self.remember()
        for index in range(3):
            self.append(f'a-wrong-{index}', row=old, source_version='2')
        self.append('z-match', row=old)
        backend = self.provenance.backend
        with (patch('palimpsest.opensearch_provenance._RECALL_CANDIDATE_LIMIT', 2),
              patch.object(backend, '_request', wraps=backend._request) as requests):
            projection = self.provenance._recall_temporal_references(self.authority, [old], as_of=self.first)
        self.assertEqual(projection, {'edges': [], 'truncated': True})
        search, readback = [call.args[2] for call in requests.call_args_list if call.args[0] == 'POST']
        self.assertEqual(search['size'], 3)
        self.assertEqual(readback, {'ids': [self.provenance.aggregates._doc_id(f'a-wrong-{i}') for i in range(2)]})


class LiveTemporalJoinTests(TemporalJoinChecks, LiveRetrievalContract):
    test_missing_evidence_with_body = TemporalJoinChecks.check_evidence_absence_cannot_carry_a_document_body
    test_same_content_revisions_and_body_reads = TemporalJoinChecks.check_same_content_revisions_and_body_reads
    test_rechecks_validity = TemporalJoinChecks.check_rechecks_validity_after_realtime_evidence_read
    test_retention_and_forget = TemporalJoinChecks.check_parent_retention_and_forget_override_historical_validity
    test_flagged_references = TemporalJoinChecks.check_flagged_temporal_recall_returns_reference_only_edges
    test_flagged_reference_refusals = TemporalJoinChecks.check_flagged_references_refuse_untemporal_and_policy_combinations
