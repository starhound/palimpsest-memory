"""Additional handoff validation behaviors (additional25 lane).

Ten genuine gaps found by inspecting palimpsest/session_handoff.py, covered in
RED/GREEN batches:

A. strict JSON parsing: duplicate keys and non-finite constants are refused,
   the version field must be a strict integer (booleans and floats are not
   accepted), and undecodable UTF-8 or surrogate text raises a fixed
   HandoffError that never echoes raw document content;
B. the v1 envelope/scope/session/item field sets are exact (extensions are
   refused), item seq values must be ordered positive unique integers, and
   pinned must be a strict boolean;
C. the session status must be a known status consistent with its timestamps,
   and scope/source/control bounds are enforced before any write;
D. export reports honest selected/available counts and a truncated flag
   without changing the hashed document body, and candidate-mode imports honor
   request_id, conflicting atomically on same id/different document or target.

Fixtures use real disposable Stores and real exported handoff documents.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contracts.operations import IdempotencyConflict
from palimpsest.identity import Identity
from palimpsest.session_handoff import (HandoffError, _digest, session_export, session_import,
                                        validate_document)
from palimpsest.store import Store


class Additional25HandoffTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.path = Path(self.td.name) / 'handoff.sqlite3'
        self.store = Store(self.path, namespace='ns', workspace='alpha')
        self.store.session_put('work-1', 'Resume Atlas certificate rotation at 15%', source='turn-1')
        self.store.session_put('work-1', 'Release notes stay in YAML', source='turn-2')
        self.store.session_pin('work-1', 'Target region is east-new')
        self.document = session_export(self.store, 'work-1')['document']

    def tearDown(self):
        self.td.cleanup()

    def mutated(self, mutate):
        """Apply a mutation to the body and re-seal it so the structural check, not the hash, is under test."""
        body = json.loads(json.dumps({k: v for k, v in self.document.items() if k != 'sha256'}))
        mutate(body)
        return dict(body, sha256=_digest(body))

    # ---- batch A: strict parsing, strict version type, fixed encoding errors ----

    def test_duplicate_json_keys_are_refused(self):
        text = json.dumps(self.document, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        duplicated = text.replace('"format":"palimpsest-session-handoff"',
                                  '"format":"spoofed","format":"palimpsest-session-handoff"', 1)
        self.assertNotEqual(duplicated, text)
        for payload in (duplicated, duplicated.encode('utf-8')):
            with self.subTest(kind=type(payload).__name__):
                with self.assertRaises(HandoffError):
                    validate_document(payload)
        # A nested duplicate key is refused as well, even though the collapse is hash-consistent.
        nested = text.replace('"content":"Resume Atlas certificate rotation at 15%"',
                              '"content":"spoofed","content":"Resume Atlas certificate rotation at 15%"', 1)
        self.assertNotEqual(nested, text)
        with self.assertRaises(HandoffError):
            validate_document(nested)

    def test_nonfinite_json_constants_are_refused(self):
        for constant in ('NaN', 'Infinity', '-Infinity'):
            with self.subTest(constant=constant):
                bad = self.mutated(lambda body: body['items'][0].__setitem__('created_at', float(constant)))
                text = json.dumps(bad)  # json.dumps emits the bare constant by default
                self.assertIn(constant, text)
                for payload in (text, text.encode('utf-8')):
                    with self.assertRaises(HandoffError):
                        validate_document(payload)

    def test_version_must_be_a_strict_integer_not_bool_or_float(self):
        for bad_version in (True, False, 1.0, '1'):
            with self.subTest(version=bad_version):
                bad = self.mutated(lambda body: body.__setitem__('version', bad_version))
                with self.assertRaisesRegex(HandoffError, 'version'):
                    validate_document(bad)
        self.assertEqual(validate_document(self.document)['version'], 1)

    def test_undecodable_bytes_and_surrogate_text_raise_fixed_handoff_errors(self):
        raw = json.dumps(self.document).encode('utf-8')
        for label, bad in (('leading', b'\xff' + raw), ('trailing', raw + b'\xfe')):
            with self.subTest(bad=label):
                with self.assertRaises(HandoffError) as raised:
                    validate_document(bad)
                self.assertNotIn('0xff', str(raised.exception))
                self.assertNotIn('0xfe', str(raised.exception))
        # A str carrying an unpaired surrogate is refused with a fixed message.
        surrogated = raw.decode('utf-8')
        surrogated = surrogated[:20] + '\ud800' + surrogated[20:]
        with self.assertRaises(HandoffError) as raised:
            validate_document(surrogated)
        self.assertNotIn('\ud800', str(raised.exception))
        # A JSON \ud800 escape smuggles surrogate text into a value.
        escaped = json.dumps(self.document).replace('"session_id": "work-1"', '"session_id": "\\ud800work-1"')
        self.assertNotEqual(escaped, json.dumps(self.document))
        with self.assertRaises(HandoffError) as raised:
            validate_document(escaped)
        self.assertNotIn('work-1', str(raised.exception))


    # ---- batch B: exact v1 field sets, ordered seq, strict pinned ----

    def test_envelope_scope_session_and_item_field_sets_are_exact(self):
        cases = {
            'envelope extension': lambda body: body.__setitem__('extra', 'nope'),
            'scope extension': lambda body: body['scope'].__setitem__('tenant', 'nope'),
            'session extension': lambda body: body['session'].__setitem__('author', 'nope'),
            'item extension': lambda body: body['items'][0].__setitem__('score', 1),
            'envelope omission': lambda body: body.pop('scope'),
            'scope omission': lambda body: body['scope'].pop('workspace'),
            'session omission': lambda body: body['session'].pop('status'),
            'item omission': lambda body: body['items'][0].pop('created_at'),
        }
        for label, mutate in cases.items():
            with self.subTest(case=label):
                with self.assertRaisesRegex(HandoffError, 'field'):
                    validate_document(self.mutated(mutate))
        # The unmutated real export remains valid.
        validate_document(self.document)

    def test_item_seq_must_be_ordered_positive_unique_integers(self):
        def set_seqs(seqs):
            return lambda body: [item.__setitem__('seq', seq) for item, seq in zip(body['items'], seqs)]
        cases = {
            'missing': set_seqs([None, None, None]),
            'zero': set_seqs([0, 1, 2]),
            'negative': set_seqs([-1, 0, 1]),
            'float': set_seqs([1.5, 2, 3]),
            'bool': set_seqs([True, 2, 3]),
            'string': set_seqs(['1', 2, 3]),
            'unordered': set_seqs([2, 1, 3]),
            'duplicated': set_seqs([1, 1, 2]),
            'gap': set_seqs([1, 3, 4]),
            'restart': set_seqs([1, 2, 1]),
        }
        for label, mutate in cases.items():
            with self.subTest(seq=label):
                with self.assertRaisesRegex(HandoffError, 'seq'):
                    validate_document(self.mutated(mutate))
        # The exporter's own ordering stays valid.
        self.assertEqual([i['seq'] for i in validate_document(self.document)['items']], [1, 2, 3])

    def test_item_pinned_must_be_a_strict_boolean(self):
        for label, pinned in (('string', 'true'), ('int', 1), ('null', None), ('float', 0.0)):
            with self.subTest(pinned=label):
                bad = self.mutated(lambda body: body['items'][2].__setitem__('pinned', pinned))
                with self.assertRaisesRegex(HandoffError, 'pinned'):
                    validate_document(bad)
        # The real export carries strict booleans and stays valid.
        self.assertEqual([i['pinned'] for i in self.document['items']], [False, False, True])
        validate_document(self.document)


    # ---- batch C: session status/timestamp consistency, bounds before writes ----

    def test_session_status_must_be_known_and_consistent_with_timestamps(self):
        def set_session(**kwargs):
            def mutate(body):
                body['session'].update(kwargs)
            return mutate
        cases = {
            'unknown status': set_session(status='archived'),
            'empty status': set_session(status=''),
            'open with closed_at': set_session(status='open', closed_at='2027-01-01T00:00:00.000Z'),
            'closed without closed_at': set_session(status='closed', closed_at=None),
            'closed before created': set_session(status='closed', closed_at='2001-01-01T00:00:00.000Z'),
            'malformed closed_at': set_session(status='closed', closed_at='not-a-timestamp'),
            'malformed created_at': set_session(created_at='yesterday'),
            'null created_at': set_session(created_at=None),
        }
        for label, mutate in cases.items():
            with self.subTest(case=label):
                with self.assertRaisesRegex(HandoffError, 'session'):
                    validate_document(self.mutated(mutate))
        # A consistently closed session round-trips: close the real session and re-export.
        self.store.session_close('work-1')
        closed = session_export(self.store, 'work-1')['document']
        self.assertEqual(closed['session']['status'], 'closed')
        self.assertIsNotNone(closed['session']['closed_at'])
        validate_document(closed)

    def test_scope_source_and_request_id_bounds_are_enforced_before_any_write(self):
        owner = Identity('owner', 'deploy', 'alpha')
        cases = {
            'long namespace': lambda body: body['scope'].__setitem__('namespace', 'n' * 500),
            'long workspace': lambda body: body['scope'].__setitem__('workspace', 'w' * 500),
            'empty namespace': lambda body: body['scope'].__setitem__('namespace', ''),
            'blank workspace': lambda body: body['scope'].__setitem__('workspace', '   '),
            'long source': lambda body: body['items'][0].__setitem__('source', 's' * 5000),
        }
        for label, mutate in cases.items():
            with self.subTest(bound=label):
                with self.assertRaises(HandoffError):
                    validate_document(self.mutated(mutate))
                with patch.object(self.store, 'session_open') as opened, \
                     patch.object(self.store, 'candidate_enqueue') as enqueued:
                    with self.assertRaises(HandoffError):
                        session_import(self.store, self.mutated(mutate), import_as_candidates=True, principal=owner)
                    opened.assert_not_called()
                    enqueued.assert_not_called()
        # A request_id beyond its bound is refused before any write in either mode.
        for mode, kwargs in (('session', {}), ('candidates', {'import_as_candidates': True, 'principal': owner})):
            with self.subTest(mode=mode):
                with patch.object(self.store, 'session_open') as opened, \
                     patch.object(self.store, 'session_put') as put, \
                     patch.object(self.store, 'candidate_enqueue') as enqueued:
                    with self.assertRaises(ValueError):
                        session_import(self.store, self.document, session_id='work-2',
                                       request_id='r' * 500, **kwargs)
                    opened.assert_not_called()
                    put.assert_not_called()
                    enqueued.assert_not_called()
        # The store is untouched by the refused imports.
        self.assertEqual(self.store.session_list(session_id='work-2'), [])
        self.assertEqual(self.store.candidate_list(), [])



    def test_export_discloses_truncated_selection_without_changing_body(self):
        complete=session_export(self.store,'work-1',limit=1000)
        selected=session_export(self.store,'work-1',limit=1)
        self.assertEqual(complete['available_item_count'],3)
        self.assertFalse(complete['truncated'])
        self.assertEqual(selected['item_count'],1)
        self.assertEqual(selected['available_item_count'],3)
        self.assertTrue(selected['truncated'])
        self.assertNotIn('truncated',selected['document'])
        validate_document(selected['document'])


    def test_candidate_request_is_atomic_bound_to_document_target_and_actor(self):
        owner=Identity('owner','deploy','alpha')
        kwargs=dict(import_as_candidates=True,principal=owner,request_id='candidate-import-1')
        first=session_import(self.store,self.document,session_id='review-1',**kwargs)
        second=session_import(self.store,self.document,session_id='review-1',**kwargs)
        self.assertTrue(second['replayed'])
        self.assertEqual(first['candidate_ids'],second['candidate_ids'])
        before=len(self.store.candidate_list())
        changed=self.mutated(lambda body:body['items'][0].update(content='New untrusted fictional statement'))
        for document,target,actor in [(changed,'review-1',owner),(self.document,'review-2',owner),(self.document,'review-1',Identity('other','deploy','alpha'))]:
            with self.subTest(target=target,actor=actor.agent),self.assertRaises(IdempotencyConflict):
                session_import(self.store,document,session_id=target,import_as_candidates=True,principal=actor,request_id='candidate-import-1')
        self.assertEqual(before,len(self.store.candidate_list()))
        original=self.store.candidate_enqueue
        calls=[0]
        def fail_late(*args,**kwargs):
            result=original(*args,**kwargs);calls[0]+=1
            if calls[0]==2:raise RuntimeError('injected')
            return result
        fresh=self.mutated(lambda body:body['items'][0].update(content='A distinct synthetic item'))
        with patch.object(self.store,'candidate_enqueue',side_effect=fail_late):
            with self.assertRaises(RuntimeError):session_import(self.store,fresh,session_id='review-3',import_as_candidates=True,principal=owner,request_id='late-failure')
        self.assertEqual(before,len(self.store.candidate_list()))
        with self.store._connection() as db:self.assertIsNone(db.execute('SELECT 1 FROM requests WHERE request_id=?',('late-failure',)).fetchone())


    def test_direct_mapping_invalid_values_use_fixed_handoff_error(self):
        for value in (float('nan'),float('inf'),object()):
            bad=dict(self.document);bad['extra']=value
            with self.subTest(value=type(value).__name__),self.assertRaises(HandoffError):validate_document(bad)
        for field,value in [('namespace','bad\x00scope'),('workspace','bad\x7fworkspace')]:
            with self.subTest(field=field),self.assertRaises(HandoffError):
                validate_document(self.mutated(lambda body:body['scope'].update({field:value})))
        with self.assertRaises(HandoffError):validate_document(self.mutated(lambda body:body['items'][0].update(source='bad\nsource')))

if __name__ == '__main__':
    unittest.main()
