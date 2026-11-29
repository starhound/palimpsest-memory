"""Prepare an explicitly selected Hermes source checkout for native providers."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path


class HermesPatchError(RuntimeError):
    """Source preparation refused without silently modifying the checkout."""


HERMES_BASE = 'a428f5344f777ccafe389c79d5b09384abef1437'
PATCH = Path(__file__).parent / 'data' / 'hermes-memory-provider-store-a428f534.patch'


def _git(source: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    if env:
        environment.update(env)
    try:
        return subprocess.run(['git', '-C', str(source), *args], env=environment, check=False,
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise HermesPatchError('Git could not inspect or prepare the selected Hermes checkout.') from None


def _patch_paths(patch_text: str) -> set[str]:
    """Return the tracked paths the packaged patch touches (its ``a/`` / ``b/`` names)."""
    paths = set()
    for line in patch_text.splitlines():
        if line.startswith('--- a/'):
            paths.add(line[len('--- a/'):].split('\t', 1)[0])
        elif line.startswith('+++ b/'):
            paths.add(line[len('+++ b/'):].split('\t', 1)[0])
    return paths


def _exact_prepared_state(source: Path, patch: str) -> bool:
    """Whether the worktree is *exactly* the pinned base with the patch applied.

    ``git apply --check --reverse`` only proves that the patched hunks can be
    reversed; unrelated edits elsewhere in the tree (or extra lines in a patched
    file outside the hunk) still pass it. Build the expected ``base + patch``
    blobs in a throwaway index, then require the worktree's diff against that
    index to be empty and nothing to be untracked.
    """
    with tempfile.TemporaryDirectory(prefix='palimpsest-hermes-verify-') as temporary:
        env = {'GIT_INDEX_FILE': str(Path(temporary) / 'index')}
        if _git(source, 'read-tree', 'HEAD', env=env).returncode:
            return False
        if _git(source, 'apply', '--cached', patch, env=env).returncode:
            return False
        # Freshly written index entries carry no stat data; refresh them so
        # diff-files compares content rather than reporting every file changed.
        _git(source, 'update-index', '-q', '--refresh', env=env)
        changed = _git(source, 'diff-files', '--name-only', env=env)
        if changed.returncode or changed.stdout.strip():
            return False
        untracked = _git(source, 'ls-files', '--others', '--exclude-standard', env=env)
        if untracked.returncode or untracked.stdout.strip():
            return False
    return True


def prepare_hermes(source: Path, *, check: bool = False) -> dict:
    """Only touch a clean, caller-selected checkout at the supported upstream SHA."""
    source = source.resolve()
    if not source.is_dir() or not PATCH.is_file():
        raise HermesPatchError('The Hermes checkout or the packaged compatibility patch is missing.')
    root = _git(source, 'rev-parse', '--show-toplevel')
    head = _git(source, 'rev-parse', '--verify', 'HEAD^{commit}')
    if root.returncode or Path(root.stdout.strip()).resolve() != source or head.returncode:
        raise HermesPatchError('Choose the root of a Hermes Git checkout.')
    if head.stdout.strip() != HERMES_BASE:
        raise HermesPatchError(f'The compatibility patch requires clean Hermes source at {HERMES_BASE}; no changes were made.')
    try:
        patch_text = PATCH.read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        raise HermesPatchError('The packaged compatibility patch could not be read.') from None
    paths = _patch_paths(patch_text)
    if not paths:
        raise HermesPatchError('The packaged compatibility patch does not name any source files.')
    patch = str(PATCH.resolve())
    verified = _git(source, 'apply', '--check', '--reverse', patch)
    if not verified.returncode:
        if not _exact_prepared_state(source, patch):
            raise HermesPatchError('Refusing to modify a Hermes checkout with local changes. Use a separate clean checkout.')
        return {'ok': True, 'already_prepared': True, 'applied': False,
                'source': str(source), 'base': HERMES_BASE}
    state = _git(source, 'status', '--porcelain=v1', '--untracked-files=all')
    if state.returncode or state.stdout.strip():
        raise HermesPatchError('Refusing to modify a Hermes checkout with local changes. Use a separate clean checkout.')
    planned = _git(source, 'apply', '--check', patch)
    if planned.returncode:
        raise HermesPatchError('The packaged patch did not apply cleanly; no changes were made.')
    if not check:
        applied = _git(source, 'apply', patch)
        if applied.returncode:
            raise HermesPatchError('Git could not apply the compatibility patch; inspect the selected checkout before retrying.')
        if _git(source, 'apply', '--check', '--reverse', patch).returncode:
            raise HermesPatchError('The compatibility patch did not pass post-apply verification.')
    return {'ok': True, 'already_prepared': False, 'applied': not check,
            'source': str(source), 'base': HERMES_BASE}