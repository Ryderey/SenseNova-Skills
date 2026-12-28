"""Heavy Layers cache/pipeline/editor integration tests.

Default discovery only runs non-destructive verification against an already
prepared runtime cache (skipped when none exists). Install, corruption,
concurrency and network-failure tests are fully isolated behind
SN_RUN_LAYER_INTEGRATION=1: they always build their own cache under a
TemporaryDirectory and never touch the user's cache. First-time isolated
installs may download packages. Offline by design: no external model API is
ever called; host routes use local fixtures.
"""
from __future__ import annotations

import hashlib
import http.client
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
import zipfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

TESTS_DIR = Path(__file__).resolve().parent
LAYERS_DIR = TESTS_DIR.parent
HOST_PATH = LAYERS_DIR / "scripts" / "host.py"
RUNTIME_DIR = LAYERS_DIR / "scripts" / "runtime"


def base_env(**overrides):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("SN_", "SENSENOVA_"))}
    env.pop("PYTHONUTF8", None)  # prove host.py forces UTF-8 for child Python processes
    env.pop("LAYER_SKILL_CACHE", None)  # never let an inherited cache path leak into subprocesses
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    for k, v in overrides.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = str(v)
    return env


def spawn_owned_process(cmd, **kwargs) -> subprocess.Popen:
    """Start a child this test process owns; POSIX children get their own session."""
    if os.name != "nt":
        kwargs.setdefault("start_new_session", True)
    return subprocess.Popen(cmd, **kwargs)


def _test_wait_exit(proc, timeout: float) -> bool:
    if proc.poll() is not None:
        return True
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return proc.poll() is not None
    return True


def _taskkill_tree(proc) -> bool:
    try:
        result = subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            capture_output=True, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def terminate_test_process(proc, grace: float = 8.0, *, windows=None) -> None:
    """Idempotent teardown with explicit tree-confirmation semantics.

    On Windows taskkill return codes are checked; a failed tree kill whose root
    exits through the owned handle is reported as unconfirmed rather than
    success. A process already gone before cleanup is never signalled again and
    raises unless this exact owned handle was previously confirmed cleaned.
    POSIX group signalling is only used for the child's own distinct session.
    """
    if proc.poll() is not None:
        if getattr(proc, "_tree_cleanup_confirmed", False):
            return
        raise RuntimeError(
            f"test process tree cleanup unconfirmed: pid {proc.pid} already exited before cleanup; "
            "descendants were not verified; refusing to signal a stale pid"
        )
    is_windows = os.name == "nt" if windows is None else bool(windows)
    tree_confirmed = False

    def finish_if_exited():
        if not tree_confirmed:
            raise RuntimeError(
                f"test process tree cleanup unconfirmed: pid {proc.pid} exited directly after tree "
                "termination failed or was unavailable; descendants were not verified"
            )
        proc._tree_cleanup_confirmed = True

    if is_windows:
        tree_confirmed = _taskkill_tree(proc)
    else:
        import signal

        try:
            group = os.getpgid(proc.pid)
        except (ProcessLookupError, PermissionError, OSError):
            group = None
        try:
            if group == proc.pid and group != os.getpgrp():
                os.killpg(group, signal.SIGTERM)
                tree_confirmed = True
            else:
                proc.send_signal(signal.SIGTERM)
        except ProcessLookupError:
            if proc.poll() is not None:
                finish_if_exited()
                return
        except OSError:
            pass
    if _test_wait_exit(proc, grace):
        finish_if_exited()
        return
    if is_windows:
        if _taskkill_tree(proc):
            tree_confirmed = True
    else:
        import signal

        try:
            group = os.getpgid(proc.pid)
        except (ProcessLookupError, PermissionError, OSError):
            group = None
        try:
            if group == proc.pid and group != os.getpgrp():
                os.killpg(group, signal.SIGKILL)
                tree_confirmed = True
            else:
                proc.kill()
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if _test_wait_exit(proc, 10):
        finish_if_exited()
        return
    if proc.poll() is None:
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass
    if _test_wait_exit(proc, 5):
        finish_if_exited()
        return
    raise RuntimeError(f"test process cleanup incomplete: pid {proc.pid} did not exit; retry cleanup")


def run_host(args, cache, extra_env=None, cwd=None, timeout=900, raw=False):
    env = base_env(LAYER_SKILL_CACHE=str(cache), **(extra_env or {}))
    if raw:
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(HOST_PATH), *[str(a) for a in args]],
            env=env, cwd=str(cwd or tempfile.gettempdir()),
            capture_output=True, timeout=timeout, check=False,
        )
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(HOST_PATH), *[str(a) for a in args]],
        env=env, cwd=str(cwd or tempfile.gettempdir()),
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False,
    )
    return result


def find_chrome():
    for name in ("chrome", "google-chrome", "chromium", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    for env_name in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
        root = os.environ.get(env_name)
        if root:
            for rel in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"):
                candidate = Path(root) / rel
                if candidate.is_file():
                    return str(candidate)
    return None


def build_source_and_plan(sandbox: Path):
    W, H = 400, 240
    img = Image.new("RGBA", (W, H), (237, 236, 230, 255))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([20, 50, 180, 130], radius=8, fill=(36, 102, 136, 255))
    draw.text((28, 70), "Hello", fill=(255, 255, 255, 255))
    draw.ellipse([220, 55, 285, 125], fill=(40, 160, 80, 255))
    draw.rectangle([300, 40, 370, 120], fill=(200, 60, 40, 255))
    source = sandbox / "原图 source.png"
    img.convert("RGB").save(source)

    plan = {
        "schema_version": "layer-plan-v15",
        "coordinate_system": "original_pixels_xyxy",
        "boxes": [
            {
                "id": "b001", "kind": "background", "label": "米白底色 ground", "z_index": 0,
                "bbox": [0, 0, W, H],
                "recognition": {"includes": ["米白底色"]},
                "reconstruction": {"method": "background_script", "evidence": "四角颜色一致",
                                   "parameters": {"type": "solid", "color": "#EDECE6"}},
            },
            {
                "id": "b002", "kind": "object", "label": "蓝色圆角卡片", "z_index": 1,
                "bbox": [20, 50, 180, 130],
                "recognition": {"visibility": "clear"},
                "reconstruction": {"method": "geometry_svg", "evidence": "圆角矩形与纯色填充",
                                   "parameters": {"primitives": [
                                       {"type": "rect", "x": 20, "y": 50, "width": 160, "height": 80,
                                        "rx": 8, "fill": "#246688", "stroke": "none"}
                                   ]}},
            },
            {
                "id": "b003", "kind": "text", "label": "标题文字 Hello", "z_index": 2,
                "bbox": [28, 66, 172, 114],
                "recognition": {"visibility": "clear", "text": {"transcription_kind": "observed"}},
                "reconstruction": {"method": "text_svg", "evidence": "清晰可读的英文标题",
                                   "parameters": {"lines": [
                                       {"text": "Hello", "bbox": [28, 66, 172, 114], "baseline_y": 100,
                                        "font_family": "Arial", "font_size_px": 32, "font_weight": 700,
                                        "color": "#FFFFFF",
                                        "visual_font_candidates": [{"font_family": "Arial", "font_weight": 700}]}
                                   ]}},
            },
            {
                "id": "b004", "kind": "object", "label": "绿色圆形徽章", "z_index": 3,
                "bbox": [218, 53, 287, 127],
                "recognition": {"visibility": "clear", "includes": ["绿色圆形徽章"]},
                "reconstruction": {"method": "direct_extract", "evidence": "外轮廓清晰硬边",
                                   "parameters": {"operation": "contour_clip",
                                                  "contour": {"type": "ellipse", "bbox": [220, 55, 285, 125]}}},
            },
            {
                "id": "b005", "kind": "object", "label": "橙色菱形图标", "z_index": 4,
                "bbox": [330, 150, 386, 206],
                "recognition": {"visibility": "clear"},
                "reconstruction": {"method": "vector_svg", "evidence": "简单菱形轮廓"},
            },
            {
                "id": "b006", "kind": "object", "label": "纹理方块徽标", "z_index": 5,
                "bbox": [300, 40, 370, 120],
                "recognition": {"visibility": "clear", "includes": ["纹理方块徽标"]},
                "reconstruction": {"method": "generate", "evidence": "材质纹理需重绘"},
            },
        ],
    }
    plan_file = sandbox / "计划 plan.json"
    raw_text = json.dumps(plan, ensure_ascii=False, indent=2)
    plan_file.write_text(raw_text, encoding="utf-8")
    return source, plan_file, raw_text, (W, H)


def _snapshot_paths(paths) -> dict[Path, tuple[bytes | None, int]]:
    snapshot = {}
    for path in paths:
        try:
            snapshot[path] = (path.read_bytes(), path.stat().st_mtime_ns)
        except OSError:
            snapshot[path] = (None, -1)
    return snapshot


def _ready_marker_paths(cache: Path) -> list[Path]:
    return sorted(cache.glob("v2-*/ready"))


def _stat_is_reparse(st) -> bool:
    if os.name == "nt":
        return bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    return stat.S_ISLNK(st.st_mode)


def _path_has_reparse_below(root: Path, target: Path) -> bool:
    """True when the owned root itself or a component below it is a link.

    System-level symlink ancestors (for example /var -> /private/var on macOS
    temp paths) are outside the owned root and must not make every cache path
    look like a reparse point.
    """
    root = Path(root)
    target = Path(target)
    try:
        root_stat = os.lstat(root)
    except OSError:
        root_stat = None
    if root_stat is not None and _stat_is_reparse(root_stat):
        return True
    try:
        relative = target.relative_to(root)
        base = root
    except ValueError:
        base = root.resolve()
        try:
            relative = target.resolve().relative_to(base)
        except ValueError:
            return True
    current = base
    for part in relative.parts:
        current = current / part
        try:
            st = os.lstat(current)
        except OSError:
            continue
        if _stat_is_reparse(st):
            return True
    return False


def _make_dir_link(link: Path, target: Path) -> None:
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, check=True,
        )
    else:
        os.symlink(target, link, target_is_directory=True)


def _remove_dir_link(link: Path) -> None:
    if not os.path.lexists(link):
        return
    try:
        if os.name == "nt":
            os.rmdir(link)
        else:
            link.unlink()
    except OSError:
        pass


class LayerCacheLifecycleIntegrationTests(unittest.TestCase):
    """Isolated install/corruption/concurrency tests (SN_RUN_LAYER_INTEGRATION=1).

    Every test builds its own runtime cache under a TemporaryDirectory created
    for this class; the user's real cache is only observed (its ready markers
    are snapshotted and verified untouched). With the switch set, missing
    prerequisites are reported as a failure, never as a silent skip.
    """

    _cache_root_canonical = None
    _cache_root_identity = None
    _expected_version_cache_name = None

    @classmethod
    def setUpClass(cls):
        if os.environ.get("SN_RUN_LAYER_INTEGRATION") != "1":
            raise unittest.SkipTest(
                "set SN_RUN_LAYER_INTEGRATION=1 to run isolated cache lifecycle tests "
                "(first-time install may download packages)"
            )
        cls.class_temp = tempfile.TemporaryDirectory(prefix="layers-lifecycle-")
        try:
            cls.cache_root = Path(cls.class_temp.name) / "独立渲染缓存"
            cls.cache_root.mkdir(parents=True, exist_ok=True)
            cls._expected_version_cache_name = None
            cls._pin_cache_root()
            cls._install_root = cls.cache_root / "安装验证"
            cls._install_root.mkdir(parents=True, exist_ok=True)
            cls.sim_cache = cls._build_simulated_user_cache()
            cls.sim_snapshot = _snapshot_paths(sorted(p for p in cls.sim_cache.rglob("*") if p.is_file()))
            user_cache = Path(os.environ.get("LAYER_SKILL_CACHE") or (Path.home() / ".cache" / "sn-image-to-layers"))
            cls.user_ready_before = _snapshot_paths(_ready_marker_paths(user_cache)) if user_cache.is_dir() else {}
            payload = cls._doctor_payload(cls._install_root)
            missing = [
                check["check"]
                for check in payload.get("checks", [])
                if not check["ok"] and check["check"] in ("python", "node", "npm", "uv", "cache")
            ]
            if missing or not payload.get("install_tools_ready"):
                raise AssertionError(
                    f"SN_RUN_LAYER_INTEGRATION=1 requested but prerequisites are missing: {missing or 'install tools'}"
                )
        except BaseException:
            cls.class_temp.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        changed = [
            str(p) for p in cls.user_ready_before
            if _snapshot_paths([p]).get(p) != cls.user_ready_before[p]
        ]
        cls._assert_sim_unchanged("class teardown")
        cls._rmtree_temp()
        if changed:
            raise AssertionError(f"user cache ready markers were modified by lifecycle tests: {changed}")

    @classmethod
    def _rmtree_temp(cls):
        target = Path(cls.class_temp.name)
        for attempt in range(4):
            try:
                shutil.rmtree(target)
                return
            except OSError:
                if attempt == 3:
                    shutil.rmtree(target, ignore_errors=True)
                    return
                time.sleep(0.5)

    @classmethod
    def _pin_cache_root(cls):
        """Pin the created cache root's canonical location and filesystem identity."""
        root = Path(cls.cache_root)
        try:
            lst = os.lstat(root)
        except OSError as exc:
            raise AssertionError(f"cache root was not created: {root}") from exc
        if _stat_is_reparse(lst):
            raise AssertionError(f"cache root itself must not be a link: {root}")
        st = os.stat(root)
        cls._cache_root_canonical = root.resolve()
        cls._cache_root_identity = (st.st_dev, st.st_ino)

    @classmethod
    def _expected_cache_version(cls) -> str:
        if cls._expected_version_cache_name is None:
            spec = importlib.util.spec_from_file_location("_layers_host_contract", HOST_PATH)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            node = module.resolve_node()
            if not node:
                raise AssertionError("node is required to compute the expected layer cache version")
            abi = module.probe_node(node)[2]
            base, _python = module.cache_paths(Path("placeholder"), abi)
            name = Path(base).name
            if not re.fullmatch(r"v2-[0-9a-f]{24}", name):
                raise AssertionError(f"unexpected generated cache version directory: {name}")
            cls._expected_version_cache_name = name
        return cls._expected_version_cache_name

    @classmethod
    def _assert_not_simulated_cache(cls, cache: Path, *, stage: str):
        sim = Path(cls.sim_cache).resolve()
        target = Path(cache).resolve()
        if target == sim or target.is_relative_to(sim):
            raise AssertionError(
                f"[{stage}] simulated user cache is read-only and must not be used for mutating host calls: {cache}"
            )

    @classmethod
    def _assert_sim_unchanged(cls, stage):
        current = _snapshot_paths(sorted(p for p in cls.sim_cache.rglob("*") if p.is_file()))
        diffs = [str(p) for p, old in cls.sim_snapshot.items() if current.get(p) != old]
        if diffs:
            raise AssertionError(f"simulated user cache was modified at {stage}: {diffs[:5]}")

    _expected_base_python = None

    @classmethod
    def _expected_venv_interpreter(cls) -> Path:
        if cls._expected_base_python is None:
            cls._expected_base_python = Path(sys.executable).resolve()
        return cls._expected_base_python

    @classmethod
    def _verify_venv_ownership(cls, base: Path, *, stage: str):
        """Verify interpreter provenance BEFORE anything could execute it.

        Only this class's freshly built root is trusted. The version dir,
        venv and interpreter must be real entries without symlink/junction
        components; the Windows interpreter must be a single-link regular
        file; a POSIX interpreter link may only target the base interpreter
        recorded for this run. Returns (interpreter path, identity) so a
        caller can detect a swap during a query window.
        """
        cls._assert_within_class_cache(base)
        base_resolved = base.resolve()
        venv_dir = base / "venv"
        if _path_has_reparse_below(cls.cache_root, venv_dir):
            raise AssertionError(f"[{stage}] venv dir is a reparse point: {venv_dir}")
        if not venv_dir.is_dir():
            raise AssertionError(f"[{stage}] venv dir is missing: {venv_dir}")
        rel_py = "Scripts/python.exe" if os.name == "nt" else "bin/python"
        venv_py = venv_dir / rel_py
        try:
            lst = os.lstat(venv_py)
        except OSError as exc:
            raise AssertionError(f"[{stage}] venv interpreter missing: {venv_py}") from exc
        if _stat_is_reparse(lst):
            if os.name == "nt":
                raise AssertionError(f"[{stage}] Windows venv interpreter must not be a reparse point: {venv_py}")
            target = Path(os.path.realpath(venv_py))
            if target != cls._expected_venv_interpreter():
                raise AssertionError(
                    f"[{stage}] venv interpreter link points outside the recorded base interpreter: {venv_py} -> {target}"
                )
            identity = ("link", str(target), lst.st_dev, lst.st_ino)
        else:
            if lst.st_nlink > 1:
                raise AssertionError(
                    f"[{stage}] venv interpreter is hardlinked to another name: {venv_py} (nlink={lst.st_nlink})"
                )
            resolved = venv_py.resolve()
            if not resolved.is_relative_to(base_resolved):
                raise AssertionError(f"[{stage}] interpreter resolves outside its version dir: {venv_py} -> {resolved}")
            st = os.stat(venv_py)
            identity = ("file", str(resolved), st.st_dev, st.st_ino)
        return venv_py, identity

    @classmethod
    def _verify_cache_ownership_before_host(cls, cache: Path, *, stage: str):
        """Verify cache root and every existing venv before any host call."""
        cache = Path(cache)
        cls._assert_within_class_cache(cache)
        if cache.exists():
            if not cache.is_dir():
                raise AssertionError(f"[{stage}] cache path is not a directory: {cache}")
            for base in sorted(cache.glob("v2-*")):
                cls._assert_within_class_cache(base)
                if os.path.lexists(base / "venv"):
                    cls._verify_venv_ownership(base, stage=stage)

    @classmethod
    def _verify_doctor_payload(cls, cache: Path, payload: dict, *, stage: str):
        if not isinstance(payload, dict):
            raise AssertionError(f"[{stage}] doctor payload must be an object")
        base_text = payload.get("cache_dir")
        if not isinstance(base_text, str) or not base_text:
            raise AssertionError(f"[{stage}] doctor output has no cache_dir")
        base = Path(base_text)
        cls._assert_within_class_cache(base)
        cache_resolved = Path(cache).resolve()
        expected_name = cls._expected_cache_version()
        if base.name != expected_name:
            raise AssertionError(
                f"[{stage}] doctor reported an unexpected cache version {base.name!r}; expected {expected_name}"
            )
        if base.resolve() != cache_resolved / expected_name:
            raise AssertionError(
                f"[{stage}] doctor cache_dir is not the expected direct version dir of {cache_resolved}: {base}"
            )

    @classmethod
    def _run_host(cls, args, cache: Path, **kwargs):
        if args and args[0] != "doctor":
            cls._assert_not_simulated_cache(cache, stage=f"host {args[0]}")
        cls._verify_cache_ownership_before_host(cache, stage=f"before host {args[0] if args else '?'}")
        return run_host(args, cache, **kwargs)

    @classmethod
    def _doctor_payload(cls, cache: Path) -> dict:
        cls._verify_cache_ownership_before_host(cache, stage="doctor")
        result = cls._run_host(["doctor"], cache)
        if not result.stdout.strip():
            raise AssertionError(f"doctor produced no JSON for {cache}: {result.stderr[-500:]}")
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise AssertionError(f"doctor output was not JSON for {cache}: {result.stdout[-300:]}") from exc
        cls._verify_doctor_payload(cache, payload, stage="doctor")
        return payload

    @classmethod
    def _ensure_installed(cls, cache: Path) -> dict:
        payload = cls._doctor_payload(cache)
        if not payload.get("ready"):
            cls._verify_cache_ownership_before_host(cache, stage="setup")
            setup = cls._run_host(["setup"], cache, timeout=2400)
            if setup.returncode != 0:
                raise AssertionError(f"isolated setup failed for {cache}: {(setup.stderr or setup.stdout)[-800:]}")
            payload = cls._doctor_payload(cache)
            if not payload.get("ready"):
                raise AssertionError(f"setup reported success but doctor is not ready for {cache}")
        return payload

    @classmethod
    def _assert_within_class_cache(cls, target: Path):
        target = Path(target)
        root = Path(cls.cache_root)
        canonical = getattr(cls, "_cache_root_canonical", None)
        identity = getattr(cls, "_cache_root_identity", None)
        if canonical is None or identity is None:
            raise AssertionError("cache root canonical location/identity was not pinned at creation")
        try:
            root_lst = os.lstat(root)
        except OSError as exc:
            raise AssertionError(f"cache root is missing: {root}") from exc
        if _stat_is_reparse(root_lst):
            raise AssertionError(f"cache root itself contains a symlink/junction: {root}")
        try:
            root_st = os.stat(root)
        except OSError as exc:
            raise AssertionError(f"cache root is unreadable: {root}") from exc
        if (root_st.st_dev, root_st.st_ino) != tuple(identity):
            raise AssertionError(f"cache root identity changed: {root}")
        try:
            root_resolved = root.resolve()
        except OSError as exc:
            raise AssertionError(f"cache root cannot be resolved: {root}") from exc
        if root_resolved != canonical:
            raise AssertionError(
                f"cache root canonical location changed: {root} -> {root_resolved}"
            )
        resolved = target.resolve()
        try:
            relative = target.relative_to(root)
            walk_base = root
        except ValueError:
            if not resolved.is_relative_to(canonical):
                raise AssertionError(
                    f"cache {target} is outside the temporary test root {canonical}"
                ) from None
            relative = resolved.relative_to(canonical)
            walk_base = canonical
        if _path_has_reparse_below(walk_base, target):
            raise AssertionError(f"cache path contains a symlink/junction: {target}")
        for part in relative.parts:
            current = walk_base / part
            try:
                st = os.lstat(current)
            except OSError:
                continue
            if _stat_is_reparse(st):
                raise AssertionError(f"cache path contains a symlink/junction: {target} -> {current}")
        if not resolved.is_relative_to(canonical):
            raise AssertionError(f"cache {target} is outside the temporary test root {canonical}")

    @classmethod
    def _safe_owned_mkdir(cls, directory: Path, *, stage: str) -> Path:
        directory = Path(directory)
        cls._assert_within_class_cache(directory)
        if os.path.lexists(directory):
            lst = os.lstat(directory)
            if _stat_is_reparse(lst) or not stat.S_ISDIR(lst.st_mode):
                raise AssertionError(f"[{stage}] owned directory is not a plain directory: {directory}")
        else:
            directory.mkdir(parents=True, exist_ok=True)
        cls._assert_within_class_cache(directory)
        if _path_has_reparse_below(cls.cache_root, directory):
            raise AssertionError(f"[{stage}] owned directory contains a symlink/junction: {directory}")
        return directory

    @classmethod
    def _safe_owned_move(cls, source: Path, destination: Path, *, stage: str) -> None:
        source, destination = Path(source), Path(destination)
        cls._assert_within_class_cache(source)
        cls._assert_within_class_cache(destination)
        if not os.path.lexists(source):
            raise AssertionError(f"[{stage}] move source is missing: {source}")
        if _stat_is_reparse(os.lstat(source)):
            raise AssertionError(f"[{stage}] move source is a symlink/junction: {source}")
        parent = destination.parent
        cls._assert_within_class_cache(parent)
        try:
            parent_lst = os.lstat(parent)
        except OSError as exc:
            raise AssertionError(f"[{stage}] destination parent is missing: {parent}") from exc
        if _stat_is_reparse(parent_lst) or not stat.S_ISDIR(parent_lst.st_mode):
            raise AssertionError(f"[{stage}] destination parent is not a plain owned directory: {parent}")
        if os.path.lexists(destination):
            raise AssertionError(f"[{stage}] move destination already exists: {destination}")
        canonical = cls._cache_root_canonical
        source_resolved = source.resolve()
        destination_resolved = parent.resolve() / destination.name
        if not source_resolved.is_relative_to(canonical) or not destination_resolved.is_relative_to(canonical):
            raise AssertionError(f"[{stage}] move endpoint resolves outside the isolated test root")
        os.replace(source, destination)
        if os.path.lexists(source) or not os.path.lexists(destination):
            raise AssertionError(f"[{stage}] owned move did not complete as expected")

    @classmethod
    def _safe_owned_rmtree(cls, target: Path, *, stage: str) -> None:
        target = Path(target)
        cls._assert_within_class_cache(target)
        if not os.path.lexists(target):
            return
        parent = target.parent
        cls._assert_within_class_cache(parent)
        try:
            parent_lst = os.lstat(parent)
        except OSError as exc:
            raise AssertionError(f"[{stage}] cleanup parent is missing: {parent}") from exc
        if _stat_is_reparse(parent_lst) or not stat.S_ISDIR(parent_lst.st_mode):
            raise AssertionError(f"[{stage}] cleanup parent is not a plain owned directory: {parent}")
        if _path_has_reparse_below(cls.cache_root, target):
            raise AssertionError(f"[{stage}] cleanup target contains a symlink/junction: {target}")
        lst = os.lstat(target)
        if _stat_is_reparse(lst):
            raise AssertionError(f"[{stage}] cleanup target is a symlink/junction: {target}")
        if not target.resolve().is_relative_to(cls._cache_root_canonical):
            raise AssertionError(f"[{stage}] cleanup target resolves outside the isolated test root: {target}")
        if stat.S_ISDIR(lst.st_mode):
            shutil.rmtree(target)
        else:
            target.unlink()
        if os.path.lexists(target):
            raise AssertionError(f"[{stage}] cleanup target still exists: {target}")

    @classmethod
    def _owned_identity(cls, path: Path, *, stage: str):
        cls._assert_within_class_cache(path)
        try:
            lst = os.lstat(path)
        except OSError as exc:
            raise AssertionError(f"[{stage}] owned path is missing: {path}") from exc
        if _stat_is_reparse(lst):
            raise AssertionError(f"[{stage}] owned path is a symlink/junction: {path}")
        return (lst.st_dev, lst.st_ino)

    @classmethod
    def _with_cv2_backup(cls, cv2_dir: Path, backup: Path, repair, *, stage: str):
        """Move cv2 aside, run repair, and only touch a backup this call created."""
        backup_identity = None
        restore = True
        try:
            source_identity = cls._owned_identity(cv2_dir, stage=f"{stage} source identity")
            cls._safe_owned_move(cv2_dir, backup, stage=f"{stage} move cv2 to backup")
            moved_identity = cls._owned_identity(backup, stage=f"{stage} backup identity")
            if moved_identity != source_identity:
                raise AssertionError(
                    f"[{stage}] moved backup identity does not match the source directory; refusing cleanup"
                )
            backup_identity = source_identity
            repair()
            restore = False
        finally:
            if backup_identity is not None:
                if not os.path.lexists(backup):
                    raise AssertionError(f"[{stage}] owned backup disappeared before finalization")
                current = cls._owned_identity(backup, stage=f"{stage} final identity")
                if current != backup_identity:
                    raise AssertionError(f"[{stage}] owned backup identity changed; refusing cleanup")
                if restore:
                    if not os.path.lexists(cv2_dir):
                        cls._safe_owned_move(backup, cv2_dir, stage=f"{stage} restore cv2")
                        backup_identity = None
                else:
                    cls._safe_owned_rmtree(backup, stage=f"{stage} cleanup backup")
                    backup_identity = None

    @classmethod
    def _verify_cv2_ownership(cls, cache: Path, base: Path, cv2_dir: Path, *, stage: str):
        cls._verify_cache_ownership_before_host(cache, stage=stage)
        cls._assert_within_class_cache(cv2_dir)
        cls._assert_within_class_cache(base)
        venv_resolved = (base / "venv").resolve()
        if not cv2_dir.resolve().is_relative_to(venv_resolved):
            raise AssertionError(f"[{stage}] cv2 dir must live inside the verified venv: {cv2_dir}")
        if _path_has_reparse_below(cls.cache_root, cv2_dir):
            raise AssertionError(f"[{stage}] cv2 dir contains a symlink/junction: {cv2_dir}")
        if not cv2_dir.is_dir():
            raise AssertionError(f"[{stage}] cv2 dir missing: {cv2_dir}")

    @classmethod
    def _assert_lock_released(cls, cache: Path, base: Path):
        lock = cache / f".{base.name}.setup.lock"
        if not lock.exists():
            return
        stream = open(lock, "a+b")  # noqa: SIM115
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()

    @classmethod
    def _locate_cv2(cls, base: Path) -> Path:
        # Ownership is verified before the interpreter could ever be run.
        venv_py, identity_before = cls._verify_venv_ownership(base, stage="locate_cv2")
        utf8_env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        spec_out = subprocess.run(
            [str(venv_py), "-B", "-c",
             "import importlib.util; s=importlib.util.find_spec('cv2'); print(list(s.submodule_search_locations)[0])"],
            capture_output=True, text=True, encoding="utf-8", check=False, env=utf8_env,
        )
        if spec_out.returncode != 0:
            raise AssertionError(f"cv2 not importable in isolated venv: {spec_out.stderr[-400:]}")
        cv2_dir = Path(spec_out.stdout.strip().splitlines()[-1])
        cls._verify_cv2_ownership(base.parent, base, cv2_dir, stage="locate_cv2 recheck")
        # Re-verify the interpreter identity after the query result arrived.
        _, identity_after = cls._verify_venv_ownership(base, stage="locate_cv2 recheck")
        if identity_after != identity_before:
            raise AssertionError(f"venv interpreter changed during the cv2 query window: {venv_py}")
        return cv2_dir

    @classmethod
    def _build_simulated_user_cache(cls) -> Path:
        sim = cls.cache_root / "模拟用户缓存"
        rel_py = "Scripts/python.exe" if os.name == "nt" else "bin/python"
        site_packages = "Lib/site-packages" if os.name == "nt" else "lib/site-packages"
        for tag, note in (("v2-0sentinel-旧版本", "older"), ("v2-fsentinel-新版本", "newer")):
            base = sim / tag
            venv_py = base / "venv" / rel_py
            venv_py.parent.mkdir(parents=True, exist_ok=True)
            venv_py.write_bytes(b"simulated python launcher\r\n")
            cv2_pkg = base / "venv" / site_packages / "cv2"
            cv2_pkg.mkdir(parents=True, exist_ok=True)
            (cv2_pkg / "__init__.py").write_text(f"# simulated cv2 ({note})\n", encoding="utf-8")
            (base / "ready").write_text(json.dumps({"layout": 2, "note": note}), encoding="utf-8")
        return sim

    OFFLINE_ENV = {
        "UV_OFFLINE": "1", "PIP_NO_INDEX": "1", "npm_config_offline": "true",
        "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1",
        "http_proxy": "http://127.0.0.1:1", "https_proxy": "http://127.0.0.1:1",
        "NO_PROXY": "", "no_proxy": "",
    }
    BROKEN_NET_ENV = {
        "UV_NO_CACHE": "1", "PIP_NO_INDEX": "1", "npm_config_fetch_retries": "0",
        "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1",
        "http_proxy": "http://127.0.0.1:1", "https_proxy": "http://127.0.0.1:1",
        "NO_PROXY": "", "no_proxy": "",
    }

    def _ready_marker(self, cache: Path) -> Path:
        markers = [p for p in cache.glob("v2-*") if (p / "ready").is_file()]
        self.assertEqual(len(markers), 1, f"expected exactly one ready version dir in {cache}: {markers}")
        return markers[0]

    def test_a_isolated_install_success_and_offline_reuse(self):
        cache = self._install_root / "成功安装"
        payload = self._ensure_installed(cache)
        base = Path(payload["cache_dir"])
        self._assert_within_class_cache(base)
        ready = self._ready_marker(cache)
        ready_before = _snapshot_paths([ready])[ready]
        cv2_before = self._locate_cv2(base)

        reuse = self._run_host(["setup"], cache, extra_env=self.OFFLINE_ENV, timeout=240)
        self.assertEqual(reuse.returncode, 0, reuse.stderr + reuse.stdout)
        self.assertTrue(self._doctor_payload(cache)["ready"])
        self.assertEqual(
            _snapshot_paths([ready])[ready], ready_before,
            "offline reuse must not reinstall (ready marker content and mtime unchanged)",
        )
        self.assertEqual(self._locate_cv2(base), cv2_before, "offline reuse must keep the installed cv2 package")
        self._assert_sim_unchanged("offline reuse")

    def test_b_failed_install_leaves_no_ready_and_releases_lock(self):
        cache = self._install_root / "断网失败"
        empty_npm_cache = self._install_root / "empty npm cache"
        empty_npm_cache.mkdir(parents=True, exist_ok=True)
        broken_net = dict(self.BROKEN_NET_ENV, npm_config_cache=str(empty_npm_cache))
        failed = self._run_host(["setup"], cache, extra_env=broken_net, timeout=600)
        self.assertNotEqual(failed.returncode, 0, "setup with unreachable network must fail")
        self.assertEqual(list(cache.glob("v2-*/ready")), [], "failed setup must not publish a ready marker")
        self.assertEqual(list(cache.glob("v2-*/.ready-*.tmp")), [], "failed setup must not leave temp markers")
        payload = self._doctor_payload(cache)
        base = Path(payload["cache_dir"])
        self._assert_lock_released(cache, base)

        recovered = self._ensure_installed(cache)
        self.assertTrue(recovered["ready"])
        self._locate_cv2(base)
        self._assert_sim_unchanged("failed install recovery")

    def test_c_concurrent_setup_single_install_and_reuse(self):
        cache = self._install_root / "并发安装"
        self._verify_cache_ownership_before_host(cache, stage="before concurrent setup")
        procs = [
            spawn_owned_process(
                [sys.executable, "-B", "-X", "utf8", str(HOST_PATH), "setup"],
                env=base_env(LAYER_SKILL_CACHE=str(cache)), cwd=tempfile.gettempdir(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            )
            for _ in range(2)
        ]
        results = [p.communicate(timeout=2400) for p in procs]
        codes = [p.returncode for p in procs]
        self.assertEqual(codes, [0, 0], f"concurrent setups failed: {[r[1][-400:] for r in results]}")
        payload = self._doctor_payload(cache)
        self.assertTrue(payload["ready"])
        ready = self._ready_marker(cache)
        self.assertEqual(
            len([p for p in cache.iterdir() if p.is_dir() and p.name.startswith("v2-")]), 1,
            "concurrent setups must produce a single version directory",
        )
        before = _snapshot_paths([ready])[ready]
        again = self._run_host(["setup"], cache, timeout=240)
        self.assertEqual(again.returncode, 0)
        self.assertEqual(_snapshot_paths([ready])[ready], before, "second setup must reuse without reinstall")
        self._assert_sim_unchanged("concurrent install")

    def test_d_corrupted_cv2_detected_repaired_and_version_order_ignored(self):
        cache = self._install_root / "成功安装"
        payload = self._ensure_installed(cache)
        base = Path(payload["cache_dir"])
        self._assert_within_class_cache(base)
        fake_old = cache / "v2-0sentinel-旧版本"
        fake_old.mkdir(parents=True, exist_ok=True)
        (fake_old / "ready").write_text(json.dumps({"layout": 2, "note": "sentinel"}), encoding="utf-8")
        sentinel_before = _snapshot_paths([fake_old / "ready"])

        cv2_dir = self._locate_cv2(base)
        self._verify_cv2_ownership(cache, base, cv2_dir, stage="before moving cv2")
        backup_root = self.cache_root / "损坏备份"
        backup = backup_root / "cv2_backup_moved"
        self._safe_owned_mkdir(backup_root, stage="prepare cv2 backup")

        def repair():
            bad_doc = self._doctor_payload(cache)
            self.assertFalse(bad_doc["cache_ready"], "doctor must detect broken cv2 despite ready flag")
            repaired = self._run_host(["setup"], cache, timeout=1800)
            self.assertEqual(repaired.returncode, 0, repaired.stderr + repaired.stdout)
            self.assertTrue(self._doctor_payload(cache)["ready"])

        self._with_cv2_backup(cv2_dir, backup, repair, stage="cv2 corruption repair")
        self._locate_cv2(base)

        rel_py = "Scripts/python.exe" if os.name == "nt" else "bin/python"
        utf8_env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        ver = subprocess.run(
            [str(base / "venv" / rel_py), "-B", "-c", "import PIL; print(PIL.__version__)"],
            capture_output=True, text=True, encoding="utf-8", check=True, env=utf8_env,
        ).stdout.strip()
        self.assertTrue(ver.startswith("11."), f"expected Pillow<12 in dedicated venv, got {ver}")
        self.assertEqual(
            _snapshot_paths([fake_old / "ready"]).get(fake_old / "ready"), sentinel_before[fake_old / "ready"],
            "sentinel older version dir must stay untouched despite version glob order",
        )
        self._assert_sim_unchanged("corruption repair")

    def test_r7_failed_move_never_deletes_preexisting_backup_target(self):
        work = self._install_root / "R7 既有备份"
        work.mkdir(parents=True, exist_ok=True)
        source = work / "cv2_source"
        source.mkdir(exist_ok=True)
        (source / "module.py").write_text("source\n", encoding="utf-8")
        backup_root = work / "损坏备份"
        backup_root.mkdir(exist_ok=True)
        backup = backup_root / "cv2_backup_moved"
        backup.mkdir(exist_ok=True)
        sentinel = backup / "sentinel.txt"
        sentinel.write_text("keep\n", encoding="utf-8")
        calls = []

        def record_replace(*args, **kwargs):
            calls.append(("replace", args))
            raise AssertionError("os.replace must not run for an occupied backup target")

        def record_rmtree(*args, **kwargs):
            calls.append(("rmtree", args))

        with (
            patch.object(os, "replace", side_effect=record_replace),
            patch.object(shutil, "rmtree", side_effect=record_rmtree),
        ):
            with self.assertRaises(AssertionError) as ctx:
                self._with_cv2_backup(
                    source, backup, lambda: calls.append(("repair", ())),
                    stage="r7 preexisting backup",
                )
            self.assertIn("exists", str(ctx.exception).lower())
        self.assertEqual(calls, [], "failed backup move must not replace, repair or clean the existing target")
        self.assertTrue((source / "module.py").is_file(), "source cv2 directory must stay in place")
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep\n", "pre-existing backup target must survive")

    def test_r7_post_move_backup_replacement_is_not_deleted(self):
        work = self._install_root / "R7 移动后替换"
        work.mkdir(parents=True, exist_ok=True)
        source = work / "cv2_source"
        source.mkdir(exist_ok=True)
        (source / "module.py").write_text("source\n", encoding="utf-8")
        backup_root = work / "损坏备份"
        backup_root.mkdir(exist_ok=True)
        backup = backup_root / "cv2_backup_moved"
        displaced = work / "原备份已移走"
        repair_calls = []
        original = type(self)._owned_identity.__func__
        state = {"tampered": False}

        def tampering(cls_self, path, *, stage):
            if path == backup and not state["tampered"]:
                state["tampered"] = True
                os.replace(backup, displaced)
                backup.mkdir()
                (backup / "replacement.txt").write_text("replacement\n", encoding="utf-8")
            return original(cls_self, path, stage=stage)

        with patch.object(type(self), "_owned_identity", new=classmethod(tampering)):
            with self.assertRaises(AssertionError) as ctx:
                self._with_cv2_backup(
                    source, backup, lambda: repair_calls.append("repair"),
                    stage="r7 post-move swap",
                )
        self.assertIn("identity", str(ctx.exception).lower())
        self.assertEqual(repair_calls, [])
        self.assertTrue((backup / "replacement.txt").is_file(), "replacement backup must not be deleted")
        self.assertTrue(displaced.is_dir(), "the real moved backup must not be confused with its replacement")

    def test_r7_owned_move_restore_cleanup_reject_linked_endpoints(self):
        work = self._install_root / "R7 归属校验"
        work.mkdir(parents=True, exist_ok=True)
        source = work / "待移动"
        source.mkdir()
        (source / "payload.txt").write_text("keep\n", encoding="utf-8")
        outside = Path(tempfile.mkdtemp(prefix="layers r7 外部-"))
        self.addCleanup(shutil.rmtree, outside, True)
        linked_parent = work / "链接备份"
        try:
            _make_dir_link(linked_parent, outside)
        except (OSError, subprocess.CalledProcessError) as exc:
            self.skipTest(f"directory links unavailable: {exc}")
        self.addCleanup(_remove_dir_link, linked_parent)

        with self.assertRaises(AssertionError) as linked_ctx:
            self._safe_owned_move(source, linked_parent / "moved", stage="r7 linked move")
        self.assertIn("symlink/junction", str(linked_ctx.exception))
        self.assertTrue((source / "payload.txt").is_file(), "rejected move must keep the source")
        self.assertEqual(list(outside.iterdir()), [], "rejected move must not write through the link")

        with self.assertRaises(AssertionError) as cleanup_ctx:
            self._safe_owned_rmtree(linked_parent, stage="r7 linked cleanup")
        self.assertIn("symlink/junction", str(cleanup_ctx.exception))
        self.assertTrue(os.path.lexists(linked_parent), "rejected cleanup must leave the link alone")
        self.assertEqual(list(outside.iterdir()), [])

        existing_dest = work / "已存在目标"
        existing_dest.mkdir()
        with self.assertRaises(AssertionError) as occupied_ctx:
            self._safe_owned_move(source, existing_dest, stage="r7 occupied destination")
        self.assertIn("exists", str(occupied_ctx.exception).lower())
        self.assertTrue((source / "payload.txt").is_file())
        self.assertEqual(list(existing_dest.iterdir()), [])

        moved = work / "正常移动"
        self._safe_owned_move(source, moved, stage="r7 valid move")
        self.assertFalse(source.exists())
        self.assertEqual((moved / "payload.txt").read_text(encoding="utf-8"), "keep\n")
        self._safe_owned_move(moved, source, stage="r7 valid restore")
        self.assertEqual((source / "payload.txt").read_text(encoding="utf-8"), "keep\n")
        disposable = work / "待清理"
        disposable.mkdir()
        (disposable / "x.txt").write_text("x\n", encoding="utf-8")
        self._safe_owned_rmtree(disposable, stage="r7 valid cleanup")
        self.assertFalse(disposable.exists())

    def test_e_interrupted_install_recovers(self):
        cache = self._install_root / "中断恢复"
        self._verify_cache_ownership_before_host(cache, stage="before interrupted setup")
        proc = spawn_owned_process(
            [sys.executable, "-B", "-X", "utf8", str(HOST_PATH), "setup"],
            env=base_env(LAYER_SKILL_CACHE=str(cache)), cwd=tempfile.gettempdir(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        )
        killed_mid_install = False
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and proc.poll() is None and not list(cache.glob("v2-*")):
            time.sleep(0.5)
        if proc.poll() is None and list(cache.glob("v2-*")):
            terminate_test_process(proc, grace=5)
            proc.communicate(timeout=60)
            killed_mid_install = True
        else:
            proc.communicate(timeout=60)
        if killed_mid_install:
            self.assertEqual(list(cache.glob("v2-*/ready")), [], "interrupted setup must not leave a ready marker")
            doctor = self._doctor_payload(cache)
            self.assertFalse(doctor["cache_ready"], "interrupted install must not look ready")
        else:
            self._ready_marker(cache)
            self.assertTrue(self._doctor_payload(cache)["ready"], "install completed before the kill point")
        recovered = self._ensure_installed(cache)
        self.assertTrue(recovered["ready"])
        self._assert_sim_unchanged("interruption recovery")

    def test_x_guard_refuses_out_of_root_before_any_host_call(self):
        outside = Path(tempfile.mkdtemp(prefix="layers 根外-"))
        self.addCleanup(shutil.rmtree, outside, True)
        sentinel_cache = outside / "模拟用户缓存"
        marker = sentinel_cache / "v2-sentinel" / "ready"
        marker.parent.mkdir(parents=True)
        marker.write_text("sentinel\n", encoding="utf-8")
        sentinel_before = _snapshot_paths([marker])
        target = outside / "不存在 根外" / "cache"
        calls = []

        def fake_host(args, cache, **kwargs):
            calls.append(tuple(args))
            doctor_count = sum(1 for call in calls if call[0] == "doctor")
            ready = args[0] == "doctor" and doctor_count > 1
            return subprocess.CompletedProcess(
                args, 0,
                stdout=json.dumps({"ready": ready, "cache_dir": str(Path(cache) / "v2-fake")}),
                stderr="",
            )

        with (
            patch.object(sys.modules[__name__], "run_host", side_effect=fake_host),
            patch.object(subprocess, "Popen", side_effect=AssertionError("no process may spawn")),
        ):
            for cache_path in (target, sentinel_cache):
                with self.subTest(cache=str(cache_path)):
                    with self.assertRaises(AssertionError) as ctx:
                        self._ensure_installed(cache_path)
                    self.assertIn("outside the temporary test root", str(ctx.exception))
        self.assertEqual(calls, [], "out-of-root caches must be refused before doctor/setup/doctor")
        self.assertFalse(target.exists())
        self.assertFalse(target.parent.exists(), "no out-of-root parent directory may be created")
        self.assertEqual(_snapshot_paths([marker]), sentinel_before, "simulated user cache must stay untouched")

    def test_x2_in_root_empty_cache_allowed_and_doctor_cache_dir_verified(self):
        cache = self._install_root / "空缓存 允许"
        cache.mkdir(parents=True)
        expected_name = self._expected_cache_version()
        base = cache / expected_name
        self.assertFalse(base.exists(), "doctor payload check must not create anything")
        calls = []

        def fake_host(args, cache_arg, **kwargs):
            calls.append(tuple(args))
            return subprocess.CompletedProcess(
                args, 0,
                stdout=json.dumps({"ready": True, "cache_dir": str(base), "cache_ready": True}),
                stderr="",
            )

        with patch.object(sys.modules[__name__], "run_host", side_effect=fake_host):
            payload = self._ensure_installed(cache)
        self.assertTrue(payload["ready"])
        self.assertEqual(calls, [("doctor",)], "a ready in-root cache needs one doctor call and no setup")
        self.assertFalse(base.exists(), "doctor payload check must not create anything")
        for bad in (
            self._install_root / "other" / expected_name,
            cache / "v1-wrong-layout",
            cache / "v2-wrong",
        ):
            with self.subTest(cache_dir=str(bad)):
                with self.assertRaises(AssertionError):
                    self._verify_doctor_payload(cache, {"cache_dir": str(bad)}, stage="probe")

    def test_x3_reparse_ancestor_and_swapped_cache_blocked_before_host(self):
        outside = Path(tempfile.mkdtemp(prefix="layers 联接目标-"))
        self.addCleanup(shutil.rmtree, outside, True)
        link = self.cache_root / "联接 入口"
        try:
            _make_dir_link(link, outside)
        except (OSError, subprocess.CalledProcessError) as exc:
            self.skipTest(f"directory links unavailable: {exc}")
        self.addCleanup(_remove_dir_link, link)
        target = link / "cache"
        calls = []

        def forbidden_host(*args, **kwargs):
            calls.append(args)
            raise AssertionError("host must not be called for a reparse ancestor")

        with (
            patch.object(sys.modules[__name__], "run_host", side_effect=forbidden_host),
            patch.object(subprocess, "Popen", side_effect=AssertionError("no process may spawn")),
        ):
            with self.assertRaises(AssertionError) as ctx:
                self._ensure_installed(target)
            self.assertIn("symlink/junction", str(ctx.exception))
        self.assertEqual(calls, [])
        self.assertFalse((outside / "cache").exists())

        swapped = self._install_root / "目录 被换"
        swapped.mkdir(parents=True)
        self.addCleanup(_remove_dir_link, swapped)
        calls = []
        swap_done = {"done": False}
        expected_name = self._expected_cache_version()

        def swapping_host(args, cache_arg, **kwargs):
            calls.append(tuple(args))
            if not swap_done["done"]:
                swap_done["done"] = True
                os.rmdir(swapped)
                _make_dir_link(swapped, outside)
            return subprocess.CompletedProcess(
                args, 0,
                stdout=json.dumps({"ready": False, "cache_dir": str(swapped / expected_name)}),
                stderr="",
            )

        with patch.object(sys.modules[__name__], "run_host", side_effect=swapping_host):
            with self.assertRaises(AssertionError):
                self._ensure_installed(swapped)
        self.assertEqual(calls, [("doctor",)], "swap after doctor must block before setup/doctor")

    def test_x4_simulated_cache_cannot_start_setup(self):
        expected_name = self._expected_cache_version()
        calls = []

        def fake_host(args, cache_arg, **kwargs):
            calls.append(tuple(args))
            return subprocess.CompletedProcess(
                args, 0,
                stdout=json.dumps({
                    "ready": False,
                    "cache_ready": False,
                    "cache_dir": str(Path(cache_arg) / expected_name),
                }),
                stderr="",
            )

        with (
            patch.object(sys.modules[__name__], "run_host", side_effect=fake_host),
            patch.object(subprocess, "Popen", side_effect=AssertionError("no process may spawn")),
        ):
            with self.assertRaises(AssertionError) as ctx:
                self._ensure_installed(self.sim_cache)
        self.assertIn("simulated user cache is read-only", str(ctx.exception))
        self.assertEqual(calls, [("doctor",)], "only read-only doctor may query the simulated cache")
        self._assert_sim_unchanged("simulated cache setup probe")

    def test_x5_cache_root_itself_swap_blocked_before_host(self):
        fixture_parent = Path(tempfile.mkdtemp(prefix="layers 根替换-"))
        fixture_root = fixture_parent / "根"
        outside = fixture_parent / "空目标"
        fixture_root.mkdir()
        outside.mkdir()
        cls = type(self)
        saved = (cls.cache_root, cls._cache_root_canonical, cls._cache_root_identity)
        calls = []
        try:
            cls.cache_root = fixture_root
            self._pin_cache_root()
            try:
                os.rmdir(fixture_root)
                _make_dir_link(fixture_root, outside)
            except (OSError, subprocess.CalledProcessError) as exc:
                self.skipTest(f"directory links unavailable: {exc}")

            def forbidden_host(args, cache_arg, **kwargs):
                calls.append(tuple(args))
                raise AssertionError("host must not be called when the cache root itself is swapped")

            with (
                patch.object(sys.modules[__name__], "run_host", side_effect=forbidden_host),
                patch.object(subprocess, "Popen", side_effect=AssertionError("no process may spawn")),
            ):
                with self.assertRaises(AssertionError) as ctx:
                    self._ensure_installed(fixture_root / "cache")
            self.assertIn("symlink/junction", str(ctx.exception))
            self.assertEqual(calls, [], "root replacement must be refused before doctor/setup")
            self.assertEqual(list(outside.iterdir()), [], "the bypass directory must stay empty")
        finally:
            _remove_dir_link(fixture_root)
            cls.cache_root, cls._cache_root_canonical, cls._cache_root_identity = saved
            shutil.rmtree(fixture_parent, ignore_errors=True)

    def test_z_lifecycle_guards_refuse_out_of_bounds_targets(self):
        sim_payload = self._doctor_payload(self.sim_cache)
        sim_base = Path(sim_payload["cache_dir"])
        if sim_base.exists():
            raise AssertionError(f"unexpected real install inside simulated user cache: {sim_base}")
        with self.assertRaises(AssertionError):
            self._locate_cv2(sim_base)
        with self.assertRaises(AssertionError):
            self._assert_within_class_cache(Path.home())
        self._assert_sim_unchanged("guard refusals")
        for path, old in self.sim_snapshot.items():
            self.assertEqual(_snapshot_paths([path]).get(path), old, str(path))

    def test_y_illegal_interpreter_ownership_blocked_before_execution(self):
        base = self.cache_root / "非法 解释器" / "v2-illegal"
        rel_py = "Scripts/python.exe" if os.name == "nt" else "bin/python"
        venv_py = base / "venv" / rel_py
        venv_py.parent.mkdir(parents=True, exist_ok=True)
        outside = Path(tempfile.mkdtemp(prefix="layers 外部占位-"))
        self.addCleanup(shutil.rmtree, outside, True)
        placeholder = outside / "foreign-python"
        placeholder.write_text("@echo foreign placeholder\n", encoding="utf-8")
        os.utime(placeholder, (1_600_000_000, 1_600_000_000))
        before = (placeholder.read_bytes(), placeholder.stat().st_mtime_ns, placeholder.stat().st_ino)
        try:
            os.symlink(placeholder, venv_py)
        except OSError as exc:
            self.skipTest(f"symlinks unavailable on this machine: {exc}")

        launches = []
        destructive = []

        def forbidden_launch(*args, **kwargs):
            launches.append(args)
            raise AssertionError("no process may launch for an unverified interpreter")

        def forbidden_fs(*args, **kwargs):
            destructive.append(args)
            raise AssertionError("no destructive filesystem operation may run")

        def blocked_message(exc):
            text = str(exc)
            return any(word in text for word in ("reparse", "recorded base interpreter", "hardlinked"))

        with (
            patch.object(subprocess, "run", side_effect=forbidden_launch),
            patch.object(subprocess, "Popen", side_effect=forbidden_launch),
            patch.object(os, "remove", side_effect=forbidden_fs),
            patch.object(os, "rename", side_effect=forbidden_fs),
            patch.object(os, "replace", side_effect=forbidden_fs),
            patch.object(shutil, "rmtree", side_effect=forbidden_fs),
        ):
            with self.assertRaises(AssertionError) as ctx:
                self._locate_cv2(base)
            self.assertTrue(blocked_message(ctx.exception), str(ctx.exception))
            with self.assertRaises(AssertionError) as ctx2:
                self._doctor_payload(base.parent)
            self.assertTrue(blocked_message(ctx2.exception), str(ctx2.exception))
        self.assertEqual(launches, [], "blocked path must never attempt a process launch")
        self.assertEqual(destructive, [], "blocked path must never move/delete/rebuild anything")
        self.assertEqual(
            (placeholder.read_bytes(), placeholder.stat().st_mtime_ns, placeholder.stat().st_ino), before,
            "the external placeholder target must stay untouched",
        )
        self._assert_sim_unchanged("illegal interpreter probe")


class LayerPipelineIntegrationTests(unittest.TestCase):
    """Non-destructive pipeline/editor verification on a prepared runtime cache."""

    @classmethod
    def setUpClass(cls):
        cls.cache = Path(os.environ.get("LAYER_SKILL_CACHE") or (Path.home() / ".cache" / "sn-image-to-layers"))
        doctor = run_host(["doctor"], cls.cache)
        payload = {}
        if doctor.stdout.strip():
            try:
                payload = json.loads(doctor.stdout)
            except json.JSONDecodeError:
                payload = {}
        if not payload.get("ready"):
            raise unittest.SkipTest(
                "no prepared layer runtime cache; run host.py setup with LAYER_SKILL_CACHE, "
                "or set SN_RUN_LAYER_INTEGRATION=1 for isolated lifecycle tests (first install may download)"
            )
        cls.user_ready_snapshot = _snapshot_paths(_ready_marker_paths(cls.cache))
        cls.class_temp = tempfile.TemporaryDirectory(prefix="layers 集成 测试-")
        cls.sandbox = Path(cls.class_temp.name)

    @classmethod
    def tearDownClass(cls):
        cls.class_temp.cleanup()
        current = _snapshot_paths(_ready_marker_paths(cls.cache))
        missing = sorted(str(p) for p in set(cls.user_ready_snapshot) - set(current))
        changed = [
            str(path)
            for path, old in cls.user_ready_snapshot.items()
            if current.get(path) != old
        ]
        if missing or changed:
            raise AssertionError(
                f"user cache ready markers changed during non-destructive tests: missing={missing} changed={changed}"
            )

    def _ensure_completed_run(self):
        run_dir = self.sandbox / "全流程 run 目录" / "run 01"
        if not (run_dir / "result.json").is_file():
            source, plan_file, _, _ = build_source_and_plan(self.sandbox)
            run_dir.parent.mkdir(parents=True, exist_ok=True)
            prep = run_host(["prepare", "--input", source, "--plan", plan_file, "--run", run_dir], self.cache)
            self.assertEqual(prep.returncode, 0, prep.stderr + prep.stdout)
            self.assertEqual(run_host(["render-local", "--run", run_dir], self.cache).returncode, 0)
            w_crop, h_crop = 70, 80
            fg = Image.new("RGBA", (w_crop, h_crop), (0, 0, 0, 0))
            ImageDraw.Draw(fg).rounded_rectangle([8, 8, w_crop - 8, h_crop - 8], radius=12, fill=(200, 60, 40, 255))
            fg.save(run_dir / "incoming" / "b006.png")
            svg_text = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 56 56" width="56" height="56"><polygon points="28,2 54,28 28,54 2,28" fill="#F59E0B"/></svg>'
            batch = run_dir / "assets.json"
            batch.write_text(json.dumps([
                {"id": "b005", "svg": svg_text}, {"id": "b006", "file": "incoming/b006.png"},
            ]), encoding="utf-8")
            self.assertEqual(run_host(["import", "--run", run_dir, "--batch", batch], self.cache).returncode, 0)
            fin = run_host(["finish", "--run", run_dir], self.cache)
            self.assertEqual(fin.returncode, 0, fin.stderr + fin.stdout)
        return run_dir

    def test_full_pipeline_six_routes_pptx_and_recovery(self):
        source, plan_file, raw_text, size = build_source_and_plan(self.sandbox)
        run_dir = self.sandbox / "全流程 run 目录" / "run 01"
        if run_dir.exists():
            shutil.rmtree(run_dir)
        prep = json.loads(run_host(["prepare", "--input", source, "--plan", plan_file, "--run", run_dir], self.cache).stdout)
        self.assertEqual(len(prep["scriptLayers"]), 4)
        self.assertEqual([j["id"] for j in prep["jobs"]], ["b005", "b006"])
        self.assertEqual((run_dir / "plan.json").read_text(encoding="utf-8"), raw_text)
        self.assertTrue((run_dir / "source.png").is_file())
        self.assertTrue((run_dir / "references" / "b005.png").is_file())
        self.assertFalse((run_dir / "references" / "b001.png").exists(), "script layers do not get host reference crops")

        rl = run_host(["render-local", "--run", run_dir, "--jobs", "2"], self.cache)
        self.assertEqual(rl.returncode, 0, rl.stderr + rl.stdout)
        local = json.loads((run_dir / "local.json").read_text(encoding="utf-8"))
        text_png = run_dir / local["directory"] / "b003" / local["layers"]["b003"]["png"]
        with Image.open(text_png) as im:
            self.assertEqual(im.convert("RGBA").getchannel("A").getextrema(), (0, 255), "text PNG has real transparent background")

        tasks = json.loads(run_host(["tasks", "--run", run_dir], self.cache).stdout)
        self.assertEqual(tasks["remaining"], 2)
        pend = run_host(["finish", "--run", run_dir], self.cache)
        self.assertEqual(pend.returncode, 2, pend.stdout + pend.stderr)
        pend_json = json.loads(pend.stdout)
        self.assertEqual(pend_json["status"], "awaiting_host_assets")
        self.assertFalse((run_dir / "result.json").exists())

        ratio_bad = Image.new("RGBA", (72, 80), (10, 20, 30, 255))
        ratio_bad.putpixel((5, 5), (0, 0, 0, 0))
        ratio_bad.save(run_dir / "incoming" / "ratio_bad.png")
        opaque = Image.new("RGBA", (70, 80), (10, 20, 30, 255))
        opaque.save(run_dir / "incoming" / "opaque.png")
        transparent = Image.new("RGBA", (70, 80), (10, 20, 30, 0))
        transparent.save(run_dir / "incoming" / "transparent.png")
        near_ok = Image.new("RGBA", (71, 80), (0, 0, 0, 0))
        ImageDraw.Draw(near_ok).rounded_rectangle([8, 8, 63, 72], radius=10, fill=(200, 60, 40, 255))
        near_ok.save(run_dir / "incoming" / "near_ok.png")

        svg_text = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 56 56" width="56" height="56"><polygon points="28,2 54,28 28,54 2,28" fill="#F59E0B"/></svg>'
        bad_batches = [
            [{"id": "b006", "file": "incoming/ratio_bad.png"}],
            [{"id": "b006", "file": "incoming/opaque.png"}],
            [{"id": "b006", "file": "incoming/transparent.png"}],
            [{"id": "b999", "svg": svg_text}],
            [{"id": "b001", "svg": svg_text}],
        ]
        for i, entries in enumerate(bad_batches):
            bfile = run_dir / f"bad-batch-{i}.json"
            bfile.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
            r = run_host(["import", "--run", run_dir, "--batch", bfile], self.cache)
            self.assertNotEqual(r.returncode, 0, f"bad batch {i} must be rejected")
        self.assertFalse((run_dir / "assets" / "b006.png").exists(), "rejected imports write no partial assets")

        # Progressive recovery: import SVG first (remaining drops to 1), then 1.43%-ratio PNG (accepted within 2%).
        b_svg = run_dir / "batch-svg.json"
        b_svg.write_text(json.dumps([{"id": "b005", "svg": svg_text}]), encoding="utf-8")
        self.assertEqual(run_host(["import", "--run", run_dir, "--batch", b_svg], self.cache).returncode, 0)
        tasks_mid = json.loads(run_host(["tasks", "--run", run_dir], self.cache).stdout)
        self.assertEqual(tasks_mid["remaining"], 1)
        b_near = run_dir / "batch-near.json"
        b_near.write_text(json.dumps([{"id": "b006", "file": "incoming/near_ok.png"}]), encoding="utf-8")
        self.assertEqual(run_host(["import", "--run", run_dir, "--batch", b_near], self.cache).returncode, 0)

        fin = run_host(["finish", "--run", run_dir], self.cache)
        self.assertEqual(fin.returncode, 0, fin.stderr + fin.stdout)
        res = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res["status"], "rendered")
        self.assertEqual(res["visualReview"], "pending_host_review")

        # Re-import invalidates result.json; next finish writes a fresh result and keeps old revision dir.
        first_revision = Path(res["output"])
        b_exact = run_dir / "batch-exact.json"
        exact_img = Image.new("RGBA", (70, 80), (0, 0, 0, 0))
        ImageDraw.Draw(exact_img).rounded_rectangle([8, 8, 62, 72], radius=12, fill=(200, 60, 40, 255))
        exact_img.save(run_dir / "incoming" / "exact70.png")
        b_exact.write_text(json.dumps([{"id": "b006", "file": "incoming/exact70.png"}]), encoding="utf-8")
        self.assertEqual(run_host(["import", "--run", run_dir, "--batch", b_exact], self.cache).returncode, 0)
        self.assertFalse((run_dir / "result.json").exists(), "re-import must invalidate previous result.json")
        fin2 = run_host(["finish", "--run", run_dir], self.cache)
        self.assertEqual(fin2.returncode, 0, fin2.stderr + fin2.stdout)
        res = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertTrue(first_revision.is_dir(), "older render revision is retained")
        self.assertNotEqual(Path(res["output"]), first_revision)

        # Relative references and product layout:
        scene_path = Path(res["products"]["scene"])
        self.assertEqual(Path(res["output"]).resolve(), scene_path.parent.resolve())
        scene = json.loads(scene_path.read_text(encoding="utf-8"))
        self.assertEqual(len(scene["layers"]), 6)
        self.assertTrue((scene_path.parent / scene["source"]).is_file())
        for layer in scene["layers"]:
            self.assertFalse(Path(layer["image"]).is_absolute())
            self.assertTrue((scene_path.parent / layer["image"]).is_file(), layer["image"])
            if "svg" in layer:
                self.assertFalse(Path(layer["svg"]).is_absolute())
                self.assertTrue((scene_path.parent / layer["svg"]).is_file())
        self.assertTrue((run_dir / "assets" / "b005.svg").is_file())
        self.assertTrue((run_dir / "assets" / "b006.png").is_file())
        for key in ("preview", "pptx", "pptxReport"):
            self.assertTrue(Path(res["products"][key]).is_file(), key)

        # Unpack PPTX and inspect structure, native elements, media and relationships.
        with zipfile.ZipFile(res["products"]["pptx"]) as z:
            self.assertIsNone(z.testzip())
            names = z.namelist()
            self.assertIn("ppt/presentation.xml", names)
            slides = [n for n in names if n.startswith("ppt/slides/slide") and n.endswith(".xml")]
            media = [n for n in names if n.startswith("ppt/media/") and not n.endswith("/")]
            self.assertEqual(len(slides), 1)
            self.assertEqual(len(media), 2, "two raster layers embedded; vector/text layers are native PPTX objects")
            self.assertIn("ppt/slides/_rels/slide1.xml.rels", names)
            xml = z.read("ppt/slides/slide1.xml").decode("utf-8")
            self.assertIn("Hello", xml)
        report = json.loads(Path(res["products"]["pptxReport"]).read_text(encoding="utf-8"))
        summary = report["summary"]
        self.assertEqual(summary["layers"], 6)
        self.assertEqual(summary["textboxes"], 1)
        self.assertEqual(summary["shapes"], 2)
        self.assertEqual(summary["images"], 2)
        template = RUNTIME_DIR / "src" / "pptx-template.pptx"
        with zipfile.ZipFile(template) as tz:
            self.assertIsNone(tz.testzip())
            self.assertIn("ppt/presentation.xml", tz.namelist())

        # Vendor texture modules SHA-256 integrity (3 files).
        vendor = RUNTIME_DIR / "vendor"
        manifest = json.loads((vendor / "texture-material.json").read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["files"]), 3)
        for rel, expected_hash in manifest["files"].items():
            self.assertEqual(hashlib.sha256((vendor / rel).read_bytes()).hexdigest(), expected_hash, rel)

        # Pixel-level checks on preview vs source: background, card, clean cutout edge, diamond, size.
        with Image.open(source) as s_img, Image.open(res["products"]["preview"]) as p_img:
            src_rgb = s_img.convert("RGBA")
            self.assertTrue(src_rgb.getpixel((5, 5))[0] > 220)
            prv = p_img.convert("RGBA")
            self.assertEqual(prv.size, size)
            for coord in ((5, 5), (390, 235), (220, 56)):
                px = prv.getpixel(coord)
                self.assertTrue(all(abs(px[c] - (237, 236, 230)[c]) <= 8 for c in range(3)), f"background clean at {coord}: {px}")
            card_px = prv.getpixel((50, 58))
            self.assertTrue(abs(card_px[0] - 36) <= 10 and abs(card_px[1] - 102) <= 10 and abs(card_px[2] - 136) <= 10, card_px)
            green = prv.getpixel((252, 90))
            self.assertTrue(green[1] > 120 and green[0] < 100, green)
            diamond = prv.getpixel((358, 178))
            self.assertTrue(diamond[0] > 200 and diamond[2] < 80, diamond)
        evidence = os.environ.get("LAYER_TEST_EVIDENCE_DIR")
        if evidence:
            out = Path(evidence)
            out.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, out / "layers-source.png")
            shutil.copyfile(res["products"]["preview"], out / "layers-preview.png")

    def _start_editor(self, run_dir):
        import concurrent.futures

        extra = {} if os.name == "nt" else {"start_new_session": True}
        proc = subprocess.Popen(
            [sys.executable, "-B", "-X", "utf8", str(HOST_PATH), "editor", "--run", str(run_dir), "--port", "0"],
            env=base_env(LAYER_SKILL_CACHE=str(self.cache)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            **extra,
        )
        self.addCleanup(self._stop_editor, proc)
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            line = pool.submit(proc.stdout.readline).result(timeout=120)
        finally:
            pool.shutdown(wait=False)
        self.assertTrue(line.strip(), "editor produced no startup line")
        ready = json.loads(line)
        self.assertEqual(ready["event"], "editor_ready", ready)
        self.assertEqual(ready["verification"]["status"], "passed", ready)
        self.assertTrue(ready["url"].startswith("http://127.0.0.1:"), ready["url"])
        return proc, ready

    @staticmethod
    def _stop_editor(proc):
        terminate_test_process(proc)
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass

    def _editor_request(self, host_port, method, path, body=None, token=None):
        conn = http.client.HTTPConnection(host_port, timeout=180)
        headers = {}
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["X-Editor-Token"] = token
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, data
        finally:
            conn.close()

    def test_editor_api_edit_chinese_text_and_export_pptx(self):
        import io

        run_dir = self._ensure_completed_run()
        proc, ready = self._start_editor(run_dir)
        host_port = ready["url"].split("://", 1)[1]
        status, raw = self._editor_request(host_port, "GET", "/api/pages")
        self.assertEqual(status, 200)
        index = json.loads(raw.decode("utf-8"))
        token = index["token"]
        key = index["pages"][0]["key"]
        qkey = urllib.parse.quote(key)
        status, pdata = self._editor_request(host_port, "GET", f"/api/pages/{qkey}")
        self.assertEqual(status, 200)
        packet = json.loads(pdata.decode("utf-8"))
        item = next(i for i in packet["state"]["items"] if i["id"] == "b003")
        original_x = item["x"]

        bad_status, _ = self._editor_request(
            host_port, "PUT", f"/api/pages/{qkey}/draft",
            body={"revision": packet["revision"], "operations": [{"op": "set_layout", "layer": "b003", "x": 1}]},
            token="wrong-token",
        )
        self.assertEqual(bad_status, 403)

        ops = [
            {"op": "set_text", "layer": "b003", "slot": 0, "value": "春日"},
            {"op": "set_layout", "layer": "b003", "x": original_x + 12, "y": item["y"]},
        ]
        status, saved = self._editor_request(
            host_port, "PUT", f"/api/pages/{qkey}/draft",
            body={"revision": packet["revision"], "operations": ops}, token=token,
        )
        self.assertEqual(status, 200, saved)
        status, pptx_bytes = self._editor_request(host_port, "GET", "/api/export/pptx")
        self.assertEqual(status, 200, pptx_bytes[:300])
        with zipfile.ZipFile(io.BytesIO(pptx_bytes)) as z:
            self.assertIsNone(z.testzip())
            xml = z.read("ppt/slides/slide1.xml").decode("utf-8")
            self.assertIn("春日", xml, "Chinese text edited in editor must round-trip into exported PPTX")
        self._stop_editor(proc)
        proc._cleanup_done = True
        import socket
        port_num = int(host_port.split(":")[-1])
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port_num), timeout=2).close()

    @unittest.skipIf(find_chrome() is None, "Chrome or Edge required for editor browser UI test")
    def test_editor_browser_ui_edit_position_and_export(self):
        run_dir = self._ensure_completed_run()
        proc, ready = self._start_editor(run_dir)
        self.addCleanup(self._stop_editor, proc)
        host_port = ready["url"].split("://", 1)[1]
        _, pdata = self._editor_request(host_port, "GET", "/api/pages")
        index = json.loads(pdata.decode("utf-8"))
        key = index["pages"][0]["key"]
        _, p_raw = self._editor_request(host_port, "GET", f"/api/pages/{urllib.parse.quote(key)}")
        before_item = next(i for i in json.loads(p_raw.decode("utf-8"))["state"]["items"] if i["id"] == "b003")

        node_script = self.sandbox / "editor_cdp_ui.mjs"
        template = """
import { spawn } from 'node:child_process';
import { readFileSync, existsSync, mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const cleanupHelper = await import(pathToFileURL(process.argv[5]).href);
const chromePath = process.argv[2];
const targetUrl = process.argv[3];
const downloadDir = process.argv[4];
const profile = mkdtempSync(path.join(tmpdir(), 'layers-editor-chrome-'));
const args = ['--headless=new', '--remote-debugging-port=0', '--remote-allow-origins=*', '--no-proxy-server',
  '--no-first-run', '--no-default-browser-check', '--disable-gpu', '--window-size=1500,1000', `--user-data-dir=${profile}`, targetUrl];
if (process.platform !== 'win32' && typeof process.getuid === 'function' && process.getuid() === 0) args.unshift('--no-sandbox');
const chrome = spawn(chromePath, args, { stdio: 'ignore' });
let result;
let ws;
try {
  let wsUrl = null;
  const portFile = path.join(profile, 'DevToolsActivePort');
  for (let i = 0; i < 100 && !wsUrl; i++) {
    if (existsSync(portFile)) {
      const port = readFileSync(portFile, 'utf8').split(/\\r?\\n/)[0].trim();
      if (port) {
        try {
          const list = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
          const page = list.find(t => t.type === 'page' && t.url.startsWith('http'));
          if (page) wsUrl = page.webSocketDebuggerUrl;
        } catch {}
      }
    }
    if (!wsUrl) await new Promise(r => setTimeout(r, 100));
  }
  if (!wsUrl) throw new Error('Chrome CDP endpoint did not become ready');
  ws = new WebSocket(wsUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  let seq = 0; const pending = new Map(); const exceptions = [];
  ws.onmessage = e => {
    const m = JSON.parse(e.data);
    if (m.id && pending.has(m.id)) {
      const p = pending.get(m.id); pending.delete(m.id);
      m.error ? p.reject(new Error(JSON.stringify(m.error))) : p.resolve(m.result);
    } else if (m.method === 'Runtime.exceptionThrown') {
      exceptions.push(m.params.exceptionDetails?.exception?.description || m.params.exceptionDetails?.text);
    }
  };
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++seq; pending.set(id, {resolve, reject}); ws.send(JSON.stringify({id, method, params}));
  });
  const evalJs = async expr => {
    const r = await send('Runtime.evaluate', {expression: expr, returnByValue: true, awaitPromise: true});
    if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails).slice(0, 800));
    return r.result?.value;
  };
  await send('Runtime.enable'); await send('Page.enable');
  await send('Page.setDownloadBehavior', {behavior: 'allow', downloadPath: downloadDir});
  const until = async (expr, ms) => {
    const end = Date.now() + ms;
    while (Date.now() < end) {
      try { if (await evalJs(expr)) return true; } catch {}
      await new Promise(r => setTimeout(r, 200));
    }
    return false;
  };
  if (!await until(`document.querySelectorAll('.layer-row[data-id]').length > 0`, 30000)) throw new Error('layer rows never rendered');
  await evalJs(`document.querySelector('.layer-row[data-id="b003"]').click(); true`);
  const readyX = await until(`document.querySelector('#position-x') && !document.querySelector('#position-x').disabled && document.querySelector('#position-x').value !== ''`, 15000);
  if (!readyX) throw new Error('position-x input never enabled');
  const oldX = Number(await evalJs(`document.querySelector('#position-x').value`));
  await evalJs(`(() => { const el = document.querySelector('#position-x'); el.focus(); el.value = String(${oldX} + 25); el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); return el.value; })()`);
  const dirtyEnabled = await evalJs(`!document.querySelector('#save').disabled`);
  await evalJs(`document.querySelector('#save').click(); true`);
  const saved = await until(`document.querySelector('#save-status')?.dataset.state === 'saved'`, 30000);
  const exportEnabled = saved ? await until(`!document.querySelector('#export').disabled`, 15000) : false;
  if (exportEnabled) await evalJs(`document.querySelector('#export').click(); true`);
  const exportedUi = exportEnabled ? await until(`document.querySelector('#export-result')?.open === true && document.querySelector('#export-result-title')?.textContent === 'PPTX exported'`, 90000) : false;
  const filePath = path.join(downloadDir, 'image-layers.pptx');
  let fileSize = 0;
  for (let i = 0; i < 60; i++) {
    try { fileSize = readFileSync(filePath).length; } catch {}
    if (fileSize > 10000) break;
    await new Promise(r => setTimeout(r, 300));
  }
  result = {ok: true, oldX, dirtyEnabled, saved, exportEnabled, exportedUi, downloadedSize: fileSize, finalX: Number(await evalJs(`document.querySelector('#position-x').value`)), exceptions};
} catch (err) {
  result = {ok: false, error: err.message};
}
const cleanupResult = await cleanupHelper.closeBrowserProcess(chrome);
result.cleanup = cleanupResult;
try { if (ws) ws.close(); } catch {}
console.log(JSON.stringify(result));
setTimeout(() => process.exit(result.ok && cleanupResult.ok ? 0 : 1), 30);
"""
        node_script.write_text(template, encoding="utf-8")
        download_dir = self.sandbox / "ui-downloads"
        download_dir.mkdir(exist_ok=True)
        proc_node = subprocess.run(
            ["node", str(node_script), find_chrome(), ready["url"] + "/", str(download_dir),
             str(TESTS_DIR / "browser_cleanup.mjs")],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=220,
            env=base_env(LAYER_SKILL_CACHE=str(self.cache)), check=False,
        )
        line = [ln for ln in proc_node.stdout.splitlines() if ln.strip().startswith("{")]
        self.assertTrue(line, proc_node.stdout + proc_node.stderr)
        result = json.loads(line[-1])
        self.assertEqual(proc_node.returncode, 0, result)
        self.assertTrue(result.get("ok"), result)
        cleanup = result.get("cleanup") or {}
        self.assertTrue(cleanup.get("ok"), result)
        self.assertTrue(cleanup.get("browser_exited"), result)
        self.assertEqual(result.get("exceptions"), [], result)
        self.assertTrue(result.get("dirtyEnabled"), result)
        self.assertTrue(result.get("saved"), result)
        self.assertTrue(result.get("exportEnabled"), result)
        self.assertGreater(result.get("downloadedSize", 0), 10000, result)
        self.assertAlmostEqual(result["oldX"] + 25, result["finalX"], places=1)

        downloaded_pptx = download_dir / "image-layers.pptx"
        with zipfile.ZipFile(downloaded_pptx) as z:
            self.assertIsNone(z.testzip())
            self.assertIn("ppt/slides/slide1.xml", z.namelist())
            self.assertIn("ppt/presentation.xml", z.namelist())

        _, after_raw = self._editor_request(host_port, "GET", f"/api/pages/{urllib.parse.quote(key)}")
        after_item = next(i for i in json.loads(after_raw.decode("utf-8"))["state"]["items"] if i["id"] == "b003")
        self.assertAlmostEqual(after_item["x"], before_item["x"] + 25, delta=1.0)


class _LayersFakeProc:
    def __init__(self, pid=62001, alive=True, returncode=0, wait_timeouts=False):
        self.pid = pid
        self.alive = alive
        self.returncode = returncode
        self.wait_timeouts = wait_timeouts
        self.kills = 0
        self.signals = []
        self.wait_calls = 0

    def poll(self):
        return None if self.alive else self.returncode

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self.alive and self.wait_timeouts:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        if self.alive:
            self.alive = False
        return self.returncode

    def kill(self):
        self.kills += 1
        self.alive = False

    def send_signal(self, sig):
        self.signals.append(sig)


class _FakeRunResult:
    def __init__(self, returncode):
        self.returncode = returncode


class LayersProcessCleanupTests(unittest.TestCase):
    """Taskkill return codes and tree confirmation with isolated doubles."""

    def test_taskkill_failure_then_root_exit_is_unconfirmed_without_extra_signal(self):
        proc = _LayersFakeProc(pid=62001, alive=True, returncode=1)
        with patch.object(
            sys.modules[__name__].subprocess, "run",
            return_value=_FakeRunResult(1),
        ) as run_mock:
            with self.assertRaises(RuntimeError) as ctx:
                terminate_test_process(proc, grace=0.1, windows=True)
        message = str(ctx.exception).lower()
        self.assertIn("unconfirmed", message)
        self.assertIn("descendants were not verified", message)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(proc.wait_calls, 1)
        self.assertEqual(proc.kills, 0, "root exit must not trigger a stale-PID kill")
        self.assertFalse(getattr(proc, "_tree_cleanup_confirmed", False))

    def test_already_exited_layers_process_is_unconfirmed_without_taskkill(self):
        proc = _LayersFakeProc(pid=62002, alive=False, returncode=1)
        with patch.object(
            sys.modules[__name__].subprocess, "run",
            side_effect=AssertionError("stale PID must not reach taskkill"),
        ) as run_mock:
            with self.assertRaises(RuntimeError) as ctx:
                terminate_test_process(proc, grace=0.1, windows=True)
        message = str(ctx.exception).lower()
        self.assertIn("already exited", message)
        self.assertIn("unconfirmed", message)
        self.assertEqual(run_mock.call_count, 0)
        self.assertEqual(proc.wait_calls, 0)
        self.assertEqual(proc.kills, 0)

    def test_confirmed_taskkill_and_exit_is_idempotent(self):
        proc = _LayersFakeProc(pid=62003, alive=True, returncode=0)
        with patch.object(
            sys.modules[__name__].subprocess, "run",
            return_value=_FakeRunResult(0),
        ) as run_mock:
            terminate_test_process(proc, grace=0.1, windows=True)
            terminate_test_process(proc, grace=0.1, windows=True)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(proc.wait_calls, 1)
        self.assertTrue(proc._tree_cleanup_confirmed)

    def test_all_taskkill_failures_and_owned_handle_exit_are_unconfirmed(self):
        proc = _LayersFakeProc(pid=62004, alive=True, returncode=1, wait_timeouts=True)
        with patch.object(
            sys.modules[__name__].subprocess, "run",
            return_value=_FakeRunResult(1),
        ) as run_mock:
            with self.assertRaises(RuntimeError) as ctx:
                terminate_test_process(proc, grace=0.1, windows=True)
        message = str(ctx.exception).lower()
        self.assertIn("unconfirmed", message)
        self.assertIn("descendants were not verified", message)
        self.assertEqual(run_mock.call_count, 2)
        self.assertEqual(proc.kills, 1, "owned handle fallback may reclaim only the root")
        self.assertFalse(getattr(proc, "_tree_cleanup_confirmed", False))

    def test_second_taskkill_success_confirms_tree_after_fallback(self):
        proc = _LayersFakeProc(pid=62005, alive=True, returncode=0, wait_timeouts=True)
        results = [_FakeRunResult(1), _FakeRunResult(0)]
        with patch.object(
            sys.modules[__name__].subprocess, "run", side_effect=results,
        ) as run_mock:
            terminate_test_process(proc, grace=0.1, windows=True)
        self.assertEqual(run_mock.call_count, 2)
        self.assertEqual(proc.kills, 1)
        self.assertTrue(proc._tree_cleanup_confirmed)


class LayersBrowserCleanupHelperTests(unittest.TestCase):
    def test_close_browser_process_failure_branches_with_doubles(self):
        helper = TESTS_DIR / "browser_cleanup.mjs"
        script = r"""
import { pathToFileURL } from 'node:url';
const helperUrl = pathToFileURL(HELPER_PATH).href;
const mod = await import(helperUrl);
const output = [];
function makeChrome(pid, options = {}) {
  const listeners = [];
  const chrome = {
    pid, exitCode: options.exited ? 0 : null, signalCode: null, kills: 0,
    once(event, cb) { if (event === 'exit') listeners.push(cb); },
    kill() {
      chrome.kills += 1;
      if (options.killExits) {
        chrome.exitCode = 0;
        for (const cb of listeners) cb(0, null);
      }
    },
    _exit(code = 0) {
      chrome.exitCode = code;
      for (const cb of listeners) cb(code, null);
    },
  };
  return chrome;
}
{
  let chrome;
  const calls = [];
  const spawnSync = (cmd, args) => { calls.push([cmd, ...args]); chrome._exit(0); return { status: 0 }; };
  chrome = makeChrome(70001);
  const result = await mod.closeBrowserProcess(chrome, {
    platform: 'win32', spawnSync, wait: async () => {}, timeoutMs: 5, pollMs: 1,
  });
  output.push({name: 'ok', result, calls});
}
{
  let chrome;
  const calls = [];
  const spawnSync = (cmd, args) => { calls.push([cmd, ...args]); chrome._exit(1); return { status: 1 }; };
  chrome = makeChrome(70002);
  const result = await mod.closeBrowserProcess(chrome, {
    platform: 'win32', spawnSync, wait: async () => {}, timeoutMs: 5, pollMs: 1,
  });
  output.push({name: 'taskkill-failed', result, calls});
}
{
  const calls = [];
  const spawnSync = (cmd, args) => { calls.push([cmd, ...args]); return { status: 0 }; };
  const chrome = makeChrome(70003);
  let clock = 0;
  const result = await mod.closeBrowserProcess(chrome, {
    platform: 'win32', spawnSync, wait: async () => { clock += 10; },
    now: () => clock, timeoutMs: 5, pollMs: 1,
  });
  output.push({name: 'never-exit', result, calls, kills: chrome.kills});
}
{
  const chrome = makeChrome(70004, {exited: true});
  let called = 0;
  const result = await mod.closeBrowserProcess(chrome, {
    platform: 'win32', spawnSync: () => { called += 1; return { status: 0 }; },
    wait: async () => {}, timeoutMs: 5,
  });
  output.push({name: 'already-exited', result, called});
}
{
  let chrome;
  const spawnSync = () => { chrome._exit(0); throw new Error('taskkill unavailable'); };
  chrome = makeChrome(70005);
  const result = await mod.closeBrowserProcess(chrome, {
    platform: 'win32', spawnSync, wait: async () => {}, timeoutMs: 5,
  });
  output.push({name: 'taskkill-error', result});
}
console.log(JSON.stringify(output));
""".replace("HELPER_PATH", json.dumps(str(helper)))
        with tempfile.TemporaryDirectory(prefix="layers-cleanup-helper-") as tmp:
            script_path = Path(tmp) / "cleanup-helper-test.mjs"
            script_path.write_text(script, encoding="utf-8")
            proc = subprocess.run(
                ["node", str(script_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False,
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rows = {row["name"]: row for row in json.loads(proc.stdout.strip().splitlines()[-1])}
        self.assertTrue(rows["ok"]["result"]["ok"], rows["ok"])
        self.assertTrue(rows["ok"]["result"]["browser_exited"], rows["ok"])
        self.assertEqual(rows["ok"]["calls"], [["taskkill", "/PID", "70001", "/T", "/F"]])
        self.assertFalse(rows["taskkill-failed"]["result"]["ok"], rows["taskkill-failed"])
        self.assertEqual(rows["taskkill-failed"]["result"]["taskkill_status"], 1)
        self.assertFalse(rows["never-exit"]["result"]["ok"], rows["never-exit"])
        self.assertFalse(rows["never-exit"]["result"]["browser_exited"], rows["never-exit"])
        self.assertEqual(rows["never-exit"]["result"]["taskkill_status"], 0)
        self.assertTrue(rows["already-exited"]["result"]["ok"], rows["already-exited"])
        self.assertEqual(rows["already-exited"]["called"], 0)
        self.assertFalse(rows["taskkill-error"]["result"]["ok"], rows["taskkill-error"])
        self.assertIn("taskkill unavailable", rows["taskkill-error"]["result"].get("error", ""))
