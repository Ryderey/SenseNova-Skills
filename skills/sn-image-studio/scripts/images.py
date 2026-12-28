#!/usr/bin/env python3
"""Thin CLI adapter from Studio's legacy flags to the shared sn-image-base Runner."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from configuration import Configuration
from runner_adapter import prepare_execution, run_image_call
from runtime_env import redact_text
from studio_errors import StudioError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--prompt-file", required=True, type=Path)
    parser.add_argument("--images", nargs="*", default=[])
    parser.add_argument("--aspect-ratio", default="1:1")
    parser.add_argument("--image-size", choices=["2k", "4k"], default="2k")
    parser.add_argument("--negative-prompt", default="", help="Only used for text-to-image generation.")
    parser.add_argument("--save-path", required=True, type=Path)
    args = parser.parse_args()
    config = Configuration(args.env_file)
    save_path = args.save_path.expanduser().resolve()
    prompt_file = args.prompt_file.expanduser().resolve()
    temp_prompt = None
    execution = None
    try:
        prompt = prompt_file.read_text(encoding="utf-8")
        save_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=save_path.parent,
            prefix=".studio-prompt-", suffix=".txt", delete=False,
        ) as stream:
            stream.write(prompt)
            temp_prompt = Path(stream.name)
        execution = prepare_execution(config)
        result = run_image_call(
            config,
            prompt,
            args.images,
            save_path,
            temp_prompt,
            aspect_ratio=args.aspect_ratio,
            image_size=args.image_size,
            negative_prompt=args.negative_prompt,
            allowed_root=save_path.parent,
            execution=execution,
        )
        print(json.dumps({
            "status": "ok",
            "output": result["output"],
            "model": result["model"],
            "operation": result["operation"],
            "submitted_prompt": prompt,
        }, ensure_ascii=False))
        return 0
    except StudioError as exc:
        secret = ""
        if isinstance(execution, dict):
            secret = (execution.get("effective") or {}).get("api_key", "")
        message = redact_text(str(exc), [secret] if secret else [])
        print(json.dumps({"status": "failed", "error": message}, ensure_ascii=False))
        if exc.code == "updateRequired":
            return 3
        return 1
    except Exception:
        print(json.dumps({"status": "failed", "error": "图像任务失败，请检查输入或本地环境后重试。"}, ensure_ascii=False))
        return 1
    finally:
        if temp_prompt is not None:
            temp_prompt.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
