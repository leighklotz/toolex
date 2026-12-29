# toolex – LLM tooling

`toolex` is a lightweight framework that turns ordinary Python functions into LLM-ready tools for an OpenAI-compatible API. It is a companion to [`answer`](https://github.com/leighklotz/answer).

The `toolex` loop is a bounded chat-completion/tool-calling loop with explicit conversation states:

* final `user` or `tool` → inference needed;
* final assistant with `tool_calls` → tool execution needed;
* final assistant with textual content → resolved;
* empty, malformed, or unsupported state → rejected.

It sends the accumulated history to the configured API, executes requested tools, and appends each serialized result—or error—as a `tool` message. Only a resolved history is emitted on stdout. API exceptions, empty or malformed choices, unknown/error finish reasons, stalls, invalid input, and iteration exhaustion return nonzero instead of silently returning status 0 with empty output or appending a duplicate assistant message.

## Project layout

```text
├── src/
│   ├── bash_tools.py      # shell utilities
│   ├── file_tools.py      # file read/write/edit/search
│   ├── git_tools.py       # git utilities
│   ├── minishell_tools.py # pipe-only mini shell exposed as one tool
│   ├── toolex.py          # CLI entry point and tool orchestration
│   ├── tooling.py         # decorators and host/podman runners
│   └── weather_tools.py
├── tests/                 # minishell-focused pytest suite
├── toolex.sh              # convenience wrapper
└── pyproject.toml
```

## Getting started

### 1. Install dependencies

```bash
uv sync
```

Or use a virtual environment and install the project dependencies with pip.

### 2. Configure the OpenAI-compatible endpoint

```bash
export VIA_API_CHAT_BASE="http://127.0.0.1:5000"
export HX_MODEL="gpt-4o"       # optional; a default is compiled in
export OPENAI_API_KEY="..."   # optional for a local server
```

### 3. Run the client with tools

```bash
ask "What is the current status of the repository?" | tools git
ask "What is the ratio of git commits to temperature in Paris?" | tools git weather
```

The client discovers decorated functions, builds schemas, sends the prompt, executes tool calls, and performs follow-up inference after tool results. The default maximum is 100 rounds.

## Command-line arguments

| Argument | Description | Default |
|---|---|---|
| `--tools <module[:capability>=<pattern>...]` | Repeatable module/capability/pattern grant. | None |
| `--workspace-dir <path>` | Set the workspace environment for shell tools. | Current dir / `$TOOLEX_WORKSPACE_DIR` |
| `--engine {host,podman}` | Execution engine for modules with `configure()` (minishell). | `host` |
| `--log-level {DEBUG,INFO,WARNING,ERROR}` | Logging verbosity. | `INFO` |
| `--total-iterations <n>` | Maximum loop rounds; must be at least 1. | `100` |
| `--drop-tool-reasoning` | Omit `reasoning_content` from assistant tool-call messages in output history. | off |

### Fine-grained permissions

The permission map is the single source of truth for schema visibility and runtime checks. Syntax is `module:capability=pattern[,pattern...]`; repeat `--tools` for multiple modules.

| Intent | Example |
|---|---|
| Read a module with wildcard scope | `git:read` |
| Restrict reads to one file | `file:read=README.md` |
| Restrict reads to a glob | `file:read=doc/*.md` |
| Multiple patterns | `file:read=doc/*.md,etc/*.conf` |
| Grant all capabilities | `git:all` |

Patterns use case-sensitive `fnmatch` semantics; `*` also matches `/`. An empty pattern list fails closed. Quote shell wildcards in module specifications.

| Capability | Scope |
|---|---|
| `read` / `write` | Workspace-contained |
| `read_anywhere` / `write_anywhere` | Host-wide, resolved absolute paths |
| `search` / `search_anywhere` | Workspace / host search |
| `edit` / `edit_anywhere` | Workspace / host mutation |
| `delete` / `delete_anywhere` | Workspace / host deletion, minishell only |
| `all` | Wildcard capability family, normalized internally to `*` |

These options are not, by themselves, a complete security boundary for legacy `git`, `bash`, or `file` tools. Do not expose those modules to untrusted model output under a read-only assumption.

### Session preamble

Before the first model call, toolex prepends a one-line system message describing effective grants. It starts with `Tool Permissions — `. On re-piped histories, either that prefix or the older `Permissions — ` prefix is replaced in place rather than stacked.

## Pipeline protocol

Input is a JSON message array, optionally prefixed by:

```text
Content-Type: application/x-llm-history+json
```

Bare arrays and header-prefixed arrays are accepted; malformed JSON, empty arrays, invalid message structures, and unsupported final roles are rejected with status 2.

An incoming assistant message with pending tool calls is executed directly. The engine does not ask the model to regenerate that same call. Tool results then require follow-up inference.

Successful output is the magic header followed by the complete resolved JSON history. Assistant tool-call messages preserve native IDs, null content, reasoning, and provider fields, except that `--drop-tool-reasoning` removes `reasoning_content` as requested.

Malformed tool-call argument JSON is handled inside the per-tool error path and appended as a structured tool error. It does not crash the entire loop.

### Terminal policy

| Outcome | stdout | Exit |
|---|---|---|
| Final `stop` response | Resolved history | 0 |
| `length` with final partial text | Resolved partial history | 0 |
| Already-resolved input | Same resolved history | 0 |
| API/HTTP/JSON failure | None | 1 |
| Empty/malformed inference choice | None | 1 |
| Unknown or `error` finish reason | None | 1 |
| Repeated tool-call stall | None | 1 |
| Iteration exhaustion | None | 1 |
| Invalid input or configuration | None | 2 |

A `length` response containing pending tool calls is not emitted as though it were a final text answer; it fails nonzero. Exhaustion never appends the previous `choice["message"]` again.

## minishell

`minishell_tools` exposes one `shell` tool over a pipe-only mini shell. It is visible under any granted minishell capability (`cap_match="any"`), while per-command dispatch still enforces the active grant.

```bash
toolex.py --tools minishell
toolex.py --tools 'minishell:read=*.py'
toolex.py --tools 'minishell:read:write=*.log'
toolex.py --tools minishell:delete
toolex.py --tools minishell:read --engine podman
```

The shell has pre-dispatch validators, resolved-path containment for classified operands, stdin `DEVNULL` for host runners, runner timeouts, and no-network Podman execution. Validator denials exit 1, path/permission denials 126, unknown commands 127, syntax errors 2, and timeouts 124.

`rm` is the delete primitive: it moves one file into `.trash/`; it does not recursively or permanently delete inside the sandbox. Redirection support is limited to `/dev/null` and stderr merging; other `>` targets remain literal arguments and cannot become hidden writes.

See the source and minishell-focused tests for the detailed command grammar and permission behavior.

## `toolex.sh`

`toolex.sh` forwards all flags to `toolex.py`:

```bash
./toolex.sh --tools git
```

## Design invariants

- Configure modules before generating schemas so advertised and runtime grants agree.
- Enforce capabilities and path patterns again at execution time, failing closed.
- Use qualified tool names for routing and canonical JSON for stall detection.
- Preserve native assistant tool-call messages and IDs.
- Treat final user/tool states as inference-needed and assistant tool calls as execution-needed.
- Emit only resolved terminal histories; fail nonzero on abnormal termination.
- Do not duplicate an earlier assistant message during iteration exhaustion.
