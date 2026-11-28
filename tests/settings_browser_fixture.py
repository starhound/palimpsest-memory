"""Synthetic real HTTP engine/viewer for the bounded browser acceptance test."""
import json
import os
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch
from adapters.global_http import APIHandler, ThreadingHTTPServer
from adapters.local_ui import Backend, Viewer
from palimpsest.embedding_provider import RemoteGPUEmbeddingProvider
from palimpsest.service import Service
from palimpsest.store import Store


def main():
    with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ,{},clear=True):
        store=Store(Path(temp)/'browser.sqlite3',namespace='fixture',workspace='fixture')
        service=Service(store,require_principal=True)
        service.research.vector_provider=RemoteGPUEmbeddingProvider('http://127.0.0.1:9','synthetic-model',api_key='synthetic-secret-never-rendered')
        for role in ('agent','admin'):
            service.security.provision(role,'browser','fixture',role,token='synthetic-'+role)
        handler=type('BrowserFixtureAPI',(APIHandler,),{'service':service,'security':service.security})
        engine=ThreadingHTTPServer(('127.0.0.1',0),handler)
        origin='http://127.0.0.1:'+str(engine.server_port)
        viewer=Viewer(0,Backend(origin,'synthetic-agent'),Path(temp)/'viewer-code',
            admin_backend=Backend(origin,'synthetic-admin'),admin_code_file=Path(temp)/'admin-code')
        threads=[]
        for server in (engine,viewer):
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();threads.append(thread)
        try:
            print(json.dumps({'origin':'http://127.0.0.1:'+str(viewer.server_port),'viewer_code':viewer.code,'admin_code':viewer.admin_code}),flush=True)
            input()
        finally:
            for server,thread in zip((viewer,engine),reversed(threads)):
                server.shutdown();server.server_close();thread.join(5)
                if thread.is_alive():raise RuntimeError('fixture thread did not exit')

if __name__=='__main__':main()
