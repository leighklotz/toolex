#!/usr/bin/env python3
from __future__ import annotations

import logging
import os
import sys
import subprocess
import shlex
from typing import Dict, List, Optional, Any, Callable
from functools import wraps
from dataclasses import dataclass

ICON_EMOJI = {
    'ROBOT'      : "\U0001F916\ufe0f",  # 🤖️
    'X'          : "\u274C\ufe0f",      # ❌️
    'SANDBOX'    : "\U0001F3D6\ufe0f",  # 🏖️️
    'COCOSHELL'  : "\U0001F965\ufe0f",  # 🥥
    'INBOX'      : "\U0001F4E5\ufe0f",  # 📥
    'MULTIINBOX' : "\U0001F4E5\ufe0f\u2733\ufe0f",  # 📥✳️ 
    'SAVE'       : "\U0001F4BE\ufe0f",  # 💾
    'WRITE'      : "\U0000270F\ufe0f",  # ✏️
    'SEARCH'     : "\U0001F50D\ufe0f",  # 🔍
    'SEARCHCASE' : "\U00001F521\ufe0f", # 🔍🔡
    'SPARKLES'   : "\u2728\ufe0f",      # ✨
    'ROCKET'     : "\u0001F680\ufe0f",  # 🚀
    'DOCUMENTATION': "\U0001F4DC\ufe0f" # 📜️
}

ICON_TEXT = {
    'ROBOT'      : "\U0001F916\ufe0e",  # 🤖︎
    'X'          : "\u274C\ufe0e",      # ❌︎
    'SANDBOX'    : "\U0001F3D6\ufe0e",  # 🏖︎️
    'COCOSHELL'  : "\U0001F965\ufe0e",  # 🥥︎
    'INBOX'      : "\U0001F4E5\ufe0e",  # 📥︎
    'MULTIINBOX' : "\U0001F4E5\ufe0e\u2733\ufe0e",  # 📥︎✳︎ 
    'SAVE'       : "\U0001F4BE\ufe0e",  # 💾︎
    'WRITE'      : "\u270F\ufe0e",      # ✒︎
    'SEARCH'     : "\U0001F50D\ufe0e",  # 🔍︎
    'SEARCHCASE' : "\U0001F50D\ufe0e\U00001F521\ufe0f", #🔍︎🔡︎︎
    'SPARKLES'   : "\u2728\ufe0e",      # ✨︎
    'ROCKET'     : "\U0001F680\ufe0e",  # 🚀︎
    'DOCUMENTATION': "\U0001F4DC\ufe0e" # 📜︎
}


# --- SANDBOX CONFIGURATION ---
# TODO: move elsewhere
SANDBOX_CONFIG = {
    "image": "toolex-sandbox",          # The image you built with Podman
    "host_data_dir": os.environ.get("TOOLEX_WORKSPACE_DIR", os.getcwd()), # What the LLM sees as /workspace
}

# Logging
logger = logging.getLogger(__name__)

def tool(capabilities=None, *, path_args=None, self_scoped=False, cap_match: str = "all"):
    """
    Decorator that marks a function as an LLM-callable tool with specific permissions.
    Handles various calling styles for flexibility:
        @tool                 -> No capabilities (defaults to empty set)
        @tool("write")         -> Single capability string
        @tool(["read", "exec"]) -> Multiple capability list/tuple
        @tool()                -> Explicitly no capabilities

    path_args:
        Optional frozenset of parameter names that represent file-system paths
        (or glob patterns).  toolex.py's runtime enforcement validates *only*
        these arguments against the session's allowed glob patterns.  Omit for
        tools whose parameters are never paths (e.g. git).

    self_scoped:
        True for tools that enforce the session's path grants inside their own
        execution engine (e.g. minishell, whose interpreter validates every
        stage's path operands before dispatch). Such tools are exempt from
        toolex's "cannot enforce scoped path grants" checks at schema-build and
        at call time; capability checks still apply.

    cap_match:
        "all" (default): the tool is visible when every capability in
        _required_caps is granted. "any": visible when at least one is
        granted (opt-in; minishell's shell uses it).

    The decorator also prepends a "Capabilities: …" header to the function's
    docstring so the OpenAI schema generator (which reads inspect.getdoc)
    always includes the capability line in the tool description.
    """
    # Case 1: User used @tool (no parentheses). 'capabilities' is the function being decorated.
    if callable(capabilities):
        func = capabilities
        func._is_toolex_tool = True
        func._required_caps = set()
        func._path_args = frozenset()
        func._self_scoped = False
        func._cap_match = "all"
        return func

    def decorator(f: Callable) -> Callable:
        if isinstance(capabilities, str):
            caps_set = set(capabilities.split())
        elif isinstance(capabilities, (list, tuple)):
            caps_set = set(capabilities)
        else:
            caps_set = set()

        f._is_toolex_tool = True
        f._required_caps = caps_set
        f._path_args = frozenset(path_args) if path_args else frozenset()
        f._self_scoped = bool(self_scoped)
        f._cap_match = cap_match if cap_match in ("all", "any") else "all"

        # Render the capability into the docstring so it appears in the
        # generated tool schema description — a uniform, machine-parseable
        # header that never drifts from the grant.
        if caps_set:
            cap_header = f"Capabilities: {' '.join(sorted(caps_set))}"
            existing_doc = (f.__doc__ or "").strip()
            f.__doc__ = cap_header + "\n" + existing_doc if existing_doc else cap_header

        return f

    # Case 2 & 3: User used @tool(...) or @tool(). Return the decorator factory.
    return decorator

# --- HOST EXECUTION ---
def bash_wrap(name: str, cmd: List[str]):
    """Runs the command directly on host machine."""
    def decorator(f: Callable) -> Callable:
        @wraps(f)
        def wrapper(*args, **kwargs) -> Dict[str, Any]:
            payload = None
            if args and not isinstance(args[0], (dict, list)):
                payload = args[0]
            elif "args" in kwargs:
                payload = kwargs["args"]

            arg_payload = str(payload).strip() if payload is not None else ""

            rocket = ICON_EMOJI['ROCKET']if os.getenv("HX_ICON_STYLE", "emoji") == "emoji" else ICON_TEXT['ROCKET']
            print(f"{rocket}{' '.join(cmd)} {arg_payload}", file=sys.stderr, end='', flush=True)
            return run_bash_tool(name, cmd, arg_payload)
        return wrapper
    return decorator

def run_bash_tool(name: str, cmd: List[str], args: Optional[str] = "") -> Dict[str, Any]:
    """Runs the command directly on host machine. Returns stderr on failure."""
    args_list = shlex.split(args) if args.strip() else []
    full_cmd = list(cmd) + args_list

    try:
        result = subprocess.run(
            full_cmd,
            cwd=os.getcwd(),
            capture_output=True,
            text=True,
            check=True
        )
        return {name: result.stdout.strip()}
    except subprocess.CalledProcessError as exc:
        # CRITICAL FIX: Return the actual error from Git so the LLM knows WHY it failed.
        error_report = f"Command '{' '.join(full_cmd)}' exited with status {exc.returncode}.\nSTDERR: {exc.stderr.strip()}"
        return {name: error_report}
    except Exception as exc:
        return {name: f"System Error: {str(exc)}"}

# --- PODMAN SANDBOX ---
def sandbox_wrap(name: str, cmd: List[str]):
    """Wraps a function so it executes inside a Podman container."""
    def decorator(f: Callable) -> Callable:
        @wraps(f)
        def wrapper(*args, **kwargs) -> Dict[str, Any]:
            payload = None
            if args and not isinstance(args[0], (dict, list)):
                payload = args[0]
            elif "args" in kwargs:
                payload = kwargs["args"]

            arg_payload = str(payload).strip() if payload is not None else ""

            print(f"{SANDBOX_EMOJI} [SANDBOX {name}]: {' '.join(cmd)} {arg_payload}".rstrip(), file=sys.stderr)
            return run_podman_tool(name, cmd, arg_payload, f._required_caps if hasattr(f, '_required_caps') else set())
        return wrapper
    return decorator

def run_podman_tool(name: str, base_cmd: List[str], args: str, caps: set) -> Dict[str, Any]:
    """Executes a command inside a Podman container."""
    mount_mode = "rw" if "write" in caps else "ro"
    args_list = shlex.split(args) if args.strip() else []
    tool_argv = list(base_cmd) + args_list

    podman_cmd = [
        "podman", "run", "--rm",
        "--net", "none", # No internet!
        "--workdir", "/workspace",
        "-v", f"{SANDBOX_CONFIG['host_data_dir']}:/workspace:{mount_mode}",
        SANDBOX_CONFIG["image"],
    ] + tool_argv

    try:
        result = subprocess.run(podman_cmd, capture_output=True, text=True)
        if result.returncode == 0:
            return {name: result.stdout.strip()}
        else:
            return {name: f"Container Error (Exit {result.returncode}):\n{result.stderr.strip()}"}
    except Exception as exc:
        return {name: f"Sandbox System Error: {str(exc)}"}

def discover_tools(namespace: Dict[str, Any], module_name: str) -> List[str]:
    """Scans namespace for tools belonging to the current module."""
    return [
        name for name, obj in namespace.items()
        if getattr(obj, "_is_toolex_tool", False)
        and getattr(obj, "__module__", None) == module_name
    ]

# --- EVENG LOGGING ---
def emit_invocation(tool_icon_name: str, *args, **kwargs) -> None:
    """Print one text fragment to stderr:  🤖<icon> [bare_val] key="val"
    Positional args are printed as bare values; kwargs are printed as key="val".
    """
    parts = []

    # 1. Handle bare values (positional args)
    for v in args:
        if isinstance(v, str):
            parts.append(f'{v}')
        elif isinstance(v, bool):
            parts.append('true' if v else 'false')
        else:
            parts.append(f"{v!r}")

    # 2. Handle labeled values (keyword args)
    for k, v in kwargs.items():
        if isinstance(v, str):
            parts.append(f'{k}="{v}"')
        elif isinstance(v, bool):
            parts.append(f"{k}={'true' if v else 'false'}")
        else:
            parts.append(f"{k}={v!r}")

    icons = ICON_EMOJI if os.getenv("HX_ICON_STYLE", "emoji") == "emoji" else ICON_TEXT
    # hack to avoid newline at end of inference turn
    if tool_icon_name == 'SPARKLES':
        line = f"{icons['ROBOT']}{icons[tool_icon_name]}{' '.join(parts)}"
    else:
        line = f"\n{icons['ROBOT']}{icons[tool_icon_name]}{' '.join(parts)}"
    print(line, file=sys.stderr, flush=True, end='')


# --- TOOL ERRORS ---
@dataclass
class ToolError(ValueError):           # ValueError keeps `pytest.raises(ValueError)` call sites valid
    tool: str = ""
    reason: str = ""
    option: str | None = None          # the offending option root, e.g. "-i", "--compress-program"
    exit_code: int | None = None
    code: str = "error"                # machine class: "option_disabled", "path_denied", ...

    def __post_init__(self):
        super().__init__(self.reason)

class OptionDisabled(ToolError):
    def __post_init__(self):
        if self.code == "error": self.code = "option_disabled"
        if self.exit_code is None: self.exit_code = 1
        super().__post_init__()

class PathDenied(ToolError):
    def __post_init__(self):
        if self.code == "error": self.code = "path_denied"
        if self.exit_code is None: self.exit_code = 126
        super().__post_init__()

class OperandDenied(ToolError):
    def __post_init__(self):
        if self.code == "error": self.code = "operand_denied"
        if self.exit_code is None: self.exit_code = 1
        super().__post_init__()

class ToolFailed(ToolError): pass

