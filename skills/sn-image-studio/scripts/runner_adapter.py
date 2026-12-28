"""Single Studio adapter that runs sn-image-base's Runner as one subprocess."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from configuration import (
    KEY_NAMES,
    MAX_INPUT_IMAGES,
    validate_effective_image_config,
)
from execution_limits import IMAGE_PROCESS_TIMEOUT, IMAGE_RESPONSE_TIMEOUT, error_text
from runtime_env import find_base_skill_dir, redact_text
from studio_errors import StudioError

MIME_BY_FORMAT = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
RATIO_PATTERN = re.compile(r"^[1-9][0-9]{0,4}:[1-9][0-9]{0,4}$")


def validate_ratio(value):
    if not isinstance(value, str) or not RATIO_PATTERN.fullmatch(value.strip()):
        raise StudioError("invalidImageRatio", "无效的图片比例。")
    left, _, right = value.strip().partition(":")
    width, height = int(left), int(right)
    if not 1 / 3 <= width / height <= 3:
        raise StudioError("invalidImageRatio", "无效的图片比例。")
    return f"{width}:{height}"


def runner_script_path():
    base = find_base_skill_dir()
    if base is None:
        raise StudioError("imageRunnerUnavailable", "未找到同级 sn-image-base 技能，无法运行共享 Runner。")
    runner = (base / "scripts" / "sn_agent_runner.py").resolve()
    if not runner.is_file():
        raise StudioError("imageRunnerUnavailable", "未找到 sn-image-base 的 sn_agent_runner.py。")
    return runner


def build_runner_command(prompt_path, save_path, image_paths, aspect_ratio, image_size, negative_prompt=""):
    runner = runner_script_path()
    python = str(Path(sys.executable).absolute())
    common_tail = [
        "--prompt-path", str(prompt_path),
        "--save-path", str(save_path),
        "--output-format", "json",
        "--response-format", "b64_json",
        "--no-prompt-extend",
        "--no-watermark",
        "--self-correction",
        "--no-retry",
        "--timeout", str(IMAGE_RESPONSE_TIMEOUT),
    ]
    if image_paths:
        return [
            python, "-B", "-X", "utf8", str(runner), "sn-image-edit",
            *common_tail, "--images", *[str(p) for p in image_paths], "--image-size", "auto",
        ]
    args = [
        python, "-B", "-X", "utf8", str(runner), "sn-image-generate",
        *common_tail, "--image-size", image_size, "--aspect-ratio", aspect_ratio, "--no-fallback",
    ]
    if isinstance(negative_prompt, str) and negative_prompt.strip():
        args.extend(["--negative-prompt", negative_prompt])
    return args


def _decode_json(stdout):
    try:
        value = json.loads(stdout)
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    for raw_line in reversed((stdout or "").splitlines()):
        stripped = raw_line.strip()
        if stripped.startswith("{"):
            try:
                value = json.loads(stripped)
                if isinstance(value, dict):
                    return value
            except ValueError:
                continue
    return None


def _verify_image_file(path):
    from PIL import Image

    with Image.open(path) as image:
        fmt = image.format
        image.verify()
    with Image.open(path) as image:
        image.load()
        fmt = image.format or fmt
    mime = MIME_BY_FORMAT.get(fmt)
    if mime is None:
        raise ValueError("unsupported image format")
    return mime


def _secret_values(config, env, effective):
    values = [effective["api_key"]]
    for name in KEY_NAMES:
        values.append(env.get(name, ""))
    return [v for v in values if isinstance(v, str) and len(v) >= 3]


def prepare_execution(config):
    """One resolution, validation, and frozen child environment snapshot."""
    execution = config.execution_context()
    validate_effective_image_config(execution["effective"])
    return execution


def run_image_call(config, prompt, image_paths, save_path, prompt_path, *,
                   aspect_ratio="1:1", image_size="2k", negative_prompt="", allowed_root=None,
                   execution=None):
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 64000:
        raise StudioError("invalidPrompt", "current_prompt 不能为空且最多为 64000 字符。")
    image_paths = [str(Path(p).expanduser().resolve()) for p in (image_paths or [])]
    if len(image_paths) > MAX_INPUT_IMAGES:
        raise StudioError(
            "tooManyInputImages",
            "参考图最多 {max} 张，当前 {count} 张。",
            max=MAX_INPUT_IMAGES,
            count=len(image_paths),
        )
    for path in image_paths:
        if not Path(path).is_file():
            raise StudioError("assetNotFound", "未找到图片，请重新上传。")
    if image_size not in {"2k", "4k"}:
        raise StudioError("invalidImageSize", "图片尺寸须为 2k 或 4k。")
    save_path = Path(save_path).expanduser().resolve()
    prompt_path = Path(prompt_path).expanduser().resolve()
    allowed_root = Path(allowed_root or save_path.parent).resolve()
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    save_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text(prompt, encoding="utf-8", newline="")
    ratio = validate_ratio(aspect_ratio) if not image_paths else aspect_ratio
    command = build_runner_command(prompt_path, save_path, image_paths, ratio, image_size, negative_prompt)
    # One frozen snapshot drives validation, redaction and the subprocess
    # environment; the adapter never re-reads the configuration file.
    if execution is None:
        execution = prepare_execution(config)
    env = execution["env"]
    effective = execution["effective"]
    secrets = _secret_values(config, env, effective)
    try:
        result = subprocess.run(
            command,
            env=env,
            cwd=str(allowed_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=IMAGE_PROCESS_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise StudioError(
            "imageTimeout",
            f"生图总等待超时（{IMAGE_PROCESS_TIMEOUT} 秒）；服务端结果尚未确认，请检查原任务，不要直接重复提交。",
        ) from exc
    except OSError as exc:
        raise StudioError("imageFailed", redact_text(error_text(exc, "无法启动生图进程"), secrets)) from exc

    stdout = redact_text(result.stdout or "", secrets)
    stderr = redact_text(result.stderr or "", secrets)
    if result.returncode == 3:
        lines = [line.strip() for line in stderr.splitlines() if line.strip()]
        detail = " ".join(lines)[-900:] or "仓库更新策略要求先升级技能后再生图。"
        raise StudioError("updateRequired", f"仓库更新检查要求先更新技能（未提交生图）：{detail}")

    response = _decode_json(stdout)
    if response is None:
        tail = stderr.strip()[-400:]
        detail = f" {tail}" if tail else ""
        raise StudioError("imageFailed", f"生图脚本未返回有效结果，请检查共享环境依赖与 sn-image-base。{detail}")
    if result.returncode != 0 or response.get("status") != "ok":
        err = response.get("error")
        error_type = response.get("error_type") if isinstance(response.get("error_type"), str) else ""
        if isinstance(err, str) and err.strip():
            message = err.strip()
        elif "Timeout" in error_type or "timeout" in stderr.lower():
            message = f"图像接口响应超时（{IMAGE_RESPONSE_TIMEOUT} 秒，{error_type or 'Timeout'}）；结果尚未确认，请检查原任务，不要直接重复提交。"
        else:
            meaningful = [line for line in stderr.splitlines() if line.strip() and "Using " not in line and "model " not in line]
            detail = meaningful[-1].strip()[:400] if meaningful else (f"{error_type}（无详细消息）" if error_type else "脚本未返回错误详情。")
            message = f"{error_type + ': ' if error_type else ''}{detail}"
        raise StudioError("imageFailed", redact_text(message, secrets)[:1200])

    raw_output = response.get("output")
    if not isinstance(raw_output, str) or not raw_output.strip():
        raise StudioError("imageFailed", "生图脚本未提供输出路径。")
    output = Path(raw_output).resolve()
    if output == allowed_root or not output.is_relative_to(allowed_root) or not output.is_file():
        raise StudioError("imageFailed", "生图脚本输出的文件不在本任务目录内或不存在。")
    try:
        mime = _verify_image_file(output)
    except Exception as exc:
        raise StudioError("imageFailed", "生图脚本输出的文件不是有效图片。") from exc
    model = response.get("model") if isinstance(response.get("model"), str) and response.get("model") else effective["model"]
    return {
        "output": str(output),
        "model": model,
        "operation": "edit" if image_paths else "generate",
        "mime_type": mime,
    }


def default_ratio_for_task(task):
    from catalog import case_context

    sample = task.get("case_context") or case_context(task["sample_id"])
    width, height = sample.get("width"), sample.get("height")
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        return validate_ratio(f"{width}:{height}")
    return "1:1"


def run_task_image(task, directory, config, assets, execution=None):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    params = task.get("parameters") or {}
    ratio = params.get("aspect_ratio", "auto")
    if ratio == "auto":
        ratio = default_ratio_for_task(task)
    image_paths = [assets.get(asset_id)["path"] for asset_id in task["input_images"]]
    result = run_image_call(
        config,
        task["current_prompt"],
        image_paths,
        directory / "result.png",
        directory / "submitted-prompt.txt",
        aspect_ratio=ratio,
        image_size=params.get("image_size", "2k"),
        negative_prompt=params.get("negative_prompt", ""),
        allowed_root=directory,
        execution=execution,
    )
    output = Path(result["output"])
    asset = assets.register(output.read_bytes(), output.name, result["mime_type"])
    return {
        "asset_id": asset["asset_id"],
        "image_url": asset["url"],
        "model": result["model"],
        "submitted_prompt": task["current_prompt"],
        "operation": result["operation"],
    }
