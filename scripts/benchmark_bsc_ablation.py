"""Run: PYTHONPATH=. python scripts/benchmark_bsc_ablation.py > ablation.json"""

import json

from evaluation.bsc_ablation import run


def main():
    report = run()
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
