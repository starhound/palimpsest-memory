"""Run: PYTHONPATH=. python scripts/benchmark_bsc_interference.py > interference.json"""

import json

from evaluation.bsc_interference import run

if __name__ == "__main__":
    print(json.dumps(run(), indent=2, sort_keys=True))
