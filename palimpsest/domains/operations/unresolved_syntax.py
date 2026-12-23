"""Optional bounded syntax observations; never runtime target/cause inference."""
import importlib
import json
import os
import re
import time
from bisect import bisect_right
from contextlib import ExitStack
from pathlib import PurePosixPath

MAX_SYNTAX_BYTES = 65536
MAX_SYNTAX_NODES = 4096


def syntax_details(data, path, language, *, deadline):
    """Return computed-call, relative-import and package-import spans, or abstain.

    The native parser is byte-bounded, not preemptible. Check the shared deadline
    before and after it and during the bounded walk; never return partial proof.
    """
    if (language not in {'javascript', 'typescript'} or
            len(data) > MAX_SYNTAX_BYTES or time.monotonic() >= deadline):
        return set(), set(), set()
    try:
        from tree_sitter import Language, Parser
        module = importlib.import_module('tree_sitter_' + language)
        capsule = (module.language_tsx() if language == 'typescript' and path.endswith('.tsx')
                   else module.language_typescript() if language == 'typescript'
                   else module.language())
        tree = Parser(Language(capsule)).parse(data)
        if tree.root_node.has_error or time.monotonic() >= deadline:
            return set(), set(), set()
        line_starts = [0] + [i + 1 for i, byte in enumerate(data) if byte == 10]
        pending = [tree.root_node]
        visited = 0
        found = set()
        imports = set()
        packages = set()
        identifiers = set()
        while pending:
            visited += 1
            if visited > MAX_SYNTAX_NODES or time.monotonic() >= deadline:
                return set(), set(), set()
            node = pending.pop()
            if node.type == 'identifier':
                identifiers.add((bisect_right(line_starts, node.start_byte),
                                 data[node.start_byte:node.end_byte].decode('utf-8')))
            if node.type == 'call_expression':
                function = node.child_by_field_name('function')
                if function is not None and function.type == 'subscript_expression':
                    found.add((bisect_right(line_starts, node.start_byte),
                               data[function.start_byte:function.end_byte].decode('utf-8')))
            if node.type == 'import_statement':
                source = node.child_by_field_name('source')
                if source is not None and source.type == 'string':
                    literal = data[source.start_byte:source.end_byte]
                    # Escapes, aliases, extension guessing and parent traversal abstain.
                    target = literal[1:-1].decode('utf-8')
                    if (literal[:1] in {b"'", b'"'} and literal[-1:] == literal[:1]
                            and package_name(target) is not None):
                        packages.add((bisect_right(line_starts, node.start_byte), target))
                    if (literal[:1] in {b"'", b'"'} and literal[-1:] == literal[:1]
                            and len(target) <= 512
                            and re.fullmatch(r'\./[A-Za-z0-9_./-]+\.(?:js|jsx|ts|tsx|mjs|cjs)', target)
                            and all(part not in {'', '.', '..'} for part in target[2:].split('/'))
                            and len(target[2:].split('/')) <= 16):
                        imports.add((bisect_right(line_starts, node.start_byte), target))
            # Avoid allocating an unbounded list of children before enforcing cap.
            if len(pending) + node.named_child_count > MAX_SYNTAX_NODES - visited:
                return set(), set(), set()
            pending.extend(node.named_children)
        return found, imports, packages - identifiers
    except Exception:
        # Optional parser/version/encoding failures cannot break safe inventory.
        return set(), set(), set()


def syntax_observations(data, path, language, *, deadline):
    """Compatibility pair for computed-call and exact relative-import observations."""
    return syntax_details(data, path, language, deadline=deadline)[:2]


def package_name(target):
    """Conservative npm-shaped static specifier, not resolution or installation."""
    if not isinstance(target, str) or len(target) > 512:
        return None
    parts = target.split('/')
    if len(parts) > 16 or any(p in {'', '.', '..'} for p in parts):
        return None
    if target.startswith('@'):
        if len(parts) < 2 or not re.fullmatch(r'@[a-z0-9][a-z0-9._-]*', parts[0]):
            return None
        name = '/'.join(parts[:2])
        remaining = parts[1:]
    else:
        name = parts[0]
        remaining = parts
    if len(name) > 214 or not all(re.fullmatch(r'[a-z0-9][a-z0-9._-]*', p) for p in remaining):
        return None
    return name


def declared_packages(data, *, deadline):
    """Read bounded unambiguous root declarations; never execute package tools."""
    if len(data) > 16384 or time.monotonic() >= deadline:
        return {}
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('ambiguous manifest')
            result[key] = value
        return result
    try:
        manifest = json.loads(data, object_pairs_hook=unique)
        if not isinstance(manifest, dict):
            return {}
        found = {}
        versions = {}
        conflicts = set()
        for section in ('dependencies', 'devDependencies', 'peerDependencies', 'optionalDependencies'):
            entries = manifest.get(section, {})
            if not isinstance(entries, dict) or len(entries) > 128:
                return {}
            for name, version in entries.items():
                if name in versions and version != versions[name]:
                    conflicts.add(name)
                versions[name] = version
                if (package_name(name) == name and name != manifest.get('name')
                        and isinstance(version, str)
                        and re.fullmatch(r'(?:\*|[~^]?[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?)', version)):
                    found.setdefault(name, section)
        return {name: section for name, section in found.items() if name not in conflicts} if time.monotonic() < deadline else {}
    except (ValueError, UnicodeError, RecursionError):
        return {}


def computed_calls(data, path, language, *, deadline):
    """Compatibility entry point for bounded computed-call observations."""
    return syntax_observations(data, path, language, deadline=deadline)[0]


def exact_import_missing(root, source_path, target, *, deadline):
    """Observe exact local-file absence without following any symlink.

    ENOENT alone is evidence. Refused traversal, non-directories, permission
    failures and deadline exhaustion are unknown, not missing. Directory handles
    pin traversal, not an atomic repository snapshot or runtime-loader result.
    """
    if time.monotonic() >= deadline:
        return None
    root_path = PurePosixPath(root)
    source = PurePosixPath(source_path)
    if (not root_path.is_absolute() or source.is_absolute() or '..' in source.parts
            or not isinstance(target, str) or len(target) > 512
            or not re.fullmatch(r'\./[A-Za-z0-9_./-]+\.(?:js|jsx|ts|tsx|mjs|cjs)', target)
            or any(p in {'', '.', '..'} for p in target[2:].split('/'))
            or len(target[2:].split('/')) > 16):
        return None
    relative = source.parent / target[2:]
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with ExitStack() as handles:
            directory = os.open(root_path.anchor, flags)
            handles.callback(os.close, directory)
            # Missing repository ancestry is not proof of a missing import.
            for part in root_path.parts[1:]:
                directory = os.open(part, flags, dir_fd=directory)
                handles.callback(os.close, directory)
            try:
                for part in relative.parts[:-1]:
                    if time.monotonic() >= deadline:
                        return None
                    directory = os.open(part, flags, dir_fd=directory)
                    handles.callback(os.close, directory)
                os.stat(relative.name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return str(relative) if time.monotonic() < deadline else None
    except OSError:
        return None
    return None
