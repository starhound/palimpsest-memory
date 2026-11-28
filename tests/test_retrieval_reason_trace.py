"""Content-free reason traces are limited to evidence already returned."""
import json
import unittest

from palimpsest.retrieval_reason_trace import MAX_BYTES, VERSION, attach


class RetrievalReasonTraceTests(unittest.TestCase):
    def test_trace_uses_only_known_returned_evidence_and_never_source_labels(self):
        row = {
            'id': 'visible-id', 'content': 'private source content is not copied',
            'source': 'sensitive-provider-label', 'query_support_version': 'query-support-v1',
            'query_supported_clauses': [0], 'query_support_evidence_ids': ['visible-id'],
            'retrieval_path': 'entity-neighbor', 'entity_bridge': 'secret bridge label',
            'diversity': {'version': 'result-diversity-v4', 'same_source_results': 2,
                          'source_policy': 'exact_label_not_verified_independence'},
        }
        summary = attach([row])
        encoded = json.dumps(row['retrieval_reason_trace'], sort_keys=True)
        self.assertEqual(summary['version'], VERSION)
        self.assertEqual(row['retrieval_reason_trace']['support']['policy_version'], 'query-support-v1')
        self.assertEqual(row['retrieval_reason_trace']['presentation']['source_independence'], 'unknown')
        self.assertFalse(row['retrieval_reason_trace']['presentation']['diversity']['source_label_is_authority'])
        self.assertNotIn('sensitive-provider-label', encoded)
        self.assertNotIn('private source content', encoded)
        self.assertNotIn('secret bridge label', encoded)

    def test_unknown_metadata_stays_unknown_and_trace_byte_cap_is_enforced(self):
        row = {'id': 'id', 'query_support_version': {'not': 'a version'},
               'lexical_match_score': 1, 'retrieval_path': 'invented-path'}
        summary = attach([row])
        trace = row['retrieval_reason_trace']
        self.assertEqual(trace['support']['policy_version'], 'unknown')
        self.assertEqual(trace['presentation']['path'], 'unknown')
        rows = [{'id': str(index)} for index in range(10000)]
        capped = attach(rows)
        self.assertLessEqual(capped['serialized_trace_bytes'], MAX_BYTES)
        self.assertTrue(capped['truncated'])
        self.assertLess(capped['traced_result_count'], len(rows))
        self.assertEqual(capped['traced_result_count'] + capped['untraced_result_count'], len(rows))


if __name__ == '__main__':
    unittest.main()
