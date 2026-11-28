"""Real repository ingestion must bound all source reads before allocation."""
import builtins
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from palimpsest.code_index import CodeIndex
from palimpsest.service import Service
from palimpsest.store import Store


class IngestionReadBoundsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        (self.repo / 'app.py').write_text('def original():\n    return 1\n')
        (self.repo / 'settings.toml').write_text('factory = "app.original"\n')
        self.git('add', '.')
        self.git('-c', 'user.email=test@example.invalid', '-c', 'user.name=Test',
                 'commit', '-qm', 'fixture')
        self.store = Store(Path(self.tmp.name) / 'memory.sqlite3')
        self.index = CodeIndex(self.store)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.repo), *args],
                                       stderr=subprocess.DEVNULL, text=True).strip()

    def test_service_index_bounds_every_source_read(self):
        # Observe real file objects, including Path/io.open rereads. A length
        # check AFTER an unbounded read cannot satisfy this allocation contract.
        inodes = {os.stat(p).st_ino for p in self.repo.glob('*') if p.is_file()}
        reads = []

        class Observed:
            def __init__(self, stream):
                self.stream = stream
            def __getattr__(self, name):
                return getattr(self.stream, name)
            def __enter__(self):
                self.stream.__enter__()
                return self
            def __exit__(self, *args):
                return self.stream.__exit__(*args)
            def read(self, size=-1):
                reads.append(size)
                return self.stream.read(size)

        def observe(opener):
            def opened(*args, **kwargs):
                stream = opener(*args, **kwargs)
                try:
                    tracked = os.fstat(stream.fileno()).st_ino in inodes
                except (OSError, AttributeError):
                    tracked = False
                return Observed(stream) if tracked else stream
            return opened

        with patch('builtins.open', observe(builtins.open)), patch('io.open', observe(io.open)):
            result = Service(self.store).dispatch('code_index_repository', {'path': str(self.repo)})
        self.assertEqual(result['files_indexed'], 2)
        self.assertGreaterEqual(len(reads), 4, 'initial, configuration and postings reads must be exercised')
        self.assertTrue(all(0 < size <= 2_000_001 for size in reads), reads)
        self.assertTrue(self.index.symbol('original'))
        with self.store.read_connection() as db:
            self.assertTrue(db.execute("SELECT 1 FROM code_edges WHERE kind='configuration'").fetchone())
            self.assertTrue(db.execute('SELECT 1 FROM code_context_documents').fetchone())

    def test_source_open_cannot_follow_a_parent_swapped_after_validation(self):
        src = self.repo / 'src'
        src.mkdir()
        (self.repo / 'app.py').rename(src / 'app.py')
        self.git('add', '.')
        self.git('-c', 'user.email=test@example.invalid', '-c', 'user.name=Test',
                 'commit', '-qm', 'nested fixture')
        original_inode = (src / 'app.py').stat().st_ino
        outside = Path(self.tmp.name) / 'outside'
        outside.mkdir()
        (outside / 'app.py').write_text('def outside_payload():\n    return 999\n')
        held = self.repo / 'held'
        swapped = []

        def racing_open(opener):
            def opened(file, *args, **kwargs):
                target = str(file).endswith('src/app.py')
                if isinstance(file, int):
                    target = os.fstat(file).st_ino == original_inode
                if target and not swapped:
                    src.rename(held)
                    src.symlink_to(outside, target_is_directory=True)
                    swapped.append(True)
                return opener(file, *args, **kwargs)
            return opened

        with patch('builtins.open', racing_open(builtins.open)), patch('io.open', racing_open(io.open)):
            with self.assertRaisesRegex(ValueError, 'mixed source snapshot refused'):
                self.index.index_repository(str(self.repo))
        self.assertTrue(swapped, 'the concurrent path change was not exercised')
        self.assertEqual(self.index.symbol('outside_payload'), [], 'outside source crossed repository boundary')
        with self.store.read_connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM code_repositories').fetchone()[0], 0)

    def test_exact_cap_is_read_and_oversize_is_refused(self):
        source = self.repo / 'payload.txt'
        source.write_bytes(b'x' * 2_000_000)
        self.assertEqual(self.index._read_source(str(self.repo), 'payload.txt'), b'x' * 2_000_000)
        with source.open('ab') as stream:
            stream.write(b'x')
        self.assertIsNone(self.index._read_source(str(self.repo), 'payload.txt'))

    def test_static_symlinks_and_parent_traversal_are_refused(self):
        outside = Path(self.tmp.name) / 'outside.txt'
        outside.write_text('outside source')
        (self.repo / 'linked.txt').symlink_to(outside)
        (self.repo / 'directory').symlink_to(self.tmp.name, target_is_directory=True)
        for rel in ('linked.txt', 'directory/outside.txt', '../outside.txt', str(outside)):
            with self.subTest(path=rel):
                self.assertIsNone(self.index._read_source(str(self.repo), rel))

    def test_fifo_is_refused_without_waiting_for_a_writer(self):
        # A subprocess deadline makes a blocking open a real regression, not
        # a hung suite. There is deliberately no writer for this FIFO.
        fifo = self.repo / 'pipe'
        os.mkfifo(fifo)
        code = "from palimpsest.code_index import CodeIndex; assert CodeIndex._read_source(None, __import__('sys').argv[1], 'pipe') is None"
        run = subprocess.run([__import__('sys').executable, '-c', code, str(self.repo)],
                             capture_output=True, text=True, timeout=5)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_configuration_growth_before_reread_adds_no_edges(self):
        before = self.indexed_rows()
        resolve = self.index._resolve_edges
        def grow_then_resolve(db, rid, **kwargs):
            (self.repo / 'settings.toml').write_bytes(b'app.original ' * 200_000)
            return resolve(db, rid, **kwargs)
        with patch.object(self.index, '_resolve_edges', grow_then_resolve):
            with self.assertRaisesRegex(ValueError, 'mixed source snapshot refused'):
                self.index.index_repository(str(self.repo))
        self.assertEqual(self.indexed_rows(), before, 'content drift committed partial index rows')
        with self.store.read_connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM code_edges WHERE kind='configuration'").fetchone()[0], 0)

    def test_postings_growth_before_reread_adds_no_documents(self):
        from palimpsest import coding_search
        before = self.indexed_rows()
        refresh = coding_search.refresh_documents
        def grow_then_refresh(index, db, rid, **kwargs):
            (self.repo / 'app.py').write_bytes(b'# original ' * 200_000)
            return refresh(index, db, rid, **kwargs)
        with patch.object(coding_search, 'refresh_documents', grow_then_refresh):
            with self.assertRaisesRegex(ValueError, 'mixed source snapshot refused'):
                self.index.index_repository(str(self.repo))
        self.assertEqual(self.indexed_rows(), before, 'content drift committed partial index rows')
        with self.store.read_connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM code_context_documents').fetchone()[0], 0)

    def indexed_rows(self):
        with self.store.read_connection() as db:
            tables = [row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'code_%' ORDER BY name")]
            return {table: [tuple(row) for row in db.execute(
                'SELECT * FROM "' + table + '" ORDER BY rowid')] for table in tables}

    def test_descriptors_close_on_success_and_refusals(self):
        real_open = os.open
        for scenario in ('success', 'missing', 'stream_failure'):
            with self.subTest(scenario=scenario):
                descriptors = []
                def observed_open(*args, **kwargs):
                    descriptor = real_open(*args, **kwargs)
                    descriptors.append(descriptor)
                    return descriptor
                with patch('os.open', observed_open):
                    if scenario == 'stream_failure':
                        with patch('os.fdopen', side_effect=OSError('synthetic stream failure')):
                            result = self.index._read_source(str(self.repo), 'app.py')
                        self.assertIsNone(result)
                    else:
                        rel = 'missing/app.py' if scenario == 'missing' else 'app.py'
                        result = self.index._read_source(str(self.repo), rel)
                        self.assertEqual(result is not None, scenario == 'success')
                self.assertTrue(descriptors)
                for descriptor in descriptors:
                    with self.assertRaises(OSError):
                        os.fstat(descriptor)
