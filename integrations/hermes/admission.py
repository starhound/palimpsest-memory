"""Prepare a clean Hermes checkout with the private-turn admission contract.

Palimpsest's cognition evidence tool needs the host to say, per turn, *who* a turn serves and that
the surface is a private, signed-in Webapp chat (``agent.private_turn_admission``). Upstream Hermes
at the pinned revision has no such API, so this repository ships the host extension as a reviewed
patch. Like :mod:`integrations.hermes.patch`, preparation only touches a clean checkout the caller
selected, at exactly the supported revision; it never edits a running installation in place.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from .patch import HermesPatchError, _exact_prepared_state, _git, _patch_paths

#: The Hermes revision the admission patch was written, applied and tested against.
ADMISSION_BASE = '064c0c9df2d1df27a813b5978bcd11fd757dcb2d'
ADMISSION_PATCH = Path(__file__).parent / 'data' / 'hermes-private-turn-admission-064c0c9d.patch'
#: Exactly the host files the patch may add or change.
ADMISSION_PATHS = frozenset({
    'agent/private_turn_admission.py',
    'tui_gateway/private_turn_admission.py',
    'tui_gateway/prompt_turn.py',
    'agent/tool_executor.py',
    'agent/inline_tool_executors.py',
})
#: The second, additive patch: carries a verified dashboard login across the gateway relay. It amends a file
#: the base patch creates, so it applies only after the base.
RELAY_PATCH = Path(__file__).parent / 'data' / 'hermes-private-relay-064c0c9d.patch'
RELAY_PATHS = frozenset({
    'gateway/relayed_login.py',
    'gateway/run_api.py',
    'gateway/run_bootstrap.py',
    'gateway/runtime_bootstrap.py',
    'hermes_cli/relayed_login.py',
    'hermes_cli/web_server_session_relay.py',
    'tui_gateway/private_turn_admission.py',
})


def _patch_names(patch: Path) -> set[str]:
    try:
        text = patch.read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        raise HermesPatchError('A packaged Hermes patch could not be read.') from None
    return _patch_paths(text) | {line[len('+++ b/'):] for line in text.splitlines() if line.startswith('+++ b/')}


def _exact_sequence(source: Path, patches: list[str]) -> bool:
    """Whether the worktree is exactly the pinned base with *patches* applied in order."""
    with tempfile.TemporaryDirectory(prefix='palimpsest-hermes-verify-') as temporary:
        env = {'GIT_INDEX_FILE': str(Path(temporary) / 'index')}
        if _git(source, 'read-tree', 'HEAD', env=env).returncode:
            return False
        for patch in patches:
            if _git(source, 'apply', '--cached', patch, env=env).returncode:
                return False
        _git(source, 'update-index', '-q', '--refresh', env=env)
        changed = _git(source, 'diff-files', '--name-only', env=env)
        untracked = _git(source, 'ls-files', '--others', '--exclude-standard', env=env)
        return not (changed.returncode or changed.stdout.strip() or untracked.returncode or untracked.stdout.strip())


def _prepare_relay_host(source: Path, check: bool) -> dict:
    """Base then relay patch, in that order, on a clean (or exactly base-prepared) pinned checkout."""
    if not RELAY_PATCH.is_file() or _patch_names(RELAY_PATCH) != RELAY_PATHS:
        raise HermesPatchError('The packaged relay patch is missing or names unexpected files; refusing to apply it.')
    base, relay = str(ADMISSION_PATCH.resolve()), str(RELAY_PATCH.resolve())
    result = {'ok': True, 'applied': False, 'already_prepared': False, 'relay': True,
              'source': str(source), 'base': ADMISSION_BASE}
    if _exact_sequence(source, [base, relay]):
        return {**result, 'already_prepared': True}
    if _exact_sequence(source, [base]):
        todo = [relay]
    elif not _git(source, 'status', '--porcelain=v1', '--untracked-files=all').stdout.strip():
        todo = [base, relay]
    else:
        raise HermesPatchError('Refusing to modify a Hermes checkout with local changes. '
                               'Use a separate clean checkout.')
    # Dry run both steps in a throwaway index first so a refusal leaves the checkout untouched.
    with tempfile.TemporaryDirectory(prefix='palimpsest-hermes-verify-') as temporary:
        env = {'GIT_INDEX_FILE': str(Path(temporary) / 'index')}
        if _git(source, 'read-tree', 'HEAD', env=env).returncode:
            raise HermesPatchError('Git could not inspect the selected Hermes checkout.')
        for patch in (base, relay):
            if _git(source, 'apply', '--cached', patch, env=env).returncode:
                raise HermesPatchError('The packaged Hermes patches did not apply in order; no changes were made.')
    if not check:
        for patch in todo:
            if _git(source, 'apply', patch).returncode:
                raise HermesPatchError('Git could not apply a packaged Hermes patch; inspect the selected '
                                       'checkout before retrying.')
        if not _exact_sequence(source, [base, relay]):
            raise HermesPatchError('The Hermes patches did not pass post-apply verification.')
        result['applied'] = True
    return result


def prepare_admission_host(source: Path, *, check: bool = False, relay: bool = False) -> dict:
    """Apply (or, with ``check``, only verify) the admission patch to a clean pinned checkout.

    ``relay=True`` applies the base patch and then the additive relay patch, in that order.
    """
    source = Path(source).resolve()
    if not source.is_dir() or not ADMISSION_PATCH.is_file():
        raise HermesPatchError('The Hermes checkout or the packaged admission patch is missing.')
    root = _git(source, 'rev-parse', '--show-toplevel')
    head = _git(source, 'rev-parse', '--verify', 'HEAD^{commit}')
    if root.returncode or Path(root.stdout.strip()).resolve() != source or head.returncode:
        raise HermesPatchError('Choose the root of a Hermes Git checkout.')
    if head.stdout.strip() != ADMISSION_BASE:
        raise HermesPatchError(
            f'The admission patch requires clean Hermes source at {ADMISSION_BASE}; no changes were made.')
    try:
        text = ADMISSION_PATCH.read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        raise HermesPatchError('The packaged admission patch could not be read.') from None
    names = {path for path in _patch_paths(text)}
    names |= {line[len('+++ b/'):] for line in text.splitlines() if line.startswith('+++ b/')}
    if names != ADMISSION_PATHS:
        raise HermesPatchError('The packaged admission patch names unexpected files; refusing to apply it.')
    if relay:
        return _prepare_relay_host(source, check)
    patch = str(ADMISSION_PATCH.resolve())
    if not _git(source, 'apply', '--check', '--reverse', patch).returncode:
        if not _exact_prepared_state(source, patch):
            raise HermesPatchError('Refusing to modify a Hermes checkout with local changes. '
                                   'Use a separate clean checkout.')
        return {'ok': True, 'already_prepared': True, 'applied': False,
                'source': str(source), 'base': ADMISSION_BASE}
    state = _git(source, 'status', '--porcelain=v1', '--untracked-files=all')
    if state.returncode or state.stdout.strip():
        raise HermesPatchError('Refusing to modify a Hermes checkout with local changes. '
                               'Use a separate clean checkout.')
    if _git(source, 'apply', '--check', patch).returncode:
        raise HermesPatchError('The packaged admission patch did not apply cleanly; no changes were made.')
    if not check:
        if _git(source, 'apply', patch).returncode:
            raise HermesPatchError('Git could not apply the admission patch; inspect the selected '
                                   'checkout before retrying.')
        if _git(source, 'apply', '--check', '--reverse', patch).returncode:
            raise HermesPatchError('The admission patch did not pass post-apply verification.')
    return {'ok': True, 'already_prepared': False, 'applied': not check,
            'source': str(source), 'base': ADMISSION_BASE}
