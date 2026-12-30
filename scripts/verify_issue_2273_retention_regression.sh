#!/usr/bin/env bash
# Verify issue #2273 regression in an isolated temp copy without mutating the checkout
# or fetching moving origin/main:
#   - Pre-fix: pinned commit a5c5c77a14bc0df8c5cbcda1cef887b795e8c6dc must exit 1 with pytest
#     summary "1 failed" and the harvest AssertionError ("dispatch log must supply the chat id")
#   - Post-fix: current working tree passes the same regression test
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PRE_FIX_SHA="a5c5c77a14bc0df8c5cbcda1cef887b795e8c6dc"
TEST="tests/test_agent_runtime_retention.py::test_large_dispatch_log_harvests_startup_chat_id_at_log_head"

if ! git -C "$ROOT" rev-parse --verify "${PRE_FIX_SHA}^{commit}" >/dev/null 2>&1; then
  echo "pinned pre-fix commit ${PRE_FIX_SHA} is not present in ${ROOT}" >&2
  exit 1
fi

WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/verify-issue-2273.XXXXXX")"
cleanup() {
  rm -rf "$WORKDIR"
}
trap cleanup EXIT

FIX_SHA="$(git -C "$ROOT" rev-parse HEAD)"
echo "pre-fix dispatcher source: pinned commit (${PRE_FIX_SHA})"
echo "post-fix dispatcher source: working tree at HEAD (${FIX_SHA})"

# Isolated pre-fix checkout at the pinned SHA with the regression test overlaid.
mkdir -p "$WORKDIR/pre" "$WORKDIR/post"
git -C "$ROOT" archive --format=tar "$PRE_FIX_SHA" | { tar -x -C "$WORKDIR/pre" && cat >/dev/null; }
cp "$ROOT/tests/test_agent_runtime_retention.py" "$WORKDIR/pre/tests/test_agent_runtime_retention.py"

# Isolated post-fix copy of the current working tree.
cp -R "$ROOT/src" "$ROOT/tests" "$ROOT/pyproject.toml" "$WORKDIR/post/"

set +e
pre_out="$(cd "$WORKDIR/pre" && python3 -m pytest -p no:cov "$TEST" -m "not slow" -q 2>&1)"
pre_rc=$?
set -e
if [ "$pre_rc" -ne 1 ]; then
  echo "expected regression test to exit 1 on pre-fix dispatcher (${PRE_FIX_SHA}), got ${pre_rc}" >&2
  printf '%s\n' "$pre_out" | tail -40 >&2
  exit 1
fi
if ! printf '%s' "$pre_out" | grep -q '1 failed'; then
  echo "pre-fix pytest output did not show '1 failed'" >&2
  printf '%s\n' "$pre_out" | tail -40 >&2
  exit 1
fi
if ! printf '%s' "$pre_out" | grep -q 'dispatch log must supply the chat id'; then
  echo "pre-fix pytest output did not show the harvest AssertionError" >&2
  printf '%s\n' "$pre_out" | tail -40 >&2
  exit 1
fi
echo "pre-fix dispatcher: regression failed as expected (exit $pre_rc)"
echo "pre-fix harvest AssertionError confirmed"

(cd "$WORKDIR/post" && python3 -m pytest -p no:cov "$TEST" -m "not slow" -q)
echo "post-fix dispatcher: regression passed"
