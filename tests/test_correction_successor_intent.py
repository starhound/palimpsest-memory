import tempfile
from pathlib import Path
import unittest
from palimpsest.store import Store
from palimpsest.service import Service
from tests.retention_fixtures import remember_verified

class CorrectionSuccessorIntentTests(unittest.TestCase):
    def test_inherited_retention_and_preference_do_not_invent_prior_vector_destination(self):
        with tempfile.TemporaryDirectory() as d:
            s=Store(Path(d)/'db');v=Service(s)
            parent=remember_verified(s,'Cedar retry attempts is 3.','synthetic',memory_type='preference',preference_state='active')
            v.dispatch('set_retention',{'fact_id':parent['id'],'expires_at':'2099-01-01T00:00:00Z','policy':'delete'})
            with s._connection(write=True) as db:db.execute('UPDATE memories SET t_invalid=? WHERE id=?',('2098-01-01T00:00:00Z',parent['id']))
            child=s.correct(parent['id'],'Cedar retry attempts is 7.','explicit-correction')
            self.assertEqual(child['memory_type'],'preference');self.assertEqual(child['preference_state'],'active');self.assertEqual(child['t_invalid'],'2098-01-01T00:00:00Z')
            with s._connection() as db:
                self.assertEqual(db.execute('SELECT expires_at,policy FROM retention WHERE fact_id=?',(child['id'],)).fetchone()[0],'2099-01-01T00:00:00Z')
                self.assertIsNone(db.execute('SELECT * FROM forget_cleanup_jobs WHERE fact_id=?',(child['id'],)).fetchone(),'new private successor has never had an external vector destination')
                self.assertIsNotNone(db.execute('SELECT * FROM forget_cleanup_jobs WHERE fact_id=?',(parent['id'],)).fetchone(),'parent historical obligation must remain')
            with s._connection(write=True) as db:db.execute('UPDATE memories SET content=? WHERE id=?',('new mutation',child['id']))
            with s._connection() as db:self.assertIsNotNone(db.execute('SELECT * FROM forget_cleanup_jobs WHERE fact_id=?',(child['id'],)).fetchone(),'later legitimate mutation must still invalidate')
