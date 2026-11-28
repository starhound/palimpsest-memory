"""Snapshot-bound, repository-scoped symbol search pagination."""

import subprocess
import unittest
from datetime import datetime
from unittest.mock import patch

from tests import test_coding_tools
from palimpsest.code_index import SymbolCursorConflict, _decode_symbol_cursor, _encode_symbol_cursor
from palimpsest.service import Service
from palimpsest.store import Store


class CodeSymbolSearchTests(unittest.TestCase):
    setUp = test_coding_tools.CodingToolsTests.setUp

    def search(self, **args):
        return self.svc.dispatch('code_symbol_search', {'repository': str(self.repo), **args})

    def test_filters_and_stable_page_cursor_are_repository_scoped(self):
        first = self.search(limit=1)
        self.assertEqual(first, self.search(limit=1))
        self.assertTrue(first['has_more'])
        second = self.search(limit=1, cursor=first['next_cursor'])
        self.assertNotEqual(first['results'][0]['symbol_id'], second['results'][0]['symbol_id'])
        self.assertEqual(first['snapshot'], second['snapshot'])
        with self.assertRaises(SymbolCursorConflict) as error:
            self.search(limit=2, cursor=first['next_cursor'])
        self.assertEqual(getattr(error.exception, 'code', None), 'cursor_invalid')

    def test_cursor_refuses_changed_snapshot_and_changed_filters(self):
        first = self.search(limit=1, language='python')
        (self.repo / 'app.py').write_text('def changed(): return 2\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Test', '-c',
                        'user.email=test@example.org', 'commit', '-qm', 'changed snapshot'], check=True)
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        with self.assertRaises(SymbolCursorConflict) as error:
            self.search(limit=1, language='python', cursor=first['next_cursor'])
        self.assertEqual(getattr(error.exception, 'code', None), 'cursor_invalid')

    def test_cursor_refuses_same_head_refresh_even_if_timestamp_collides(self):
        first = self.search(limit=1)
        with self.svc.code_index._conn(write=False) as db:
            before = db.execute('SELECT revision,last_indexed FROM code_repositories WHERE path=?',
                                 (str(self.repo.resolve()),)).fetchone()
        (self.repo / 'app.py').write_text('def same_head_refresh(): return 7\n')
        frozen_clock = datetime.fromisoformat(before['last_indexed'].replace('Z', '+00:00'))
        # Hold the writer clock at the previous timestamp to exercise the
        # collision path through a real refresh rather than mutating metadata.
        with patch('palimpsest.code_index._utc_now', return_value=frozen_clock):
            self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        with self.svc.code_index._conn(write=False) as db:
            after = db.execute('SELECT revision,last_indexed FROM code_repositories WHERE path=?',
                                (str(self.repo.resolve()),)).fetchone()
        self.assertEqual(after['revision'], before['revision'])
        self.assertGreater(after['last_indexed'], before['last_indexed'])
        with self.assertRaises(SymbolCursorConflict) as error:
            self.search(limit=1, cursor=first['next_cursor'])
        self.assertEqual(getattr(error.exception, 'code', None), 'cursor_invalid')

    def test_malformed_cursor_position_is_refused_as_conflict_not_sqlite_error(self):
        first = self.search(limit=1)
        for position in (1, 3):
            malformed = _decode_symbol_cursor(first['next_cursor'])
            malformed['last'][position] = 2**63
            with self.subTest(position=position), self.assertRaises(SymbolCursorConflict) as error:
                self.search(limit=1, cursor=_encode_symbol_cursor(malformed))
            self.assertEqual(getattr(error.exception, 'status', None), 409)

    def test_duplicate_names_unicode_and_literal_prefix_do_not_leak_repositories(self):
        (self.repo / 'unicode.py').write_text('def café(): return 1\nclass CaféService: pass\n')
        (self.repo / 'other.py').write_text('def duplicate(): return 1\n')
        (self.repo / 'other_copy.py').write_text('def duplicate(): return 2\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Test', '-c',
                        'user.email=test@example.org', 'commit', '-qm', 'duplicates'], check=True)
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        prefix = self.search(qualified_name_prefix='Café', kind='class', language='python')
        self.assertEqual([row['qualified_name'] for row in prefix['results']], ['CaféService'])
        other = self.repo.parent / 'other-repo'
        other.mkdir()
        subprocess.run(['git', 'init', '-q', str(other)], check=True)
        (other / 'other.py').write_text('def duplicate(): return 99\n')
        subprocess.run(['git', '-C', str(other), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(other), '-c', 'user.name=Test', '-c',
                        'user.email=test@example.org', 'commit', '-qm', 'other repo'], check=True)
        self.svc.dispatch('code_index_repository', {'path': str(other)})
        selected = self.search(qualified_name_prefix='duplicate', limit=1)
        self.assertEqual(len(selected['results']), 1)
        self.assertTrue(selected['has_more'])
        self.assertTrue(all(row['repository'] == str(self.repo.resolve()) for row in selected['results']))
        with self.assertRaises(SymbolCursorConflict) as error:
            self.svc.dispatch('code_symbol_search', {'repository': str(other), 'cursor': selected['next_cursor']})
        self.assertEqual(getattr(error.exception, 'code', None), 'cursor_invalid')
        duplicate_page = self.search(qualified_name_prefix='duplicate', limit=1, cursor=selected['next_cursor'])
        self.assertEqual(len(duplicate_page['results']), 1)
        self.assertEqual(duplicate_page['results'][0]['name'], 'duplicate')

    def test_repository_must_be_indexed_in_the_current_workspace_scope(self):
        foreign = Service(Store(self.svc.store._path, namespace='foreign', workspace='other'))
        with self.assertRaisesRegex(ValueError, 'explicitly indexed in this service scope'):
            foreign.dispatch('code_symbol_search', {'repository': str(self.repo)})


if __name__ == '__main__':
    unittest.main()
