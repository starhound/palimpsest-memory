import json, tempfile, unittest, os
from pathlib import Path
from unittest.mock import patch
from palimpsest import installer

class CodingInstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.home=Path(self.tmp.name)
        # The managed launcher shim is user state; keep it out of the real home.
        environment=patch.dict(os.environ,{'XDG_STATE_HOME':str(self.home/'state'),
                                           'PALIMPSEST_MCP_LAUNCHER_STATE':''})
        environment.start();self.addCleanup(environment.stop)
    def test_all_clients_reversible_and_idempotent(self):
        for client,suffix in [('claude','json'),('codex','toml'),('opencode','json')]:
            path=self.home/(client+'.'+suffix)
            original='theme = "dark"\n' if suffix=='toml' else '{"theme":"dark","other":42}\n'
            path.write_text(original)
            installer.install(client,path=path,namespace='shared',workspace='project')
            first=path.read_text();installer.install(client,path=path,namespace='shared',workspace='project');self.assertEqual(first,path.read_text())
            self.assertIn('palimpsest',first);self.assertIn('shared',first)
            installer.uninstall(client,path=path)
            if suffix=='toml': self.assertEqual(path.read_text(),original)
            else: self.assertEqual(json.loads(path.read_text()),json.loads(original))
    def test_opencode_jsonc_comments_preserved(self):
        p=self.home/'opencode.jsonc';p.write_text('{ // theme\n "theme": "https://example.org",\n "mcp": { // servers\n "other": {"type":"local","command":["other"]},\n },\n}\n')
        installer.install('opencode',path=p)
        self.assertIn('// servers',p.read_text());self.assertIn('https://example.org',p.read_text())
        installer.uninstall('opencode',path=p)
        self.assertIn('// theme',p.read_text());self.assertIn('other',p.read_text())
    def test_claude_code_default_not_desktop(self):
        from unittest.mock import patch
        with patch.dict(os.environ,{'CLAUDE_CONFIG_DIR':str(self.home)}):
            self.assertEqual(installer.config_path('claude'),self.home/'.claude.json')
    def test_invalid_config_is_not_replaced(self):
        p=self.home/'bad.json';p.write_text('[42]')
        with self.assertRaises(ValueError): installer.install('claude',path=p)
        self.assertEqual(p.read_text(),'[42]')
    def test_uninstall_refuses_changed_managed_entry(self):
        p=self.home/'claude.json';installer.install('claude',path=p)
        data=json.loads(p.read_text());data['mcpServers']['palimpsest']['args']=['changed'];p.write_text(json.dumps(data))
        with self.assertRaises(ValueError): installer.uninstall('claude',path=p)

    @unittest.skipUnless(__import__("importlib.util",fromlist=["util"]).find_spec("mcp"),"optional MCP extra not installed")
    def test_doctor_real_mcp_transport(self):
        from palimpsest import client_setup_common as common
        state=self.home/'launcher'
        common.write_launcher(state=state)
        result=installer.probe_mcp(common.command(db=self.home/'probe.sqlite3',state=state),timeout=15)
        self.assertTrue(result['ok'],result)
        self.assertIn('code_task_context',result['tool_names'])
        self.assertTrue(result['health_ok'])
    def test_doctor_bad_command_and_timeout(self):
        import sys,time
        self.assertFalse(installer.probe_mcp(['/nonexistent/palimpsest'],timeout=1)['ok'])
        start=time.monotonic()
        self.assertFalse(installer.probe_mcp([sys.executable,'-c','import time;time.sleep(30)'],timeout=1)['ok'])
        self.assertLess(time.monotonic()-start,4)
