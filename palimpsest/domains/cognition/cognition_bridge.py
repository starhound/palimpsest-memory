"""Explicit, authenticated cognition requests; no hook, service or storage on discovery."""
from collections import OrderedDict
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
from threading import Lock
from time import monotonic

from palimpsest import cog_token, cognition, cognition_output
from palimpsest.authority_client import AuthorityClientError, cognition_access_enabled as enabled, cognition_status as status
from palimpsest.domains.storage.security import CredentialRegistry, SecurityError

READS = frozenset({
    'refs', 'timeline.query', 'timeline.range', 'episodes.recall', 'episodes.separate',
    'practice.get_procedure', 'practice.get_outcome', 'practice.assess', 'retrieve',
    'prefetch', 'token.search',
})
TTL = 120
MAX_REPLY = 32768
MAX_RECEIPT_REPLY = 16384
MAX_DERIVED_DB = 32 * 1024 * 1024


def default_sidecar(store):
    path = Path(store._path).resolve()
    return path.with_name(path.name + '.cognition')


UNAVAILABLE = {'status': 'selection_unavailable'}


@dataclass
class _Receipt:
    audience: str
    selection: dict
    deadline: float
    reviewed: bool = False
    plan: dict | None = None
    vote: tuple | None = None


class Bridge:
    def __init__(self, directory, *, clock=monotonic, model_dir=None, writer_store=None,
                 publication_guard=nullcontext):
        self.directory = Path(directory) if directory is not None else None
        self.clock = clock
        self.model_dir = model_dir
        # Only an in-process separately authenticated browser adapter gets this
        # capability. The bearer HTTP endpoint and agent adapter never get it.
        self.writer_store = writer_store
        self._publication_guard = publication_guard
        self._receipts = OrderedDict()
        self._lock = Lock()
        self._writer = Lock()

    def _remember(self, audience, selection):
        handle = secrets.token_urlsafe(32)
        now = self.clock()
        with self._lock:
            while self._receipts and (next(iter(self._receipts.values())).deadline <= now
                                      or len(self._receipts) >= 128):
                self._receipts.popitem(last=False)
            self._receipts[handle] = _Receipt(audience, selection, now + TTL)
        return handle

    def _receipt(self, handle, audience):
        if not isinstance(handle, str) or len(handle) != 43 or not handle.isascii():
            return None
        with self._lock:
            entry = self._receipts.get(handle)
            if entry is None or entry.deadline <= self.clock() or entry.audience != audience:
                return None
            return entry

    def call(self, source, audience, action, args, admitted):
        """`admitted` is a server-owned current login/admission check, never a JSON value."""
        unavailable = dict(UNAVAILABLE)
        try:
            if not admitted() or type(args) is not dict or not isinstance(audience, str):
                return unavailable
            if not enabled():
                return status('disabled')
            if action == 'status' and not args:
                return self._status(source)
            if type(source) not in (cognition.Native, cognition.Authority):
                return status('needs_configuration', 'source_unavailable')
            if type(source) is cognition.Authority and not source._exact_bridge:
                return status('needs_configuration', 'exact_metadata_unavailable')
            if action == 'preview' and set(args) == {'query'}:
                query = args['query']
                if not isinstance(query, str) or not query.strip() or len(query) > 512:
                    return unavailable
                selection = source.select(query, {'max_ids': 8, 'max_bytes': 4096})
                if selection.get('status') == 'unavailable' or not admitted():
                    return unavailable
                refs = selection['refs']
                if not refs:
                    return {'status': 'ok', 'refs': []}
                state = cognition.revalidate_selection(source, selection)
                if state != {'status': 'ok'} or not admitted():
                    return state if admitted() else unavailable
                # No private diagnostics, scope hash, query or content in this receipt.
                return {'status': 'ok', 'handle': self._remember(audience, selection),
                        'expires_in': TTL, 'refs': [cognition._ref(ref) for ref in refs]}
            if action == 'receipt' and set(args) == {'handle'}:
                receipt = self._receipt(args['handle'], audience)
                if receipt is None:
                    return unavailable
                return self._selection_receipt(source, receipt, admitted)
            if action == 'view' and set(args) == {'handle', 'operation', 'args'}:
                receipt = self._receipt(args['handle'], audience)
                if receipt is None or type(args['operation']) is not str or args['operation'] not in READS:
                    return unavailable
                return self._view(source, receipt, args['operation'], args['args'], admitted)
            if action in ('bind', 'model.plan', 'model.rebuild', 'feedback', 'transition'):
                fields = {'feedback': {'ticket', 'helpful'}, 'transition': {'source', 'target', 'event_id'}}
                if set(args) != {'handle'} | fields.get(action, set()):
                    return unavailable
                receipt = self._receipt(args['handle'], audience)
                if receipt is None or not self._same_writer(source):
                    return unavailable
                if action == 'bind':
                    return self._bind(source, receipt, admitted)
                # Refuse before looking up a binding or a staged read receipt.
                self._operator(source)
                if action == 'model.plan':
                    return self._plan(source, receipt, admitted)
                if action == 'model.rebuild':
                    return self._rebuild(source, receipt, admitted)
                if action == 'transition':
                    return self._observe(source, receipt, action, {k: args[k] for k in fields[action]}, admitted)
                return self._feedback(source, receipt, args, admitted)
            return unavailable
        except cognition.ExactMetadataUnavailable:
            return status('needs_configuration', 'exact_metadata_unavailable') if action == 'preview' else unavailable
        except (AuthorityClientError, SecurityError, cognition._Unavailable, LookupError,
                OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
            return unavailable

    def _status(self, source):
        if source is None:
            return status('needs_configuration', 'source_unavailable')
        if type(source) is cognition.Authority:
            return {**status('needs_configuration', 'exact_metadata_check_required'), 'can_preview': True}
        runtime = cog_token.runtime_state()['state']
        model = cog_token.model_state(self.model_dir)['state'] if runtime == 'ready' else 'unchecked'
        reason = ('runtime_missing' if runtime != 'ready' else 'model_' + model
                  if model != 'verified' else 'index_query_required')
        return {**status('available'), 'contextual_token': status('needs_configuration', reason),
                'can_bind': self._same_writer(source)}

    @contextmanager
    def _read_sidecar(self, db, bound=None):
        """Copy a bounded committed image into memory for legacy lazy DDL/pruning.

        Refuse WAL and recovery journals rather than create shared-memory files,
        ignore committed WAL frames or perform crash recovery on a read request.
        The server-owned directory (including ancestors) is not caller input.
        """
        path = None if self.directory is None else self.directory / 'cognition.db'
        if os.name != 'posix' or path is None or not os.path.lexists(path):
            yield False
            return
        owner = os.geteuid()
        folder = path.parent.lstat()
        info = path.lstat()
        if (not stat.S_ISDIR(folder.st_mode) or stat.S_IMODE(folder.st_mode) != 0o700
                or folder.st_uid != owner or not stat.S_ISREG(info.st_mode)
                or info.st_uid != owner or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > MAX_DERIVED_DB):
            raise PermissionError('private sidecar required')
        with path.open('rb') as file:
            header = file.read(20)
        if (header[:16] != b'SQLite format 3\x00' or header[18:20] != b'\x01\x01'
                or any(os.path.lexists(str(path) + suffix) for suffix in ('-journal', '-wal', '-shm'))):
            raise PermissionError('clean rollback-journal sidecar required')
        with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=0.1)) as existing:
            existing.execute('PRAGMA query_only=ON')
            existing.execute('BEGIN')
            # Pin the SQLite snapshot before measuring and copying the page count.
            size = existing.execute('PRAGMA page_size').fetchone()[0]
            pages = existing.execute('PRAGMA page_count').fetchone()[0]
            if size * pages > MAX_DERIVED_DB:
                raise ValueError('sidecar is too large')
            if bound is not None and not self._matches(existing, *bound):
                # An unrelated binding looks like no sidecar. Its other
                # tables must never be copied, scanned or projected.
                yield False
                return
            deadline = monotonic() + 0.5

            def progress(_status, _remaining, _total):
                if monotonic() >= deadline:
                    raise TimeoutError

            existing.backup(db, pages=64, progress=progress, sleep=0.01)
        yield True

    def _selection_receipt(self, source, receipt, admitted):
        """Coordinate a read-only receipt from one live, server-held preview."""
        if type(source) is not cognition.Native:
            return status('needs_configuration', 'receipt_backend_unsupported')
        from palimpsest.domains.cognition.evidence_hierarchy import Limits
        from palimpsest.domains.cognition.orchestration import coordinate
        from palimpsest.domains.cognition.receipts import selection_receipt

        state = self._current(source, receipt, admitted)
        if state != {'status': 'ok'}:
            return state
        selected = receipt.selection
        ids = [ref['id'] for ref in selected['refs']]
        scope, rows = source.snapshot(ids)
        expected = [cognition._ref(ref) for ref in selected['refs']]
        if list(map(cognition._ref, rows)) != expected or not admitted():
            return {'status': 'selection_unavailable'}
        revisions = {row['id']: row['revision'] for row in rows}
        graph = {
            row['id']: {
                'id': row['id'], 'scope': scope, 'revision': row['revision'],
                'citation': f"{row['id']}@{row['revision']}", 'children': [],
            }
            for row in rows
        }

        class _StoredSelection:
            def select(self, query, budget, principal=None, *, hook=False):
                if (query != selected.get('query') or type(budget) is not dict
                        or budget != {'max_ids': 8, 'max_bytes': 4096}):
                    return {'status': 'unavailable'}
                return selected

            def revalidate(self, selection):
                if selection != selected:
                    return {'status': 'unavailable'}
                return cognition.revalidate_selection(source, selection)

        limits = Limits(depth=1, fanout=8, bytes=4096, candidates=8, timeout_ms=250)
        deadline = monotonic() + limits.timeout_ms / 1000
        outcome = coordinate(
            _StoredSelection(), [{'name': 'history', 'query': selected['query']}],
            graph=graph, scope=scope, revisions=revisions,
            recheck=lambda row: self._receipt_witness(source, scope, row),
            budget=8, limits=limits, opted_in=True,
        )
        if (not admitted() or receipt.deadline <= self.clock() or monotonic() >= deadline):
            return {'status': 'selection_unavailable'}
        result = selection_receipt(source, selected, outcome, authorized=admitted(),
                                   budget={'candidates': 8, 'bytes': 4096})
        if monotonic() >= deadline:
            return {'status': 'selection_unavailable'}
        if result.get('status') == 'unavailable':
            return {'status': 'selection_unavailable'}
        producer_budget = outcome.get('budget') if isinstance(outcome, dict) else None
        measured = (producer_budget.get('candidates_used')
                    if isinstance(producer_budget, dict) else None)
        measured_bytes = (producer_budget.get('bytes_used')
                          if isinstance(producer_budget, dict) else None)
        if type(measured) is not int or measured < 0:
            measured = len(selected['refs'])
        if type(measured_bytes) is not int or measured_bytes < 0:
            measured_bytes = len(json.dumps(selected, sort_keys=True, separators=(',', ':'),
                                            ensure_ascii=False).encode('utf-8'))
        configured_candidates = (producer_budget.get('candidates')
                                 if isinstance(producer_budget, dict) else 8)
        configured_bytes = (producer_budget.get('bytes')
                            if isinstance(producer_budget, dict) else 4096)
        if type(configured_candidates) is not int or type(configured_bytes) is not int:
            return {'status': 'selection_unavailable'}
        result['budget'] = {
            'configured_candidates': configured_candidates, 'configured_bytes': configured_bytes,
            'measured_candidates': measured, 'measured_serialized_bytes': measured_bytes,
        }
        reply = {'status': 'ok', 'result': result}
        if len(json.dumps(reply, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                          allow_nan=False).encode('utf-8')) > MAX_RECEIPT_REPLY:
            return {'status': 'selection_unavailable'}
        if (not admitted() or receipt.deadline <= self.clock()
                or cognition.revalidate_selection(source, selected) != {'status': 'ok'}):
            return {'status': 'selection_unavailable'}
        return reply

    @staticmethod
    def _receipt_witness(source, expected_scope, row):
        scope, current = source.snapshot([row['id']])
        if scope != expected_scope or len(current) != 1:
            raise cognition._Unavailable
        exact = current[0]
        if cognition._ref(exact) != {'id': row['id'], 'revision': row['revision']}:
            raise cognition._Unavailable
        return exact['revision']

    def _view(self, source, receipt, operation, args, admitted):
        state = cognition.revalidate_selection(source, receipt.selection)
        if state != {'status': 'ok'}:
            return state
        if type(args) is not dict or args.keys() - set(cognition._FIELDS[operation].split()):
            return {'status': 'selection_unavailable'}
        selection = receipt.selection
        expected = [cognition._ref(ref) for ref in selection['refs']]
        ids = [ref['id'] for ref in expected]
        scope, rows = source.snapshot(ids)
        if list(map(cognition._ref, rows)) != expected:
            state = cognition.revalidate_selection(source, selection)
            return state if state != {'status': 'ok'} else {'status': 'selection_unavailable'}
        with (closing(sqlite3.connect(':memory:')) as db,
              (self._read_sidecar(db, (scope, expected)) if operation != 'refs'
               else nullcontext(False)) as persistent):
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA temp_store=MEMORY')
            db.execute('BEGIN')
            contextual = operation == 'token.search' or args.get('semantic') is True
            encoder = None
            if contextual:
                if not persistent or cog_token.index_state(db, scope)['state'] != 'current':
                    return status('needs_configuration', 'index_not_current')
                if cog_token.runtime_state()['state'] != 'ready':
                    return status('needs_configuration', 'runtime_missing')
                if cog_token.model_state(self.model_dir)['state'] != 'verified':
                    return status('needs_configuration', 'model_unavailable')
                encoder = cog_token.activate_encoder(self.model_dir)
                if not encoder.get('ok') or [x['fingerprint'] for x in cog_token.index_state(db, scope)[
                        'fingerprints']] != [encoder['fingerprint']]:
                    return status('needs_configuration', 'model_unavailable')
            # Only the already validated immutable working-set snapshot is fed
            # to the algorithm. Its lazy schema and cleanup affect memory only.
            result = (dict(refs=expected, items=[{**cognition._ref(row), 'content': row['content']}
                                                for row in rows]) if operation == 'refs' else
                      cognition_output.bridge_result(operation, cognition._apply(
                          db, scope, rows, operation, args, receipt.audience), expected))
        # Never return a subset from a previously reviewed working set. Never
        # turn a transient revalidation discrepancy into a spurious `ok`.
        state = cognition.revalidate_selection(source, selection)
        if not admitted() or receipt.deadline <= self.clock():
            return {'status': 'selection_unavailable'}
        if state != {'status': 'ok'}:
            return state
        if result.get('status') == 'unavailable' or len(json.dumps(result, allow_nan=False).encode()) > MAX_REPLY:
            return {'status': 'selection_unavailable'}
        reply = {'status': 'ok', 'storage': 'bound' if persistent else 'preview_only',
                 'result': result}
        if encoder and operation == 'token.search':
            reply['contextual_token'] = {**status('available'), 'fingerprint': encoder['fingerprint']}
        with self._lock:
            if operation == 'refs':
                receipt.reviewed = True
            elif (persistent and operation == 'retrieve' and not args.get('semantic')
                  and self._same_writer(source)):
                receipt.vote = None
                # Only an actual returned (channel, ref) may become feedback.
                for channel, refs in result.get('evidence', {}).items():
                    if refs:
                        ticket = secrets.token_urlsafe(32)
                        opts = {k: args[k] for k in cognition._OPTIONS.split() if k in args}
                        receipt.vote = (ticket, opts, channel, refs[0])
                        reply.update(feedback_ticket=ticket, feedback_target={'channel': channel, 'ref': refs[0]})
                        break
        return reply

    @staticmethod
    def _matches(db, scope, expected):
        binding, _ = cognition._manifest(db)
        return bool(binding and binding[0] == cognition._digest(scope) and json.loads(binding[1]) == expected)

    @staticmethod
    def _expected(receipt):
        return [cognition._ref(ref) for ref in receipt.selection['refs']]

    def _current(self, source, receipt, admitted):
        if not enabled() or not admitted() or receipt.deadline <= self.clock():
            return dict(UNAVAILABLE)
        state = cognition.revalidate_selection(source, receipt.selection)
        return state if admitted() else dict(UNAVAILABLE)

    def _publish(self, db, source, receipt, admitted):
        # With the source writer reservation already held, keep the host's
        # logout/management-lease lock through the actual SQLite publication.
        with self._publication_guard():
            state = self._current(source, receipt, admitted)
            if state == {'status': 'ok'}:
                db.commit()
            return state

    def _same_writer(self, source):
        store = self.writer_store
        return (os.name == 'posix' and type(source) is cognition.Native and store is not None and not store.read_only
                and self.directory == default_sidecar(store)
                and Path(source._store._path) == Path(store._path).resolve()
                and (source._store.namespace, source._store.workspace) == (store.namespace, store.workspace)
                and not getattr(store, '_protected_review', False))

    def _operator(self, source):
        store = self.writer_store
        registry = CredentialRegistry(store)
        actor = registry.authenticate(source._token, store.workspace)
        registry.authorize(actor, 'admin', store.workspace)
        with store.read_connection() as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='protected_review_grants'").fetchone():
                raise PermissionError('protected authority is a separate trust domain')

    def _bound(self, db, source, receipt):
        expected = self._expected(receipt)
        ids = [ref['id'] for ref in expected]
        scope, rows = source.snapshot(ids)
        if list(map(cognition._ref, rows)) != expected or not self._matches(db, scope, expected):
            raise cognition._Unavailable
        return scope, ids

    @contextmanager
    def _open_existing(self):
        # Validate custody and refuse journals via the same RO gate before
        # opening an existing database without CREATE capability.
        with closing(sqlite3.connect(':memory:')) as scratch, self._read_sidecar(scratch) as exists:
            if not exists:
                raise cognition._Unavailable
        path = self.directory / 'cognition.db'
        with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0.5)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA temp_store=MEMORY')
            db.execute('BEGIN IMMEDIATE')
            yield db

    def _plan(self, source, receipt, admitted):
        state = self._current(source, receipt, admitted)
        if state != {'status': 'ok'}:
            return state
        if cog_token.runtime_state()['state'] != 'ready':
            return status('needs_configuration', 'runtime_missing')
        with closing(sqlite3.connect(':memory:')) as db, self._read_sidecar(db) as exists:
            if not exists:
                return status('needs_configuration', 'index_not_current')
            _, ids = self._bound(db, source, receipt)
        model_dir = self.model_dir or os.environ.get('COG_TOKEN_MODEL_DIR') or cog_token.default_model_dir()
        model = cog_token.model_state(model_dir)
        download = model['state'] != 'verified'
        if download and self.model_dir is None and os.environ.get('COG_TOKEN_MODEL_DIR'):
            return status('needs_configuration', 'model_unavailable')
        size = sum(f[3] for f in cog_token.MINILM_FILES) if download else 0
        public = {
            'host': 'huggingface.co', 'repository': cog_token.MINILM_REPO,
            'revision': cog_token.MINILM_REVISION, 'encoder': cog_token.OnnxMiniLMEncoder.name,
            'download_bytes': size, 'rebuild_sources': len(ids),
            'required_free_bytes': size + (cog_token.MODEL_FREE_MARGIN if size else 0)
            + 2 * len(ids) * cog_token.REINDEX_DOC_BYTES + cog_token.REINDEX_FREE_MARGIN,
        }
        state = self._current(source, receipt, admitted)
        if state != {'status': 'ok'}:
            return state
        with self._lock:
            receipt.plan = {'directory': model_dir, 'download': download}
        return {'status': 'ok', 'plan': public}

    def _rebuild(self, source, receipt, admitted):
        with self._lock:
            plan, receipt.plan = receipt.plan, None
        if plan is None:
            return dict(UNAVAILABLE)
        with self._writer:
            state = self._current(source, receipt, admitted)
            if state != {'status': 'ok'}:
                return state
            if cog_token.runtime_state()['state'] != 'ready':
                return status('needs_configuration', 'runtime_missing')
            model_dir = plan['directory']

            def fetch(url, dest, max_bytes):
                if not plan['download'] or self._current(source, receipt, admitted) != {'status': 'ok'}:
                    raise OSError('download no longer authorized')
                return cog_token._https_fetch(url, dest, max_bytes)

            with self._open_existing() as db:
                scope, ids = self._bound(db, source, receipt)
                result = cog_token.stage_reindex(db, scope, bound_ids=ids, snapshot=source.snapshot,
                                                 confirmed=True, model_dir=model_dir, fetch=fetch)
                if not result.get('ok'):
                    state = self._current(source, receipt, admitted)
                    if state != {'status': 'ok'}:
                        return state
                    code = result.get('error')
                    return status('needs_configuration', code if code in {
                        'insufficient_space', 'download_failed', 'verification_failed',
                    } else 'index_not_current')
                # Protect the actual publication, not the potentially slow model
                # fetch/encoding: an earlier source writer or grant revoke wins.
                with self.writer_store.transaction(deadline=monotonic() + 2):
                    self._operator(source)
                    state = self._publish(db, source, receipt, admitted)
                    if state != {'status': 'ok'}:
                        return state
                    return {'status': 'ok', 'fingerprint': result['fingerprint']}

    def _feedback(self, source, receipt, args, admitted):
        if type(args['helpful']) is not bool or type(args['ticket']) is not str:
            return dict(UNAVAILABLE)
        with self._lock:
            vote = receipt.vote
            if vote is None or vote[0] != args['ticket']:
                return dict(UNAVAILABLE)
            receipt.vote = None
        ticket, opts, channel, ref = vote
        if opts.get('semantic'):
            return dict(UNAVAILABLE)  # no semantic activation on feedback
        return self._observe(source, receipt, 'feedback', dict(
            opts, channel=channel, event_id=ticket, ref=ref, helpful=args['helpful'],
        ), admitted)

    def _observe(self, source, receipt, operation, payload, admitted):
        with self._writer, self.writer_store.transaction(deadline=monotonic() + 2):
            self._operator(source)
            state = self._current(source, receipt, admitted)
            if state != {'status': 'ok'}:
                return state
            with self._open_existing() as db:
                self._bound(db, source, receipt)
                result = cognition.run(db, source, operation, payload, confirm=True,
                                       session=receipt.audience)
                if result.get('changed') is not True:
                    return dict(UNAVAILABLE)
                return self._publish(db, source, receipt, admitted)

    def _bind(self, source, receipt, admitted):
        store = self.writer_store
        selection = receipt.selection
        ids = [ref['id'] for ref in selection['refs']]
        # The authority's SQLite writer reservation precedes reauthentication
        # and is held through sidecar publication (no remote durable path).
        with self._writer, store.transaction(deadline=monotonic() + 2):
            self._operator(source)
            state = self._current(source, receipt, admitted)
            if state != {'status': 'ok'}:
                return state
            if not receipt.reviewed:
                return {'status': 'selection_unavailable'}
            if os.path.lexists(self.directory):
                return {'status': 'already_bound'}
            # Claim our own path exclusively; only clean up files we created.
            self.directory.mkdir(mode=0o700)
            committed = False
            try:
                with closing(cognition.sidecar(self.directory)) as db:
                    db.execute('BEGIN IMMEDIATE')
                    result = cognition.run(db, source, 'bind', {'ids': ids, 'selection': selection}, confirm=True)
                    if 'refs' not in result:
                        return {'status': 'selection_unavailable'}
                    state = self._publish(db, source, receipt, admitted)
                    if state != {'status': 'ok'}:
                        return state
                    committed = True
                return {'status': 'ok', 'refs': result['refs']}
            finally:
                if not committed:
                    cognition._cleanup_fresh_sidecar(self.directory)
