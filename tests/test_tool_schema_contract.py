"""Every advertised tool must tell the model what to put in it.

The 2026-11-18 incident: ``terminal`` inherited ``BaseTool.to_schema``, which
advertises ``{"properties": {}, "required": None, "additionalProperties":
False}`` -- a tool that accepts no parameters at all. A model honouring that
contract can only send ``terminal({})``, which the tool then refuses with
"No command provided". Six such calls were logged in one project, while
``find`` / ``git`` calls in the same turns carried correct arguments: those
tools declare their own schema, ``terminal`` did not.

These are contract tests, not behaviour tests: they read the same dict the
model reads.
"""
from __future__ import annotations

import pytest

from kairos.skeleton.general_tools import general_tools
from kairos.tools.terminal import TerminalTool


def test_no_general_lane_tool_advertises_an_empty_parameter_list(tmp_path):
    """An empty ``properties`` is an unusable contract, not a no-arg tool."""
    tools = general_tools(tmp_path)
    assert tools, "the general lane advertises no tools at all"
    empty = []
    for tool in tools:
        params = tool.to_schema().get("parameters") or {}
        if not (params.get("properties") or {}):
            empty.append(tool.name)
    assert empty == [], f"tools with no declared parameters: {empty}"


@pytest.mark.parametrize("name,required", [
    ("terminal", "command"),
    ("file_read", "path"),
    ("file_write", "path"),
    ("grep", "pattern"),
])
def test_required_parameters_are_declared(tmp_path, name, required):
    tool = next(t for t in general_tools(tmp_path) if t.name == name)
    params = tool.to_schema()["parameters"]
    assert required in (params.get("properties") or {}), (
        f"{name} does not describe '{required}'")
    assert required in (params.get("required") or []), (
        f"{name} does not mark '{required}' as required")


def test_terminal_command_is_the_documented_first_parameter():
    """The exact regression: terminal must describe and require ``command``."""
    schema = TerminalTool().to_schema()
    params = schema["parameters"]
    command = params["properties"]["command"]
    assert command["type"] == "string"
    assert command.get("description"), "the model gets no hint what to put here"
    assert params["required"] == ["command"]
    assert params["properties"].keys() >= {"command", "cwd"}


def test_terminal_schema_names_a_parameter_execute_accepts():
    """A schema that names something ``execute`` cannot take is a lie."""
    import inspect

    accepted = set(inspect.signature(TerminalTool.execute).parameters)
    for name in TerminalTool().to_schema()["parameters"]["properties"]:
        assert name in accepted, f"schema advertises unknown parameter {name!r}"
