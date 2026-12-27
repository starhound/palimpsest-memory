"""Prepare a clean Hermes checkout with the private-turn admission contract.

Palimpsest's cognition evidence tool needs the host to say, per turn, *who* a turn serves and that
the surface is a private, signed-in Webapp chat (``agent.private_turn_admission``). Upstream Hermes
at the supported revisions has no such API, so this repository ships the host extension as reviewed
patches, one pair per supported revision (see :data:`REVISIONS`). Like :mod:`integrations.hermes.patch`,
preparation only touches a clean checkout the caller selected, at exactly a supported revision; it never
edits a running installation in place, and it refuses every other revision by name.

A checkout is "at" a revision when its ``HEAD`` commit is the pinned commit, or when its ``HEAD`` tree is
byte-identical to the pinned commit's tree (a re-committed ``git archive`` of it). Local changes in the
tracked tree, and *any* untracked file, make a checkout something other than the pin: preparation refuses
it, so a live installation with local overlay files is never patched in place.
"""
from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path

from .patch import HermesPatchError, _exact_prepared_state, _git, _patch_paths

_DATA = Path(__file__).parent / 'data'

#: Exactly the host files the base patch may add or change (the same set at every revision).
ADMISSION_PATHS = frozenset({
    'agent/private_turn_admission.py',
    'tui_gateway/private_turn_admission.py',
    'tui_gateway/prompt_turn.py',
    'agent/tool_executor.py',
    'agent/inline_tool_executors.py',
})
#: Added only on the v1.1.1 pin: correlate a local FIFO claim to the submitting browser transport.
QUEUED_ADMISSION_PATHS = frozenset({
    'gateway/local_turn_admission.py',
    'gateway/session_controls.py',
    'gateway/session_authority.py',
    'gateway/session_ingress.py',
    'gateway/run_turn_runner.py',
})
#: The second, additive patch: carries a verified dashboard login across the gateway relay. It amends a file
#: the base patch creates, so it applies only after the base.
RELAY_PATHS = frozenset({
    'gateway/relayed_login.py',
    'gateway/run_api.py',
    'gateway/run_bootstrap.py',
    'gateway/runtime_bootstrap.py',
    'hermes_cli/relayed_login.py',
    'hermes_cli/web_server_session_relay.py',
    'tui_gateway/private_turn_admission.py',
})


@dataclass(frozen=True)
class HermesRevision:
    """One supported Hermes revision and the patch pair written, applied and tested against it."""

    commit: str
    tree: str
    base_patch: Path
    relay_patch: Path


REVISIONS: dict[str, HermesRevision] = {revision.commit: revision for revision in (
    HermesRevision(
        commit='064c0c9df2d1df27a813b5978bcd11fd757dcb2d',
        tree='cafe8345752c572fa74e948fd2df5e61d61eed22',
        base_patch=_DATA / 'hermes-private-turn-admission-064c0c9d.patch',
        relay_patch=_DATA / 'hermes-private-relay-064c0c9d.patch'),
    # v1.1.1 plus carried commits. Its tracked tree is what the patches apply to; the untracked room and
    # memory-store overlay files of a live installation are not part of the pin.
    HermesRevision(
        commit='4f19896848cf7d09d934ec99c12f1c2e6c7de6ec',
        tree='7855a0fa8d9dd1c9bf3c375fcc4838068df1daf3',
        base_patch=_DATA / 'hermes-private-turn-admission-4f198968.patch',
        relay_patch=_DATA / 'hermes-private-relay-4f198968.patch'),
)}

#: The original revision's names, kept for callers that predate the table.
ADMISSION_BASE = '064c0c9df2d1df27a813b5978bcd11fd757dcb2d'
ADMISSION_PATCH = REVISIONS[ADMISSION_BASE].base_patch
RELAY_PATCH = REVISIONS[ADMISSION_BASE].relay_patch


def _base_paths(revision: HermesRevision) -> frozenset[str]:
    """Paths intentionally carried by each independently pinned host patch."""
    if revision.commit == '4f19896848cf7d09d934ec99c12f1c2e6c7de6ec':
        return ADMISSION_PATHS | QUEUED_ADMISSION_PATHS
    return ADMISSION_PATHS


def revision_of(source: Path) -> HermesRevision:
    """The supported revision *source* is exactly at, else a refusal naming every supported one."""
    source = Path(source).resolve()
    if not source.is_dir():
        raise HermesPatchError('The Hermes checkout or the packaged admission patch is missing.')
    root = _git(source, 'rev-parse', '--show-toplevel')
    head = _git(source, 'rev-parse', '--verify', 'HEAD^{commit}')
    tree = _git(source, 'rev-parse', '--verify', 'HEAD^{tree}')
    if root.returncode or Path(root.stdout.strip()).resolve() != source or head.returncode or tree.returncode:
        raise HermesPatchError('Choose the root of a Hermes Git checkout.')
    commit, tree_id = head.stdout.strip(), tree.stdout.strip()
    revision = REVISIONS.get(commit)
    if revision is None:
        revision = next((r for r in REVISIONS.values() if r.tree == tree_id), None)
    if revision is None:
        supported = ', '.join(sorted(REVISIONS))
        raise HermesPatchError(
            f'The admission patch requires clean Hermes source at a supported revision ({supported}); '
            f'this checkout is at {commit}. No changes were made.')
    return revision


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


DASHBOARD_PATHS = frozenset({
    'hermes_cli/dashboard_auth/routes.py', 'hermes_cli/private_dashboard_login.py',
    'hermes_cli/relayed_login.py', 'hermes_cli/web_routers/chat_ws.py',
    'hermes_cli/web_routers/webapp.py', 'hermes_cli/web_server_chat.py',
    'hermes_cli/web_server_session_relay.py',
})


def relay_sequence(revision: HermesRevision) -> list[Path]:
    patches = [revision.relay_patch]
    if revision.commit == '4f19896848cf7d09d934ec99c12f1c2e6c7de6ec':
        dashboard = _DATA / 'hermes-private-dashboard-4f198968.patch'
        if not dashboard.is_file() or _patch_names(dashboard) != DASHBOARD_PATHS:
            raise HermesPatchError('Missing or unexpected dashboard patch paths.')
        patches.append(dashboard)
    return patches


def _prepare_relay_host(source: Path, check: bool, revision: HermesRevision) -> dict:
    """Base then relay patch, in that order, on a clean (or exactly base-prepared) pinned checkout."""
    if not revision.relay_patch.is_file() or _patch_names(revision.relay_patch) != RELAY_PATHS:
        raise HermesPatchError('The packaged relay patch is missing or names unexpected files; refusing to apply it.')
    base = str(revision.base_patch.resolve())
    relay = [str(p.resolve()) for p in relay_sequence(revision)]
    result = {'ok': True, 'applied': False, 'already_prepared': False, 'relay': True,
              'source': str(source), 'base': revision.commit}
    if _exact_sequence(source, [base, *relay]):
        return {**result, 'already_prepared': True}
    if _exact_sequence(source, [base]):
        todo = relay
    elif not _git(source, 'status', '--porcelain=v1', '--untracked-files=all').stdout.strip():
        todo = [base, *relay]
    else:
        raise HermesPatchError('Refusing to modify a Hermes checkout with local changes. '
                               'Use a separate clean checkout.')
    # Dry run both steps in a throwaway index first so a refusal leaves the checkout untouched.
    with tempfile.TemporaryDirectory(prefix='palimpsest-hermes-verify-') as temporary:
        env = {'GIT_INDEX_FILE': str(Path(temporary) / 'index')}
        if _git(source, 'read-tree', 'HEAD', env=env).returncode:
            raise HermesPatchError('Git could not inspect the selected Hermes checkout.')
        for patch in (base, *relay):
            if _git(source, 'apply', '--cached', patch, env=env).returncode:
                raise HermesPatchError('The packaged Hermes patches did not apply in order; no changes were made.')
    if not check:
        for patch in todo:
            if _git(source, 'apply', patch).returncode:
                raise HermesPatchError('Git could not apply a packaged Hermes patch; inspect the selected '
                                       'checkout before retrying.')
        if not _exact_sequence(source, [base, *relay]):
            raise HermesPatchError('The Hermes patches did not pass post-apply verification.')
        result['applied'] = True
    return result


def prepare_admission_host(source: Path, *, check: bool = False, relay: bool = False) -> dict:
    """Apply (or, with ``check``, only verify) the admission patch to a clean pinned checkout.

    The patch pair is chosen by the checkout's own revision (:data:`REVISIONS`); an unknown revision is
    refused before anything is read from the patches. ``relay=True`` applies the base patch and then the
    additive relay patch, in that order.
    """
    source = Path(source).resolve()
    revision = revision_of(source)
    if not revision.base_patch.is_file():
        raise HermesPatchError('The Hermes checkout or the packaged admission patch is missing.')
    if _patch_names(revision.base_patch) != _base_paths(revision):
        raise HermesPatchError('The packaged admission patch names unexpected files; refusing to apply it.')
    if relay:
        return _prepare_relay_host(source, check, revision)
    patch = str(revision.base_patch.resolve())
    if not _git(source, 'apply', '--check', '--reverse', patch).returncode:
        if not _exact_prepared_state(source, patch):
            raise HermesPatchError('Refusing to modify a Hermes checkout with local changes. '
                                   'Use a separate clean checkout.')
        return {'ok': True, 'already_prepared': True, 'applied': False,
                'source': str(source), 'base': revision.commit}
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
            'source': str(source), 'base': revision.commit}
