"""Next25 shared vector-boundary regressions; disposable stores only."""
import unittest
import tempfile
import json
from pathlib import Path
from types import SimpleNamespace
from palimpsest.vector_identity import unit_vector, identity, compatible, validate_record, batch_vectors
from palimpsest.vector_store import SQLiteVectorStore

class VectorNext25Tests(unittest.TestCase):
    def metadata(self):
        return identity({'content':'example','namespace':'n','workspace':'w','vector_revision':'r'},'model',2)

    def test_strict_numeric_components(self):
        for vector in ([True,0],[False,1],['1',0],b'10','10'):
            with self.subTest(vector=vector),self.assertRaises(ValueError):unit_vector(vector)
        self.assertEqual(unit_vector([3,4]),(0.6,0.8))

    def test_vector_iteration_is_bounded(self):
        class TooMany:
            def __iter__(self):
                for _ in range(65538):
                    yield 1.
                raise AssertionError('unbounded input consumption')
        with self.assertRaises(ValueError):unit_vector(TooMany())
        with self.assertRaises(ValueError):unit_vector([1.],65537)

    def test_versioned_source_revision_is_typed_and_bounded(self):
        valid=self.metadata()
        for revision in (None,True,12,{},'r'*4097):
            with self.subTest(revision=type(revision).__name__),self.assertRaises(ValueError):
                validate_record([1.,0.],{**valid,'source_revision':revision})
        no_revision=dict(valid);no_revision.pop('source_revision')
        with self.assertRaises(ValueError):validate_record([1.,0.],no_revision)
        self.assertEqual(validate_record([1.,0.],{**valid,'source_revision':''}),(1.,0.))

    def test_compatible_requires_complete_valid_expected_identity(self):
        meta=self.metadata();record=([1.,0.],meta)
        for expected in ({},{'model_id':'model'},{**meta,'source_revision':True},{**meta,'dimension':True}):
            with self.subTest(expected=expected):self.assertFalse(compatible(record,expected))
        self.assertTrue(compatible(record,meta))

    def test_embedding_batch_consumption_is_cardinality_bounded(self):
        class TooMany:
            def __iter__(self):
                yield [1.,0.]
                yield [1.,0.]
                raise AssertionError('read beyond count plus one')
        batch=SimpleNamespace(model_id='model',dimension=2,normalized=True,vectors=TooMany())
        with self.assertRaises(ValueError):batch_vectors(batch,1)
        class NoRead:
            def __iter__(self):raise AssertionError('invalid count consumed provider data')
        batch.vectors=NoRead()
        for count in (True,-1,1001,'1'):
            with self.subTest(count=count),self.assertRaises(ValueError):batch_vectors(batch,count)
        batch.vectors=[]
        self.assertEqual(batch_vectors(batch,0),[])

    def test_sqlite_corrupt_records_refused_without_rewrite(self):
        with tempfile.TemporaryDirectory() as root:
            store=SQLiteVectorStore(str(Path(root)/'vectors.db'))
            self.addCleanup(store.close)
            meta=self.metadata()
            for key,raw,metadata in [('norm','[2,0]',json.dumps(meta)),('bool','[true,0]',json.dumps(meta)),('meta','[1,0]','[]'),('json','bad','{}')]:
                store.db.execute('INSERT INTO palimpsest_vectors VALUES(?,?,?)',(key,raw,metadata))
            store.db.commit()
            before=store.db.execute('SELECT * FROM palimpsest_vectors ORDER BY key').fetchall()
            for key in ('norm','bool','meta','json'):
                with self.subTest(key=key),self.assertRaises(ValueError):store.get(key)
            self.assertEqual(store.search([1.,0.]),[])
            self.assertEqual(before,store.db.execute('SELECT * FROM palimpsest_vectors ORDER BY key').fetchall())

    def test_sqlite_limit_is_strict_and_checked_before_scan(self):
        store=SQLiteVectorStore(':memory:');self.addCleanup(store.close)
        for limit in (True,1.5,'1',1001):
            with self.subTest(limit=limit),self.assertRaises(ValueError):store.search([1.,0.],limit)
        self.assertEqual(store.search([1.,0.],0),[])
        self.assertEqual(store.search([1.,0.],-1),[])

    def test_sqlite_keys_rejected_before_operations(self):
        store=SQLiteVectorStore(':memory:');self.addCleanup(store.close)
        for key in ('',None,True,12,'bad\x00key','bad\ud800key','x'*513):
            for operation in (lambda:store.get(key),lambda:store.delete(key),lambda:store.upsert(key,[1.,0.])):
                with self.subTest(key=key),self.assertRaises(ValueError):operation()
        self.assertEqual(store.db.execute('SELECT COUNT(*) FROM palimpsest_vectors').fetchone()[0],0)
        store.upsert('valid-key',[1.,0.]);self.assertIsNotNone(store.get('valid-key'))
