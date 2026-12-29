#!/usr/bin/env python3

#  **Usage examples**
# ask "what is the git status" | toolex.py --tools git | answer
# or
# ask "read file /tmp/test.txt" | toolex.py --tools file:read=*.txt | answer
# or (multiple restrictions)
# ask "run script and write log" | toolex.py --tools file:read=*.py:write=*.log | answer

import argparse
import fnmatch
import importlib
import inspect
import json
import logging
import os
import sys
from typing import Annotated, Any, Dict, List, get_args, get_origin, get_type_hints

import requests

from tooling import emit_invocation

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

VIA_API_CHAT_BASE = os.getenv("VIA_API_CHAT_BASE", "http://127.0.0.1:5000")
HX_MODEL = os.getenv("HX_MODEL", "gemma-4-26b-qat-batch")
URL = f"{VIA_API_CHAT_BASE}/v1/chat/completions"
MAGIC_HEADER = "Content-Type: application/x-llm-history+json"
TOOLS_INFERENCE_TIMEOUT = 600

_MUTATING_CAPS = frozenset({"write", "write_anywhere", "edit", "edit_anywhere"})
_CONVERSATION_ROLES = frozenset({"system", "user", "assistant", "tool"})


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

        description = p.name
        if origin is Annotated and args:
            for item in args[1:]:
                if isinstance(item, str):
                    description = item
                    break

        mapping = {str: "string", int: "integer", float: "number", bool: "bool"}

        if origin in (list, tuple, set) or (
            origin is None
            and hasattr(ann, "__origin__")
            and ann.__origin__ in (list, tuple, set)
        ):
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
            **(
                {"type": json_type, "items": item_schema}
                if json_type == "array"
                else {"type": json_type}
            ),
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
                "required": required,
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
                        pats = [""]
                    bad = next((p for p in pats if "=" in p), None)
                    if bad is not None:
                        raise ValueError(
                            f"pattern {bad!r} contains = - a comma separates patterns "
                            "within one capability; separate capabilities with a colon"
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


def build_tools_from_modules(
    modules: List[Any], permission_map: Dict[str, Dict[str, List[str]]]
):
    """Filters tools based on requested permissions."""
    tools = []
    for mod in modules:
        modname = mod.__name__
        if modname not in permission_map:
            continue

        user_caps = permission_map[modname]

        for name, obj in inspect.getmembers(mod, inspect.isfunction):
            if getattr(obj, "_is_toolex_tool", False):
                required_caps = getattr(obj, "_required_caps", {"read"})
                cap_match = getattr(obj, "_cap_match", "all")

                if "all" in user_caps or "*" in user_caps:
                    can_use = True
                elif cap_match == "any":
                    can_use = any(cap in user_caps for cap in required_caps)
                else:
                    can_use = all(cap in user_caps for cap in required_caps)

                if can_use:
                    qualified_name = _qualified_tool_name(modname, name)
                    path_args = getattr(obj, "_path_args", frozenset())
                    scoped_patterns = [
                        pattern
                        for cap in required_caps
                        for pattern in user_caps.get(cap, [])
                    ]
                    if "all" in user_caps:
                        scoped_patterns.extend(user_caps["all"] or ["*"])
                    if "*" in user_caps:
                        scoped_patterns.extend(user_caps["*"])
                    if (
                        scoped_patterns
                        and "*" not in scoped_patterns
                        and not path_args
                        and not getattr(obj, "_self_scoped", False)
                    ):
                        raise ValueError(
                            f"Tool '{qualified_name}' cannot enforce scoped path grants"
                        )
                    schema = generate_openai_schema(obj)
                    schema["function"]["name"] = qualified_name
                    if path_args:
                        pats = scoped_patterns or ["*"]
                        if required_caps & _MUTATING_CAPS:
                            if "*" in pats:
                                schema["function"]["description"] += (
                                    "\nMay create/modify any path in the workdir."
                                )
                            else:
                                schema["function"]["description"] += (
                                    f"\nMay create/modify ONLY paths matching: {', '.join(pats)}. "
                                    "Other paths are rejected."
                                )
                        else:
                            if "*" in pats:
                                schema["function"]["description"] += (
                                    "\nMay read any path in the workdir."
                                )
                            else:
                                schema["function"]["description"] += (
                                    f"\nMay read ONLY paths matching: {', '.join(pats)}. "
                                    "Other paths are rejected."
                                )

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
    if func_name in mod_registry:
        return mod_registry[func_name]
    raise ValueError(
        f"Tool function {func_name} not found. This is a serious inference error."
    )


def _shell_preamble_part(caps: Dict[str, List[str]]) -> str:
    """Build the minishell clause of the session permission preamble."""

    def _dominant(scoped: str, anywhere: str):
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
        if scope is None:
            return None
        anywhere, patterns = scope
        if not any(patterns):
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
    """Build a one-line system preamble summarizing effective permissions."""
    parts: List[str] = []
    for modname, caps in sorted(permission_map.items()):
        short = modname[:-6] if modname.endswith("_tools") else modname
        if short == "minishell":
            parts.append(_shell_preamble_part(caps))
        elif short == "file":
            readable = caps.get("read", []) + caps.get("read_anywhere", [])
            writable = (
                caps.get("write", [])
                + caps.get("write_anywhere", [])
                + caps.get("edit", [])
                + caps.get("edit_anywhere", [])
            )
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


# --- Conversation and inference state machine ---


def _valid_tool_call(call: Any) -> bool:
    if not isinstance(call, dict):
        return False
    function = call.get("function")
    return (
        isinstance(call.get("id"), str)
        and bool(call["id"])
        and isinstance(function, dict)
        and isinstance(function.get("name"), str)
        and bool(function["name"])
        and isinstance(function.get("arguments"), str)
    )


def _conversation_state(messages: Any) -> str:
    """Return inference, tools, resolved, or invalid for a message history."""
    if not isinstance(messages, list) or not messages:
        return "invalid"

    for message in messages:
        if not isinstance(message, dict):
            return "invalid"
        role = message.get("role")
        if role not in _CONVERSATION_ROLES:
            return "invalid"
        if role in {"system", "user"}:
            if not isinstance(message.get("content"), str):
                return "invalid"
        elif role == "tool":
            if not isinstance(message.get("content"), str) or not isinstance(
                message.get("tool_call_id"), str
            ):
                return "invalid"
        else:
            content = message.get("content")
            if content is not None and not isinstance(content, str):
                return "invalid"
            if "tool_calls" in message and message["tool_calls"] is not None:
                calls = message["tool_calls"]
                if not isinstance(calls, list) or not all(
                    _valid_tool_call(call) for call in calls
                ):
                    return "invalid"
            else:
                calls = []
            if not calls and not isinstance(content, str):
                return "invalid"

    last = messages[-1]
    role = last["role"]
    if role in {"user", "tool"}:
        return "inference"
    if role != "assistant":
        return "invalid"
    if last.get("tool_calls"):
        return "tools"
    content = last.get("content")
    return "resolved" if isinstance(content, str) and bool(content) else "invalid"


def _read_conversation() -> List[Dict[str, Any]]:
    """Read and structurally validate a header-prefixed or bare JSON history."""
    raw = sys.stdin.read()
    if not raw.strip():
        raise ValueError("no conversation JSON on stdin")

    first_line, separator, remainder = raw.partition("\n")
    if first_line.strip() == MAGIC_HEADER:
        raw = remainder if separator else ""
    try:
        messages = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"invalid conversation JSON: {exc}") from exc

    if _conversation_state(messages) == "invalid":
        raise ValueError(
            "conversation history is empty, malformed, or has an invalid final role"
        )
    return messages


def _parse_choice(response: Any):
    """Validate an inference response and return its message and finish reason."""
    if not isinstance(response, dict):
        raise ValueError("inference response is not a JSON object")
    choices = response.get("choices")
    if (
        not isinstance(choices, list)
        or not choices
        or not isinstance(choices[0], dict)
    ):
        raise ValueError("inference response has no valid choices[0]")
    choice = choices[0]
    message = choice.get("message")
    finish_reason = choice.get("finish_reason")
    if not isinstance(finish_reason, str) or not finish_reason:
        raise ValueError("inference choice has no finish_reason")
    if _conversation_state([message]) == "invalid":
        raise ValueError("inference choice has a malformed assistant message")
    return message, finish_reason.lower()


def _emit_history(
    messages, round_n: int, total_iterations: int, icon: str = "SPARKLES"
) -> None:
    """Emit only successful, resolved terminal histories."""
    if _conversation_state(messages) != "resolved":
        raise ValueError("refusing to emit an unresolved conversation history")
    print(MAGIC_HEADER)
    print(json.dumps(messages, default=str))
    emit_invocation(icon, f"{round_n}/{total_iterations}")


def _canonical_tool_calls(assistant_msg) -> tuple:
    """Canonicalize calls for stall detection, including malformed arguments."""
    states = []
    for call in assistant_msg.get("tool_calls", []):
        function = call["function"]
        raw_arguments = function["arguments"]
        try:
            parsed = json.loads(raw_arguments)
            canonical = json.dumps(
                parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            states.append((function["name"], True, canonical))
        except Exception:
            # Execution reports malformed JSON as a per-tool error.  Keep its
            # raw representation here so stall detection remains total.
            states.append((function["name"], False, raw_arguments))
    return tuple(states)


def _execute_tool_calls(
    messages,
    assistant_msg,
    tool_execution_map,
    permission_map,
    round_n: int,
    total_iterations: int,
) -> None:
    """Execute every pending call, converting each failure to a tool message."""
    for call in assistant_msg["tool_calls"]:
        fn_name = call["function"]["name"]
        try:
            # Malformed model output becomes a tool result, not a loop crash.
            kwargs = json.loads(call["function"]["arguments"])
            if not isinstance(kwargs, dict):
                raise ValueError("tool arguments must be a JSON object")

            mod_obj = find_module_for_func(tool_execution_map, fn_name)
            short_prefix = fn_name.split("_", 1)[0]
            orig_func_name = fn_name[len(short_prefix) + 1 :]
            tool_func = getattr(mod_obj, orig_func_name)
            sig = inspect.signature(tool_func)
            req_caps = set(getattr(tool_func, "_required_caps", {"read"}))

            allowed_patterns_for_this_call = []
            modname = mod_obj.__name__
            pm_entry = permission_map.get(modname, {})
            if "all" in pm_entry:
                allowed_patterns_for_this_call = list(pm_entry["all"]) or ["*"]
            elif "*" in pm_entry:
                allowed_patterns_for_this_call = list(pm_entry["*"])
            else:
                for rc in req_caps:
                    if rc in pm_entry:
                        allowed_patterns_for_this_call.extend(pm_entry[rc])

            if not allowed_patterns_for_this_call:
                raise ValueError(
                    f"Access Denied: tool '{fn_name}' requires capabilities "
                    f"{sorted(req_caps)} not granted for module '{modname}'"
                )

            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            )
            exec_args = (
                kwargs
                if has_var_kw
                else {k: v for k, v in kwargs.items() if k in sig.parameters}
            )

            path_args: frozenset = getattr(tool_func, "_path_args", frozenset())
            if (
                "*" not in allowed_patterns_for_this_call
                and not path_args
                and not getattr(tool_func, "_self_scoped", False)
            ):
                raise PermissionError(
                    f"Access Denied: tool '{fn_name}' cannot enforce scoped path grants"
                )
            if "*" not in allowed_patterns_for_this_call and path_args:
                for arg_name in path_args & exec_args.keys():
                    arg_val = exec_args[arg_name]
                    if isinstance(arg_val, str) and not any(
                        fnmatch.fnmatch(arg_val, pat)
                        for pat in allowed_patterns_for_this_call
                    ):
                        raise PermissionError(
                            f"Access Denied: argument {arg_name}={arg_val!r} "
                            f"does not match any allowed pattern "
                            f"{allowed_patterns_for_this_call}"
                        )

            result = execute_tool(mod_obj, orig_func_name, **exec_args)
            serialized = _serialize_result(result)
            content = json.dumps(serialized, default=str)
        except Exception as e:
            logger.warning("Tool Error: %s", e)
            content = json.dumps({"error": str(e)})
            messages.append(
                {"role": "tool", "tool_call_id": call["id"], "content": content}
            )
            continue

        messages.append(
            {"role": "tool", "tool_call_id": call["id"], "content": content}
        )
        emit_invocation("SPARKLES", f"{round_n}/{total_iterations}")


def main(args):
    numeric_level = getattr(logging, args.log_level.upper(), None)
    logger.setLevel(numeric_level if isinstance(numeric_level, int) else logging.INFO)

    if args.total_iterations < 1:
        logger.error("--total-iterations must be at least 1")
        return 2

    if args.workspace_dir:
        os.environ["TOOLEX_WORKSPACE_DIR"] = args.workspace_dir

    try:
        messages = _read_conversation()
    except ValueError as exc:
        logger.error("Invalid input: %s", exc)
        return 2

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
        # Configure before schema generation so runtime grants and advertised
        # tools agree.  The CLI's 'all' alias is normalized to '*'.
        if hasattr(mod, "configure"):
            grant = dict(permission_map[modname])
            if "all" in grant:
                grant["*"] = grant.pop("all") or ["*"]
            try:
                mod.configure(grant, args.engine)
            except ValueError as e:
                logger.error("Invalid %s configuration: %s", modname, e)
                return 2
            logger.debug(
                "configured %s: grant=%s engine=%s", modname, grant, args.engine
            )
        for name, obj in inspect.getmembers(mod, inspect.isfunction):
            if getattr(obj, "_is_toolex_tool", False):
                TOOL_EXECUTION_MAP[_qualified_tool_name(modname, name)] = mod

    try:
        TOOLS = build_tools_from_modules(MODS_LIST, permission_map)
    except ValueError as e:
        logger.error("Invalid tool permissions: %s", e)
        return 2
    logger.debug(
        "exposing %d tools: %s",
        len(TOOLS),
        [t["function"]["name"] for t in TOOLS],
    )

    if args.tools and not TOOLS:
        logger.error("No tools resolved from --tools %s; refusing to run.", args.tools)
        return 2

    preamble = _build_session_preamble(permission_map)
    if preamble:
        if messages and messages[0].get("role") == "system":
            existing = messages[0].get("content", "")
            if existing.startswith(("Tool Permissions — ", "Permissions — ")):
                parts = existing.split("\n", 1)
                remainder = parts[1] if len(parts) > 1 else ""
                messages[0]["content"] = (
                    preamble + "\n" + remainder if remainder else preamble
                )
            else:
                messages[0]["content"] = preamble + "\n" + existing
        else:
            messages.insert(0, {"role": "system", "content": preamble})
        logger.debug("session preamble: %s", preamble)

    executed_states = set()

    for round_n in range(args.total_iterations):
        state = _conversation_state(messages)
        if state == "resolved":
            _emit_history(messages, round_n, args.total_iterations)
            return 0
        if state == "invalid":
            logger.error("Conversation entered an invalid state")
            return 1

        if state == "tools":
            # Incoming pending calls are executable work.  Do not ask the model
            # to generate the same assistant tool-call message a second time.
            assistant_msg = messages[-1]
            current_turn_calls = _canonical_tool_calls(assistant_msg)
            if current_turn_calls in executed_states:
                logger.error("Infinite Loop detected: repeated tool-call sequence")
                return 1
            executed_states.add(current_turn_calls)
            _execute_tool_calls(
                messages,
                assistant_msg,
                TOOL_EXECUTION_MAP,
                permission_map,
                round_n,
                args.total_iterations,
            )
            continue

        # A final user or tool message needs inference.
        try:
            payload = {"model": HX_MODEL, "messages": messages}
            if TOOLS:
                payload["tools"] = TOOLS
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "--- LLM REQUEST %s ---\n%s",
                    round_n,
                    json.dumps(payload, indent=2),
                )
            key = os.getenv("OPENAI_API_KEY")
            headers = {"Authorization": f"Bearer {key}"} if key else None
            http_response = requests.post(
                URL,
                json=payload,
                headers=headers,
                timeout=TOOLS_INFERENCE_TIMEOUT,
            )
            http_response.raise_for_status()
            response = http_response.json()
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "--- LLM RESPONSE %s ---\n%s",
                    round_n,
                    json.dumps(response, indent=2),
                )
        except Exception as e:
            logger.error("API Error: %s", e)
            return 1

        try:
            assistant_msg, finish_reason = _parse_choice(response)
        except ValueError as exc:
            logger.error("Invalid inference response: %s", exc)
            return 1

        if finish_reason == "tool_calls":
            if _conversation_state([assistant_msg]) != "tools":
                logger.error(
                    "finish_reason=tool_calls but the assistant message has no valid tool calls"
                )
                return 1
            current_turn_calls = _canonical_tool_calls(assistant_msg)
            if current_turn_calls in executed_states:
                logger.error("Infinite Loop detected: repeated tool-call sequence")
                return 1

            # Preserve the native assistant object (null content, IDs, reasoning,
            # and provider fields), except for the explicit reasoning-drop flag.
            history_entry = dict(assistant_msg)
            if args.drop_tool_reasoning:
                history_entry.pop("reasoning_content", None)
            messages.append(history_entry)
            executed_states.add(current_turn_calls)
            _execute_tool_calls(
                messages,
                assistant_msg,
                TOOL_EXECUTION_MAP,
                permission_map,
                round_n,
                args.total_iterations,
            )
            continue

        if finish_reason == "stop":
            if (
                _conversation_state([assistant_msg]) != "resolved"
                or assistant_msg.get("tool_calls")
            ):
                logger.error("finish_reason=stop without a final assistant text response")
                return 1
            messages.append(assistant_msg)
            _emit_history(messages, round_n, args.total_iterations)
            return 0

        if finish_reason == "length":
            if (
                assistant_msg.get("tool_calls")
                or _conversation_state([assistant_msg]) != "resolved"
            ):
                logger.error(
                    "Truncated response has no complete final text; "
                    "refusing to emit pending tool calls"
                )
                return 1
            logger.warning(
                "Model response was truncated (finish_reason=length); "
                "emitting partial response."
            )
            messages.append(assistant_msg)
            _emit_history(messages, round_n, args.total_iterations, icon="X")
            return 0

        # Explicit error and unknown provider-specific reasons are failures.
        logger.error("Inference failed: finish_reason=%r", finish_reason)
        return 1

    # Do not append choice["message"] here.  After tool results that would
    # duplicate an earlier assistant tool-call message and leave bad state.
    logger.error(
        "Iteration exhaustion after %d iterations without a final assistant response",
        args.total_iterations,
    )
    return 1


__all__ = ["execute_tool", "main"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--tools", action="append", default=[], help="Permission spec (repeatable)", metavar="SPEC"
    )
    parser.add_argument(
        "--log-level",
        type=str,
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
    )
    parser.add_argument("--workspace-dir", type=str, default=None)
    parser.add_argument(
        "--engine",
        choices=["host", "podman"],
        default="host",
        help="Execution engine for modules with a configure() hook (minishell)",
    )
    parser.add_argument("--drop-tool-reasoning", action="store_true")
    parser.add_argument("--total-iterations", type=int, default=100)
    args = parser.parse_args()

    try:
        sys.exit(main(args))
    except KeyboardInterrupt:
        sys.exit(1)
