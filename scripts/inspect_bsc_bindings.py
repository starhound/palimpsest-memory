"""Inspect scoped historical BSC source bindings without creating or changing data.

Local operator access only. No cleanup/apply or HTTP/MCP operation is exposed.
"""

import argparse
import json
import sqlite3
import sys

from palimpsest.bsc_binding_inspection import inspect_bindings
from palimpsest.store import Store


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("--expected-database-id", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--after")
    args = parser.parse_args(argv)
    try:
        store = Store(args.database, namespace=args.namespace, workspace=args.workspace,
                      read_only=True, initialize=False)
        report = inspect_bindings(store, args.expected_database_id,
                                  limit=args.limit, after=args.after)
    except (ValueError, OSError, sqlite3.Error):
        print("BSC binding inspection refused: invalid identity, schema or input.", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
