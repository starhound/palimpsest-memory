"""Additional25 snapshot verification/comparison; synthetic offline only."""
import copy,json,tempfile,unittest,subprocess,sys
from pathlib import Path
from palimpsest import corpus_snapshot as snapshot

class SnapshotAdditionalTests(unittest.TestCase):
    def setUp(self):
        self.corpus=snapshot.load_corpus(Path(__file__).resolve().parent.parent/'evaluation/synthetic_snapshot_v1.json')
    def build(self,corpus=None,**kwargs):
        return snapshot.build_snapshot(self.corpus if corpus is None else corpus,commit=kwargs.get('commit','a'*40),working_tree_dirty=kwargs.get('dirty',False))
    def seal(self,report):
        report['snapshot_sha256']=snapshot.sha256(snapshot.canonical_bytes({k:v for k,v in report.items() if k!='snapshot_sha256'}))
        return report
    def test_verifier_requires_valid_self_hash_and_versions(self):
        report=self.build()
        self.assertTrue(snapshot.verify_snapshot(report)['valid'])
        for field,value in [('snapshot_sha256','0'*64),('runner_version','unknown'),('schema_version',True),('safety_policy_version','unknown'),('working_tree_dirty',1),('commit','secret-path')]:
            bad=copy.deepcopy(report);bad[field]=value
            if field!='snapshot_sha256':self.seal(bad)
            with self.subTest(field=field),self.assertRaises(ValueError):snapshot.verify_snapshot(bad)
        self.assertNotIn('text',str(snapshot.verify_snapshot(report)))

    def test_derived_corpus_hash_and_counts_are_recomputed(self):
        good=self.build()
        for mutate in (lambda r:r['counts'].update(included=99),lambda r:r.update(corpus_sha256='f'*64),lambda r:r['corpus']['records'][0].update(text='changed fictional corpus')):
            bad=copy.deepcopy(good);mutate(bad);self.seal(bad)
            with self.assertRaises(ValueError):snapshot.verify_snapshot(bad)
        bad=copy.deepcopy(good);bad['corpus']['records'].append(copy.deepcopy(bad['corpus']['records'][0]));bad['counts']['included']+=1
        bad['corpus_sha256']=snapshot.sha256(snapshot.canonical_bytes(bad['corpus']));self.seal(bad)
        with self.assertRaises(ValueError):snapshot.verify_snapshot(bad)

    def test_reader_is_bounded_and_refuses_symlinks_invalid_json(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'snapshot.json';report=self.build()
            path.write_bytes(snapshot.canonical_bytes(report));before=path.read_bytes()
            self.assertEqual(snapshot.read_snapshot(path),report);self.assertEqual(before,path.read_bytes())
            alias=Path(root)/'alias.json';alias.symlink_to(path)
            with self.assertRaises(ValueError):snapshot.read_snapshot(alias)
            for data in (b'x'*(2*snapshot.MAX_CORPUS_BYTES+1),b'{}',b'{"canary":1,"canary":2}',b'{"secret":NaN}',b'\xff'):
                path.write_bytes(data)
                with self.assertRaises(ValueError) as caught:snapshot.read_snapshot(path)
                self.assertNotIn('canary',str(caught.exception))

    def test_pure_input_obeys_same_encoded_size_limit_as_file(self):
        corpus=copy.deepcopy(self.corpus)
        corpus['records']=[{'id':'record-'+str(i),'kind':'memory','text':'x'*15000} for i in range(80)]
        corpus['exclusions']=[]
        with self.assertRaises(ValueError):self.build(corpus)

    def test_record_and_exclusion_counts_are_bounded(self):
        corpus=copy.deepcopy(self.corpus)
        corpus['records']=[{'id':'r'+str(i),'kind':'memory','text':'fictional'} for i in range(1001)]
        corpus['exclusions']=[]
        with self.assertRaises(ValueError):self.build(corpus)
        corpus=copy.deepcopy(self.corpus);corpus['exclusions']=[{'id':'r'+str(i),'reason':'held-out'} for i in range(1001)]
        with self.assertRaises(ValueError):self.build(corpus)

    def test_comparison_distinguishes_provenance_and_corpus_drift(self):
        left=self.build();right=self.build(commit='b'*40)
        report=snapshot.compare_snapshots(left,right)
        self.assertTrue(report['same_corpus']);self.assertFalse(report['same_snapshot'])
        self.assertEqual(report['provenance_changes'],['commit'])
        changed=copy.deepcopy(self.corpus);changed['policy_versions']['retrieval']='v-next'
        report=snapshot.compare_snapshots(left,self.build(changed))
        self.assertFalse(report['same_corpus']);self.assertEqual(report['version_changes'],['policy_versions'])
        self.assertNotIn(self.corpus['records'][0]['text'],str(report))

    def test_record_diff_is_bounded_and_contains_no_text(self):
        left=self.build();corpus=copy.deepcopy(self.corpus)
        oldid=corpus['records'][0]['id'];corpus['records'][0]['text']='A revised fictional observation.'
        corpus['records'].append({'id':'new-fictional-id','kind':'memory','text':'Added fictional detail.'})
        right=self.build(corpus)
        result=snapshot.compare_snapshots(left,right,max_changes=1)
        self.assertEqual(result['record_counts'],{'added':1,'removed':0,'changed':1})
        self.assertEqual(sum(len(v) for v in result['record_ids'].values()),1)
        self.assertTrue(result['record_ids_truncated'])
        result=snapshot.compare_snapshots(left,right)
        self.assertEqual(result['record_ids']['changed'],[oldid])
        self.assertNotIn('fictional observation',str(result))
        with self.assertRaises(ValueError):snapshot.compare_snapshots(left,right,max_changes=True)

    def test_exclusion_drift_separate_from_effective_records(self):
        left=self.build();corpus=copy.deepcopy(self.corpus)
        corpus['exclusions'][0]['reason']='out-of-scope'
        right=self.build(corpus);report=snapshot.compare_snapshots(left,right)
        self.assertTrue(report['exclusions_changed'])
        self.assertTrue(report['same_effective_records'])
        self.assertEqual(report['exclusion_counts'],{'added':0,'removed':0,'changed':1})
        corpus['exclusions']=[]
        report=snapshot.compare_snapshots(left,self.build(corpus))
        self.assertFalse(report['same_effective_records'])
        self.assertEqual(report['exclusion_counts']['removed'],1)

    def test_verify_cli_is_read_only_and_sanitized(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'report.json';path.write_bytes(snapshot.canonical_bytes(self.build()))
            before=path.read_bytes()
            run=subprocess.run([sys.executable,'-m','palimpsest.corpus_snapshot','verify',str(path)],capture_output=True,text=True)
            self.assertEqual(run.returncode,0,run.stderr)
            result=json.loads(run.stdout);self.assertTrue(result['valid']);self.assertFalse(result['authenticated'])
            self.assertEqual(before,path.read_bytes())
            missing=subprocess.run([sys.executable,'-m','palimpsest.corpus_snapshot','verify','secret-canary-path'],capture_output=True,text=True)
            self.assertEqual(missing.returncode,2);self.assertNotIn('secret-canary',missing.stdout+missing.stderr)

    def test_compare_cli_reports_drift_and_never_writes(self):
        with tempfile.TemporaryDirectory() as root:
            left,right=Path(root)/'a.json',Path(root)/'b.json'
            left.write_bytes(snapshot.canonical_bytes(self.build()));right.write_bytes(snapshot.canonical_bytes(self.build(commit='b'*40)))
            before=(left.read_bytes(),right.read_bytes())
            run=subprocess.run([sys.executable,'-m','palimpsest.corpus_snapshot','compare',str(left),str(right),'--max-changes','1'],capture_output=True,text=True)
            self.assertEqual(run.returncode,1,run.stderr)
            self.assertEqual(json.loads(run.stdout)['provenance_changes'],['commit'])
            self.assertNotIn(str(left),run.stdout+run.stderr)
            self.assertEqual(before,(left.read_bytes(),right.read_bytes()))
            right.write_bytes(left.read_bytes())
            run=subprocess.run([sys.executable,'-m','palimpsest.corpus_snapshot','compare',str(left),str(right)],capture_output=True,text=True)
            self.assertEqual(run.returncode,0,run.stderr)
            self.assertTrue(json.loads(run.stdout)['same_snapshot'])
