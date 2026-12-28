# Image to Layers

English | [简体中文](sn-image-to-layers_cn.md)

[`sn-image-to-layers`](../skills/sn-image-to-layers/SKILL.md) decomposes one poster, screenshot, or single-page design into separately editable layer assets and a composite preview. It can reconstruct occluded content, execute a layer plan you already have, and provide a local interactive editor. Deliver layer assets and the preview by default; deliver an editable PPTX when requested. Full execution rules live in the [skill contract](../skills/sn-image-to-layers/SKILL.md) and [planning reference](../skills/sn-image-to-layers/references/planning.md).

## Runtime model and requirements

The current host Agent plans layers with its own model and performs host-route jobs (`vector_svg` drawing and `generate` image editing) with its own tools. Local scripts handle rendering, compositing, PPTX export, and the editor. The skill never calls a model API on its own and never reads `SN_IMAGE_GEN_*` to pick an endpoint or key. Host tool authentication, quotas, charges, and data policies still apply — this is not a promise of free or entirely offline host tools.

- Python 3.10+ (shared launcher interpreter), Node.js 22+, npm, and uv on `PATH` for setup; Python 3.10+ and Node.js 22+ are needed to run from a prepared cache.
- A writable runtime cache directory; network access (or pre-warmed uv/npm caches) for the first `setup`. Offline reuse requires a prepared cache matching the current OS/architecture, launcher Python absolute path and version, and Node ABI.
- A host Agent that can inspect the source image, write a `layer-plan-v15` JSON plan, run local commands, and write SVG.
- For `generate` routes: a **host image editing** tool that accepts reference images, saves real PNG files with genuine alpha transparency on foregrounds, and matches or lets you specify reference proportions. Text-to-image alone is insufficient. If any capability is missing, stop before writing the plan and report what is missing — never silently substitute another workflow, call a cloud API from scripts, or fake transparency.

## Install and check (PowerShell and cross-shell)

Install all seven skills per the [installation guide](../INSTALL.md). `host.py` only runs under the shared interpreter `PYTHON` resolved by `sn-image-base` rules: sibling `sn-image-base/.venv` first, then repository root `.venv` (repo checkout), then the host's explicitly configured interpreter. In a copy install create `<skills>/sn-image-base/.venv` first as described in [INSTALL.md](../INSTALL.md#install-into-an-agent-skills-host).

Windows PowerShell (use `"<absolute path>"` substitutions; `HOST` is `<absolute path to skills>/sn-image-to-layers/scripts/host.py`):

```powershell
$skills = "<absolute path to skills directory>"
$py = Join-Path $skills "sn-image-base\.venv\Scripts\python.exe"
$hostPy = Join-Path $skills "sn-image-to-layers\scripts\host.py"
& $py -B -X utf8 $hostPy doctor
& $py -B -X utf8 $hostPy setup
& $py -B -X utf8 $hostPy doctor
```

On macOS/Linux use `PYTHON=<skills>/sn-image-base/.venv/bin/python` and `"$PYTHON" -B -X utf8 "$HOST" doctor` with absolute paths from any working directory.

`doctor` is strictly local and read-only (it never downloads or installs, and never needs a SenseNova API key). It exits `0` with `status: "ready"` only when Python ≥3.10, Node ≥22, cache writability, and verified runtime dependencies all pass; otherwise it exits `1` with `status: "missing"` and a `next` hint. Its JSON separates `cache_ready` (dedicated environment and `sharp`/`mathjax-full`/Python imports verified) from `install_tools_ready` (npm and uv on `PATH`), so you can distinguish missing install tools from an already runnable offline cache.

`setup` creates an isolated venv and runs `uv venv`, `uv pip install -r <abs runtime/requirements.txt>`, `uv pip check`, and `npm ci --no-audit --no-fund` inside a version-specific cache folder. Layers dependencies (`Pillow<12`, OpenCV, SciPy, numpy, etc.) never enter the shared environment. On Windows it resolves `npm.cmd`/`npm.exe` rather than the extensionless POSIX shim and supports paths containing spaces and Chinese characters.

- Cache location: shell/process environment variable `LAYER_SKILL_CACHE` if set (`host.py` does not read `.env` files), otherwise `~/.cache/sn-image-to-layers`. The version folder hashes layout version, OS/arch, launcher Python path and version, Node ABI, and `package-lock.json`/`requirements.txt` SHA-256 digests; other versions' caches and old directories are left intact for rollback. Legacy `interpreter.txt` files are ignored, never re-executed.
- Repeat and offline runs: once modules are verified, `setup` and `doctor` succeed offline without reinstalling. `setup` holds an OS-released lock file, builds in its own version folder, and writes `ready` atomically only after every module check passes. Failed setups leave no `ready` flag and can be retried directly; corrupted modules under an existing `ready` flag are caught by `doctor`/`setup` and repaired by rerunning `setup`. Concurrent `setup` calls serialize and reuse the result.
- You can also run non-blocking local checks through Doctor: `<abs python> <abs check_environment.py> --check-layers` (or `--require-layers` to make it blocking; see [sn-image-doctor](../skills/sn-image-doctor/SKILL.md)).

## Six routes and host contracts

| Method | Route type | Executor and requirement |
| --- | --- | --- |
| `text_svg` | `text` | Local font script renders `parameters.lines` into text SVG/PNG and layout data (native textbox in PPTX where supported). |
| `geometry_svg` | `object` | Local script compiles `parameters.primitives` into SVG/PNG (native shapes where supported). |
| `background_script` | `background` | Local script paints full-page solid/gradient/layered background from `parameters`. |
| `direct_extract` | `object` | Local script extracts original pixels (`contour_clip`, `rectangular_crop`, or `simple_matting`); requires clean hard outer edge and full visibility. |
| `vector_svg` | `object` | Host reads the job's reference, source, and prompt and writes local-canvas SVG; validated and rendered locally. |
| `generate` | host image edit | Host calls its image editing tool once per layer with the job prompt and local reference; backgrounds return full-canvas PNG, foregrounds real transparent PNG. |

`import` validates every entry before writing anything: unknown or duplicate layer IDs and script-layer IDs are rejected; foreground `generate` images must match the reference aspect ratio within **2%** and have both visible and transparent pixels (an opaque or fully transparent foreground is rejected). Successful imports write atomically to `assets/<id>.png|.svg` and delete the previous `result.json`; failed imports leave previous `assets/` and `result.json` intact. One file per plan ID — never merge layers, reuse another layer's asset, or count unimported layers as complete.

## Workflow, resume, PPTX, and editor

Use a **new `--run` directory for each new plan** (`prepare` refuses to overwrite an existing run directory). `HOST` and `PYTHON` below are the absolute paths above; all commands print JSON on stdout (UTF-8).

| Stage | Command / responsibility |
| --- | --- |
| Read planning rules | `host.py plan-prompt` prints `references/planning.md` without installing anything. |
| Prepare | `host.py prepare --input <abs source> --plan <abs plan.json> --run <abs NEW run dir>` validates the plan, writes `source.png` and exact `plan.json`, cuts reference crops, and returns `scriptLayers` + `jobs`. |
| Render script layers | `host.py render-local --run <abs run dir>` renders script routes concurrently (`min(available CPUs, script layers)` by default; `--jobs N` lowers it). `tasks --run DIR` lists outstanding host jobs. |
| Host jobs & import | Perform `vector_svg` and `generate` jobs, place image outputs in `incoming/`, write `assets.json` (`[{"id":"b003","file":"emblem.svg"}]` or `"svg"` inline), then run `host.py import --run <dir> --batch <dir>/assets.json`. Relative paths resolve from the batch file. |
| Finish | `host.py finish --run <abs run dir>` renders missing script layers if needed, composites by `z_index`, and writes `result.json` and a new immutable `renders/render-*` revision. |

If host assets are still missing, `finish` exits with code **`2`** and returns JSON `{"status":"awaiting_host_assets", ...}` listing the outstanding `jobs` — this is a resumable pending state, not a failure. Complete and `import` those IDs, then run `finish` again. Re-importing replaces layers and invalidates the previous `result.json`, so always rerun `finish` after re-import; older render revision directories are retained.

`result.json` contains `products` (`preview`, `scene`, `pptx`, `pptxReport`) and `sourceSha256`. `scene.json` uses relative `image`/`svg`/`source` paths resolvable from `scene.json`, and `source.png`, `plan.json`, and `assets/` remain in the run directory. Unpacked PPTX contains native textboxes and vector shapes where supported and embedded media for raster layers; check `layers-report.json` `summary` and `warnings` (`pptxStatus` may be `needs_attention` for warnings such as text bounds near glyph edges — read the report rather than treating export as visual approval).

Always open and compare `source.png` and `preview.png` yourself before delivery: check text wording, position, scale, stacking, occlusion, and transparent edges, and report real differences and unreadable text. Deliver `layers.pptx` when the user wants an editable presentation; note that generated and direct-extracted layers stay raster images.

For interactive editing, run `host.py editor --run <abs run dir> --port 0` after a successful `finish`. It binds only to `127.0.0.1` under the cache's dedicated Python and prints a JSON line. Share the URL **only after** receiving `"event": "editor_ready"` with `"verification": {"status": "passed"}`. In the editor, select a layer to move, resize, or edit text, click **Save** (`#save`, Ctrl+S) to persist changes (unsaved edits disable export), then click **Export PPTX** to download `image-layers.pptx` from saved drafts. Stop only the editor process tree when finished. Updating the seven-skill bundle does not touch your `LAYER_SKILL_CACHE` or external run directories.
