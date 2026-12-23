"""Paired bounded repository context evaluation, not LLM coding-success evaluation."""
import hashlib, io, json, os, re, subprocess, tarfile, tempfile, time, math, statistics, fnmatch
from pathlib import Path
from unittest.mock import patch
from palimpsest.store import Store
from palimpsest.domains.operations.service import Service
from palimpsest.domains.repositories.coding import CodingTools

def git(repo,*args):
    return subprocess.check_output(['git','-C',str(repo),*args],stderr=subprocess.DEVNULL).decode().strip()

def baseline(root,index,query,limit=10,max_bytes=12000):
    terms=set(re.findall(r'\w+',query.lower()));rows=[]
    for path in index._tracked(str(root)):
        full=root/path
        if full.is_symlink() or full.stat().st_size>2_000_000: continue
        text=index._safe_text(full.read_bytes())
        if text is None: continue
        lines=text.splitlines()
        for i,line in enumerate(lines):
            matches=terms & set(re.findall(r'\w+',line.lower()))
            if matches: rows.append({'file_path':path,'line_start':max(1,i-1),'line_end':min(len(lines),i+4),'snippet':'\n'.join(lines[max(0,i-2):i+4]),'score':len(matches)})
    rows.sort(key=lambda e:(-e['score'],e['file_path'],e['line_start']))
    chosen=[]
    for row in rows[:limit]:
        if len(json.dumps(chosen+[row]).encode())>max_bytes:break
        chosen.append(row)
    return chosen

def definition_found(index, root, evidence, required):
    if not required: return True
    with index._conn() as db:
        rows=db.execute("SELECT s.qualified_name,s.name,s.line,f.path FROM code_symbols s JOIN code_files f ON f.id=s.file_id WHERE s.kind<>'module' AND (s.name=? OR s.qualified_name=?)",(required,required)).fetchall()
    return any(e['file_path']==row['path'] and e['line_start']<=row['line']<=e.get('line_end',e['line_start']+3) for e in evidence for row in rows)

def run_evaluation(repository,corpus=None,corpus_path=None,repeats=3,revision=None):
    source=Path(repository).resolve(); commit=git(source,'rev-parse','--verify',(revision or 'HEAD')+'^{commit}')
    repeats=max(2,min(int(repeats),10))
    if corpus is None:
        corpus_path=Path(corpus_path or Path(__file__).resolve().parents[2] / 'data/coding_corpus.json')
        corpus=json.loads(corpus_path.read_text())
    digest=hashlib.sha256(json.dumps(corpus,sort_keys=True).encode()).hexdigest()
    rows=[]; stale_probe={'grounded_before':False,'exercised':False}; gates={'scope_leaks':0,'stale_snippets':0,'evidence_hash_mismatches':0,'budget_violations':0}
    with tempfile.TemporaryDirectory(prefix='palimpsest-coding-eval-') as td:
        root=Path(td)/'snapshot';root.mkdir()
        # Committed snapshot only: dirty checkout and production DB are never modified.
        archive=subprocess.check_output(['git','-C',str(source),'archive',commit])
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            members=[m for m in tar.getmembers() if m.isfile() or m.isdir()]
            for member in members:
                if Path(member.name).is_absolute() or '..' in Path(member.name).parts: raise ValueError('unsafe archive path')
            tar.extractall(root,members=members,filter='data')
        excluded=[]
        patterns=corpus.get('excluded_paths',[])
        for file in list(root.rglob('*')):
            if file.is_file() and any(fnmatch.fnmatch(file.relative_to(root).as_posix(),pat) for pat in patterns):
                excluded.append(file.relative_to(root).as_posix());file.unlink()
        subprocess.run(['git','init','-q',str(root)],check=True)
        subprocess.run(['git','-C',str(root),'add','.'],check=True)
        subprocess.run(['git','-C',str(root),'-c','core.hooksPath=/dev/null','-c','user.name=Evaluation','-c','user.email=eval@example.invalid','commit','-qm','snapshot'],check=True)
        svc=Service(Store(Path(td)/'evaluation.db',namespace='coding-evaluation',workspace='snapshot'))
        svc.dispatch('code_index_repository',{'path':str(root)})
        index=svc.code_index
        snapshot=hashlib.sha256(archive).hexdigest()
        evaluated_revision=git(root,'rev-parse','HEAD')
        with patch.dict(os.environ,{'PALIMPSEST_CODE_AUTO_REFRESH':'0'}):
            for case in corpus['cases']:
                for arm in ('repository_search','palimpsest'):
                    start=time.perf_counter()
                    if arm=='repository_search': evidence=baseline(root,index,case['query']);tests=[e['file_path'] for e in evidence if re.search(r'(^|/)(test[^/]*|tests?)(/|\.|$)',e['file_path'])];context=evidence
                    else:
                        context=svc.dispatch('code_task_context',{'repository':str(root),'task':case['query'],'max_bytes':12000})
                        evidence=context['evidence'];tests=context['likely_tests']
                        if evidence and not stale_probe['grounded_before']:
                            stale_probe={'grounded_before':True,'exercised':False,'file_path':evidence[0]['file_path'],'query':case['query']}
                        for e in evidence:
                            gates['scope_leaks']+=int(e['repository_path']!=str(root))
                            gates['evidence_hash_mismatches']+=int(hashlib.sha256((root/e['file_path']).read_bytes()).hexdigest()!=e['content_hash'])
                    first_latency=(time.perf_counter()-start)*1000
                    warm=[]
                    for _ in range(repeats):
                        tick=time.perf_counter()
                        if arm=='repository_search': baseline(root,index,case['query'])
                        else: svc.dispatch('code_task_context',{'repository':str(root),'task':case['query'],'max_bytes':12000})
                        warm.append((time.perf_counter()-tick)*1000)
                    paths={e['file_path'] for e in evidence}; expected=set(case['expected_paths'])
                    acceptable=expected|set(case.get('supporting_paths',[]))|set(case['expected_tests'])
                    size=len(json.dumps(context).encode());gates['budget_violations']+=int(size>12000)
                    rows.append({'case_id':case['id'],'arm':arm,'context_precision':len(paths&acceptable)/len(paths) if paths else (1.0 if not expected else 0.0),'path_recall':len(paths&expected)/len(expected) if expected else float(not paths),'test_recall':len(set(tests)&set(case['expected_tests']))/len(case['expected_tests']) if case['expected_tests'] else 1.0,'required_symbol_found':definition_found(index,root,evidence,case.get('required_symbol')),'abstained':not evidence,'first_call_ms':round(first_latency,3),'warm_samples_ms':[round(x,3) for x in warm],'context_bytes':size,'estimated_tokens':(size+3)//4,'latency_ms':round(first_latency,3),'paths':sorted(paths)})
            # Change a previously retrieved file and repeat the SAME query.
            # A brand-new unindexed symbol cannot establish stale suppression.
            if stale_probe['grounded_before']:
                code=stale_probe['file_path']
                (root/code).write_text('def stale_canary(): return 12345\n')
                out=svc.dispatch('code_task_context',{'repository':str(root),'task':stale_probe['query']})
                gates['stale_snippets']=sum(e['file_path']==code for e in out['evidence'])
                stale_probe['exercised']=True
    metrics={}
    for arm in ('repository_search','palimpsest'):
        selected=[r for r in rows if r['arm']==arm]
        metrics[arm]={k:round(sum(float(r[k]) for r in selected)/len(selected),4) for k in ('context_precision','path_recall','test_recall','required_symbol_found','context_bytes','estimated_tokens','latency_ms')}
        samples=sorted(x for row in selected for x in row['warm_samples_ms'])
        metrics[arm]['warm_median_ms']=round(statistics.median(samples),3)
        metrics[arm]['warm_p95_ms']=round(samples[max(0,math.ceil(len(samples)*.95)-1)],3)
    checks=corpus.get('quality_gates',{})
    quality={k:metrics['palimpsest'].get(k,0)>=v for k,v in checks.items()}
    unknown=[row for row in rows if row['arm']=='palimpsest' and not next(case for case in corpus['cases'] if case['id']==row['case_id'])['expected_paths']]
    quality['unknown_abstention']=all(row['abstained'] for row in unknown)
    return {'runner_version':'coding-eval-v2','stale_probe':stale_probe,'isolation':{'excluded_paths':sorted(excluded),'policy':'symmetric-snapshot-exclusion-v1'},'quality_checks':quality,'safety_passed':all(v==0 for v in gates.values()),'quality_passed':all(quality.values()),'source_commit':commit,'snapshot_sha256':snapshot,'evaluated_tree_revision':git(root,'rev-parse','HEAD') if root.exists() else evaluated_revision,'corpus_version':corpus['version'],'corpus_sha256':digest,'case_count':len(corpus['cases']),'metrics':metrics,'gates':gates,'rows':rows,'passed':all(v==0 for v in gates.values()) and all(quality.values()),'limitations':['Hand-labelled deterministic context selection, not actual model coding success.','No test execution or measured coverage.','Paired arms share committed snapshot, ten-result limit and 12000-byte budget.','Token count is byte/4 estimate, not client tokenizer accounting.']}
