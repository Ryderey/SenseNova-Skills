# Publish a supplied image case

Use this workflow when a maintainer supplies an effect image and a prompt for other users to adapt in Image Studio. The gallery, host rewrite tasks, and image adapter share `assets/web/catalog-prompts.json`; adding a case requires no frontend code changes.

The maintainer's minimum submission is a prompt and its effect image. Derive display metadata and input requirements when publishing; author-written style-preservation rules are optional. Empty `recipe.preserve`, `editable` and `checks` lists are valid: the Agent uses the current prompt, sample and user requirements to understand the effect. `archived: true` hides a starter case from the gallery while keeping saved drafts and task IDs addressable.

Publish only information that helps users select and adapt the example: the prompt, preview, required inputs, style guidance, and public attribution. Keep private document links, spreadsheet locations, import logs, local absolute paths, personal notes, and development notes outside the published catalog.

Prepare the original prompt as a UTF-8 text file, its effect image as PNG/JPG/WebP, and a metadata JSON file. This example describes a text-to-image case:

```json
{
  "id": "paper-landscape",
  "name": "纸雕山水",
  "category": "纸雕 · 微缩",
  "mode": "generate",
  "style": "层叠纸雕、自然山水、微缩建筑与柔和阴影。",
  "suggestion": "用这个风格画我的家乡桂林",
  "sourceLabel": "维护者提供 · 已验证 Prompt",
  "requiredInputs": 0,
  "width": 1664,
  "height": 2496,
  "recipe": {
    "effect": "以层叠纸片构成自然山水，用微缩建筑和纸张投影建立尺度与纵深。",
    "preserve": ["纸张纤维与切边", "层叠构图与微缩尺度", "柔和接触阴影"],
    "editable": ["地点、地貌与建筑", "季节、主色和可见文案"],
    "inputRoles": [],
    "checks": ["地点特征准确", "纸张层次清晰", "用户指定文案准确"]
  }
}
```

Use a verified source label only when there is supporting evidence. Describe sample results without claiming that every adaptation will reproduce them exactly. Public source links and required attribution may be included in `source` and `sourceLabel`.

Publish with the shared Python interpreter and absolute paths (`CATALOG` is `<absolute STUDIO_SKILL_DIR path>/scripts/catalog.py`):

```bash
"<absolute PYTHON path>" -B -X utf8 "<absolute STUDIO_SKILL_DIR path>/scripts/catalog.py" add \
  --case-file "<absolute case.json path>" \
  --prompt-file "<absolute prompt.txt path>" \
  --preview "<absolute effect.webp path>"
"<absolute PYTHON path>" -B -X utf8 "<absolute STUDIO_SKILL_DIR path>/scripts/catalog.py" validate
```

The importer preserves the full prompt including whitespace and publishes display images as WebP with a maximum long edge of 1600 px. Keep original files separately for full-resolution use. Set `width` and `height` to the intended source dimensions so Studio can derive `auto` aspect ratio (`W:H`, falling back to `1:1` when omitted); Runner snaps that ratio to the nearest U1.6 2K/4K bucket. Use `--replace` for an existing ID. After validation succeeds, refresh any open Studio page to load the new case revision.

For editing cases set `mode` to `edit`, `requiredInputs` to the minimum number of user-uploaded images (**between 1 and 5**, because Studio and `sn-image-base` accept at most 5 reference images), and describe each required image in `recipe.inputRoles` in order. Do not author cases requiring more than 5 uploads. Optionally pass `--before /absolute/path/source.webp` and add `beforeLabel` to metadata. Pass `--input-image` for each additional example input in display order. To reuse published images, list their local asset paths in `inputImages`, including the `before` image. These sample images are for display only. Users supply their own inputs (up to 5), edit each role, and move images into the intended order.

The recipe describes the visual effect and adaptation decisions. Keep case-specific details here rather than adding another skill. Model calls go through the shared `sn-image-base` Runner via Studio's single Runner adapter (`--no-prompt-extend`, `--no-retry`, generation `--no-fallback`), using the shared Python environment's dependencies and the resolved image configuration (`SN_IMAGE_GEN_API_KEY` → `SENSENOVA_API_KEY` → Studio-only legacy `SN_API_KEY`, model default `sensenova-u1.6-lite`). Model names must belong to the U1.6 family and `SN_IMAGE_GEN_MODEL_TYPE` must be `sensenova`; actual model access depends on the user's account. Retired U1.5 IDs are unsupported.

## Bilingual prompts

For a bilingual example, include complete `promptLocales` entries for `zh-CN` and `en`. Translate image-making instructions with the same subject, composition, quantities, materials, palette, and constraints. Preserve literal titles, captions, labels, signatures, dates, and brand text exactly. Keep the supplied `originalPrompt` unchanged.

`promptLocalization.sourceLanguage` identifies the original language for saved-draft migration. `sourceSha256` is the SHA-256 of the original UTF-8 prompt; `preservedText` lists literal strings that must occur in both translations. Validation checks that the translations match the current source and retain those strings. The webpage displays and submits the selected language, with independent draft histories.
