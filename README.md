# SenseNova Image & Visualization Skills

English | [简体中文](README_CN.md)

![SenseNova image and visualization examples](docs/images/teasers/teaser_v2.webp)

This repository bundles seven complete image and visualization skills that work with any Agent Skills-compatible host. Image generation and editing default to `sensenova-u1.6-lite`; model usage follows the account's current plan and credit rules. The original five skills keep their behavior, and two workbench/decomposition skills join them: Image Studio (local web workbench) and Image to Layers (host-planned editable layers).

## Included skills

| Skill | Capability |
|---|---|
| [`sn-image-base`](skills/sn-image-base/SKILL.md) | U1.6 text-to-image, native multi-reference editing, composition and blending, explicit optional text/vision adapters, and an optional explicit fallback (off by default) |
| [`sn-image-doctor`](skills/sn-image-doctor/SKILL.md) | Local installation, dependency, key, endpoint, model, sizing, and watermark diagnostics plus repository Release checks |
| [`sn-infographic`](skills/sn-infographic/SKILL.md) | 87 layouts, 66 styles, prompt expansion, 1-15 user-bounded rounds, visual review, evidence-based editing/regeneration, and result ranking |
| [`sn-image-imitate`](skills/sn-image-imitate/SKILL.md) | Reference analysis, content rewrite, U1.6 native imitation, consistency review, and ranked retries |
| [`sn-image-resume`](skills/sn-image-resume/SKILL.md) | Fact-preserving visual resumes with content-first/portfolio layouts and edit-based correction |
| [`sn-image-studio`](skills/sn-image-studio/SKILL.md) | Local bilingual web workbench (61 cases, editable prompts, up to 5 ordered reference images, direct U1.6 generation/editing via Runner, optional ACP prompt rewriting with Codex, Claude Code, or Hermes) |
| [`sn-image-to-layers`](skills/sn-image-to-layers/SKILL.md) | Host-planned decomposition of one image into editable layers across six routes, local rendering, interactive editor, and optional editable PPTX |

Guides: [Image Studio (EN)](docs/sn-image-studio.md) / [中文](docs/sn-image-studio_cn.md), [Image to Layers (EN)](docs/sn-image-to-layers.md) / [中文](docs/sn-image-to-layers_cn.md). The bilingual infographic gallery is in [English](docs/sn-infographic-examples.md) and [Chinese](docs/sn-infographic-examples_CN.md).

## Natural-language use (recommended)

You do not need to memorize skill names. Start with “Use SenseNova skills…” and describe the intent. Intent words route to the right entry point: workbench/case/web prompt for Image Studio; layer separation/split into editable layers for Image to Layers; infographic, reference-image redesign, resume poster, or multi-image blending keep their existing skills.

```text
Use SenseNova skills to create a renewable-energy infographic
Use SenseNova skills to redesign this reference image for my product
Use SenseNova skills to create a resume poster
Open Image Studio so I can pick a case and adjust the prompt on the web page
Use SenseNova skills to split this poster into editable layers (background, title, illustration)
Use SenseNova skills to blend these three photos into one poster
```

## Defaults

- Primary: `sensenova-u1.6-lite`
- Generation-only fallback: off by default; enable explicitly with `SN_IMAGE_GEN_FALLBACK_MODEL` or `--fallback-model`
- Text self-correction: on (`self_correction=true` sent explicitly)
- Watermark: off
- U1.6 prompt extension: on
- U1.6 response: Base64 saved immediately to disk
- Text/vision model: none; the host Agent plans and reviews by default

Automatic fallback is off by default. The Runner retries same-model 5xx responses up to 2 times by default (`--no-retry` opts into `max_retries=0` for a single HTTP POST). Once a fallback model is configured explicitly, it is used only for recoverable text-to-image failures (404, 429, or retry-exhausted 5xx). Image Studio disables prompt extension (`prompt_extend=false`), disables fallback, and always passes `--no-retry` so each Studio task submits a paid request at most once. Automatic fallback never applies to image editing, authentication/authorization failures, bad parameters, safety blocks, or local file problems. `sensenova-u1.5-fast` and `sensenova-u1-fast` are retired and unsupported; release metadata blocks them during update checks. Migrate to `sensenova-u1.6-lite`.

The repository deliberately sends `watermark=false`. SenseNova currently offers watermark removal free during public beta and documents it as a premium paid feature after the beta; review account charges before production use when that policy changes.

See the official [SenseNova API documentation](https://platform.sensenova.cn/docs) and find the `SenseNova U1.6 Lite` section by its heading (the only image model in the current overview). The documentation site's deep links are not reliable on a cold load.

## Quick start

```bash
uv venv --python 3.12 .venv
# Without uv, `python -m venv .venv` works too (Python 3.9+ for the core five skills; 3.10+ for Studio/Layers)
```

Before installing dependencies, activate the virtual environment for your shell. On Windows PowerShell, run:

```powershell
.\.venv\Scripts\Activate.ps1
```

On macOS/Linux, run:

```bash
source .venv/bin/activate
```

The following commands assume this virtual environment is activated and `python` refers to its interpreter. If it is not activated, use the interpreter's absolute path instead. The Agent host must use the same interpreter.

```bash
uv pip install --python .venv/bin/python -r skills/sn-image-base/requirements.txt
# On Windows PowerShell use --python .venv\Scripts\python.exe (or activate .venv first and use `uv pip install -r ...`); `python -m pip install -r ...` also works
```

Copy `.env.example` to an ignored `.env` and set only your key for the default setup:

```dotenv
SENSENOVA_API_KEY=your-key
```

One shared key is sufficient. If a capability uses a different credential, set its optional `SN_IMAGE_GEN_API_KEY`, `SN_CHAT_API_KEY`, `SN_TEXT_API_KEY`, or `SN_VISION_API_KEY`. Image resolution is CLI argument > `SN_IMAGE_GEN_API_KEY` > `SENSENOVA_API_KEY`; text and vision resolution is CLI argument > their capability-specific key > `SN_CHAT_API_KEY` > `SENSENOVA_API_KEY`. See [Installation](INSTALL.md#configure) for details.

The runtime searches for `.env` from the current task directory upward; use `SN_ENV_FILE` for an explicit absolute path when the host runs elsewhere. Doctor reports the Python executable and environment-file path so the host runtime is easy to verify.

Run diagnostics:

```bash
python skills/sn-image-doctor/scripts/check_environment.py --verbose
```

Generate:

```bash
python skills/sn-image-base/scripts/sn_agent_runner.py sn-image-generate \
  --prompt "A clean bilingual infographic about renewable energy" \
  --image-size 2k \
  --aspect-ratio 16:9 \
  --save-path output.png \
  --output-format json
```

Edit or continue editing:

```bash
python skills/sn-image-base/scripts/sn_agent_runner.py sn-image-edit \
  --prompt "Keep the layout and correct the title" \
  --images output.png \
  --save-path corrected.png \
  --output-format json
```

For installation into an Agent Skills host, see [INSTALL.md](INSTALL.md). API and CLI details are in [the image guide](docs/sn-image-generate_en.md).

## Update installed skills

The seven skills share one version. Runner and Doctor check the latest full repository Release at most once every 24 hours and cache the result per installation. The check never calls model endpoints or sends keys or task content. Force a check with Doctor's `--check-update` or Runner's `sn-check-update`. Git, symlink, and copied-install update steps are in [INSTALL.md](INSTALL.md#update-installed-skills).

## Security

Never commit API keys. Use an ignored `.env`, your Agent's secret store, or temporary non-echo environment injection. JSON and diagnostics mask secrets and never intentionally print request authorization headers.

## License

See [LICENSE](LICENSE).
