"""Fail-closed verification for promotion of the exact staged release files."""
import argparse
import hashlib
import json
import re
from pathlib import Path

REQUIRED_STEPS = {
    'browser': {'Prepare rootless browser runtime', 'Run node ui/test-browser-runtime-font.cjs',
                'Run npm test', 'Run node test-settings.cjs'},
    'release': {'Run the static release contract', 'Run the full test suite',
                'Run deterministic evaluation', 'Self-index the tagged revision',
                'Validate compose configuration', 'Run versioned adversarial-v1 gate',
                'Build the release image', 'Build the Python release artifacts',
                'Export the standalone release image', 'Reload the standalone release image',
                'Smoke the standalone release image', 'Assemble release checksums'},
}


def artifact_name(sha, attempt):
    if not re.fullmatch(r'[a-f0-9]{40}', sha) or type(attempt) is not int or attempt < 1:
        raise ValueError('invalid candidate SHA or run attempt')
    return f'palimpsest-release-{sha}-{attempt}'


def verify_attempt(run, run_id, repository_id, workflow_id, sha):
    if (run.get('id') != run_id or (run.get('repository') or {}).get('id') != repository_id
            or (run.get('head_repository') or {}).get('id') != repository_id
            or run.get('workflow_id') != workflow_id or run.get('head_sha') != sha
            or run.get('status') != 'completed' or run.get('conclusion') != 'success'):
        raise ValueError('run is not successful for the expected workflow, repository and revision')
    attempt = run.get('run_attempt')
    artifact_name(sha, attempt)  # Also validates SHA and attempt.
    return attempt


def verify_run(run, run_id, repository_id, workflow_id, sha, version):
    attempt = verify_attempt(run, run_id, repository_id, workflow_id, sha)
    branch = run.get('head_branch')
    if (run.get('event') != 'push' or not isinstance(branch, str)
            or not re.fullmatch(r'v' + re.escape(version) + r'(?:-rc\.[1-9][0-9]*)?', branch)):
        raise ValueError('release gate run is not a matching stable or rehearsal tag push')
    return artifact_name(sha, attempt)


def verify_browser_run(run, run_id, repository_id, workflow_id, sha):
    attempt = verify_attempt(run, run_id, repository_id, workflow_id, sha)
    if run.get('event') != 'workflow_dispatch' or run.get('head_branch') != 'main':
        raise ValueError('browser run must be a Local UI checks dispatch from main')
    return attempt


def verify_job(jobs, name, run_id, attempt, sha):
    matching = [job for job in jobs if job.get('name') == name]
    if (len(matching) != 1 or matching[0].get('run_id') != run_id
            or matching[0].get('run_attempt') != attempt or matching[0].get('head_sha') != sha
            or matching[0].get('status') != 'completed' or matching[0].get('conclusion') != 'success'):
        raise ValueError(f'no successful {name} job for the selected revision and attempt')
    steps = matching[0].get('steps') or []
    succeeded = {step['name'] for step in steps if step.get('status') == 'completed'
                 and step.get('conclusion') == 'success'}
    missing = REQUIRED_STEPS[name] - succeeded
    if name == 'release' and not any(step.startswith('Run actions/upload-artifact@') for step in succeeded):
        missing.add('upload release artifact')
    if missing:
        raise ValueError(f'{name} job did not successfully complete: {", ".join(sorted(missing))}')


def verify_environment(environment, branches):
    policy = environment.get('deployment_branch_policy') or {}
    env_id = environment.get('id')
    reviewer_rules = [rule for rule in environment.get('protection_rules', [])
                      if rule.get('type') == 'required_reviewers']
    if (environment.get('name') != 'public-release' or type(env_id) is not int or env_id < 1
            or len(reviewer_rules) != 1 or not reviewer_rules[0].get('reviewers')
            or policy.get('protected_branches') is not False or policy.get('custom_branch_policies') is not True
            or len(branches) != 1 or branches[0].get('type') != 'branch' or branches[0].get('name') != 'main'):
        raise ValueError('public-release must require reviewers and allow only the main branch (no tags)')
    return env_id


def verify_approval(reviews, env_id):
    decisions = {review.get('state') for review in reviews
                 if any(env.get('id') == env_id and env.get('name') == 'public-release'
                        for env in review.get('environments', []))}
    if decisions != {'approved'}:
        raise ValueError('no explicit public-release environment approval for this promotion run')


def payload_names(version):
    prefix = f'palimpsest_memory-{version}'
    return {f'{prefix}-py3-none-any.whl', f'{prefix}.tar.gz', 'palimpsest-memory-linux-amd64.tar.gz'}


def select_release(releases, tag, sha):
    matching = [release for release in releases if release.get('tag_name') == tag]
    if not matching:
        return None
    if len(matching) != 1:
        raise ValueError('multiple releases exist for the stable tag')
    release = matching[0]
    marker = f'<!-- palimpsest-promotion:{sha} -->'
    if (type(release.get('id')) is not int or release['id'] < 1 or type(release.get('draft')) is not bool
            or release.get('prerelease') is not False or marker not in (release.get('body') or '').splitlines()):
        raise ValueError('existing release is not a promotion of this revision; refusing to change it')
    return release


def release_assets(assets, expected, draft):
    result = {}
    for asset in assets:
        name, asset_id = asset.get('name'), asset.get('id')
        if (name not in expected or name in result or type(asset_id) is not int or asset_id < 1
                or asset.get('state') != 'uploaded'):
            raise ValueError('unexpected, duplicate or unfinished asset; refusing to overwrite it')
        result[name] = asset_id
    if not draft and set(result) != expected:
        raise ValueError('release assets are incomplete')
    return result


def verify_files(directory, version):
    filenames = payload_names(version)
    paths = {file.name: file for file in directory.iterdir()}
    if set(paths) != filenames | {'SHA256SUMS'} or any(p.is_symlink() or not p.is_file() for p in paths.values()):
        raise ValueError('unexpected release bundle files')
    sums = paths['SHA256SUMS']
    if sums.stat().st_size > 4096:
        raise ValueError('invalid checksum manifest size')
    seen = set()
    for line in sums.read_text(encoding='ascii').splitlines():
        match = re.fullmatch(r'([a-f0-9]{64})  (.+)', line)
        if not match or match[2] not in filenames or match[2] in seen:
            raise ValueError('unexpected or duplicate checksum entry')
        seen.add(match[2])
        with paths[match[2]].open('rb') as f:
            if hashlib.file_digest(f, 'sha256').hexdigest() != match[1]:
                raise ValueError('release artifact checksum mismatch')
    if seen != filenames:
        raise ValueError('incomplete checksum manifest')
    return seen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run')
    browser = sub.add_parser('browser')
    for candidate in (run, browser):
        candidate.add_argument('json', type=Path)
        for field in ('run_id', 'repository_id', 'workflow_id'):
            candidate.add_argument(field, type=int)
        candidate.add_argument('sha')
    run.add_argument('version', type=stable_version)
    job = sub.add_parser('job')
    job.add_argument('json', type=Path)
    job.add_argument('name', choices=REQUIRED_STEPS)
    job.add_argument('run_id', type=int)
    job.add_argument('attempt', type=int)
    job.add_argument('sha')
    env = sub.add_parser('environment')
    env.add_argument('json', type=Path)
    env.add_argument('branches', type=Path)
    approval = sub.add_parser('approval')
    approval.add_argument('json', type=Path)
    approval.add_argument('id', type=int)
    release = sub.add_parser('release')
    release.add_argument('json', type=Path)
    release.add_argument('version', type=stable_version)
    release.add_argument('sha')
    assets = sub.add_parser('assets')
    assets.add_argument('json', type=Path)
    assets.add_argument('version', type=stable_version)
    assets.add_argument('draft', choices=('true', 'false'))
    files = sub.add_parser('files')
    files.add_argument('directory', type=Path)
    files.add_argument('version', type=stable_version)
    args = parser.parse_args()
    try:
        if args.command == 'files':
            verify_files(args.directory, args.version)
            print('Release bundle checksums verified')
            return
        data = json.loads(args.json.read_text())
        if args.command == 'run':
            print(verify_run(data, args.run_id, args.repository_id, args.workflow_id, args.sha, args.version))
        elif args.command == 'browser':
            print(verify_browser_run(data, args.run_id, args.repository_id, args.workflow_id, args.sha))
        elif args.command == 'job':
            verify_job(data, args.name, args.run_id, args.attempt, args.sha)
        elif args.command == 'environment':
            print(verify_environment(data, json.loads(args.branches.read_text())['branch_policies']))
        elif args.command == 'approval':
            verify_approval(data, args.id)
        elif args.command == 'release':
            selected = select_release(data, f'v{args.version}', args.sha)
            print(json.dumps(selected))
        elif args.command == 'assets':
            print(json.dumps(release_assets(data, payload_names(args.version) | {'SHA256SUMS'}, args.draft == 'true')))
    except (ValueError, OSError, KeyError, AttributeError, TypeError) as exc:
        parser.error(str(exc))


def stable_version(value):
    if not re.fullmatch(r'(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)', value):
        raise argparse.ArgumentTypeError('expected a stable version')
    return value


if __name__ == '__main__':
    main()
