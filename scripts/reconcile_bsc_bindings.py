"""Preview or explicitly apply bounded orphan binding cleanup; local filesystem operator access only."""

import argparse
import json
import sys

from palimpsest.bsc_binding_reconciliation import reconcile_bindings
from palimpsest.store import Store


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("--expected-database-id", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--projection-id", action="append", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--actor")
    parser.add_argument("--request-id")
    args = parser.parse_args(argv)
    if args.apply and (not args.actor or not args.request_id):
        parser.error("--apply requires --actor and --request-id")
    try:
        store = Store(
            args.database,
            namespace=args.namespace,
            workspace=args.workspace,
            read_only=not args.apply,
            initialize=False,
        )
        report = reconcile_bindings(
            store,
            args.expected_database_id,
            args.projection_id,
            apply=args.apply,
            actor=args.actor,
            request_id=args.request_id,
        )
    except Exception:
        print(
            "BSC binding reconciliation refused: invalid identity, schema, target or request.",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
