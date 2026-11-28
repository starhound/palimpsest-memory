"""Authenticated audit actors come from the server principal, not tool text."""
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock
from palimpsest.store import Store
from palimpsest.service import Service
from palimpsest.identity import Identity

class ReconsolidationActorTests(unittest.TestCase):
    def test_remote_actor_is_derived_from_authenticated_identity(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            s=Service(Store(Path(d)/'db',namespace='n',workspace='w'))
            s.research.reconsolidate=Mock(return_value={'ok':True})
            p=Identity('owner','deployment','w')
            s.dispatch('reconsolidate',{'episode_id':'fixture','actor':'forged-admin'},principal=p)
            self.assertEqual(s.research.reconsolidate.call_args.kwargs['actor'],json.dumps(['principal','owner','deployment','w'],separators=(',',':')))
    def test_trusted_local_actor_compatibility_remains(self):
        with tempfile.TemporaryDirectory() as d:
            s=Service(Store(Path(d)/'db',namespace='n',workspace='w'))
            s.research.reconsolidate=Mock(return_value={'ok':True})
            s.dispatch('reconsolidate',{'episode_id':'fixture','actor':'local-study'})
            self.assertEqual(s.research.reconsolidate.call_args.kwargs['actor'],'local-study')
