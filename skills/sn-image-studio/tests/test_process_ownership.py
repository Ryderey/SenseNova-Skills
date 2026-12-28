"""Process ownership and teardown safety for Studio test fixtures.

Simulation tests intercept signal sending so the group-kill guard can be
verified without a POSIX machine; real-process tests cover the Windows tree
walk, bystander survival and Studio fixture cleanup paths.
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
STUDIO_DIR = TESTS_DIR.parent
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(STUDIO_DIR / "scripts"))

import studio as studio_module  # noqa: E402
import support_fixtures as support_module  # noqa: E402
from support_fixtures import (  # noqa: E402
    _SIGKILL,
    Browser,
    ProcessTreeUnconfirmedError,
    ServiceHandle,
    StudioServerProcess,
    clean_env,
    terminate_cross_launcher_process,
    terminate_process_tree,
)


class FakeProc:
    def __init__(self, pid=43210, alive=True, wait_times_out=False):
        self.pid = pid
        self.returncode = 0
        self._alive = alive
        self._wait_times_out = wait_times_out
        self.signals = []
        self.killed = False
        self.wait_calls = 0

    def poll(self):
        return None if self._alive else 0

    def send_signal(self, sig):
        self.signals.append(sig)

    def kill(self):
        self.killed = True
        self._alive = False

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self._wait_times_out and self.wait_calls == 1:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        self._alive = False
        return 0


class StubbornProc(FakeProc):
    """A fake process whose waits always time out until kill_releases is set."""

    def __init__(self, pid=43210, *, kill_releases=False):
        super().__init__(pid=pid, alive=True)
        self.kill_releases = kill_releases
        self.kill_calls = 0

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self._alive:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        return 0

    def kill(self):
        self.kill_calls += 1
        self.killed = True
        if self.kill_releases:
            self._alive = False


@unittest.skipIf(os.name == "nt", "POSIX signal-routing simulation")
class PosixSignalRoutingTests(unittest.TestCase):
    def _terminate(self, proc, *, pgid, grace=1.0):
        with (
            patch("support_fixtures.os.getpgid", return_value=pgid),
            patch("support_fixtures.os.killpg") as killpg,
        ):
            terminate_process_tree(proc, grace=grace)
            return killpg

    def test_child_in_inherited_group_only_signals_direct_handle(self):
        proc = FakeProc(pid=os.getpgrp() + 7)
        killpg = self._terminate(proc, pgid=os.getpgrp())
        killpg.assert_not_called()
        self.assertEqual(proc.signals, [signal.SIGTERM])
        self.assertFalse(proc.killed)

    def test_own_group_child_gets_group_terminate_and_reap(self):
        proc = FakeProc(pid=43210)
        killpg = self._terminate(proc, pgid=43210)
        killpg.assert_called_once_with(43210, signal.SIGTERM)
        self.assertEqual(proc.signals, [])
        self.assertEqual(proc.wait_calls, 1)

    def test_timeout_escalates_to_group_sigkill(self):
        proc = FakeProc(pid=43211, wait_times_out=True)
        killpg = self._terminate(proc, pgid=43211, grace=0.5)
        self.assertEqual(
            [call.args for call in killpg.call_args_list],
            [(43211, signal.SIGTERM), (43211, signal.SIGKILL)],
        )
        self.assertEqual(proc.wait_calls, 2)

    def test_foreign_group_child_only_gets_direct_handle(self):
        proc = FakeProc(pid=43212)
        killpg = self._terminate(proc, pgid=99999)
        killpg.assert_not_called()
        self.assertEqual(proc.signals, [signal.SIGTERM])

    def test_already_exited_process_is_never_signalled(self):
        proc = FakeProc(alive=False)
        with (
            patch("support_fixtures.os.getpgid", return_value=os.getpgrp()),
            patch("support_fixtures.os.killpg") as killpg,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                terminate_process_tree(proc, grace=1.0)
        self.assertIn("unconfirmed", str(ctx.exception).lower())
        self.assertIn("already exited", str(ctx.exception).lower())
        killpg.assert_not_called()
        self.assertEqual(proc.signals, [])
        self.assertEqual(proc.wait_calls, 0)

    def test_double_cleanup_is_safe(self):
        proc = FakeProc(pid=43213)
        first = self._terminate(proc, pgid=43213)
        self._terminate(proc, pgid=43213)
        self.assertEqual(first.call_count, 1)
        self.assertEqual(proc.wait_calls, 1)


@unittest.skipUnless(os.name == "nt", "Windows branch simulation and real tree walk")
class WindowsProcessTests(unittest.TestCase):
    def test_terminate_uses_taskkill_then_reaps(self):
        proc = FakeProc(pid=54323)
        with patch("support_fixtures.subprocess.run") as run_mock:
            run_mock.return_value.returncode = 0
            terminate_process_tree(proc, grace=1.0)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(proc.wait_calls, 1)
        self.assertFalse(proc.killed)

    def test_timeout_escalates_with_second_taskkill(self):
        proc = FakeProc(pid=54324, wait_times_out=True)
        with patch("support_fixtures.subprocess.run") as run_mock:
            run_mock.return_value.returncode = 0
            terminate_process_tree(proc, grace=0.5)
        self.assertEqual(run_mock.call_count, 2)
        self.assertEqual(proc.wait_calls, 2)

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, check=False,
        )
        out = (result.stdout + result.stderr).decode("utf-8", errors="replace")
        return str(pid) in out

    def test_tree_kill_removes_descendants_but_not_bystander(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "gc.pid"
            child_code = "\n".join([
                "import subprocess, sys, time",
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])",
                f"open({str(marker)!r}, 'w').write(str(gc.pid))",
                "time.sleep(300)",
            ])
            bystander = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(300)"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            root = subprocess.Popen(
                [sys.executable, "-c", child_code],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and not marker.is_file():
                    time.sleep(0.2)
                self.assertTrue(marker.is_file(), "grandchild never started")
                gc_pid = int(marker.read_text().strip())
                terminate_process_tree(root)
                self.assertIsNotNone(root.poll(), "root must exit after tree kill")
                self.assertFalse(self._pid_alive(gc_pid), "grandchild must be killed by the tree walk")
                self.assertIsNone(bystander.poll(), "independent bystander must survive the tree kill")
            finally:
                terminate_process_tree(root)
                terminate_process_tree(bystander)

    def test_studio_server_close_reopens_log_reuses_port_keeps_bystander(self):
        with tempfile.TemporaryDirectory(prefix="studio 服务进程-") as tmp:
            data_dir = Path(tmp) / "数据 目录"
            server = StudioServerProcess(data_dir, Path(tmp) / "fake.env", clean_env())
            bystander = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            port = server.port
            try:
                server.close()
            finally:
                # The bystander is reclaimed by its own creator, never by the
                # server teardown.
                text = (data_dir / "server.log").read_text(encoding="utf-8", errors="replace")
                self.assertIsInstance(text, str)
                with socket.socket() as probe_sock:
                    probe_sock.bind(("127.0.0.1", port))
                self.assertIsNone(bystander.poll(), "bystander must survive the server teardown")
                terminate_process_tree(bystander)
                self.assertIsNotNone(bystander.poll(), "bystander must be gone after its creator stops it")


class IsolatedProcessOs:
    """Recording controller for simulations.

    Every operation is recorded and answered from configured results; the
    real-OS channels are additionally patched to raise in the tests, so any
    code path that bypasses this controller fails immediately instead of
    touching the operating system with a fabricated PID.
    """

    def __init__(self, *, windows=None):
        self.windows = os.name == "nt" if windows is None else windows
        self.tree_kills = []
        self.group_signals = []
        self.start_queries = []
        self._group_result = True
        self._tree_result = True
        self._start_result = (True, 777)

    def is_windows(self):
        return self.windows

    def set_group_result(self, value):
        self._group_result = value

    def set_tree_result(self, value):
        self._tree_result = value

    def set_start_result(self, value):
        self._start_result = value

    def group_signal(self, pid, sig):
        self.group_signals.append((pid, sig))
        return self._group_result

    def tree_kill(self, pid):
        self.tree_kills.append(pid)
        return self._tree_result

    def process_start_identity(self, pid):
        self.start_queries.append(pid)
        return self._start_result() if callable(self._start_result) else self._start_result


class FixtureProcessIdentityTests(unittest.TestCase):
    def test_posix_without_procfs_matches_production_ps_fallback(self):
        with (
            patch.object(studio_module, "_procfs_start_identity", return_value=("unavailable", None)),
            patch.object(studio_module, "_pid_alive", return_value=True),
            patch.object(studio_module, "_ps_start_stamp", return_value="Thu Dec 24 01:00:00 2026"),
            patch.object(support_module, "_procfs_start_identity", return_value=("unavailable", None)),
            patch.object(support_module, "_pid_alive", return_value=True),
            patch.object(support_module, "_ps_start_stamp", return_value="Thu Dec 24 01:00:00 2026"),
        ):
            expected = studio_module._posix_process_identity(4321)
            actual = support_module.ProcessOs(windows=False).process_start_identity(4321)
        self.assertEqual(expected, (True, "ps:Thu Dec 24 01:00:00 2026"))
        self.assertEqual(actual, expected, "fixture must report alive with the same ps stamp as production")

    def test_procfs_dead_and_unavailable_without_stamp_match_production(self):
        for state, fallback_result, expected in (
            (("dead", None), (True, "ps:unused"), (False, None)),
            (("unavailable", None), (True, None), (True, None)),
            (("unavailable", None), (False, None), (False, None)),
        ):
            with self.subTest(state=state, fallback=fallback_result):
                with (
                    patch.object(studio_module, "_procfs_start_identity", return_value=state),
                    patch.object(studio_module, "_fallback_posix_identity", return_value=fallback_result),
                    patch.object(support_module, "_procfs_start_identity", return_value=state),
                    patch.object(support_module, "_fallback_posix_identity", return_value=fallback_result),
                ):
                    self.assertEqual(studio_module._posix_process_identity(4321), expected)
                    self.assertEqual(
                        support_module.ProcessOs(windows=False).process_start_identity(4321),
                        expected,
                    )


class ControllerIsolationTests(unittest.TestCase):
    """All real-OS process channels must be unreachable during simulation."""

    def setUp(self):
        self.iso = IsolatedProcessOs()
        stack = ExitStack()
        stack.enter_context(patch(
            "support_fixtures.subprocess.run",
            side_effect=AssertionError("real taskkill bypassed the controller"),
        ))
        stack.enter_context(patch(
            "support_fixtures.os.kill",
            side_effect=AssertionError("real os.kill bypassed the controller"),
        ))
        if hasattr(os, "getpgid"):
            stack.enter_context(patch(
                "support_fixtures.os.getpgid",
                side_effect=AssertionError("real os.getpgid bypassed the controller"),
            ))
        if hasattr(os, "killpg"):
            stack.enter_context(patch(
                "support_fixtures.os.killpg",
                side_effect=AssertionError("real os.killpg bypassed the controller"),
            ))
        self.addCleanup(stack.close)

    def test_fake_group_leader_intent_is_recorded_not_signalled(self):
        # The fake PID is its own group's leader: the old implementation would
        # have issued real os.getpgid/killpg here. The intent is now recorded
        # in the controller and no real channel is touched.
        proc = FakeProc(pid=54321, wait_times_out=True)
        self.iso.windows = False
        terminate_process_tree(proc, grace=0.3, proc_os=self.iso)
        self.assertEqual(
            [sig for _, sig in self.iso.group_signals],
            [signal.SIGTERM, _SIGKILL],
        )
        self.assertEqual(self.iso.tree_kills, [])
        self.assertEqual(proc.signals, [], "an own-group child must not also get a direct signal")

    def test_foreign_group_and_query_failure_fall_back_to_handle_only(self):
        self.iso.windows = False
        self.iso.set_group_result(False)
        proc = FakeProc(pid=54322)
        terminate_process_tree(proc, grace=0.3, proc_os=self.iso)
        self.assertEqual(
            self.iso.group_signals, [(54322, signal.SIGTERM)],
            "the attempt is recorded but the guard refuses to signal the group",
        )
        self.assertEqual(proc.signals, [signal.SIGTERM], "fallback targets only the direct handle")

    def test_windows_fake_pid_records_tree_kill_only(self):
        proc = FakeProc(pid=54323)
        terminate_process_tree(proc, grace=0.3, proc_os=self.iso)
        self.assertEqual(self.iso.tree_kills, [54323])
        self.assertEqual(self.iso.group_signals, [])
        self.assertEqual(proc.signals, [])

    def test_stubborn_process_that_never_exits_raises_instead_of_silent_return(self):
        for windows in (True, False):
            with self.subTest(windows=windows):
                self.iso.windows = windows
                self.iso.tree_kills.clear()
                self.iso.group_signals.clear()
                self.iso.set_tree_result(False)
                proc = StubbornProc(pid=54324, kill_releases=False)
                with self.assertRaises(RuntimeError) as ctx:
                    terminate_process_tree(proc, grace=0.05, proc_os=self.iso)
                message = str(ctx.exception).lower()
                self.assertIn("did not exit", message)
                self.assertIn("retry", message)
                self.assertIsNone(proc.poll(), "simulated stuck process must remain visible to the test")

    def test_ineffective_tree_or_group_kill_falls_back_to_owned_handle(self):
        for windows in (True, False):
            with self.subTest(windows=windows):
                self.iso.windows = windows
                self.iso.tree_kills.clear()
                self.iso.group_signals.clear()
                self.iso.set_tree_result(False)
                proc = StubbornProc(pid=54325, kill_releases=True)
                if windows:
                    with self.assertRaises(RuntimeError) as ctx:
                        terminate_process_tree(proc, grace=0.05, proc_os=self.iso)
                    message = str(ctx.exception).lower()
                    self.assertIn("unconfirmed", message)
                    self.assertIn("tree", message)
                    self.assertEqual(self.iso.tree_kills, [54325, 54325])
                else:
                    terminate_process_tree(proc, grace=0.05, proc_os=self.iso)
                    self.assertEqual(
                        [sig for _, sig in self.iso.group_signals],
                        [signal.SIGTERM, _SIGKILL],
                    )
                self.assertIsNotNone(proc.poll(), "owned handle fallback must actually terminate the process")
                self.assertGreaterEqual(proc.kill_calls, 1)

    def test_windows_unconfirmed_tree_cleanup_is_not_reported_as_success(self):
        self.iso.windows = True
        self.iso.set_tree_result(False)
        proc = StubbornProc(pid=54326, kill_releases=True)
        with self.assertRaises(RuntimeError) as ctx:
            terminate_process_tree(proc, grace=0.05, proc_os=self.iso)
        message = str(ctx.exception).lower()
        self.assertIn("unconfirmed", message)
        self.assertNotIn("did not exit", message)
        self.assertIsNotNone(proc.poll(), "direct root process must still be reclaimed")
        self.assertEqual(self.iso.tree_kills, [54326, 54326])

    def test_already_exited_process_before_cleanup_is_unconfirmed_without_stale_signal(self):
        for windows in (True, False):
            with self.subTest(windows=windows):
                iso = IsolatedProcessOs(windows=windows)
                proc = FakeProc(pid=54327, alive=False)
                with self.assertRaises(RuntimeError) as ctx:
                    terminate_process_tree(proc, grace=0.05, proc_os=iso)
                message = str(ctx.exception).lower()
                self.assertIn("unconfirmed", message)
                self.assertIn("already exited", message)
                self.assertEqual(iso.tree_kills, [], "must not signal a stale PID")
                self.assertEqual(iso.group_signals, [], "must not signal a stale process group")
                self.assertEqual(proc.signals, [])
                self.assertEqual(proc.wait_calls, 0)

    def test_cross_launcher_pid_without_identity_is_refused(self):
        result = terminate_cross_launcher_process(4242, identity=None, proc_os=self.iso)
        self.assertTrue(result.startswith("refused"), result)
        self.assertEqual(self.iso.tree_kills, [])
        self.assertEqual(self.iso.group_signals, [])

    def test_cross_launcher_pid_reuse_is_refused(self):
        self.iso.set_start_result((True, 999))
        result = terminate_cross_launcher_process(4242, identity=123, proc_os=self.iso)
        self.assertIn("identity changed", result)
        self.assertEqual(self.iso.tree_kills, [])
        self.assertEqual(self.iso.group_signals, [])

    def test_cross_launcher_dead_pid_reports_already_exited(self):
        self.iso.set_start_result((False, None))
        result = terminate_cross_launcher_process(4242, identity=123, proc_os=self.iso)
        self.assertEqual(result, "already-exited")
        self.assertEqual(self.iso.tree_kills, [])
        self.assertEqual(self.iso.group_signals, [])

    def test_cross_launcher_verified_identity_terminates_once(self):
        results = [(True, 123), (False, None)]
        self.iso.set_start_result(lambda: results.pop(0) if len(results) > 1 else (False, None))
        handle = ServiceHandle(4242, identity=123, proc_os=self.iso, grace=0.2)
        first = handle.close()
        second = handle.close()
        self.assertEqual(first, "terminated")
        self.assertEqual(second, "terminated", "ServiceHandle close must be idempotent")
        self.assertEqual(self.iso.tree_kills, [4242])
        self.assertEqual(self.iso.group_signals, [])

    def test_cross_launcher_unverifiable_identity_is_refused_without_signal(self):
        self.iso.set_start_result((True, None))
        for windows in (True, False):
            with self.subTest(windows=windows):
                self.iso.windows = windows
                self.iso.tree_kills.clear()
                self.iso.group_signals.clear()
                result = terminate_cross_launcher_process(4242, identity=123, proc_os=self.iso, grace=0.1)
                self.assertIn("cannot be verified", result)
                self.assertEqual(self.iso.tree_kills, [])
                self.assertEqual(self.iso.group_signals, [])

    def test_cross_launcher_identity_reuse_while_waiting_never_signals_again(self):
        for windows in (True, False):
            with self.subTest(windows=windows):
                self.iso.windows = windows
                self.iso.tree_kills.clear()
                self.iso.group_signals.clear()
                results = [(True, 42), (True, 43)]
                self.iso.set_start_result(lambda results=results: results.pop(0) if len(results) > 1 else (True, 43))
                result = terminate_cross_launcher_process(4242, identity=42, proc_os=self.iso, grace=0.5)
                self.assertIn("identity changed", result)
                self.assertNotIn("terminated", result)
                if windows:
                    self.assertEqual(self.iso.tree_kills, [4242], "at most the first tree signal")
                else:
                    self.assertEqual(self.iso.group_signals, [(4242, signal.SIGTERM)],
                                     "no SIGKILL after identity change")

    def test_cross_launcher_reuse_at_escalation_boundary_never_signals_again(self):
        for windows in (True, False):
            with self.subTest(windows=windows):
                self.iso.windows = windows
                self.iso.tree_kills.clear()
                self.iso.group_signals.clear()
                results = [(True, 42), (True, 43)]
                self.iso.set_start_result(lambda results=results: results.pop(0) if len(results) > 1 else (True, 43))
                result = terminate_cross_launcher_process(4242, identity=42, proc_os=self.iso, grace=0)
                self.assertIn("identity changed", result)
                if windows:
                    self.assertEqual(self.iso.tree_kills, [4242])
                else:
                    self.assertEqual(self.iso.group_signals, [(4242, signal.SIGTERM)])

    def test_cross_launcher_unverifiable_during_wait_never_escalates(self):
        for windows in (True, False):
            with self.subTest(windows=windows):
                self.iso.windows = windows
                self.iso.tree_kills.clear()
                self.iso.group_signals.clear()
                results = [(True, 42), (True, None)]
                self.iso.set_start_result(lambda results=results: results.pop(0) if len(results) > 1 else (True, None))
                result = terminate_cross_launcher_process(4242, identity=42, proc_os=self.iso, grace=0.5)
                self.assertIn("cannot be verified", result)
                if windows:
                    self.assertEqual(self.iso.tree_kills, [4242])
                else:
                    self.assertEqual(self.iso.group_signals, [(4242, signal.SIGTERM)])

    def test_cross_launcher_same_identity_escalates_then_reports_terminated(self):
        for windows in (True, False):
            with self.subTest(windows=windows):
                self.iso.windows = windows
                self.iso.tree_kills.clear()
                self.iso.group_signals.clear()
                results = [(True, 42), (True, 42), (False, None)]
                self.iso.set_start_result(lambda results=results: results.pop(0) if results else (False, None))
                result = terminate_cross_launcher_process(4242, identity=42, proc_os=self.iso, grace=0)
                self.assertEqual(result, "terminated")
                if windows:
                    self.assertEqual(self.iso.tree_kills, [4242, 4242])
                else:
                    self.assertEqual(
                        self.iso.group_signals,
                        [(4242, signal.SIGTERM), (4242, _SIGKILL)],
                    )


class _FakeTime:
    def __init__(self):
        self._t = 0.0

    def monotonic(self):
        self._t += 5.0
        return self._t

    def sleep(self, *_args):
        pass


class StudioServerProcessSafetyTests(unittest.TestCase):
    """Fixture lifecycle safety with a recording controller: fabricated PIDs
    (54321/54322) must never reach the real operating system."""

    def setUp(self):
        self.iso = IsolatedProcessOs()

    def _make_dir(self, tmp):
        data_dir = Path(tmp) / "数据目录"
        data_dir.mkdir(parents=True, exist_ok=True)
        return data_dir

    def _health_payload(self, tmp, **overrides):
        payload = {
            "service": "sn-image-studio",
            "instance_id": "fixture-instance",
            "data_dir": str((Path(tmp) / "数据目录").resolve()),
            "configuration": {},
            "agent": {},
        }
        payload.update(overrides)
        return payload

    def _spawn_side_effect(self, fake, instance_id="fixture-instance"):
        def spawn(cmd, **kwargs):
            env = kwargs.get("env") or {}
            port = int(cmd[cmd.index("--port") + 1])
            data_dir = Path(cmd[cmd.index("--data-dir") + 1])
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "serve-runtime.json").write_text(json.dumps({
                "pid": fake.pid, "port": port, "instance_id": instance_id,
                "launch_token": env.get("SN_LAUNCH_TOKEN"), "start_ticks": 123,
            }), encoding="utf-8")
            return fake
        return spawn

    def _start(self, tmp, http_results, *, pid=54321, alive=True):
        fake = FakeProc(pid=pid, alive=alive)
        data_dir = self._make_dir(tmp)
        server = None
        error = None
        with ExitStack() as stack:
            stack.enter_context(patch(
                "support_fixtures.spawn_owned_process",
                side_effect=self._spawn_side_effect(fake),
            ))
            stack.enter_context(patch("support_fixtures.http_json", side_effect=http_results))
            try:
                server = StudioServerProcess(data_dir, Path(tmp) / "fake.env", {}, proc_os=self.iso)
            except Exception as exc:
                error = exc
        return fake, data_dir, server, error

    def test_constructor_spawn_failure_closes_log_handle(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = self._make_dir(tmp)
            with patch("support_fixtures.spawn_owned_process", side_effect=OSError("spawn denied")):
                with self.assertRaises(OSError):
                    StudioServerProcess(data_dir, Path(tmp) / "fake.env", env={}, proc_os=self.iso)
            (data_dir / "server.log").unlink()

    def test_health_transient_refusal_is_retried_then_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake, data_dir, server, error = self._start(
                tmp, [OSError("connection refused"), (200, self._health_payload(tmp))],
            )
            self.assertIsNone(error)
            self.assertEqual(server.health["service"], "sn-image-studio")
            server.close()
            self.assertEqual(self.iso.tree_kills, [54321])
            self.assertEqual(fake.wait_calls, 1)
            (data_dir / "server.log").unlink()

    def test_health_protocol_mismatch_is_permanent_with_unified_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = self._health_payload(tmp, service="other-service")
            fake, data_dir, _, error = self._start(tmp, [(200, payload)])
            self.assertIsNotNone(error)
            self.assertIn("health protocol mismatch", str(error))
            self.assertEqual(self.iso.tree_kills, [54321], "failure path must terminate the child")
            self.assertEqual(fake.wait_calls, 1)
            (data_dir / "server.log").unlink()

    def test_health_timeout_unified_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("support_fixtures.time", _FakeTime()):
                fake, data_dir, _, error = self._start(
                    tmp, OSError("still refusing"),
                )
            self.assertIsNotNone(error)
            self.assertIn("did not become healthy", str(error))
            self.assertEqual(self.iso.tree_kills, [54321])
            self.assertEqual(fake.wait_calls, 1)
            (data_dir / "server.log").unlink()

    def test_child_early_exit_reports_exit_code_without_signal(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake, data_dir, _, error = self._start(tmp, OSError("no listener"), pid=54322, alive=False)
            self.assertIsNotNone(error)
            self.assertIn("exited early with code 0", str(error))
            self.assertEqual(self.iso.tree_kills, [])
            self.assertEqual(fake.wait_calls, 0, "already-exited child must not be signalled again")
            (data_dir / "server.log").unlink()

    def test_close_is_idempotent_after_successful_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake, data_dir, server, error = self._start(tmp, [(200, self._health_payload(tmp))])
            self.assertIsNone(error)
            server.close()
            server.close()
            (data_dir / "server.log").unlink()
        self.assertEqual(self.iso.tree_kills, [54321], "double close must terminate exactly once")
        self.assertEqual(fake.wait_calls, 1)
        self.assertTrue(server._log.closed)

    def test_close_reports_unconfirmed_tree_even_when_root_exits(self):
        self.iso.windows = True
        self.iso.set_tree_result(False)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = self._make_dir(tmp)
            fake = StubbornProc(pid=54321, kill_releases=True)
            with ExitStack() as stack:
                stack.enter_context(patch(
                    "support_fixtures.spawn_owned_process",
                    side_effect=self._spawn_side_effect(fake),
                ))
                stack.enter_context(patch(
                    "support_fixtures.http_json",
                    return_value=(200, self._health_payload(tmp)),
                ))
                server = StudioServerProcess(data_dir, Path(tmp) / "fake.env", {}, proc_os=self.iso)
            try:
                with self.assertRaises(RuntimeError) as first:
                    server.close()
                self.assertIn("unconfirmed", str(first.exception).lower())
                self.assertFalse(server._closed, "unconfirmed tree cleanup must stay retryable")
                self.assertFalse(server._log.closed, "log must remain open while tree cleanup is unconfirmed")
                self.assertIsNotNone(fake.poll(), "direct root process should be gone")
                with self.assertRaises(RuntimeError) as retry:
                    server.close()
                self.assertIn("unconfirmed", str(retry.exception).lower())
                self.assertFalse(server._closed, "retry must not silently mark an unconfirmed tree as clean")
            finally:
                if not server._log.closed:
                    server._log.close()
                (data_dir / "server.log").unlink(missing_ok=True)

    def test_close_when_launcher_exited_before_cleanup_is_unconfirmed(self):
        self.iso.windows = True
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = self._make_dir(tmp)
            fake = StubbornProc(pid=54321, kill_releases=True)
            with ExitStack() as stack:
                stack.enter_context(patch(
                    "support_fixtures.spawn_owned_process",
                    side_effect=self._spawn_side_effect(fake),
                ))
                stack.enter_context(patch(
                    "support_fixtures.http_json",
                    return_value=(200, self._health_payload(tmp)),
                ))
                server = StudioServerProcess(data_dir, Path(tmp) / "fake.env", {}, proc_os=self.iso)
            fake._alive = False
            try:
                with self.assertRaises(RuntimeError) as first:
                    server.close()
                message = str(first.exception).lower()
                self.assertIn("unconfirmed", message)
                self.assertIn("already exited", message)
                self.assertFalse(server._closed, "exited launcher cleanup cannot be marked complete")
                self.assertFalse(server._log.closed)
                self.assertEqual(self.iso.tree_kills, [], "must not signal a stale PID")
                self.assertEqual(self.iso.group_signals, [])
                with self.assertRaises(RuntimeError) as retry:
                    server.close()
                self.assertIn("already exited", str(retry.exception).lower())
                self.assertFalse(server._closed)
                self.assertEqual(self.iso.tree_kills, [])
            finally:
                if not server._log.closed:
                    server._log.close()
                (data_dir / "server.log").unlink(missing_ok=True)

    def test_close_reports_incomplete_cleanup_and_allows_safe_retry(self):
        self.iso.windows = True
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = self._make_dir(tmp)
            fake = StubbornProc(pid=54321, kill_releases=False)
            with ExitStack() as stack:
                stack.enter_context(patch(
                    "support_fixtures.spawn_owned_process",
                    side_effect=self._spawn_side_effect(fake),
                ))
                stack.enter_context(patch(
                    "support_fixtures.http_json",
                    return_value=(200, self._health_payload(tmp)),
                ))
                server = StudioServerProcess(data_dir, Path(tmp) / "fake.env", {}, proc_os=self.iso)
            with self.assertRaises(RuntimeError):
                server.close()
            self.assertFalse(server._closed, "failed cleanup must stay retryable")
            self.assertFalse(server._log.closed, "log must stay intact until the process really exits")
            self.assertIsNone(fake.poll())

            fake.kill_releases = True
            first_round = len(self.iso.tree_kills)
            server.close()
            self.assertEqual(len(self.iso.tree_kills), first_round + 2, "retry must re-attempt tree cleanup")
            self.assertTrue(server._closed)
            self.assertTrue(server._log.closed)
            self.assertIsNotNone(fake.poll())
            (data_dir / "server.log").unlink()

    def test_health_json_decode_error_cleans_and_reraises_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = json.JSONDecodeError("bad health json", "x", 0)
            fake, data_dir, _, error = self._start(tmp, [bad])
            self.assertIsInstance(error, json.JSONDecodeError, error)
            self.assertIn("bad health json", str(error))
            self.assertEqual(self.iso.tree_kills, [54321], "decode errors must still clean owned child")
            self.assertEqual(fake.wait_calls, 1)
            (data_dir / "server.log").unlink()

    def test_health_unicode_decode_failure_reports_original_and_cleanup_error(self):
        self.iso.windows = True
        self.iso.set_tree_result(False)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = self._make_dir(tmp)
            fake = StubbornProc(pid=54323, kill_releases=True)
            bad = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
            error = None
            with ExitStack() as stack:
                stack.enter_context(patch(
                    "support_fixtures.spawn_owned_process",
                    side_effect=self._spawn_side_effect(fake),
                ))
                stack.enter_context(patch("support_fixtures.http_json", side_effect=[bad]))
                try:
                    StudioServerProcess(data_dir, Path(tmp) / "fake.env", {}, proc_os=self.iso)
                except Exception as exc:
                    error = exc
            self.assertIsInstance(error, AssertionError)
            message = str(error).lower()
            self.assertIn("unicodedecodeerror", message)
            self.assertIn("invalid start byte", message)
            self.assertIn("cleanup failed", message)
            self.assertIsInstance(error.__cause__, UnicodeDecodeError)
            self.assertTrue(self.iso.tree_kills)
            self.assertEqual(set(self.iso.tree_kills), {54323},
                             "only the owned process tree may be reclaimed")
            (data_dir / "server.log").unlink()

    def test_health_keyboard_interrupt_cleans_owned_process_and_closes_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = self._make_dir(tmp)
            fake = FakeProc(pid=54324)
            error = None
            with ExitStack() as stack:
                stack.enter_context(patch(
                    "support_fixtures.spawn_owned_process",
                    side_effect=self._spawn_side_effect(fake),
                ))
                stack.enter_context(patch(
                    "support_fixtures.http_json",
                    side_effect=[KeyboardInterrupt("r10-fixture-interrupt")],
                ))
                try:
                    StudioServerProcess(data_dir, Path(tmp) / "fake.env", {}, proc_os=self.iso)
                except BaseException as exc:
                    error = exc
            self.assertIsInstance(error, KeyboardInterrupt)
            self.assertIn("r10-fixture-interrupt", str(error))
            self.assertTrue(self.iso.tree_kills)
            self.assertEqual(set(self.iso.tree_kills), {54324})
            self.assertGreaterEqual(fake.wait_calls, 1)
            self.assertFalse(fake._alive)
            (data_dir / "server.log").unlink()  # still-open handle would fail here

    def test_health_keyboard_interrupt_cleanup_failure_preserves_interrupt_and_note(self):
        self.iso.windows = True
        self.iso.set_tree_result(False)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = self._make_dir(tmp)
            fake = StubbornProc(pid=54325, kill_releases=True)
            error = None
            with ExitStack() as stack:
                stack.enter_context(patch(
                    "support_fixtures.spawn_owned_process",
                    side_effect=self._spawn_side_effect(fake),
                ))
                stack.enter_context(patch(
                    "support_fixtures.http_json",
                    side_effect=[KeyboardInterrupt("r10-fixture-interrupt-2")],
                ))
                try:
                    StudioServerProcess(data_dir, Path(tmp) / "fake.env", {}, proc_os=self.iso)
                except BaseException as exc:
                    error = exc
            self.assertIsInstance(error, KeyboardInterrupt)
            self.assertIn("r10-fixture-interrupt-2", str(error))
            notes = "\n".join(getattr(error, "__notes__", []))
            self.assertIn("cleanup failed", notes.lower(), notes)
            self.assertIn("unconfirmed", notes.lower(), notes)
            self.assertTrue(self.iso.tree_kills)
            self.assertEqual(set(self.iso.tree_kills), {54325})
            (data_dir / "server.log").unlink()

    def test_fixture_rejects_service_only_and_foreign_identity_health(self):
        def run_case(tmp, factory):
            fake = FakeProc(pid=54324)
            data_dir = self._make_dir(tmp)
            error = None
            with ExitStack() as stack:
                stack.enter_context(patch(
                    "support_fixtures.spawn_owned_process",
                    side_effect=self._spawn_side_effect(fake),
                ))
                stack.enter_context(patch(
                    "support_fixtures.http_json",
                    return_value=(200, factory(tmp)),
                ))
                try:
                    StudioServerProcess(data_dir, Path(tmp) / "fake.env", {}, proc_os=self.iso)
                except Exception as exc:
                    error = exc
            return fake, data_dir, error

        cases = [
            ("service-only", lambda tmp: {"service": "sn-image-studio"}),
            ("foreign-instance", lambda tmp: self._health_payload(tmp, instance_id="foreign-instance")),
            (
                "foreign-data-dir",
                lambda tmp: self._health_payload(tmp, data_dir=str(Path(tmp) / "外来目录")),
            ),
        ]
        for label, factory in cases:
            with self.subTest(label=label):
                self.iso.tree_kills.clear()
                with tempfile.TemporaryDirectory() as tmp:
                    fake, data_dir, error = run_case(tmp, factory)
                    self.assertIsNotNone(error, f"{label} must not be accepted as owned health")
                    message = str(error).lower()
                    self.assertIn("health", message)
                    self.assertEqual(self.iso.tree_kills, [54324])
                    self.assertEqual(fake.wait_calls, 1)
                    (data_dir / "server.log").unlink(missing_ok=True)

    def test_r12_fixture_cleanup_failure_note_redacts_raw_exception_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = self._make_dir(tmp)
            fake = FakeProc(pid=54326)
            error = None
            with ExitStack() as stack:
                stack.enter_context(patch(
                    "support_fixtures.spawn_owned_process",
                    side_effect=self._spawn_side_effect(fake),
                ))
                stack.enter_context(patch(
                    "support_fixtures.http_json",
                    side_effect=[KeyboardInterrupt("r12-fixture-interrupt")],
                ))
                stack.enter_context(patch(
                    "support_fixtures.terminate_process_tree",
                    side_effect=RuntimeError("SECRET-P4-CLEANUP-NOTE-MARKER"),
                ))
                try:
                    StudioServerProcess(data_dir, Path(tmp) / "fake.env", {}, proc_os=self.iso)
                except BaseException as exc:
                    error = exc
            self.assertIsInstance(error, KeyboardInterrupt)
            self.assertIn("r12-fixture-interrupt", str(error))
            notes = "\n".join(getattr(error, "__notes__", []))
            self.assertIn("cleanup failed", notes.lower(), notes)
            self.assertIn("RuntimeError", notes)
            self.assertIn("54326", notes)
            self.assertNotIn("SECRET-P4-CLEANUP-NOTE-MARKER", notes)
            self.assertNotIn("SECRET-P4-CLEANUP-NOTE-MARKER", str(error))
            (data_dir / "server.log").unlink()

    def test_r12_fixture_assertion_cleanup_failure_redacts_raw_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = self._make_dir(tmp)
            fake = FakeProc(pid=54327)
            with ExitStack() as stack:
                stack.enter_context(patch(
                    "support_fixtures.spawn_owned_process",
                    side_effect=self._spawn_side_effect(fake),
                ))
                stack.enter_context(patch(
                    "support_fixtures.http_json",
                    side_effect=ValueError("r12-health-failure-marker"),
                ))
                stack.enter_context(patch(
                    "support_fixtures.terminate_process_tree",
                    side_effect=ProcessTreeUnconfirmedError(
                        "SECRET-P4-ASSERT-CLEANUP-MARKER"
                    ),
                ))
                with self.assertRaises(AssertionError) as ctx:
                    StudioServerProcess(data_dir, Path(tmp) / "fake.env", {}, proc_os=self.iso)
            message = str(ctx.exception)
            self.assertIn("r12-health-failure-marker", message)
            self.assertIn("cleanup failed", message.lower(), message)
            self.assertIn("ProcessTreeUnconfirmedError", message)
            self.assertIn("54327", message)
            self.assertIn("process tree cleanup unconfirmed", message)
            self.assertNotIn("SECRET-P4-ASSERT-CLEANUP-MARKER", message)
            self.assertIsInstance(ctx.exception.__cause__, ValueError)
            (data_dir / "server.log").unlink()


class BrowserPortSelectionTests(unittest.TestCase):
    """Chrome refuses some TCP ports; browser tests must reselect them finitely."""

    @staticmethod
    def _factory(sequence, created):
        remaining = list(sequence)

        class FakeSocket:
            def __init__(self, port):
                self.port = port

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def bind(self, *args):
                pass

            def getsockname(self):
                return ("127.0.0.1", self.port)

        def make(*args, **kwargs):
            port = remaining.pop(0) if remaining else 1723
            created.append(port)
            return FakeSocket(port)

        return make

    def test_browser_safe_free_port_skips_restricted_until_allowed(self):
        created = []
        factory = self._factory([1723, 1723, 4749], created)
        with patch("socket.socket", side_effect=factory):
            port = support_module.free_port(browser_safe=True)
        self.assertEqual(port, 4749)
        self.assertEqual(created, [1723, 1723, 4749])
        self.assertIn(1723, support_module.CHROMIUM_RESTRICTED_PORTS)
        self.assertNotIn(4749, support_module.CHROMIUM_RESTRICTED_PORTS)

    def test_browser_safe_free_port_has_bounded_retries(self):
        created = []
        factory = self._factory([1723] * 100, created)
        with patch("socket.socket", side_effect=factory):
            with self.assertRaises(RuntimeError):
                support_module.free_port(browser_safe=True)
        self.assertEqual(len(created), support_module._FREE_PORT_ATTEMPTS)
        self.assertLessEqual(len(created), 64)

    def test_real_browser_safe_allocation_is_not_restricted(self):
        port = support_module.free_port(browser_safe=True)
        self.assertNotIn(port, support_module.CHROMIUM_RESTRICTED_PORTS)
        self.assertTrue(1 <= port <= 65535)

    def test_studio_fixture_requests_browser_safe_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch("support_fixtures.free_port", return_value=4749) as free,
                patch("support_fixtures.spawn_owned_process", side_effect=OSError("spawn denied")),
            ):
                with self.assertRaises(OSError):
                    StudioServerProcess(Path(tmp) / "data", None, {})
            free.assert_called_once_with(browser_safe=True)


class _FakeStream:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def _fake_browser(proc, call, iso):
    for name in ("stdin", "stdout", "stderr"):
        setattr(proc, name, _FakeStream())
    browser = Browser.__new__(Browser)
    browser.proc = proc
    browser._proc_os = iso
    browser._cleanup_confirmed = False
    browser.call = call
    return browser


class BrowserCloseSafetyTests(unittest.TestCase):
    """Failure branches of Browser.close never touch the real OS."""

    def setUp(self):
        self.iso = IsolatedProcessOs()

    def test_confirmed_close_then_idempotent(self):
        proc = FakeProc(pid=61101)
        calls = []

        def call(payload, timeout=45):
            calls.append(payload)
            self.assertEqual(payload, {"cmd": "close"})
            return {"ok": True, "browser_exited": True}

        browser = _fake_browser(proc, call, self.iso)
        browser.close()
        browser.close()
        self.assertEqual(len(calls), 1)
        self.assertTrue(browser._cleanup_confirmed)
        self.assertEqual(self.iso.tree_kills, [])
        self.assertEqual(self.iso.group_signals, [])
        self.assertEqual(proc.signals, [])
        self.assertTrue(proc.stdin.closed and proc.stdout.closed and proc.stderr.closed)

    def test_already_exited_driver_without_confirmation_raises_without_stale_signal(self):
        proc = FakeProc(pid=61102, alive=False)
        proc.returncode = 1
        calls = []

        def call(payload, timeout=45):
            calls.append(payload)
            return {"ok": True, "browser_exited": True}

        browser = _fake_browser(proc, call, self.iso)
        with self.assertRaises(ProcessTreeUnconfirmedError) as ctx:
            browser.close()
        message = str(ctx.exception).lower()
        self.assertIn("unconfirmed", message)
        self.assertIn("already exited", message)
        self.assertEqual(calls, [], "an exited driver must not receive another command")
        self.assertFalse(browser._cleanup_confirmed)
        self.assertEqual(self.iso.tree_kills, [])
        self.assertEqual(self.iso.group_signals, [])
        self.assertEqual(proc.signals, [])

    def test_close_command_broken_pipe_and_driver_exit_one_is_unconfirmed(self):
        proc = FakeProc(pid=61103)

        def call(payload, timeout=45):
            proc._alive = False
            proc.returncode = 1
            raise BrokenPipeError("driver pipe closed")

        browser = _fake_browser(proc, call, self.iso)
        with self.assertRaises(ProcessTreeUnconfirmedError) as ctx:
            browser.close()
        message = str(ctx.exception).lower()
        self.assertIn("unconfirmed", message)
        self.assertIn("brokenpipeerror", message)
        self.assertIn("driver exited with code 1", message)
        self.assertFalse(browser._cleanup_confirmed)
        self.assertEqual(self.iso.tree_kills, [], "must not taskkill a stale driver PID")
        self.assertEqual(self.iso.group_signals, [])
        self.assertEqual(proc.signals, [])

    def test_close_reply_without_browser_exit_is_unconfirmed(self):
        proc = FakeProc(pid=61104)

        def call(payload, timeout=45):
            proc._alive = False
            proc.returncode = 1
            return {"ok": False, "browser_exited": False, "error": "browser process did not exit"}

        browser = _fake_browser(proc, call, self.iso)
        with self.assertRaises(ProcessTreeUnconfirmedError) as ctx:
            browser.close()
        message = str(ctx.exception).lower()
        self.assertIn("browser process did not exit", message)
        self.assertIn("driver exited with code 1", message)
        self.assertFalse(browser._cleanup_confirmed)
        self.assertEqual(self.iso.tree_kills, [])
        self.assertEqual(proc.signals, [])

    def test_confirmed_reply_but_driver_nonzero_exit_is_unconfirmed(self):
        proc = FakeProc(pid=61105)
        proc.returncode = 1

        def call(payload, timeout=45):
            return {"ok": True, "browser_exited": True}

        browser = _fake_browser(proc, call, self.iso)
        with self.assertRaises(ProcessTreeUnconfirmedError) as ctx:
            browser.close()
        message = str(ctx.exception).lower()
        self.assertIn("driver exited with code 1", message)
        self.assertFalse(browser._cleanup_confirmed)
        self.assertEqual(self.iso.tree_kills, [])
        self.assertEqual(proc.signals, [])


if __name__ == "__main__":
    unittest.main()
