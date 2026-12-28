"""Locate the sibling sn-image-base runtime and shared Python interpreter."""
from __future__ import annotations

import os
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]


def venv_python(venv_dir: Path) -> Path:
    relative = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    return (Path(venv_dir) / relative).absolute()


def find_base_skill_dir() -> Path | None:
    candidates = [SKILL_DIR.parent / "sn-image-base"]
    absolute_parent = Path(__file__).absolute().parent.parent.parent
    candidates.append(absolute_parent / "sn-image-base")
    for candidate in candidates:
        if (candidate / "scripts" / "sn_agent_runner.py").is_file() and (
            candidate / "scripts" / "sn_image_base"
        ).is_dir():
            return candidate.resolve()
    return None


def shared_python(base_skill_dir: Path | None = None) -> Path:
    base = base_skill_dir or find_base_skill_dir()
    if base is not None:
        installed_venv = venv_python(base / ".venv")
        if installed_venv.is_file():
            return installed_venv
        if base.parent.name == "skills":
            repo_venv = venv_python(base.parent.parent / ".venv")
            if repo_venv.is_file():
                return repo_venv
    configured = os.environ.get("SN_IMAGE_PYTHON", "").strip()
    if configured and Path(configured).expanduser().is_file():
        return Path(configured).expanduser().absolute()
    return Path(sys.executable).absolute()


def redact_text(text: str, secrets: list[str] | tuple[str, ...] = ()) -> str:
    result = text or ""
    for secret in secrets:
        if secret and len(secret) >= 3:
            result = result.replace(secret, "[REDACTED]")
    import re

    result = re.sub(r"(?i)(authorization\s*:\s*bearer\s+)[^\s\"']+", r"\1[REDACTED]", result)
    result = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{16,}", r"\1[REDACTED]", result)
    return result
