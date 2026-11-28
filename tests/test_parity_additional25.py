"""Additional25 parity checks; synthetic known-key records only."""
import unittest
from unittest.mock import Mock, patch
from palimpsest.backend_lifecycle import parity_report
from palimpsest.vector_identity import identity

class ParityAdditionalTests(unittest.TestCase):
    def setUp(self):
        self.meta=identity({'content':'example','namespace':'n','workspace':'w','vector_revision':'r'},'m',2)
        self.left,self.right=Mock(),Mock()
        for store in (self.left,self.right):
            store.inspect.return_value={'ready':True,'dimension':2}
            store.get.return_value=([1.,0.],dict(self.meta))

    def test_identical_metadata_with_different_vectors_is_not_parity(self):
        self.right.get.return_value=([0.,1.],dict(self.meta))
        report=parity_report(self.left,self.right,[('known',self.meta)])
        self.assertFalse(report['ready'])
        self.assertEqual(report['counts']['mismatch'],1)
        self.right.get.return_value=([1.,0.],dict(self.meta))
        self.assertTrue(parity_report(self.left,self.right,[('known',self.meta)])['ready'])

    def test_readiness_dimension_cannot_contradict_records(self):
        for dimension in (3,True,'2'):
            with self.subTest(dimension=dimension):
                self.right.inspect.return_value={'ready':True,'dimension':dimension}
                report=parity_report(self.left,self.right,[('known',self.meta)])
                self.assertFalse(report['ready'])
                self.assertEqual(report['counts']['mismatch'],1)
                self.right.get.assert_not_called()

    def test_manifest_validation_precedes_all_backend_io(self):
        bad=[('bad\x00key',self.meta),('bad\ud800key',self.meta),('known',{**self.meta,'source_revision':'x'*4097}),('known',{**self.meta,'dimension':65537})]
        for item in bad:
            with self.subTest(case=repr(item[0])),self.assertRaises(ValueError):
                parity_report(self.left,self.right,[item])
        self.left.inspect.assert_not_called();self.right.get.assert_not_called()

    def test_cooperative_deadline_stops_followup_io_and_counts_remaining(self):
        now=[0.]
        def elapsed():return now[0]
        def slow_inspect():now[0]=2.;return {'ready':True,'dimension':2}
        self.left.inspect.side_effect=slow_inspect
        with patch('time.monotonic',side_effect=elapsed):
            report=parity_report(self.left,self.right,[('known',self.meta)],timeout=1.)
        self.assertFalse(report['ready']);self.assertIn('deadline_exceeded',report['reasons'])
        self.assertEqual(report['counts']['unavailable'],1)
        self.right.inspect.assert_not_called();self.left.get.assert_not_called()
        self.left.inspect.side_effect=None;now[0]=0.
        def slow_get(key):now[0]=2.;return ([1.,0.],dict(self.meta))
        self.left.get.side_effect=slow_get
        with patch('time.monotonic',side_effect=elapsed):
            report=parity_report(self.left,self.right,[('known',self.meta)],timeout=1.)
        self.assertEqual(report['counts']['unavailable'],1);self.right.get.assert_not_called()
        for timeout in (True,0,-1,float('nan'),301):
            with self.subTest(timeout=timeout),self.assertRaises(ValueError):
                parity_report(self.left,self.right,[],timeout=timeout)

    def test_cli_cleanup_error_is_sanitized_and_remaining_stores_close(self):
        import io,json
        from contextlib import redirect_stdout
        from palimpsest.backend_lifecycle import main
        self.left.close.side_effect=RuntimeError('https://secret.invalid/token')
        output=io.StringIO()
        with patch('palimpsest.native_search_backends.native_vector_backend_from_environment',return_value=self.left):
            with redirect_stdout(output):status=main([])
        result=json.loads(output.getvalue())
        self.assertEqual(status,1);self.assertFalse(result['ready'])
        self.assertEqual(result['reason'],'cleanup_failed')
        self.assertNotIn('secret',output.getvalue())
        self.left.close.assert_called_once()

        from unittest.mock import mock_open
        self.left.reset_mock();self.right.reset_mock()
        output=io.StringIO()
        document=json.dumps([['known',self.meta]]).encode()
        with patch('palimpsest.native_search_backends.native_vector_backend_from_environment',side_effect=[self.left,self.right]):
            with patch('builtins.open',mock_open(read_data=document)):
                with redirect_stdout(output):status=main(['--candidates','synthetic.json','--timeout','1'])
        self.assertEqual(status,1)
        self.right.close.assert_called_once()
        self.assertEqual(json.loads(output.getvalue())['reason'],'cleanup_failed')
        self.assertNotIn('secret',output.getvalue())

    def test_real_sqlite_parity_detects_same_identity_wrong_vector(self):
        import tempfile
        from pathlib import Path
        from palimpsest.backend_lifecycle import ExplicitSQLiteBackend
        with tempfile.TemporaryDirectory() as root:
            left=ExplicitSQLiteBackend(str(Path(root)/'a.db'),2)
            right=ExplicitSQLiteBackend(str(Path(root)/'b.db'),2)
            try:
                left.initialize();right.initialize()
                left.upsert('known',[1.,0.],self.meta)
                right.upsert('known',[0.,1.],self.meta)
                before=[Path(root,x).read_bytes() for x in ('a.db','b.db')]
                result=parity_report(left,right,[('known',self.meta)],timeout=1)
                self.assertFalse(result['ready']);self.assertEqual(result['counts']['mismatch'],1)
                self.assertEqual(before,[Path(root,x).read_bytes() for x in ('a.db','b.db')])
            finally:
                left.close();right.close()
