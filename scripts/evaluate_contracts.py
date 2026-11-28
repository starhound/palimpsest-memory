#!/usr/bin/env python3
"""Run the native paired contract benchmark (replacement for the retired Promptfoo runner).

No CLI runner, npm package, model API or network: fixtures are built in a
disposable SQLite database and graded by Python predicates.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from palimpsest.contract_benchmark import ENGINES, run_contract_benchmark  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', default='.palimpsest/contract-benchmark.json')
    parser.add_argument('--commit', default=None)
    parser.add_argument('--engines', nargs='+', default=list(ENGINES), choices=list(ENGINES))
    args = parser.parse_args()
    report = run_contract_benchmark(output_path=args.output, engines=tuple(args.engines), commit=args.commit)
    print(json.dumps({'artifact': report['artifact'], 'passed': report['passed'], 'summary': report['summary'], 'paired': report['paired']}, indent=2))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
