"""One isolated repository-index attempt for parser adversarial experiments."""

from __future__ import annotations

import argparse
import json
import resource
import sys
from pathlib import Path

from palimpsest.code_index import CodeIndex
from palimpsest.store import Store


def _peak_rss_bytes() -> int | None:
    try:
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    except (AttributeError, OSError):
        return None
    # Linux reports KiB; macOS reports bytes. This study is expected to run on
    # Linux but keeps the worker's value explicit if executed elsewhere.
    return int(value * 1024 if sys.platform.startswith("linux") else value)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("repository", type=Path)
    args = parser.parse_args(argv)
    try:
        result = CodeIndex(Store(args.database)).index_repository(args.repository)
    except (
        BaseException
    ) as exc:  # Report parser refusal without leaking exception text/paths.
        print(
            json.dumps(
                {
                    "status": "refused",
                    "exception": type(exc).__name__,
                    "error_code": getattr(exc, "code", None),
                    "parser_outcome": getattr(exc, "outcome", None),
                    "peak_rss_bytes": _peak_rss_bytes(),
                }
            )
        )
        return 3
    print(
        json.dumps(
            {
                "status": "completed",
                "result": result,
                "peak_rss_bytes": _peak_rss_bytes(),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
