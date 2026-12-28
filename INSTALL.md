# Install the Image & Visualization Skills

[简体中文](INSTALL_CN.md)

## Requirements

- Git and [uv](https://github.com/astral-sh/uv) (recommended; `python -m venv` + `python -m pip` also works for the shared environment).
- Python 3.9+ for the core five skills (`sn-image-base`, `sn-image-doctor`, `sn-infographic`, `sn-image-imitate`, `sn-image-resume`). **Image Studio (`sn-image-studio`) and Layers (`sn-image-to-layers`) require Python 3.10+** (validated on Python 3.12 on native Windows).
- An Agent Skills-compatible host, or direct CLI use. A SenseNova API key with image access is required for image generation/editing; Layers local diagnostics and script rendering do not require a SenseNova key.
- **Only for Image to Layers:** Node.js 22+, npm, and a writable cache directory. `uv` and `npm` are needed for the first `setup` of a cache; once ready, offline reuse needs only Python and Node.js. Layers `generate` routes also require a host image-editing tool that accepts reference images and outputs real transparent PNGs at matching proportions.
- **Only for Studio ACP prompt rewriting (optional):** the `agent-client-protocol==0.12.1` Python SDK from `requirements-acp.txt`, plus one installed and authenticated ACP server for `codex`, `claude`, or `hermes`. Direct Studio generation/editing does not need ACP.

## Clone and install

```bash
git clone https://github.com/Ryderey/SenseNova-Skills.git
cd SenseNova-Skills
uv venv --python 3.12 .venv
```

To pin a specific release instead of the default branch (for reproducible host installs), clone a release tag instead, e.g. `git clone --branch v1.0.0 --single-branch https://github.com/Ryderey/SenseNova-Skills.git`. Tags never move once published.

Install the shared runtime dependencies (`sn-image-base/requirements.txt`) into `.venv`:

```powershell
# Windows PowerShell (no activation needed when using --python or full interpreter path)
uv pip install --python .venv\Scripts\python.exe -r skills\sn-image-base\requirements.txt
uv pip check --python .venv\Scripts\python.exe
```

```bash
# macOS / Linux
uv pip install --python .venv/bin/python -r skills/sn-image-base/requirements.txt
uv pip check --python .venv/bin/python
```

If you prefer activation, run `.venv\Scripts\Activate.ps1` on PowerShell or `source .venv/bin/activate` on macOS/Linux, then use `uv pip install -r skills/sn-image-base/requirements.txt`. If uv is not installed, `python -m venv .venv` and `python -m pip install -r skills/sn-image-base/requirements.txt` produce the same shared environment.

The host must use this same Python interpreter for Doctor, Runner, Studio, and Layers `host.py`. If the host does not inherit the activated shell, give it the absolute path to `.venv\Scripts\python.exe` on Windows or `.venv/bin/python` on macOS/Linux. Interpreter resolution order across all seven skills is: installed `sn-image-base/.venv` → repository root `.venv` → host's explicitly configured interpreter. Always invoke scripts by absolute path with `-B` (and `-X utf8` for Studio/Layers scripts).

Optional ACP SDK into the same shared interpreter (only needed for Studio prompt rewriting):

```powershell
uv pip install --python .venv\Scripts\python.exe -r skills\sn-image-studio\requirements-acp.txt
uv pip check --python .venv\Scripts\python.exe
```

`skills/sn-image-studio/requirements.txt` references `../sn-image-base/requirements.txt`, so installing it via `uv pip install --python <py> -r <abs path to sn-image-studio/requirements.txt>` from any working directory also installs the shared base dependencies without ACP.

Optional Layers render cache setup (run from any working directory with the shared interpreter; downloads dependencies on first run into a separate cache — never into the shared venv):

```powershell
& .venv\Scripts\python.exe -B -X utf8 skills\sn-image-to-layers\scripts\host.py doctor
& .venv\Scripts\python.exe -B -X utf8 skills\sn-image-to-layers\scripts\host.py setup
```

## Configure

Copy `.env.example` to `.env` and set the key. `.env` is ignored by Git. Process environment variables take precedence over file values (`override=False`, blank values skipped): existing non-blank process values win, otherwise the file named by `SN_ENV_FILE` (or Studio's explicit `--env-file`), otherwise the nearest `.env` found from the current working directory upward.

```dotenv
SENSENOVA_API_KEY=your-key
```

This shared key is enough for the default setup. Optional overrides let a capability use a different credential:

- `SN_IMAGE_GEN_API_KEY`: image generation and editing (and Studio, first in Studio's chain).
- `SN_CHAT_API_KEY`: shared fallback for explicitly configured text and vision adapters.
- `SN_TEXT_API_KEY`: text adapter only; overrides `SN_CHAT_API_KEY`.
- `SN_VISION_API_KEY`: vision adapter only; overrides `SN_CHAT_API_KEY`.

Key resolution is `--api-key` (Runner CLI only — never pass keys on CLI from scripts) > direct capability key > `SN_CHAT_API_KEY` where applicable > `SENSENOVA_API_KEY`. Studio additionally supports its legacy `SN_API_KEY` as a last-resort fallback only; the original five skills ignore `SN_API_KEY`.

The image defaults are already:

```dotenv
SN_IMAGE_GEN_BASE_URL=https://token.sensenova.cn/v1
SN_IMAGE_GEN_MODEL_TYPE=sensenova
SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite
SN_IMAGE_GEN_FALLBACK_MODEL=
```

Studio also requires `SN_IMAGE_GEN_MODEL_TYPE=sensenova` and a U1.6-family model name. Automatic fallback is off by default (`SN_IMAGE_GEN_FALLBACK_MODEL` empty). Do not set `SN_CHAT_MODEL` unless you explicitly want external text/vision adapters.

For Studio web configuration: the settings dialog shows the target `.env` file and any process-environment overrides before saving, writes atomically, and preserves comments and unrelated keys. Studio never edits a parent directory's auto-discovered `.env` (it saves to `<launch cwd>/.env` instead), and changing Base URL while reusing a key requires explicit confirmation. `LAYER_SKILL_CACHE` is a shell/process environment variable for Layers (not read from `.env`); Studio's per-port data directory is set by `--data-dir`.

## Validate

```powershell
& .venv\Scripts\python.exe -B skills\sn-image-doctor\scripts\check_environment.py --verbose --no-update-check
& .venv\Scripts\python.exe -B skills\sn-image-studio\scripts\studio.py doctor --env-file <abs .env path>
& .venv\Scripts\python.exe -B skills\sn-image-studio\scripts\catalog.py validate
```

The reported Python path must match the interpreter used by the host. Default Doctor checks all seven skills' files and versions, shared Python packages, image endpoint/model/no-watermark settings, and optional text/vision adapters, and also reports Studio ACP and Layers local runtime status **without blocking** core skills. Standalone flags: `--require-acp` (fail if ACP SDK missing), `--check-layers` (detailed Layers diagnostics, non-blocking), `--require-layers` (fail if Layers cache runtime is not ready). `--require-edit`, `--require-text`, `--require-vision`, `--check-update`, and `--no-update-check` keep their existing exit-code meanings. Remove `--no-update-check` to include the normal 24-hour cached repository Release check.

## Install into an Agent Skills host

Copy or symlink exactly these **seven** directories under `skills/` into the host's skills directory:

- `sn-image-base`
- `sn-image-doctor`
- `sn-infographic`
- `sn-image-imitate`
- `sn-image-resume`
- `sn-image-studio`
- `sn-image-to-layers`

Restart or reload the host so it discovers updated `SKILL.md` files. Unrelated skills in the host's skills directory are allowed and left untouched. Keep `assets/` (including Studio `assets/web` and Layers `scripts/runtime`), `references/`, `scripts/` (including hidden `.gitattributes` files and `vendor/` files), and `requirements*.txt` intact.

For a copied installation, create one shared uv environment inside the installed `sn-image-base` directory. From the host's skills directory (Windows PowerShell):

```powershell
uv venv --python 3.12 sn-image-base/.venv
uv pip install --python sn-image-base/.venv/Scripts/python.exe -r sn-image-base/requirements.txt
sn-image-base/.venv/Scripts/python.exe -B sn-image-doctor/scripts/check_environment.py --verbose
```

On macOS/Linux use `sn-image-base/.venv/bin/python` instead of `Scripts/python.exe`. Use the absolute interpreter path reported by Doctor across projects, working directories, and hosts — no activation is needed. Studio and Layers scripts also locate this sibling `sn-image-base/.venv` automatically when Studio/Layers commands or `host.py` are launched with it.

For optional features in the copied install:

- Studio ACP: `uv pip install --python sn-image-base/.venv/Scripts/python.exe -r sn-image-studio/requirements-acp.txt` and install/authenticate one harness ACP server (`codex-acp`, `claude-agent-acp`, or `hermes acp`).
- Layers rendering: run `<abs path to sn-image-base/.venv python> -B -X utf8 <abs path to sn-image-to-layers/scripts/host.py> setup` with optional `LAYER_SKILL_CACHE` set in the shell environment. Layer dependencies install into the cache's dedicated venv, not `sn-image-base/.venv`. Re-running `doctor`/`setup` with the same `LAYER_SKILL_CACHE` and launcher Python works offline once ready.

## Update installed skills

The seven skills share one version (`VERSION`, `SKILL.md` `metadata.version`, and `release.json` are all checked). Runner and Doctor cache a check of the repository's latest published GitHub Release at most once every 24 hours. The check never calls SenseNova model endpoints and sends no API keys, prompts, images, or machine identifiers. A network failure does not introduce a new block, but a previously cached required update still blocks affected work.

Force a fresh check:

```bash
python skills/sn-image-doctor/scripts/check_environment.py --check-update
```

Or run `python skills/sn-image-base/scripts/sn_agent_runner.py sn-check-update`. Set `SN_SKILLS_NO_UPDATE_CHECK=1` to disable automatic checks; explicit `--check-update` and `sn-check-update` still run.

Update according to the installation method:

- **Git clone on the default branch:** run `git pull --ff-only` in the clone.
- **Git clone pinned to a tag:** run `git fetch --tags`, then `git checkout v<new-version>`.
- **Symlink install:** update the source repository behind the symlink, then reload the host.
- **Copied install:** download the new Release, back up and replace all **seven** directories (`sn-image-base`, `sn-image-doctor`, `sn-infographic`, `sn-image-imitate`, `sn-image-resume`, `sn-image-studio`, `sn-image-to-layers`) as one matched bundle — never mix versions (Doctor fails on mixed `VERSION` files). Keep `sn-image-base/.venv` at the same path (or recreate and reinstall `sn-image-base/requirements.txt` if removed), preserve `.env` and custom configuration, and reload the host. Studio `--data-dir` (default outside skills in `~/.cache/sn-image-studio/<port>/`), `LAYER_SKILL_CACHE` (default `~/.cache/sn-image-to-layers`), and `.env` are outside replaced skill folders when using defaults and are preserved; if you placed custom data inside a skill folder, back it up before replacing that folder. Layers caches key off script/dependency digests and update script copies automatically on next run; existing `ready` caches for unchanged dependencies are reused offline. Legacy `interpreter.txt` files are ignored.

Ordinary updates show `UPDATE INFO`; suggested updates show `UPDATE RECOMMENDED`. A required release, a local version below `min_supported_version`, or any configured model (including fallback, text, and vision) marked retired stops the affected Runner command with **exit code 3** and prints the reason every time. Studio surfaces Runner exit 3 as a redacted `updateRequired` task error and never auto-submits.

## Optional external adapters

To preserve compatibility with an explicitly chosen text/vision provider, configure its key, base URL, model, and protocol. Model names have no built-in default:

```dotenv
SN_TEXT_MODEL=your-text-model
SN_VISION_MODEL=your-vision-model
SN_CHAT_TYPE=openai-completions
```

Studio prompt rewriting does not use `SN_TEXT_MODEL`: it uses ACP sessions with the harness's own login and model configuration.

## Maintainer release checklist

When default models, model retirement status, or API compatibility change, update `VERSION` in all **seven** skill directories, `metadata.version` in every `SKILL.md`, and root `release.json` (canonical `X.Y.Z` without `v`; `severity` in `info`/`recommended`/`required`), then run tests:

```bash
python -m unittest discover -s skills/sn-image-base/tests -p "test_*.py" -v
python -m unittest discover -s skills/sn-image-studio/tests -p "test_*.py" -v
python -m unittest discover -s skills/sn-image-to-layers/tests -p "test_*.py" -v
python skills/sn-image-studio/scripts/catalog.py validate
python skills/sn-image-doctor/scripts/check_repository_scope.py
python skills/sn-image-doctor/scripts/prepare_release_manifest.py --output sensenova-release.json
```

Layers heavy cache/pipeline/editor integration tests run offline once a prepared Layers cache is available (`LAYER_SKILL_CACHE`); otherwise they skip cleanly with an explicit reason while offline Layers unit tests still run. Destructive lifecycle tests (fresh install, failed-network install, concurrent setup, corruption repair, interruption recovery) run only with `SN_RUN_LAYER_INTEGRATION=1`: they always build their own runtime cache inside a temporary directory and never touch your existing cache, and a first-time isolated install may download packages. When the switch is set but prerequisites are missing, the run fails with the reason instead of skipping silently.

Create the matching `vX.Y.Z` tag and publish a non-draft, non-prerelease GitHub Release with `sensenova-release.json` attached. Or automate the checklist via the [Release workflow](.github/workflows/release.yml) from the `Actions` tab on `main`: enter the canonical version and optional Markdown notes. Before first use, create the `release` Environment under **Settings > Environments** and configure required reviewers. Validation runs on `main` with read-only access and runs base, Studio, and Layers offline unit tests, catalog validation, Ruff, and repository-scope checks; publication then waits for approval, uses the workflow token's `contents: write` permission to create an annotated tag and publish the latest full Release, and verifies the uploaded asset digest. Gitee tag and Release mirroring remain manual.

## Troubleshooting

- 401/403: check the key, base URL region, and account model permission; no fallback masks it. In Studio, existing keys reused against a changed Base URL require explicit confirmation.
- 400 or safety error: fix prompt/parameters; no fallback occurs.
- 5xx or 429: Runner retries 5xx twice by default unless `--no-retry` is passed (Studio always passes `--no-retry` and `--no-fallback` so each Studio task posts at most once). Studio `HTTP 429`/`HTTP 5xx` failures are reported without automatic resubmission.
- Studio more than 5 images (`tooManyInputImages`): remove reference images down to 5; old drafts over 5 are kept in the browser until you remove items. Size and ratio options are disabled in edit mode because edit size follows the first reference (`size=auto`).
- Studio prompt rewrite unavailable: check `studio.py doctor --harness <name>` and install `sn-image-studio/requirements-acp.txt` plus the harness ACP server; direct generation still works.
- Layers `doctor` non-zero or `setup` failure: read `next` and per-check details (Node 22+, npm, uv, cache writability). Layers `finish` exit code `2` with `awaiting_host_assets` means host assets are still pending — run `import` for listed IDs and `finish` again. After a failed/interrupted `setup`, simply rerun `setup` (locks are OS-released and no partial `ready` is kept).

See [the image CLI guide](docs/sn-image-generate_en.md), [Image Studio guide](docs/sn-image-studio.md), and [Image to Layers guide](docs/sn-image-to-layers.md) for commands, parameters, and output fields.
