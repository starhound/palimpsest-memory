"""Run with PYTHONPATH=. pinned-python ui/test-projects.py from repository root.

Creates only disposable Git/SQLite/HTTP/UI fixtures, consumes a disposable login
code, runs Playwright, revokes its browser session and closes both listeners.
Requires the installed UI build dependencies and local Playwright Chromium.
"""
import json, os, subprocess, sys, threading, tempfile
from pathlib import Path
from adapters.global_http import serve
from adapters.local_ui import Backend, Viewer
from tests import test_coding_tools
fixture=test_coding_tools.CodingToolsTests('test_context_bundle_is_scoped_grounded_and_bounded')
fixture.setUp()
try:
    (fixture.repo/'other.py').write_text('def greet(name): return name\n')
    subprocess.run(['git','-C',str(fixture.repo),'add','other.py'],check=True)
    engine=serve(Path(fixture.tmp.name)/'browser.db','127.0.0.1',0,'disposable-browser-token')
    engine_thread=threading.Thread(target=engine.serve_forever,daemon=True);engine_thread.start()
    try:
        backend=Backend('http://127.0.0.1:'+str(engine.server_port),'disposable-browser-token')
        backend._call('code_index_repository',{'path':str(fixture.repo)})
        with Viewer(0,backend,Path(fixture.tmp.name)/'browser-code',projects={'demo':str(fixture.repo)}) as viewer:
            ui_thread=threading.Thread(target=viewer.serve_forever,daemon=True);ui_thread.start()
            try:
                env=dict(os.environ,PALIMPSEST_TEST_UI_ORIGIN='http://127.0.0.1:'+str(viewer.server_port),PALIMPSEST_TEST_UI_CODE=viewer.code,PALIMPSEST_TEST_UI_CODE_FILE=str(Path(fixture.tmp.name)/'browser-code'),PALIMPSEST_TEST_REPOSITORY=str(fixture.repo))
                result=subprocess.run(['node','ui/test-projects.cjs'],env=env,timeout=90)
            finally:
                viewer.shutdown();ui_thread.join(3)
    finally:
        engine.shutdown();engine_thread.join(3);engine.server_close()
finally:
    fixture.doCleanups()
raise SystemExit(result.returncode)
