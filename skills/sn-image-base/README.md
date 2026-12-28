# sn-image-base

All seven skills use the same [shared environment](SKILL.md#shared-python-environment). A copied installation uses the local `.venv` in this skill directory. A checkout can reuse its repository environment.

Low-level runtime for `sensenova-u1.6-lite` generation and native editing. Default output is watermark-free and saved immediately from `b64_json`; automatic fallback is off by default and can be enabled explicitly with `SN_IMAGE_GEN_FALLBACK_MODEL`.

Set `SENSENOVA_API_KEY`, then see [SKILL.md](SKILL.md) and [references/api_spec.md](references/api_spec.md). Agents invoking it from elsewhere should use the same Python interpreter that passes Doctor plus an absolute script path. Prefer a UTF-8 `--prompt-path` for long or punctuation-heavy prompts.

The runtime uses process values first, then `SN_ENV_FILE`, then the nearest `.env` found from the current working directory upward.

No text or vision model is selected by default. External adapters remain available only through explicit model configuration.
