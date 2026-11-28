"""Bounded same-DB whole-Store before/after probe, not load percentiles."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import time
from types import MethodType
from unittest.mock import patch

from evaluation.load import MIXED_QUERIES, _mixed_content
from evaluation.offline import ACTOR, fixture_service, isolated_environment, remember
from palimpsest import retrieval
from tests.test_core_performance import BASE, baseline_search


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sizes', nargs='+', type=int, choices=(250, 1000), default=[250])
    parser.add_argument('--repeats', type=int, choices=(1, 2, 3), default=2)
    args = parser.parse_args()
    baseline = baseline_search()
    observations = []
    with isolated_environment():
        for size in args.sizes:
            with fixture_service() as service:
                corpus = hashlib.sha256()
                for i in range(size):
                    content = _mixed_content(i, 2048)
                    corpus.update((content + '\n').encode())
                    remember(service, content, visibility='workspace')
                current = service.store._search
                methods = {'before': MethodType(baseline, service.store), 'after': current}
                for repeat in range(args.repeats):
                    for query in MIXED_QUERIES:
                        outputs = {}
                        order = ('before', 'after') if repeat % 2 == 0 else ('after', 'before')
                        for phase in order:
                            service.store._search = methods[phase]
                            wall, cpu = time.perf_counter(), time.process_time()
                            rows = service.store.search(query, limit=50, resolve=False, principal=ACTOR)
                            cpu_ms = (time.process_time() - cpu) * 1000
                            wall_ms = (time.perf_counter() - wall) * 1000
                            outputs[phase] = rows
                            assert len(rows) == (0 if query == MIXED_QUERIES[-1] else 50)
                            payload = json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()
                            observations.append(dict(size=size, repeat=repeat, query=query, phase=phase,
                                wall_ms=wall_ms, cpu_ms=cpu_ms, hits=len(rows),
                                output_sha256=hashlib.sha256(payload).hexdigest(),
                                corpus_sha256=corpus.hexdigest(), instrumentation='none'))
                        assert outputs['before'] == outputs['after'], (size, query, repeat)
                # Count separately: no mock/tracer overhead in latency observations.
                for phase in ('before', 'after'):
                    service.store._search = methods[phase]
                    counts = Counter()
                    tokenize = retrieval.query_support_tokens
                    def counted(text):
                        counts['query_support_tokens'] += 1
                        if len(text) > 100:
                            counts['evidence_tokens'] += 1
                        return tokenize(text)
                    with patch.object(retrieval, 'query_support_tokens', counted):
                        service.store.search(MIXED_QUERIES[0], limit=50, resolve=False, principal=ACTOR)
                    observations.append(dict(size=size, phase=phase, query=MIXED_QUERIES[0],
                                             counts=dict(counts), instrumentation='counted separately'))
                service.store._search = current
    print(json.dumps(dict(kind='synthetic-same-db-whole-store-comparison', baseline_sha=BASE,
        source_sha256={f: hashlib.sha256(Path(f).read_bytes()).hexdigest() for f in
                       ('palimpsest/store.py', 'palimpsest/retrieval.py', 'evaluation/load.py')},
        row_bytes=2048, note='Sequential CPU probe; OS cache uncontrolled; not load percentiles',
        observations=observations), indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
