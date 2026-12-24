"""Explicit, reviewed migration; no client cutover or source deletion."""
import argparse
import json
import os
from pathlib import Path

from palimpsest.domains.opensearch.authority import OpenSearchAuthority
from palimpsest.domains.storage.reverse_import import import_authority
from palimpsest.domains.storage.sqlite_authority_import import import_current_records


def main(argv=None):
    parser = argparse.ArgumentParser(prog='palimpsest migrate', description=__doc__, allow_abbrev=False)
    routes = parser.add_subparsers(dest='route', required=True)
    forward = routes.add_parser('sqlite-to-opensearch', allow_abbrev=False)
    forward.add_argument('--source-db', type=Path, required=True)
    forward.add_argument('--checkpoint', type=Path, required=True)
    forward.add_argument('--batch-size', type=int, default=100)
    reverse = routes.add_parser('opensearch-to-sqlite', allow_abbrev=False)
    reverse.add_argument('--target-db', type=Path, required=True, help='New absolute database path in a private directory')
    reverse.add_argument('--forward-checkpoint', type=Path, help='Completed private proof for SQLite-origin rows only')
    for route in (forward, reverse):
        route.add_argument('--namespace', required=True)
        route.add_argument('--workspace', required=True)
        route.add_argument('--apply', metavar='PLAN_ID', help='Use a reviewed preview ID; otherwise preview only')
        route.add_argument('--writers-stopped', action='store_true', help='Confirm both sides are drained and backed up')
    args = parser.parse_args(argv)
    if args.apply is not None and not args.writers_stopped:
        print(json.dumps({'error': 'Back up and stop both writers, then confirm with --writers-stopped'}))
        return 1
    if args.route == 'sqlite-to-opensearch' and (
            not args.source_db.is_absolute() or not args.source_db.is_file() or not args.checkpoint.is_absolute()
            or args.checkpoint.is_symlink() or not args.checkpoint.parent.is_dir()):
        parser.error('Use an existing absolute source file and an absolute checkpoint in a private directory')
    try:
        authority = OpenSearchAuthority.from_environment(os.environ, args.namespace, args.workspace)
        if args.route == 'opensearch-to-sqlite':
            if (os.environ.get('PALIMPSEST_OPENSEARCH_AUTHORITY_CREDENTIAL_INDEX')
                    or (authority.namespace, authority.workspace) != (args.namespace, args.workspace)):
                raise ValueError('standalone matching authority required')
            report = import_authority(authority, args.target_db, reviewed_plan=args.apply,
                                      writers_stopped=args.writers_stopped, forward_checkpoint=args.forward_checkpoint)
        else:
            report = import_current_records(args.source_db, authority, checkpoint_path=args.checkpoint,
                                            dry_run=args.apply is None, reviewed_plan=args.apply, batch_size=args.batch_size)
    except Exception as error:
        # Remote errors may include credentials or source data. Never echo them.
        print(json.dumps({'error': type(error).__name__, 'action': 'Check source eligibility, scope, target, plan and checkpoint. Keep both stores intact.'}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0