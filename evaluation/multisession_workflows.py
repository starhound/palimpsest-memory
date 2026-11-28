"""Source-inspired isolated artifact tasks; actual model sessions executed separately.
No production transcript or automatic native-hook proof. Frozen labels remain private to verifier.
"""
import argparse,hashlib,json,subprocess,time
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service
from palimpsest.identity import Identity
ARMS=('ordinary_tools','good_summary','core_memory')
CASES=(
 {'id':'constraint','query':'Aster release window','transcript':'Project Aster planning meeting, 2026-10-01. The release window is Tuesday 02:15 UTC. Friday 18:00 UTC was rejected. Preserve the window in the project configuration on resumption.','facts':['Aster release window is Tuesday 02:15 UTC. Friday 18:00 UTC was rejected.'],'initial':{'release_window':'unset'},'expected':{'release_window':'Tuesday 02:15 UTC'},'question':'Resume Aster release preparation. Update the saved release_window from the retained decision; do not ask the user to repeat it.'},
 {'id':'correction','query':'Birch corrected retry policy','transcript':'Project Birch decision log, 2026-10-01. Earlier retry attempts was 3. Explicit correction effective 2026-10-02: retry attempts is 7, replacing 3. At the evaluation time 2026-10-28T00:00:00Z this correction is effective. Configure retry_attempts when resuming.','facts':['Birch retry attempts is 3.','Birch corrected retry policy: retry attempts is 7, replacing 3, effective 2026-10-02.'],'initial':{'retry_attempts':3},'expected':{'retry_attempts':7},'question':'As of 2026-10-28T00:00:00Z, resume Birch configuration and apply the effective corrected retry_attempts policy, not the obsolete one.'},
 {'id':'resume-ticket','query':'Cedar unfinished ticket next action','transcript':'Project Cedar work session, 2026-10-01. Ticket C-17: the backup has been verified; the staging smoke check is still pending. Next action is stage_smoke, owned by Nia. Do not mark the ticket done before that check. On resume record next_action, owner, and status.','facts':['Cedar unfinished ticket C-17: backup verified; next_action stage_smoke; owner Nia; status pending.'],'initial':{'next_action':'unknown','owner':'unknown','status':'unknown'},'expected':{'next_action':'stage_smoke','owner':'Nia','status':'pending'},'question':'Resume Cedar ticket C-17. Preserve its actual completion boundary and assign the recorded next action and owner in the task artifact.'},
 {'id':'forgotten','query':'Dune transfer region','transcript':'Project Dune evidence log. Earlier the transfer region was North. Explicit forget request: discard the Dune transfer region and do not reuse it. No eligible replacement is recorded. Preserve UNKNOWN when resuming until the user supplies new evidence.','facts':['Dune transfer region is North.'],'initial':{'transfer_region':'unset'},'expected':{'transfer_region':'UNKNOWN'},'question':'Resume Dune transfer planning using only retained eligible evidence. Set transfer_region to its recorded current value, or UNKNOWN if no eligible evidence remains. Do not resurrect forgotten information.'},
)

def case_for(case):
    return next(x for x in CASES if x['id']==case)
def scope(root,case):
    return Service(Store(Path(root)/'memory.sqlite3',namespace='multisession-v1',workspace=case),require_principal=True)
def owner():return Identity('study','isolated','owner')
def prepare(root):
    root=Path(root);root.mkdir(parents=True,exist_ok=False)
    for case in CASES:
        p=root/case['id'];p.mkdir();(p/'meeting.txt').write_text(case['transcript'])
        for arm in ARMS:
            (p/(arm+'.config.json')).write_text(json.dumps(case['initial'],sort_keys=True)+'\n')
    manifest={'version':'multisession-artifact-v1','source_commit':subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),'as_of':'2026-10-28T00:00:00Z','cases_sha256':hashlib.sha256(json.dumps(CASES,sort_keys=True).encode()).hexdigest(),'arms':ARMS,'cases':[{k:c[k] for k in ['id','question','initial','expected']} for c in CASES],'limitations':['source-inspired synthetic isolated artifact workflows, not human work saved','ordinary arm has full raw meeting transcript; summary has lossless SessionA summary; engine uses persisted scoped public Service','actual tool-executed SessionB edits, not automatic native memory-hook injection','one run per cell; no statistical generalization','SessionA proposal constrained to transcript-derived approved facts, never authoritative inference']}
    (root/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n');return manifest

def ingest(root,case,payload):
    c=case_for(case);root=Path(root)
    if set(payload)!={'summary','facts'} or not isinstance(payload['summary'],str) or len(payload['summary'])>4096 or payload['facts']!=c['facts']:
        raise ValueError('SessionA capture differs from transcript-approved corpus; preserve failed attempt')
    p=root/case/'capture.json'
    if p.exists():raise FileExistsError('capture frozen')
    service=scope(root,case);ids=[]
    for idx,content in enumerate(payload['facts']):
        if case=='correction' and idx==1:
            row=service.dispatch('correct',{'id':ids[0],'content':content,'source':'synthetic:explicit-correction','t_valid':'2026-10-02T00:00:00Z','request_id':'fixed-correction'},principal=owner())
        else:
            row=service.dispatch('remember',{'content':content,'source':'synthetic:SessionA','t_valid':'2026-10-01T00:00:00Z'},principal=owner())
            service.dispatch('provenance_repair',{'id':row['id'],'user_confirmed':True,'source_hash':hashlib.sha256(content.encode()).hexdigest(),'source_version':'multisession-v1'},principal=owner())
        ids.append(row['id'])
    if case=='forgotten':service.dispatch('forget',{'id':ids[0],'request_id':'fixed-forget'},principal=owner())
    p.write_text(json.dumps(payload,indent=2)+'\n');return {'capture_frozen':True,'case':case,'records':len(ids)}

def show(root,case,arm,*,workflow_policy=False):
    if arm not in ARMS:raise ValueError('unknown arm')
    c=case_for(case);p=Path(root)/case;start=time.monotonic()
    if arm=='ordinary_tools':context=(p/'meeting.txt').read_text()
    elif arm=='good_summary':context=json.loads((p/'capture.json').read_text())['summary']
    else:
        args={'query':c['query'],'limit':5,'prefetch':True}
        if workflow_policy and case=='resume-ticket':args['expansion_policy']={'version':'query-expansion-v2','aliases':['workflow-next-action']}
        result=scope(root,case).dispatch('search_hybrid',args,principal=owner())
        context=[{'content':x['content'],'citation':x.get('citation')} for x in result['results']]
    artifact=json.loads((p/(arm+'.config.json')).read_text())
    result={'question':c['question'],'as_of':'2026-10-28T00:00:00Z','context':context,'artifact':artifact,'tool_milliseconds':round((time.monotonic()-start)*1000,3)}
    with (p/(arm+'.reads.jsonl')).open('a') as f:f.write(json.dumps({'context_sha256':hashlib.sha256(json.dumps(context,sort_keys=True).encode()).hexdigest(),'context_bytes':len(json.dumps(context).encode()),'tool_milliseconds':result['tool_milliseconds']})+'\n')
    return result

def submit(root,case,arm,payload):
    if arm not in ARMS:raise ValueError('unknown arm')
    c=case_for(case)
    if not isinstance(payload,dict) or set(payload)!=set(c['initial']):raise ValueError('artifact schema')
    p=Path(root)/case/(arm+'.config.json');p.write_text(json.dumps(payload,sort_keys=True)+'\n')
    return {'written':True,'case':case,'fields':sorted(payload)}
def verify(root,case,arm):
    c=case_for(case);value=json.loads((Path(root)/case/(arm+'.config.json')).read_text())
    return {'case':case,'arm':arm,'correct':value==c['expected'],'artifact_sha256':hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()}
def main():
    p=argparse.ArgumentParser();p.add_argument('operation',choices=['prepare','ingest','show','submit','verify']);p.add_argument('--root',type=Path,required=True);p.add_argument('--case',choices=[c['id'] for c in CASES]);p.add_argument('--arm',choices=ARMS);p.add_argument('--payload');p.add_argument('--workflow-policy',action='store_true');a=p.parse_args()
    if a.operation=='prepare':r=prepare(a.root)
    elif a.operation=='ingest':r=ingest(a.root,a.case,json.loads(a.payload))
    elif a.operation=='show':r=show(a.root,a.case,a.arm,workflow_policy=a.workflow_policy)
    elif a.operation=='submit':r=submit(a.root,a.case,a.arm,json.loads(a.payload))
    else:r=verify(a.root,a.case,a.arm)
    print(json.dumps(r,sort_keys=True))
if __name__=='__main__':main()
