"""
MCP-facing behavior shared by every tool: failure flags and parameter docs.

Tool functions report failures as {"error": ...} so they stay easy to call and
test directly. MCP clients need is_error instead, or a failure reads as a result.
"""

import functools
import inspect
import json
import re
from typing import Any, Dict, Optional, Tuple

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

_ARGS_RE = re.compile(
    r"^Args:[ \t]*\n(?P<body>(?:[ \t]+\S.*(?:\n|$)|[ \t]*\n)+)", re.MULTILINE
)
_ENTRY_RE = re.compile(r"(?P<name>\w+)\s*:\s*(?P<text>.*)")


def annotate(
    title: str,
    *,
    writes: bool = False,
    destructive: bool = False,
    idempotent: bool = True,
    local: bool = False,
) -> ToolAnnotations:
    """Build a tool's MCP hints. The default is a read-only remote lookup."""
    return ToolAnnotations(
        title=title,
        read_only_hint=not (writes or destructive),
        destructive_hint=destructive,
        idempotent_hint=idempotent,
        open_world_hint=not local,
    )


def split_args_section(docstring: str) -> Tuple[str, Dict[str, str]]:
    """Return the docstring without its Args section, and that section's entries."""
    doc = inspect.cleandoc(docstring or "")
    match = _ARGS_RE.search(doc)
    if match is None:
        return doc, {}
    lines = [line for line in match["body"].splitlines() if line.strip()]
    margin = len(lines[0]) - len(lines[0].lstrip())
    entries: Dict[str, str] = {}
    name = ""
    for line in lines:
        entry = _ENTRY_RE.fullmatch(line.strip())
        if entry and len(line) - len(line.lstrip()) == margin:
            name = entry["name"]
            entries[name] = entry["text"].strip()
        elif name:
            entries[name] = f"{entries[name]} {line.strip()}".strip()
    before, after = doc[: match.start()].rstrip(), doc[match.end() :].strip()
    return "\n\n".join(part for part in (before, after) if part), entries


def failure_message(result: Any) -> Optional[str]:
    """Return the message if a tool result is a failure report, else None."""
    if isinstance(result, list):
        # A longer entry is a per-item result, e.g. one unverified citation.
        if len(result) != 1 or not isinstance(result[0], dict) or set(result[0]) != {"error"}:
            return None
        result = result[0]
    if not isinstance(result, dict) or not result.get("error"):
        return None
    details = {key: value for key, value in result.items() if key != "error"}
    message = str(result["error"])
    return f"{message}\nDetails: {json.dumps(details, default=str)}" if details else message


def _raise_failures(fn):
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        result = await fn(*args, **kwargs)
        message = failure_message(result)
        if message is not None:
            raise ToolError(message)
        return result

    return wrapper


class ResearchMCP(MCPServer):
    """MCPServer that applies this module's rules to every registered tool."""

    def add_tool(self, fn, name=None, **kwargs) -> None:
        super().add_tool(_raise_failures(fn), name=name, **kwargs)
        tool = self._tool_manager.get_tool(name or fn.__name__)
        tool.description, entries = split_args_section(tool.description)
        for parameter, text in entries.items():
            tool.parameters["properties"][parameter].setdefault("description", text)
