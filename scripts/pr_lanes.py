"""Route PR jobs from the tested merge tree. No third-party dependencies."""
import os
import re
import subprocess
import sys

ALL = frozenset('core live browser docs hermes smoke benchmark isolation evaluation'.split())


def affected(path):
    if path in {'README.md', 'CONTRIBUTING.md', 'CHANGELOG.md', 'mkdocs.yml'} or path.startswith('docs/'):
        return {'docs'}
    if re.fullmatch(r'ui/test-[\w.-]+\.[cm]js', path):
        return {'browser'}
    if path.startswith(('ui/src/', 'adapters/local_ui_assets/')) or path in {'ui/package.json', 'ui/package-lock.json', 'ui/build.mjs'}:
        return {'core', 'browser'}
    if path.startswith(('integrations/codex/', 'integrations/claude_code/', 'integrations/opencode/',
                        'integrations/openclaw/', 'examples/hermes-pal-cog/')):
        return {'core'}
    if path.startswith(('integrations/hermes/ui/', 'integrations/hermes/plugin/dashboard/',
                        'integrations/hermes/plugin/desktop/', 'tests/test_hermes_ui_', 'tests/hermes_ui_')):
        return {'core', 'hermes', 'browser'}
    if path.startswith('integrations/hermes/'):
        return {'core', 'hermes'}
    if re.fullmatch(r'tests/test_\w+\.py', path):
        result = {'core'}
        for lane, terms in {
            'live': ('opensearch', '_live.', 'conflict_resolution', 'conflict_receipt'),
            'hermes': ('hermes',), 'browser': ('browser', 'atlas', 'local_ui'),
            'isolation': ('protected_deployment',), 'benchmark': ('benchmark',),
            'evaluation': ('evaluation',), 'docs': ('test_docs',),
        }.items():
            if any(term in path for term in terms):
                result.add(lane)
        return result
    if re.fullmatch(r'palimpsest/domains/cognition/cog_(episodes|practice|timeline|token)\.py', path):
        return {'core'}
    if path in {'palimpsest/domains/operations/openclaw_setup.py',
                'palimpsest/domains/vectors/weaviate_vector_backend.py',
                'palimpsest/domains/vectors/mongo_vector_backend.py'}:
        return {'core'}
    if path == 'palimpsest/domains/operations/admin_settings.py':
        return {'core', 'docs', 'browser'}
    if path in {'palimpsest/domains/knowledge/google_source_oauth.py',
                'palimpsest/domains/knowledge/microsoft_source_oauth.py',
                'palimpsest/domains/cognition/brain_overview.py',
                'palimpsest/domains/cognition/brain_map.py'}:
        return {'core', 'browser'}
    if path.startswith('palimpsest/domains/evaluation/') and path.endswith('.py') and not path.endswith('/__init__.py'):
        return {'core', 'benchmark', 'evaluation'}
    if path.startswith('palimpsest/domains/opensearch/') and path.endswith('.py') and not path.endswith('/__init__.py'):
        if path.rsplit('/', 1)[1] in {'authority.py', 'service.py', 'aggregate.py', 'credentials.py'}:
            return ALL
        return {'core', 'live', 'smoke'}
    if path.startswith('palimpsest/domains/repositories/') and path.endswith('.py') and not path.endswith('/__init__.py'):
        return {'core', 'benchmark', 'evaluation'}
    if path in {'palimpsest/domains/operations/hermes_patch.py', 'palimpsest/domains/operations/hermes_setup.py'}:
        return {'core', 'hermes'}
    if path in {'adapters/local_ui.py', 'adapters/authority_viewer.py', 'adapters/local_ui.html', 'adapters/cognition_ui.html'}:
        return {'core', 'browser', 'smoke'}
    if path.startswith(('evaluation/test_', 'scripts/benchmark_')):
        return {'core', 'evaluation', 'benchmark'}
    return ALL


def lanes(paths):
    return set().union(*(affected(path) for path in paths)) if paths else ALL


def plan():
    base, head = (os.getenv(key, '') for key in ('PR_BASE_SHA', 'GITHUB_SHA'))
    if os.getenv('GITHUB_EVENT_NAME') != 'pull_request' or not all(
        re.fullmatch('[a-f0-9]{40}', sha) for sha in (base, head)
    ):
        return ALL
    try:
        data = subprocess.check_output(
            ['git', 'diff', '--no-renames', '--name-status', '-z', base, head, '--'],
            stderr=subprocess.DEVNULL, timeout=20,
        )
        fields = data.decode('utf-8').split('\0')
        if fields.pop() or len(fields) % 2 or any(s not in {'A', 'M'} for s in fields[::2]):
            return ALL
        return lanes(fields[1::2])
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return ALL


if __name__ == '__main__':
    selected = plan()
    print('Affected lanes:', ', '.join(sorted(selected)))
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        for lane in sys.argv[1:]:
            if lane not in ALL:
                raise ValueError('unknown lane')
            print(f'run_{lane}={str(lane in selected).lower()}', file=output)
