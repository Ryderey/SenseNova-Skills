# Image size handling and request policy

SenseNova API documentation:
https://platform.sensenova.cn/docs (SenseNova U1.6 Lite, synchronous image generation and editing, `size`).

Studio delegates all HTTP generation and editing to the shared `sn-image-base` Runner (`scripts/sn_agent_runner.py`), which uses `SensenovaText2ImageClient` (`b64_json` transport, saved immediately to the task directory).

- Each output edge is 512–4096 pixels and a multiple of 32; width-to-height ratio stays within 1:3 and 3:1.
- For **text-to-image** (`0` reference images), Studio passes `--image-size 2k` (default) or `4k` plus `--aspect-ratio`:
  - `auto` resolves from the pinned case's `width` and `height` (`W:H`), or `1:1` when dimensions are absent.
  - Explicit ratios from the page (`1:1`, `3:4`, `16:9`) or API `W:H` values within `1:3`–`3:1` are accepted by Runner (e.g. `2560:1600`, `2752:1536`) and mapped by the base client to the nearest official U1.6 2K/4K size bucket (for example `16:9` at `2k` → `2720x1536`).
  - Default `watermark=false` and `self_correction=true` are sent explicitly; Studio passes `--no-prompt-extend` so `prompt_extend=false` is sent and the user's prompt text is preserved verbatim.
- Optional `parameters.negative_prompt` on Studio tasks is passed via `--negative-prompt` on generation only; the base client appends it as an `Avoid:` line to the wire prompt. Edit requests never receive `--negative-prompt`.
- For **image editing** (`1` to `5` reference images, matching `MAX_EDIT_IMAGES = 5`), Studio passes `--images` with ordered local absolute paths and `--image-size auto` and omits `--aspect-ratio` so output size and ratio follow the main reference image. Editing never falls back to text-only generation.

## Retries, fallback, and billing safety

Studio runs `sn_agent_runner.py` with `--no-retry` on both commands and `--no-fallback` on generation. `--no-retry` sets client `max_retries=0`, overriding the base client's default of up to two 5xx retries. Combined with Studio's `TaskStore` request-ID fingerprinting, mailbox idempotency, and refusal to cancel a task once `phase` is `generating`, one task makes at most one POST to the model image endpoint. Other callers of `sn_agent_runner.py` that do not pass `--no-retry` keep the base retry behavior (`max_retries=2`).

## Result acceptance

Studio judges Runner results in this order:

1. Exit code `3`: repository update policy is blocking (stdout may be empty or non-JSON). Studio reports a redacted update-required message and never submits.
2. Non-zero exit or `status != "ok"`: failure with redacted `error` text (API keys and Bearer tokens are replaced by `[REDACTED]`). `HTTP 401`/`403` are shown as authorization errors in the page.
3. Exit `0` and `status == "ok"`: `output` must resolve inside the current task directory, exist as a file, and decode as a valid PNG/JPEG/WebP. Only then is it registered into Studio's asset library and reported with `asset_id`, `image_url`, `model`, `operation`, and `submitted_prompt`. Any other case fails without registering a result asset.

## Execution timeouts

All default budgets live in `scripts/execution_limits.py`:

| Stage | Seconds |
| --- | ---: |
| Connect / acquire connection (reference budget) | 30 |
| Upload request (reference budget) | 120 |
| Runner `--timeout` passed by Studio (`IMAGE_RESPONSE_TIMEOUT`) | 900 |
| Reference download budget (`IMAGE_DOWNLOAD_TIMEOUT`) | 120 |
| Image subprocess, total wall time (`IMAGE_PROCESS_TIMEOUT`) | 1200 |
| Task script waiting for durable receipt (`TASK_RECEIPT_TIMEOUT`) | 1260 |
| Agent prompt turn, including image execution (`DEFAULT_AGENT_TIMEOUT`) | 1800 |

Studio passes `--timeout 900` (`IMAGE_RESPONSE_TIMEOUT`) to Runner so the inner HTTP timeout (900s) fires before Studio's outer subprocess wall limit (`IMAGE_PROCESS_TIMEOUT`, 1200s). Outer budgets leave room for image decoding, asset registration, receipt publication, and Agent cleanup. A timeout after submission means the provider outcome may be unknown: no layer automatically retries a paid request; inspect the original task files before creating a new task. Updating these defaults requires restarting Studio when idle; `execution_limits.py` is copied into each new Agent job so `execute_task.py` is independent of the launching skill directory.
