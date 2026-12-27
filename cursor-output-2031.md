# Autofix — PR #2031 Gate shard failures (attempt 3)

## Root cause

Gate pytest shards run `pip install … pytest-cov==7.0.0 … -r requirements.lock` while
`requirements.lock` pins `pytest-cov==7.1.0`. Pip raises `ResolutionImpossible`; shards never run
pytest; **Finalize check results** fails.

## Fix (this attempt)

Replaced hard-coded `pytest-cov==7.0.0` with `"pytest-cov==${PYTEST_COV_VERSION}"` in:

- `.github/workflows/ci.yml` (5 install blocks)
- `.github/workflows/whole-suite.yml`
- `.github/workflows/delivered-verifier.yml`

(`${PYTEST_COV_VERSION}` is sourced from `ci-python-versions.env` / `autofix-versions.env`, default
7.1.0.)

Prior bot commits could not land workflow edits (GitHub workflow file protection).

## Local verification

- `pip install --dry-run … "pytest-cov==${PYTEST_COV_VERSION}" … -r requirements.lock` — resolves
- `tests/test_ci_workflow_pytest_xdist_pin.py::test_workflow_test_jobs_install_declared_pytest_xdist_pin` — green

## CI logs

Run `52029503845`: `gh run view --log-failed` unavailable on runner (GH_TOKEN not accepted). Failure
mode inferred from workflow source + pip repro.