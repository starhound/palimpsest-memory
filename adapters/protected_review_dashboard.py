"""Standalone HTTPS review origin. Never mount this on an agent-accessible app.

The launcher's filesystem/UID checks are necessary but not sufficient: the
operator must also isolate the reviewer browser and the service execution domain.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import stat
import threading
import time
from typing import NoReturn

from adapters.protected_review_authority import Authority, ReviewError

_COOKIE = '__Secure-PalimpsestReview'
_CSRF = 'X-Palimpsest-Review-CSRF'
_TOKEN = re.compile(r'[A-Za-z0-9_-]{16,128}')
_TARGET = re.compile(r'/review/([A-Za-z0-9_-]{16,128})(/decision)?')
_ASSETS = {'/review/': ('index.html', 'text/html; charset=utf-8'),
           '/review/app.js': ('app.js', 'text/javascript; charset=utf-8'),
           '/review/style.css': ('style.css', 'text/css; charset=utf-8')}
_ERRORS = {400: 'invalid_request', 401: 'unauthenticated', 403: 'request_denied',
           404: 'not_found', 409: 'conflict', 503: 'unavailable'}
_CSP = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
_SESSION_SECONDS = 900
_CODE_SECONDS = 300
_MAX_BODY = 4096
_MAX_SESSIONS = 128
_MAX_PREVIEWS = 48
_BINDING = ('proposal_id', 'authority_id', 'project', 'namespace', 'workspace',
            'revision', 'statement_sha256', 'review_envelope_sha256')
_PUBLIC_PREVIEW = ('proposal_id', 'content', 'source', 'source_turn_id', 'category',
                   'proposer', 'proposer_deployment', 'project', 'authority_id',
                   'namespace', 'workspace', 'revision', 'statement_sha256',
                   'expires_at', 'proposal_expires_at')


def _deny(status) -> NoReturn:
    raise ReviewError(status, _ERRORS[status])


def _digest(value):
    return hashlib.sha256(value.encode('ascii')).hexdigest()


def _is_token(value):
    return isinstance(value, str) and _TOKEN.fullmatch(value) is not None


def _unique_pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        _deny(400)
    return result


@dataclass
class Preview:
    binding: dict
    intent: tuple | None = None
    receipt_id: str | None = None
    in_flight: bool = False
    uncertain: bool = False


@dataclass
class Session:
    principal: object
    csrf: str
    expires: float
    previews: dict = field(default_factory=dict)
    used_keys: set = field(default_factory=set)


class ReviewServer(ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = False

    def __init__(self, authority, port, tls):
        self.authority = authority
        self._tls = tls
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(24)
        self._codes = {}
        self._sessions = {}
        self.assets = {path: ((Path(__file__).with_name('protected_review_ui') / name).read_bytes(), mime)
                       for path, (name, mime) in _ASSETS.items()}
        super().__init__(('127.0.0.1', port), ReviewHandler, bind_and_activate=False)
        try:
            self.server_bind()
            self.host = f'127.0.0.1:{self.server_port}'
            self.origin = 'https://' + self.host
            self.server_activate()
        except BaseException:
            self.server_close()
            raise

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            request.settimeout(5)
            with self._tls.wrap_socket(request, server_side=True) as tls_socket:
                super().process_request_thread(tls_socket, client_address)
        except (ssl.SSLError, OSError):
            self.shutdown_request(request)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        # BaseServer's traceback can disclose request or authority details.
        return

    def _prune(self, now):
        for key, (_, expires) in list(self._codes.items()):
            if expires <= now:
                del self._codes[key]
        for key, session in list(self._sessions.items()):
            if session.expires <= now:
                del self._sessions[key]

    def issue(self, token):
        """Operator-only, never an HTTP route. Accept only live reviewer grants."""
        principal = self.authority.authenticate(token)
        code = secrets.token_urlsafe(32)
        with self._lock:
            now = time.monotonic()
            self._prune(now)
            if len(self._codes) >= _MAX_SESSIONS:
                _deny(503)
            self._codes[_digest(code)] = (principal, now + _CODE_SECONDS)
        return code

    def login(self, code, old_cookie):
        if not _is_token(code):
            _deny(401)
        with self._lock:
            now = time.monotonic()
            self._prune(now)
            if _digest(code) not in self._codes:
                _deny(401)
            if len(self._sessions) >= _MAX_SESSIONS:
                _deny(503)
            principal, _ = self._codes.pop(_digest(code))
            if old_cookie:
                self._sessions.pop(_digest(old_cookie), None)
            token = secrets.token_urlsafe(32)
            session = Session(principal, secrets.token_urlsafe(32), now + _SESSION_SECONDS)
            self._sessions[_digest(token)] = session
        return token, session

    def session(self, cookie):
        if cookie:
            with self._lock:
                token = _digest(cookie)
                now = time.monotonic()
                session = self._sessions.get(token)
                if session and session.expires > now:
                    return session
        _deny(401)

    def preview(self, session, id_):
        with self._lock:
            if (len(session.previews) >= _MAX_PREVIEWS or any(
                p.binding['proposal_id'] == id_ and (p.uncertain or p.in_flight)
                for p in session.previews.values()
            )):
                _deny(409)
        result = self.authority.preview(session.principal, id_)
        token = secrets.token_urlsafe(32)
        with self._lock:
            if len(session.previews) >= _MAX_PREVIEWS:
                _deny(409)
            session.previews[_digest(token)] = Preview({key: result[key] for key in _BINDING})
        return {**{key: result[key] for key in _PUBLIC_PREVIEW}, 'review_token': token}

    def decide(self, session, id_, token, key, decision):
        with self._lock:
            preview = session.previews.get(_digest(token))
            if preview is None or preview.binding['proposal_id'] != id_:
                _deny(404)
            intent = (_digest(key), decision)
            if preview.intent == intent:
                if preview.in_flight:
                    _deny(409)
                if preview.receipt_id is None and not preview.uncertain:
                    _deny(409)
                readback = True
            elif (preview.intent is not None or intent[0] in session.used_keys or any(
                p.binding['proposal_id'] == id_ and (p.in_flight or p.uncertain or p.receipt_id)
                for p in session.previews.values()
            )):
                _deny(409)
            else:
                session.used_keys.add(intent[0])
                preview.intent = intent
                preview.in_flight = True
                readback = False
        if readback:
            receipt = self.receipt(session, id_)
            if receipt['state'] != {'approve': 'approved', 'reject': 'rejected'}[decision]:
                _deny(409)
            return 200, receipt
        try:
            receipt = self.authority.decide(session.principal, preview.binding, decision,
                                            secrets.token_urlsafe(32), fresh_only=True)
        except ReviewError as exc:
            with self._lock:
                preview.uncertain = exc.status == 503
                preview.in_flight = False
            raise
        except BaseException:
            with self._lock:
                preview.uncertain = True
                preview.in_flight = False
            raise
        with self._lock:
            preview.receipt_id = receipt['event_id']
            preview.in_flight = False
        return 201, receipt

    def receipt(self, session, id_):
        # No mutation/replay RPC. A missing receipt cannot clear uncertainty.
        result = self.authority.receipt(session.principal, id_)
        with self._lock:
            for p in session.previews.values():
                if p.binding['proposal_id'] == id_ and p.uncertain:
                    p.uncertain = False
                    p.receipt_id = result['event_id']
        return result


class ReviewHandler(BaseHTTPRequestHandler):
    server: ReviewServer

    def log_message(self, format, *args):
        return

    def _respond(self, status, payload, mime='application/json; charset=utf-8', cookie=None):
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=True).encode('ascii')
        self.close_connection = True
        self.send_response_only(status)
        for key, value in (
            ('Content-Type', mime), ('Content-Length', str(len(body))), ('Connection', 'close'),
            ('Cache-Control', 'no-store'), ('X-Content-Type-Options', 'nosniff'),
            ('Content-Security-Policy', _CSP), ('X-Frame-Options', 'DENY'),
            ('Referrer-Policy', 'no-referrer'), ('Cross-Origin-Resource-Policy', 'same-origin'),
        ):
            self.send_header(key, value)
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        self._respond(400, {'error': _ERRORS[400]})

    def _header(self, name):
        values = self.headers.get_all(name, [])
        if len(values) > 1 or (values and any(c in values[0] for c in '\r\n')):
            _deny(400)
        return values[0] if values else None

    def _cookie(self):
        raw = self._header('Cookie') or ''
        tokens = [value for part in raw.split(';')
                  for name, _, value in (part.strip().partition('='),) if name == _COOKIE]
        if len(tokens) > 1:
            _deny(400)
        return tokens[0] if tokens and _is_token(tokens[0]) else None

    def _same_origin(self, *, post=False):
        origin = self._header('Origin')
        if (self._header('Sec-Fetch-Site') != 'same-origin'
                or (post and origin != self.server.origin)
                or (origin is not None and origin != self.server.origin)):
            _deny(403)

    def _json(self, expected):
        if self._header('Content-Type') != 'application/json':
            _deny(400)
        length = self._header('Content-Length')
        if length is None or not re.fullmatch(r'[1-9][0-9]{0,3}', length) or int(length) > _MAX_BODY:
            _deny(400)
        try:
            def reject_constant(_):
                _deny(400)
            raw = self.rfile.read(int(length))
            if len(raw) != int(length):
                _deny(400)
            obj = json.loads(raw.decode('utf-8'),
                             object_pairs_hook=_unique_pairs, parse_constant=reject_constant)
        except (UnicodeError, ValueError, RecursionError):
            _deny(400)
        if not isinstance(obj, dict) or obj.keys() != expected:
            _deny(400)
        return obj

    def _route(self, method):
        if self._header('Host') != self.server.host:
            _deny(403)
        if self._header('Transfer-Encoding') is not None or self._header('Content-Encoding') is not None:
            _deny(400)
        parts = self.requestline.split()
        if len(parts) != 3 or parts[1] != self.path or len(self.path) > 180:
            _deny(404)
        path = self.path
        if method == 'GET' and path in self.server.assets:
            body, mime = self.server.assets[path]
            return 200, body, mime, None
        if path == '/review/session':
            self._same_origin(post=method == 'POST')
            if method == 'POST':
                if self._header('Authorization') is not None:
                    _deny(401)
                code = self._json({'code'})['code']
                token, session = self.server.login(code, self._cookie())
                cookie = f'{_COOKIE}={token}; Path=/review/; Max-Age={_SESSION_SECONDS}; Secure; HttpOnly; SameSite=Strict'
                return 200, {'csrf': session.csrf}, 'application/json; charset=utf-8', cookie
            session = self.server.session(self._cookie())
            return 200, {'csrf': session.csrf}, 'application/json; charset=utf-8', None
        match = _TARGET.fullmatch(path)
        if not match or (method == 'POST' and not match[2]):
            _deny(404)
        if self._header('Authorization') is not None:
            _deny(401)
        session = self.server.session(self._cookie())
        self._same_origin(post=method == 'POST')
        csrf = self._header(_CSRF)
        if not _is_token(csrf) or not secrets.compare_digest(csrf, session.csrf):
            _deny(403)
        id_ = match[1]
        if method == 'POST':
            key = self._header('Idempotency-Key')
            args = self._json({'decision', 'review_token'})
            if not _is_token(key) or not _is_token(args['review_token']) or args['decision'] not in ('approve', 'reject'):
                _deny(400)
            status, result = self.server.decide(session, id_, args['review_token'], key, args['decision'])
        elif match[2]:
            status, result = 200, self.server.receipt(session, id_)
        else:
            status, result = 200, self.server.preview(session, id_)
        return status, result, 'application/json; charset=utf-8', None

    def _handle(self, method):
        try:
            result = self._route(method)
        except ReviewError as exc:
            code = exc.status if exc.status in _ERRORS else 503
            result = code, {'error': _ERRORS[code]}
        except Exception:
            result = 503, {'error': _ERRORS[503]}
        self._respond(*result)

    def do_GET(self):
        self._handle('GET')

    def do_POST(self):
        self._handle('POST')


def serve(authority, port, cert, key):
    """Create the TLS listener. The CLI additionally enforces credential custody."""
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(cert, key)
    return ReviewServer(authority, port, tls)


def _private(st, uid, *, directory=False):
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(st.st_mode) or st.st_uid != uid or st.st_mode & 0o077:
        raise ValueError('review runtime paths must be private to its dedicated UID')


@contextmanager
def _trusted_directory(path, uid):
    """Reject symlinks and ancestors an untrusted UID could replace."""
    if path.anchor != '/' or '..' in path.parts or len(path.parts) < 2:
        raise ValueError('review directory must be a canonical private path')
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open('/', flags)
    try:
        for segment in path.parts[1:]:
            st = os.fstat(fd)
            # A root/reviewer-owned sticky directory (e.g. /tmp) protects its
            # existing trusted-owned child from unlink/rename by other UIDs.
            if (st.st_uid not in (0, uid)
                    or (st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX)):
                raise ValueError('review path has an untrusted ancestor')
            child = os.open(segment, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        _private(os.fstat(fd), uid, directory=True)
        yield fd
    finally:
        os.close(fd)


def _review_uid(agent_uids):
    uid = os.geteuid()
    if (not agent_uids or not all(identity > 0 for identity in agent_uids)
            or uid == 0 or os.getresuid() != (uid, uid, uid) or uid in agent_uids):
        raise ValueError('review service must have a dedicated non-root UID distinct from all agent UIDs')
    return uid


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--agent-uid', required=True, action='append', type=int)
    parser.add_argument('--private-dir', required=True, type=Path)
    parser.add_argument('--port', required=True, type=int)
    parser.add_argument('--namespace', required=True)
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--project', required=True)
    parser.add_argument('--authority-id', required=True)
    args = parser.parse_args(argv)
    try:
        uid = _review_uid(args.agent_uid)
        os.umask(0o077)
        directory = args.private_dir.absolute()
        db = directory / 'authority.sqlite3'
        key = directory / 'tls.key'
        cert = directory / 'tls.crt'
        with _trusted_directory(directory, uid) as folder:
            for path in (db, cert, key):
                _private(os.stat(path.name, dir_fd=folder, follow_symlinks=False), uid)
            for suffix in ('-wal', '-shm', '-journal'):
                try:
                    _private(os.stat(db.name + suffix, dir_fd=folder, follow_symlinks=False), uid)
                except FileNotFoundError:
                    pass
            fd = os.open('reviewer-credentials.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=folder)
            with os.fdopen(fd, 'rb') as handle:
                _private(os.fstat(handle.fileno()), uid)
                raw = handle.read(_MAX_BODY + 1)
                if len(raw) > _MAX_BODY:
                    raise ValueError('invalid reviewer file')
                tokens = json.loads(raw.decode('utf-8'))
                del raw
        if not isinstance(tokens, list) or not 1 <= len(tokens) <= 16 or any(not isinstance(x, str) for x in tokens):
            raise ValueError('invalid reviewer file')
        from palimpsest.service import Service
        # Existing, deliberately provisioned private authority only.
        from palimpsest.operator_mode import default_path
        service = Service.open_database(db, namespace=args.namespace, workspace=args.workspace,
                                        mode_path=default_path(db), require_principal=True,
                                        protected_review=True, initialize=False)
        authority = Authority(service, authority_id=args.authority_id, project=args.project)
        with serve(authority, args.port, cert, key) as server:
            codes = [server.issue(token) for token in tokens]
            tokens.clear()
            with (directory / 'review-signin-codes.json').open('x', encoding='utf-8') as handle:
                json.dump(codes, handle)
            codes.clear()
            print(server.origin + '/review/', flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except Exception:
        parser.exit(1, 'Protected review refused to start; check dedicated identity, private paths, TLS and reviewer grants.\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
