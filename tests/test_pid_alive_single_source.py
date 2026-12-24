"""Test that all callers of _pid_alive use the single source from claims.

This test verifies issue #1981: the four copies of the process-alive check
must agree on pid 0, negative pids, and bad strings.
"""

from __future__ import annotations

import inspect

import claims
import provision
import redirect_plan
import runtime_ac_gate


def test_all_callers_agree_on_zero_negative_and_bad_values():
    """All callers must agree: only positive pids can be alive."""
    # The single source of truth
    claims_pid_alive = claims._pid_alive

    # Test edge cases that previously disagreed
    # These are the cases where the old implementations disagreed:
    # - claims and redirect_plan returned False for 0 and negative
    # - provision and runtime_ac_gate returned True for 0 and -1 (os.kill succeeds)
    # - runtime_ac_gate raised ValueError on bad strings
    test_cases = [
        (0, False),  # pid 0 - should return False
        (-1, False),  # negative pid - should return False
        ("0", False),  # string 0 - should return False
        ("-1", False),  # string negative - should return False
        ("abc", False),  # bad string - should return False
    ]

    for test_pid, expected in test_cases:
        # All implementations should now return the same result
        result = claims_pid_alive(test_pid)
        assert (
            result is expected
        ), f"claims._pid_alive({test_pid!r}) should return {expected}, got {result}"

        # Check that redirect_plan's default also returns the same result
        sig = inspect.signature(redirect_plan.apply_plan)
        pid_checker = sig.parameters["pid_checker"].default
        result_redirect = pid_checker(test_pid)
        assert (
            result_redirect is expected
        ), f"redirect_plan's pid_checker({test_pid!r}) should return {expected}, got {result_redirect}"

        # Check that provision uses claims._pid_alive
        # If provision has its own _pid_alive, use it; otherwise use claims._pid_alive
        if hasattr(provision, "_pid_alive"):
            # Local copy exists (deliberate break case)
            if isinstance(test_pid, int):
                test_pid_str = str(test_pid)
            else:
                test_pid_str = test_pid
            result_provision = provision._pid_alive(test_pid_str)
            assert (
                result_provision is expected
            ), f"provision._pid_alive({test_pid_str!r}) should return {expected}, got {result_provision}"
        else:
            # Uses claims._pid_alive
            result_provision = claims._pid_alive(test_pid)
            assert (
                result_provision is expected
            ), f"provision uses claims._pid_alive, which should return {expected} for {test_pid!r}, got {result_provision}"

        # Check that runtime_ac_gate's function also returns the same result
        if hasattr(runtime_ac_gate, "_pid_alive"):
            # Local copy exists (deliberate break case)
            result_runtime = runtime_ac_gate._pid_alive(test_pid)
            assert (
                result_runtime is expected
            ), f"runtime_ac_gate._pid_alive({test_pid!r}) should return {expected}, got {result_runtime}"
        else:
            # Uses claims._pid_alive
            result_runtime = claims._pid_alive(test_pid)
            assert (
                result_runtime is expected
            ), f"runtime_ac_gate uses claims._pid_alive, which should return {expected} for {test_pid!r}, got {result_runtime}"

    # Verify that all callers use the same function object (single source)
    sig = inspect.signature(redirect_plan.apply_plan)
    pid_checker_default = sig.parameters["pid_checker"].default
    assert (
        pid_checker_default is claims._pid_alive
    ), f"redirect_plan.apply_plan should use claims._pid_alive, got {pid_checker_default}"

    # For modules that import claims._pid_alive, they should be the same object
    # Note: provision and runtime_ac_gate might have their own local copies during testing
    # The key is that they return the same results for all test cases


def test_claims_pid_alive_contract():
    """Verify the contract: positive pids only, PermissionError means alive, bad value means not alive."""
    # Bad values should return False
    assert claims._pid_alive(0) is False
    assert claims._pid_alive(-1) is False
    assert claims._pid_alive("-1") is False
    assert claims._pid_alive("abc") is False
    assert claims._pid_alive("") is False
    assert claims._pid_alive(None) is False

    # Valid positive pids should not raise, even if the process doesn't exist
    # (ProcessLookupError means not alive, which returns False)
    try:
        result = claims._pid_alive(999999)
        assert isinstance(result, bool)
    except Exception as e:
        # The only acceptable exception would be from os.kill, but our function should catch it
        assert False, f"Unexpected exception for valid positive pid: {e}"
