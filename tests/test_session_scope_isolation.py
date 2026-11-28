"""Session scope isolation at the Store root.

``sessions.id`` is a global primary key shared by every namespace/workspace in
one database, and ``session_pins`` / ``working_memory`` carry only the session
id.  Before the fix a Store in another scope could, by naming an id it did not
own: reopen the session (``session_open`` UPSERT reset status/closed_at), read
the row back (``session_close``), delete its pins (``session_unpin``), expire
its working memory (``working_memory_add`` trimming and ``working_memory_clear``
were unscoped) and inherit its pins after a delete.  Every case below failed on
the parent commit; the policy they pin down is:

* mutations on a session owned by another scope refuse with PermissionError
  before any write, and the owner's rows are byte-for-byte unchanged;
* reads are scoped SQL and return nothing foreign;
* only ``session_open`` (and the open inside put/pin) creates a sessions row;
  the legacy direct ``working_memory_*`` calls keep working on this scope's own
  memories when no sessions row exists.

The Service and the authenticated HTTP surface mirror the same answers.
"""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store

SESSION = 'shared-id'
OWNER_PIN = 'Target region is east-new'
OWNER_TURNS = ('Resume Atlas certificate rotation at 15%', 'Release notes stay in YAML')


def snapshot(store, session_id):
    """Every row that belongs to the session, as raw tuples, plus the memory rows they point at."""
    with store._connection() as db:
        session = db.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone()
        pins = [tuple(r) for r in db.execute('SELECT session_id, content FROM session_pins WHERE session_id=? ORDER BY content', (session_id,))]
        links = [tuple(r) for r in db.execute('SELECT session_id, seq, memory_id FROM working_memory WHERE session_id=? ORDER BY seq', (session_id,))]
        memories = [tuple(r) for r in db.execute(
            'SELECT m.id, m.namespace, m.workspace, m.status, m.content FROM memories m JOIN working_memory w ON w.memory_id=m.id '
            'WHERE w.session_id=? ORDER BY w.seq', (session_id,))]
    return (tuple(session) if session else None), pins, links, memories


class SessionScopeIsolationTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.path = Path(self.td.name) / 'sessions.sqlite3'
        self.owner = Store(self.path, namespace='ns', workspace='alpha')
        self.other_workspace = Store(self.path, namespace='ns', workspace='beta')
        self.other_namespace = Store(self.path, namespace='ns2', workspace='alpha')
        for index, turn in enumerate(OWNER_TURNS, 1):
            self.owner.session_put(SESSION, turn, source=f'turn-{index}')
        self.owner.session_pin(SESSION, OWNER_PIN)
        self.owner.session_close(SESSION)
        self.before = snapshot(self.owner, SESSION)
        self.assertEqual(self.before[0][3], 'closed')
        self.assertIsNotNone(self.before[0][5], 'closed_at is set by the owner')
        self.assertEqual(len(self.before[1]), 1)
        self.assertEqual(len(self.before[3]), 3)

    def tearDown(self):
        self.td.cleanup()

    def assertOwnerUnchanged(self):
        self.assertEqual(snapshot(self.owner, SESSION), self.before)
        self.assertEqual([r['content'] for r in self.owner.session_get(SESSION)], [*OWNER_TURNS, OWNER_PIN])
        self.assertEqual(self.owner.session_list(session_id=SESSION)[0]['status'], 'closed')

    # -- mutations on a foreign-owned id refuse without writing -------------

    def test_foreign_mutations_refuse_before_any_write(self):
        for foreign in (self.other_workspace, self.other_namespace):
            calls = [
                ('session_open', (SESSION,)),
                ('session_put', (SESSION, 'intruder turn')),
                ('session_pin', (SESSION, 'intruder pin')),
                ('session_unpin', (SESSION, OWNER_PIN)),
                ('session_close', (SESSION,)),
                ('session_expire', (SESSION,)),
                ('session_promote', (SESSION,)),
                ('session_clear', (SESSION,)),
                ('session_delete', (SESSION,)),
                ('working_memory_add', (SESSION, 'intruder working memory')),
                ('working_memory_clear', (SESSION,)),
            ]
            for name, args in calls:
                with self.subTest(scope=(foreign.namespace, foreign.workspace), operation=name):
                    with self.assertRaises(PermissionError):
                        getattr(foreign, name)(*args)
                    self.assertOwnerUnchanged()
            # No row of any kind was created for the intruder either.
            self.assertEqual(foreign.session_list(session_id=SESSION), [])
            self.assertEqual([r for r in foreign.list_facts()], [])

    def test_foreign_reads_are_empty_and_disclose_nothing(self):
        for foreign in (self.other_workspace, self.other_namespace):
            with self.subTest(scope=(foreign.namespace, foreign.workspace)):
                self.assertEqual(foreign.session_list(session_id=SESSION), [])
                self.assertEqual(foreign.session_get(SESSION), [])
                self.assertEqual(foreign.working_memory_get(SESSION), [])
                listed = foreign.session_list()
                self.assertFalse(any(row['id'] == SESSION for row in listed))
        self.assertOwnerUnchanged()

    def test_owner_round_trip_still_works_after_a_refused_intrusion(self):
        with self.assertRaises(PermissionError):
            self.other_workspace.session_open(SESSION)
        reopened = self.owner.session_open(SESSION)
        self.assertEqual((reopened['status'], reopened['closed_at'], reopened['workspace']), ('open', None, 'alpha'))
        self.owner.session_put(SESSION, 'after reopen')
        self.assertEqual(self.owner.session_get(SESSION)[-1]['content'], 'after reopen')
        self.assertEqual(self.owner.session_unpin(SESSION, OWNER_PIN)['pinned'], False)
        self.assertEqual(snapshot(self.owner, SESSION)[1], [])
        expired = self.owner.session_expire(SESSION)
        self.assertEqual(expired['status'], 'expired')
        self.assertEqual(self.owner.session_list(session_id=SESSION)[0]['status'], 'expired')
        promoted = self.owner.session_promote(SESSION, content='after reopen')
        self.assertEqual([p['content'] for p in promoted['promoted']], ['after reopen'])
        deleted = self.owner.session_delete(SESSION)
        self.assertEqual(deleted['deleted'], True)
        self.assertEqual(snapshot(self.owner, SESSION)[:3], (None, [], []))

    # -- unknown ids: nothing is created except by open ----------------------

    def test_unknown_session_operations_create_nothing_except_open(self):
        store = self.other_workspace
        with self.assertRaises(ValueError):
            store.session_close('never-opened')
        with self.assertRaises(ValueError):
            store.session_expire('never-opened')
        self.assertEqual(store.session_unpin('never-opened', 'x')['pinned'], False)
        self.assertEqual(store.session_promote('never-opened')['promoted'], [])
        self.assertEqual(store.session_clear('never-opened')['cleared'], 0)
        self.assertEqual(store.session_delete('never-opened')['deleted'], True)
        self.assertEqual(store.session_get('never-opened'), [])
        self.assertEqual(snapshot(store, 'never-opened'), (None, [], [], []))
        opened = store.session_open('never-opened')
        self.assertEqual((opened['namespace'], opened['workspace'], opened['status']), ('ns', 'beta', 'open'))
        self.assertOwnerUnchanged()

    # -- atomicity: check and mutation on one connection ----------------------

    def test_late_failure_rolls_back_pin_and_working_memory_together(self):
        store = self.other_workspace
        store.session_open('own-1')
        clean = snapshot(store, 'own-1')
        with patch.object(store, 'working_memory_add', side_effect=RuntimeError('disk full')):
            with self.assertRaises(RuntimeError):
                store.session_pin('own-1', 'half written pin')
            with self.assertRaises(RuntimeError):
                store.session_put('own-1', 'half written turn')
        self.assertEqual(snapshot(store, 'own-1'), clean, 'a failed pin/put must leave neither a pin row nor a session change')
        # And a put that fails inside the Store itself (invalid content) leaves no pin behind.
        with self.assertRaises(ValueError):
            store.session_pin('own-1', '   ')
        self.assertEqual(snapshot(store, 'own-1'), clean)

    def test_working_memory_trimming_and_clear_only_touch_own_memories(self):
        # The owner's closed session keeps three items; an intruder must not be
        # able to expire them through its own trimming or clear path even when
        # it somehow shares the id (legacy orphan rows below) - and a foreign
        # session that does exist refuses outright.
        store = self.other_workspace
        with self.assertRaises(PermissionError):
            store.working_memory_add(SESSION, 'x', limit=1)
        self.assertOwnerUnchanged()
        # Own session trimming still works and is bounded.
        store.session_open('own-2')
        for i in range(4):
            store.working_memory_add('own-2', f'turn {i}', limit=2)
        self.assertEqual([r['content'] for r in store.working_memory_get('own-2')], ['turn 2', 'turn 3'])
        self.assertOwnerUnchanged()

    def test_delete_removes_pins_so_a_later_owner_of_the_id_inherits_nothing(self):
        self.owner.session_delete(SESSION)
        self.assertEqual(snapshot(self.owner, SESSION)[:3], (None, [], []))
        self.other_workspace.session_open(SESSION)
        with self.other_workspace._connection() as db:
            pins = db.execute('SELECT content FROM session_pins WHERE session_id=?', (SESSION,)).fetchall()
        self.assertEqual(pins, [])
        self.assertEqual(self.other_workspace.session_get(SESSION), [])
        self.assertEqual(self.owner.session_get(SESSION), [])

    # -- legacy orphan working memory (no sessions row) -----------------------

    def test_orphan_working_memory_without_a_sessions_row_stays_per_scope(self):
        a, b = self.other_workspace, self.other_namespace
        a.working_memory_add('orphan', 'a one', limit=2)
        a.working_memory_add('orphan', 'a two', limit=2)
        b.working_memory_add('orphan', 'b one', limit=2)
        b.working_memory_add('orphan', 'b two', limit=2)
        b.working_memory_add('orphan', 'b three', limit=2)  # trims only b's own oldest
        self.assertEqual(snapshot(a, 'orphan')[0], None, 'direct working memory never creates a sessions row')
        self.assertEqual([r['content'] for r in a.working_memory_get('orphan')], ['a one', 'a two'])
        self.assertEqual([r['content'] for r in b.working_memory_get('orphan')], ['b two', 'b three'])
        self.assertEqual(a.working_memory_clear('orphan')['cleared'], 2)
        self.assertEqual(a.working_memory_get('orphan'), [])
        self.assertEqual([r['content'] for r in b.working_memory_get('orphan')], ['b two', 'b three'])
        # b's memories were never expired by a's clear.
        with b._connection() as db:
            statuses = {r[0]: r[1] for r in db.execute(
                "SELECT m.content, m.status FROM memories m WHERE m.namespace='ns2' AND m.workspace='alpha' AND m.memory_type='working'")}
        self.assertEqual(statuses, {'b one': 'expired', 'b two': 'active', 'b three': 'active'})
        # Once a scope opens the id it owns it; the other scope's direct calls now refuse.
        a.session_open('orphan')
        with self.assertRaises(PermissionError):
            b.working_memory_add('orphan', 'b four')
        with self.assertRaises(PermissionError):
            b.working_memory_clear('orphan')
        self.assertEqual([r['content'] for r in b.working_memory_get('orphan')], ['b two', 'b three'])


class SessionScopeServiceMirrorTests(unittest.TestCase):
    """The Service and authenticated HTTP surfaces give the same answers as the Store."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.path = Path(self.td.name) / 'sessions.sqlite3'
        self.owner = Store(self.path, namespace='cloud-hermes/default', workspace='alpha')
        self.owner.session_put(SESSION, OWNER_TURNS[0], source='turn-1')
        self.owner.session_pin(SESSION, OWNER_PIN)
        self.owner.session_close(SESSION)
        self.before = snapshot(self.owner, SESSION)

    def tearDown(self):
        self.td.cleanup()

    def test_service_dispatch_mirrors_store_refusals(self):
        service = Service(Store(self.path, namespace='cloud-hermes/default', workspace='beta'))
        principal = Identity('beta-agent', 'deploy', 'beta')
        for operation, args in (
            ('session_open', {'session_id': SESSION}),
            ('session_put', {'session_id': SESSION, 'content': 'intruder'}),
            ('session_pin', {'session_id': SESSION, 'content': 'intruder'}),
            ('session_unpin', {'session_id': SESSION, 'content': OWNER_PIN}),
            ('session_close', {'session_id': SESSION}),
            ('session_expire', {'session_id': SESSION}),
            ('session_promote', {'session_id': SESSION}),
            ('session_clear', {'session_id': SESSION}),
            ('session_delete', {'session_id': SESSION}),
            ('working_memory_add', {'session_id': SESSION, 'content': 'intruder'}),
            ('working_memory_clear', {'session_id': SESSION}),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(PermissionError):
                    service.dispatch(operation, args, principal=principal)
                self.assertEqual(snapshot(self.owner, SESSION), self.before)
        self.assertEqual(service.dispatch('session_get', {'session_id': SESSION}, principal=principal)['results'], [])
        self.assertEqual(service.dispatch('working_memory_get', {'session_id': SESSION}, principal=principal)['results'], [])
        self.assertEqual(service.dispatch('session_list', {'session_id': SESSION}, principal=principal)['results'], [])
        # An idempotent open of the foreign id records nothing replayable either.
        with self.assertRaises(PermissionError):
            service.dispatch('session_open', {'session_id': SESSION, 'request_id': 'open-1'}, principal=principal)
        with self.assertRaises(PermissionError):
            service.dispatch('session_open', {'session_id': SESSION, 'request_id': 'open-1'}, principal=principal)
        self.assertEqual(snapshot(self.owner, SESSION), self.before)

    def test_http_surface_returns_403_for_foreign_session_and_leaves_owner_intact(self):
        from adapters.global_http import serve
        # The server scope is cloud-hermes/default + 'global'; the owner above is 'alpha'.
        srv = serve(self.path, '127.0.0.1', 0, 'test-token')
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = 'http://127.0.0.1:%d/v1/dispatch' % srv.server_port
        headers = {'Authorization': 'Bearer test-token', 'X-Palimpsest-Agent': 'codex', 'Content-Type': 'application/json'}

        def dispatch(operation, args):
            request = Request(url, data=json.dumps({'operation': operation, 'args': args}).encode(), headers=headers)
            try:
                with urlopen(request) as response:
                    return response.status, json.loads(response.read())
            except HTTPError as exc:
                try:
                    return exc.code, json.loads(exc.read())
                finally:
                    exc.close()

        for operation, args in (
            ('session_open', {'session_id': SESSION}),
            ('session_put', {'session_id': SESSION, 'content': 'intruder'}),
            ('session_pin', {'session_id': SESSION, 'content': 'intruder'}),
            ('session_unpin', {'session_id': SESSION, 'content': OWNER_PIN}),
            ('session_close', {'session_id': SESSION}),
            ('session_expire', {'session_id': SESSION}),
            ('session_promote', {'session_id': SESSION}),
            ('session_delete', {'session_id': SESSION}),
            ('working_memory_add', {'session_id': SESSION, 'content': 'intruder'}),
            ('working_memory_clear', {'session_id': SESSION}),
        ):
            with self.subTest(operation=operation):
                status, body = dispatch(operation, args)
                self.assertEqual(status, 403, body)
                self.assertEqual(body['error']['code'], 'forbidden')
                self.assertEqual(snapshot(self.owner, SESSION), self.before)
        status, body = dispatch('session_get', {'session_id': SESSION})
        self.assertEqual((status, body['result']['results']), (200, []))
        status, body = dispatch('session_list', {'session_id': SESSION})
        self.assertEqual((status, body['result']['results']), (200, []))
        # The server's own sessions are unaffected.
        status, body = dispatch('session_open', {'session_id': 'http-own'})
        self.assertEqual((status, body['result']['workspace']), (200, 'global'))
        status, body = dispatch('session_put', {'session_id': 'http-own', 'content': 'http working memory'})
        self.assertEqual(status, 200)
        status, body = dispatch('session_close', {'session_id': 'http-own'})
        self.assertEqual((status, body['result']['status']), (200, 'closed'))
        self.assertEqual(snapshot(self.owner, SESSION), self.before)


if __name__ == '__main__':
    unittest.main()
