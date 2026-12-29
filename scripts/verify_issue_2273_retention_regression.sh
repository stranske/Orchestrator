#!/usr/bin/env bash
# Verify issue #2273 regression: harvest test fails on origin/main's dispatcher, passes with the fix.
#
# CI also runs tests/test_agent_runtime_retention.py::test_issue_2273_regression_fails_on_main_dispatcher_passes_after_fix
# which invokes this script and checks both dispatcher SHAs and expected pre/post messages.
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
MAIN_SHA="$(git rev-parse origin/main)"
FIX_SHA="$(git rev-parse HEAD)"
echo "pre-fix dispatcher source: origin/main (${MAIN_SHA})"
echo "post-fix dispatcher source: branch head (${FIX_SHA})"
git show origin/main:src/dispatcher.py >src/dispatcher.py
set +e
pre_out="$(python3 -m pytest "$TEST" -m "not slow" -q 2>&1)"
pre_rc=$?
set -e
if [ "$pre_rc" -eq 0 ]; then
  echo "expected regression test to FAIL on origin/main dispatcher" >&2
  exit 1
fi
if ! printf '%s' "$pre_out" | grep -q 'dispatch log must supply the chat id'; then
  echo "pre-fix pytest output did not show the harvest AssertionError" >&2
  printf '%s\n' "$pre_out" | tail -40 >&2
  exit 1
fi
echo "pre-fix dispatcher: regression failed as expected (exit $pre_rc)"
echo "pre-fix harvest AssertionError confirmed"

mv "$FIXED" src/dispatcher.py
trap - EXIT
python3 -m pytest "$TEST" -m "not slow" -q
echo "post-fix dispatcher: regression passed"