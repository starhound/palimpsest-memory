"""Pin public tool schemas while eliminating hand-written dispatch copies."""
import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

class MCPGenerationTests(unittest.TestCase):
    def setUp(self):
        if importlib.util.find_spec('mcp') is None:self.skipTest('MCP extra unavailable')
    def test_all_public_tool_schemas_are_unchanged(self):
        from adapters import palimpsest_mcp as m
        tools=[t.model_dump(mode='json') for t in asyncio.run(m.mcp.list_tools())]
        # Compare to immutable pre-generation presentation under the same SDK.
        # Pydantic/MCP versions can add legitimate serialization metadata.
        path=Path(__file__).parent/'fixtures/mcp_pre_generation.py'
        spec=importlib.util.spec_from_file_location('mcp_pre_generation_fixture',path)
        baseline=importlib.util.module_from_spec(spec);spec.loader.exec_module(baseline)
        expected=[t.model_dump(mode='json') for t in asyncio.run(baseline.mcp.list_tools())]
        # Only these post-v0.10.5 additions are outside the immutable baseline.
        additions = {'memory_engine_settings_read', 'memory_engine_settings_update', 'code_project_overview', 'memory_brain_map', 'memory_bsc_rebuild', 'memory_bsc_association_recall', 'memory_bsc_sequence_recall', 'memory_search_capabilities', 'code_symbol_search', 'code_incoming_calls', 'code_outgoing_dependencies', 'code_scope_preview'}
        additions |= {'memory_knowledge_status', 'memory_source_list',
                      'memory_source_inspect', 'memory_source_refresh_history', 'memory_source_documents',
                      'memory_source_document', 'memory_source_search',
                      'memory_source_upload_preview',
                      'memory_source_memory_list', 'memory_source_graph',
                      'memory_source_memory_propose'}
        additions |= {'memory_native_tls_inspect', 'memory_representations'}
        additions |= {'session_import_preview', 'session_export_select', 'session_signature_verify'}
        additions |= {'code_untracked_preview', 'code_untracked_index'}
        additions |= {'code_repository_unregister_preview', 'code_repository_unregister'}
        additions |= {'code_revision_snapshots', 'code_revision_compare'}
        additions |= {'code_architecture_preview', 'code_architecture_propose'}
        additions |= {'memory_entity_identity_preview', 'memory_entity_identity_link',
                      'memory_entity_identity_revoke'}
        additions |= {'memory_correction_batch'}
        additions |= {'memory_source_policy_preview', 'memory_source_policy_apply'}
        additions |= {'memory_bsc_put_association', 'memory_bsc_query_association', 'memory_bsc_put_sequence', 'memory_bsc_query_sequence', 'memory_bsc_invalidate_projection', 'memory_bsc_rebuild_projections', 'memory_bsc_purge_expired', 'memory_bsc_recover_projections'}
        additions |= {'candidate_review_preview'}
        self.assertEqual(len(tools), len(expected) + len(additions))
        self.assertEqual({t['name'] for t in tools} - {t['name'] for t in expected}, additions)
        changed_existing = {'session_import', 'memory_search', 'memory_search_hybrid',
                            'memory_retrieval_attribution', 'candidate_review_approve',
                            'semantic_candidate_reject'}
        for name in ('memory_search', 'memory_search_hybrid'):
            actual = next(t for t in tools if t['name'] == name)
            before = next(t for t in expected if t['name'] == name)
            before['inputSchema']['properties']['subject_id'] = {
                'anyOf': [{'type': 'string'}, {'type': 'null'}],
                'default': None, 'title': 'Subject Id'}
            if name == 'memory_search_hybrid':
                before['inputSchema']['properties']['include_evidence_references'] = {
                    'default': False, 'title': 'Include Evidence References', 'type': 'boolean'}
            self.assertEqual(actual, before)
        # Reviewed addition: point and interval attribution selectors.
        attribution = next(t for t in tools if t['name'] == 'memory_retrieval_attribution')
        attribution_before = next(t for t in expected if t['name'] == 'memory_retrieval_attribution')
        for bound in ('overlap_start', 'overlap_end'):
            attribution_before['inputSchema']['properties'][bound] = {
                'anyOf': [{'type': 'string'}, {'type': 'null'}],
                'default': None, 'title': bound.replace('_', ' ').title()}
        self.assertEqual(attribution, attribution_before)
        self.assertEqual([t for t in tools if t['name'] not in additions | changed_existing],
                         [t for t in expected if t['name'] not in changed_existing])
        for tool in tools:
            if tool['name'] in additions:
                self.assertEqual(tool['annotations']['readOnlyHint'], tool['name'] not in {
                    'memory_engine_settings_update', 'memory_bsc_rebuild', 'memory_source_memory_propose',
                     'memory_entity_identity_link', 'memory_entity_identity_revoke',
                     'code_untracked_index', 'code_repository_unregister',
                     'code_architecture_propose', 'memory_correction_batch',
                     'memory_source_policy_apply', 'memory_bsc_put_association', 'memory_bsc_put_sequence', 'memory_bsc_invalidate_projection', 'memory_bsc_rebuild_projections', 'memory_bsc_purge_expired', 'memory_bsc_recover_projections',
                     'candidate_review_preview'})
                if tool['name'] == 'memory_source_policy_preview':
                    self.assertTrue(tool['annotations']['readOnlyHint'])
                if tool['name'] == 'memory_source_policy_apply':
                    self.assertFalse(tool['annotations']['readOnlyHint'])
        # Explicit additive contracts; immutable baseline stays unchanged.
        symbol_search = next(t for t in tools if t['name'] == 'code_symbol_search')
        self.assertEqual(symbol_search['annotations']['readOnlyHint'], True)
        self.assertEqual(symbol_search['inputSchema']['required'], ['repository'])
        self.assertEqual(set(symbol_search['inputSchema']['properties']),
                         {'repository', 'language', 'kind', 'qualified_name_prefix', 'limit', 'cursor'})
        self.assertEqual(symbol_search['inputSchema']['properties']['limit']['default'], 20)
        self.assertEqual(symbol_search['inputSchema']['properties']['cursor']['type'], 'string')
        scope_preview = next(t for t in tools if t['name'] == 'code_scope_preview')
        self.assertTrue(scope_preview['annotations']['readOnlyHint'])
        self.assertEqual(scope_preview['inputSchema']['required'], ['path'])
        self.assertEqual(scope_preview['inputSchema']['properties']['path']['maxLength'], 4096)
        refresh_history = next(t for t in tools if t['name'] == 'memory_source_refresh_history')
        self.assertTrue(refresh_history['annotations']['readOnlyHint'])
        self.assertEqual(refresh_history['inputSchema']['required'], ['source_id'])
        self.assertEqual(refresh_history['inputSchema']['properties']['limit']['minimum'], 1)
        self.assertEqual(refresh_history['inputSchema']['properties']['limit']['maximum'], 20)
        self.assertEqual(refresh_history['inputSchema']['properties']['limit']['default'], 10)
        upload_preview = next(t for t in tools if t['name'] == 'memory_source_upload_preview')
        self.assertTrue(upload_preview['annotations']['readOnlyHint'])
        self.assertEqual(upload_preview['inputSchema']['required'],
                         ['filename', 'mime_type', 'content_b64'])
        self.assertEqual(set(upload_preview['inputSchema']['properties']), {
            'filename', 'mime_type', 'content_b64', 'source_id', 'expected_generation'})
        untracked_preview = next(t for t in tools if t['name'] == 'code_untracked_preview')
        self.assertTrue(untracked_preview['annotations']['readOnlyHint'])
        self.assertEqual(untracked_preview['inputSchema']['required'], ['repository'])
        untracked_index = next(t for t in tools if t['name'] == 'code_untracked_index')
        self.assertFalse(untracked_index['annotations']['readOnlyHint'])
        handoff_preview = next(t for t in tools if t['name'] == 'session_import_preview')
        self.assertTrue(handoff_preview['annotations']['readOnlyHint'])
        self.assertEqual(handoff_preview['inputSchema']['required'], ['document'])
        self.assertEqual(set(handoff_preview['inputSchema']['properties']), {
            'document', 'session_id', 'import_as_candidates', 'allow_foreign_scope', 'request_id',
        })
        identity_preview = next(t for t in tools if t['name'] == 'memory_entity_identity_preview')
        self.assertTrue(identity_preview['annotations']['readOnlyHint'])
        self.assertEqual(identity_preview['inputSchema']['required'], ['mentions'])
        self.assertEqual(identity_preview['inputSchema']['properties']['mentions']['maxItems'], 16)
        identity_link = next(t for t in tools if t['name'] == 'memory_entity_identity_link')
        self.assertFalse(identity_link['annotations']['readOnlyHint'])
        self.assertEqual(set(identity_link['inputSchema']['required']), {
            'mentions', 'canonical_entity_id', 'review_hash', 'confirmed', 'request_id'})
        policy_preview = next(t for t in tools if t['name'] == 'memory_source_policy_preview')
        self.assertTrue(policy_preview['annotations']['readOnlyHint'])
        self.assertEqual(policy_preview['inputSchema']['required'], ['source_id', 'proposed_policy'])
        policy_schema = policy_preview['inputSchema']['properties']['proposed_policy']
        self.assertFalse(policy_schema['additionalProperties'])
        self.assertEqual(set(policy_schema['properties']), {
            'version', 'include_prefixes', 'exclude_patterns',
        })
        self.assertEqual(policy_schema['properties']['include_prefixes']['maxItems'], 32)
        policy_apply = next(t for t in tools if t['name'] == 'memory_source_policy_apply')
        self.assertFalse(policy_apply['annotations']['readOnlyHint'])
        self.assertEqual(set(policy_apply['inputSchema']['required']), {
            'source_id', 'expected_generation', 'preview_sha256', 'proposed_policy',
        })
        handoff_import = next(t for t in tools if t['name'] == 'session_import')
        expected_import = next(t for t in expected if t['name'] == 'session_import')
        expected_import['inputSchema']['properties']['expected_preview_sha256'] = {
            'default': None, 'title': 'Expected Preview Sha256', 'type': 'string',
        }
        self.assertEqual(handoff_import, expected_import)
        review_approve = next(t for t in tools if t['name'] == 'candidate_review_approve')
        expected_review = next(t for t in expected if t['name'] == 'candidate_review_approve')
        for field in ('review_envelope_sha256', 'expected_revision'):
            expected_review['inputSchema']['properties'][field] = {
                'default': None, 'title': field.replace('_', ' ').title(), 'type': 'string',
            }
        self.assertEqual(review_approve, expected_review)
        semantic_reject = next(t for t in tools if t['name'] == 'semantic_candidate_reject')
        expected_semantic_reject = next(t for t in expected if t['name'] == 'semantic_candidate_reject')
        for field in ('review_envelope_sha256', 'expected_revision'):
            expected_semantic_reject['inputSchema']['properties'][field] = {
                'default': None, 'title': field.replace('_', ' ').title(), 'type': 'string',
            }
        self.assertEqual(semantic_reject, expected_semantic_reject)
        review_preview = next(t for t in tools if t['name'] == 'candidate_review_preview')
        self.assertFalse(review_preview['annotations']['readOnlyHint'])
        self.assertEqual(review_preview['inputSchema']['required'], ['id'])
        self.assertEqual(set(review_preview['inputSchema']['properties']), {'id'})
        # Explicit additive resume contract; immutable baseline stays unchanged.
        sequence = next(t for t in tools if t['name'] == 'memory_bsc_sequence_recall')
        self.assertEqual(sequence['inputSchema'], {
            'properties': {
                'episode': {'maxLength': 256, 'minLength': 1, 'title': 'Episode', 'type': 'string'},
                'from_position': {'default': 0, 'maximum': 255, 'minimum': 0, 'title': 'From Position', 'type': 'integer'},
                'limit': {'default': 32, 'maximum': 32, 'minimum': 1, 'title': 'Limit', 'type': 'integer'},
                'prefetch': {'default': False, 'title': 'Prefetch', 'type': 'boolean'},
            }, 'required': ['episode'], 'title': 'memory_bsc_sequence_recallArguments',
            'type': 'object', 'additionalProperties': False,
        })
        association = next(t for t in tools if t['name'] == 'memory_bsc_association_recall')
        self.assertEqual(association['inputSchema'], {
            'properties': {
                'subject': {'maxLength': 256, 'minLength': 1, 'title': 'Subject', 'type': 'string'},
                'relation': {'maxLength': 256, 'minLength': 1, 'title': 'Relation', 'type': 'string'},
                'limit': {'default': 5, 'maximum': 32, 'minimum': 1, 'title': 'Limit', 'type': 'integer'},
                'prefetch': {'default': False, 'title': 'Prefetch', 'type': 'boolean'},
            }, 'required': ['subject', 'relation'], 'title': 'memory_bsc_association_recallArguments',
            'type': 'object', 'additionalProperties': False,
        })
        projection = next(t for t in tools if t['name'] == 'memory_bsc_rebuild')
        self.assertEqual(projection['inputSchema'], {
            'properties': {'fact_ids': {
                'items': {'maxLength': 128, 'minLength': 1, 'type': 'string'},
                'maxItems': 200, 'minItems': 1, 'title': 'Fact Ids', 'type': 'array'}},
            'required': ['fact_ids'], 'title': 'memory_bsc_rebuildArguments',
            'type': 'object', 'additionalProperties': False})
    def test_generated_artifact_and_manifest_exist_and_reproduce(self):
        root=Path(__file__).resolve().parents[1]
        self.assertTrue((root/'adapters/mcp_generated.py').is_file(),'generated pass-through artifact missing')
        from scripts.generate_mcp_tools import generate
        self.assertEqual((root/'adapters/mcp_generated.py').read_text(),generate())
    def test_every_generated_tool_uses_current_service_and_canonical_fields(self):
        root=Path(__file__).resolve().parents[1]
        self.assertTrue((root/'adapters/mcp_presentation.json').is_file(),'presentation manifest missing')
        from adapters import palimpsest_mcp as m
        from adapters.contract_parity import resolve_mcp_to_canon
        from contracts.operations import REGISTRY
        import inspect
        calls=[]
        class Service:
            def dispatch(self,op,args):calls.append((op,args));return {'synthetic':True}
        with patch.object(m,'get_service',return_value=Service()):
            for entry in json.loads((root/'adapters/mcp_presentation.json').read_text()):
                with self.subTest(tool=entry['name']):
                    fn=getattr(m,entry['name']);sig=inspect.signature(fn)
                    supplied={n:'synthetic' for n,p in sig.parameters.items() if p.default is inspect.Parameter.empty}
                    result=fn(**supplied);bound=sig.bind(**supplied);bound.apply_defaults()
                    operation,_=resolve_mcp_to_canon(entry['name'],REGISTRY)
                    self.assertEqual(calls[-1],(operation,{k:bound.arguments[k] for k in entry['fields']}))
                    expected = {'synthetic': True}
                    if entry.get('result_envelope') == 'results':
                        expected = {'results': expected}
                    self.assertEqual(result, expected)


    def test_registration_has_instance_local_service_binding(self):
        from adapters.mcp_generated import register
        from mcp.server.fastmcp import FastMCP
        class Service:
            def __init__(self, marker):self.marker=marker
            def dispatch(self, operation,args):return self.marker
        left=register('memory_health',FastMCP('left'),lambda:Service('left'))
        right=register('memory_health',FastMCP('right'),lambda:Service('right'))
        self.assertEqual(left(),'left')
        self.assertEqual(right(),'right')

if __name__=='__main__':unittest.main()
