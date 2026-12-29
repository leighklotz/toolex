#!/usr/bin/env python3

#  **Usage examples**
# ask "what is the git status" | toolex.py --tools git | answer
# or
# ask "read file /tmp/test.txt" | toolex.py --tools file:read=*.txt | answer
# or (multiple restrictions)
# ask "run script and write log" | toolex.py --tools file:read=*.py:write=*.log | answer

# toolex: dict-grant transport to configure(), cap_match/self_scoped-aware visibility, patterned 'all'/'*' honored at runtime, minishell-aware preamble.

import logging
import importlib
import inspect
import json
import os
import requests
import sys
import fnmatch
from typing import get_origin, get_args, Union, Any, Dict, List, Annotated, get_type_hints
import argparse

from tooling import emit_invocation

# Logging configuration
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

# Configuration constants
VIA_API_CHAT_BASE = os.getenv("VIA_API_CHAT_BASE", "http://127.0.0.1:5000")
HX_MODEL = os.getenv("HX_MODEL", 'gemma-4-26b-qat-batch')
URL = f"{VIA_API_CHAT_BASE}/v1/chat/completions"
MAGIC_HEADER = "Content-Type: application/x-llm-history+json"
TOOLS_INFERENCE_TIMEOUT=600

# Capabilities that imply mutation (used to choose the correct imperative
# phrasing in per-tool permission descriptions).
_MUTATING_CAPS = frozenset({"write", "write_anywhere", "edit", "edit_anywhere"})


def generate_openai_schema(obj):
    """Generates an OpenAI tool schema using Strategic Docstrings and Annotated metadata."""
    sig = inspect.signature(obj)
    params = {}
    required = []
    type_hints = get_type_hints(obj, include_extras=True)

    for p in sig.parameters.values():
        p_name = p.name
        ann = type_hints.get(p_name, p.annotation)
        origin = get_origin(ann)
        args = get_args(ann)

        # Extract Description from Annotated or Docstring fallback
        description = p.name
        if origin is Annotated and args:
            for item in args[1:]:
                if isinstance(item, str):
                    description = item
                    break

        # Determine JSON Type mapping
        mapping = {str: "string", int: "integer", float: "number", bool: "bool"}

        if origin in (list, tuple, set) or (origin is None and hasattr(ann, '__origin__') and ann.__origin__ in (list, tuple, set)):
            json_type = "array"
            inner_type_obj = args[0] if args else str
            inner_type_name = mapping.get(inner_type_obj, "string")
            item_schema = {"type": inner_type_name}
        else:
            real_type = origin if origin in mapping else ann
            json_type = mapping.get(real_type, "string")
            item_schema = None

        params[p_name] = {
            "description": description,
            **({"type": json_type, "items": item_schema} if json_type == "array" else {"type": json_type})
        }

        if p.default is inspect.Parameter.empty:
            required.append(p_name)

    return {
        "type": "function",
        "function": {
            "name": obj.__name__,
            "description": (inspect.getdoc(obj) or "").strip(),
            "parameters": {
                "type": "object",
                "properties": params,
                "required": required
            },
        },
    }


def parse_permissions(args_list: List[str]) -> Dict[str, Dict[str, List[str]]]:
    """
    Syntax: one --tools SPEC per module. A colon separates capabilities
    within the module, a comma separates patterns within one capability,
    and = attaches a pattern list to a capability (no list -> wildcard "*").

    weather                            -> {"weather_tools": {"read": ["*"]}}
    git:read                           -> {"git_tools": {"read": ["*"]}}
    git:read:write                     -> {"git_tools": {"read": ["*"], "write": ["*"]}}
    file:read=*.py                     -> {"file_tools": {"read": ["*.py"]}}
    file:read=README.md,doc/*.md       -> {"file_tools": {"read": ["README.md", "doc/*.md"]}}
    file:read=README.md:write=*.new    -> {"file_tools": {"read": ["README.md"], "write": ["*.new"]}}
    minishell:write=a.txt:delete=b.txt -> {"minishell_tools": {"write": ["a.txt"], "delete": ["b.txt"]}}

    A bare module name grants read "*"; a bare capability grants "*";
    cap= keeps the legacy empty pattern grant [""] (denies everything).
    A pattern containing = is rejected: that was the legacy spelling of
    a further capability (mod:cap1=p1,cap2=p2), which now takes a colon.
    Multiple modules: repeat the --tools flag, one SPEC per module.
    """
    mapping: Dict[str, Dict[str, List[str]]] = {}

    def modkey(name: str) -> str:
        return name if name.endswith("_tools") else f"{name}_tools"

    for arg in args_list:
        arg = arg.strip()
        if not arg:
            continue
        try:
            parts = arg.split(":")
            mk = modkey(parts[0].strip())
            if len(parts) == 1:
                # bare module name: read access to everything
                mapping.setdefault(mk, {})["read"] = ["*"]
                continue
            for part in parts[1:]:
                part = part.strip()
                if not part:
                    continue
                if "=" in part:
                    cap, raw_pats = part.split("=", 1)
                    cap = cap.strip()
                    pats = [p.strip() for p in raw_pats.split(",") if p.strip()]
                    if not pats:
                        # cap= -> empty pattern grant [""] (denies all),
                        # same shape the legacy parser emitted
                        pats = [""]
                    bad = next((p for p in pats if "=" in p), None)
                    if bad is not None:
                        raise ValueError(
                            f"pattern {bad!r} contains = - a comma separates patterns "
                            f"within one capability; separate capabilities with a colon"
                        )
                else:
                    cap, pats = part, ["*"]
                if not cap:
                    raise ValueError(f"empty capability name in {arg!r}")
                mapping.setdefault(mk, {}).setdefault(cap, []).extend(pats)
        except ValueError as e:
            logger.warning("Ignoring malformed --tools entry %r: %s", arg, e)
    return mapping


def _qualified_tool_name(modname: str, func_name: str) -> str:
    """Build a globally-unique tool name: {short_module}_{func}."""
    short = modname[:-6] if modname.endswith("_tools") else modname
    return f"{short}_{func_name}"


def build_tools_from_modules(modules: List[Any], permission_map: Dict[str, Dict[str, List[str]]]):
    """Filters tools based on requested permissions.

    Visibility over the dict grant {cap: [patterns]}: the wildcard grants
    ('all' and '*') surface every declared tool; otherwise the tool's own
    cap_match decides — 'all' (the default) requires every _required_caps
    entry to be granted, 'any' accepts at least one.
    """
    tools = []
    for mod in modules:
        modname = mod.__name__
        # We only process modules specifically requested/mentioned via CLI to avoid implicit tool leakage
        if modname not in permission_map:
            continue

        user_caps = permission_map[modname]

        for name, obj in inspect.getmembers(mod, inspect.isfunction):
            if getattr(obj, "_is_toolex_tool", False):
                required_caps = getattr(obj, "_required_caps", {"read"})
                cap_match = getattr(obj, "_cap_match", "all")

                # A tool is visible if:
                # 1. the module grant carries a wildcard ('all' or '*'), OR
                # 2. its own cap_match rule is satisfied against the granted
                #    cap names: "all" -> every required cap granted,
                #    "any" -> at least one (minishell's shell).
                if "all" in user_caps or "*" in user_caps:
                    can_use = True
                elif cap_match == "any":
                    can_use = any(cap in user_caps for cap in required_caps)
                else:
                    can_use = all(cap in user_caps for cap in required_caps)

                if can_use:
                    qualified_name = _qualified_tool_name(modname, name)

                    # Per-operation imperative permission line (step 4).
                    # Only tools with path_args get a file-pattern sentence;
                    # tools without path_args (e.g. minishell shell) rely on
                    # the permission banner already embedded in their docstring.
                    path_args = getattr(obj, "_path_args", frozenset())
                    scoped_patterns = [
                        pattern for cap in required_caps
                        for pattern in user_caps.get(cap, [])
                    ]
                    if "all" in user_caps:
                        scoped_patterns.extend(user_caps["all"] or ["*"])
                    if "*" in user_caps:
                        scoped_patterns.extend(user_caps["*"])
                    if (scoped_patterns and "*" not in scoped_patterns
                            and not path_args
                            and not getattr(obj, "_self_scoped", False)):
                        raise ValueError(
                            f"Tool '{qualified_name}' cannot enforce scoped path grants"
                        )
                    schema = generate_openai_schema(obj)
                    schema["function"]["name"] = qualified_name
                    if path_args:
                        pats = scoped_patterns
                        if not pats:
                            pats = ["*"]
                        if required_caps & _MUTATING_CAPS:
                            if "*" in pats:
                                schema["function"]["description"] += "\nMay create/modify any path in the workdir."
                            else:
                                schema["function"]["description"] += f"\nMay create/modify ONLY paths matching: {', '.join(pats)}. Other paths are rejected."
                        else:
                            if "*" in pats:
                                schema["function"]["description"] += "\nMay read any path in the workdir."
                            else:
                                schema["function"]["description"] += f"\nMay read ONLY paths matching: {', '.join(pats)}. Other paths are rejected."

                    tools.append(schema)

    return tools


def execute_tool(mod_obj, func_name, *args, **kwargs):
    """Executes the tool function."""
    try:
        tool = getattr(mod_obj, func_name)
        result = tool(*args, **kwargs)
        return result
    except Exception as exc:
        raise RuntimeError(f"Execution of {func_name} failed: {exc}") from exc


def _serialize_result(result):
    """Serialize structured tool results while preserving the legacy fallback."""
    to_payload = getattr(result, "to_payload", None)
    if callable(to_payload):
        return to_payload()
    if isinstance(result, (dict, list, str, int, float, bool)):
        return result
    return {"result": str(result)}


def find_module_for_func(mod_registry, func_name):
    if func_name in mod_registry: return mod_registry[func_name]
    raise ValueError(f"Tool function {func_name} not found. This is a serious inference error.")


def _shell_preamble_part(caps: Dict[str, List[str]]) -> str:
    """The minishell clause of the session preamble, phrased with the module
    banner's own vocabulary (minishell_tools._scope_phrase words): one dominant
    scope per capability family, patterns stated, absence spelled out.

    `caps` is the module's grant dict; the wildcard '*' and the raw 'all'
    alias both rank above the *_anywhere caps, which dominate their scoped
    twins — the same precedence minishell_tools.PathGuard enforces, so the
    preamble cannot promise a scope the runtime would deny.
    """

    def _dominant(scoped: str, anywhere: str):
        # Mirrors PathGuard._dominant's precedence: wildcard first ('*' — the
        # normalized form of the CLI's 'all' grant, renamed in main() before
        # configure()), then the raw 'all' alias, then the anywhere cap, then
        # the scoped twin. 'all' ranks with the wildcard — above 'anywhere' —
        # not below it.
        if "*" in caps:
            return (True, caps["*"] or ["*"])
        wildcard = caps.get("all")
        if wildcard is not None:
            return (True, wildcard or ["*"])
        if anywhere in caps:
            return (True, caps[anywhere])
        if scoped in caps:
            return (False, caps[scoped])
        return None

    def _phrase(verb: str, scope):
        """Banner phrase for one capability family's dominant scope; None when
        the family is not granted at all. `scope` is _dominant's
        (anywhere, patterns) tuple."""
        if scope is None:
            return None
        anywhere, patterns = scope
        if not any(patterns):             # [] or [''] (minishell:read=)
            return "empty pattern grant — denies everything"
        phrase = f"{verb} anywhere" if anywhere else f"{verb} in the workdir"
        if list(patterns) != ["*"]:
            phrase += f" (paths matching: {', '.join(sorted(set(patterns)))})"
        return phrase

    read_phrase = _phrase("read", _dominant("read", "read_anywhere"))
    write_phrase = _phrase("write", _dominant("write", "write_anywhere"))
    if read_phrase is None and write_phrase is None:
        return "shell: no permissions"
    if read_phrase is None:
        read_phrase = "no read"
    if write_phrase is None:
        write_phrase = "no write"
    return f"shell: {read_phrase}; {write_phrase}"


def _build_session_preamble(permission_map: Dict[str, Dict[str, List[str]]]) -> str:
    """Step 5: one-sentence session preamble summarizing effective permissions.

    Costs ~10 tokens in the system prompt; makes the permission state
    unmissable even if the model skims individual tool descriptions.
    """
    parts: List[str] = []
    for modname, caps in sorted(permission_map.items()):
        short = modname[:-6] if modname.endswith("_tools") else modname
        if short == "minishell":
            parts.append(_shell_preamble_part(caps))
        elif short == "file":
            readable = caps.get("read", []) + caps.get("read_anywhere", [])
            writable = (caps.get("write", []) + caps.get("write_anywhere", [])
                        + caps.get("edit", []) + caps.get("edit_anywhere", []))
            if readable:
                if readable == ["*"]:
                    parts.append("readable files: *")
                else:
                    parts.append(f"readable files: {', '.join(readable)}")
            if writable:
                if writable == ["*"]:
                    parts.append("writable files: *")
                else:
                    parts.append(f"writable files: {', '.join(writable)}")
    if not parts:
        return ""
    return "Tool Permissions — " + "; ".join(parts) + "."


def main(args):
    numeric_level = getattr(logging, args.log_level.upper(), None)
    logger.setLevel(numeric_level if isinstance(numeric_level, int) else logging.INFO)

    if args.workspace_dir:
        os.environ["TOOLEX_WORKSPACE_DIR"] = args.workspace_dir

    messages = []
    header_line = sys.stdin.readline().strip()
    if header_line == MAGIC_HEADER:
        try: messages = json.load(sys.stdin)
        except Exception as e: logger.error(f"JSON error: {e}")

    # 1. Parse the complex restriction map (The "Single Source of Truth")
    permission_map = parse_permissions(args.tools)
    logger.debug("permission map: %s", permission_map)

    MODS_LIST, TOOL_EXECUTION_MAP = [], {}

    for modname in permission_map:
        try:
            mod = importlib.import_module(modname)
        except ImportError:
            logger.error("Module %s not found.", modname)
            continue
        MODS_LIST.append(mod)
        # Hand the module its granted caps and engine BEFORE tool schemas are
        # built: a module exposing configure() (minishell) narrows its runtime
        # capability grant and rewrites tool docstrings with the granted
        # command index. Without this call the module keeps its permissive
        # default ('*'), so '--tools minishell:read' would not be read-only.
        # The grant travels as the {cap: [patterns]} dict itself (R4) — the
        # old frozenset-of-names transport fail-closed to {} in the module.
        if hasattr(mod, "configure"):
            grant = dict(permission_map[modname])
            # 'all' is the CLI's spelling of the wildcard; rename it so the
            # module sees one vocabulary. Sibling caps survive the rename.
            if "all" in grant:
                grant["*"] = grant.pop("all") or ["*"]
            try:
                mod.configure(grant, args.engine)
            except ValueError as e:
                logger.error("Invalid %s configuration: %s", modname, e)
                sys.exit(2)
            logger.debug("configured %s: grant=%s engine=%s", modname, grant, args.engine)
        for name, obj in inspect.getmembers(mod, inspect.isfunction):
            if getattr(obj, "_is_toolex_tool", False):
                TOOL_EXECUTION_MAP[_qualified_tool_name(modname, name)] = mod

    try:
        TOOLS = build_tools_from_modules(MODS_LIST, permission_map)
    except ValueError as e:
        logger.error("Invalid tool permissions: %s", e)
        sys.exit(2)
    logger.debug("exposing %d tools: %s", len(TOOLS), [t["function"]["name"] for t in TOOLS])

    if args.tools and not TOOLS:
        logger.error("No tools resolved from --tools %s; refusing to run.", args.tools)
        sys.exit(2)

    # Step 5: inject a one-line session preamble as the first system message.
    preamble = _build_session_preamble(permission_map)
    if preamble:
        if messages and messages[0].get("role") == "system":
            existing = messages[0].get("content", "")
            if existing.startswith("Permissions — "):
                # Re-piped history: replace the stale preamble we wrote on a
                # previous invocation; keep whatever followed it.
                parts = existing.split("\n", 1)
                remainder = parts[1] if len(parts) > 1 else ""
                messages[0]["content"] = preamble + "\n" + remainder if remainder else preamble
            else:
                # Fresh leading system message (e.g. help.sh persona):
                # merge so we don't create two consecutive system messages.
                messages[0]["content"] = preamble + "\n" + existing
        else:
            messages.insert(0, {"role": "system", "content": preamble})
        logger.debug("session preamble: %s", preamble)

    executed_states = set()

    for round_n in range(args.total_iterations):
        #print(f"{round_n}/{args.total_iterations} ", file=sys.stderr)
        if messages and messages[-1].get("role") == "assistant" and not messages[-1].get("tool_calls"):
            print(MAGIC_HEADER)
            print(json.dumps(messages, default=str))
            emit_invocation('SPARKLES', f"{round_n}/{args.total_iterations}")
            break

        try:
            payload = {"model": HX_MODEL, "messages": messages}
            if TOOLS:
                payload["tools"] = TOOLS
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug("--- LLM REQUEST {round_n} ---\n%s", json.dumps(payload, indent=2))
            key = os.getenv("OPENAI_API_KEY", None)
            headers={"Authorization": f"Bearer {key}"} if key else None
            response = requests.post(URL, json=payload, headers=headers, timeout=TOOLS_INFERENCE_TIMEOUT).json()
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug("--- LLM RESPONSE {round_n} ---\n%s", json.dumps(response, indent=2))
            if "choices" not in response or not response["choices"]: break
        except Exception as e:
            logger.error(f"API Error: {e}"); break

        choice = response["choices"][0]
        if choice.get("finish_reason") == "tool_calls":
            assistant_msg = choice["message"]

            # Stall detection (infinite loop) – use canonical JSON for semantic comparison
            current_turn_calls = tuple(
                (c["function"]["name"],
                 json.dumps(json.loads(c["function"]["arguments"]), sort_keys=True))
                for c in assistant_msg.get("tool_calls", [])
            )

            if current_turn_calls in executed_states:
                messages.append({"role": "user", "content": "[System Error: Infinite Loop detected. Summarize and exit.]"})
                break
            executed_states.add(current_turn_calls)

            # Append assistant message to history (including reasoning if present)
            history_entry = {
                "role": "assistant",
                "content": assistant_msg.get("content"),
                "tool_calls": assistant_msg.get("tool_calls") or []
            }
            if not args.drop_tool_reasoning and "reasoning_content" in assistant_msg:
                history_entry["reasoning_content"] = assistant_msg["reasoning_content"]
            messages.append(history_entry)

            for call in assistant_msg["tool_calls"]:
                fn_name = call["function"]["name"]
                kwargs = json.loads(call["function"]["arguments"])

                try:
                    mod_obj = find_module_for_func(TOOL_EXECUTION_MAP, fn_name)
                    # Resolve the original function name from the qualified tool name
                    short_prefix = fn_name.split("_", 1)[0]
                    orig_func_name = fn_name[len(short_prefix) + 1:]
                    tool_func = getattr(mod_obj, orig_func_name)
                    sig = inspect.signature(tool_func)
                    req_caps = set(getattr(tool_func, "_required_caps", {"read"}))

                    # --- RUNTIME PATH ENFORCEMENT ---
                    allowed_patterns_for_this_call = []
                    modname = mod_obj.__name__
                    pm_entry = permission_map.get(modname, {})
                    if "all" in pm_entry:
                        # 'all' carries its own patterns (file:all=*.py); [] -> ["*"],
                        # mirroring configure()'s all→* normalization. Never widen.
                        allowed_patterns_for_this_call = list(pm_entry["all"]) or ["*"]
                    elif "*" in pm_entry:
                        allowed_patterns_for_this_call = list(pm_entry["*"])
                    else:
                        # For each required cap of this specific tool, get its allowed patterns
                        for rc in req_caps:
                            if rc in pm_entry:
                                allowed_patterns_for_this_call.extend(pm_entry[rc])

                    # anticonfabulation: a tool whose required capability was
                    # never granted (e.g. the confabulation 'read_file_anywhere' under
                    # 'file:read') previously slipped through here with NO path checks at all.
                    if not allowed_patterns_for_this_call:
                        raise ValueError(f"Access Denied: tool '{fn_name}' requires capabilities {sorted(req_caps)} not granted for module '{modname}'")

                    # Simple param check: only pass keys present in signature or allow **kwargs logic
                    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                    exec_args = kwargs if has_var_kw else {k: v for k, v in kwargs.items() if k in sig.parameters}

                    # Validate ONLY path-designated arguments against the allowed glob patterns.
                    # Non-path strings (content, search_string, edit_instructions, command_line,
                    # git args, …) pass through untouched.
                    _path_args: frozenset = getattr(tool_func, "_path_args", frozenset())
                    if ("*" not in allowed_patterns_for_this_call and not _path_args
                            and not getattr(tool_func, "_self_scoped", False)):
                        raise PermissionError(
                            f"Access Denied: tool '{fn_name}' cannot enforce scoped path grants"
                        )
                    if "*" not in allowed_patterns_for_this_call and _path_args:
                        for arg_name in _path_args & exec_args.keys():
                            arg_val = exec_args[arg_name]
                            if isinstance(arg_val, str) and not any(
                                fnmatch.fnmatch(arg_val, pat) for pat in allowed_patterns_for_this_call
                            ):
                                raise PermissionError(
                                    f"Access Denied: argument {arg_name}={arg_val!r} "
                                    f"does not match any allowed pattern {allowed_patterns_for_this_call}"
                                )

                    result = execute_tool(mod_obj, orig_func_name, **exec_args)
                except Exception as e:
                    logger.warning(f"Tool Error: {e}")
                    error_payload = json.dumps({"error": str(e)})
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": error_payload})
                    continue

                result = _serialize_result(result)
                messages.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps(result, default=str)
                })
                emit_invocation('SPARKLES', f"{round_n}/{args.total_iterations}")
        elif choice.get("finish_reason", '').lower() == 'stop':
            # Final Response
            messages.append(choice["message"])
            print(MAGIC_HEADER)
            print(json.dumps(messages, default=str))
            emit_invocation('SPARKLES', f"{round_n}/{args.total_iterations}")
            break
        elif choice.get("finish_reason", '').lower() == 'length':
            # The model hit its token limit. Emit the partial assistant message
            # as a terminal response instead of crashing the pipeline.
            logger.warning("Model response was truncated (finish_reason=length); emitting partial response.")
            messages.append(choice["message"])
            print(MAGIC_HEADER)
            print(json.dumps(messages, default=str))
            emit_invocation('X', f"{round_n}/{args.total_iterations}")
            break
        elif choice.get("finish_reason", '').lower() == 'error':
            # The model hit its token limit. Emit the partial assistant message
            # as a terminal response instead of crashing the pipeline.
            logger.warning("Model response was truncated (finish_reason=length); emitting partial response.")
            messages.append(choice["message"])
            print(MAGIC_HEADER)
            print(json.dumps(messages, default=str))
            emit_invocation('X', f"{round_n}/{args.total_iterations}")
            break
        else:
            choice.get("finish_reason", '').lower() == 'error'
            logger.error(f"Inference failed: finish_reason={finish_reason}")
            break

    else:
        # Fell through looop; force a final response
        messages.append(choice["message"])
        print(MAGIC_HEADER)
        print(json.dumps(messages, default=str))
        emit_invocation('SPARKLES', f"{round_n}/{args.total_iterations}")


__all__ = ["execute_tool", "main"]

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tools", action="append", default=[], help="Permission spec (repeatable)", metavar="SPEC")
    parser.add_argument("--log-level", type=str, choices=["DEBUG","INFO","WARNING","ERROR"], default="INFO")
    parser.add_argument("--workspace-dir", type=str, default=None)
    parser.add_argument("--engine", choices=["host", "podman"], default="host",
                        help="Execution engine for modules with a configure() hook (minishell)")
    parser.add_argument("--drop-tool-reasoning", action="store_true")
    parser.add_argument("--total-iterations", type=int, default=100)
    args = parser.parse_args()

    try:
        main(args)
    except KeyboardInterrupt:
        sys.exit(1)
