# Autofix attempt 2 — PR #2031 Gate shard failures

## Root cause (reproduced locally)

Gate `reusable-10-ci-python.yml` appends `--no-cov` when `python -c "import pytest_cov"` succeeds
on coverage-off shards. A **namespace-only** `pytest_cov` directory (or broken cache) makes that
import succeed without a loadable `pytest_cov.plugin`, so pytest exits with:

`error: unrecognized arguments: --no-cov`

Commit `622bd170` correctly pins `pytest-cov==7.1.0` in `requirements.lock` so the real plugin is
installed via `-r requirements.lock` even when coverage tooling is skipped.

## Additional fix in this attempt

`ci.yml` / `whole-suite.yml` / `delivered-verifier.yml` still installed `pytest-cov==7.0.0` alongside
`-r requirements.lock` containing `pytest-cov==7.1.0`, which makes `pip` refuse resolution
(`ResolutionImpossible`). Those jobs now use `"pytest-cov==${PYTEST_COV_VERSION}"` with the same
env sourcing as pytest-xdist. `ci-python-versions.env` defaults were aligned with
`autofix-versions.env` (mypy 2.5.0, pytest-xdist 3.9.0, coverage 7.18.0).

## Local verification

- All six Gate shards: `pytest -q --no-cov -n 4 --dist=loadgroup -m "not quarantine and not slow"` — green
- `pip install … "pytest-cov==${PYTEST_COV_VERSION}" … -r requirements.lock` — green
- `tests/test_ci_gate_config.py`, `tests/test_ci_workflow_pytest_xdist_pin.py` — green

## CI logs

Run `52022618037` logs were not readable here (`GH_TOKEN` / API returned 401). Diagnosis is from
workflow source (`stranske/Workflows` `reusable-10-ci-python.yml`) and local reproduction.