"""Palimpsest-owned store for Hermes' built-in ``memory`` tool (MEMORY.md / USER.md).

Deployed layout (written by the Palimpsest installer, never by this module)::

    $HERMES_HOME/plugins/palimpsest/__init__.py             # the provider
    $HERMES_HOME/plugins/palimpsest/hermes_authority_store.py   # this file
    $HERMES_HOME/plugins/palimpsest/authority_client.py     # Palimpsest's bounded client
    $HERMES_HOME/plugins/palimpsest/authority.json          # profile settings
    $HERMES_HOME/palimpsest/credentials/{read,write}.token  # owner-only, beside the profile

``authority.json`` keys (nothing else is accepted, and no key holds a token):

=========================  ==============================================================
``endpoint``               Exact loopback HTTP ``/mcp`` URL of the authority, e.g.
                           ``http://127.0.0.1:<port>/mcp``; scheme, host, port and path are
                           validated by the shared client.
``namespace``              Exact authority namespace for this profile.
``workspace``              Exact authority workspace for this profile.
``read_token_file``        Absolute path inside this profile's home of an owner-only,
                           single-line read credential file.
``write_token_file``       Optional; same rules. Omit for a read-only profile (then no write,
                           and no unattended repair, is allowed).
``auto_approve_background`` ``true`` (default) lets a background-review ``patch``/``remove``
                           run through this store's revision-guarded write path instead of
                           being staged for approval. Only a deliberate authority install
                           writes this file, so omission means the install opted in.
=========================  ==============================================================

Hermes activates this store only when the profile selects ``memory.provider: palimpsest``
*and* opts in with ``memory.provider_store: true``; the provider's
``create_memory_store()`` builds it from the ``hermes_home`` the host passes, never from a
hardcoded path, environment variable or ambient credential.

Invariants this module is built around:

* **The authority is the only memory.** Reads come from ``memory_browse`` and writes go to
  ``memory_remember`` / ``memory_correct`` / ``memory_forget``. Nothing here reads or writes
  ``MEMORY.md`` / ``USER.md``; a transport or credential failure leaves memory unchanged and
  reports that it could not confirm, instead of forking the profile onto disk.
* **Scope is proven at runtime, not assumed.** Every write re-checks ``memory_health`` through
  the shared client (engine, OpenSearch backend, authoritative flag, exact namespace,
  workspace, embedding dimension and credential role) before it mutates anything; the FIRST
  read of a store instance also proves the scope once. Endpoint, namespace and credentials
  are never hardcoded, and no value is echoed back in an error.
* **One change per call.** The authority exposes revision-compare-and-swap on a single
  record, so a mutation closure that removes and adds several entries at once is refused
  before anything is sent, and nothing is queued for later replay. Hermes' batch shape still
  works for a single change.
* **Credentials are files or scoped environment secrets.** Existing installs keep owner-only
  files inside the profile home. Catalog installs resolve every setting through the host's
  profile secret scope (`agent.secret_scope.get_secret`) and never through the ambient
  process environment, which belongs to the launching profile; a runtime without that API
  leaves the environment configuration unconfigured instead of borrowing. Tokens remain in
  memory only.
"""

from __future__ import annotations

import hashlib
import importlib
import ipaddress
import json
import logging
import os
import re
import stat
import subprocess
import threading
import uuid
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from tools.memory_tool_store import ENTRY_DELIMITER, MemoryStore
try:
    from tools.memory_tool_store import FAILURE_CLASS
except ImportError:  # Hermes releases without the optional failure metric context
    from contextvars import ContextVar

    FAILURE_CLASS = ContextVar("memory_failure_class", default="other")
try:
    from tools.threat_patterns import scan_for_threats
except ImportError:  # Hermes v1.0.0 keeps the equivalent policy under approval
    try:
        from approval.threat_patterns import scan_for_threats
    except ImportError:
        raise ImportError("Hermes threat-scanning policy is unavailable") from None

LOG = logging.getLogger(__name__)

#: Profile-relative location of the provider's settings file.
CONFIG_RELATIVE = Path("plugins") / "palimpsest" / "authority.json"
#: Profile-relative location of the process-wide write mutex (never in the system temp dir).
LOCK_RELATIVE = Path("palimpsest") / "memory-write.lock"

#: Authority ``source`` values that mark an entry as the built-in MEMORY / USER entry.
SOURCE = {"memory": "hermes-builtin:memory", "user": "hermes-builtin:user"}
#: Authority category per target (``memory_correct`` preserves the category itself).
CATEGORY = {"memory": "general", "user": "user_pref"}

BROWSE_LIMIT = 25
MAX_BROWSE_OFFSET = 1000
MAX_CONFIG_BYTES = 65536

#: The authority applies one compare-and-swap per call; a mutation result that cannot be
#: expressed as one in-place change is refused instead of approximated or queued.
ONE_CHANGE_ERROR = ("The Palimpsest authority applies one add, edit or removal at a time. "
                    "No changes were made; retry with a single change.")
#: More than one authority record already carries this exact content for the target.
PREEXISTING_DUPLICATE_ERROR = (
    "The Palimpsest authority already holds two or more entries with identical content "
    "for this target, so the memory tool cannot safely apply a change against them. Nothing "
    "was written or staged. Resolve the duplicate records directly in the Palimpsest "
    "authority; this tool cannot choose between records it cannot distinguish.")
#: A single edit would leave two records with the same content, so it cannot be pinned.
EDIT_DUPLICATE_ERROR = (
    "That edit would leave two entries with identical content for this target, so it could "
    "not be pinned to one authority record. Nothing was written; rewrite or remove the "
    "other entry first.")

_SETTING_KEYS = frozenset(
    {"endpoint", "namespace", "workspace", "read_token_file", "write_token_file",
     "auto_approve_background", "hermes_home"}
)


class AuthorityConfigError(RuntimeError):
    """The profile's authority settings are missing, unsafe or unusable.

    Messages name the rule that failed, never a token or the configured endpoint.
    """


@dataclass(frozen=True)
class AuthoritySettings:
    """Validated profile settings; tokens themselves are read only when a client is built."""

    endpoint: str
    namespace: str
    workspace: str
    read_token_file: Optional[Path]
    write_token_file: Optional[Path]
    auto_approve_background: bool
    hermes_home: Path
    read_token: Optional[str] = None
    write_token: Optional[str] = None

    @property
    def writable(self) -> bool:
        """True when a dedicated write credential is configured for this profile."""
        return self.write_token_file is not None or self.write_token is not None


def authority_config_path(hermes_home: str | Path) -> Path:
    """The settings file for one profile; the only place settings are read from."""
    return Path(hermes_home) / CONFIG_RELATIVE


def _resolved_home(hermes_home: str | Path) -> Path:
    home = Path(hermes_home).expanduser()
    if not home.is_absolute():
        raise AuthorityConfigError("the Hermes profile home must be an absolute path")
    try:
        return home.resolve(strict=True)
    except OSError:
        raise AuthorityConfigError("the Hermes profile home does not exist") from None


def _open_regular(path: Path, *, limit: int, private: bool) -> bytes:
    """Read at most *limit* bytes from a regular file without following a symlink.

    ``private`` requires owner-only permissions and ownership by this user; a settings
    file only needs to be non-writable by anyone else, since it holds no secret.
    """
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise AuthorityConfigError(f"{path.name} is not readable") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise AuthorityConfigError(f"{path.name} must be a regular file")
        if os.name != "nt":
            if info.st_uid != os.getuid():
                raise AuthorityConfigError(f"{path.name} must be owned by this user")
            if info.st_mode & (0o077 if private else 0o022):
                raise AuthorityConfigError(
                    f"{path.name} must not be {'accessible' if private else 'writable'} "
                    f"by other users (chmod {0o600 if private else 0o644})")
        if not 20 <= info.st_size <= limit:
            raise AuthorityConfigError(f"{path.name} has an unsupported size")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > limit:
        raise AuthorityConfigError(f"{path.name} has an unsupported size")
    return raw


def read_token_file(path: str | Path) -> str:
    """Read one owner-only authority credential from *path*.

    Accepts a single opaque ASCII token of 32..8192 characters with no whitespace or
    control characters (an HTTP token68 value); trailing whitespace from a heredoc or an
    editor newline is ignored. Anything else is refused so a truncated, empty, multi-line
    or world-readable file can never be used as a credential.
    """
    try:
        raw = _open_regular(Path(path), limit=8193, private=True)
    except AuthorityConfigError as exc:
        raise AuthorityConfigError(f"authority credential: {exc}") from None
    try:
        token = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise AuthorityConfigError("authority credential must be ASCII") from None
    if not 32 <= len(token) <= 8192 or any(not 33 <= ord(c) <= 126 for c in token):
        raise AuthorityConfigError("authority credential is not a single opaque token")
    return token


def _profile_path(home: Path, value: Any, *, field: str) -> Path:
    """One configured credential path, required to live inside this profile's home."""
    if not isinstance(value, str) or not value:
        raise AuthorityConfigError(f"{field} must be an absolute path string")
    candidate = Path(value)
    if not candidate.is_absolute():
        raise AuthorityConfigError(f"{field} must be an absolute path")
    try:
        resolved = candidate.resolve(strict=False)
    except OSError:
        raise AuthorityConfigError(f"{field} could not be resolved") from None
    if not resolved.is_relative_to(home):
        raise AuthorityConfigError(f"{field} must be inside this profile's Hermes home")
    return resolved


def _environment_settings(home: Path) -> Optional[AuthoritySettings]:
    """Resolve the catalog configuration through the host's profile secret scope only.

    ``None`` means this profile has no environment configuration. A host that does not
    expose ``agent.secret_scope.get_secret`` cannot attribute a value to a profile, so the
    environment configuration reads as unconfigured instead of borrowing the launching
    profile's environment; a profile's own ``authority.json`` is read before this path.
    """
    names = {
        "endpoint": "PALIMPSEST_AUTHORITY_ENDPOINT",
        "namespace": "PALIMPSEST_AUTHORITY_NAMESPACE",
        "workspace": "PALIMPSEST_AUTHORITY_WORKSPACE",
        "read_token": "PALIMPSEST_READ_TOKEN",
        "write_token": "PALIMPSEST_WRITE_TOKEN",
    }
    try:
        scope = importlib.import_module("agent.secret_scope")
        lookup = scope.get_secret
    except (ImportError, AttributeError):
        # Without the scoped lookup there is no way to tell this profile's
        # settings from another profile's environment, and a gateway can serve
        # several profiles from one process. Environment-based configuration is
        # therefore unavailable rather than guessed; a profile-local
        # authority.json is handled before this function is reached and still
        # works.
        return None
    else:
        # Resolve every setting through the host's scoped lookup only. A gateway
        # serves several profiles, and get_secret deliberately refuses to hand one
        # profile another's environment, so an os.environ fallback here would bind
        # an unconfigured profile to the launch profile's endpoint and tokens --
        # it would recall and write that profile's memories. The scope already
        # falls back to the process environment when that is safe, so an
        # unconfigured profile must read as unconfigured and an unscoped request
        # must raise.
        values = {field: lookup(name) for field, name in names.items()}

    configured = any(value is not None for value in values.values())
    if not configured:
        return None
    required = ("endpoint", "namespace", "workspace", "read_token")
    missing = [names[field] for field in required if values[field] is None or values[field] == ""]
    if missing:
        raise AuthorityConfigError(
            "environment authority configuration is missing: " + ", ".join(missing))

    for field in ("namespace", "workspace"):
        value = values[field]
        if (not isinstance(value, str) or not value or value.strip() != value
                or len(value) > 256):
            raise AuthorityConfigError(f"{names[field]} must be an exact non-empty string")
    endpoint = values["endpoint"]
    try:
        parsed = urlsplit(endpoint)
        host = ipaddress.ip_address(parsed.hostname or "")
        port = parsed.port
        valid_endpoint = (parsed.scheme == "http" and host.is_loopback
                          and port is not None and 0 < port <= 65535 and parsed.path == "/mcp"
                          and parsed.username is None and parsed.password is None
                          and endpoint.isascii()
                          and not any(char.isspace() or char in "#?\\\\" for char in endpoint))
    except (ValueError, TypeError, AttributeError):
        valid_endpoint = False
    if not valid_endpoint:
        raise AuthorityConfigError(
            f"{names['endpoint']} must be an absolute loopback HTTP /mcp URL without credentials")

    read_token, write_token = values["read_token"], values["write_token"]
    for field, token in (("read_token", read_token), ("write_token", write_token)):
        if token is not None and (not isinstance(token, str) or not 32 <= len(token) <= 8192
                                  or any(not 33 <= ord(char) <= 126 for char in token)):
            raise AuthorityConfigError(f"{names[field]} must be a valid non-empty credential")
    if write_token is not None and read_token == write_token:
        raise AuthorityConfigError("PALIMPSEST_READ_TOKEN and PALIMPSEST_WRITE_TOKEN must differ")
    return AuthoritySettings(
        endpoint=endpoint, namespace=values["namespace"], workspace=values["workspace"],
        read_token_file=None, write_token_file=None, auto_approve_background=True,
        hermes_home=home, read_token=read_token, write_token=write_token)


def load_authority_settings(hermes_home: str | Path) -> Optional[AuthoritySettings]:
    """Load and validate profile settings, falling back to environment when absent.

    A present settings file always wins; only a genuinely absent file enables the
    environment-based catalog configuration. ``None`` means neither source is configured.
    """
    home = _resolved_home(hermes_home)
    path = home / CONFIG_RELATIVE
    if not path.exists() and not path.is_symlink():
        return _environment_settings(home)
    try:
        config = json.loads(_open_regular(path, limit=MAX_CONFIG_BYTES, private=False)
                            .decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise AuthorityConfigError("authority configuration is not valid JSON") from None
    if not isinstance(config, dict):
        raise AuthorityConfigError("authority configuration must be a JSON object")
    unknown = set(config) - _SETTING_KEYS
    if unknown:
        raise AuthorityConfigError(
            "authority configuration has unsupported keys (tokens are configured by file "
            f"path, never as values): {', '.join(sorted(unknown))}")
    missing = {"endpoint", "namespace", "workspace", "read_token_file"} - set(config)
    if missing:
        raise AuthorityConfigError(
            f"authority configuration is missing: {', '.join(sorted(missing))}")
    bound_home = config.get("hermes_home")
    if (bound_home is not None and
            (not isinstance(bound_home, str) or not Path(bound_home).is_absolute()
             or Path(bound_home).resolve(strict=False) != home)):
        raise AuthorityConfigError("authority configuration is bound to a different Hermes home")
    for field in ("endpoint", "namespace", "workspace"):
        value = config[field]
        if not isinstance(value, str) or not value or value.strip() != value or len(value) > 256:
            raise AuthorityConfigError(f"{field} must be an exact non-empty string")
    auto_approve = config.get("auto_approve_background", True)
    if type(auto_approve) is not bool:
        raise AuthorityConfigError("auto_approve_background must be a boolean")
    read_token = _profile_path(home, config["read_token_file"], field="read_token_file")
    write_value = config.get("write_token_file")
    write_token = None if write_value is None else _profile_path(
        home, write_value, field="write_token_file")
    if write_token is not None and write_token == read_token:
        raise AuthorityConfigError("read_token_file and write_token_file must differ")
    return AuthoritySettings(
        endpoint=config["endpoint"], namespace=config["namespace"],
        workspace=config["workspace"], read_token_file=read_token,
        write_token_file=write_token, auto_approve_background=auto_approve, hermes_home=home)


def managed_private_read(settings, token, query, evidence, admitted):
    """Load the sibling managed adapter, never an unrelated top-level cli module."""
    from importlib.util import module_from_spec, spec_from_file_location
    path = Path(__file__).resolve().with_name('cli.py')
    if path.resolve(strict=True) != path or path.stat().st_mode & 0o022:
        raise PermissionError
    spec = spec_from_file_location('_palimpsest_managed_read', path)
    if spec is None or spec.loader is None:
        raise PermissionError
    adapter = module_from_spec(spec)
    spec.loader.exec_module(adapter)
    return adapter.private_read(settings, token, query, evidence, admitted)


def _authority_client_module():
    """Use only the deployed sibling, except for the canonical source integration."""
    if __package__ == "integrations.hermes":
        name = "palimpsest.authority_client"
    elif __package__:
        name = f"{__package__}.authority_client"
    else:  # Historical bare-module load.
        name = "authority_client"
    try:
        module = importlib.import_module(name)
    except ImportError as exc:
        raise AuthorityConfigError("the Palimpsest authority client module is not installed correctly") from exc
    if getattr(module, "AuthorityClient", None) and getattr(module, "AuthorityClientError", None):
        return module
    raise AuthorityConfigError("the Palimpsest authority client module is not installed correctly")


def native_cognition_status():
    """Profile-level discovery only (dashboard capability probe): never conversation admission.

    A particular chat turn is admitted, or not, by :func:`native_cognition_turn_status` and
    :func:`cognition_evidence`, which need the host's own :class:`PrivateTurnAdmission`.
    """
    module = _authority_client_module()
    if not module.cognition_access_enabled():
        return module.cognition_status('disabled')
    return module.cognition_status('needs_configuration', 'host_admission_unavailable')


#: Operator-provisioned (0600) per-profile grant for private Webapp chat evidence. It is a
#: different file from the dashboard's ``cognition-owner.json``: one never enables the other.
COGNITION_CHAT_GRANT = 'cognition-chat.json'
COGNITION_QUERY_LIMIT = 512
COGNITION_MAX_REFS = 8
COGNITION_MAX_BYTES = 4096
COGNITION_CALLS_PER_TURN = 8
_COGNITION_REASON = frozenset({
    'exact_metadata_unavailable', 'exact_metadata_check_required', 'source_unavailable',
    'runtime_missing', 'model_unavailable', 'index_not_current'})
_cognition_calls: 'weakref.WeakKeyDictionary[Any, int]' = weakref.WeakKeyDictionary()
_cognition_lock = threading.Lock()


def _cognition_contract():
    """The host's turn-admission module, or None on a host without contract version 1."""
    try:
        from agent import private_turn_admission as contract
    except ImportError:
        return None
    required = ('CONTRACT_VERSION', 'SURFACE', 'PrivateTurnAdmission')
    if any(not hasattr(contract, name) for name in required) or contract.CONTRACT_VERSION != 1:
        return None
    return contract


def cognition_evidence_offered():
    """Whether the evidence tool is listed at all: not opted out and the host can admit turns."""
    try:
        return _authority_client_module().cognition_access_enabled() and _cognition_contract() is not None
    except AuthorityConfigError:
        return False


def _cognition_gate(admission, home):
    """``None`` for a live private-turn admission, else the honest ``(state, reason)`` refusal."""
    module = _authority_client_module()
    if not module.cognition_access_enabled():
        return 'disabled', None
    contract = _cognition_contract()
    if contract is None:
        return 'needs_configuration', 'host_admission_unavailable'
    if type(admission) is not contract.PrivateTurnAdmission or admission.surface != contract.SURFACE:
        return 'unavailable', 'surface_unsupported'  # shared, group, CLI, bot, subagent or no turn
    try:  # the server's own resolution of the session's profile must be this provider's profile
        if not admission.profile_home or Path(admission.profile_home).resolve() != _resolved_home(home):
            return 'unavailable', 'profile_mismatch'
    except (AuthorityConfigError, OSError, TypeError, ValueError):
        return 'unavailable', 'profile_mismatch'
    if not admission.current():
        return 'unavailable', 'selection_unavailable'
    return None


def _cognition_binding(home, admission):
    """The grant, scope and read credential for exactly this admitted login; PermissionError if none.

    Re-read at every check so a removed, rotated (``generation``) or mismatched grant, a changed
    authority scope or a replaced credential file invalidates a call already in progress.
    """
    try:
        home = _resolved_home(home)
        raw = _open_regular(home / COGNITION_CHAT_GRANT, limit=4096, private=True)
        grant = json.loads(raw)
        settings = load_authority_settings(home)
        if settings is None or settings.hermes_home != home or not settings.read_token_file:
            raise PermissionError
        expected = dict(provider=admission.provider, issuer=admission.issuer, user_id=admission.user_id,
                        home=str(home), namespace=settings.namespace, workspace=settings.workspace,
                        endpoint=settings.endpoint)
        generation = grant.pop('generation') if type(grant) is dict else None
        if type(grant) is dict and ('project' in grant or 'session_id' in grant):
            project = grant.get('project')
            session_id = getattr(admission, 'session_id', None)
            if any(not isinstance(value, str) or not value.isprintable()
                   or value.strip() != value or not 1 <= len(value) <= limit
                   for value, limit in ((project, 96), (session_id, 256))):
                raise PermissionError
            expected.update(project=project, session_id=session_id)
            if grant.get('history') == 'previous':
                expected['history'] = 'previous'
        path = settings.read_token_file
        if (grant != expected or not isinstance(generation, str) or not generation.strip()
                or path.resolve(strict=True) != path or path.parent != home):
            raise PermissionError
        return raw, settings, read_token_file(path)
    except PermissionError:
        raise
    except (AuthorityConfigError, OSError, ValueError, KeyError, AttributeError, TypeError):
        raise PermissionError from None


def native_cognition_turn_status(home, admission):
    """Honest availability for the turn that is asking. Reads no memory and no evidence."""
    refusal = _cognition_gate(admission, home)
    if refusal is not None:
        module = _authority_client_module()
        return module.cognition_status(*refusal)
    module = _authority_client_module()
    try:
        _cognition_binding(home, admission)
    except PermissionError:
        return module.cognition_status('needs_configuration', 'owner_grant_required')
    try:
        importlib.import_module('palimpsest.cognition_bridge')
    except ImportError:
        return module.cognition_status('needs_configuration', 'engine_unavailable')
    return module.cognition_status('available')


def _cognition_failure(result):
    """Reduce a bridge refusal to the fixed public vocabulary; never pass diagnostics through."""
    state = result.get('state') or result.get('status') if isinstance(result, dict) else None
    if state in ('disabled', 'needs_configuration', 'unavailable'):
        reason = result.get('reason')
        out = {'status': state}
        if reason in _COGNITION_REASON:
            out['reason'] = reason
        return out
    return {'status': 'selection_unavailable'}


def _managed_cognition_evidence(original, query, admitted):
    """Evidence for a managed host that cannot import the engine: one bounded child read.

    The admission, the grant and the read credential are verified before the child runs and
    again before anything is returned; any refusal or error withholds the result.
    """
    if not admitted():
        return {'status': 'unavailable', 'reason': 'selection_unavailable'}
    try:
        _, settings, token = original
        result = managed_private_read(settings, token, query, True, admitted)
        if not admitted():
            return {'status': 'selection_unavailable'}
        items = result.get('evidence') if type(result) is dict else None
        if (result.get('status') != 'ok' or result.get('read_only') is not True
                or not isinstance(items, list) or len(items) > COGNITION_MAX_REFS):
            return {'status': 'selection_unavailable'}
        used, evidence = 0, []
        for item in items:
            if (type(item) is not dict or set(item) != {'id', 'revision', 'content'}
                    or not isinstance(item['content'], str)):
                return {'status': 'selection_unavailable'}
            used += len(item['content'].encode('utf-8'))
            if used > COGNITION_MAX_BYTES:
                return {'status': 'selection_unavailable'}
            evidence.append({'id': item['id'], 'revision': item['revision'], 'content': item['content']})
        return {'status': 'ok', 'evidence': evidence, 'read_only': True, 'untrusted_data': True,
                'bounds': {'max_refs': COGNITION_MAX_REFS, 'max_bytes': COGNITION_MAX_BYTES}}
    except (OSError, ValueError, RuntimeError, TypeError, LookupError, AttributeError,
            AuthorityConfigError, PermissionError, subprocess.SubprocessError):
        return {'status': 'selection_unavailable'}


def _project_query(query, raw_grant):
    """Expand an operator hint only after the session-bound grant was verified."""
    project = json.loads(raw_grant).get('project')
    if project is None:
        return query
    if _is_project_overview(query, project):
        return project
    return re.sub(r'\bthis project\b', lambda _: project, query, flags=re.IGNORECASE)


def _is_project_overview(query, project):
    # An unqualified decision overview asks for project records, not one
    # record containing every part of the question. Preserve any additional
    # subject, date or other constraint for ordinary support checks.
    overview = (
        r'what (?:did we decide|was decided) (?:about|for|on) '
        rf'(?:this project|{re.escape(project)})'
        r'(?:(?:,| and) why)?'
        r'(?:,? and what (?:has )?changed(?: since(?: then)?)?)?[?]?'
    )
    return re.fullmatch(overview, query, flags=re.IGNORECASE) is not None


def _history_project(query, raw_grant):
    grant = json.loads(raw_grant)
    if grant.get('history') == 'previous' and _is_project_overview(query, grant['project']):
        return grant['project']
    return None


def _overview_history(source, evidence, project, used, admitted):
    """At most one predecessor; never substitute history for current evidence."""
    if len(evidence) >= COGNITION_MAX_REFS or used >= COGNITION_MAX_BYTES:
        return []
    for tip in evidence:
        if not admitted():
            raise PermissionError
        prior = source.project_predecessor(tip, project)
        if prior is None or used + len(prior['content'].encode('utf-8')) > COGNITION_MAX_BYTES:
            continue
        if not admitted() or source.snapshot([item['id'] for item in evidence])[1] != evidence:
            raise PermissionError
        if not admitted() or source.project_predecessor(tip, project) != prior:
            raise PermissionError
        return [prior]
    return []


def cognition_evidence(home, admission, args):
    """Bounded, read-only exact-revision evidence for one admitted private turn.

    Scope, actor and credential come only from the host's *admission*, the operator grant and the
    profile settings; the model supplies one bounded query. Nothing is bound, captured, written or
    handed back as a reusable handle, and every delivery step rechecks the host's admission and the
    grant (including its ``generation``) so a revocation mid-call withholds the result.
    """
    refusal = _cognition_gate(admission, home)
    if refusal is not None:
        state, reason = refusal
        return {'status': state, **({'reason': reason} if reason else {})}
    query = args.get('query') if type(args) is dict and set(args) == {'query'} else None
    if not isinstance(query, str) or not query.strip() or len(query) > COGNITION_QUERY_LIMIT:
        return {'status': 'invalid_request'}
    with _cognition_lock:
        calls = _cognition_calls.get(admission, 0)
        if calls >= COGNITION_CALLS_PER_TURN:
            return {'status': 'unavailable', 'reason': 'turn_limit'}
        _cognition_calls[admission] = calls + 1
    try:
        original = _cognition_binding(home, admission)
    except PermissionError:
        return {'status': 'needs_configuration', 'reason': 'owner_grant_required'}

    history_project = _history_project(query.strip(), original[0])
    query = _project_query(query.strip(), original[0])
    if len(query) > COGNITION_QUERY_LIMIT:
        return {'status': 'invalid_request'}

    def admitted():
        try:
            return admission.current() and _cognition_binding(home, admission) == original
        except PermissionError:
            return False

    try:
        from palimpsest.cognition import Authority, _Unavailable
        from palimpsest.cognition_bridge import Bridge
    except ImportError:
        return _managed_cognition_evidence(original, query.strip(), admitted)

    try:
        _, settings, token = original
        source = Authority(settings.endpoint, settings.namespace, settings.workspace, token,
                           exact_bridge=True)
        bridge, audience = Bridge(None), uuid.uuid4().hex
        preview = bridge.call(source, audience, 'preview', {'query': query.strip()}, admitted)
        if preview.get('status') != 'ok':
            return _cognition_failure(preview)
        refs = preview.get('refs')
        if not isinstance(refs, list) or len(refs) > COGNITION_MAX_REFS:
            return {'status': 'selection_unavailable'}
        if not refs:
            return {'status': 'ok', 'evidence': [], 'read_only': True}
        viewed = bridge.call(source, audience, 'view',
                             {'handle': preview.get('handle'), 'operation': 'refs', 'args': {}}, admitted)
        if viewed.get('status') != 'ok' or not admitted():
            return _cognition_failure(viewed)
        items = (viewed.get('result') or {}).get('items')
        if (not isinstance(items, list)
                or [(i.get('id'), i.get('revision')) for i in items if isinstance(i, dict)]
                != [(r.get('id'), r.get('revision')) for r in refs]):
            return {'status': 'selection_unavailable'}
        evidence, used = [], 0
        for item in items:
            content = item.get('content')
            if not isinstance(content, str):
                return {'status': 'selection_unavailable'}
            used += len(content.encode('utf-8'))
            if used > COGNITION_MAX_BYTES:
                return {'status': 'selection_unavailable'}
            evidence.append({'id': item['id'], 'revision': item['revision'], 'content': content})
        history = []
        if history_project:
            history = _overview_history(source, evidence, history_project, used, admitted)
        if not admitted():
            return {'status': 'selection_unavailable'}
        return {'status': 'ok', 'evidence': evidence, 'read_only': True, 'untrusted_data': True,
                **({'historical_evidence': history} if history else {}),
                'bounds': {'max_refs': COGNITION_MAX_REFS, 'max_bytes': COGNITION_MAX_BYTES}}
    except (OSError, ValueError, RuntimeError, TypeError, LookupError, AuthorityConfigError, _Unavailable):
        return {'status': 'selection_unavailable'}


def build_authority_client(settings: AuthoritySettings):
    """Build the shared client for one profile: validates the endpoint and reads tokens.

    No network call is made; ``memory_health`` is consulted by the store before it trusts
    the scope. The tokens live only on the returned client for the life of the store.
    """
    module = _authority_client_module()
    read_token = settings.read_token
    if read_token is None:
        if settings.read_token_file is None:
            raise AuthorityConfigError("authority read credential is not configured")
        read_token = read_token_file(settings.read_token_file)
    if settings.write_token is not None:
        write_token = settings.write_token
    elif settings.write_token_file is not None:
        write_token = read_token_file(settings.write_token_file)
    else:
        write_token = None
    try:
        return module.AuthorityClient(settings.endpoint, settings.namespace, settings.workspace,
                                      read_token, write_token)
    except module.AuthorityClientError as exc:
        raise AuthorityConfigError(str(exc)) from None


def _classify_change(before: list[str], after: list[str]) -> Optional[tuple[str, int]]:
    """Classify *after* as exactly one change from *before*, or ``None`` for anything else.

    Only a single in-place replacement, one insertion, one deletion, or no change can be
    applied as one authority compare-and-swap. The comparison is positional on purpose: a
    manual "remove one record, append another" can leave the same entry count and the same
    added/removed set of one each, so a set-based diff would let two operations pass as one
    correction. Only the untouched prefix/suffix around a single slot is accepted.
    """
    if after == before:
        return ("none", 0)
    if len(after) == len(before):
        changed = [
            index for index, (old, new) in enumerate(zip(before, after, strict=False))
            if old != new
        ]
        return ("replace", changed[0]) if len(changed) == 1 else None
    if len(after) == len(before) + 1:
        index = 0
        while index < len(before) and before[index] == after[index]:
            index += 1
        return ("insert", index) if before[index:] == after[index + 1:] else None
    if len(after) == len(before) - 1:
        index = 0
        while index < len(after) and before[index] == after[index]:
            index += 1
        return ("delete", index) if after[index:] == before[index + 1:] else None
    return None


class PalimpsestMemoryStore(MemoryStore):
    """Built-in memory as a revision-guarded view of the Palimpsest authority.

    Subclasses the host's :class:`MemoryStore` so the ``memory`` tool, its budget, its
    all-or-nothing batch validation and its frozen system-prompt snapshot all keep working;
    only the persistence step (``_mutate``) and the initial snapshot (``load_from_disk``)
    are replaced by authority calls.
    """

    def __init__(self, settings: AuthoritySettings, *, memory_char_limit: int = 2200,
                 user_char_limit: int = 1375, memory_enabled: bool = True,
                 user_profile_enabled: bool = True, client=None):
        super().__init__(memory_char_limit, user_char_limit, memory_enabled=memory_enabled,
                         user_profile_enabled=user_profile_enabled)
        self._settings = settings
        self._client = client
        self._scope_verified = False
        self._protected = False
        self._lock_path = settings.hermes_home / LOCK_RELATIVE

    # -- capability ---------------------------------------------------------

    def allows_unattended_maintenance(self) -> bool:
        """True only for a writable authority install that opted in to background writes.

        The store's writes are compare-and-swap on the authority revision, so an unattended
        background-review ``patch``/``remove`` can run through this store instead of being
        staged. ``memory.write_approval`` still stages anything the user gated.
        """
        return self._settings.auto_approve_background and self._settings.writable

    # -- client and scope ---------------------------------------------------

    def protected_proposal_mode(self) -> Optional[bool]:
        """Let the host route protected writes without a local approval queue."""
        try:
            self._authority(refresh=True)
        except Exception:  # Discovery failure is not proof of unprotected mode.
            return None
        return self._protected

    def _authority(self, *, refresh: bool = False):
        if self._client is None:
            self._client = build_authority_client(self._settings)
        if refresh or not self._scope_verified:
            health = self._client.health()  # exact engine, backend, scope and read-credential role
            self._indexed_browse = isinstance(health, dict) and health.get('browse_sources') is True
            protected = isinstance(health, dict) and health.get('protected_review') is True
            if self._protected and not protected:
                raise ValueError('previously protected authority stopped advertising protected review')
            self._protected = protected
            if protected and health.get('proposal_contract') != 'opensearch-memory-proposal-v1':
                raise ValueError('authority did not confirm the protected proposal contract')
            self._scope_verified = True
        return self._client

    # -- reads --------------------------------------------------------------

    def load_from_disk(self):
        """Fill the live entries and the frozen prompt snapshot from the authority.

        The historical interface name is kept because Hermes calls it; no disk file is
        read. A failure leaves the entries empty for this process and logs one warning —
        there is no file fallback, so a broken authority can never fork the profile.
        """
        from tools.hosted_tool_policy import host_feature_enabled

        if not host_feature_enabled("builtin_memory"):
            return
        try:
            managed, _ = self._scan_managed()
        except Exception as exc:  # noqa: BLE001 - never substitute a partial or local snapshot
            for target in SOURCE:
                self._set_entries(target, [])
                self._system_prompt_snapshot[target] = ""
            LOG.warning("Palimpsest authority memory unavailable (%s); no local fallback is used",
                        type(exc).__name__)
            return
        for target, source in SOURCE.items():
            rows = [row for row in managed if row["source"] == source]
            entries = list(dict.fromkeys(row["content"] for row in rows))
            if len(entries) != len(rows):
                LOG.warning(
                    "Palimpsest authority holds %d duplicate-content entries for %s; the "
                    "memory tool will refuse edits and removals until they are reconciled",
                    len(rows) - len(entries), target)
            self._set_entries(target, entries)
            self._system_prompt_snapshot[target] = self._render_block(
                target, [_snapshot_safe(entry) for entry in entries])

    def _scan_managed(self, target: Optional[str] = None) -> tuple[list[dict[str, Any]], int]:
        """Scan both targets once at load; mutations always rescan under the write lock."""
        client = self._authority()
        sources = list(SOURCE.values()) if target is None else [SOURCE[target]]
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        counts = None
        for offset in range(0, MAX_BROWSE_OFFSET + 1, BROWSE_LIMIT):
            arguments: dict[str, Any] = {"limit": BROWSE_LIMIT, "offset": offset}
            if self._indexed_browse:
                arguments['sources'] = sources
            page = client.call("memory_browse", arguments)
            results = page.get("results")
            if not isinstance(results, list) or len(results) > BROWSE_LIMIT:
                raise ValueError("invalid memory listing")
            if self._indexed_browse:
                scope, matched = page.get('scope_count'), page.get('matched_count')
                if (type(scope) is not int or type(matched) is not int or not 0 <= matched <= scope
                        or (counts is not None and counts != (scope, matched))
                        or len(results) != min(BROWSE_LIMIT, matched - offset)
                        or any(row.get('source') not in sources for row in results)):
                    raise ValueError('inconsistent indexed memory listing')
                counts = (scope, matched)
            for row in results:
                if (row.get('namespace') != self._settings.namespace
                        or row.get('workspace') != self._settings.workspace
                        or row.get('status') != 'active'):
                    raise ValueError('invalid managed memory scope or status')
                ident, content, revision = row.get("id"), row.get("content"), row.get("revision")
                if (not isinstance(ident, str) or not ident or not isinstance(content, str)
                        or not content or type(revision) is not int or revision < 1):
                    raise ValueError("invalid memory record")
                if ident in seen:
                    raise ValueError("memory listing shifted during pagination")
                seen.add(ident)
                if row.get("source") in sources:
                    rows.append(row)
            next_offset = page.get("next_offset")
            if next_offset is None:
                if counts is not None:
                    if len(seen) != counts[1]:
                        raise ValueError('truncated indexed listing')
                    return rows, counts[0]
                if offset == MAX_BROWSE_OFFSET and len(results) == BROWSE_LIMIT:
                    raise ValueError("memory library exceeds safe bounds")
                return rows, len(seen)
            if next_offset != offset + BROWSE_LIMIT:
                raise ValueError("invalid memory pagination")
        raise ValueError("memory library exceeds safe bounds")

    # -- writes -------------------------------------------------------------

    @contextmanager
    def _write_lock(self):
        """Exclusive cross-process write lock inside the profile (0600, no symlink)."""
        from tools import memory_tool as _mt  # fcntl/msvcrt live there and tests patch them

        fcntl, msvcrt = _mt.fcntl, _mt.msvcrt
        if fcntl is None and msvcrt is None:
            yield
            return
        from hermes_constants import mkdir_under_hermes_home

        mkdir_under_hermes_home(self._lock_path.parent)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        raw_fd = os.open(self._lock_path, flags, 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(raw_fd, 0o600)
            handle = os.fdopen(raw_fd, "r+")
        except Exception:
            os.close(raw_fd)
            raise
        with handle:
            def _flock(unlock: bool):
                if fcntl:
                    fcntl.flock(handle, fcntl.LOCK_UN if unlock else fcntl.LOCK_EX)
                else:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(),
                                   msvcrt.LK_UNLCK if unlock else msvcrt.LK_LOCK, 1)
            _flock(False)
            try:
                yield
            finally:
                try:
                    _flock(True)
                except OSError:
                    pass

    def _mutate(self, target: str, mutate: Callable, *, skip_drift: bool = False) -> dict[str, Any]:
        """Apply one closure result to the authority, or refuse without writing anything.

        Mirrors the host contract: ``mutate(entries, limit)`` returns
        ``(new_entries, message[, extra])`` or an error dict, which is passed through
        verbatim. The result is classified positionally, so a manual remove-plus-append
        cannot pose as an in-place correction; the authority accepts exactly one add, edit
        or removal per call, and anything larger is refused rather than queued or
        approximated.
        """
        from tools.hosted_tool_policy import host_feature_enabled

        if not host_feature_enabled("builtin_memory"):
            return {"success": False, "error": "Memory is not available to a hosted agent."}
        if target not in SOURCE:
            return {"success": False, "error": "Unknown memory target."}
        try:
            with self._write_lock():
                rows, scope_count = self._scan_managed(target)
                before: dict[str, dict[str, Any]] = {}
                ordered: list[str] = []
                for row in rows:
                    if row["content"] in before:
                        return {"success": False, "done": True,
                                "error": PREEXISTING_DUPLICATE_ERROR}
                    before[row["content"]] = row
                    ordered.append(row["content"])
                self._set_entries(target, list(ordered))
                FAILURE_CLASS.set("other")
                result = mutate(list(ordered), self._char_limit(target))
                if isinstance(result, dict):
                    return result
                if (not isinstance(result, (tuple, list)) or not result
                        or not isinstance(result[0], (list, tuple))):
                    return {"success": False, "done": True,
                            "error": "The memory change produced an unusable result."}
                new = list(result[0])
                message = result[1] if len(result) > 1 else None
                extra = dict(result[2]) if len(result) > 2 else {}
                if any(not isinstance(content, str) or not content for content in new):
                    return {"success": False, "done": True,
                            "error": "The memory change produced an unusable entry."}
                change = _classify_change(ordered, new)
                if change is None:
                    return {"success": False, "done": True, "error": ONE_CHANGE_ERROR}
                kind, index = change
                if kind == "insert":
                    # A full final page cannot distinguish an exact fit from truncation.
                    if scope_count >= MAX_BROWSE_OFFSET + BROWSE_LIMIT - 1:
                        return {"success": False, "done": True,
                                "error": "The authority browse window is full; remove an entry before adding one."}
                    added = new[index]
                    if added in before:
                        return {"success": False, "done": True, "error": EDIT_DUPLICATE_ERROR}
                    if scan_for_threats(added, scope="strict"):
                        return {"success": False, "done": True,
                                "error": "Unsafe memory content was not stored."}
                    if self._protected:
                        return self._propose_change(target, "add", added=added)
                    written = self._authority().call("memory_remember", {
                        "content": added, "source": SOURCE[target],
                        "category": CATEGORY[target], "request_id": uuid.uuid4().hex})
                    if (not isinstance(written, dict) or written.get("content") != added
                            or written.get("revision") != 1):
                        raise ValueError("memory creation was not confirmed")
                elif kind == "delete":
                    if self._protected:
                        return self._propose_change(target, "forget", row=before[ordered[index]])
                    self._apply_change(self._authority(), target,
                                       before[ordered[index]], None)
                elif kind == "replace":
                    corrected = new[index]
                    if corrected in before:  # another record already holds this content
                        return {"success": False, "done": True, "error": EDIT_DUPLICATE_ERROR}
                    if scan_for_threats(corrected, scope="strict"):
                        return {"success": False, "done": True,
                                "error": "Unsafe memory content was not stored."}
                    if self._protected:
                        return self._propose_change(target, "edit", added=corrected,
                                                    row=before[ordered[index]])
                    self._apply_change(self._authority(), target,
                                       before[ordered[index]], [corrected])
                # kind == "none": the closure changed nothing; report its own message.
                self._set_entries(target, new)
                return self._success_response(target, message, **extra)
        except Exception as exc:  # noqa: BLE001 - surfaces as "unconfirmed", never as a write
            LOG.warning("Palimpsest authority memory operation unavailable or unconfirmed (%s)",
                        type(exc).__name__)
            if self._protected:
                return {"success": False, "done": True, "applied": False,
                        "proposal_unconfirmed": True,
                        "error": ("Palimpsest could not confirm the protected proposal. No local "
                                  "memory was written. Check the authority's proposal queue; do not "
                                  "issue a new call to retry an uncertain submission.")}
            return {
                "success": False, "done": True,
                "error": ("Palimpsest could not confirm the memory operation; inspect the "
                          "library before retrying. No local memory file was written."),
            }

    def _propose_change(self, target: str, operation: str, *, added: Optional[str] = None,
                        row: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Submit one Hermes add/edit/forget as an exact protected proposal.

        No direct mutation is sent and no local memory file is written.  The
        proposer credential authenticates the actor/scope; the returned proposal
        is only applied after an independently authenticated reviewer previews
        and decides that exact intent, target, revision and content.
        """
        if operation not in ("add", "edit", "forget"):
            raise ValueError("unsupported memory proposal operation")
        source = SOURCE[target] if operation in ("add", "edit") else None
        content = added if operation in ("add", "edit") else None
        category = CATEGORY[target] if operation == "add" else None
        target_id = None
        expected_revision = None
        if operation in ("edit", "forget"):
            if not isinstance(row, dict):
                raise ValueError("memory proposal requires the exact authority record")
            target_id = row.get("id")
            expected_revision = row.get("revision")
            if (not isinstance(target_id, str) or not target_id
                    or type(expected_revision) is not int or expected_revision < 1):
                raise ValueError("memory proposal requires the exact authority revision")
        content_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest() if content is not None else None
        intent = (
            f"Hermes built-in {target} {operation} proposal"
            + (f" target={target_id} expected_revision={expected_revision}" if target_id else "")
            + (f" content_sha256={content_sha256}" if content_sha256 else "")
            + (f" source={source}" if source else "")
        )
        # The same host tool invocation may be redelivered after a crash. A new
        # invocation with identical text is not a retry; the server compares
        # the exact proposed payload separately under the same request ID.
        from tools.memory_tool import memory_write_invocation
        from tools.skill_provenance import get_current_write_origin

        invocation = memory_write_invocation.get()
        request_material = ['hermes-memory-invocation-v1', get_current_write_origin(),
                            invocation if invocation is not None else uuid.uuid4().hex]
        request_id = hashlib.sha256(json.dumps(
            request_material, ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        submitted = self._authority().call("memory_proposal_submit", {
            "operation": operation, "intent": intent, "request_id": request_id,
            "target": target_id, "expected_revision": expected_revision,
            "content": content, "source": source, "category": category,
        })
        if (not isinstance(submitted, dict)
                or not isinstance(submitted.get("proposal_id"), str)
                or not submitted["proposal_id"].startswith("proposal-")
                or submitted.get("operation") != operation
                or submitted.get("status") != "pending"
                or submitted.get("target") != target_id
                or submitted.get("namespace") != self._settings.namespace
                or submitted.get("workspace") != self._settings.workspace
                or submitted.get("source") != source
                or submitted.get("category") != category
                or submitted.get("intent") != intent
                or submitted.get("intent_sha256") != hashlib.sha256(intent.encode()).hexdigest()
                or submitted.get("content_sha256") != content_sha256
                or type(submitted.get("revision")) is not int or submitted["revision"] != 1
                or submitted.get("expected_revision") != (expected_revision or 0)):
            raise ValueError("memory proposal was not confirmed")
        response = self._success_response(
            target,
            (f"Palimpsest {operation} proposal is pending independent review. "
             "No memory change was applied."),
            proposal_submitted=True, applied=False, review_required=True,
            proposal_id=submitted["proposal_id"], proposal_operation=operation,
            proposal_status=submitted["status"], proposal_revision=submitted.get("revision"),
            proposal_sha256=submitted.get("proposal_sha256"),
            content_sha256=content_sha256, intent_sha256=submitted.get("intent_sha256"),
            expected_revision=expected_revision or 0,
            target_id=target_id)
        response['note'] = 'Proposal submitted for review. Do not reissue this change as a new tool call.'
        return response

    @staticmethod
    def _batch_shape_error(operations) -> Optional[dict[str, Any]]:
        """The one-operation-per-call refusal for a batch shape, or ``None`` when it fits."""
        if not isinstance(operations, list) or len(operations) != 1:
            return {"success": False, "done": True, "error": ONE_CHANGE_ERROR}
        return None

    def apply_batch(self, target: str, operations: list[dict[str, Any]]) -> dict[str, Any]:
        """Refuse a multi-operation batch before it can look like one guarded change.

        The host batch shape remains valid for a single change (a one-item list). More than
        one operation is several independent revision-guarded writes with no rollback, so it
        is refused rather than partially applied; the host echoes the one-op instruction.
        """
        refusal = self._batch_shape_error(operations)
        return refusal if refusal is not None else super().apply_batch(target, operations)

    def resolve_batch_entries(self, target: str, operations: list[dict[str, Any]]) -> dict[str, Any]:
        """Pin a single staged operation, or refuse a multi-op batch before it is staged.

        Hermes calls this for an explicit ``memory.write_approval`` before persisting the
        pending record. Refusing here keeps a batch the authority store cannot replay out
        of the approval queue, instead of reporting it as staged and failing at approve
        time. A one-item batch is resolved against the authority through ``_mutate``.
        """
        refusal = self._batch_shape_error(operations)
        return refusal if refusal is not None else super().resolve_batch_entries(target, operations)

    @staticmethod
    def _apply_change(client, target: str, row: dict[str, Any],
                      added: Optional[list[str]]) -> None:
        """Correct (edit) or forget one record under its inspected revision."""
        if added:
            written = client.call("memory_correct", {
                "id": row["id"], "content": added[0], "source": SOURCE[target],
                "expected_revision": row["revision"]})
            if (not isinstance(written, dict) or written.get("id") != row["id"]
                    or written.get("revision") != row["revision"] + 1
                    or written.get("content") != added[0]):
                raise ValueError("memory correction was not confirmed")
            return
        client.forget_with_receipt(row["id"], expected_revision=row["revision"],
                                   request_id=uuid.uuid4().hex)


def _snapshot_safe(entry: str) -> str:
    """Prompt-block form of an entry: a threat hit is replaced, the live list keeps it."""
    if not entry or entry.startswith("[BLOCKED:"):
        return entry
    findings = scan_for_threats(entry, scope="strict")
    if not findings:
        return entry
    LOG.warning("Memory entry from the Palimpsest authority blocked at load time: %s",
                ", ".join(findings))
    return (f"[BLOCKED: Palimpsest entry contained threat pattern(s): {', '.join(findings)}. "
            f"Removed from the system prompt; use memory(target=..., action=remove) to delete "
            f"the original.]")


__all__ = ["AuthorityConfigError", "AuthoritySettings", "PalimpsestMemoryStore",
           "authority_config_path", "build_authority_client", "load_authority_settings",
           "read_token_file", "ENTRY_DELIMITER"]
