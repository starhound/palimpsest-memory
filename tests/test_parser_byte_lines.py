"""Grammar traversal must handle JSX without native Point wrapper crashes."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest

class ParserByteLineTests(unittest.TestCase):
    def setUp(self):
        if importlib.util.find_spec('tree_sitter_javascript') is None:self.skipTest('JavaScript grammar unavailable')
    def test_actual_dashboard_jsx_extracts_in_subprocess(self):
        root=Path(__file__).resolve().parents[1]
        code="from pathlib import Path;from palimpsest.parsers import extract_tree;import json,sys;p=Path(sys.argv[1]);s,e=extract_tree(p.read_text(),p,'javascript');print(json.dumps({'names':[x['name'] for x in s],'edges':len(e)}))"
        total_edges=0
        for path,component in (('ui/src/App.jsx','App'),('ui/src/MemoryLibrary.jsx','MemoryLibrary')):
            with self.subTest(path=path):
                p=subprocess.run([sys.executable,'-X','faulthandler','-c',code,path],cwd=root,capture_output=True,text=True,timeout=30)
                self.assertEqual(p.returncode,0,p.stderr)
                d=json.loads(p.stdout)
                self.assertIn(component,d['names'])
                total_edges+=d['edges']
        self.assertGreater(total_edges,100)
    def test_byte_offsets_preserve_multibyte_crlf_line_coordinates(self):
        from palimpsest.parsers import extract_tree
        text='// café 😀\r\nfunction sample() {\r\n  other();\r\n}\r\n'
        symbols,edges=extract_tree(text,'fixture.js','javascript')
        row=next(x for x in symbols if x['name']=='sample')
        self.assertEqual((row['line'],row['end_line']),(2,4))
        self.assertEqual(next(x['line'] for x in edges if x['target_name']=='other'),3)
