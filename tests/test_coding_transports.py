import asyncio, json, os, tempfile, threading, unittest
from pathlib import Path
from urllib.request import Request,urlopen
from urllib.error import HTTPError
from tests import test_coding_tools

class CodingTransportTests(unittest.TestCase):
    def setUp(self):
        test_coding_tools.CodingToolsTests.setUp(self)
        with (self.repo/'app.py').open('a') as f:
            f.write('\ndef run_greet():\n    return greet("hello")\n')
        import subprocess
        subprocess.run(['git','-C',str(self.repo),'add','.'],check=True)
        subprocess.run(['git','-C',str(self.repo),'-c','user.name=Test','-c','user.email=test@example.org','commit','-qm','caller fixture'],check=True)
    def test_authenticated_http_contracts_and_scope_rejection(self):
        from adapters.global_http import serve
        srv=serve(Path(self.tmp.name)/'http.db','127.0.0.1',0,'fixture-credential')
        thread=threading.Thread(target=srv.serve_forever,daemon=True);thread.start()
        self.addCleanup(srv.server_close);self.addCleanup(srv.shutdown)
        url='http://127.0.0.1:%d/v1/dispatch'%srv.server_port
        def call(op,args,auth=True):
            headers={'Content-Type':'application/json'}
            if auth:headers['Authorization']='Bearer fixture-credential'
            with urlopen(Request(url,data=json.dumps({'operation':op,'args':args}).encode(),headers=headers)) as response:return json.loads(response.read())['result']
        with self.assertRaises(HTTPError) as error:call('code_task_context',{'repository':str(self.repo),'task':'greet'},False)
        self.assertEqual(error.exception.code,401);error.exception.close()
        with self.assertRaises(HTTPError) as error:call('code_project_overview',{'repository':str(self.repo)},False)
        self.assertEqual(error.exception.code,401);error.exception.close()
        call('code_index_repository',{'path':str(self.repo)})
        coverage=call('code_project_overview',{'repository':str(self.repo),'max_bytes':50000})
        self.assertTrue(coverage['graph']['coverage_by_language_edge_kind'])
        self.assertEqual(sum(row['total'] for row in coverage['graph']['coverage_by_language_edge_kind']),coverage['graph']['total'])
        self.assertFalse(coverage['graph']['coverage_truncated'])
        diagnostic=coverage['graph']['unresolved_diagnostics']
        self.assertGreater(diagnostic['diagnosed_count'],0)
        self.assertEqual(diagnostic['diagnosed_count'],coverage['graph']['unresolved'])
        self.assertTrue(any(x['citation'] for g in diagnostic['categories'] for x in g['samples']))
        self.assertFalse(diagnostic['full_resolution_claim'])
        symbol=call('code_symbol',{'name':'greet'})['results'][0]
        source=call('code_symbol',{'name':'app'})['results'][0]
        for op,args in [('code_project_overview',{'repository':str(self.repo),'max_bytes':1500}),('code_symbol_search',{'repository':str(self.repo),'language':'python','qualified_name_prefix':'greet'}),('code_incoming_calls',{'repository':str(self.repo),'symbol_id':symbol['id']}),('code_outgoing_dependencies',{'repository':str(self.repo),'symbol_id':source['id'],'kinds':['call']}),('code_task_context',{'repository':str(self.repo),'task':'greet','detail':'expanded','max_bytes':6000}),('code_freshness',{'repository':str(self.repo)}),('code_refresh',{'repository':str(self.repo)}),('code_change_analysis',{'repository':str(self.repo)})]:
            if op=='code_change_analysis':
                (self.repo/'app.py').write_text('def greet(name): return name.upper()\n')
            output=call(op,args)
            self.assertTrue(output)
            if op=='code_outgoing_dependencies':
                self.assertTrue(output['results'])
                self.assertTrue(any(x['target_symbol_id']==symbol['id'] and x['citation']['file_path']=='app.py' and x['citation']['line']==5 for x in output['results']))
            if op=='code_incoming_calls':
                self.assertTrue(output['results'])
                self.assertTrue(all(x['target_symbol_id']==symbol['id'] for x in output['results']))
                self.assertTrue(any(x['citation']['file_path']=='app.py' and x['citation']['line']==5 for x in output['results']))
                self.assertTrue(output['results'][0]['citation']['content_hash'])
            if op=='code_task_context':
                self.assertTrue(output['test_evidence'])
                self.assertTrue(all(x['support']=='resolved_indexed_edge' and x['edge_kind'] and not x['coverage_measured'] for x in output['test_evidence']))
            if op=='code_change_analysis':
                self.assertTrue(output['suggested_tests'])
                self.assertTrue(all(x['support'] and not x['coverage_measured'] for x in output['suggested_tests']))
            if op=='code_symbol_search':
                self.assertEqual([row['qualified_name'] for row in output['results']],['greet'])
            if op=='code_project_overview':
                self.assertTrue(output['modules'])
                self.assertEqual(output['indexed_counts']['files'],2)
                self.assertLessEqual(len(json.dumps(output).encode()),1500)
        first_page=call('code_symbol_search',{'repository':str(self.repo),'limit':1})
        self.assertTrue(first_page['has_more'])
        call('code_refresh',{'repository':str(self.repo)})
        with self.assertRaises(HTTPError) as error:
            call('code_symbol_search',{'repository':str(self.repo),'limit':1,'cursor':first_page['next_cursor']})
        self.assertEqual(error.exception.code,409);error.exception.close()
        with self.assertRaises(HTTPError) as error:call('code_task_context',{'repository':str(self.repo),'task':'greet','namespace':'other'})
        self.assertEqual(error.exception.code,403);error.exception.close()
        with self.assertRaises(HTTPError) as error:call('code_project_overview',{'repository':str(self.repo),'namespace':'other'})
        self.assertEqual(error.exception.code,403);error.exception.close()
    @unittest.skipUnless(__import__('importlib.util',fromlist=['util']).find_spec('mcp'),'optional MCP extra')
    def test_real_mcp_calls_all_coding_tools(self):
        import sys
        from mcp import ClientSession,StdioServerParameters
        from mcp.client.stdio import stdio_client
        async def run():
            # The SDK filters ambient variables; setup-python's shared builds
            # still require their loader path. Do not pass credentials wholesale.
            env={key: os.environ[key] for key in ('LD_LIBRARY_PATH',) if key in os.environ}
            server=StdioServerParameters(command=sys.executable,args=[str(Path(__file__).parents[1]/'adapters/palimpsest_mcp.py'),'--db',str(Path(self.tmp.name)/'mcp.db')],env=env)
            async with stdio_client(server) as (read,write):
                async with ClientSession(read,write) as session:
                    await session.initialize()
                    tools=await session.list_tools()
                    overview=next(t for t in tools.tools if t.name=='code_project_overview')
                    self.assertTrue(overview.annotations.readOnlyHint)
                    self.assertEqual(overview.inputSchema['properties']['limit']['maximum'],30)
                    invalid=await session.call_tool('code_project_overview',{'repository':str(self.repo),'limit':31})
                    self.assertTrue(invalid.isError)
                    indexed=await session.call_tool('code_index_repository',{'path':str(self.repo)})
                    self.assertFalse(indexed.isError)
                    coverage_result=await session.call_tool('code_project_overview',{'repository':str(self.repo),'max_bytes':50000})
                    self.assertFalse(coverage_result.isError)
                    coverage=json.loads(coverage_result.content[0].text)
                    self.assertTrue(coverage['graph']['coverage_by_language_edge_kind'])
                    self.assertEqual(sum(row['total'] for row in coverage['graph']['coverage_by_language_edge_kind']),coverage['graph']['total'])
                    self.assertFalse(coverage['graph']['coverage_truncated'])
                    diagnostic=coverage['graph']['unresolved_diagnostics']
                    self.assertGreater(diagnostic['diagnosed_count'],0)
                    self.assertEqual(diagnostic['diagnosed_count'],coverage['graph']['unresolved'])
                    self.assertTrue(any(x['citation'] for g in diagnostic['categories'] for x in g['samples']))
                    self.assertFalse(diagnostic['full_resolution_claim'])
                    symbol_search=next(t for t in tools.tools if t.name=='code_symbol_search')
                    self.assertTrue(symbol_search.annotations.readOnlyHint)
                    self.assertEqual(symbol_search.inputSchema['properties']['limit']['maximum'],100)
                    symbol_result=await session.call_tool('code_symbol',{'name':'greet'})
                    symbol=json.loads(symbol_result.content[0].text)['results'][0]
                    source_result=await session.call_tool('code_symbol',{'name':'app'})
                    source=json.loads(source_result.content[0].text)['results'][0]
                    outgoing=next(t for t in tools.tools if t.name=='code_outgoing_dependencies')
                    self.assertTrue(outgoing.annotations.readOnlyHint)
                    self.assertEqual(outgoing.inputSchema['properties']['kinds']['maxItems'],3)
                    incoming=next(t for t in tools.tools if t.name=='code_incoming_calls')
                    self.assertTrue(incoming.annotations.readOnlyHint)
                    self.assertEqual(incoming.inputSchema['properties']['depth']['maximum'],5)
                    for name,args in [('code_project_overview',{'repository':str(self.repo),'max_bytes':1500}),('code_symbol_search',{'repository':str(self.repo),'language':'python','qualified_name_prefix':'greet'}),('code_incoming_calls',{'repository':str(self.repo),'symbol_id':symbol['id']}),('code_outgoing_dependencies',{'repository':str(self.repo),'symbol_id':source['id'],'kinds':['call']}),('code_task_context',{'repository':str(self.repo),'task':'greet','detail':'expanded','max_bytes':6000}),('code_freshness',{'repository':str(self.repo)}),('code_refresh',{'repository':str(self.repo)}),('code_change_analysis',{'repository':str(self.repo)})]:
                        if name=='code_change_analysis':
                            (self.repo/'app.py').write_text('def greet(name): return name.upper()\n')
                        result=await session.call_tool(name,args)
                        self.assertFalse(result.isError,(name,result))
                        payload=json.loads(result.content[0].text)
                        if name=='code_outgoing_dependencies':
                            self.assertTrue(payload['results'])
                            self.assertTrue(any(x['target_symbol_id']==symbol['id'] and x['citation']['file_path']=='app.py' and x['citation']['line']==5 for x in payload['results']))
                        if name=='code_incoming_calls':
                            self.assertTrue(payload['results'])
                            self.assertTrue(all(x['target_symbol_id']==symbol['id'] for x in payload['results']))
                            self.assertTrue(any(x['citation']['file_path']=='app.py' and x['citation']['line']==5 for x in payload['results']))
                            self.assertTrue(payload['results'][0]['citation']['content_hash'])
                        if name=='code_task_context':
                            self.assertTrue(payload['test_evidence'])
                            self.assertTrue(all(x['support']=='resolved_indexed_edge' and x['edge_kind'] and not x['coverage_measured'] for x in payload['test_evidence']))
                        if name=='code_change_analysis':
                            self.assertTrue(payload['suggested_tests'])
                            self.assertTrue(all(x['support'] and not x['coverage_measured'] for x in payload['suggested_tests']))
                        if name=='code_symbol_search':
                            self.assertEqual([row['qualified_name'] for row in payload['results']],['greet'])
                        if name=='code_project_overview':
                            self.assertTrue(payload['modules'])
                            self.assertEqual(payload['indexed_counts']['files'],2)
                            self.assertLessEqual(len(json.dumps(payload).encode()),1500)
                        if name=='code_task_context':
                            self.assertTrue(payload['evidence']);self.assertEqual(payload['detail'],'expanded');self.assertLessEqual(len(json.dumps(payload).encode()),6000)
                    addition = self.repo / 'previewed_untracked.py'
                    addition.write_text('def previewed_untracked_symbol(): return 9\n')
                    preview_tool = next(t for t in tools.tools if t.name=='code_untracked_preview')
                    self.assertTrue(preview_tool.annotations.readOnlyHint)
                    preview_result = await session.call_tool('code_untracked_preview', {'repository':str(self.repo)})
                    self.assertFalse(preview_result.isError, preview_result)
                    preview = json.loads(preview_result.content[0].text)
                    self.assertIn({'path':'previewed_untracked.py','size':addition.stat().st_size}, preview['eligible_paths'])
                    selection = await session.call_tool('code_untracked_index', {
                        'repository':str(self.repo), 'untracked_paths':['previewed_untracked.py'],
                        'preview_token':preview['preview_token'],
                    })
                    self.assertFalse(selection.isError, selection)
                    selected = json.loads(selection.content[0].text)
                    self.assertEqual(selected['untracked_file_count'],1)
                    selected_symbol = await session.call_tool('code_symbol', {'name':'previewed_untracked_symbol'})
                    self.assertFalse(selected_symbol.isError, selected_symbol)
                    self.assertTrue(json.loads(selected_symbol.content[0].text)['results'])
        asyncio.run(asyncio.wait_for(run(), timeout=30))

    @unittest.skipUnless(__import__('importlib.util',fromlist=['util']).find_spec('mcp'),'optional MCP extra')
    def test_mcp_loader_environment_is_explicit_and_narrow(self):
        import os
        import mcp
        from unittest.mock import patch
        parameters = mcp.StdioServerParameters
        loader = os.environ.get('LD_LIBRARY_PATH', '')
        def checked_parameters(*args, **kwargs):
            self.assertEqual(kwargs.get('env'), {'LD_LIBRARY_PATH': loader})
            self.assertNotIn('PALIMPSEST_SYNTHETIC_SECRET', kwargs['env'])
            return parameters(*args, **kwargs)
        with patch.dict(os.environ, {'LD_LIBRARY_PATH': loader, 'PALIMPSEST_SYNTHETIC_SECRET': 'fixture-only'}):
            with patch.object(mcp, 'StdioServerParameters', side_effect=checked_parameters):
                self.test_real_mcp_calls_all_coding_tools()
