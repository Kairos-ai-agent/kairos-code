"""Tool registry for agents.

Tools are instantiated per-project by the Orchestrator (so they share
the project's workspace + message bus). This module exposes the
factories.
"""
import os

from kairos.tools.checkpoint import CheckpointTool, checkpoint_round, list_checkpoints, checkout_checkpoint, ensure_repo
from kairos.tools.code_search import CodeSearchTool
from kairos.tools.data_analyze import DataAnalyzeTool
from kairos.tools.doc_read import DocReadTool
from kairos.tools.doc_search import DocSearchTool
from kairos.tools.file_edit import FileEditReplaceTool, FileEditTool, MultiEditTool
from kairos.tools.file_read import FileReadTool
from kairos.tools.find import FindTool
from kairos.tools.git_tool import GitTool
from kairos.tools.grep_tool import GrepTool
from kairos.tools.history_search import HistorySearchTool
from kairos.tools.make_document import MakeDocumentTool
from kairos.tools.output_ref import OutputRefGetTool
from kairos.tools.python_run import PythonRunTool
from kairos.tools.subagent import SubagentTool
from kairos.tools.terminal import TerminalTool
from kairos.tools.webfetch import WebFetchTool, WebSearchTool
from kairos.tools.xlsx_read import XlsxReadTool

__all__ = [
    "CheckpointTool",
    "checkpoint_round",
    "list_checkpoints",
    "checkout_checkpoint",
    "ensure_repo",
    "FileEditReplaceTool",
    "FileEditTool",
    "MultiEditTool",
    "OutputRefGetTool",
    "CodeSearchTool",
    "DataAnalyzeTool",
    "DocReadTool",
    "DocSearchTool",
    "FileReadTool",
    "FindTool",
    "GitTool",
    "GrepTool",
    "HistorySearchTool",
    "MakeDocumentTool",
    "PythonRunTool",
    "SubagentTool",
    "TerminalTool",
    "WebFetchTool",
    "WebSearchTool",
    "XlsxReadTool",
]


# ---------------------------------------------------------------------------
# P0-5: the child-interpreter tool is opt-in
# ---------------------------------------------------------------------------
#
# ``python_run`` launches a separate interpreter that keeps the FULL
# filesystem / subprocess / network reach of the Kairos process -- the module
# says so explicitly ("NOT a security sandbox"). It therefore is not offered
# to agents by default: an operator has to opt in with
# ``KAIROS_ENABLE_PYTHON_RUN=1``. The capability gate independently forces a
# real approval for it (see kairos.capabilities / kairos.approvals), so even
# when it is enabled it is never a silent FULL_AUTO action.
#
# ``__all__`` above is deliberately left as the catalog of *bundled classes*
# (the extensions API lists it, and a caller can always
# ``from kairos.tools.python_run import PythonRunTool`` directly). Removing
# the name from that catalog would break the existing export/listing tests;
# what the switch controls is the DEFAULT AGENT TOOL SET below.
PYTHON_RUN_ENV = "KAIROS_ENABLE_PYTHON_RUN"

_TRUTHY = {"1", "true", "yes", "on"}


def python_run_enabled() -> bool:
    """Is the opt-in child-interpreter tool available to agents (P0-5)?"""
    return (os.environ.get(PYTHON_RUN_ENV, "").strip().lower() in _TRUTHY)


def default_tool_classes() -> list:
    """Tool classes handed to agents by default (P0-5).

    Every bundled tool class except ``PythonRunTool``, which is appended only
    when :func:`python_run_enabled` is true. The Orchestrator (and any other
    builder of an agent tool table) must go through this helper -- or consult
    :func:`python_run_enabled` -- so ``python_run`` is absent from the agent's
    tools unless the operator explicitly opted in. Helpers re-exported in
    ``__all__`` (e.g. ``checkpoint_round``) are not tool classes and are
    skipped.
    """
    classes = []
    for attr in __all__:
        obj = globals().get(attr)
        if obj is None or not hasattr(obj, "name"):
            continue
        if obj is PythonRunTool and not python_run_enabled():
            continue
        classes.append(obj)
    return classes
