#!/usr/bin/env python3
"""Index a local Palimpsest checkout into an isolated development database."""

import argparse
from collections import Counter
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from palimpsest.code_index import CodeIndex, RepositoryIngestionDeadlineExceeded
from palimpsest.parser_identity import read_file_outcomes
from palimpsest.store import Store


DEFAULT_DEADLINE_SECONDS = 60
MAX_DEADLINE_SECONDS = 300
_PARSER_OUTCOMES = (
    "declarations",
    "no_declarations",
    "syntax_error",
    "unsupported_grammar",
    "parser_unavailable",
)


def _deadline_seconds(value):
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("must be an integer from 1 to 300") from None
    if not 1 <= seconds <= MAX_DEADLINE_SECONDS:
        raise argparse.ArgumentTypeError("must be an integer from 1 to 300")
    return seconds


def _parser_outcome_counts(store, repository):
    with store.read_connection() as db:
        row = db.execute(
            "SELECT b.backend,b.snapshot FROM code_upstream_backends b "
            "JOIN code_repositories r ON r.id=b.repository_id WHERE r.path=?",
            (os.path.realpath(repository),),
        ).fetchone()
    outcomes = read_file_outcomes(dict(row)) if row else {}
    counts = Counter(item["outcome"] for item in outcomes.values())
    return {name: counts.get(name, 0) for name in _PARSER_OUTCOMES}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default=str(ROOT), help="Git repository to index")
    ap.add_argument("--db", default=str(ROOT / ".palimpsest" / "dev.sqlite3"))
    ap.add_argument(
        "--deadline-seconds",
        type=_deadline_seconds,
        default=DEFAULT_DEADLINE_SECONDS,
        help=(
            "single repository-index budget in seconds (default 60; hard maximum 300)"
        ),
    )
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)
    db = Path(args.db)
    db.parent.mkdir(parents=True, exist_ok=True)
    store = Store(
        str(db), namespace="palimpsest-development", workspace=Path(args.repo).name
    )
    index = CodeIndex(store)
    # This explicit CLI-only override applies to this CodeIndex instance. The
    # default Service and CodeIndex budget remains 60 seconds.
    index.INGESTION_TIMEOUT = args.deadline_seconds
    try:
        result = index.index_repository(args.repo)
    except RepositoryIngestionDeadlineExceeded as exc:
        refusal = {
            "version": "self-index-refusal-v1",
            "status": "error",
            "error": {
                "code": "repository_ingestion_deadline_exceeded",
                "phase": exc.phase,
                "message": "repository ingestion deadline exceeded",
            },
            "ingestion_deadline_seconds": args.deadline_seconds,
        }
        if args.as_json:
            print(json.dumps(refusal, indent=2, sort_keys=True))
        else:
            print(
                "repository ingestion deadline exceeded during " + exc.phase,
                file=sys.stderr,
            )
        return 2
    result["status"] = index.status(args.repo)
    result["ingestion_deadline_seconds"] = args.deadline_seconds
    result["parser_outcome_counts"] = _parser_outcome_counts(store, args.repo)
    outcome_count = sum(result["parser_outcome_counts"].values())
    result["files_without_parser_outcome"] = max(
        0, result["file_count"] - outcome_count
    )
    if args.as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"indexed {result['repository']} at {result['revision']}")
        print(
            f"files: {result['file_count']} ({result['files_indexed']} indexed, {result['files_skipped']} skipped)"
        )
        status = result["status"]
        print(f"symbols: {status['symbol_count']}  edges: {status['edge_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
