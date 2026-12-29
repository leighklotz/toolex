#!/usr/bin/env python3
"""hxdoc_tools — command documentation lookup for toolex.

The command index is injected into the `hxdoc` tool description. Discovery
uses documentation filenames only; file contents are read only when a valid
command is requested. `hxdoc` requires `read` capability.

HXDOC_DIR is required at module load time. Relative paths are resolved
against TOOLEX_WORKSPACE_DIR (or the current working directory). Non-command
documents, including hxdoc_tools.md, are excluded from the index.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

import tooling
from tooling import discover_tools, emit_invocation, tool


_WORKSPACE = Path(os.environ.get("TOOLEX_WORKSPACE_DIR", os.getcwd())).resolve()

# This is a required load-time configuration, not an optional fallback.
_doc_dir_override = os.environ.get("HXDOC_DIR")
if not _doc_dir_override:
    raise RuntimeError(
        "HXDOC_DIR must be set to the command documentation directory"
    )

_DOC_DIR = Path(_doc_dir_override)
if not _DOC_DIR.is_absolute():
    _DOC_DIR = _WORKSPACE / _DOC_DIR
_DOC_DIR = _DOC_DIR.resolve()

# These Markdown files describe toolex or its documentation generator; they
# are not commands and must not appear in the injected command index.
_NON_COMMAND_DOCS = frozenset({
    "README.md",
    "makedoc.md",
    "tools.md",
    "hxdoc_tools.md",
})

_COMMANDS: dict[str, Path] = {}
_BASE_DOC = ""


def _discover_commands() -> dict[str, Path]:
    """Map command names to documentation paths using filenames only."""
    if not _DOC_DIR.is_dir():
        return {}
    return {
        path.stem: path
        for path in sorted(_DOC_DIR.glob("*.md"), key=lambda p: p.name)
        if path.is_file() and path.name not in _NON_COMMAND_DOCS
    }


def _command_index() -> str:
    # One comma-separated line; do not emit one command per line.
    return (
        "\n\nAvailable commands: "
        + ", ".join(sorted(_COMMANDS))
        + "\nUse hxdoc with one exact command name to return its Markdown documentation."
    )


def _refresh_doc() -> None:
    """Rebuild the description without accumulating duplicate indexes."""
    global _BASE_DOC
    _BASE_DOC = (hxdoc.__doc__ or "").split("\n\nAvailable commands:")[0].rstrip()
    hxdoc.__doc__ = _BASE_DOC + _command_index()


def configure(grant, engine: str = "host"):
    """Called by toolex before schema generation; grants are not required."""
    global _COMMANDS
    _COMMANDS = _discover_commands()
    _refresh_doc()


@tool("read")
def hxdoc(
    command: Annotated[str, "One exact command name from the injected command index."]
) -> str:
    """Return the Markdown documentation for a command.

    The documentation file is named `<command>.md` in the commands documentation
    directory. Unknown commands are rejected rather than treated as paths.
    """
    emit_invocation("DOCUMENTATION", command)
    if not _COMMANDS:
        _COMMANDS.update(_discover_commands())

    if command not in _COMMANDS:
        available = ", ".join(sorted(_COMMANDS))
        raise ValueError(f"Unknown command {command!r}. Available commands: {available}")

    path = _COMMANDS[command]
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise FileNotFoundError(
            f"Documentation not found for command {command!r}: {path}"
        ) from None
    except Exception as exc:
        raise RuntimeError(
            f"Error reading documentation for {command!r}: {exc}"
        ) from exc


_COMMANDS = _discover_commands()
_BASE_DOC = (hxdoc.__doc__ or "").strip()
# Always rebuild the description so configure() and schema generation use the
# same index, without duplicating it on repeated configuration.
hxdoc.__doc__ = _BASE_DOC + _command_index()


__all__ = discover_tools(globals(), __name__)
