#!/usr/bin/env python3
import argparse,json
from palimpsest.evaluation import run_evaluation
p=argparse.ArgumentParser(); p.add_argument("--commit"); a=p.parse_args(); print(json.dumps(run_evaluation(a.commit),sort_keys=True,indent=2))
