"""Strict, content-free release gate: python -m evaluation.memory_release_gate observations.json."""
import argparse
import json
from pathlib import Path

from evaluation.memory_guard import evaluate

MINIMUM = {'store_ms': 20, 'search_ms': 20, 'exact': 10, 'paraphrase': 20,
           'abstain': 50, 'current': 100, 'isolation': 1, 'restart': 1, 'restore': 1}


def release_report(samples):
    if not isinstance(samples, dict) or any(type(v) is not list for v in samples.values()):
        raise ValueError('expected metric arrays')
    scores = evaluate(samples)
    blocked = [key for key, count in MINIMUM.items()
               if scores[key]['n'] < count or scores[key]['pass'] is not True]
    return {'ready': not blocked, 'blocked': blocked, 'minimum_samples': MINIMUM, 'scores': scores}


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate key')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('observations', type=Path)
    args = parser.parse_args()
    try:
        report = release_report(json.loads(args.observations.read_text(), object_pairs_hook=_unique))
    except (ValueError, TypeError, OSError, OverflowError):
        print(json.dumps({'ready':False, 'error':'invalid observations'}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0 if report['ready'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
