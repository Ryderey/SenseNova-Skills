#!/usr/bin/env python3
"""Harness-neutral prompt tasks and scripted SenseNova U1.6 image calls."""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import http.server
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from agent_bridge import PROFILES, AgentBridge
from catalog import case_context, load_catalog, public_catalog
from configuration import (
    MAX_INPUT_IMAGES,
    Configuration,
    validate_effective_image_config,
)
from execution_limits import DEFAULT_AGENT_TIMEOUT, error_text
from runner_adapter import run_task_image, validate_ratio
from runtime_env import shared_python
from studio_errors import StudioError

SKILL_DIR = Path(__file__).resolve().parents[1]
WEB_DIR = SKILL_DIR / "assets" / "web"
SERVICE = "sn-image-studio"
API_VERSION = 6
IMPLEMENTATION_VERSION = (
    (SKILL_DIR / "VERSION").read_text(encoding="utf-8").strip()
    if (SKILL_DIR / "VERSION").is_file() else "1.2.0"
)
ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")


def write_json(path, value):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def validate_task(body):
    if not isinstance(body, dict) or body.get("operation") not in {"rewrite_prompt", "generate_image"}:
        raise StudioError("invalidOperation", "请选择 Prompt 改写或图片生成操作。")
    for field in ("request_id", "session_id", "sample_id"):
        if not isinstance(body.get(field), str) or not ID_PATTERN.fullmatch(body[field]):
            raise StudioError("invalidTaskField", "无效的 {field}。", field=field)
    prompt = body.get("current_prompt")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 64000:
        raise StudioError("invalidPrompt", "current_prompt 不能为空且最多为 64000 字符。")
    if type(body.get("base_revision")) is not int or body["base_revision"] < 1:
        raise StudioError("invalidDraftVersion", "无效的草稿版本。")
    result = {key: body[key] for key in ("request_id", "session_id", "sample_id", "operation", "base_revision", "current_prompt")}
    if "prompt_language" in body:
        if body["prompt_language"] not in ("zh-CN", "en"):
            raise StudioError("invalidPromptLanguage", "Prompt 语言须为 zh-CN 或 en。")
        result["prompt_language"] = body["prompt_language"]
    context = case_context(body["sample_id"])
    if body.get("case_revision") and body["case_revision"] != context["revision"]:
        raise StudioError("caseUpdated", "案例已经更新，请刷新页面后重新提交。")
    images = body.get("input_images", [])
    if not isinstance(images, list) or any(not isinstance(x, str) or not ID_PATTERN.fullmatch(x) for x in images):
        raise StudioError("invalidInputImages", "请先上传图片，使用有序的图片资产 ID。")
    if len(images) > MAX_INPUT_IMAGES:
        raise StudioError(
            "tooManyInputImages",
            "参考图最多 {max} 张，当前 {count} 张；请减少后再提交。",
            max=MAX_INPUT_IMAGES,
            count=len(images),
        )
    roles = body.get("input_image_roles", [])
    if not isinstance(roles, list) or (roles and len(roles) != len(images)) or any(not isinstance(x, str) or len(x) > 200 for x in roles):
        raise StudioError("invalidImageRoles", "图片角色须与输入图片逐一对应，且每项最多 200 字符。")
    default_roles = context["recipe"]["inputRoles"]
    if not roles:
        roles = [default_roles[i] if i < len(default_roles) else "补充参考图" for i in range(len(images))]
    result.update(case_context=context, input_images=images, input_image_roles=roles)
    if body["operation"] == "rewrite_prompt":
        request = body.get("user_request")
        if not isinstance(request, str) or not request.strip() or len(request) > 6000:
            raise StudioError("invalidRewriteRequest", "user_request 不能为空且最多为 6000 字符。")
        if type(body.get("preserve_style", True)) is not bool:
            raise StudioError("invalidPreserveStyle", "preserve_style 必须为布尔值。")
        result.update(user_request=request, preserve_style=body.get("preserve_style", True))
    generate_after = body.get("generate_after_rewrite", False)
    if type(generate_after) is not bool:
        raise StudioError("invalidGenerateAfter", "generate_after_rewrite 必须为布尔值。")
    if body["operation"] == "rewrite_prompt":
        result["generate_after_rewrite"] = generate_after
    if body["operation"] == "generate_image" or generate_after:
        if len(images) < context["required_inputs"]:
            raise StudioError("requiredImages", "此案例需要至少 {count} 张输入图。", count=context["required_inputs"])
        mode = "edit" if images else "generate"
        parameters = body.get("parameters", {})
        if not isinstance(parameters, dict):
            raise StudioError("invalidImageParameters", "无效的图像参数。")
        ratio, size = parameters.get("aspect_ratio", "auto"), parameters.get("image_size", "2k")
        negative_prompt = parameters.get("negative_prompt", "")
        if ratio != "auto":
            ratio = validate_ratio(ratio)
        if size not in {"2k", "4k"}:
            raise StudioError("invalidImageSize", "图片尺寸须为 2k 或 4k。")
        if not isinstance(negative_prompt, str) or len(negative_prompt) > 4000:
            raise StudioError("invalidImageParameters", "无效的负面提示词参数。")
        result.update(creation_mode=mode, input_images=images, parameters={
            "aspect_ratio": ratio, "image_size": size, "negative_prompt": negative_prompt,
        })
    return result


def validate_response(value, task):
    if not isinstance(value, dict) or set(value) != {"new_prompt", "summary", "changes"}:
        raise ValueError("需要 new_prompt、summary、changes 三个字段。")
    if not isinstance(value["new_prompt"], str) or not value["new_prompt"].strip() or len(value["new_prompt"]) > 64000:
        raise ValueError("请返回有效的完整 Prompt。")
    if not isinstance(value["summary"], str) or len(value["summary"]) > 2000:
        raise ValueError("修改摘要无效。")
    if not isinstance(value["changes"], list) or len(value["changes"]) > 30 or any(not isinstance(x, str) or len(x) > 2000 for x in value["changes"]):
        raise ValueError("修改列表无效。")
    try:
        original = json.loads(task["current_prompt"])
    except ValueError:
        original = None
    if isinstance(original, (dict, list)):
        try:
            revised = json.loads(value["new_prompt"])
        except ValueError as exc:
            raise ValueError("结构化 Prompt 必须保持有效 JSON。") from exc
        if type(revised) is not type(original):
            raise ValueError("请保留结构化 Prompt 的根类型。")
    return value


def image_config_fingerprint(resolved):
    """Stable fingerprint of the effective image config; never persists the key."""
    payload = {name: resolved.get(name) for name in ("api_key", "base_url", "model", "protocol")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _windows_creation_ticks(pid):
    import ctypes
    from ctypes import wintypes

    class _FILETIME(ctypes.Structure):
        _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        creation, exit_time, kernel_time, user_time = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        if not kernel32.GetProcessTimes(
            handle, ctypes.byref(creation), ctypes.byref(exit_time),
            ctypes.byref(kernel_time), ctypes.byref(user_time),
        ):
            return None
        return (creation.high << 32) | creation.low
    finally:
        kernel32.CloseHandle(handle)


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _ps_start_stamp(pid):
    """Trusted fallback identity on POSIX systems without /proc (macOS/BSD)."""
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5, check=False, env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    stamp = " ".join((result.stdout or "").split())
    return stamp or None


def _fallback_posix_identity(pid):
    if not _pid_alive(pid):
        return False, None
    stamp = _ps_start_stamp(pid)
    return (True, f"ps:{stamp}") if stamp else (True, None)


def _procfs_start_identity(pid):
    """Return (state, identity): ("alive"|"dead"|"unavailable", ...)."""
    if not Path("/proc").is_dir():
        return "unavailable", None
    try:
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
        return "alive", int(fields[19])
    except FileNotFoundError:
        return "dead", None
    except (OSError, IndexError, ValueError):
        return "unavailable", None


def _posix_process_identity(pid):
    state, identity = _procfs_start_identity(pid)
    if state == "alive":
        return True, identity
    if state == "dead":
        return False, None
    return _fallback_posix_identity(pid)


def _process_start_identity(pid):
    """Return (alive, identity); identity is None when alive but unverifiable.

    Windows uses creation ticks from a queried process handle. POSIX reads
    /proc/<pid>/stat start time when procfs exists; without procfs (or when
    that entry cannot be read) it falls back to a ps start timestamp. Two
    missing identities are never treated as equal.
    """
    if os.name == "nt":
        ticks = _windows_creation_ticks(pid)
        return (ticks is not None, ticks)
    return _posix_process_identity(pid)


def _runtime_identity_owned(runtime, port):
    if not isinstance(runtime, dict) or runtime.get("port") != port:
        return False
    pid = runtime.get("pid")
    ticks = runtime.get("start_ticks")
    if not isinstance(pid, int) or ticks is None:
        return False
    return _process_creation_ticks(pid) == ticks


def _runtime_owned(runtime, launch_token, port):
    if not isinstance(runtime, dict) or runtime.get("launch_token") != launch_token:
        return False
    return _runtime_identity_owned(runtime, port)


def _reuse_instance_owned(healthy, runtime, port):
    if not isinstance(runtime, dict) or not isinstance(healthy, dict):
        return False
    instance_id = runtime.get("instance_id")
    if not isinstance(instance_id, str) or not instance_id:
        return False
    return (
        healthy.get("instance_id") == instance_id
        and _runtime_identity_owned(runtime, port)
    )


def _read_runtime_record(directory):
    try:
        runtime = json.loads((Path(directory) / "serve-runtime.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return runtime if isinstance(runtime, dict) else None


def _launch_instance_owned(healthy, runtime, launch_token, port, child_alive):
    if not child_alive or not isinstance(runtime, dict) or not isinstance(healthy, dict):
        return False
    instance_id = runtime.get("instance_id")
    if not isinstance(instance_id, str) or not instance_id:
        return False
    return (
        healthy.get("instance_id") == instance_id
        and _runtime_owned(runtime, launch_token, port)
    )


def _process_creation_ticks(pid):
    """Opaque alive identity used for ownership checks; None if gone/unknown."""
    alive, identity = _process_start_identity(pid)
    return identity if alive else None


def _terminate_verified_pid(pid, expected_identity):
    if expected_identity is None:
        return False
    alive, current = _process_start_identity(pid)
    if not alive or current is None or current != expected_identity:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class _FILETIME(ctypes.Structure):
            _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x0001 | 0x1000, False, pid)
        if not handle:
            return False
        try:
            creation, exit_time, kernel_time, user_time = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
            if not kernel32.GetProcessTimes(
                handle, ctypes.byref(creation), ctypes.byref(exit_time),
                ctypes.byref(kernel_time), ctypes.byref(user_time),
            ):
                return False
            if ((creation.high << 32) | creation.low) != expected_identity:
                return False
            return bool(kernel32.TerminateProcess(handle, 1))
        finally:
            kernel32.CloseHandle(handle)
    try:
        group = os.getpgid(pid)
    except OSError:
        group = None
    try:
        if group == pid and group != os.getpgrp():
            os.killpg(group, 15)
        else:
            os.kill(pid, 15)
        return True
    except OSError:
        return False


class _LaunchCleanupError(RuntimeError):
    """Controlled launch-cleanup failure safe for public error output."""


class _LaunchOutputError(Exception):
    """The caller may already have received part or all of the result line."""


def _discard_failed_stream(stream):
    # CPython flushes buffered stdio again at shutdown, which can replace the
    # launch exit status with 120. Only redirect the CLI's original streams.
    if stream is None or (stream is not sys.__stdout__ and stream is not sys.__stderr__):
        return
    try:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), stream.fileno())
    except (OSError, ValueError):
        pass


def _write_launch_result(payload):
    try:
        print(json.dumps(payload, ensure_ascii=False))
        sys.stdout.flush()
    except Exception as exc:
        _discard_failed_stream(sys.stdout)
        raise _LaunchOutputError() from exc


def _report_output_failure(exc, failure=None):
    # Never append a second JSON object to a possibly broken stdout stream.
    if failure is None:
        message = "启动结果输出失败，请忽略本次标准输出并检查服务状态。"
        failures = getattr(exc, "launch_cleanup_failures", ())
        if failures:
            message += " 清理失败：" + "；".join(failures)
        failure = {"status": "failed", "error_code": "launchOutputFailed", "error": message}
    if sys.stderr is not None and sys.stderr is not sys.stdout:
        try:
            print(json.dumps(failure, ensure_ascii=False), file=sys.stderr, flush=True)
        except Exception:
            _discard_failed_stream(sys.stderr)
    return 1


def _stop_launch_child(child):
    """Stop the direct launcher child; on Windows walk its tree.

    The venv python may be a trampoline whose real interpreter is a child,
    so a plain terminate could leave the server process orphaned.
    """
    if child.poll() is not None:
        return
    taskkill_error = None
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(child.pid), "/T", "/F"],
                capture_output=True, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            taskkill_error = "Windows 进程树终止命令执行失败，无法确认后代进程已退出"
        else:
            returncode = getattr(result, "returncode", None)
            if returncode != 0:
                shown = returncode if isinstance(returncode, int) else "未知"
                taskkill_error = (
                    f"Windows 进程树终止命令返回非零（{shown}），无法确认后代进程已退出"
                )
    else:
        try:
            child.terminate()
        except OSError:
            raise _LaunchCleanupError("启动子进程终止失败") from None
    try:
        child.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass
    if child.poll() is None:
        detail = f"启动子进程 {child.pid} 未确认退出"
        if taskkill_error:
            detail += f"；{taskkill_error}"
        raise _LaunchCleanupError(detail)
    if taskkill_error:
        raise _LaunchCleanupError(f"{taskkill_error}；直属进程已退出")


def _windows_process_state(pid):
    import ctypes
    from ctypes import wintypes

    class _FILETIME(ctypes.Structure):
        _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000 | 0x00100000, False, pid)
    if not handle:
        return ("dead", None) if kernel32.GetLastError() == 87 else ("unavailable", None)
    try:
        if kernel32.WaitForSingleObject(handle, 0) == 0:
            return "dead", None
        creation, exit_time, kernel_time, user_time = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        if not kernel32.GetProcessTimes(
            handle, ctypes.byref(creation), ctypes.byref(exit_time),
            ctypes.byref(kernel_time), ctypes.byref(user_time),
        ):
            return "unavailable", None
        return "alive", (creation.high << 32) | creation.low
    finally:
        kernel32.CloseHandle(handle)


def _runtime_process_state(pid):
    if os.name == "nt":
        return _windows_process_state(pid)
    alive, identity = _posix_process_identity(pid)
    if not alive:
        return "dead", None
    if identity is None:
        return "unavailable", None
    return "alive", identity


def _runtime_instance_stopped(pid, expected_ticks):
    state, identity = _runtime_process_state(pid)
    if state == "dead":
        return True
    if state == "unavailable":
        return False
    return identity != expected_ticks


def _stop_verified_runtime(directory, launch_token):
    """Stop the runtime-recorded server only when it carries this launch's token."""
    try:
        runtime = json.loads((Path(directory) / "serve-runtime.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(runtime, dict) or runtime.get("launch_token") != launch_token:
        return False
    pid = runtime.get("pid")
    ticks = runtime.get("start_ticks")
    if not isinstance(pid, int) or ticks is None:
        raise _LaunchCleanupError("运行记录实例标识无效，未确认退出")
    _terminate_verified_pid(pid, ticks)
    deadline = time.monotonic() + 5
    while True:
        if _runtime_instance_stopped(pid, ticks):
            return True
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    raise _LaunchCleanupError(f"运行记录实例未确认退出（pid {pid}）")


def _cleanup_failure_text(label, exc):
    if isinstance(exc, _LaunchCleanupError):
        return f"{label}：{exc}"
    return f"{label}：{type(exc).__name__}（详情已脱敏）"


def _cleanup_launch_owned(directory, child, launch_token):
    failures = []
    try:
        _stop_launch_child(child)
    except Exception as exc:
        failures.append(_cleanup_failure_text("启动子进程清理失败", exc))
    runtime_failure = False
    try:
        _stop_verified_runtime(directory, launch_token)
    except Exception as exc:
        runtime_failure = True
        failures.append(_cleanup_failure_text("运行记录实例清理失败", exc))
    if not runtime_failure:
        runtime = _read_runtime_record(directory)
        if isinstance(runtime, dict) and runtime.get("launch_token") == launch_token:
            pid = runtime.get("pid")
            ticks = runtime.get("start_ticks")
            if isinstance(pid, int) and ticks is not None and _process_creation_ticks(pid) == ticks:
                failures.append(f"本次启动的服务实例尚未退出（pid {pid}）")
    return failures


def _raise_launch_failure(directory, child, launch_token, failure_code, reason):
    failures = _cleanup_launch_owned(directory, child, launch_token)
    message = reason
    if failures:
        message += "；清理失败：" + "；".join(failures)
    error = RuntimeError(message)
    error.launch_error_code = failure_code
    error.launch_cleanup_handled = True
    raise error


def _cleanup_interrupted_launch(directory, child, launch_token, exc):
    failures = _cleanup_launch_owned(directory, child, launch_token)
    if failures:
        if callable(getattr(exc, "add_note", None)):
            for failure in failures:
                exc.add_note(f"清理失败：{failure}")
        try:
            exc.launch_cleanup_failures = list(failures)
        except (AttributeError, TypeError):
            pass
    return failures


class TaskStore:
    def __init__(self, directory, image_runner=None, asset_resolver=None, bridge=None, config_snapshot=None,
                 execution_builder=None, config_guard=None):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.image_runner = image_runner
        self.asset_resolver = asset_resolver
        self.bridge = bridge or AgentBridge()
        self.config_snapshot = config_snapshot
        self.execution_builder = execution_builder
        self.config_guard = config_guard
        self.condition = threading.Condition()
        self.tasks = {}
        self.cancellations = {}
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="studio-task")
        for path in self.directory.glob("*/task.json"):
            try:
                task = json.loads(path.read_text(encoding="utf-8"))
                if task.get("status") in {"queued", "running"}:
                    task.update(status="failed", error_code="serviceRestarted", error="服务已重启，上次结果可能未确认。请检查原任务文件；不会自动重试。")
                    write_json(path, task)
                self.tasks[task["request_id"]] = task
            except (OSError, ValueError, KeyError):
                continue

    def _save(self, task):
        directory = self.directory / task["request_id"]
        directory.mkdir(exist_ok=True)
        write_json(directory / "task.json", task)

    def submit(self, body, *, resolved=None):
        request = validate_task(body)
        if request["input_images"]:
            if self.asset_resolver is None:
                raise StudioError("assetsUnavailable", "图片资产尚未就绪。")
            for asset_id in request["input_images"]:
                self.asset_resolver(asset_id)
        fingerprint = hashlib.sha256(json.dumps(request, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        with self.condition:
            existing = self.tasks.get(request["request_id"])
            if existing:
                if existing["fingerprint"] != fingerprint:
                    raise FileExistsError("同一请求 ID 已用于其他内容。")
                return dict(existing)
            if sum(t["status"] in {"queued", "running"} for t in self.tasks.values()) >= 8:
                raise OverflowError("待处理任务较多，请稍后再试。")
            if (request["operation"] == "generate_image" or request.get("generate_after_rewrite")) and self.image_runner is None:
                raise StudioError("imageRunnerUnavailable", "图片执行脚本尚未就绪。")
            if request["operation"] == "rewrite_prompt" and not self.bridge.public()["available"]:
                raise StudioError("configureAgent", self.bridge.public()["message"])
            task = {**request, "status": "queued", "phase": "queued", "fingerprint": fingerprint, "created_at": time.time()}
            if resolved is not None:
                task["config_fingerprint"] = image_config_fingerprint(resolved)
            elif self.config_snapshot is not None:
                task["config_fingerprint"] = image_config_fingerprint(self.config_snapshot())
            if request["operation"] == "rewrite_prompt":
                task.update(harness=self.bridge.harness, execution_token=secrets.token_urlsafe(32))
            self.tasks[request["request_id"]] = task
            self.cancellations[request["request_id"]] = threading.Event()
            self._save(task)
            self.pool.submit(self._run_image if request["operation"] == "generate_image" else self._run_agent, request["request_id"])
            return dict(task)

    def get(self, request_id):
        with self.condition:
            task = self.tasks.get(request_id)
            return dict(task) if task else None

    def cancel(self, request_id):
        with self.condition:
            task = self.tasks.get(request_id)
            if not task:
                raise StudioError("unknownTask", "未找到任务。")
            if task["status"] not in {"queued", "running"}:
                return dict(task)
            if task.get("phase") == "generating":
                raise FileExistsError("生图已提交，请等待原请求结果，避免重复计费。")
            self.cancellations[request_id].set()
            task.update(status="cancelled", phase="cancelled", finished_at=time.time())
            self._save(task)
            return dict(task)

    def _event(self, request_id, event):
        with self.condition:
            task = self.tasks[request_id]
            if task["status"] != "running" or task.get("phase") == "generating":
                return
            task.update({k: v for k, v in event.items() if k in {"phase", "agent_info", "acp_session_id", "activity", "tool_status"}})
            self._save(task)

    def _run_agent(self, request_id):
        with self.condition:
            task = self.tasks[request_id]
            if task["status"] != "queued":
                return
            task.update(status="running", phase="connecting")
            self._save(task)
        mailbox_stop = threading.Event()
        mailbox_thread = None
        try:
            directory = self.directory / request_id / "agent"
            directory.mkdir(exist_ok=True)
            inputs = []
            for index, asset_id in enumerate(task["input_images"]):
                item = self.asset_resolver(asset_id)
                target = directory / f"input-{index + 1}{Path(item['path']).suffix}"
                shutil.copyfile(item["path"], target)
                inputs.append({"path": str(target), "order": index + 1, "role": task["input_image_roles"][index], "media_type": item["media_type"]})
            snapshot = {**public_task(task), "input_assets": inputs}
            write_json(directory / "task-input.json", snapshot)
            write_json(directory / "job-access.json", {"request_id": request_id, "token": task["execution_token"]})
            shutil.copyfile(SKILL_DIR / "SKILL.md", directory / "SKILL.md")
            shutil.copyfile(SKILL_DIR / "scripts" / "execute_task.py", directory / "execute_task.py")
            shutil.copyfile(SKILL_DIR / "scripts" / "execution_limits.py", directory / "execution_limits.py")
            mailbox_thread = threading.Thread(target=self._serve_mailbox, args=(request_id, directory, mailbox_stop), daemon=True)
            mailbox_thread.start()
            self.bridge.run(snapshot, directory, lambda event: self._event(request_id, event), self.cancellations[request_id])
            with self.condition:
                if task["status"] == "running" and task.get("phase") != "generating":
                    raise StudioError("agentNoResult", "Agent 已结束，但未通过 execute_task.py 提交有效结果。")
        except Exception as exc:
            with self.condition:
                # A late ACP error must not overwrite a paid request's result.
                if task["status"] == "running" and task.get("phase") != "generating":
                    issue = exc.payload() if isinstance(exc, StudioError) else {
                        "error_code": "agentFailed", "error": str(exc)[:1200] or "ACP 连接超时。",
                    }
                    task.update(status="failed", **issue, finished_at=time.time())
                    self._save(task)

        finally:
            mailbox_stop.set()
            if mailbox_thread:
                mailbox_thread.join()

    def _serve_mailbox(self, request_id, directory, stop):
        incoming = directory / "execution-request.json"
        while not stop.wait(.05):
            if not incoming.is_file():
                continue
            try:
                if incoming.stat().st_size > 262144:
                    raise ValueError("任务结果过大。")
                body = json.loads(incoming.read_text(encoding="utf-8"))
                if body.get("request_id") != request_id:
                    raise ValueError("任务 ID 不匹配。")
                task = self.execute_result(request_id, body.get("token"), body.get("response"))
                receipt = {key: task[key] for key in ("status", "phase", "response", "image", "error") if key in task}
            except (ValueError, TypeError, OSError, KeyError) as exc:
                receipt = {"status": "failed", "error": str(exc)[:1200]}
            write_json(directory / "execution-receipt.json", receipt)
            return

    def execute_result(self, request_id, token, response):
        with self.condition:
            task = self.tasks.get(request_id)
            if not task or not isinstance(token, str) or not secrets.compare_digest(task.get("execution_token", ""), token):
                raise ValueError("无效的任务凭证。")
            response = validate_response(response, task)
            if "response" in task:
                if task["response"] != response:
                    raise FileExistsError("此任务已提交不同的改写结果。")
                return dict(task)  # Idempotent, including failures/uncertain images.
            if task["status"] != "running":
                raise FileExistsError("任务已结束，无法执行。")
            task["response"] = response
            generate = task["generate_after_rewrite"]
            if generate:
                task["phase"] = "generating"
                task["generation_started_at"] = time.time()
            else:
                task.update(status="succeeded", phase="completed", finished_at=time.time())
            self._save(task)  # Durable boundary BEFORE the paid request.
            image_task = {**task, "current_prompt": response["new_prompt"]}
        if generate:
            self._produce_image(task, image_task, image_key="image")
        return self.get(request_id)

    def _run_image(self, request_id):
        with self.condition:
            task = self.tasks[request_id]
            if task["status"] != "queued":
                return
            task.update(status="running", phase="generating", generation_started_at=time.time())
            self._save(task)
            snapshot = dict(task)
        self._produce_image(task, snapshot, image_key="response")

    def _produce_image(self, task, snapshot, image_key):
        try:
            expected = task.get("config_fingerprint")
            execution = None
            if self.config_snapshot is not None:
                if self.execution_builder is not None and self.config_guard is not None:
                    # One short critical section coordinated with config
                    # saves: take one immutable effective snapshot, compare
                    # the submit-time fingerprint, pre-flight it and freeze
                    # the execution context. Network calls and the child
                    # wait never hold this guard.
                    with self.config_guard:
                        resolved = self.config_snapshot()
                        execution = self.execution_builder(resolved)
                        if expected and image_config_fingerprint(execution["effective"]) != expected:
                            raise StudioError(
                                "configurationChanged",
                                "服务配置（端点、凭据或模型）已变更；为避免把旧任务发往新配置，本任务已停止，请重新提交。",
                            )
                        validate_effective_image_config(execution["effective"])
                elif expected and image_config_fingerprint(self.config_snapshot()) != expected:
                    raise StudioError(
                        "configurationChanged",
                        "服务配置（端点、凭据或模型）已变更；为避免把旧任务发往新配置，本任务已停止，请重新提交。",
                    )
            if execution is None:
                response = self.image_runner(snapshot, self.directory / task["request_id"])
            else:
                response = self.image_runner(snapshot, self.directory / task["request_id"], execution)
            update = {"status": "succeeded", "phase": "completed", image_key: response}
        except StudioError as exc:
            update = {"status": "failed", "error_code": exc.code, "error": error_text(exc, "图像任务失败")[:1200]}
        except Exception as exc:
            update = {"status": "failed", "error_code": "imageFailed", "error": error_text(exc, "图像任务失败")[:1200]}
        with self.condition:
            task.update(update, finished_at=time.time())
            self._save(task)


def public_task(task):
    return {k: v for k, v in task.items() if k not in {"execution_token", "fingerprint", "config_fingerprint"}}


class Assets:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def get(self, asset_id):
        if not isinstance(asset_id, str) or not ID_PATTERN.fullmatch(asset_id):
            raise StudioError("invalidAssetID", "无效的图片 ID。")
        path = self.directory / f"{asset_id}.json"
        if not path.is_file():
            raise StudioError("assetNotFound", "未找到图片，请重新上传。")
        item = json.loads(path.read_text(encoding="utf-8"))
        file_path = Path(item.get("path", "")).resolve()
        if not file_path.is_relative_to(self.directory.resolve()) or not file_path.is_file():
            raise StudioError("assetNotFound", "未找到图片，请重新上传。")
        return item

    def register(self, data, name, media_type):
        suffixes = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
        if media_type not in suffixes or not data or len(data) > 80 * 1024 * 1024:
            raise StudioError("invalidImageFormat", "不支持的图片格式或文件过大。")
        valid = ((media_type == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n")) or
                 (media_type == "image/jpeg" and data.startswith(b"\xff\xd8\xff")) or
                 (media_type == "image/webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP"))
        if not valid:
            raise StudioError("imageFormatMismatch", "图片内容与文件类型不匹配。")
        try:
            import io

            from PIL import Image
            with Image.open(io.BytesIO(data)) as image:
                image.verify()
        except Exception as exc:
            raise StudioError("invalidImageFormat", "图片内容无法解码。") from exc
        asset_id = uuid.uuid4().hex
        path = self.directory / (asset_id + suffixes[media_type])
        path.write_bytes(data)
        item = {"asset_id": asset_id, "file_name": Path(name).name, "media_type": media_type,
                "path": str(path), "url": f"/api/assets/{asset_id}/file"}
        write_json(self.directory / f"{asset_id}.json", item)
        return item

    def upload(self, body):
        if not isinstance(body, dict) or not isinstance(body.get("data_url"), str) or ";base64," not in body["data_url"]:
            raise StudioError("imageContentRequired", "请提交图片内容。")
        media_type, encoded = body["data_url"].split(";base64,", 1)
        media_type = media_type.removeprefix("data:")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise StudioError("imageContentRequired", "图片 Base64 内容无效。") from exc
        if len(data) > 20 * 1024 * 1024:
            raise StudioError("imageTooLarge", "上传图片最多 20 MB。")
        return self.register(data, str(body.get("file_name", "image")), media_type)


def run_image(task, directory, config, assets, execution=None):
    try:
        return run_task_image(task, directory, config, assets, execution=execution)
    except StudioError:
        raise
    except Exception as exc:
        raise RuntimeError("图像任务执行失败，请检查本地服务日志后重试。") from exc


class _StudioHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is not None:
                self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        super().server_bind()


def make_server(port, store, config, assets, config_guard=None, *, instance_id=None):
    config_lock = config_guard or threading.Lock()
    if isinstance(getattr(store, "bridge", None), AgentBridge):
        store.bridge.configuration = config
    instance_id = instance_id or secrets.token_hex(16)
    class Handler(http.server.SimpleHTTPRequestHandler):
        # Windows registry associations can map .js to text/plain, which browsers refuse for ES modules.
        extensions_map = {
            **http.server.SimpleHTTPRequestHandler.extensions_map,
            ".js": "text/javascript; charset=utf-8",
            ".mjs": "text/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".svg": "image/svg+xml",
        }

        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(WEB_DIR), **kwargs)

        def _valid_host(self):
            return self.headers.get("Host") in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}

        def json_response(self, status, value):
            body = json.dumps(value, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            try:
                self.end_headers()
                self.wfile.write(body)
            except ConnectionError:
                # A timed-out save or verification may finish after disconnect.
                self.close_connection = True

        def do_GET(self):
            if not self._valid_host():
                return self.json_response(403, {"error": "仅支持本机访问。", "error_code": "localOnly"})
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/catalog":
                try:
                    return self.json_response(200, public_catalog(load_catalog()))
                except (OSError, ValueError) as exc:
                    return self.json_response(500, {"error": str(exc)})
            if path in {"/api/config", "/api/health"}:
                with config_lock:
                    version = self.headers.get("X-Studio-Verify-Version")
                    if version and path == "/api/config" and self.headers.get("X-Image-Studio") == "1":
                        config.retire_version(version)
                    status = config.public()
                if path == "/api/config":
                    return self.json_response(200, status)
                return self.json_response(200, {"service": SERVICE, "instance_id": instance_id,
                    "api_version": API_VERSION,
                    "implementation_version": IMPLEMENTATION_VERSION,
                    "work_dir": str(Path.cwd().resolve()),
                    "data_dir": str(store.directory.parent.resolve()),
                    "max_input_images": MAX_INPUT_IMAGES,
                    "rewrite_available": store.bridge.public()["available"], "rewrite_mode": "acp", "agent": store.bridge.public(),
                    "configuration": status})
            if path.startswith("/api/tasks/"):
                request_id = path.rsplit("/", 1)[-1]
                task = store.get(request_id) if ID_PATTERN.fullmatch(request_id) else None
                return self.json_response(200 if task else 404, public_task(task) if task else {"error": "未找到任务。", "error_code": "unknownTask"})
            if path.startswith("/api/assets/") and path.endswith("/file"):
                try:
                    item = assets.get(path.split("/")[-2])
                    file = Path(item["path"])
                    self.send_response(200)
                    self.send_header("Content-Type", item["media_type"])
                    self.send_header("Content-Length", str(file.stat().st_size))
                    self.send_header("Cache-Control", "private, max-age=3600")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    with file.open("rb") as stream:
                        shutil.copyfileobj(stream, self.wfile)
                except (ValueError, OSError):
                    return self.json_response(404, {"error": "未找到图片。", "error_code": "unknownAsset"})
                return
            if path.startswith("/api/"):
                return self.json_response(404, {"error": "未找到接口。", "error_code": "unknownEndpoint"})
            super().do_GET()

        def send_head(self):
            # GET and HEAD share this allowlist; package files and directory listings are not web assets.
            path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
            pages = {"/", "/index.html", "/app.js", "/case-copy.js", "/drafts.js", "/i18n.js", "/styles.css", "/favicon.ico", "/sensetime-brand.png"}
            asset = re.fullmatch(r"/assets/[A-Za-z0-9_.-]+\.(?:png|jpg|jpeg|webp|svg|ico)", path)
            target = (WEB_DIR / path.lstrip("/")).resolve()
            if not self._valid_host() or (path not in pages and not asset) or not target.is_relative_to(WEB_DIR.resolve()):
                self.send_error(404, "File not found")
                return None
            return super().send_head()

        def end_headers(self):
            if not self.path.startswith("/api/assets/"):
                self.send_header("Cache-Control", "no-cache")
            super().end_headers()

        def do_POST(self):
            origin = self.headers.get("Origin")
            allowed = {f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}"}
            if not self._valid_host() or self.headers.get("X-Image-Studio") != "1" or (origin and origin not in allowed):
                return self.json_response(403, {"error": "请从本地 Image Studio 页面或 skill 脚本提交。", "error_code": "localSubmitOnly"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                limit = 30 * 1024 * 1024 if self.path == "/api/assets" else 262144
                if not 0 < length <= limit:
                    return self.json_response(413, {"error": "请求过大或为空。", "error_code": "invalidRequestSize"})
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise StudioError("invalidJSONBody", "请求必须是 JSON 对象。")
                if self.path == "/api/config":
                    with config_lock:
                        result = config.save(body, require_version=True)
                    return self.json_response(200, result)
                if self.path.startswith("/api/tasks/") and self.path.endswith("/cancel"):
                    try:
                        task = store.cancel(self.path.split("/")[-2])
                    except FileExistsError as exc:
                        return self.json_response(409, {
                            "error": str(exc), "error_code": "cancelAlreadyGenerating",
                        })
                    return self.json_response(200, public_task(task))
                if self.path not in {"/api/assets", "/api/rewrites", "/api/generations"}:
                    return self.json_response(404, {"error": "未找到接口。", "error_code": "unknownEndpoint"})
                with config_lock:
                    status = config.public()
                if not status["configured"]:
                    return self.json_response(412, {"error": "请先配置 SenseNova API Key 和模型。", "error_code": "configureBeforeUse", "configuration": status})
                if self.path == "/api/assets":
                    item = assets.upload(body)
                    return self.json_response(201, {k: v for k, v in item.items() if k != "path"})
                if self.path in {"/api/rewrites", "/api/generations"}:
                    expected = "rewrite_prompt" if self.path == "/api/rewrites" else "generate_image"
                    if not isinstance(body, dict) or body.get("operation") != expected:
                        raise StudioError("operationMismatch", "任务类型与接口不匹配。")
                    if (expected == "generate_image" or body.get("generate_after_rewrite") is True) and not status["image_ready"]:
                        return self.json_response(412, {"error": "请安装共享图像依赖（sn-image-base/requirements.txt 或 sn-image-studio/requirements.txt）。", "error_code": "missingImageDependencies", "configuration": status})
                    try:
                        with config_lock:
                            resolved = (config.resolve_for_version(body["config_version"])
                                        if "config_version" in body else None)
                            task = store.submit(body, resolved=resolved)
                    except FileExistsError as exc:
                        return self.json_response(409, {"error": str(exc), "error_code": "duplicateTaskId"})
                    except OverflowError as exc:
                        return self.json_response(429, {"error": str(exc), "error_code": "queueFull"})
                    return self.json_response(202, public_task(task))
                return self.json_response(404, {"error": "未找到接口。", "error_code": "unknownEndpoint"})
            except StudioError as exc:
                status = 409 if exc.code in {"configVersionConflict", "configurationChanged"} else 400
                error = exc.payload()
                if self.path == "/api/config":
                    if exc.code == "configSaveUnconfirmed":
                        status = 500
                    else:
                        error["write_outcome"] = "rejected"
                return self.json_response(status, error)
            except ConnectionError:
                # A client that timed out may already have closed its socket.
                self.close_connection = True
            except Exception:
                return self.json_response(400, {"error": "请求处理失败，请检查输入或本地服务日志后重试。"})

    server = _StudioHTTPServer(("127.0.0.1", port), Handler)
    return server


def api_call(port, route, body=None, timeout=5):
    headers = {"Content-Type": "application/json", "X-Image-Studio": "1"}
    req = urllib.request.Request(f"http://127.0.0.1:{port}{route}",
        data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.load(response)


def _valid_health_payload(value):
    if not isinstance(value, dict) or value.get("service") != SERVICE:
        return False
    for field in ("instance_id", "implementation_version", "work_dir", "data_dir", "rewrite_mode"):
        item = value.get(field)
        if not isinstance(item, str) or not item.strip():
            return False
    for field in ("api_version", "max_input_images"):
        item = value.get(field)
        if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
            return False
    if not isinstance(value.get("rewrite_available"), bool):
        return False
    return isinstance(value.get("configuration"), dict) and isinstance(value.get("agent"), dict)


def _probe_health(port):
    try:
        value = api_call(port, "/api/health", timeout=1)
    except urllib.error.HTTPError:
        return None, "status"
    except OSError:
        return None, "connection"
    except ValueError:
        return None, "malformed"
    if not _valid_health_payload(value):
        return None, "malformed"
    return value, "ok"


def probe(port):
    value, _kind = _probe_health(port)
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="Start the harness-neutral local studio")
    serve.add_argument("--data-dir", type=Path)
    serve.add_argument("--background", action="store_true")
    serve.add_argument("--language", choices=("auto", "zh-CN", "en"), default="auto",
                       help="Initial UI language in the launch URL; auto uses the saved preference or browser language")
    doctor = sub.add_parser("doctor", help="Check SN_* configuration without printing credentials")
    configure = sub.add_parser("configure", help="Save configuration from JSON on stdin")
    serve.add_argument("--port", type=int, default=4318)
    for command in (serve, doctor):
        command.add_argument("--harness", choices=PROFILES)
        command.add_argument("--acp-command", help="ACP launch argv as a JSON array; overrides the selected profile's executable")
        command.add_argument("--agent-timeout", type=int, default=DEFAULT_AGENT_TIMEOUT)
    for command in (serve, doctor, configure):
        command.add_argument("--env-file", type=Path, default=None,
                             help="Explicit .env path; otherwise SN_ENV_FILE, then nearest .env above the working directory")
    args = parser.parse_args()
    # Only the runtime record needs the parent's one-time ownership token.
    # Remove it before resolving dotenv values or constructing any child env.
    runtime_token = os.environ.pop("SN_LAUNCH_TOKEN", "")
    os.umask(0o077)
    try:
        bridge = AgentBridge(getattr(args, "harness", None),
                             json.loads(args.acp_command) if getattr(args, "acp_command", None) else None,
                             getattr(args, "agent_timeout", DEFAULT_AGENT_TIMEOUT))
        if bridge.command and not bridge.harness:
            raise ValueError("使用 --acp-command 时必须指定 --harness。")
        if bridge.timeout <= 0:
            raise ValueError("--agent-timeout 必须为正数。")
        if args.command in {"doctor", "configure"}:
            config = Configuration(args.env_file)
            # `configure` is a one-shot stdin call: it keeps its explicit
            # allow_endpoint_key_reuse boolean for this single invocation.
            status = (config.save(json.load(sys.stdin), allow_legacy_reuse=True)
                      if args.command == "configure" else config.public())
            print(json.dumps({**status, "agent": bridge.public()}, ensure_ascii=False))
            return 0 if status["configured"] and (not bridge.harness or bridge.public()["available"]) else 2
        if not 1 <= args.port <= 65535:
            raise ValueError("无效的端口。")
        directory = (args.data_dir or Path.home() / ".cache" / SERVICE / str(args.port)).expanduser().resolve()
        config = Configuration(args.env_file)
        directory.mkdir(parents=True, exist_ok=True)
        work_dir = str(Path.cwd().resolve())
        url = f"http://127.0.0.1:{args.port}/"
        if args.language != "auto":
            url += "?" + urllib.parse.urlencode({"lang": args.language})
        def launch_matches(existing):
            if not _valid_health_payload(existing):
                return False
            existing_config = existing["configuration"]
            if "explicit_env_file" not in existing_config:
                return False
            return (existing.get("api_version") == API_VERSION
                    and existing.get("implementation_version") == IMPLEMENTATION_VERSION
                    and existing["agent"].get("launch_id") == bridge.launch_id
                    and existing_config.get("explicit_env_file") == config.explicit
                    and existing_config.get("env_file") == str(config.env_file)
                    and existing_config.get("save_target") == str(config.save_target)
                    and existing.get("data_dir") == str(directory)
                    and existing.get("work_dir") == work_dir)

        if args.background:
            existing = probe(args.port)
            if existing:
                if not launch_matches(existing):
                    raise ValueError("该端口运行不同版本、harness、配置来源、写入目标或工作目录的服务，请先停止旧进程或另选端口。")
                runtime = _read_runtime_record(directory)
                if not _reuse_instance_owned(existing, runtime, args.port):
                    raise ValueError(
                        "该端口服务无法通过本数据目录的运行记录、实例标识与进程身份确认属于同一实例，"
                        "已拒绝复用；请先停止旧服务或另选端口。"
                    )
                _write_launch_result({"status": "ok", "url": url, "reused": True,
                                      "configuration": existing["configuration"]})
                return 0
            launch_token = secrets.token_hex(16)
            py = str(shared_python())
            command = [py, "-B", "-X", "utf8", str(Path(__file__).resolve()), "serve", "--port", str(args.port),
                       "--data-dir", str(directory), "--agent-timeout", str(args.agent_timeout)]
            if config.explicit:
                command.extend(["--env-file", str(config.env_file)])
            if args.harness:
                command.extend(["--harness", args.harness])
            if args.acp_command:
                command.extend(["--acp-command", args.acp_command])
            # Auto-discovered files must be re-discovered by the child in the
            # same absolute start directory: never inject --env-file or
            # SN_ENV_FILE, which would turn the parent file into the child's
            # explicit save target.
            child_env = {
                key: value for key, value in os.environ.items()
                if key.upper() != "SN_ENV_FILE"
            }
            child_env["PYTHONUTF8"] = "1"
            # One-time launch identity: only the child started here writes the
            # matching token into serve-runtime.json, so a different instance
            # racing for the same port can never be mistaken for this launch.
            child_env["SN_LAUNCH_TOKEN"] = launch_token
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
            child = None
            success_payload = None
            failure_code = None
            failure_reason = None
            try:
                with (directory / "server.log").open("ab") as log:
                    child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                             env=child_env, cwd=str(Path.cwd()), start_new_session=os.name != "nt",
                                             creationflags=creationflags)
                try:
                    for _ in range(40):
                        healthy, probe_kind = _probe_health(args.port)
                        if probe_kind in {"malformed", "status"}:
                            if probe_kind == "status":
                                failure_code = "healthStatusInvalid"
                                detail = "健康响应状态异常（HTTP 非 2xx）"
                            else:
                                failure_code = "healthResponseInvalid"
                                detail = "健康响应格式异常"
                            failure_reason = (
                                f"服务启动失败：{detail}，无法确认本次启动的服务实例；"
                                f"请查看 {directory / 'server.log'}。"
                            )
                            break
                        if healthy is not None:
                            if not _valid_health_payload(healthy):
                                failure_code = "healthResponseInvalid"
                                failure_reason = (
                                    "服务启动失败：健康响应格式异常，无法确认本次启动的服务实例；"
                                    f"请查看 {directory / 'server.log'}。"
                                )
                                break
                            runtime = _read_runtime_record(directory)
                            # The random launch token is only visible to this launch's
                            # child tree, so a matching runtime entry proves the writer
                            # is ours even when the venv launcher re-execs a new pid.
                            child_alive = child.poll() is None
                            runtime_ok = (
                                launch_matches(healthy)
                                and _launch_instance_owned(
                                    healthy, runtime, launch_token, args.port, child_alive,
                                )
                            )
                            if runtime_ok:
                                success_payload = {
                                    "status": "ok", "url": url, "pid": runtime["pid"],
                                    "instance_start": runtime["start_ticks"],
                                    "configuration": healthy["configuration"], "agent": bridge.public(),
                                }
                                break
                            failure_code = "launchOwnershipMismatch"
                            failure_reason = (
                                "服务启动失败：健康检查的配置、实例标识或启动令牌与本次启动不一致；"
                                "已拒绝采用该响应并仅清理本次启动的实例，"
                                f"请查看 {directory / 'server.log'}。"
                            )
                            break
                        if child.poll() is not None:
                            failure_code = "childExited"
                            failure_reason = (
                                f"服务启动失败：子进程在就绪前退出（退出码 {child.returncode}），"
                                f"请查看 {directory / 'server.log'}。"
                            )
                            break
                        time.sleep(.1)
                    if success_payload is None and failure_reason is None:
                        failure_code = "startupTimeout"
                        failure_reason = (
                            "服务启动失败：启动超时，健康接口连接未就绪；"
                            f"请查看 {directory / 'server.log'}。"
                        )
                except Exception:
                    failure_code = "launchCheckFailed"
                    failure_reason = (
                        "服务启动失败：启动校验异常；已停止本次启动的实例，"
                        f"请查看 {directory / 'server.log'}。"
                    )
                if success_payload is None:
                    _raise_launch_failure(directory, child, launch_token, failure_code, failure_reason)
                _write_launch_result(success_payload)
                return 0
            except BaseException as exc:
                if getattr(exc, "launch_cleanup_handled", False):
                    raise
                if child is not None:
                    _cleanup_interrupted_launch(directory, child, launch_token, exc)
                raise
        assets = Assets(directory / "assets")
        load_catalog()  # Fail before serving if a published case is incomplete.
        config_guard = threading.Lock()
        store = TaskStore(
            directory / "tasks",
            lambda task, run_dir, execution=None: run_image(task, run_dir, config, assets, execution=execution),
            assets.get, bridge, config_snapshot=config.resolve,
            execution_builder=config.execution_context, config_guard=config_guard)
        instance_id = secrets.token_hex(16)
        server = make_server(
            args.port, store, config, assets, config_guard=config_guard, instance_id=instance_id,
        )
        # Written only after the port is bound and before any request can be
        # answered, so launchers can tie the health response to this process.
        write_json(directory / "serve-runtime.json", {
            "pid": os.getpid(), "port": args.port, "instance_id": instance_id,
            "launch_token": runtime_token,
            "start_ticks": _process_creation_ticks(os.getpid()),
        })
        print(json.dumps({"status": "ok", "url": url, "configuration": config.public(), "agent": bridge.public()}, ensure_ascii=False), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            store.pool.shutdown(wait=True)
        return 0
    except _LaunchOutputError as exc:
        return _report_output_failure(exc)
    except StudioError as exc:
        payload = {"status": "failed", **exc.payload()}
    except (RuntimeError, OSError, ValueError) as exc:
        failure_code = getattr(exc, "launch_error_code", None)
        if isinstance(failure_code, str) and failure_code:
            payload = {"status": "failed", "error": str(exc), "error_code": failure_code}
        else:
            payload = {"status": "failed", "error": "处理失败，请检查输入或本地环境后重试。"}
        failures = getattr(exc, "launch_cleanup_failures", None)
        if failures:
            payload["error"] += "；清理失败：" + "；".join(failures)
    if getattr(args, "background", False):
        payload.setdefault("error_code", "launchFailed")
        try:
            _write_launch_result(payload)
        except _LaunchOutputError as exc:
            return _report_output_failure(exc, payload)
    else:
        print(json.dumps(payload, ensure_ascii=False))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
