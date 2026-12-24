"""Test that MCP tools with required arguments return named errors when those arguments are missing.

Issue #1994: MCP tools route_weights and resume_hint answer a missing argument with a bare KeyError.
This test covers every tool with a required argument.
"""

from __future__ import annotations

import pytest

from mcp_server import TOOLS, _call_tool


def _tools_with_required_args() -> list[tuple[str, list[str]]]:
    """Return list of (tool_name, required_args) for tools that have required arguments."""
    result: list[tuple[str, list[str]]] = []
    for tool in TOOLS:
        required = tool.get("inputSchema", {}).get("required", [])
        if required and isinstance(required, list):
            result.append((str(tool["name"]), [str(arg) for arg in required]))
    return result


@pytest.mark.parametrize("tool_name,required_args", _tools_with_required_args())
def test_missing_required_argument_is_named(tool_name: str, required_args: list[str]):
    """Every tool with a required argument returns an error that names the tool and the missing argument.

    For route_weights specifically, the error also includes valid_task_types.
    """
    for arg in required_args:
        args = {}
        # Provide all required args except the one we're testing
        for other_arg in required_args:
            if other_arg != arg:
                args[other_arg] = "test_value"

        try:
            result = _call_tool(tool_name, args)
            # For route_weights with missing task_type, we return a dict with error and valid_task_types
            if tool_name == "route_weights" and arg == "task_type":
                assert isinstance(result, dict), f"Expected dict, got {type(result)}"
                assert "error" in result, f"Expected 'error' in result, got {result}"
                assert (
                    "route_weights" in result["error"]
                ), f"Error should name the tool: {result['error']}"
                assert (
                    "task_type" in result["error"]
                ), f"Error should name the missing arg: {result['error']}"
                assert (
                    "valid_task_types" in result
                ), f"Expected 'valid_task_types' in result for route_weights: {result}"
                assert isinstance(
                    result["valid_task_types"], list
                ), "valid_task_types should be a list"
            else:
                # For other tools, we should get an exception
                pytest.fail(
                    f"Expected ValueError for {tool_name} with missing {arg}, but got result: {result}"
                )
        except ValueError as exc:
            error_msg = str(exc)
            assert tool_name in error_msg, f"Error should name the tool {tool_name}: {error_msg}"
            assert arg in error_msg, f"Error should name the missing argument {arg}: {error_msg}"


@pytest.mark.parametrize("tool_name,required_args", _tools_with_required_args())
def test_all_required_args_provided_works(tool_name: str, required_args: list[str]):
    """When all required arguments are provided, no error is raised (though the tool may still
    return an error for other reasons like unknown values).
    """
    args = {arg: "test_value" for arg in required_args}

    # For route_weights and resume_hint, we know they will return an error for unknown values,
    # but that's different from missing required arguments
    try:
        result = _call_tool(tool_name, args)
        # This is fine - the tool may return an error dict for business logic reasons
        assert isinstance(result, dict), f"Expected dict result, got {type(result)}"
    except ValueError as exc:
        error_msg = str(exc)
        # Should not be about missing required arguments
        for arg in required_args:
            assert (
                f"missing required argument '{arg}'" not in error_msg
            ), f"Should not get missing required argument error when all args provided: {error_msg}"


def test_unknown_task_type_returns_valid_types():
    """For route_weights, when an unknown task_type is provided, return valid task types."""
    result = _call_tool("route_weights", {"task_type": "nonsense"})
    assert isinstance(result, dict), f"Expected dict, got {type(result)}"
    assert "error" in result, f"Expected 'error' in result, got {result}"
    assert "nonsense" in result["error"], f"Error should mention 'nonsense': {result['error']}"
    assert "valid_task_types" in result, f"Expected 'valid_task_types' in result: {result}"
    assert isinstance(result["valid_task_types"], list), "valid_task_types should be a list"
    assert len(result["valid_task_types"]) > 0, "Expected at least one valid task type"
