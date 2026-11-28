#!/usr/bin/env python3
import argparse,json,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from palimpsest.coding_evaluation import run_evaluation

def main():
    p=argparse.ArgumentParser();p.add_argument('--repo',default=str(Path(__file__).resolve().parents[1]));p.add_argument('--corpus');p.add_argument('--output');p.add_argument('--revision');p.add_argument('--repeats',type=int,default=3);args=p.parse_args()
    report=run_evaluation(args.repo,corpus_path=args.corpus,revision=args.revision,repeats=args.repeats)
    text=json.dumps(report,indent=2,sort_keys=True)+'\n'
    if args.output: Path(args.output).write_text(text)
    print(text);return 0 if report['passed'] else 1
if __name__=='__main__':raise SystemExit(main())
