from tests.test_hermes_authority_provider import HermesAuthorityTests


class SharedBrowseTests(HermesAuthorityTests):
    def test_legacy_authority_shares_one_complete_scan_across_targets(self):
        self.authority.seed('Original memory')
        self.authority.seed('User fact', source='hermes-builtin:user')
        for i in range(59):
            self.authority.seed(f'Other {i}', source='other')
        store = self.make_store()
        self.authority.calls.clear()
        store.load_from_disk()
        self.assertEqual(store.memory_entries, ['Original memory'])
        self.assertEqual(store.user_entries, ['User fact'])
        calls = [call for call in self.authority.calls if call[1] == 'memory_browse']
        self.assertEqual(len(calls), 3)
        self.authority.seed('Another memory')
        self.assertTrue(store.remove('memory', 'Another memory')['success'])

    def test_invalid_scope_rejects_whole_scan_and_mutations(self):
        self.authority.seed('Original memory')
        self.authority.seed('User fact', source='hermes-builtin:user')
        public = self.authority._public
        for indexed in (False, True):
            if indexed:
                self.enable_indexed()
            for field, value in [('workspace', 'other'), ('namespace', 'other'),
                                 ('namespace', None), ('status', 'forgotten')]:
                with self.subTest(indexed=indexed, field=field, value=value):
                    self.authority._public = lambda row: dict(public(row), **{field: value})
                    store = self.make_store()
                    store.load_from_disk()
                    self.assertEqual((store.memory_entries, store.user_entries), ([], []))
                    self.assertFalse(store.remove('memory', 'Original memory')['success'])
                    self.assertFalse(self.authority.write_calls())

    def enable_indexed(self):
        original = self.authority.dispatch

        def dispatch(role, tool, args, request_id):
            if tool == 'memory_health':
                return dict(original(role, tool, args, request_id), browse_sources=True)
            if tool != 'memory_browse' or 'sources' not in args:
                return original(role, tool, args, request_id)
            rows = self.authority.active()
            selected = [self.authority._public(row) for row in rows if row['source'] in args['sources']]
            start = args['offset']
            end = start + args['limit']
            return {'scope_count': len(rows), 'matched_count': len(selected),
                    'results': selected[start:end], 'next_offset': end if end < len(selected) else None}

        self.authority.dispatch = dispatch

    def test_indexed_reads_both_targets_in_one_call_and_guards_total_window(self):
        self.enable_indexed()
        self.authority.seed('Original memory')
        self.authority.seed('User fact', source='hermes-builtin:user')
        for i in range(1022):
            self.authority.seed(f'Other {i}', source='other')
        store = self.make_store()
        self.authority.calls.clear()
        store.load_from_disk()
        self.assertEqual(store.memory_entries, ['Original memory'])
        self.assertEqual(store.user_entries, ['User fact'])
        calls = [args for _, name, args in self.authority.calls if name == 'memory_browse']
        self.assertEqual(calls, [{'limit': 25, 'offset': 0,
                                  'sources': ['hermes-builtin:memory', 'hermes-builtin:user']}])
        self.assertFalse(store.add('memory', 'Not safe')['success'])
        self.assertFalse(self.authority.write_calls())
        self.assertTrue(store.remove('user', 'User fact')['success'])
        self.assertEqual([args['sources'] for _, name, args in self.authority.calls
                          if name == 'memory_browse'][-2:], [['hermes-builtin:memory'], ['hermes-builtin:user']])
