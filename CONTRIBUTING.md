# Contributing

Palimpsest is a Python 3.10+ transactional memory engine. SQLite is the source of
truth; external indexes are derived. Contributions must preserve scope,
authorization, provenance, lifecycle and uncertain-write refusal boundaries.

## What belongs in an installation?

- **Runtime:** keep public imports compatible. New top-level engine, adapter and
  contract modules require review in `ROOT_MODULES` in `scripts/build_release_python.py`;
  domain implementations use `DOMAIN_MODULES`. Keep legacy readers needed for upgrades.
- **Integrations:** edit canonical sources, not generated catalog copies. For Hermes,
  change `integrations/hermes/ui/` and run `python scripts/build_hermes_plugin.py`.
  Review the generated diff before committing. Do not ship a second plugin tree in the wheel.
- **Operator tools:** `scripts/authority_*.py` and `examples/systemd/user/` are
  opt-in checkout tools, not startup tasks. Follow the [maintenance guide](docs/cognition-maintenance-operator.md)
  before enrolling a scope. Never derive a deployment inventory from a contributor's machine.
- **Experiments:** keep benchmark drivers, candidate retrieval algorithms and private
  datasets out of the default runtime. A successful benchmark is not permission to
  enable a new recall path. The [OpenSearch authority](docs/site/opensearch-memory-authority.md)
  is experimental and requires a separate deployment.

## Local setup and checks

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install '.[all,mongodb]'
python -m unittest discover -s tests -p 'test_*.py' -q
python scripts/evaluate.py
python scripts/check_release_contract.py
git diff --check
```

Core-only installation uses `pip install .`; optional transport/parser tests need
their declared extras. See the PR workflow for the pinned Hermes source required
by native-hook acceptance. Report skips, missing prerequisites and warnings;
focused passes are not a full-suite result. Do not require paid model APIs or a
personal LAN to run ordinary unit tests. Optional live-vendor/model studies need
explicit operator consent, isolated synthetic data and separate reports.

## Pull requests

Use a small branch and provide a reproducer, failing regression, fix, and exact
verification command/result. Preserve unfavorable benchmark observations; version
follow-ups separately. Document new policy/transport contracts and regenerate
schemas/artifacts when their owning contract changes. Do not loosen assertions,
privacy gates or timeouts just to obtain a green result.

Never contribute real memory databases, session transcripts, credentials, private
keys, personal network inventories or unreviewed model/provider receipts. Use
reserved documentation addresses, fictional names and temporary local databases.
A passing secret scanner does not prove that personal information is absent.
See [SECURITY.md](SECURITY.md) and the [public-release checklist](docs/public-release-checklist.md).

## Public source data

Use authored synthetic fixtures, reserved example domains and TEST-NET addresses.
Keep provider accounts, memory exports, operator reports and local credentials
outside tracked source. Generated evaluation reports are ignored intentionally.
Use a public contributor identity or a no-reply email in Git metadata. For a
release audit, follow [the public-release checklist](docs/public-release-checklist.md);
review all reachable refs as well as the current tree.
