"""Real inventory >two transport batches; no invented graph response."""
import errno,gc,json,os,sys,tempfile,threading,time
from pathlib import Path
from unittest.mock import patch
from adapters.global_http import APIHandler,ThreadingHTTPServer
from adapters.local_ui import Backend,Viewer
from palimpsest.store import Store
from palimpsest.service import Service
from tests.retention_fixtures import remember_verified

class _RetryingTemporaryDirectory(tempfile.TemporaryDirectory):
 def cleanup(self):
  for attempt in range(10):
   try:super().cleanup();return
   except OSError as exc:
    if exc.errno==errno.ENOTEMPTY and attempt<9:time.sleep(0.1);continue
    raise

def main():
 with _RetryingTemporaryDirectory() as tmp,patch.dict(os.environ,{k:os.environ[k] for k in ('LD_LIBRARY_PATH',) if k in os.environ},clear=True):
  store=Store(Path(tmp)/'memory.db',namespace='fixture',workspace='fixture');service=Service(store,require_principal=True);service.security.provision('alice','browser','fixture','agent',token='synthetic-atlas')
  reviewed='--reviewed' in sys.argv
  sphere_issues='--sphere-issues' in sys.argv
  records=[]
  for i in range(253):
   args=('Atlas recorded item '+str(i),'fixture')
   category={'category':('fact','preference','decision','procedure','task')[i%5]} if reviewed else {}
   if sphere_issues and i==252:row=store.remember(*args,entities=[],**category)
   else:row=(remember_verified if i==252 or reviewed and i%4 else lambda s,*a,**kw:s.remember(*a,**kw))(store,*args,entities=['Recorded entity '+str(i%7)],**category)
   records.append(row)
  store.remember('Foreign private memory','fixture',visibility='private',owner_agent='other',owner_deployment='other')
  if '--partial-knowledge' in sys.argv:
   original_dispatch=service.dispatch
   def dispatch_with_partial_knowledge(operation,*args,**kwargs):
    result=original_dispatch(operation,*args,**kwargs)
    if operation=='source_graph':result={**result,'truncated':True}
    return result
   service.dispatch=dispatch_with_partial_knowledge
  os.environ['PALIMPSEST_ACTIVITY_STREAM']='1'
  engine=ThreadingHTTPServer(('127.0.0.1',0),type('AtlasAPI',(APIHandler,),{'service':service,'security':service.security}));viewer=Viewer(0,Backend('http://127.0.0.1:'+str(engine.server_port),'synthetic-atlas'),Path(tmp)/'code')
  from palimpsest.graph_activity import GraphActivitySubscriptions
  engine.graph_activity=GraphActivitySubscriptions(service)
  threads=[]
  try:
   for srv in (engine,viewer):t=threading.Thread(target=srv.serve_forever,daemon=True);t.start();threads.append(t)
   overrides=[{'memory_id':records[index]['id'],'status':status} for index,status in enumerate(('source_limit','empty','batch_limit','unavailable'))] if sphere_issues else []
   print(json.dumps({'origin':'http://127.0.0.1:'+str(viewer.server_port),'code':viewer.code,'representation_overrides':overrides}),flush=True)
   for line in sys.stdin:
    if line.strip()=='stop':break
    if line.strip()=='pulse':
     service.dispatch('search',{'query':'Atlas recorded item 252'},principal=service.security.authenticate('synthetic-atlas'));print(json.dumps({'pulsed':True}),flush=True)
    if line.strip()=='add':
     store.remember('New recorded atlas addition','fixture',entities=['Recorded entity 0']);print(json.dumps({'added':True}),flush=True)
    if line.strip().startswith('forget '):
     index=int(line.strip().split(' ',1)[1])
     if not 0<=index<len(records):raise ValueError('fixture memory index out of range')
     store.forget(records[index]['id'],principal=service.security.authenticate('synthetic-atlas'),request_id='fixture-forget-'+str(index))
     print(json.dumps({'forgotten':True,'index':index}),flush=True)
  finally:
   for srv in (viewer,engine):srv.shutdown();srv.server_close()
   for t in threads:t.join(3)
   # ThreadingHTTPServer request threads are daemons; wait for any in-flight
   # request before the temporary directory is removed.
   deadline=time.monotonic()+5
   for thread in threading.enumerate():
    if thread is threading.current_thread() or thread in threads:continue
    thread.join(max(0.0,deadline-time.monotonic()))
   del engine,viewer,service,store
   gc.collect()
if __name__=='__main__':main()
