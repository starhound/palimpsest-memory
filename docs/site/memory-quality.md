# Memory quality and host upgrade checks

`evaluation/memory_guard.py` is a fresh-process check of a native OpenSearch Hermes install. Run as the profile owner with the same trusted Python interpreter and source checkout as the gateway. `--host-root` executes code from that checkout. Do not pass a path from a remote client. A passing check verifies the local plugin receipt (drift, not publisher identity), store selection, scoped read/write credential health, and rejection of ambient settings under an empty secret scope. It never writes a memory. A fresh process cannot prove that an old running gateway reloaded the plugin; restart and verify the process identity separately after upgrading.

```sh
HERMES_HOME="$HOME/.hermes" python -I evaluation/memory_guard.py \
  --host-root "$HOME/.hermes/hermes-agent" --require-memory
```

`--require-memory` is for established profiles only. The negative test uses a temporary empty profile, so a single warning about that path and the built-in fallback is expected. No user-profile text, credentials or search results are included in the report.

## Monitoring on Linux

The example user units in `examples/systemd/user/palimpsest-memory-guard.*` are for the default native profile. Install `evaluation/memory_guard.py` into `~/.local/share/palimpsest/guard/`, create a `python` symlink there to the launcher's trusted base Python, install the units into `~/.config/systemd/user/`, and run `systemctl --user daemon-reload`. Start `palimpsest-memory-guard.service` once, then enable `palimpsest-memory-guard.path` and `palimpsest-memory-guard.timer` with `--now`. Source or receipt changes trigger a check. Hourly checks cover missed events and changes outside the watched files. A failure is visible in `systemctl --user --failed` and `journalctl --user -u palimpsest-memory-guard`. This is detection only: no automatic patching, restart or credential changes. If an update changes the host API, verify the official compatibility patch against the new revision in isolation before applying it. To stop monitoring, disable both path and timer with `--now`.

## Benchmarks and release decision

Add `--samples 50 --observations /private/new-file.json` to the first command to gather repeated native loads, exact top-five recall of up to 50 current managed memory entries, and random negative controls through the same loopback authority. This sends existing entries back to the same authority; run only where that is authorized. It is not a paraphrase benchmark. Run off the critical path. The optional `--enforce-measured` flag exits 2 on a missed measured goal; an unavailable or invalid configuration exits 1. Without it, `ok` describes operational health only. A performance sample is not a release decision.

`python -m evaluation.memory_release_gate observations.json` checks all targets, returning 2 for insufficient or failing evidence and 1 for invalid input. The input is a JSON object of arrays: `store_ms`, `search_ms` contain nonnegative milliseconds; `exact`, `paraphrase`, `abstain`, `current`, `isolation`, `restart`, `restore` contain booleans, one per actual trial. `current` is true only for correct current recall without superseded facts. Never infer a successful trial from absent data. The guard supplies only the observations it can measure. Merge the rest from the same candidate's labeled, independently inspected benchmark results. Keep the raw machine-generated logs, version, test scope and corpus identity alongside the report. Do not substitute fixture results for a production recovery claim. Exit 0 means the explicitly supplied observations met the thresholds and sample counts, not that their provenance was authenticated.

## Disposable recovery drill

Use the OpenSearch 3.9.0 Linux bundle pinned in `.github/workflows/hermes-native.yml`, verifying its SHA-512 before extraction. Run `python scripts/memory_restore_drill.py /path/to/opensearch-3.9.0 --authority-tests` with the engine MCP test dependencies. Use an isolated test host with exclusive access to loopback. This starts two unauthenticated loopback-only nodes with synthetic data and separate UUIDs, checks a write across a node restart, runs the snapshot/restore tests on the second node and, with the flag, runs live authority tests on the first. It refuses occupied test ports and cleans up its temporary directories. It never contacts production, and does not replace a protected production snapshot and a recovery rehearsal from that snapshot.
