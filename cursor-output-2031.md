# Autofix — PR #2031 Gate shard failures (attempt 2, workflows applied)

## Root cause

`Install dependencies` on pytest shards runs:

```bash
python -m pip install … pytest-cov==7.0.0 … -r requirements.lock
```

`requirements.lock` pins `pytest-cov==7.1.0` (issue #2031 / namespace `--no-cov` fix). Pip raises
`ResolutionImpossible`, so shards never run pytest; **Finalize check results** fails.

Reproduced locally: `pip install --dry-run pytest-cov==7.0.0 -r requirements.lock`.

## Fix

Replace hard-coded `pytest-cov==7.0.0` with `"pytest-cov==${PYTEST_COV_VERSION}"` in:

- `.github/workflows/ci.yml` (5 install blocks)
- `.github/workflows/whole-suite.yml`
- `.github/workflows/delivered-verifier.yml`

(`${PYTEST_COV_VERSION}` is already sourced from `autofix-versions.env` / `ci-python-versions.env`.)

A prior autofix commit (`ba4c3896`) documented this but **GitHub refused workflow file edits** from
that bot push; only `cursor-output-2031.md` landed.

## Local verification

- `pip install --dry-run … "pytest-cov==${PYTEST_COV_VERSION}" … -r requirements.lock` — resolves
- `tests/test_ci_workflow_pytest_xdist_pin.py`, `tests/test_ci_gate_config.py` (baseline subset) — green

## CI logs

Run `52028021731`: `gh run view` unavailable here (no `GH_TOKEN` on runner). Failure mode inferred from
workflow source + pip repro above.