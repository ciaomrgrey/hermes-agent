"""Reject ephemeral evidence pointers before a Kanban terminal transition.

Pure lexical validation: no filesystem, board lookup, LLM, or argument rewriting.
Only top-level artifacts is exempt; the kernel preserves those files itself.
"""
import re


_WORKSPACE = re.compile(
    r"(?<![\w.-])(?:kanban/boards/[^/\s]+/workspaces/|workspaces/t_[^/\s`'\"<>]+)"
)
_TOOLS = frozenset({"kanban_complete", "kanban_request_review"})


def _cites_workspace(value):
    # Iterative traversal covers JSON objects (keys too) and arbitrarily nested arrays.
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if _WORKSPACE.search(item):
                return True
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def before_tool(tool_name="", args=None, **kwargs):
    if tool_name not in _TOOLS or not isinstance(args, dict):
        return None
    for field in ("summary", "result", "metadata"):
        if _cites_workspace(args.get(field)):
            # Do not echo arbitrary evidence text/keys: it can contain private data.
            return {
                "action": "block",
                "message": (
                    f"Kanban evidence retention: {field} cites a temporary Kanban workspace "
                    "that may be pruned at completion. No transition was executed. "
                    "Attach the file first with kanban_attach, or pass it in top-level artifacts "
                    "so the kernel copies it; remove the workspace citation from summary, result "
                    "and metadata. Cite the returned attachment id or a retained profile-local "
                    "path instead. Only top-level artifacts may contain workspace paths."
                ),
            }
    return None
