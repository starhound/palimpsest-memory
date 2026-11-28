#!/usr/bin/env python3
import argparse, json
from palimpsest.usefulness_evaluation import run_usefulness_evaluation

p = argparse.ArgumentParser(description="Run deterministic held-out Hermes usefulness evaluation")
p.add_argument("--commit")
a = p.parse_args()
print(json.dumps(run_usefulness_evaluation(a.commit), indent=2, sort_keys=True))
