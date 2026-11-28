#!/usr/bin/env python3
"""Validate historical controls or run paired installed-client coding tasks."""
import argparse
from palimpsest.repository_evaluation import run

parser = argparse.ArgumentParser()
parser.add_argument("--output", required=True)
parser.add_argument("--cases", nargs="+")
parser.add_argument("--repeats", type=int, default=1)
parser.add_argument("--max-steps", type=int, default=8)
parser.add_argument("--run-agents", action="store_true")
args = parser.parse_args()
report = run(args.output, case_ids=args.cases, repeats=args.repeats,
             agents=args.run_agents, max_steps=args.max_steps)
raise SystemExit(0 if report["complete"] else 1)
