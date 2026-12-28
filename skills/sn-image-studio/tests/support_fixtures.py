"""Local-only HTTP image fixture, clean env and CDP browser helpers for Studio tests."""
from __future__ import annotations

import base64
import http.server
import io
import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from PIL import Image

# signal.SIGKILL is absent on Windows; 9 is its POSIX signal number.
_SIGKILL = getattr(signal, "SIGKILL", 9)

TESTS_DIR = Path(__file__).resolve().parent
STUDIO_DIR = TESTS_DIR.parent
SKILLS_DIR = STUDIO_DIR.parent
REPO_ROOT = SKILLS_DIR.parent
BASE_DIR = SKILLS_DIR / "sn-image-base"


def clean_env(**overrides) -> dict:
    env = {
        k: v for k, v in os.environ.items()
        if not k.upper().startswith(("SN_", "SENSENOVA_"))
        and k.lower() not in {"http_proxy", "https_proxy", "all_proxy"}
    }
    env.update(
        NO_PROXY="127.0.0.1,localhost",
        no_proxy="127.0.0.1,localhost",
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        SN_SKILLS_NO_UPDATE_CHECK="1",
    )
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    return env


def fake_key() -> str:
    return "sk-offline-fixture-" + uuid.uuid4().hex


def png_bytes(size=(64, 48), color=(30, 90, 160, 255), fmt="PNG") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA", size, color).save(buffer, format=fmt)
    return buffer.getvalue()


def data_url(raw: bytes, mime="image/png") -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def find_chrome() -> str | None:
    configured = os.environ.get("CHROME_BIN")
    if configured and Path(configured).is_file():
        return configured
    for name in ("chrome", "google-chrome", "chromium", "chromium-browser", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    candidates = []
    if os.name == "nt":
        for root in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")):
            if root:
                candidates.extend([
                    Path(root) / "Google/Chrome/Application/chrome.exe",
                    Path(root) / "Microsoft/Edge/Application/msedge.exe",
                ])
    else:
        candidates.extend([Path("/usr/bin/google-chrome"), Path("/usr/bin/chromium"), Path("/usr/bin/microsoft-edge")])
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def start_server_thread(server):
    # shutdown() waits for the next poll. Keep short-lived loopback fixtures responsive.
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    return thread


class MockImageServer:
    """Loopback OpenAI-compatible image endpoint returning deterministic fixtures."""

    def __init__(self, expected_key=None):
        self.expected_key = expected_key
        self.mode = "ok"
        self.delay = 3.0
        self.result_color = (20, 180, 90, 255)
        self.requests = []
        self._lock = threading.Lock()
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._server.daemon_threads = True
        self.port = self._server.server_port
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self.alt_base_url = f"http://127.0.0.1:{self.port}/alt/v1"
        self._thread = start_server_thread(self._server)

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def reset(self, mode="ok"):
        with self._lock:
            self.mode = mode
            self.requests.clear()

    def matching(self, endpoint):
        with self._lock:
            return [r for r in self.requests if r["endpoint"] == endpoint]

    def _make_handler(self):
        fixture = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                path = self.path.split("?", 1)[0]
                endpoint = None
                if path.endswith("/images/generations"):
                    endpoint = "generations"
                elif path.endswith("/images/edits"):
                    endpoint = "edits"
                if endpoint is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw)
                except ValueError:
                    payload = {}
                auth = self.headers.get("Authorization", "")
                with fixture._lock:
                    mode = fixture.mode
                    expected = fixture.expected_key
                    color = fixture.result_color
                    delay = fixture.delay
                    images_info = []
                    for item in payload.get("images", []) if isinstance(payload, dict) else []:
                        url = item.get("image_url", "") if isinstance(item, dict) else ""
                        if isinstance(url, str) and ";base64," in url:
                            raw_img = base64.b64decode(url.split(";base64,", 1)[1])
                            with Image.open(io.BytesIO(raw_img)) as im:
                                rgba = im.convert("RGBA")
                                images_info.append({"size": list(rgba.size), "pixel": list(rgba.getpixel((0, 0)))})
                        else:
                            images_info.append({"url": url[:60]})
                    # Only fake fixture keys ever appear in "auth"; tests may
                    # assert exact header matches but never print them.
                    fixture.requests.append({
                        "endpoint": endpoint,
                        "path": path,
                        "prompt": payload.get("prompt"),
                        "size": payload.get("size"),
                        "watermark": payload.get("watermark"),
                        "prompt_extend": payload.get("prompt_extend"),
                        "self_correction": payload.get("self_correction"),
                        "response_format": payload.get("response_format"),
                        "n": payload.get("n"),
                        "images_count": len(payload.get("images", []) or []),
                        "images_info": images_info,
                        "has_bearer": auth.startswith("Bearer "),
                        "auth": auth,
                        "auth_matches_expected": bool(expected) and auth == f"Bearer {expected}",
                    })
                if mode == "drop":
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    self.connection.close()
                    return
                if mode == "slow":
                    time.sleep(delay)
                status = 200
                if mode == "err401":
                    status, body = 401, {"error": {"message": f"bad credential for {auth}", "type": "auth"}}
                elif mode == "err429":
                    status, body = 429, {"error": {"message": "rate limit exceeded"}}
                elif mode == "err503":
                    status, body = 503, {"error": {"message": "service overloaded"}}
                elif mode == "bad_png":
                    body = {"data": [{"b64_json": base64.b64encode(b"definitely-not-a-png").decode("ascii")}]}
                else:
                    body = {"data": [{"b64_json": base64.b64encode(png_bytes((96, 64), color)).decode("ascii")}]}
                data = json.dumps(body).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    self.close_connection = True

        return Handler


def http_json(url, method="GET", body=None, timeout=10, extra_headers=None):
    import urllib.error
    import urllib.request

    data = None
    headers = {"X-Image-Studio": "1", **(extra_headers or {})}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"error": raw}


CHROMIUM_RESTRICTED_PORTS = frozenset({
    1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69, 77, 79,
    87, 95, 101, 102, 103, 104, 109, 110, 111, 113, 115, 117, 119, 123, 135, 137,
    139, 143, 161, 179, 389, 427, 465, 512, 513, 514, 515, 526, 530, 531, 532,
    540, 548, 554, 556, 563, 587, 601, 636, 989, 990, 993, 995, 1719, 1720, 1723,
    2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669,
    6697, 10080,
})
_FREE_PORT_ATTEMPTS = 32


def free_port(*, browser_safe=False) -> int:
    import socket as sock

    attempts = _FREE_PORT_ATTEMPTS if browser_safe else 1
    for _ in range(attempts):
        with sock.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if not browser_safe or port not in CHROMIUM_RESTRICTED_PORTS:
            return port
    raise RuntimeError("无法为浏览器测试分配未被 Chrome 禁止的本地端口")


def spawn_owned_process(cmd, *, env=None, cwd=None, stdout=None, stderr=None, **kwargs) -> subprocess.Popen:
    """Start a child this test process owns; POSIX children get their own session.

    With start_new_session=True the child's process group id equals its own pid,
    which later allows a group kill that can never reach the test runner's group.
    """
    if os.name != "nt":
        kwargs.setdefault("start_new_session", True)
    return subprocess.Popen(cmd, env=env, cwd=cwd, stdout=stdout, stderr=stderr, **kwargs)


class ProcessOs:
    """The only real-OS channel for process queries, signals and tree kills.

    Simulations inject a recording controller; any code path bypassing it
    would touch the real operating system on a fabricated PID and must make
    the test fail immediately (asserted in test_process_ownership).
    """

    def __init__(self, windows=None):
        self._windows = windows

    def is_windows(self):
        return os.name == "nt" if self._windows is None else bool(self._windows)

    def group_signal(self, pid, sig):
        """Signal pid's group only when it is the child's own distinct group."""
        if os.name == "nt":
            return False
        try:
            group = os.getpgid(pid)
        except (ProcessLookupError, PermissionError, OSError):
            return False
        if group != pid or group == os.getpgrp():
            return False
        try:
            os.killpg(group, sig)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False

    def tree_kill(self, pid):
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def process_start_identity(self, pid):
        """(alive, identity): creation ticks, or (False, None) when gone."""
        if self.is_windows():
            ticks = _windows_creation_ticks(pid)
            return (ticks is not None, ticks)
        return _posix_process_identity(pid)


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


REAL_PROCESS_OS = ProcessOs()


class ProcessTreeUnconfirmedError(RuntimeError):
    """A directly reclaimed process exited, but its full tree was not verified."""


def _wait_for_exit(proc, timeout: float) -> bool:
    if proc.poll() is not None:
        return True
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return proc.poll() is not None
    return True


def terminate_process_tree(proc, grace: float = 8.0, *, proc_os=None) -> None:
    """Tear down a child started by this test process; scoped and verifiable.

    Prefers a graceful signal with a bounded wait, then escalates. On Windows
    tree-kill results are checked: a successful owned-handle reclaim is not
    enough to certify descendants, so an unconfirmed tree reports an explicit
    error. The owned Popen handle remains a final fallback after a bounded
    wait. If the child is still alive the call raises instead of silently
    returning, and a failed StudioServerProcess.close() keeps the handle/log
    open so it can be retried safely. Every operating-system interaction goes
    through the injected controller, never straight at the OS.
    """
    ctl = proc_os or REAL_PROCESS_OS
    if proc.poll() is not None:
        if getattr(proc, "_tree_cleanup_confirmed", False):
            return
        raise ProcessTreeUnconfirmedError(
            f"process tree cleanup unconfirmed: pid {proc.pid} already exited before cleanup; "
            "descendants were not verified; refusing to signal a stale pid; call cleanup again to retry"
        )
    tree_confirmed = not ctl.is_windows()

    def confirm_tree():
        if not tree_confirmed:
            raise ProcessTreeUnconfirmedError(
                f"process tree cleanup unconfirmed: pid {proc.pid} exited directly after tree "
                "termination failed; descendants were not verified; call cleanup again to retry"
            )
        proc._tree_cleanup_confirmed = True

    if ctl.is_windows():
        try:
            if ctl.tree_kill(proc.pid):
                tree_confirmed = True
        except (OSError, subprocess.SubprocessError):
            pass
    elif not ctl.group_signal(proc.pid, signal.SIGTERM):
        try:
            proc.send_signal(signal.SIGTERM)
        except (ProcessLookupError, OSError):
            if proc.poll() is not None:
                confirm_tree()
                return
    if _wait_for_exit(proc, grace):
        confirm_tree()
        return
    if ctl.is_windows():
        try:
            if ctl.tree_kill(proc.pid):
                tree_confirmed = True
        except (OSError, subprocess.SubprocessError):
            pass
    elif not ctl.group_signal(proc.pid, _SIGKILL):
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass
    if _wait_for_exit(proc, 10):
        confirm_tree()
        return
    if proc.poll() is None:
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass
    if _wait_for_exit(proc, 5):
        confirm_tree()
        return
    raise RuntimeError(
        f"process tree cleanup incomplete: pid {proc.pid} did not exit after tree termination "
        "and owned-handle kill; call cleanup again to retry"
    )


def _verified_identity(ctl, pid, identity):
    """Query (alive, identity) and classify it against the launch identity."""
    alive, current = ctl.process_start_identity(pid)
    if not alive:
        return "dead", None
    if current is None:
        return "unverifiable", f"refused: pid {pid} identity cannot be verified"
    if identity is None:
        return "missing", f"refused: pid {pid} has no recorded launch identity"
    if current != identity:
        return "changed", f"refused: pid {pid} identity changed (possible PID reuse)"
    return "same", None


def terminate_cross_launcher_process(pid, *, identity=None, proc_os=None, grace=8.0) -> str:
    """Stop a PID reported by another launcher, verifying identity throughout.

    Returns 'terminated', 'already-exited' or 'refused: <reason>'. The PID is
    checked before the first signal, on every wait poll and immediately before
    escalation. A changed, missing or unverifiable identity stops cleanup at
    once: no second signal is sent and it is never reported as terminated.
    """
    ctl = proc_os or REAL_PROCESS_OS

    state, reason = _verified_identity(ctl, pid, identity)
    if state == "dead":
        return "already-exited"
    if state != "same":
        return reason
    if ctl.is_windows():
        ctl.tree_kill(pid)
    elif not ctl.group_signal(pid, signal.SIGTERM):
        return f"refused: pid {pid} is not in its own process group"
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        time.sleep(0.1)
        state, reason = _verified_identity(ctl, pid, identity)
        if state == "dead":
            return "terminated"
        if state != "same":
            return reason
    state, reason = _verified_identity(ctl, pid, identity)
    if state == "dead":
        return "terminated"
    if state != "same":
        return reason
    if ctl.is_windows():
        ctl.tree_kill(pid)
    elif not ctl.group_signal(pid, _SIGKILL):
        return f"refused: pid {pid} could not be escalated"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        state, reason = _verified_identity(ctl, pid, identity)
        if state == "dead":
            return "terminated"
        if state != "same":
            return reason
        time.sleep(0.1)
    return f"refused: pid {pid} did not exit"


class ServiceHandle:
    """Single idempotent cleanup owner for one launched background instance.

    Manual stops and registered cleanups both call close(); termination only
    happens after the launch-time identity is re-verified against the OS.
    """

    def __init__(self, pid, *, identity=None, proc_os=None, grace=8.0):
        self.pid = pid
        self.identity = identity
        self._proc_os = proc_os
        self._grace = grace
        self.result = None
        self._closed = False

    def close(self):
        if self._closed:
            return self.result
        self._closed = True
        self.result = terminate_cross_launcher_process(
            self.pid, identity=self.identity, proc_os=self._proc_os, grace=self._grace,
        )
        return self.result


class StudioServerProcess:
    def __init__(self, data_dir, env_file, env, language="zh-CN", extra_args=(), proc_os=None, cwd=None,
                 browser_safe=True):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.port = free_port(browser_safe=browser_safe)
        self.url = f"http://127.0.0.1:{self.port}/"
        self.log_path = self.data_dir / "server.log"
        cmd = [
            env.get("STUDIO_PYTHON", ""), "-B", "-X", "utf8",
            str(STUDIO_DIR / "scripts" / "studio.py"), "serve",
            "--port", str(self.port), "--data-dir", str(self.data_dir),
            "--language", language,
            *[str(a) for a in extra_args],
        ]
        if env_file is not None:
            cmd.extend(["--env-file", str(env_file)])
        self._launch_cwd = str(data_dir if cwd is None else cwd)
        if not cmd[0]:
            import sys

            cmd[0] = sys.executable
        self._closed = False
        self._tree_unconfirmed = False
        self._proc_os = proc_os
        self._launch_token = uuid.uuid4().hex
        child_env = dict(env)
        child_env["SN_LAUNCH_TOKEN"] = self._launch_token
        self._log = open(self.log_path, "wb")
        try:
            self.proc = spawn_owned_process(
                cmd, env=child_env, cwd=self._launch_cwd, stdout=self._log, stderr=self._log,
            )
        except BaseException:
            self._log.close()
            raise
        failure = None
        failure_exc = None
        try:
            failure = self._wait_for_health()
        except BaseException as exc:
            failure_exc = exc
            failure = f"health check failed: {type(exc).__name__}: {exc}"
        if failure is not None:
            cleanup_failure = self._cleanup_init_failure()
            if failure_exc is not None and not isinstance(failure_exc, Exception):
                add_note = getattr(failure_exc, "add_note", None)
                if cleanup_failure is not None and callable(add_note):
                    add_note(f"cleanup failed: {cleanup_failure}")
                raise failure_exc
            if failure_exc is not None:
                if cleanup_failure is None:
                    raise failure_exc
                raise AssertionError(
                    f"{failure}; cleanup failed: {cleanup_failure}"
                ) from failure_exc
            if cleanup_failure is not None:
                raise AssertionError(f"{failure}; cleanup failed: {cleanup_failure}")
            raise AssertionError(failure)

    def _cleanup_failure_summary(self, exc):
        kind = type(exc).__name__
        pid = getattr(getattr(self, "proc", None), "pid", None)
        valid_pid = isinstance(pid, int) and not isinstance(pid, bool)
        if isinstance(exc, ProcessTreeUnconfirmedError):
            if valid_pid:
                return f"{kind} (pid {pid}; process tree cleanup unconfirmed)"
            return f"{kind} (process tree cleanup unconfirmed)"
        if valid_pid:
            return f"{kind} (pid {pid})"
        return kind

    def _cleanup_init_failure(self):
        cleanup_failure = None
        try:
            self.close()
        except BaseException as exc:
            cleanup_failure = self._cleanup_failure_summary(exc)
        finally:
            if not self._log.closed:
                self._log.close()
        return cleanup_failure

    def _health_identity_matches(self, payload):
        if not isinstance(payload, dict) or payload.get("service") != "sn-image-studio":
            return False
        if not isinstance(payload.get("configuration"), dict) or not isinstance(payload.get("agent"), dict):
            return False
        instance_id = payload.get("instance_id")
        data_dir = payload.get("data_dir")
        if not isinstance(instance_id, str) or not instance_id:
            return False
        if not isinstance(data_dir, str) or not data_dir:
            return False
        try:
            if Path(data_dir).resolve() != self.data_dir.resolve():
                return False
            runtime = json.loads(
                (self.data_dir / "serve-runtime.json").read_text(encoding="utf-8"),
            )
        except (OSError, ValueError):
            return False
        return (
            isinstance(runtime, dict)
            and runtime.get("instance_id") == instance_id
            and runtime.get("port") == self.port
            and runtime.get("launch_token") == self._launch_token
        )

    def _wait_for_health(self):
        """Poll until healthy; transient connection errors retry until deadline.

        Child exit, protocol/identity mismatch and timeout are permanent: every
        path returns a failure reason, and the caller runs the single unified
        cleanup (terminate, then close the log) before raising.
        """
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                return f"Studio exited early with code {self.proc.returncode}; see {self.log_path}"
            try:
                status, payload = http_json(self.url + "api/health", timeout=1)
            except OSError:
                time.sleep(0.15)
                continue
            if status == 200 and isinstance(payload, dict) and payload.get("service") == "sn-image-studio":
                if not self._health_identity_matches(payload):
                    return (
                        "health identity mismatch: response instance, data_dir or runtime "
                        f"record does not belong to this launch; see {self.log_path}"
                    )
                self.health = payload
                return None
            shape = "dict" if isinstance(payload, dict) else type(payload).__name__
            return f"health protocol mismatch (status={status}, payload={shape}); see {self.log_path}"
        return "Studio server did not become healthy in time"

    def log_text(self) -> str:
        return self.log_path.read_text(encoding="utf-8", errors="replace") if self.log_path.exists() else ""

    def close(self):
        if self._closed:
            return
        if self._tree_unconfirmed and getattr(self, "proc", None) is not None and self.proc.poll() is not None:
            raise ProcessTreeUnconfirmedError(
                f"process tree cleanup unconfirmed: pid {self.proc.pid} already exited; "
                "descendants were not verified; cleanup cannot be marked complete"
            )
        if getattr(self, "proc", None) is not None:
            try:
                terminate_process_tree(self.proc, grace=10, proc_os=self._proc_os)
            except ProcessTreeUnconfirmedError:
                self._tree_unconfirmed = True
                raise
            self._tree_unconfirmed = False
        if not self._log.closed:
            self._log.close()
        self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False


class ThreadExceptionGuard:
    """Record unhandled worker-thread and threaded-server errors for one fixture.

    Installed only around the fixture that owns the threads, restored on
    teardown, and checked on the main test thread so an exception can never be
    silently lost in stderr. It does not swallow exceptions in other tests.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.errors = []
        self._previous = None
        self._installed = False

    def record(self, exc, *, thread_name="unknown", source="thread"):
        with self._lock:
            self.errors.append((source, thread_name, type(exc).__name__, str(exc)[:200]))

    def _hook(self, args):
        self.record(args.exc_value, thread_name=getattr(args.thread, "name", "unknown"))

    def install(self):
        if self._installed:
            return
        self._previous = threading.excepthook
        threading.excepthook = self._hook
        self._installed = True

    def guard_server(self, server):
        """Route ThreadingHTTPServer request-thread errors into this guard."""
        original = server.handle_error

        def handle_error(request, client_address):
            exc = sys.exc_info()[1]
            if exc is None:
                exc = RuntimeError("request handler failed without an exception")
            self.record(exc, thread_name="request-handler", source="server")
            original(request, client_address)

        server.handle_error = handle_error
        return original

    def restore(self):
        if not self._installed:
            return
        threading.excepthook = self._previous
        self._installed = False

    def check(self):
        with self._lock:
            errors = list(self.errors)
        if errors:
            summary = "; ".join(
                f"[{source}] {name} {kind}: {message}" for source, name, kind, message in errors
            )
            raise AssertionError(f"unhandled worker thread exception(s): {summary}")


class Browser:
    def __init__(self, proc_os=None):
        chrome = find_chrome()
        if not chrome:
            raise RuntimeError("Chrome or Edge executable not found")
        self.proc = spawn_owned_process(
            ["node", str(TESTS_DIR / "cdp_driver.mjs"), chrome],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
        self._proc_os = proc_os
        self._cleanup_confirmed = False
        self._queue = queue.Queue()
        self._pending = {}
        self._seq = 0
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    def _reader(self):
        for line in self.proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            self._queue.put(msg)

    def call(self, payload, timeout=45):
        self._seq += 1
        req_id = self._seq
        self.proc.stdin.write(json.dumps({"id": req_id, **payload}, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if req_id in self._pending:
                return self._pending.pop(req_id)
            try:
                msg = self._queue.get(timeout=max(0.05, deadline - time.monotonic()))
            except queue.Empty:
                break
            self._pending[msg["id"]] = msg
        raise AssertionError(f"Browser command timed out: {payload.get('cmd')}")

    def navigate(self, url):
        result = self.call({"cmd": "navigate", "url": url})
        assert result.get("ok"), result
        return result

    def eval(self, expr):
        result = self.call({"cmd": "eval", "expr": expr})
        if not result.get("ok"):
            raise AssertionError(f"JS evaluation failed: {result.get('error') or result.get('exception')}\nExpr: {expr[:200]}")
        return result.get("value")

    def set_files(self, selector, files):
        result = self.call({"cmd": "setFiles", "selector": selector, "files": [str(Path(f).resolve()) for f in files]})
        assert result.get("ok"), result

    def screenshot(self, path):
        self.call({"cmd": "screenshot", "path": str(Path(path).resolve())})

    def exceptions(self):
        return self.call({"cmd": "exceptions"}).get("exceptions", [])

    def wait_for(self, expr, timeout=40, interval=0.25):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                last = self.eval(expr)
                if last:
                    return last
            except AssertionError as exc:
                last = str(exc)
            time.sleep(interval)
        raise AssertionError(f"Condition not met within {timeout}s: {expr}\nLast value: {last}")

    def _close_streams(self):
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except OSError:
                pass

    def close(self):
        if getattr(self, "_cleanup_confirmed", False):
            return
        proc = self.proc

        def fail(reason):
            self._close_streams()
            raise ProcessTreeUnconfirmedError(f"browser cleanup unconfirmed: {reason}")

        if proc.poll() is not None:
            fail(f"driver pid {proc.pid} already exited with code {proc.returncode}; browser child was not verified")
        call_error = None
        reply = None
        try:
            reply = self.call({"cmd": "close"}, timeout=15)
        except Exception as exc:
            call_error = f"{type(exc).__name__}: {exc}"
        browser_confirmed = (
            isinstance(reply, dict) and reply.get("ok") is True and reply.get("browser_exited") is True
        )
        if call_error is not None or not browser_confirmed:
            reason = call_error or (
                reply.get("error") if isinstance(reply, dict) else None
            ) or "close reply did not confirm browser exit"
            if proc.poll() is None:
                try:
                    terminate_process_tree(proc, grace=5, proc_os=self._proc_os)
                except Exception as exc:
                    reason += f"; fallback owned tree cleanup failed: {type(exc).__name__}: {exc}"
                else:
                    reason += "; fallback owned tree cleanup terminated"
            else:
                reason += f"; driver exited with code {proc.returncode}"
            fail(reason)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                terminate_process_tree(proc, grace=5, proc_os=self._proc_os)
            except Exception as exc:
                fail(f"driver did not exit after verified browser close: {type(exc).__name__}: {exc}")
            fail(f"driver pid {proc.pid} did not exit after verified browser close")
        if proc.returncode != 0:
            fail(f"driver exited with code {proc.returncode} after browser close")
        self._cleanup_confirmed = True
        self._close_streams()
