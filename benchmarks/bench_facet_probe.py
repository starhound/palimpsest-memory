"""Synthetic, non-production SQLite candidate experiment. Run from repository root."""
from pathlib import Path
from tempfile import TemporaryDirectory
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified

with TemporaryDirectory() as d:
    store = Store(Path(d) / 'test.db')
    Service(store)
    import re
    projects = 'Reef Harbor Orchid Cedar Atlas Birch Maple Raven'.split()
    fields = [('deadline', 'Friday', 'When does {} wrap up?'),
              ('owner', 'Morgan', 'Who looks after {}?'),
              ('budget', '500', 'How much can we spend on {}?')]
    for project in projects:
        for field, value, _ in fields:
            remember_verified(store, f'{project} {field} is {value}', 'fixture')

    def search(q, expand):
        query = q
        if expand:
            for field, _, template in fields:
                match = re.fullmatch(re.escape(template).replace(r'\{\}', r'([A-Za-z]+)'), q)
                if match:
                    query = f'{match[1]} {field}'
        rows = store.search_hybrid(query, limit=5)
        return rows[0]['content'] if rows else None

    for expand in (False, True):
        positives = [(template.format(p), f'{p} {f} is {v}')
                     for p in projects for f, v, template in fields]
        controls = [t.format(p) for p in ('Delta', 'Elm', 'Zephyr') for _, _, t in fields]
        controls += [f'Who no longer looks after {p}?' for p in projects]
        answers = [search(q, expand) for q, _ in positives]
        print('rewrite', expand, 'top1', sum(a == e for a, (_, e) in zip(answers, positives)),
              '/', len(answers), 'empty', answers.count(None), 'control hits',
              sum(search(q, expand) is not None for q in controls), '/', len(controls))
        unseen = [('When is {} due?', 'deadline'), ('Who manages {}?', 'owner'),
                  ('What is the spending cap for {}?', 'budget')]
        cases = [(t.format(p), f'{p} {field} is {v}') for p in projects
                 for t, field in unseen for f, v, _ in fields if f == field]
        print('unmatched phrasing top1', sum(search(q, expand) == e for q, e in cases), '/', len(cases))
