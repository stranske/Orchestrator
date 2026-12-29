#!/usr/bin/env bash
# Verify issue #2273 regression: harvest test fails on origin/main's dispatcher, passes with the fix.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
if ! python3 -m pytest --version >/dev/null 2>&1; then
  python3 -m pip install --quiet pytest -r requirements.lock
fi
TEST=tests/test_agent_runtime_retention.py::test_live_claim_run_id_harvests_chat_id_from_dispatch_log
FIXED="${TMPDIR:-/tmp}/dispatcher.py.issue-2273.fixed"
cp src/dispatcher.py "$FIXED"
cleanup() {
  mv "$FIXED" src/dispatcher.py
}
trap cleanup EXIT

git fetch origin main
git show origin/main:src/dispatcher.py >src/dispatcher.py
set +e
python3 -m pytest "$TEST" -m "not slow" -q
pre_rc=$?
set -e
if [ "$pre_rc" -eq 0 ]; then
  echo "expected regression test to FAIL on origin/main dispatcher" >&2
  exit 1
fi
echo "pre-fix dispatcher: regression failed as expected (exit $pre_rc)"

mv "$FIXED" src/dispatcher.py
trap - EXIT
python3 -m pytest "$TEST" -m "not slow" -q
echo "post-fix dispatcher: regression passed"