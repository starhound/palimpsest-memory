"""Independent crash/restart proof for synthetic cognition request receipts.

The live OpenSearch snapshot/restore and fenced-write evidence is exercised by
``scripts/memory_restore_drill.py``; this module adds process-crash durability
and scope checks that its existing tests do not cover.
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from palimpsest.store import Store

_WRITER = """
import json, os, sys
from palimpsest.store import Store
store = Store(sys.argv[1], 'recovery', 'a', initialize=False)
for key in sys.argv[2:]:
    saved = store.remember('Synthetic recovery ' + key, 'user', request_id=key)
    print(json.dumps([key, saved['id']]), flush=True)
    if key == 'ack-016':
        os._exit(73)
"""


class CognitionRecoveryProofTests(unittest.TestCase):
    def test_acknowledged_ids_survive_child_crash_and_repeated_restart(self):
        with tempfile.TemporaryDirectory(prefix='cognition-recovery-') as root:
            db = Path(root) / 'synthetic.sqlite3'
            Store(db, 'recovery', 'a')
            foreign = Store(db, 'recovery', 'b', initialize=False)
            control = foreign.remember('Foreign control', 'user')['id']
            repo = Path(__file__).resolve().parents[1]

            def write(keys):
                result = subprocess.run(
                    [sys.executable, '-B', '-c', _WRITER, str(db), *keys],
                    cwd=repo, env=dict(os.environ, PYTHONPATH=str(repo)),
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(result.returncode, 73 if 'ack-016' in keys else 0, result.stderr)
                receipts = [json.loads(line) for line in result.stdout.splitlines()]
                self.assertEqual([key for key, _ in receipts], keys)
                return dict(receipts)

            acknowledged = {}
            with ThreadPoolExecutor(max_workers=4) as pool:
                for start in (0, 16, 32):
                    keys = [f'ack-{n:03d}' for n in range(start, start + 16)]
                    batches = [[keys[0]], keys[1:6], keys[6:11], keys[11:]]
                    for batch in pool.map(write, batches):
                        acknowledged.update(batch)
                    reopened = Store(db, 'recovery', 'a', initialize=False)
                    self.assertEqual(len(set(acknowledged.values())), start + 16)
                    for key, ident in acknowledged.items():
                        self.assertEqual(reopened.inspect(ident)['content'], 'Synthetic recovery ' + key)
                        with self.assertRaisesRegex(ValueError, 'memory not available'):
                            foreign.inspect(ident)
                    with self.assertRaisesRegex(ValueError, 'memory not available'):
                        reopened.inspect(control)
            replay = Store(db, 'recovery', 'a', initialize=False)
            for key, ident in acknowledged.items():
                self.assertEqual(replay.remember('Synthetic recovery ' + key, 'user', request_id=key)['id'], ident)
            with sqlite3.connect(db) as conn:
                self.assertEqual(dict(conn.execute('SELECT workspace, count(*) FROM memories GROUP BY workspace')),
                                 {'a': 48, 'b': 1})


if __name__ == '__main__':
    unittest.main()
