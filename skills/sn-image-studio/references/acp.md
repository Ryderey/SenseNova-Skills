# ACP runtime

Studio is an ACP v1 client for optional prompt rewriting. One implementation (`scripts/agent_bridge.py`) handles stdio, session creation, ordered image blocks, file/terminal callbacks, permission requests, and task cancellation. Direct generation and editing do not use ACP and work without the ACP SDK.

## Install and select

Use Python 3.10+ (or newer) in the shared environment. Direct generation uses the shared `sn-image-base/requirements.txt` dependencies. ACP prompt rewriting additionally needs the optional `requirements-acp.txt` file in this skill directory, which pins `agent-client-protocol==0.12.1`:

```bash
uv pip install --python "<absolute PYTHON path>" -r "<absolute STUDIO_SKILL_DIR path>/requirements-acp.txt"
uv pip check --python "<absolute PYTHON path>"
```

Install the ACP server for one explicitly chosen harness, then authenticate using that harness's normal setup. These are separately maintained adapters, not a claim that every harness exposes ACP natively:

| Selection (`--harness`) | Default launch argv | Installation |
| --- | --- | --- |
| `codex` | `codex-acp` | `npm install -g @agentclientprotocol/codex-acp@2.5.0` |
| `claude` | `claude-agent-acp` | `npm install -g @agentclientprotocol/claude-agent-acp@0.100.0` |
| `hermes` | `hermes acp` | Install Hermes and its ACP dependencies per the official guide; verify `hermes acp --check` |

Upstream sources: [Codex adapter](https://github.com/agentclientprotocol/codex-acp), [Claude adapter](https://github.com/agentclientprotocol/claude-agent-acp), [Hermes ACP](https://hermes-agent.nousresearch.com/docs/user-guide/features/acp/), [ACP Python SDK](https://agentclientprotocol.com/libraries/python). Do not list unsupported hosts as negative examples in user-facing docs; only offer the three supported profiles.

Launch Studio with absolute paths and the shared interpreter:

```bash
"<absolute PYTHON path>" -B -X utf8 "<absolute STUDIO_SKILL_DIR path>/scripts/studio.py" doctor --harness codex --env-file "<absolute .env path>"
"<absolute PYTHON path>" -B -X utf8 "<absolute STUDIO_SKILL_DIR path>/scripts/studio.py" serve --background --harness codex --env-file "<absolute .env path>"
```

Use the same selected harness for both commands. `--acp-command` overrides launch argv with a JSON string array, for example `--acp-command '["/opt/tools/codex-acp"]'`. It is a trusted startup option, never a command accepted from the webpage. `--agent-timeout` bounds the entire Agent prompt turn, including waiting for image execution (default 1800 seconds). Keep custom values long enough to cover rewriting plus the 1260-second task-receipt wait; a shorter value can end the Agent session before the image result is available. Handshake and session creation retain separate 30/60-second bounds. Multiple installed harnesses do not trigger automatic selection or fallback.

`doctor` and `/api/health` report `sdk_available` and `missing_requirements` separately for the Python ACP SDK and the harness executable on `PATH`. Executable presence and SDK presence only mean ready to attempt connection, not verified login. When either is missing, prompt rewriting is disabled while direct image generation remains available.

The launching chat and the Studio Agent are distinct sessions. Each task creates a fresh ACP session with an isolated job working directory. Its complete snapshot carries prior manual edits and image roles, so it does not need the launching chat's history. The page shows the configured harness and each task records the actual handshake agent name, version, and session ID.

## Task contract

1. Studio persists the request and dispatches it without browser polling or a host command.
2. The job directory receives `SKILL.md`, `execute_task.py`, `execution_limits.py`, `task-input.json`, ordered image files (`input-1.png`, etc.), and a private `job-access.json` capability. The Agent receives image blocks when inputs are present; an Agent without negotiated image support fails explicitly.
3. The Agent reads the skill's `## Execute an ACP task` branch, writes `rewrite-result.json`, and calls the exact supplied Python command (`execute_task.py --result rewrite-result.json`).
4. `execute_task.py` atomically publishes `execution-request.json` (via hard link) in the job directory and polls for `execution-receipt.json` without any network access. Studio's mailbox thread validates the token and payload, checks the `new_prompt`/`summary`/`changes` schema (and JSON root type preservation for JSON prompts), durably sets `phase: generating` before any paid call, and runs the shared `sn-image-base` Runner via Studio's single adapter with `SN_ENV_FILE` and environment-passed credentials. Runner uses `--no-retry` and (for generation) `--no-fallback`, so the paid call is made at most once. After generation completes, Studio writes `execution-receipt.json`.
5. The script returns the receipt. ACP prose or turn completion alone never marks a task successful; an Agent that finishes without invoking `execute_task.py` fails with `agentNoResult` and makes zero image calls. A failed image call preserves the rewrite result.

`generate_after_rewrite=false` saves only the rewrite (zero image requests); `true` owns both steps on the backend. Browser changes after submission belong to the next task; stale rewrites become candidates instead of overwriting a newer draft. Closing or reloading the page never dispatches another image request.

## Permissions, environment hygiene, and failures

- Client-provided file callbacks are scoped to the job directory; writes are restricted to `rewrite-result.json`.
- Client terminals run only `execute_task.py --result rewrite-result.json` (matched as exact argv, never evaluated as a shell string; compound commands such as `&& ...` are refused). Terminal children run under `sys.executable` with the stripped child environment and `cwd` set to the job directory. Permission callbacks grant one-time access only to in-scope file operations and the exact task command; other requests are denied (`cancelled` outcome). Native Agent tools still use that harness's own sandbox and configuration; ACP client path checks are not a sandbox around native tools.
- ACP subprocess environments keep the harness's own login variables (e.g. `PATH`, `HOME`/`USERPROFILE`, provider CLI login variables) but strip — case-insensitively — all `SN_*` and `SENSENOVA_*` variables (keys, base URLs, model settings, and the `SN_ENV_FILE` config pointer) plus `IMAGE_API_KEY`, `IMAGE_GEN_API_KEY`, `TEXT_API_KEY`, `CHAT_API_KEY`, and `VISION_API_KEY`. Raw provider exceptions, thoughts, stderr, and tool arguments are not copied into public task JSON. Keys never appear in task files, receipts, or logs.

Authentication/connection failures, missing capabilities, denied operations, and missing receipts become visible task failures. Cancellation is supported before generation (`phase` before `generating`); once generation starts, cancellation is refused (`409` / `cancelAlreadyGenerating`) and Studio observes the original call rather than resubmitting. Calling `execute_task.py` a second time with identical content reuses the receipt and never re-runs generation; repeated task callbacks with identical content are idempotent, while a different payload with the same request ID conflicts (`409`).

A lost response, timeout, or service restart never automatically replays a paid image request. On restart, unfinished tasks are marked `failed` with `error_code: "serviceRestarted"` and an uncertainty notice; inspect their existing task files before explicitly creating a new task.
