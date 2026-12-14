"""Explicit, checkpointed migration; no client cutover or source deletion."""
import argparse
import json
import os
from pathlib import Path

from .opensearch_authority import OpenSearchAuthority
from .sqlite_authority_import import import_current_records


def main(argv=None):
    parser = argparse.ArgumentParser(prog='palimpsest migrate', description=__doc__, allow_abbrev=False)
    parser.add_argument('route', choices=['sqlite-to-opensearch'])
    parser.add_argument('--source-db', type=Path, required=True)
    parser.add_argument('--checkpoint', type=Path, required=True)
    parser.add_argument('--namespace', required=True)
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--batch-size', type=int, default=100)
    parser.add_argument('--apply', metavar='PLAN_ID', help='Use the plan ID returned by a preview; otherwise preview only')
    parser.add_argument('--writers-stopped', action='store_true', help='Confirm both sides are drained and backed up')
    args = parser.parse_args(argv)
    if args.apply is not None and not args.writers_stopped:
        print(json.dumps({'error': 'Back up and stop both writers, then confirm with --writers-stopped'}))
        return 1
    if (not args.source_db.is_absolute() or not args.source_db.is_file() or not args.checkpoint.is_absolute()
            or args.checkpoint.is_symlink() or not args.checkpoint.parent.is_dir()):
        parser.error('Use an existing absolute source file and an absolute checkpoint in a private directory')
    try:
        target = OpenSearchAuthority.from_environment(os.environ, args.namespace, args.workspace)
        report = import_current_records(args.source_db, target, checkpoint_path=args.checkpoint,
                                        dry_run=args.apply is None, reviewed_plan=args.apply, batch_size=args.batch_size)
    except Exception as error:
        # Remote errors may include credentials or source data. Never echo them.
        print(json.dumps({'error': type(error).__name__, 'action': 'Check source eligibility, scope, target, plan and checkpoint. Keep both stores intact.'}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0