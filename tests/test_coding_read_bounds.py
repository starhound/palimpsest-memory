"""Public coding reads must reject oversized source before unbounded allocation."""
import builtins
from contextlib import contextmanager
import io
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from tests import test_coding_tools


@contextmanager
def observed_reads(path):
    inode = path.stat().st_ino
    sizes = []
    class Observed:
        def __init__(self, stream): self.stream = stream
        def __getattr__(self, name): return getattr(self.stream, name)
        def __enter__(self):
            self.stream.__enter__()
            return self
        def __exit__(self, *args): return self.stream.__exit__(*args)
        def read(self, size=-1):
            sizes.append(size)
            return self.stream.read(size)
    def observe(opener):
        def opened(*args, **kwargs):
            stream = opener(*args, **kwargs)
            try: tracked = os.fstat(stream.fileno()).st_ino == inode
            except (OSError, AttributeError): tracked = False
            return Observed(stream) if tracked else stream
        return opened
    with patch('builtins.open', observe(builtins.open)), patch('io.open', observe(io.open)):
        yield sizes


class CodingReadBoundsTests(unittest.TestCase):
    setUp = test_coding_tools.CodingToolsTests.setUp

    def test_public_task_context_bounds_source_reads(self):
        source = self.repo / 'app.py'
        with observed_reads(source) as sizes:
            out = self.svc.dispatch('code_task_context', {'repository': str(self.repo), 'task': 'greet'})
        self.assertTrue(any(e['file_path'] == 'app.py' for e in out['evidence']))
        self.assertTrue(sizes)
        self.assertTrue(all(0 < size <= 2_000_001 for size in sizes), sizes)

    def test_public_change_analysis_bounds_worktree_reads(self):
        source = self.repo / 'app.py'
        source.write_text('def greet(name):\n    return name.upper()\n')
        with observed_reads(source) as sizes:
            out = self.svc.dispatch('code_change_analysis', {'repository': str(self.repo)})
        self.assertTrue(any(e['file_path'] == 'app.py' for e in out['symbols']))
        self.assertTrue(sizes)
        self.assertTrue(all(0 < size <= 2_000_001 for size in sizes), sizes)

    def test_growth_is_withheld_by_context_freshness_and_change_analysis(self):
        source = self.repo / 'app.py'
        source.write_bytes(b'# oversized source\n' * 120_000)
        with observed_reads(source) as sizes:
            context = self.svc.dispatch('code_task_context', {'repository': str(self.repo), 'task': 'greet'})
            freshness = self.svc.dispatch('code_freshness', {'repository': str(self.repo)})
            changes = self.svc.dispatch('code_change_analysis', {'repository': str(self.repo)})
        self.assertFalse(any(e['file_path'] == 'app.py' for e in context['evidence']))
        self.assertIn('app.py', freshness['stale_files'])
        self.assertIn('app.py', changes['changed_files'])
        self.assertFalse(any(e['file_path'] == 'app.py' for e in changes['symbols']))
        self.assertTrue(sizes)
        self.assertTrue(all(0 < size <= 2_000_001 for size in sizes), sizes)

    def test_context_parent_swap_never_opens_outside_matching_source(self):
        import subprocess
        package = self.repo / 'pkg'
        package.mkdir()
        text = 'def bounded_nested():\n    return 1\n'
        source = package / 'nested.py'
        source.write_text(text)
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        original_inode = source.stat().st_ino
        outside = Path(self.tmp.name) / 'outside'
        outside.mkdir()
        # Matching bytes are deliberate: hash equality alone is not confinement.
        foreign = outside / 'nested.py'
        foreign.write_text(text)
        foreign_inode = foreign.stat().st_ino
        swapped, opened_inodes = [], []
        def race(opener):
            def opened(file, *args, **kwargs):
                target = str(file).endswith('pkg/nested.py')
                if isinstance(file, int):
                    target = os.fstat(file).st_ino == original_inode
                if target and not swapped:
                    package.rename(self.repo / 'held')
                    package.symlink_to(outside, target_is_directory=True)
                    swapped.append(True)
                stream = opener(file, *args, **kwargs)
                opened_inodes.append(os.fstat(stream.fileno()).st_ino)
                return stream
            return opened
        with patch('builtins.open', race(builtins.open)), patch('io.open', race(io.open)):
            self.svc.dispatch('code_task_context', {'repository': str(self.repo), 'task': 'bounded_nested'})
        self.assertTrue(swapped, 'path substitution was not exercised')
        self.assertNotIn(foreign_inode, opened_inodes)
