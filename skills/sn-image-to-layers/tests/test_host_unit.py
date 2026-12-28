"""Offline unit tests for Layers host.py bootstrap. Do not require a prepared cache or network."""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
LAYERS_DIR = TESTS_DIR.parent
HOST_PATH = LAYERS_DIR / "scripts" / "host.py"
PLANNING_MD = LAYERS_DIR / "references" / "planning.md"


def load_host_module():
    spec = importlib.util.spec_from_file_location("layers_host_module", HOST_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def clean_env(**overrides):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("SN_", "SENSENOVA_"))}
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    for k, v in overrides.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = str(v)
    return env


def run_host(args, cache_dir, extra_env=None, cwd=None, timeout=120):
    env = clean_env(LAYER_SKILL_CACHE=str(cache_dir), **(extra_env or {}))
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(HOST_PATH), *[str(a) for a in args]],
        env=env, cwd=str(cwd or tempfile.gettempdir()),
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False,
    )


def probe_lock_nonblocking(lock_path):
    code = (
        "import os, sys\n"
        "f = open(sys.argv[1], 'r+b')\n"
        "try:\n"
        "    if os.name == 'nt':\n"
        "        import msvcrt; f.seek(0); msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)\n"
        "    else:\n"
        "        import fcntl; fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "except OSError:\n"
        "    sys.exit(1)\n"
        "sys.exit(0)\n"
    )
    return subprocess.run([sys.executable, "-c", code, str(lock_path)], check=False).returncode == 0


class CacheKeyAndResolverTests(unittest.TestCase):
    def test_cache_key_covers_layout_abi_interpreter_and_inputs(self):
        host = load_host_module()
        with tempfile.TemporaryDirectory() as tmp:
            base1, py1 = host.cache_paths(Path(tmp), "abi-1")
            base2, _ = host.cache_paths(Path(tmp), "abi-2")
            self.assertNotEqual(base1, base2, "Node ABI must change the cache key")
            self.assertTrue(base1.name.startswith("v2-"))
            self.assertIn("python.exe" if os.name == "nt" else "python", py1.name)
            with patch.object(sys, "executable", str(Path(sys.executable).absolute()) + ".other"):
                base3, _ = host.cache_paths(Path(tmp), "abi-1")
            self.assertNotEqual(base1, base3, "Launcher interpreter path must change cache key")
            with patch.object(sys, "version_info", (3, 11, 9, "final", 0)):
                base_other_version, _ = host.cache_paths(Path(tmp), "abi-1")
            self.assertNotEqual(base1, base_other_version, "Interpreter version must change cache key")
        # Lockfile and requirements digests feed into payload; verify key differs if requirement bytes differ.
        original_read_bytes = Path.read_bytes
        target_req = host.REQUIREMENTS.resolve()

        def fake_read_bytes(self_path):
            if self_path.resolve() == target_req:
                return original_read_bytes(self_path) + b"\n# changed\n"
            return original_read_bytes(self_path)

        with patch.object(Path, "read_bytes", fake_read_bytes):
            with tempfile.TemporaryDirectory() as tmp2:
                base_changed, _ = host.cache_paths(Path(tmp2), "abi-1")
        with tempfile.TemporaryDirectory() as tmp3:
            base_normal, _ = host.cache_paths(Path(tmp3), "abi-1")
        self.assertNotEqual(base_changed.name, base_normal.name)

    @unittest.skipIf(os.name != "nt", "Windows npm resolution check")
    def test_resolve_npm_prefers_cmd_over_extensionless_shim(self):
        host = load_host_module()
        fake_shim = "C:/tools/nodejs/npm"
        fake_cmd = "C:/Program Files/nodejs/npm.cmd"

        def which(name):
            if name == "npm.cmd":
                return fake_cmd
            if name == "npm":
                return fake_shim
            return None

        with patch("shutil.which", side_effect=which):
            self.assertEqual(host.resolve_npm("C:/Program Files/nodejs/node.exe"), fake_cmd)

        def only_shim(name):
            return fake_shim if name == "npm" else None

        with patch("shutil.which", side_effect=only_shim):
            self.assertIsNone(host.resolve_npm("C:/Program Files/nodejs/node.exe"), "must not return non-executable POSIX npm shim on Windows")


class OfflineCliTests(unittest.TestCase):
    def test_legacy_interpreter_txt_is_never_executed(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            cache.mkdir()
            # An empty non-executable file would crash os.execv with WinError 193 if legacy code ran it.
            bogus_exe = cache / "not-a-python.exe"
            bogus_exe.write_bytes(b"MZ-not-really-an-executable")
            pref = cache / "interpreter.txt"
            pref.write_text(str(bogus_exe), encoding="utf-8")
            result = run_host(["plan-prompt"], cache)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(pref.is_file(), "legacy preference file kept for rollback reference")

    def test_plan_prompt_utf8_exact_bytes_even_with_gbk_stdio(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = clean_env(LAYER_SKILL_CACHE=str(Path(tmp) / "cache"), PYTHONIOENCODING="gbk", PYTHONUTF8="0")
            result = subprocess.run(
                [sys.executable, "-B", str(HOST_PATH), "plan-prompt"],
                env=env, capture_output=True, timeout=30, check=False,
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, PLANNING_MD.read_bytes())
            self.assertIn("background_script", result.stdout.decode("utf-8"))

    def test_doctor_reports_missing_without_installing_or_needing_key(self):
        with tempfile.TemporaryDirectory(prefix="layers doctor 缓存-") as tmp:
            cache = Path(tmp) / "fresh cache"
            result = run_host(["doctor"], cache, cwd=Path(tmp).parent)
            data = json.loads(result.stdout)
            names = {c["check"] for c in data["checks"]}
            self.assertTrue({"python", "node", "npm", "uv", "cache", "dependencies"}.issubset(names))
            self.assertFalse(data["cache_ready"])
            self.assertFalse(data["ready"])
            self.assertEqual(result.returncode, 1)
            self.assertEqual(data["status"], "missing")
            self.assertTrue(data["next"])
            self.assertEqual(list(cache.rglob("venv")), [], "doctor must not create a venv")
            self.assertEqual(list(cache.rglob("node_modules")), [], "doctor must not install node_modules")

    def test_doctor_ready_cache_without_uv_or_npm_still_exits_zero(self):
        import contextlib
        import io

        host = load_host_module()
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            out = io.StringIO()
            with (
                contextlib.redirect_stdout(out),
                patch.object(host, "resolve_npm", return_value=None),
                patch.object(host, "resolve_uv", return_value=None),
                patch.object(host, "probe_node", return_value=("v22.16.0", 22, "127")),
                patch.object(host, "runtime_status", return_value=(True, "dependencies verified")),
                patch.object(host, "cache_paths", return_value=(cache / "v2-test", cache / "v2-test" / "python")),
            ):
                rc = host.doctor(cache, "C:/fake/node.exe")
            payload = json.loads(out.getvalue())
            self.assertEqual(rc, 0, "ready offline cache must stay runnable even without npm/uv on PATH")
            self.assertTrue(payload["cache_ready"])
            self.assertFalse(payload["install_tools_ready"])
            self.assertIn("offline reuse", payload["next"])

    def test_uninstalled_command_fails_cleanly_without_traceback_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            run_dir = Path(tmp) / "missing-run"
            result = run_host(["tasks", "--run", str(run_dir)], cache)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Traceback (most recent call last)", result.stdout + result.stderr)

    def test_exclusive_lock_blocks_other_process_and_releases_on_exception(self):
        host = load_host_module()
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "state.lock"
            with host.exclusive_lock(lock_path, timeout=5):
                self.assertFalse(probe_lock_nonblocking(lock_path), "second process must not acquire held lock")
            self.assertTrue(probe_lock_nonblocking(lock_path), "lock released on normal exit")
            try:
                with host.exclusive_lock(lock_path, timeout=5):
                    raise RuntimeError("simulated crash inside lock")
            except RuntimeError:
                pass
            self.assertTrue(probe_lock_nonblocking(lock_path), "lock released after exception")

    def test_setup_without_uv_fails_and_leaves_no_ready_flag_or_stale_lock(self):
        host = load_host_module()
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            argv = ["host.py", "setup"]
            real_which = shutil.which

            def fake_which(name):
                if name in ("uv", "uv.exe"):
                    return None
                return real_which(name)

            with patch.object(sys, "argv", argv), patch.dict(os.environ, {"LAYER_SKILL_CACHE": str(cache)}), patch("shutil.which", side_effect=fake_which):
                with self.assertRaises(SystemExit) as ctx:
                    host.main()
            self.assertIsNotNone(ctx.exception.code)
            self.assertFalse(list(cache.glob("*/ready")))
            # No lock is still held by this process.
            lock_files = list(cache.glob("*.setup.lock"))
            for lock in lock_files:
                self.assertTrue(probe_lock_nonblocking(lock))


class SetupReadyMarkerSafetyTests(unittest.TestCase):
    """Ready-marker safety under lock contention and setup failures.

    A process that never acquired the setup lock must never remove or rewrite
    the ready marker; a failure inside the lock must leave the cache in a
    retryable not-ready state without stale or temporary markers.
    """

    def _make_cache_with_ready(self, tmp: Path):
        host = load_host_module()
        cache = tmp / "cache"
        base, python = host.cache_paths(cache, "127")
        base.mkdir(parents=True, exist_ok=True)
        ready = base / "ready"
        ready.write_text('{"layout": 2, "note": "someone-else"}', encoding="utf-8")
        os.utime(ready, (1_600_000_000, 1_600_000_000))
        return host, cache, base, python, ready

    def _run_failing_setup(self, host, cache, base, python, lock_behavior):
        node = "C:/fake/node.exe"

        def fake_lock(lock_path, timeout=1800):
            if lock_behavior == "timeout":
                raise TimeoutError(f"Timed out waiting for setup lock {lock_path}")
            if lock_behavior == "open-failed":
                raise OSError("cannot open lock file")
            if lock_behavior == "publish-then-fail":

                class WaiterLock:
                    def __enter__(self):
                        return None

                    def __exit__(self, *_exc):
                        marker = base / "ready"
                        marker.write_text('{"layout": 2, "note": "waiter"}', encoding="utf-8")
                        os.utime(marker, (1_700_000_000, 1_700_000_000))
                        return False

                return WaiterLock()
            return host.__dict__["exclusive_lock_orig"](lock_path, timeout)

        with (
            patch.object(host, "exclusive_lock", fake_lock),
            patch.object(host, "runtime_status", return_value=(False, "forced rebuild path")),
            patch.object(host, "resolve_uv", return_value="fake-uv"),
            patch.object(host, "resolve_npm", return_value="fake-npm.cmd"),
            patch.object(host, "run_checked", side_effect=RuntimeError("install step failed")),
        ):
            with self.assertRaises(SystemExit) as ctx:
                host.setup_runtime(cache, node, base, python, 22)
        return ctx.exception

    def test_lock_timeout_never_touches_ready_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            host, cache, base, python, ready = self._make_cache_with_ready(Path(tmp))
            host.__dict__["exclusive_lock_orig"] = host.exclusive_lock
            expected = (ready.read_bytes(), ready.stat().st_mtime_ns)
            exc = self._run_failing_setup(host, cache, base, python, "timeout")
            self.assertIn("Timed out waiting for setup lock", str(exc))
            self.assertEqual((ready.read_bytes(), ready.stat().st_mtime_ns), expected)
            # Check existence BEFORE any non-blocking probe: probing a missing
            # lock file must not raise from a child process.
            lock = base.parent / f".{base.name}.setup.lock"
            if lock.exists():
                self.assertTrue(probe_lock_nonblocking(lock), "existing lock must be released")

    def test_lock_open_failure_never_touches_ready_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            host, cache, base, python, ready = self._make_cache_with_ready(Path(tmp))
            host.__dict__["exclusive_lock_orig"] = host.exclusive_lock
            expected = (ready.read_bytes(), ready.stat().st_mtime_ns)
            exc = self._run_failing_setup(host, cache, base, python, "open-failed")
            self.assertIn("cannot open lock file", str(exc))
            self.assertEqual((ready.read_bytes(), ready.stat().st_mtime_ns), expected)

    def test_waiter_marker_published_at_release_survives_setup_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            host, cache, base, python, ready = self._make_cache_with_ready(Path(tmp))
            host.__dict__["exclusive_lock_orig"] = host.exclusive_lock
            self._run_failing_setup(host, cache, base, python, "publish-then-fail")
            self.assertEqual(
                (ready.read_bytes(), ready.stat().st_mtime_ns),
                (b'{"layout": 2, "note": "waiter"}', 1_700_000_000_000_000_000),
                "marker published by the waiter after lock release must not be deleted by our failure handler",
            )

    def test_failed_rebuild_inside_lock_leaves_retryable_not_ready_state(self):
        host = load_host_module()
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            base, python = host.cache_paths(cache, "127")
            base.mkdir(parents=True, exist_ok=True)
            (base / "ready").write_text('{"layout": 2, "note": "stale"}', encoding="utf-8")
            with (
                patch.object(host, "runtime_status", return_value=(False, "deps broken")),
                patch.object(host, "resolve_uv", return_value="fake-uv"),
                patch.object(host, "resolve_npm", return_value="fake-npm.cmd"),
                patch.object(host, "run_checked", side_effect=RuntimeError("install step failed")),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    host.setup_runtime(cache, "C:/fake/node.exe", base, python, 22)
            self.assertIn("install step failed", str(ctx.exception))
            self.assertFalse((base / "ready").exists(), "confirmed rebuild removes the stale marker and failure must not resurrect it")
            self.assertEqual(list(base.glob(".ready-*.tmp")), [], "no temporary marker may survive a failed publish")
            lock = cache / f".{base.name}.setup.lock"
            self.assertTrue(probe_lock_nonblocking(lock), "lock must be released after failure")

    def test_ready_cache_is_reused_without_touching_lock_or_marker(self):
        host = load_host_module()
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            base, python = host.cache_paths(cache, "127")
            base.mkdir(parents=True, exist_ok=True)
            ready = base / "ready"
            ready.write_text('{"layout": 2, "note": "good"}', encoding="utf-8")
            expected = (ready.read_bytes(), ready.stat().st_mtime_ns)
            lock_mock = unittest.mock.MagicMock()
            with (
                patch.object(host, "exclusive_lock", lock_mock),
                patch.object(host, "runtime_status", return_value=(True, "dependencies verified")),
            ):
                rc = host.setup_runtime(cache, "C:/fake/node.exe", base, python, 22)
            self.assertEqual(rc, 0)
            lock_mock.assert_not_called()
            self.assertEqual((ready.read_bytes(), ready.stat().st_mtime_ns), expected)

    def _run_marker_publish(self, host, cache, base, python, *, fault=None):
        """Drive setup_runtime to the marker publish stage with a fault."""
        hits = []

        def run_with(patches):
            with contextlib.ExitStack() as stack:
                for item in patches:
                    stack.enter_context(item)
                try:
                    rc = host.setup_runtime(cache, "C:/fake/node.exe", base, python, 22)
                except SystemExit as exc:
                    return f"failed: {exc}"
                return rc

        base_patches = [
            patch.object(host, "runtime_status", return_value=(False, "forced rebuild")),
            patch.object(host, "resolve_uv", return_value="fake-uv"),
            patch.object(host, "resolve_npm", return_value="fake-npm.cmd"),
            patch.object(host, "run_checked", return_value=None),
            patch.object(host, "verify_python_deps", return_value=(True, "ok")),
            patch.object(host, "verify_node_deps", return_value=(True, "ok")),
        ]
        if fault == "fsync":
            def failing_fsync(fd):
                hits.append(("fsync", fd))
                raise OSError("simulated disk full during marker write")

            base_patches.append(patch.object(host.os, "fsync", side_effect=failing_fsync))
        elif fault == "replace":
            def failing_replace(src, dst):
                hits.append(("replace", str(src), str(dst)))
                raise OSError("simulated final replace failure")

            base_patches.append(patch.object(host.os, "replace", side_effect=failing_replace))
        result = run_with(base_patches)
        return result, hits

    def _assert_publish_failure_cleanup(self, fault):
        host = load_host_module()
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            base, python = host.cache_paths(cache, "127")
            base.mkdir(parents=True, exist_ok=True)
            foreign = base / ".ready-99999-foreign.tmp"
            foreign.write_bytes(b"foreign-temp-marker")
            os.utime(foreign, (1_600_000_000, 1_600_000_000))
            foreign_snapshot = (foreign.read_bytes(), foreign.stat().st_mtime_ns)

            result, hits = self._run_marker_publish(host, cache, base, python, fault=fault)
            self.assertIsInstance(result, str, result)
            self.assertIn("Layer runtime setup failed", result)
            self.assertTrue(hits, f"{fault} fault point must have been hit")
            self.assertFalse((base / "ready").exists(), "a failed publish must not leave a ready marker")
            own_temps = [p.name for p in base.glob(".ready-*.tmp") if p != foreign]
            self.assertEqual(own_temps, [], "only this save's own temporary marker must be cleaned")
            self.assertEqual((foreign.read_bytes(), foreign.stat().st_mtime_ns), foreign_snapshot,
                             "another writer's temporary marker must stay untouched")
            lock = cache / f".{base.name}.setup.lock"
            self.assertTrue(lock.exists())
            self.assertTrue(probe_lock_nonblocking(lock), "lock must be released after the failure")

            retry, _ = self._run_marker_publish(host, cache, base, python)
            self.assertEqual(retry, 0, retry)
            self.assertTrue((base / "ready").is_file(), "next setup must succeed and publish ready")
            self.assertEqual((foreign.read_bytes(), foreign.stat().st_mtime_ns), foreign_snapshot)

    def test_marker_temp_write_failure_cleans_up_and_next_setup_succeeds(self):
        self._assert_publish_failure_cleanup("fsync")

    def test_final_replace_failure_cleans_up_and_next_setup_succeeds(self):
        self._assert_publish_failure_cleanup("replace")
