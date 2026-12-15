# Cognition acceptance and release integrity

Local candidate only. The distribution is `palimpsest-memory`, not `palimpsest`. An existing package of the same version does not prove which code ran. Check the wheel digest, run outside the checkout and assert imported modules come from the disposable target. Do not upgrade a running installation with this wheel.

## Reproduce the checks

`PY` is the pinned release Python 3.14.9 interpreter. Set `RUFF_BIN` to Ruff 0.14.3, `PALIMPSEST_HERMES_SOURCE` to the reviewed eb8421b fixture, and `COG_TOKEN_MODEL_DIR` to the hash-checked MiniLM files. Supply the optional runtime on `PYTHONPATH` (ONNX Runtime 1.32.0, tokenizers 0.23.3, NumPy 2.5.5). Use a disposable home and no live backend variables. Keep test logs local.

```sh
export COG_TOKEN_REQUIRE_REAL=1
"$PY" scripts/suite_preflight.py --hermes-source "$PALIMPSEST_HERMES_SOURCE"
"$PY" -B -m unittest discover -s tests -p 'test_*.py' -v </dev/null
"$PY" -B -m unittest discover -s tests -p 'test_cog*.py' -v
"$PY" -B -m unittest discover -s evaluation -p 'test_*.py'
"$PY" scripts/lint.py
"$PY" -m mkdocs build --strict && "$PY" scripts/check_docs.py
git rev-parse HEAD
sha256sum palimpsest/cog*.py docs/site/cognition*.md tests/test_cognition*.py
sha256sum "$COG_TOKEN_MODEL_DIR/model.onnx" "$COG_TOKEN_MODEL_DIR/tokenizer.json"
```

`tests/test_cognition_lifecycle.py` checks active rotation (same principal, new credential, fresh binding required), explicit revoke followed by failed rotation, duplicate principal rejection and a same-name principal in another deployment. It also verifies forgotten procedure evidence is unavailable. `tests/test_cognition.py` exercises timelines, episodes/projects, separation, procedures and outcomes, retry warnings, token retrieval, routing, feedback/undo and session prefetch. It checks both adapters and stable final output. In particular, a missing member must not influence scores via shared partitions. Explicit candidates must not silently bypass rejection. `tests/test_cognition_selector.py` covers the bounded selector: hidden-record invariance, zero candidates, scope/revocation/temporal/stale/conflict filtering, deterministic tie-breaks, explicit-confirm and unchanged legacy bind, revision-bound stale refusal with no sidecar artifact, end-to-end select/bind/revoke invalidation, ID/byte/character budgets, hook deadline/envelope, revalidation statuses and CLI selection.

## Package separately

Use fresh empty directories outside the archived source for `OUT` and `TARGET`. `SRC` is a clean, private build directory. Do not distribute a checkout, benchmark traces, model files or test logs.

```sh
git archive HEAD | tar -x -C "$SRC"
export SOURCE_DATE_EPOCH="$(git log -1 --format=%ct)"
"$PY" -m pip wheel --no-index --no-deps --no-build-isolation --no-cache-dir -w "$OUT" "$SRC"
sha256sum "$OUT"/*.whl
"$PY" -m pip install --no-index --no-deps --target "$TARGET" "$OUT"/*.whl
(cd "$OUT" && PYTHONPATH="$TARGET" "$TARGET/bin/palimpsest-cognition" --help)
```

Check ZIP CRC, member paths and contents against source; screen for home paths, credentials, datasets, tests, traces and model weights. Pattern scans cannot establish absence of every secret. Run the lifecycle suite again against the installed package. Exercise the installed CLI on temporary native data and a separate disposable loopback OpenSearch authority with exact revision metadata. Only the fixture controller may seed, change and remove synthetic records. Cognition must reject writer credentials, wrong scope and unauthenticated access. Verify correction, forget and index teardown.

## Quality evidence

The [operator guide](site/cognition-operations.md) records aggregate measurements and limitations. The source experiment at `461baf1e387be53a9462f3ab49032eb07f5e057a` froze its inputs at `0a4bef8` before evaluation reuse. Its bounded callback implementation and scorer are unchanged here; the public wrapper additionally retires shared derivatives and rejects incompatible flags. The runner is not a CLI benchmark. No raw results or sealed inputs are needed for package acceptance. The joint quality target failed; keep discovery disabled by default. Deployment, publishing, version selection, enabling defaults and actual user benefit are outside this verification.
