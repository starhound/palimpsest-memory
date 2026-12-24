"""Loopback memory viewer with separately provisioned numeric-settings admin.

Backend credential is server-only. Browser login uses a rotating local code
file; session cookies are HttpOnly/SameSite=Strict, never provider credentials.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from adapters.http_admission import (
    BodyReadTimeout,
    BoundedHTTPServer,
    DispatchOverloaded,
)

try:
    from .local_ui_errors import SettingsRefusal
    from .local_ui_inventory import InvalidRequest, Inventory
    from .local_ui_repository_preview import directory_identity, repository_head
except ImportError:
    from local_ui_errors import SettingsRefusal
    from local_ui_inventory import InvalidRequest, Inventory
    from local_ui_repository_preview import directory_identity, repository_head

MAX_RESPONSE = 4 * 1024 * 1024
LOGIN_ATTEMPT_LIMIT = 10
LOGIN_ATTEMPT_WINDOW = 60.0
_CLIENT_IP_HEADERS = {
    "cf-connecting-ip": "CF-Connecting-IP",
    "x-forwarded-for": "X-Forwarded-For",
}
_SEARCH_SCOPE_METADATA_HEADER = "X-Palimpsest-Response-Metadata"
_SEARCH_SCOPE_METADATA_VERSION = "effective-search-scope-v1"
_SEARCH_SCOPE_KEYS = {
    "version", "namespace", "workspace", "workspace_coverage", "visibility_mode"
}


def _validated_search_scope(value):
    """Return only the bounded, versioned server-owned search-scope receipt."""
    if (not isinstance(value, dict)
            or set(value) - _SEARCH_SCOPE_KEYS
            or value.get("version") != _SEARCH_SCOPE_METADATA_VERSION):
        return None
    safe = {"version": _SEARCH_SCOPE_METADATA_VERSION}
    for field in ("namespace", "workspace"):
        item = value.get(field)
        if (isinstance(item, str) and 0 < len(item) <= 128
                and item.strip() == item
                and not any(ord(char) < 32 or ord(char) == 127 for char in item)):
            safe[field] = item
    coverage = value.get("workspace_coverage")
    allowed_coverage = ["authorized_workspace", "same_namespace_global"]
    if (isinstance(coverage, list) and coverage == allowed_coverage):
        safe["workspace_coverage"] = list(allowed_coverage)
    mode = value.get("visibility_mode")
    if mode == "global_workspace_and_current_principal_owned":
        safe["visibility_mode"] = mode
    return safe if len(safe) > 1 else None

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

class Backend:
    def __init__(self, endpoint, token):
        u = urlsplit(endpoint)
        if (u.scheme != 'http' or u.hostname != '127.0.0.1' or not u.port
                or u.path or u.query or u.fragment or u.username or u.password):
            raise ValueError('backend must be an explicit IPv4 loopback HTTP origin')
        if not isinstance(token, str) or not token or len(token) > 8192 or any(c.isspace() or ord(c)<32 or ord(c)==127 for c in token):
            raise ValueError('backend credential required')
        self.endpoint, self.token = endpoint, token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def read(self, operation, args):
        if operation not in ('health', 'search_hybrid', 'list_facts', 'lifecycle_summary', 'maintenance_report', 'research_health', 'inspect', 'provenance_inspect', 'correction_history', 'engine_settings_read', 'code_project_overview', 'code_task_context', 'brain_map', 'memory_representations'):
            raise ValueError('read-only viewer')
        return self._call(operation, args)

    def register_repository(self, args):
        return self._call("code_repository_register", args)

    def settings_update(self, args):
        return self._call('engine_settings_update', args)

    def workspace(self, operation, args):
        from adapters.local_ui_workspace import WORKSPACE_OPERATIONS
        if operation not in WORKSPACE_OPERATIONS:
            raise ValueError('unsupported workspace operation')
        return self._call(operation, args)

    def source_secret(self, path, body):
        from adapters.source_auth_transport import SECRET_PATHS
        if path not in SECRET_PATHS:
            raise ValueError('unsupported source authorization request')
        return self._request(path, body)

    def collection_activity(self, body):
        return self._request('/v1/collection-activity', body)

    def cognition(self, body):
        return self._request('/v1/cognition', body)

    def graph_activity(self, body):
        return self._request('/v1/graph-activity', body)

    def observe_search(self, query):
        # One explicitly requested deterministic search. Never retry unknown opens.
        args={'query':query}
        lease=self.graph_activity({'action':'open','graph_args':args,'include_evidence':True})
        ident=lease['subscription_id']
        try:
            self._call('search', args)
            graph=self.read('brain_map', {**args,'limit':10,'max_nodes':60,'max_edges':100,'max_bytes':12000})
            activity=self.graph_activity({'action':'poll','subscription_id':ident,'graph_args':args})
            return {'version':'brain-observation-v1','graph':graph,'activity':activity}
        finally:
            # Exact-lease close, NOT credential-wide logout of other browser leases.
            self.graph_activity({'action':'close','subscription_id':ident,'graph_args':args})

    def _call(self, operation, args, *, response_metadata=None):
        return self._request('/v1/dispatch', {'operation':operation, 'args':args},
                             response_metadata=response_metadata)

    def read_with_search_scope(self, operation, args):
        """Opt in to a scope receipt only for the local viewer's hybrid search."""
        if (operation != 'search_hybrid' or not isinstance(args, dict)
                or set(args) != {'query', 'limit', 'prefetch'}
                or not isinstance(args.get('query'), str)
                or type(args.get('limit')) is not int or args.get('limit') != 20
                or args.get('prefetch') is not True):
            raise ValueError('scope metadata is available only for search_hybrid')
        result, scope = self._call(
            operation, args, response_metadata=_SEARCH_SCOPE_METADATA_VERSION
        )
        return result, scope

    def _request(self, path, payload, *, response_metadata=None):
        body = json.dumps(payload).encode()
        headers = {'Authorization':'Bearer '+self.token, 'Content-Type':'application/json'}
        if response_metadata is not None:
            if (path != '/v1/dispatch'
                    or not isinstance(payload, dict)
                    or payload.get('operation') != 'search_hybrid'
                    or response_metadata != _SEARCH_SCOPE_METADATA_VERSION):
                raise ValueError('unsupported response metadata request')
            headers[_SEARCH_SCOPE_METADATA_HEADER] = response_metadata
        req = urllib.request.Request(self.endpoint+path, data=body,
            headers=headers)
        try:
            with self.opener.open(req, timeout=20) as r:
                raw = r.read(MAX_RESPONSE+1)
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()
            if status in (400, 403, 409, 413, 422):
                raise SettingsRefusal(status) from None
            raise RuntimeError('provider unavailable') from None
        if len(raw)>MAX_RESPONSE:
            raise ValueError('provider response too large')
        value = json.loads(raw.decode('utf-8'))
        if not isinstance(value,dict) or 'result' not in value:
            raise ValueError('invalid provider response')
        if response_metadata is not None:
            # Missing/invalid optional metadata never invalidates a successful
            # search response, including responses from older server versions.
            return value['result'], _validated_search_scope(
                value.get('effective_search_scope')
            )
        if set(value) != {'result'}:
            raise ValueError('invalid provider response')
        return value['result']

def project_aliases(entries):
    """Explicit startup allowlist, never browser-provided filesystem paths."""
    if len(entries)>50:
        raise ValueError('at most 50 project aliases are supported')
    result={}
    for entry in entries:
        alias, sep, path=entry.partition('=')
        if (not sep or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', alias)
                or alias in result or not path or len(path)>4096 or not Path(path).is_absolute()):
            raise ValueError('repository requires unique NAME=/absolute/path')
        result[alias]=path
    return result


class LoginLane:
    """Sliding-window login budget for one lane.

    State is keyed by an opaque client identity. Both a client's attempt list
    and the number of tracked clients are bounded, with least-recently-used
    eviction. There is deliberately no shared attempt list: exhausting one
    lane, or filling it with many clients, cannot deny a different lane or
    permanently lock out a new legitimate client.
    """

    def __init__(self, limit, *, window=LOGIN_ATTEMPT_WINDOW, max_clients=1024,
                 clock=time.monotonic):
        if type(limit) is not int or limit < 1:
            raise ValueError('login lane limit must be a positive integer')
        if (type(window) not in (int, float) or not math.isfinite(window)
                or not 0 < window <= 3600):
            raise ValueError('login lane window must be seconds from 0 to 3600')
        if type(max_clients) is not int or max_clients < 1:
            raise ValueError('login lane client capacity must be a positive integer')
        self.limit = limit
        self.window = float(window)
        self.max_clients = max_clients
        self._clock = clock
        self._lock = threading.Lock()
        self._attempts = OrderedDict()

    def allow(self, key):
        if not isinstance(key, str) or not key:
            raise ValueError('login lane requires a client identity')
        now = self._clock()
        cutoff = now - self.window
        with self._lock:
            attempts = self._attempts.pop(key, None)
            if attempts is not None:
                attempts = [stamp for stamp in attempts if stamp > cutoff]
                if len(attempts) >= self.limit:
                    # Re-insert as most recently used without recording the
                    # denied attempt, so refused floods cannot grow state.
                    self._attempts[key] = attempts
                    return False
            else:
                attempts = []
            attempts.append(now)
            self._attempts[key] = attempts
            while len(self._attempts) > self.max_clients:
                self._attempts.popitem(last=False)
            return True

    def retry_after(self, key):
        now = self._clock()
        with self._lock:
            attempts = self._attempts.get(key)
            if not attempts or len(attempts) < self.limit:
                return 0
            return max(1, int(math.ceil(attempts[0] + self.window - now)))

    @property
    def tracked_clients(self):
        with self._lock:
            return len(self._attempts)


class Viewer(BoundedHTTPServer):
    daemon_threads = True
    def __init__(self, port, backend, code_file, *, listen='127.0.0.1', cert=None, key=None, admin_backend=None, admin_code_file=None, projects=None, oidc=None, public_origin=None, public_cert=None, public_key=None, public_oidc=None, oidc_only=False, trusted_proxies=None, client_ip_header=None, cognition_store=None, cognition_lifecycle=None):
        import ipaddress
        address = ipaddress.ip_address(listen)
        if address.version != 4 or address.is_unspecified or address.is_multicast:
            raise ValueError('explicit IPv4 host address required')
        if cognition_store is not None and (listen != '127.0.0.1' or public_origin
                                             or oidc or public_oidc or oidc_only or not admin_backend):
            raise ValueError('cognition management requires a private local dashboard and separate management login')
        if cognition_lifecycle is not None:
            from adapters.cognition_http import Lifecycle
            if cognition_store is None or not isinstance(cognition_lifecycle, Lifecycle):
                raise ValueError('cognition lifecycle management requires the private management store and wiring')
        from palimpsest.cognition_bridge import Bridge, default_sidecar

        self.cognition_lifecycle=cognition_lifecycle
        self.cognition_lifecycle_lock=threading.Lock()
        self.lock=threading.RLock()
        self.cognition = (Bridge(default_sidecar(cognition_store), writer_store=cognition_store,
                                 publication_guard=lambda: self.lock)
                          if cognition_store is not None else None)
        self.cognition_audience_key = secrets.token_bytes(32)
        if bool(cert) != bool(key) or (not address.is_loopback and not cert):
            raise ValueError('non-loopback listeners require a TLS certificate and key')
        context = None
        if cert:
            context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version=ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(cert,key)
        self.public_origin=None
        if public_origin:
            from palimpsest.google_source_oauth import (
                CALLBACK_PATH,
                validate_redirect_uri,
            )
            validate_redirect_uri(public_origin + CALLBACK_PATH)
            if not context:
                raise ValueError('public dashboard origin requires TLS')
            public=urlsplit(public_origin)
            if public.path or public.query or public.fragment:
                raise ValueError('public dashboard origin must not contain a path')
            self.public_origin=public_origin
        if bool(public_cert) != bool(public_key) or bool(public_cert) and not self.public_origin:
            raise ValueError('named certificate and key require a public dashboard origin')
        if public_cert:
            named_context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            named_context.minimum_version=ssl.TLSVersion.TLSv1_2
            named_context.load_cert_chain(public_cert,public_key)
            hostname=urlsplit(self.public_origin).hostname
            def named_certificate(connection, name, _context):
                if name==hostname:
                    connection.context=named_context
            context.set_servername_callback(named_certificate)
        allowed_projects=project_aliases([name+"="+path for name,path in (projects or {}).items()])
        if oidc is not None and (not context or oidc.origin!=f'https://{listen}:{port}'):
            raise ValueError('SSO requires TLS and exact configured callback origin')
        self.oidc=oidc
        if public_oidc is not None and (not self.public_origin or public_oidc.origin!=self.public_origin):
            raise ValueError('public SSO requires the exact configured dashboard origin')
        self.public_oidc=public_oidc
        if oidc_only and not (oidc or public_oidc):
            raise ValueError('OIDC-only viewer requires an identity provider')
        self.oidc_only=oidc_only
        self.trusted_proxies=self._parse_trusted_proxies(trusted_proxies)
        if client_ip_header is not None:
            normalized=_CLIENT_IP_HEADERS.get(str(client_ip_header).lower())
            if normalized is None:
                raise ValueError('client IP header must be CF-Connecting-IP or X-Forwarded-For')
            if not self.trusted_proxies:
                raise ValueError('client IP header requires explicit trusted proxy ranges')
            client_ip_header=normalized
        elif self.trusted_proxies:
            raise ValueError('trusted proxy ranges require an explicit client IP header')
        self.client_ip_header=client_ip_header
        self.source_oauth_flows={}
        from adapters.local_ui_source_cli import Pairings
        self.source_cli_pairings=Pairings()
        self.tls=bool(context)
        self.tls_context=context
        self.listen=listen
        super().__init__((listen,port), Handler)

        if bool(admin_backend) != bool(admin_code_file):
            self.server_close()
            raise ValueError('admin backend and separate code file must both be explicitly configured')
        self._owns_admin_code=False
        self.admin_backend=admin_backend
        self.admin_code_file=Path(admin_code_file) if admin_code_file else None
        if self.admin_code_file and self.admin_code_file.resolve() == Path(code_file).resolve():
            self.server_close()
            raise ValueError('admin code file must be separate')
        self.admin_sessions={}
        self.backend=backend
        self.inventory=Inventory(backend)
        self.admin_inventory=Inventory(admin_backend) if admin_backend is not None else None
        self.projects=allowed_projects
        self.project_identities={}
        for name,path in self.projects.items():
            try:self.project_identities[name]=directory_identity(path)
            except (OSError,ValueError):self.project_identities[name]=None
        self.code_file=Path(code_file)
        self.slots=threading.BoundedSemaphore(4)
        self.stream_slots=threading.BoundedSemaphore(4)
        self.sessions={}
        # Independent budgets: an unauthenticated code-login flood cannot
        # consume the admin or OIDC lanes, and vice versa.
        self.login_lanes={
            'code':LoginLane(LOGIN_ATTEMPT_LIMIT),
            'admin':LoginLane(LOGIN_ATTEMPT_LIMIT),
            'oidc':LoginLane(LOGIN_ATTEMPT_LIMIT),
        }
        if not self.oidc_only:
            self.rotate_code()
        if self.admin_code_file:
            try:
                self.admin_code=secrets.token_urlsafe(24)
                self.admin_code_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd=os.open(self.admin_code_file, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600)
                self._owns_admin_code=True
                with os.fdopen(fd, 'w') as f:f.write(self.admin_code+'\n')
            except Exception:
                self.server_close()
                raise

    @staticmethod
    def _parse_trusted_proxies(values):
        """Explicit peer ranges only; header trust is never inferred."""
        if values is None:
            return ()
        if isinstance(values, (str, bytes)):
            raise ValueError('trusted proxies must be an explicit list of IPs or CIDRs')
        try:
            entries=list(values)
        except TypeError:
            raise ValueError('trusted proxies must be an explicit list of IPs or CIDRs') from None
        if len(entries)>32:
            raise ValueError('at most 32 trusted proxy ranges are supported')
        networks=[]
        for value in entries:
            if not isinstance(value,str) or not 1<=len(value)<=64:
                raise ValueError('trusted proxy must be an IP address or CIDR')
            try:
                network=ipaddress.ip_network(value,strict=False)
            except ValueError:
                raise ValueError('trusted proxy must be an IP address or CIDR') from None
            if network.prefixlen==0:
                raise ValueError('trusted proxy range must not span the whole address family')
            networks.append(network)
        return tuple(networks)

    @staticmethod
    def _single_client_ip(value):
        """Accept one concrete address; reject chains, ports and controls."""
        if not isinstance(value,str):
            return None
        value=value.strip()
        if (not value or len(value)>64 or '%' in value
                or any(char in value for char in ', \t\r\n')):
            return None
        try:
            address=ipaddress.ip_address(value)
        except ValueError:
            return None
        if address.is_unspecified or address.is_multicast:
            return None
        return str(address)

    def client_identity(self, peer, forwarded_value=None):
        """Peer address, or a forwarded address from an explicitly trusted peer."""
        try:
            address=ipaddress.ip_address(peer[0])
        except (TypeError,ValueError,IndexError):
            return str(peer[0])[:64] if peer else 'unknown'
        if forwarded_value is not None and self.client_ip_header:
            if any(address in network for network in self.trusted_proxies):
                candidate=self._single_client_ip(forwarded_value)
                if candidate is not None:
                    return candidate
        return str(address)

    def login_allowed(self, lane, key):
        """Return retry seconds when refused, None when the attempt may proceed."""
        limiter=self.login_lanes.get(lane)
        if limiter is None:
            raise ValueError('unknown login lane')
        if limiter.allow(key):
            return None
        return limiter.retry_after(key)

    def get_request(self):
        conn, address = super().get_request()
        if self.tls_context:
            try:
                conn=self.tls_context.wrap_socket(conn,server_side=True,do_handshake_on_connect=False)
            except Exception:
                conn.close()
                raise
        return conn,address

    def finish_request(self, request, client_address):
        if self.tls:
            request.settimeout(25)
            try:
                request.do_handshake()
            except (ssl.SSLError, ConnectionError, TimeoutError):
                # Peer/protocol refusals happen before HTTP exists. The server's
                # request-thread finally still closes the socket. Do not catch
                # handler errors: committed/application failures stay visible.
                return
        super().finish_request(request, client_address)

    def rotate_code(self):
        self.code=secrets.token_urlsafe(24)
        self.code_file.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        tmp=self.code_file.with_name(self.code_file.name+'.new')
        fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'w') as f:f.write(self.code+'\n')
        os.replace(tmp,self.code_file)

    def server_close(self):
        super().server_close()
        if hasattr(self,'code_file') and not self.oidc_only:
            self.code_file.unlink(missing_ok=True)
        if getattr(self, '_owns_admin_code', False):
            self.admin_code_file.unlink(missing_ok=True)

class Handler(BaseHTTPRequestHandler):
    server_version='PalimpsestViewer'
    def log_message(self,*args):pass
    def setup(self):
        self.request.settimeout(25)
        super().setup()

    def client_key(self):
        header=self.server.client_ip_header
        values=self.headers.get_all(header, []) if header else []
        forwarded=values[0] if len(values)==1 else None
        return self.server.client_identity(self.client_address,forwarded)

    def hsts_header(self):
        """HSTS only on the configured public origin over TLS."""
        origin=getattr(self.server,'public_origin',None)
        if not origin or not self.server.tls:
            return None
        if self.headers.get('Host')!=urlsplit(origin).netloc:
            return None
        return ('Strict-Transport-Security','max-age=31536000')

    def send(self,status,value,extra=None):
        if status==200 and getattr(self,'_read_capability_key',None) and not self.read_capability_valid():
            status,value=403,{'error':'management session expired; reload the current view'}
        raw=value if isinstance(value,bytes) else json.dumps(value).encode()
        self.send_response(status)
        self.send_header('Content-Type','text/html; charset=utf-8' if isinstance(value,bytes) else 'application/json')
        self.send_header('Content-Length',str(len(raw)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Content-Security-Policy',"default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        hsts=self.hsts_header()
        if hsts:self.send_header(*hsts)
        for k,v in (extra or {}).items():self.send_header(k,v)
        self.end_headers()
        self.wfile.write(raw)

    def provenance(self, *, callback=False):
        hosts={f'{self.server.listen}:{self.server.server_port}'}
        if self.server.listen=='127.0.0.1':
            hosts.add(f'localhost:{self.server.server_port}')
        if self.server.public_origin:
            hosts.add(urlsplit(self.server.public_origin).netloc)
        host=self.headers.get('Host','')
        if host not in hosts:return False
        origin=self.headers.get('Origin')
        return callback or not origin or origin==('https://' if self.server.tls else 'http://')+host

    def authorized(self):
        from http.cookies import CookieError, SimpleCookie
        try:
            jar=SimpleCookie(self.headers.get('Cookie',''))
            sid=jar['pm_session'].value if 'pm_session' in jar else ''
        except CookieError:return False
        with self.server.lock:
            now=time.monotonic()
            self.server.sessions={k:v for k,v in self.server.sessions.items() if v>now}
            return self.server.sessions.get(hashlib.sha256(sid.encode()).hexdigest(),0)>now

    def read_capability_valid(self):
        if not self.authorized():
            return False
        key=getattr(self,'_read_capability_key',None)
        if key is None:
            return True
        with self.server.lock:
            return self.server.admin_sessions.get(key,0)>time.monotonic()

    def select_backend(self):
        from http.cookies import SimpleCookie
        sid=SimpleCookie(self.headers.get('Cookie',''))['pm_session'].value
        key=hashlib.sha256(sid.encode()).hexdigest()
        with self.server.lock:
            admin=self.server.admin_sessions.get(key,0)>time.monotonic()
        self._read_capability_key=key if admin else None
        return ((self.server.admin_backend,self.server.admin_inventory) if admin
                else (self.server.backend,self.server.inventory))

    def do_GET(self):
        callback=self.path.startswith('/auth/callback?')
        source_callback=self.path.startswith('/auth/source/google/callback?')
        if not self.provenance(callback=callback or source_callback):return self.send(403,{'error':'origin refused'})
        if self.path=='/source-connect-helper.py':
            from adapters.local_ui_source_cli import download
            return download(self)
        if source_callback:
            from adapters.local_ui_source_auth import callback as source_return
            return source_return(self)
        oidc=self.server.public_oidc if self.server.public_origin and ('https://'+self.headers.get('Host',''))==self.server.public_origin else self.server.oidc
        if self.path=='/auth/config':
            return self.send(200,{'sso':oidc is not None,**({'login_url':'/auth/login'} if oidc else {}),
                **({'oidc_only':True} if self.server.oidc_only else {})})
        if self.path=='/auth/login' or callback:
            if self.path=='/auth/login' and self.headers.get('Sec-Fetch-Site')=='cross-site':
                return self.send(403,{'error':'start login from this dashboard'})
            if oidc is None:return self.send(404,{'error':'SSO not configured'})
            if not self.server.slots.acquire(blocking=False):return self.send(503,{'error':'viewer busy'})
            try:
                if not self.server.tls:return self.send(403,{'error':'SSO requires TLS'})
                if self.path=='/auth/login':
                    key=self.client_key()
                    retry=self.server.login_allowed('oidc',key)
                    if retry is not None:
                        return self.send(429,{'error':'try again later'},{'Retry-After':str(retry)})
                    url,cookie=oidc.begin(client_key=key)
                    return self.send(302,{}, {'Location':url,'Set-Cookie':'pm_oidc_flow='+cookie+'; HttpOnly; SameSite=Lax; Secure; Path=/auth; Max-Age=300'})
                from http.cookies import SimpleCookie
                if len(self.path)>8192:return self.send(400,{'error':'invalid SSO callback'})
                jar=SimpleCookie(self.headers.get('Cookie',''))
                flow=jar['pm_oidc_flow'].value if 'pm_oidc_flow' in jar else ''
                identity=oidc.finish(parse_qs(urlsplit(self.path).query,keep_blank_values=True,max_num_fields=8),flow)
                sid=secrets.token_urlsafe(32);seconds=identity['session_seconds']
                with self.server.lock:
                    now=time.monotonic();self.server.sessions={k:v for k,v in self.server.sessions.items() if v>now}
                    if len(self.server.sessions)>=16:return self.send(429,{'error':'browser session capacity reached'})
                    session_key=hashlib.sha256(sid.encode()).hexdigest()
                    self.server.sessions[session_key]=now+seconds
                    if identity.get('management_authorized') is True and self.server.admin_backend is not None:
                        # Reuse the existing bounded management lease, granted
                        # only after the OIDC module verifies configured roles.
                        self.server.admin_sessions[session_key]=now+min(900,seconds)
                return self.send(302,{}, {'Location':'/','Set-Cookie':'pm_session='+sid+'; HttpOnly; SameSite=Strict; Secure; Path=/; Max-Age='+str(seconds)})
            except Exception:
                return self.send(401,{'error':'SSO login refused; return to the dashboard and try again'})
            finally:self.server.slots.release()
        if not self.provenance():return self.send(403,{'error':'origin refused'})
        if self.path=='/':return self.send(200,Path(__file__).with_name('local_ui.html').read_bytes())
        if self.path=='/cognition':
            if not self.authorized():return self.send(303,{}, {'Location':'/'})
            return self.send(200,Path(__file__).with_name('cognition_ui.html').read_bytes())
        if self.path.startswith('/local_ui_assets/'):
            name=self.path.removeprefix('/local_ui_assets/')
            provider_assets={'providers/google-drive.png':'image/png',
                'providers/onedrive.svg':'image/svg+xml',
                'providers/github.svg':'image/svg+xml',
                'providers/gitlab.svg':'image/svg+xml',
                'map/memory-marker.svg':'image/svg+xml',
                'map/repository-marker.svg':'image/svg+xml',
                'fonts/inter-latin.woff2':'font/woff2',
                'fonts/plex-mono-latin-regular.woff2':'font/woff2',
                'fonts/plex-mono-latin-medium.woff2':'font/woff2',
                'fonts/plex-mono-latin-semibold.woff2':'font/woff2'}
            if name not in provider_assets and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.(js|css)',name):
                return self.send(404,{'error':'not found'})
            path=Path(__file__).with_name('local_ui_assets')/name
            if not path.is_file():return self.send(404,{'error':'not found'})
            with path.open('rb') as handle:
                raw=handle.read(MAX_RESPONSE+1)
            if len(raw)>MAX_RESPONSE:return self.send(503,{'error':'asset unavailable'})
            self.send_response(200)
            self.send_header('Content-Type',provider_assets.get(name,'application/javascript' if name.endswith('.js') else 'text/css'))
            self.send_header('Content-Length',str(len(raw)))
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            hsts=self.hsts_header()
            if hsts:self.send_header(*hsts)
            self.end_headers();self.wfile.write(raw);return
        if self.path=='/app.js':
            raw=Path(__file__).with_name('local_ui.js').read_bytes()
            self.send_response(200);self.send_header('Content-Type','text/javascript');self.send_header('Content-Length',str(len(raw)));self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff')
            hsts=self.hsts_header()
            if hsts:self.send_header(*hsts)
            self.end_headers();self.wfile.write(raw);return
        return self.send(404,{'error':'not found'})

    def do_POST(self):
        if not self.provenance() or self.headers.get('X-Palimpsest-UI')!='1':
            self.close_connection=True
            return self.send(403,{'error':'origin refused'})
        if self.path=='/api/source-cli-pairing':
            from adapters.local_ui_source_cli import handle
            return handle(self)
        try:
            if self.path in ('/api/source-oauth-configure','/api/source-authorization-complete'):
                from adapters.local_ui_source_auth import read_secret_body
                body=read_secret_body(self)
            else:
                if self.headers.get('Transfer-Encoding'):raise ValueError()
                n=int(self.headers.get('Content-Length','0'))
                limit=1024*1024 if self.path=='/api/knowledge' else 8192 if self.path=='/api/atlas-representations' else 4096
                if not 0<n<=limit:raise ValueError()
                if self.headers.get_content_type()!='application/json':raise ValueError()
                body=json.loads(self.rfile.read(n))
                if not isinstance(body,dict):raise ValueError()
        except PermissionError:
            self.close_connection=True
            return self.send(403,{'error':'Unlock source management before configuring a provider.'})
        except BodyReadTimeout:
            self.close_connection=True
            return self.send(408,{'error':'provider request body deadline exceeded'})
        except DispatchOverloaded:
            self.close_connection=True
            return self.send(503,{'error':'viewer busy'})
        except (ValueError,UnicodeError):
            self.close_connection=True
            return self.send(400,{'error':'invalid request'})
        if self.path=='/api/login':
            if self.server.oidc_only:return self.send(403,{'error':'use single sign-on'})
            retry=self.server.login_allowed('code',self.client_key())
            if retry is not None:
                return self.send(429,{'error':'try again later'},{'Retry-After':str(retry)})
            with self.server.lock:
                now=time.monotonic()
                code=body.get('code')
                if set(body)!={'code'} or not isinstance(code,str) or not code.isascii() or not hmac.compare_digest(code,self.server.code):return self.send(401,{'error':'invalid login code'})
                sid=secrets.token_urlsafe(32)
                if len(self.server.sessions)>=16:self.server.sessions.clear()
                self.server.sessions[hashlib.sha256(sid.encode()).hexdigest()]=now+3600
                self.server.rotate_code()
            return self.send(200,{'ok':True},{'Set-Cookie':'pm_session='+sid+'; HttpOnly; SameSite=Strict; Path=/; Max-Age=3600'+('; Secure' if self.server.tls else '')})
        if not self.authorized():return self.send(401,{'error':'login required'})
        request_backend,request_inventory=self.select_backend()
        if self.path=='/api/cognition':
            from adapters.cognition_http import dashboard_request
            return dashboard_request(self,body)
        if self.path in ('/api/source-oauth-configure','/api/source-authorization-complete'):
            from adapters.local_ui_source_auth import dispatch as source_secret
            return source_secret(self,body)
        if self.path in ('/api/knowledge','/api/review'):
            from adapters.local_ui_workspace import dispatch
            return dispatch(self,body)
        if self.path=='/api/admin-login':
            retry=self.server.login_allowed('admin',self.client_key())
            if retry is not None:
                return self.send(429,{'error':'try again later'},{'Retry-After':str(retry)})
            with self.server.lock:
                now=time.monotonic()
                code=body.get('code')
                if (not self.server.admin_backend or set(body)!={'code'} or not isinstance(code,str)
                        or not code.isascii() or not hmac.compare_digest(code,self.server.admin_code)):
                    return self.send(403,{'error':'admin capability not provisioned or code refused'})
                from http.cookies import SimpleCookie
                sid=SimpleCookie(self.headers.get('Cookie',''))['pm_session'].value
                self.server.admin_sessions[hashlib.sha256(sid.encode()).hexdigest()]=now+900
            return self.send(200,{'ok':True})
        if self.path in ('/api/settings','/api/settings-update'):
            from http.cookies import SimpleCookie
            sid=SimpleCookie(self.headers.get('Cookie',''))['pm_session'].value
            with self.server.lock:
                now=time.monotonic()
                previous_expiry=self.server.admin_sessions.get(hashlib.sha256(sid.encode()).hexdigest(),0)
                expired=0<previous_expiry<=now
                self.server.admin_sessions={k:v for k,v in self.server.admin_sessions.items() if v>now}
                admin=self.server.admin_sessions.get(hashlib.sha256(sid.encode()).hexdigest(),0)>now
            if self.path=='/api/settings-update' and not admin:
                return self.send(403,{'error':'read-only session; operator must provision separate dashboard admin capability'})
            if self.path=='/api/settings' and body:
                return self.send(400,{'error':'invalid settings request'})
            if not self.server.slots.acquire(blocking=False):return self.send(503,{'error':'viewer busy'})
            try:
                backend=self.server.admin_backend if admin else self.server.backend
                if self.path=='/api/settings-update':result=backend.settings_update(body)
                else:result=backend.read('engine_settings_read',{})
                result['can_update']=bool(admin and result.get('can_update'))
                result['dashboard_admin_provisioned']=self.server.admin_backend is not None
                result['dashboard_admin_active']=bool(admin)
                result['dashboard_admin_state']=('authorized' if admin else 'expired' if expired else 'read_only' if self.server.admin_backend is not None else 'unprovisioned')
                from adapters.local_ui_source_auth import metadata
                management=metadata(self)
                result['management_authentication']=management['management_authentication']
                if management.get('management_login_url')=='/auth/login':
                    result['management_login_url']='/auth/login'
                return self.send(200,result)
            except SettingsRefusal as exc:
                return self.send(exc.status,{'error':'settings refused; reload effective state (permission, validation or stale version)'})
            except Exception:
                return self.send(503,{'error':'settings unavailable; no successful application confirmed'})
            finally:self.server.slots.release()
        if self.path=='/api/logout':
            self._read_capability_key=None
            # Revoke this browser session, not all other browser sessions.
            from http.cookies import SimpleCookie
            jar=SimpleCookie(self.headers.get('Cookie',''));sid=jar['pm_session'].value
            with self.server.lock:
                key=hashlib.sha256(sid.encode()).hexdigest()
                self.server.sessions.pop(key,None)
                self.server.admin_sessions.pop(key,None)
            return self.send(200,{'ok':True},{'Set-Cookie':'pm_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0'+('; Secure' if self.server.tls else '')})
        if self.path=='/api/project-preview':
            from http.cookies import SimpleCookie
            sid=SimpleCookie(self.headers.get('Cookie',''))['pm_session'].value
            key=hashlib.sha256(sid.encode()).hexdigest()
            with self.server.lock:
                admin=self.server.admin_sessions.get(key,0)>time.monotonic()
            if not admin:return self.send(403,{'error':'separate admin session required'})
            alias=body.get('project')
            if (set(body)!={'project'} or not isinstance(alias,str)
                    or alias not in self.server.projects):
                return self.send(400,{'error':'invalid project preview request'})
            if not self.server.slots.acquire(blocking=False):return self.send(503,{'error':'viewer busy'})
            try:
                expected=self.server.project_identities.get(alias)
                path=self.server.projects[alias]
                if expected is None or directory_identity(path)!=expected:raise ValueError()
                health=self.server.admin_backend.read('health',{})
                scope={name:health[name] for name in ('namespace','workspace')}
                revision=repository_head(path)
                if any(not isinstance(value,str) or not value or len(value)>128 for value in scope.values()):raise ValueError()
                if directory_identity(path)!=expected:raise ValueError()
                if not self.authorized():return self.send(401,{'error':'login required'})
                with self.server.lock:
                    if self.server.admin_sessions.get(key,0)<=time.monotonic():
                        return self.send(403,{'error':'separate admin session required'})
                result={'version':'repository-preview-v1','alias':alias,
                    'readable':True,'scope':scope,'registration_performed':False,'indexing_performed':False}
                if revision is not None:
                    result.update(revision=revision,revision_binding='head-only',dirty_worktree_bound=False)
                return self.send(200,result)
            except Exception:
                return self.send(503,{'error':'project preview unavailable; no registration performed'})
            finally:self.server.slots.release()
        if self.path == "/api/project-register":
            from http.cookies import SimpleCookie

            sid = SimpleCookie(self.headers.get("Cookie", ""))["pm_session"].value
            key = hashlib.sha256(sid.encode()).hexdigest()
            with self.server.lock:
                admin = self.server.admin_sessions.get(key, 0) > time.monotonic()
            if not admin:
                return self.send(403, {"error": "separate admin session required"})
            alias = body.get("project")
            expected_revision = body.get("expected_revision")
            request_id = body.get("request_id")
            if (
                set(body) != {"project", "expected_revision", "request_id", "confirmed"}
                or body.get("confirmed") is not True
                or not isinstance(alias, str)
                or alias not in self.server.projects
                or not isinstance(expected_revision, str)
                or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", expected_revision)
                or not isinstance(request_id, str)
                or not re.fullmatch(r"[A-Za-z0-9-]{16,128}", request_id)
            ):
                return self.send(
                    400, {"error": "invalid repository registration confirmation"}
                )
            if not self.server.slots.acquire(blocking=False):
                return self.send(503, {"error": "viewer busy"})
            try:
                path = self.server.projects[alias]
                identity = self.server.project_identities.get(alias)
                if identity is None or directory_identity(path) != identity:
                    raise ValueError()
                result = self.server.admin_backend.register_repository(
                    {
                        "alias": alias,
                        "path": path,
                        "expected_revision": expected_revision,
                        "confirmed": True,
                        "request_id": request_id,
                    }
                )
                if directory_identity(path) != identity:
                    raise ValueError()
                if not self.authorized():
                    return self.send(401, {"error": "login required"})
                with self.server.lock:
                    if self.server.admin_sessions.get(key, 0) <= time.monotonic():
                        return self.send(403, {"error": "separate admin session required"})
                return self.send(200, result)
            except SettingsRefusal as exc:
                return self.send(
                    409 if exc.status in (400, 409) else exc.status,
                    {"error": "repository registration refused; inspect and preview again"},
                )
            except urllib.error.HTTPError as exc:
                exc.close()
                return self.send(
                    409 if exc.code in (400, 409) else 503,
                    {"error": "repository registration refused; inspect and preview again"},
                )
            except Exception:
                return self.send(
                    503,
                    {
                        "error": "repository registration outcome unknown; do not retry automatically; indexing was not performed"
                    },
                )
            finally:
                self.server.slots.release()
        if self.path=='/api/project-context':
            alias=body.get('project')
            task=body.get('task')
            if (set(body)!={'project','task'} or not isinstance(alias,str)
                    or alias not in self.server.projects or not isinstance(task,str)
                    or not 0<len(task.strip())<=200):
                return self.send(400, {'error':'invalid project context request'})
            if not self.server.slots.acquire(blocking=False):
                return self.send(503, {'error':'viewer busy'})
            try:
                result=request_backend.read('code_task_context', {
                    'repository':self.server.projects[alias], 'task':task.strip(),
                    'limit':5, 'max_bytes':6000, 'detail':'compact'})
                return self.send(200, result)
            except Exception:
                return self.send(503, {'error':'project context unavailable; no evidence loaded'})
            finally:
                self.server.slots.release()
        if self.path in ('/api/projects', '/api/project'):
            if self.path == '/api/projects':
                if body:
                    return self.send(400, {'error':'invalid project request'})
                return self.send(200, {'projects':sorted(self.server.projects)})
            alias=body.get('project')
            if (set(body) != {'project'} or not isinstance(alias, str)
                    or alias not in self.server.projects):
                return self.send(400, {'error':'invalid project request'})
            if not self.server.slots.acquire(blocking=False):
                return self.send(503, {'error':'viewer busy'})
            try:
                result=request_backend.read('code_project_overview', {
                    'repository':self.server.projects[alias], 'limit':10, 'max_bytes':6000})
                return self.send(200, result)
            except Exception:
                return self.send(503, {'error':'project unavailable; no overview loaded'})
            finally:
                self.server.slots.release()
        if self.path in ('/api/overview','/api/memories','/api/memory'):
            if (self.path=='/api/overview'
                    and (set(body)-{'refresh'} or type(body.get('refresh',False)) is not bool)):
                return self.send(400,{'error':'unsupported read request'})
            if not self.server.slots.acquire(blocking=False):return self.send(503,{'error':'viewer busy'})
            try:
                if self.path=='/api/overview':result=request_inventory.overview(refresh=body.get('refresh',False))
                elif self.path=='/api/memories':result=request_inventory.browse(body)
                else:result=request_inventory.detail(body)
                return self.send(200,result)
            except InvalidRequest:
                return self.send(400,{'error':'invalid inspection request'})
            except Exception:
                return self.send(503,{'error':'provider unavailable; inspection not loaded'})
            finally:self.server.slots.release()
        if self.path=='/api/atlas-representations':
            fact_ids=body.get('fact_ids')
            snapshot=body.get('snapshot')
            if (set(body)!={'snapshot','fact_ids'} or not isinstance(snapshot,str)
                    or not re.fullmatch(r'[a-f0-9]{64}',snapshot)
                    or not isinstance(fact_ids,list) or not 1<=len(fact_ids)<=32
                    or any(not isinstance(i,str) or not 0<len(i)<=128 for i in fact_ids)
                    or len(set(fact_ids))!=len(fact_ids)):
                return self.send(400,{'error':'invalid atlas representation request'})
            if not self.server.slots.acquire(blocking=False):return self.send(503,{'error':'viewer busy'})
            try:
                result=request_inventory.representations(snapshot,fact_ids)
                if not self.authorized():return self.send(401,{'error':'login required'})
                return self.send(200,result)
            except InvalidRequest:
                return self.send(409,{'error':'inventory changed; reload the atlas'})
            except Exception:
                return self.send(503,{'error':'representations unavailable; reload the atlas'})
            finally:self.server.slots.release()
        if self.path=='/api/brain-stream':
            if set(body)!={'overview_page'} or type(body['overview_page']) is not int or not 0<=body['overview_page']<=100000:
                return self.send(400,{'error':'invalid collection stream request'})
            from adapters.local_ui_collection import stream_collection
            return stream_collection(self, body['overview_page'], request_backend, request_inventory)
        if self.path=='/api/brain-observe':
            query=body.get('query')
            if set(body)!={'query'} or not isinstance(query,str) or not 0<len(query.strip())<=200:
                return self.send(400,{'error':'invalid observed search request'})
            if not self.server.slots.acquire(blocking=False):return self.send(503,{'error':'viewer busy'})
            try:
                result=request_backend.observe_search(query.strip())
                if not self.authorized():return self.send(401,{'error':'login required'})
                return self.send(200,result)
            except Exception:
                return self.send(503,{'error':'observed search unavailable; no activity loaded'})
            finally:self.server.slots.release()
        if self.path=='/api/brain-map':
            query=body.get('query')
            if (set(body)-{'query','include_bsc','neighborhood_nodes','anchor_node','overview_page'} or not isinstance(query,str)
                    or not 0<=len(query.strip())<=200
                    or ('overview_page' in body and (query.strip() or type(body['overview_page']) is not int or not 1<=body['overview_page']<=100000))
                    or (not query.strip() and 'neighborhood_nodes' in body)
                    or type(body.get('include_bsc',False)) is not bool
                    or ('neighborhood_nodes' in body and (type(body['neighborhood_nodes']) is not int or not 1<=body['neighborhood_nodes']<=120))
                    or ('anchor_node' in body and ('neighborhood_nodes' not in body or not isinstance(body['anchor_node'],str) or not re.fullmatch(r'(?:memory|entity|citation|experimental_bsc):[0-9a-f]{64}',body['anchor_node'])))):
                return self.send(400,{'error':'invalid brain map request'})
            operation,args='brain_map',{'query':query.strip(),'include_bsc':body.get('include_bsc',False),
                'limit':10,'max_nodes':60,'max_edges':100,'max_bytes':12000}
            if not query.strip():args.update(limit=20,max_nodes=120,max_edges=240,max_bytes=50000)
            for field in ('neighborhood_nodes','anchor_node','overview_page'):
                if field in body:args[field]=body[field]
        elif self.path=='/api/health' and body=={}:operation,args='health',{}
        elif self.path=='/api/search' and set(body)=={'query'} and isinstance(body['query'],str) and 0<len(body['query'].strip())<=200:
            operation,args='search_hybrid',{'query':body['query'].strip(),'limit':20,'prefetch':True}
        else:return self.send(400,{'error':'unsupported read request'})
        if not self.server.slots.acquire(blocking=False):return self.send(503,{'error':'viewer busy'})
        try:
            effective_search_scope=None
            if operation=='search_hybrid':
                scope_reader=getattr(request_backend,'read_with_search_scope',None)
                if callable(scope_reader):
                    result,effective_search_scope=scope_reader(operation,args)
                else:
                    # Older/injected read backends can still serve search. Their
                    # result cannot carry an effective-scope receipt, so the UI
                    # reports that scope as unavailable instead of failing or
                    # inferring it from configured identity.
                    result=request_backend.read(operation,args)
            else:
                result=request_backend.read(operation,args)
            if operation=='brain_map':
                request_inventory.observe_graph(result)
            if operation=='health':
                result={k:result.get(k) for k in ('status','version','commit','active_facts','integrity_check','namespace','workspace')}
            elif operation!='brain_map':
                if not isinstance(result,dict) or not isinstance(result.get('results'),list):raise ValueError()
                keys=('id','content','category','status','t_valid','t_invalid','provenance_status','stale_status','conflict_status','retrieval_method','score','rank','lex_score','holo_score','entity_score','rehearsal_score','rehearsal_count','bsc_similarity','bsc_dimensions','native_hms_status','native_hms_version','citation')
                result={'results':[{k:r[k] for k in keys if k in r} for r in result['results'][:20]]}
                if operation=='search_hybrid' and effective_search_scope is not None:
                    result['effective_search_scope']=effective_search_scope
            return self.send(200,result)
        except Exception:
            return self.send(503,{'error':'provider unavailable; no results loaded'})
        finally:self.server.slots.release()


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--port',type=int,default=17840)
    ap.add_argument('--backend',default='http://127.0.0.1:15400')
    ap.add_argument('--listen',default='127.0.0.1')
    ap.add_argument('--cert',type=Path)
    ap.add_argument('--key',type=Path)
    ap.add_argument('--oidc-config',type=Path,help='Owned0600 native OIDC configuration; optional ui-sso extra')
    ap.add_argument('--public-origin',help='Explicit HTTPS dashboard hostname; optional alongside the IP listener')
    ap.add_argument('--public-cert',type=Path,help='Named-host TLS certificate; the existing IP certificate remains the fallback')
    ap.add_argument('--public-key',type=Path,help='Named-host TLS private key')
    ap.add_argument('--public-oidc-config',type=Path,help='Separate owned0600 OIDC configuration matching the named dashboard origin')
    ap.add_argument('--trusted-proxy',action='append',default=[],metavar='IP_OR_CIDR',help='Immediate peer allowed to supply --client-ip-header; repeatable; no ranges are trusted by default')
    ap.add_argument('--client-ip-header',choices=['CF-Connecting-IP','X-Forwarded-For'],help='Single client-IP header honored only when the immediate peer matches --trusted-proxy')
    ap.add_argument('--code-file',type=Path,default=Path.home()/'.local/state/palimpsest-ui/login-code')
    ap.add_argument('--admin-code-file',type=Path,help='Explicit separate admin capability; also requires server-side PALIMPSEST_UI_ADMIN_TOKEN')
    ap.add_argument('--cognition-db',type=Path,help='Existing personal SQLite authority for explicitly authorized local cognition management')
    ap.add_argument('--cognition-state',type=Path,help='Private 0700 engine state directory for working-set lifecycle management; requires --cognition-db')
    ap.add_argument('--cognition-policy',type=Path,help='Operator-owned 0600 maintenance policy JSON; without it no maintenance can run')
    ap.add_argument('--repository', action='append', default=[], metavar='NAME=/absolute/path', help='Allow read-only inspection of an already indexed repository; repeat up to 50 times')
    a=ap.parse_args()
    try:
        projects=project_aliases(a.repository)
    except ValueError as exc:
        ap.error(str(exc))
    backend=Backend(a.backend,os.environ.get('PALIMPSEST_TOKEN',''))
    admin_token=os.environ.get('PALIMPSEST_UI_ADMIN_TOKEN','')
    if bool(a.admin_code_file) != bool(admin_token):ap.error('admin code file and server-side admin credential must both be configured')
    admin_backend=Backend(a.backend,admin_token) if admin_token else None
    oidc=None
    if a.oidc_config:
        from adapters.local_ui_oidc import OIDC, load_config
        oidc=OIDC(load_config(a.oidc_config))
    public_oidc=None
    if a.public_oidc_config:
        from adapters.local_ui_oidc import OIDC, load_config
        public_oidc=OIDC(load_config(a.public_oidc_config))
    cognition_store=None
    if a.cognition_db:
        from palimpsest.cognition_bridge import enabled
        from palimpsest.store import Store
        if enabled():
            cognition_store=Store(a.cognition_db.expanduser().resolve(),
                                  os.environ.get('PALIMPSEST_NAMESPACE','cloud-hermes/default'),
                                  os.environ.get('PALIMPSEST_WORKSPACE','global'), initialize=False)
    lifecycle=None
    if a.cognition_policy and not a.cognition_state:ap.error('--cognition-policy requires --cognition-state')
    if a.cognition_state:
        if cognition_store is None:ap.error('--cognition-state requires --cognition-db with cognition enabled')
        from adapters.cognition_http import Lifecycle
        policy=None
        if a.cognition_policy:
            from palimpsest.cognition_lifecycle import MaintenancePolicy
            policy=MaintenancePolicy.from_file(a.cognition_policy)
        lifecycle=Lifecycle(a.cognition_state.expanduser().resolve(),policy)
    with Viewer(a.port,backend,a.code_file,listen=a.listen,cert=a.cert,key=a.key,admin_backend=admin_backend,admin_code_file=a.admin_code_file,projects=projects,oidc=oidc,public_origin=a.public_origin,public_cert=a.public_cert,public_key=a.public_key,public_oidc=public_oidc,trusted_proxies=a.trusted_proxy or None,client_ip_header=a.client_ip_header,cognition_store=cognition_store,cognition_lifecycle=lifecycle) as server:server.serve_forever()

if __name__=='__main__':main()
