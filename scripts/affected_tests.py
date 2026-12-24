"""PR test selection. Unknown inputs always retain exhaustive discovery."""
from __future__ import annotations
import ast
import re
import subprocess
from collections import defaultdict
from pathlib import Path

from scripts.pr_lanes import ALL, affected

# Non-import edges: plugin payloads, subprocess entry points and browser fixtures.
MAPPINGS = {
    'integrations/codex/': ('codex_plugin',),
    'examples/hermes-pal-cog/': ('example_pal_cog',),
    'integrations/hermes/ui/': ('hermes_ui_insights_api', 'hermes_ui_insights_render', 'hermes_ui_port'),
    'integrations/hermes/plugin/': ('hermes_*',),
    'integrations/openclaw/': ('openclaw_*', 'coding_installer'),
    'integrations/claude_code/': ('coding_installer', 'release_contract'),
    'integrations/opencode/': ('coding_installer',),
    'ui/src/': ('local_ui*', 'authority_viewer', 'atlas_representations'),
    'adapters/local_ui_assets/': ('local_ui*', 'authority_viewer'),
    'palimpsest/domains/cognition/cog_': ('cognition*', 'example_pal_cog'),
    'palimpsest/domains/opensearch/conflict_resolution.py': ('conflict_*', 'opensearch_authority*'),
    'palimpsest/domains/operations/admin_settings.py': ('admin_settings*', 'local_ui*'),
    'palimpsest/domains/vectors/mongo_vector_backend.py': ('mongo_*',),
    'palimpsest/domains/vectors/weaviate_vector_backend.py': ('weaviate_*',),
    'palimpsest/domains/knowledge/google_source_oauth.py': ('google_*', 'source_account*'),
    'palimpsest/domains/knowledge/microsoft_source_oauth.py': ('microsoft_*', 'source_account*'),
}


def _full(reason):
    return {'mode': 'full', 'tests': [], 'reason': reason}


def _subset(tests):
    return {'mode': 'subset', 'tests': sorted(tests), 'reason': 'affected modules'} if tests else _full('empty selection')


def classify_paths(paths):
    tests = set()
    for entry in paths:
        status, path = entry.split('\t', 1) if '\t' in entry else ('M', entry)
        if status not in {'A', 'M'}:
            return _full('non-add/modify change')
        if re.fullmatch(r'tests/test_\w+\.py', path):
            tests.add('tests.' + Path(path).stem)
        elif affected(path) == {'docs'}:
            tests.add('tests.test_docs_reference')
        elif affected(path) == {'browser'}:
            tests.add('tests.test_ci_browser_scope')
        else:
            return _full('unmapped change')
    return _subset(tests)


def _module(path):
    return '.'.join(Path(path).with_suffix('').parts).removesuffix('.__init__')


def _graph(root, files):
    # Parse, never import, the checkout's compatibility map and source files.
    aliases = {}
    init = root / 'palimpsest/__init__.py'
    if init.is_file():
        for node in ast.parse(init.read_bytes()).body:
            if isinstance(node, ast.Assign) and any(getattr(t, 'id', '') == '_DOMAIN_MODULES' for t in node.targets):
                aliases = {'palimpsest.' + k: 'palimpsest.' + v for k, v in ast.literal_eval(node.value).items()}
    known = {_module(p) for p in files}
    reverse = defaultdict(set)
    for path in files:
        if path == 'palimpsest/__init__.py':
            continue
        module = _module(path)
        package = module if path.endswith('/__init__.py') else module.rpartition('.')[0]
        def record(name):
            name = aliases.get(name, name)
            if name in known:
                reverse[name].add(module)
        for node in ast.walk(ast.parse((root / path).read_bytes())):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    record(alias.name)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ''
                if node.level:
                    parts = package.split('.')
                    base = '.'.join(parts[:len(parts)-node.level+1] + ([base] if base else []))
                record(base)
                for alias in node.names:
                    record(base + '.' + alias.name)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                for name in re.findall(r'(?:palimpsest|adapters|scripts|evaluation|integrations)[./][\w./]+', node.value):
                    name = name.replace('/', '.').removesuffix('.py')
                    while '.' in name:
                        record(name)
                        name = name.rpartition('.')[0]
    return reverse


def select_affected_tests(base_sha, head_sha, *, cwd=None):
    if not all(re.fullmatch('[a-f0-9]{40}', s) for s in (base_sha, head_sha)):
        return _full('invalid revision')
    root = Path(cwd or Path.cwd()).resolve()
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=root, stderr=subprocess.DEVNULL, timeout=20).decode()
    try:
        base = git('merge-base', base_sha, head_sha).strip()
        fields = git('diff', '--no-renames', '--name-status', '-z', base, head_sha, '--').split('\0')
        if fields.pop() or len(fields) % 2 or any(s not in {'A', 'M'} for s in fields[::2]):
            return _full('deleted, moved or invalid path')
        paths = fields[1::2]
        if not paths or len(paths) > 40:
            return _full('empty or broad diff')
        tests, sources = set(), set()
        for path in paths:
            direct = classify_paths([path])
            if direct['mode'] == 'subset':
                tests.update(direct['tests'])
                continue
            if affected(path) == ALL or path.endswith('/__init__.py'):
                return _full('shared or unknown input')
            mapped = False
            for prefix, patterns in MAPPINGS.items():
                if path.startswith(prefix):
                    if prefix.endswith('/cog_'):
                        patterns = (*patterns, Path(path).stem + '*')
                    for pattern in patterns:
                        hits = list((root / 'tests').glob('test_' + pattern + '.py'))
                        if not hits:
                            return _full('missing mapped tests')
                        tests.update('tests.' + p.stem for p in hits)
                    mapped = True
            # Leaf handlers are reached through broad dispatchers. Follow their
            # reviewed contract suites instead of treating every dispatcher
            # caller as exercising every action.
            if mapped and path in {
                'palimpsest/domains/cognition/cog_practice.py',
                'palimpsest/domains/cognition/cog_episodes.py',
                'palimpsest/domains/cognition/cog_timeline.py',
                'palimpsest/domains/cognition/cog_token.py',
                'palimpsest/domains/opensearch/conflict_resolution.py',
            }:
                continue
            if path.endswith('.py') and not path.startswith(('integrations/', 'examples/')):
                sources.add(_module(path))
            elif not mapped:
                return _full('unmapped non-Python input')
        if sources:
            files = [p for p in git('ls-files', '-z', '--', '*.py').split('\0') if p]
            graph = _graph(root, files)
            for source in sources:
                seen, todo, reached = set(), [source], set()
                while todo:
                    name = todo.pop()
                    if name in seen:
                        continue
                    seen.add(name)
                    if re.fullmatch(r'tests\.test_\w+', name):
                        reached.add(name)
                    todo.extend(graph[name] - seen)
                if not reached and not any(source == _module(p) and any(p.startswith(k) for k in MAPPINGS) for p in paths):
                    return _full('no static consumers')
                tests.update(reached)
        return _subset(tests) | {'merge_base': base}
    except (OSError, subprocess.SubprocessError, SyntaxError, ValueError, TypeError, RecursionError):
        return _full('diff or source graph unavailable')
