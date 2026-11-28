#!/usr/bin/env python3
"""Create a deterministic synthetic corpus artifact without running evaluations."""
import argparse
import sys

from palimpsest.corpus_snapshot import canonical_bytes, snapshot_file, write_snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", required=True, help="explicit reviewed synthetic JSON fixture")
    parser.add_argument("--output", help="new artifact path; never overwrites (otherwise stdout)")
    args = parser.parse_args()
    try:
        report = snapshot_file(args.corpus)
        if args.output:
            write_snapshot(args.output, report)
        else:
            sys.stdout.buffer.write(canonical_bytes(report) + b"\n")
    except (ValueError, OSError, TypeError, RecursionError):
        print("Snapshot rejected: invalid/unsafe input or unavailable artifact target.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
