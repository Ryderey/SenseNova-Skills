"""Service-level config lifecycle: background discovery, reuse, restart, in-flight guard.

Tests background discovery, child-only configuration writes, and the
in-flight fingerprint guard. Real servers, real
HTTP, fake credentials; only the local MockImageServer is contacted.
"""
from __future__ import annotations

import http.server
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
STUDIO_DIR = TESTS_DIR.parent
sys.path.insert(0, str(STUDIO_DIR / "scripts"))

import studio as studio_module  # noqa: E402
from support_fixtures import (  # noqa: E402
    MockImageServer,
    ServiceHandle,
    StudioServerProcess,
    clean_env,
    fake_key,
    free_port,
    http_json,
)

STUDIO_CLI = STUDIO_DIR / "scripts" / "studio.py"
MODEL = "sensenova-u1.6-lite"


def write_env(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def save_url_config(server_url: str, body: dict):
    status, state = http_json(server_url + "/api/config")
    assert status == 200, state
    return http_json(server_url + "/api/config", "POST", {**body, "config_version": state["config_version"]})


def launch_background(port: int, data_dir: Path, cwd: Path, extra_args=(), extra_env=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(STUDIO_CLI), "serve", "--background",
         "--port", str(port), "--data-dir", str(data_dir), *extra_args],
        env=clean_env(**(extra_env or {})), cwd=str(cwd), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120, check=False,
    )


class BackgroundServeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio 后台服务-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.parent_key = fake_key()
        self.save_key = fake_key()
        self.mock = MockImageServer(expected_key=self.save_key)
        self.addCleanup(self.mock.close)
        self.mock.delay = 0.0
        self.parent = self.root / "父 项目"
        self.child = self.parent / "子 工作目录"
        self.child.mkdir(parents=True)
        self.parent_env = write_env(self.parent / ".env", f"SENSENOVA_API_KEY={self.parent_key}\n# shared comment\n")

    def test_background_rediscovers_and_writes_only_child_env(self):
        port = free_port()
        data_dir = self.root / "数据 目录"
        launched = launch_background(port, data_dir, self.child)
        self.assertEqual(launched.returncode, 0, launched.stdout + launched.stderr)
        reply = json.loads(launched.stdout.strip().splitlines()[-1])
        self.assertEqual(reply["status"], "ok")
        self.assertFalse(reply.get("reused"), reply)
        server_pid = reply["pid"]
        # One cleanup owner for this instance: manual stop and teardown share
        # the same idempotent entry, re-verifying the launch identity first.
        server_handle = ServiceHandle(server_pid, identity=reply.get("instance_start"))
        self.addCleanup(server_handle.close)
        parent_before = (self.parent_env.read_bytes(), self.parent_env.stat().st_mtime_ns)

        status, health = http_json(f"http://127.0.0.1:{port}/api/health")
        self.assertEqual(status, 200)
        config = health["configuration"]
        self.assertEqual(config["env_file"], str(self.parent_env))
        self.assertEqual(config["save_target"], str(self.child / ".env"))
        self.assertFalse(config["explicit_env_file"])

        save_body = {"api_key": self.save_key, "base_url": self.mock.base_url, "model": MODEL}
        status, saved = save_url_config(f"http://127.0.0.1:{port}", save_body)
        self.assertEqual(status, 200, saved)
        self.assertTrue(saved["configured"])
        self.assertEqual(saved["env_file"], str(self.child / ".env"))
        parent_after = (self.parent_env.read_bytes(), self.parent_env.stat().st_mtime_ns)
        self.assertEqual(parent_after, parent_before, "auto-discovery must never touch the parent file")
        child_text = (self.child / ".env").read_text(encoding="utf-8")
        self.assertNotIn(self.parent_key, child_text)
        self.assertIn("SN_IMAGE_GEN_API_KEY", child_text)

        # Same-port relaunch with unchanged discovery is reused; the reply and
        # the actual write target must agree with the running service.
        relaunched = launch_background(port, data_dir, self.child)
        self.assertEqual(relaunched.returncode, 0, relaunched.stdout + relaunched.stderr)
        reuse = json.loads(relaunched.stdout.strip().splitlines()[-1])
        self.assertTrue(reuse.get("reused"), reuse)
        self.assertEqual(reuse["configuration"]["save_target"], str(self.child / ".env"))

        # Mixing an explicit parent file with a discovered service is refused.
        mixed = launch_background(port, data_dir, self.child,
                                  extra_args=["--env-file", str(self.parent_env)])
        self.assertNotEqual(mixed.returncode, 0, mixed.stdout)
        self.assertEqual(json.loads(mixed.stdout.strip().splitlines()[-1])["status"], "failed")

        # Save-then-restart: the new instance reads the child file and is configured.
        server_handle.close()
        restarted = launch_background(port, data_dir, self.child)
        self.assertEqual(restarted.returncode, 0, restarted.stdout + restarted.stderr)
        restart_reply = json.loads(restarted.stdout.strip().splitlines()[-1])
        self.assertFalse(restart_reply.get("reused"), restart_reply)
        self.addCleanup(ServiceHandle(restart_reply["pid"], identity=restart_reply.get("instance_start")).close)
        status, health2 = http_json(f"http://127.0.0.1:{port}/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(health2["configuration"]["configured"])
        self.assertEqual(health2["configuration"]["env_file"], str(self.child / ".env"))

    def test_explicit_launch_cannot_reuse_autodiscovered_service_same_file(self):
        port = free_port()
        data_dir = self.root / "数据 目录-来源"
        launched = launch_background(port, data_dir, self.child)
        self.assertEqual(launched.returncode, 0, launched.stdout + launched.stderr)
        reply = json.loads(launched.stdout.strip().splitlines()[-1])
        self.addCleanup(ServiceHandle(reply["pid"], identity=reply.get("instance_start")).close)
        status, saved = save_url_config(f"http://127.0.0.1:{port}", {
            "api_key": self.save_key, "base_url": self.mock.base_url, "model": MODEL,
        })
        self.assertEqual(status, 200, saved)
        child_env = self.child / ".env"
        self.assertTrue(child_env.is_file())
        # Same reading file and same save target, but a DIFFERENT source mode:
        # explicit selection must not reuse an auto-discovered instance.
        explicit = launch_background(port, data_dir, self.child, extra_args=["--env-file", str(child_env)])
        self.assertNotEqual(explicit.returncode, 0, explicit.stdout)
        payload = json.loads(explicit.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["status"], "failed")
        # The original auto-discovered service keeps running untouched.
        status, health = http_json(f"http://127.0.0.1:{port}/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["configuration"]["save_target"], str(child_env))

    def test_background_explicit_missing_file_reports_and_then_saves_to_it(self):
        port = free_port()
        data_dir = self.root / "数据 目录-显式"
        missing = self.root / "定制 配置.env"
        launched = launch_background(port, data_dir, self.child, extra_args=["--env-file", str(missing)])
        self.assertEqual(launched.returncode, 0, launched.stdout + launched.stderr)
        reply = json.loads(launched.stdout.strip().splitlines()[-1])
        self.addCleanup(ServiceHandle(reply["pid"], identity=reply.get("instance_start")).close)
        status, health = http_json(f"http://127.0.0.1:{port}/api/health")
        self.assertEqual(status, 200)
        config = health["configuration"]
        self.assertTrue(config["explicit_env_file"])
        self.assertFalse(config["env_file_exists"])
        self.assertFalse(config["configured"])
        self.assertTrue(any("不存在" in w for w in config["warnings"]))
        status, saved = save_url_config(f"http://127.0.0.1:{port}", {
            "api_key": self.save_key, "base_url": self.mock.base_url, "model": MODEL,
        })
        self.assertEqual(status, 200, saved)
        self.assertTrue(missing.is_file(), "explicit missing file must be created at its own path")
        self.assertNotIn(self.parent_key, missing.read_text(encoding="utf-8"))

    def test_explicit_parent_file_save_writes_that_file_and_preserves_lines(self):
        dotenv = self.parent_env
        server = StudioServerProcess(
            self.root / "数据 目录-显式父", dotenv,
            clean_env(SN_ENV_FILE=str(dotenv)), language="zh-CN",
        )
        self.addCleanup(server.close)
        status, saved = save_url_config(server.url, {
            "api_key": self.save_key, "base_url": self.mock.base_url, "model": MODEL,
        })
        self.assertEqual(status, 200, saved)
        text = dotenv.read_text(encoding="utf-8")
        self.assertIn("# shared comment", text)
        self.assertIn(f"SENSENOVA_API_KEY={self.parent_key}", text)
        self.assertIn("SN_IMAGE_GEN_BASE_URL", text)


class InFlightConfigGuardTests(unittest.TestCase):
    def test_config_change_blocks_inflight_generation_without_runner_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = {"api_key": "fake-a", "base_url": "http://a.test/v1", "model": MODEL, "protocol": "sensenova"}
            calls = []

            def runner(task, directory):
                calls.append(task["request_id"])
                return {}

            store = studio_module.TaskStore(root / "tasks", image_runner=runner, config_snapshot=lambda: dict(state))
            task = {
                "request_id": "guard-task", "status": "running", "phase": "generating",
                "operation": "generate_image", "fingerprint": "x", "input_images": [],
                "current_prompt": "p", "config_fingerprint": studio_module.image_config_fingerprint(state),
            }
            store.tasks["guard-task"] = task
            # The effective config changed after submission (endpoint + credential).
            state["base_url"] = "http://b.test/v1"
            state["api_key"] = "fake-b"
            store._produce_image(task, dict(task), "response")
            self.assertEqual(task["status"], "failed")
            self.assertEqual(task["error_code"], "configurationChanged", task)
            self.assertEqual(calls, [], "runner must never spawn after an effective config change")
            store.pool.shutdown(wait=True)

            state["base_url"] = "http://a.test/v1"
            state["api_key"] = "fake-a"
            task2 = {**task, "status": "running", "phase": "generating", "error_code": None}
            store.tasks["guard-task"] = task2
            store._produce_image(task2, dict(task2), "response")
            self.assertEqual(calls, ["guard-task"])
            self.assertEqual(task2["status"], "succeeded")
            store.pool.shutdown(wait=True)

    def test_generation_in_flight_keeps_original_endpoint_after_config_switch(self):
        temp = tempfile.TemporaryDirectory(prefix="studio 在途切换-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        key_a = fake_key()
        key_b = fake_key()
        mock = MockImageServer(expected_key=key_a)
        self.addCleanup(mock.close)
        mock.delay = 6.0
        dotenv = write_env(root / "在途 工作目录" / ".env",
                           f"SN_IMAGE_GEN_API_KEY={key_a}\nSN_IMAGE_GEN_BASE_URL={mock.base_url}\n"
                           f"SN_IMAGE_GEN_MODEL={MODEL}\nSN_IMAGE_GEN_MODEL_TYPE=sensenova\n")
        server = StudioServerProcess(
            root / "数据 目录", dotenv, clean_env(SN_ENV_FILE=str(dotenv), SENSENOVA_API_KEY=key_a),
            language="zh-CN",
        )
        self.addCleanup(server.close)
        mock.reset("slow")
        gen = next(k for k, v in json.loads(
            (STUDIO_DIR / "assets" / "web" / "catalog-prompts.json").read_text(encoding="utf-8")
        )["templates"].items() if v.get("mode") == "generate" and v.get("requiredInputs", 0) == 0 and not v.get("archived"))
        body = {
            "request_id": "inflight-1", "session_id": "inflight", "sample_id": gen,
            "operation": "generate_image", "base_revision": 1, "current_prompt": "在途切换测试",
            "parameters": {"aspect_ratio": "1:1", "image_size": "2k"}, "input_images": [],
        }
        status, created = http_json(server.url + "api/generations", "POST", body)
        self.assertEqual(status, 202, created)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not mock.matching("generations"):
            time.sleep(0.2)
        self.assertTrue(mock.matching("generations"), "runner request never reached the mock")
        status, saved = save_url_config(server.url, {
            "api_key": key_b, "base_url": mock.alt_base_url, "model": MODEL,
        })
        self.assertEqual(status, 200, saved)
        deadline = time.monotonic() + 60
        task = None
        while time.monotonic() < deadline:
            _, task = http_json(server.url + f"api/tasks/{body['request_id']}")
            if task["status"] in {"succeeded", "failed", "cancelled"}:
                break
            time.sleep(0.3)
        self.assertEqual(task["status"], "succeeded", task)
        posts_a = [r for r in mock.matching("generations") if r["path"].startswith("/v1")]
        posts_b = [r for r in mock.matching("generations") if r["path"].startswith("/alt/v1")]
        self.assertEqual(len(posts_a), 1)
        self.assertEqual(posts_b, [], "an in-flight task must never be submitted to the new endpoint")
        self.assertEqual(posts_a[0]["auth"], f"Bearer {key_a}")

    def test_config_switch_after_check_before_runner_keeps_submitted_endpoint(self):
        """Pause between the fingerprint check and the adapter's env build.

        The old implementation re-read the config in the adapter and sent the
        old task to endpoint B. The fix freezes one execution snapshot and
        passes it through, so the task completes only on endpoint A with the
        original key.
        """
        temp = tempfile.TemporaryDirectory(prefix="studio 快照 投递-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        key_a, key_b = fake_key(), fake_key()
        mock = MockImageServer(expected_key=key_a)
        self.addCleanup(mock.close)
        mock.delay = 0.0
        dotenv = write_env(
            root / "快照 工作目录" / ".env",
            f"SN_IMAGE_GEN_API_KEY={key_a}\nSN_IMAGE_GEN_BASE_URL={mock.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\nSN_IMAGE_GEN_MODEL_TYPE=sensenova\n",
        )
        cfg = studio_module.Configuration(dotenv, environ=clean_env())
        assets = studio_module.Assets(root / "assets")
        gate = threading.Event()
        entered = threading.Event()

        def pausing_runner(task, directory, *rest):
            entered.set()
            self.assertTrue(gate.wait(60), "test gate was never opened")
            if rest:
                return studio_module.run_image(task, directory, cfg, assets, execution=rest[0])
            return studio_module.run_image(task, directory, cfg, assets)

        store = studio_module.TaskStore(
            root / "tasks", image_runner=pausing_runner, asset_resolver=assets.get,
            config_snapshot=cfg.resolve,
            execution_builder=getattr(cfg, "execution_context", None),
            config_guard=threading.Lock(),
        )
        gen = next(k for k, v in json.loads(
            (STUDIO_DIR / "assets" / "web" / "catalog-prompts.json").read_text(encoding="utf-8")
        )["templates"].items() if v.get("mode") == "generate" and v.get("requiredInputs", 0) == 0 and not v.get("archived"))
        body = {
            "request_id": "snapshot-1", "session_id": "snapshot", "sample_id": gen,
            "operation": "generate_image", "base_revision": 1, "current_prompt": "快照投递测试",
            "parameters": {"aspect_ratio": "1:1", "image_size": "2k"}, "input_images": [],
        }
        store.submit(body)
        self.assertTrue(entered.wait(30), "runner was never entered")
        saved = cfg.save({"api_key": key_b, "base_url": mock.alt_base_url, "model": MODEL})
        self.assertTrue(saved["configured"], saved)
        mock.expected_key = key_b
        gate.set()
        deadline = time.monotonic() + 120
        task = None
        while time.monotonic() < deadline:
            task = store.get(body["request_id"])
            if task["status"] in {"succeeded", "failed", "cancelled"}:
                break
            time.sleep(0.2)
        store.pool.shutdown(wait=True)
        posts_a = [r for r in mock.matching("generations") if r["path"].startswith("/v1")]
        posts_b = [r for r in mock.matching("generations") if r["path"].startswith("/alt/v1")]
        self.assertEqual(task["status"], "succeeded", task)
        self.assertEqual(len(posts_a), 1, "the old task must complete on endpoint A once")
        self.assertEqual(posts_b, [], "the old task must never reach endpoint B")
        self.assertEqual(posts_a[0]["auth"], f"Bearer {key_a}")


class LaunchIdentityAndSourceTests(unittest.TestCase):
    """A new background start verifies the responder belongs to it."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio 启动标识-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.parent = self.root / "父 项目"
        self.child = self.parent / "子 工作目录"
        self.child.mkdir(parents=True)
        write_env(self.parent / ".env", "SENSENOVA_API_KEY=parent-fake-key\n")

    def _fake_health_server(self, port, health):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = json.dumps(health()).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(5)

        self.addCleanup(stop)
        return server

    def _health_factory(self, data_dir, *, include_explicit=True):
        cfg = studio_module.Configuration(None, cwd=self.child, environ=clean_env())
        bridge = studio_module.AgentBridge(None, None, studio_module.DEFAULT_AGENT_TIMEOUT)
        config_public = cfg.public()
        if not include_explicit:
            config_public = {k: v for k, v in config_public.items() if k != "explicit_env_file"}
        payload = {
            "service": "sn-image-studio",
            "instance_id": "fixture-instance-id",
            "api_version": studio_module.API_VERSION,
            "implementation_version": studio_module.IMPLEMENTATION_VERSION,
            "work_dir": str(self.child.resolve()),
            "data_dir": str(data_dir),
            "max_input_images": studio_module.MAX_INPUT_IMAGES,
            "rewrite_available": bool(bridge.public()["available"]),
            "rewrite_mode": "acp",
            "configuration": config_public,
            "agent": bridge.public(),
        }
        return lambda: payload

    def _run_background(self, port, data_dir, *, output=None):
        out = output if output is not None else io.StringIO()
        previous = os.getcwd()
        os.chdir(self.child)
        try:
            with (
                patch.dict(os.environ, clean_env(), clear=True),
                patch.object(sys, "argv", [
                    "studio.py", "serve", "--background", "--port", str(port), "--data-dir", str(data_dir),
                ]),
                redirect_stdout(out),
            ):
                rc = studio_module.main()
        finally:
            os.chdir(previous)
        return rc, out.getvalue()

    def test_reuse_refused_when_explicit_source_field_missing(self):
        port = free_port()
        data_dir = self.root / "数据 缺失来源"
        self._fake_health_server(port, self._health_factory(data_dir, include_explicit=False))
        rc, out = self._run_background(port, data_dir)
        self.assertEqual(rc, 1, out)
        self.assertEqual(json.loads(out.strip().splitlines()[-1])["status"], "failed")

    def test_new_start_rejects_responder_not_owned_by_this_launch(self):
        port = free_port()
        data_dir = self.root / "数据 竞争"
        self._fake_health_server(port, self._health_factory(data_dir))
        real_probe = studio_module.probe
        calls = {"n": 0}

        def probe_once_free(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return None  # initial check sees a free port: a competitor binds next
            return real_probe(*args, **kwargs)

        with patch.object(studio_module, "probe", side_effect=probe_once_free):
            rc, out = self._run_background(port, data_dir)
        self.assertEqual(rc, 1, out)
        self.assertEqual(json.loads(out.strip().splitlines()[-1])["status"], "failed")
        self.assertFalse((data_dir / "serve-runtime.json").exists(),
                         "no owned child may publish a runtime entry for a foreign responder")
        # The unrelated competitor is never terminated by this launch.
        status, health = http_json(f"http://127.0.0.1:{port}/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["service"], "sn-image-studio")

    def test_new_start_rejects_foreign_health_even_after_runtime_record_written(self):
        port = free_port()
        data_dir = self.root / "数据 竞争时序"
        data_dir.mkdir(parents=True)
        launch_token = "round8-launch-token-fixture"
        owned_runtime = {
            "pid": 43210, "port": port, "launch_token": launch_token,
            "instance_id": "owned-instance-id", "start_ticks": "owned-start-ticks",
        }
        (data_dir / "serve-runtime.json").write_text(
            json.dumps(owned_runtime, ensure_ascii=False), encoding="utf-8",
        )
        healthy = {**self._health_factory(data_dir)(), "instance_id": "competitor-instance-id"}
        calls = {"spawn": 0, "stop_child": 0, "stop_runtime": 0}
        probes = iter([None, healthy])

        class FakeChild:
            pid = 43211

            def poll(self):
                return None

        def fake_popen(*args, **kwargs):
            calls["spawn"] += 1
            return FakeChild()

        def fake_probe(*args, **kwargs):
            return next(probes, healthy)

        with (
            patch.object(studio_module, "probe", side_effect=fake_probe),
            patch.object(
                studio_module, "_probe_health",
                return_value=(healthy, "ok"), create=True,
            ),
            patch.object(studio_module.secrets, "token_hex", return_value=launch_token),
            patch.object(studio_module.subprocess, "Popen", side_effect=fake_popen),
            patch.object(
                studio_module, "_runtime_owned",
                side_effect=lambda runtime, token, asked_port: (
                    runtime == owned_runtime and token == launch_token and asked_port == port
                ),
            ),
            patch.object(
                studio_module, "_stop_launch_child",
                side_effect=lambda child: calls.__setitem__("stop_child", calls["stop_child"] + 1),
            ),
            patch.object(
                studio_module, "_stop_verified_runtime",
                side_effect=lambda directory, token: (
                    calls.__setitem__("stop_runtime", calls["stop_runtime"] + 1) or True
                ),
            ),
        ):
            rc, out = self._run_background(port, data_dir)
        self.assertEqual(rc, 1, out)
        self.assertEqual(json.loads(out.strip().splitlines()[-1])["status"], "failed")
        self.assertEqual(calls, {"spawn": 1, "stop_child": 1, "stop_runtime": 1},
                         "only this launch's owned child/runtime cleanup may run")

    def test_background_health_exposes_public_instance_id_but_never_launch_token(self):
        port = free_port()
        data_dir = self.root / "数据 实例标识"
        launched = launch_background(port, data_dir, self.child)
        self.assertEqual(launched.returncode, 0, launched.stdout + launched.stderr)
        reply = json.loads(launched.stdout.strip().splitlines()[-1])
        self.assertEqual(reply["status"], "ok")
        handle = ServiceHandle(reply["pid"], identity=reply.get("instance_start"))
        self.addCleanup(handle.close)
        status, health = http_json(f"http://127.0.0.1:{port}/api/health")
        self.assertEqual(status, 200, health)
        instance_id = health.get("instance_id")
        self.assertIsInstance(instance_id, str)
        self.assertTrue(instance_id)
        runtime = json.loads((data_dir / "serve-runtime.json").read_text(encoding="utf-8"))
        self.assertEqual(runtime.get("instance_id"), instance_id)
        launch_token = runtime.get("launch_token")
        self.assertTrue(launch_token)
        self.assertFalse("launch_token" in health)
        self.assertFalse(launch_token in json.dumps(health, ensure_ascii=False), "launch token exposed")
        self.assertFalse(launch_token in json.dumps(reply, ensure_ascii=False), "launch token exposed")

    def test_private_references_block_launch_config_and_logs(self):
        key = fake_key()
        path = write_env(self.child / ".env", f"SN_IMAGE_GEN_API_KEY={key}\n"
                         "ALIAS=${SN_LAUNCH_TOKEN}\nSN_IMAGE_GEN_BASE_URL=http://localhost/${ALIAS}\n"
                         "SN_IMAGE_GEN_MODEL=${SN_IMAGE_GEN_API_KEY}\n")
        before = path.read_bytes()
        port, directory = free_port(), self.root / "private"
        result = launch_background(port, directory, self.child)
        self.assertEqual(result.returncode, 0)
        reply = json.loads(result.stdout)
        self.addCleanup(ServiceHandle(reply["pid"], identity=reply["instance_start"]).close)
        token = json.loads((directory / "serve-runtime.json").read_text("utf-8"))["launch_token"]
        self.assertTrue(token)
        url = f"http://127.0.0.1:{port}"
        _, health = http_json(url + "/api/health")
        _, config = http_json(url + "/api/config")
        status, rejected = http_json(url + "/api/config", "POST", config)
        for output in (result.stdout, result.stderr, json.dumps(health), json.dumps(config),
                       json.dumps(rejected), (directory / "server.log").read_text("utf-8")):
            self.assertFalse(token in output or key in output, "private value in public output")
        for view in (reply["configuration"], health["configuration"], config):
            self.assertFalse(view["configured"])
            self.assertNotIn("config_version", view)
        self.assertEqual((status, rejected["error_code"]), (400, "privateConfigReference"))
        self.assertTrue(path.read_bytes() == before)

    def test_r14_declared_secret_aliases_block_outputs_save_and_restart(self):
        for secret_name in ("SN_CHAT_API_KEY", "SN_TEXT_API_KEY", "SN_VISION_API_KEY"):
            with self.subTest(secret=secret_name):
                secret = fake_key()
                path = write_env(
                    self.child / ".env",
                    f"{secret_name}=${{WORKSPACE_VALUE}}\n"
                    "MID=${WORKSPACE_VALUE}\n"
                    "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:19901/${MID}\n",
                )
                before = path.read_bytes()
                attempts = 2 if secret_name == "SN_CHAT_API_KEY" else 1
                for attempt in range(attempts):
                    port = free_port()
                    data_dir = self.root / f"r14 私有引用 {secret_name} {attempt}"
                    result = launch_background(
                        port, data_dir, self.child,
                        extra_env={"WORKSPACE_VALUE": secret},
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    reply = json.loads(result.stdout.strip().splitlines()[-1])
                    handle = ServiceHandle(reply["pid"], identity=reply.get("instance_start"))
                    try:
                        url = f"http://127.0.0.1:{port}"
                        health_status, health = http_json(url + "/api/health")
                        config_status, config = http_json(url + "/api/config")
                        save_status, rejected = http_json(url + "/api/config", "POST", config)
                        self.assertEqual(health_status, 200, health)
                        self.assertEqual(config_status, 200, config)
                        log_text = (data_dir / "server.log").read_text(encoding="utf-8")
                        outputs = (
                            result.stdout, result.stderr,
                            json.dumps(reply, ensure_ascii=False),
                            json.dumps(health, ensure_ascii=False),
                            json.dumps(config, ensure_ascii=False),
                            json.dumps(rejected, ensure_ascii=False),
                            log_text,
                        )
                        for output in outputs:
                            self.assertNotIn(secret, output, "private marker leaked into public output")
                        for view in (reply["configuration"], health["configuration"], config):
                            self.assertFalse(view["configured"])
                            self.assertNotIn("config_version", view)
                        self.assertEqual(
                            (save_status, rejected["error_code"]),
                            (400, "privateConfigReference"),
                        )
                        generation_status, generation = http_json(
                            url + "/api/generations", "POST", {"operation": "generate_image"},
                        )
                        self.assertEqual(
                            (generation_status, generation["error_code"]),
                            (412, "configureBeforeUse"),
                        )
                        self.assertNotIn(secret, json.dumps(generation, ensure_ascii=False))
                        self.assertEqual(path.read_bytes(), before)
                    finally:
                        handle.close()

    def test_make_server_refuses_duplicate_listener(self):
        port = free_port()
        class OccupiedHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = json.dumps({"service": "sn-image-studio"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        occupied = http.server.ThreadingHTTPServer(("127.0.0.1", port), OccupiedHandler)
        self.addCleanup(occupied.server_close)
        self.addCleanup(occupied.shutdown)
        thread = threading.Thread(target=occupied.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        second = None
        try:
            with self.assertRaises(OSError):
                second = studio_module.make_server(port, None, None, None)
        finally:
            if second is not None:
                second.server_close()
        status, health = http_json(f"http://127.0.0.1:{port}/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["service"], "sn-image-studio")

    def test_reuse_rejects_responder_without_matching_runtime_instance(self):
        cases = [
            ("no-runtime", "foreign-instance", None),
            (
                "instance-mismatch", "health-instance",
                {
                    "instance_id": "other-instance", "pid": os.getpid(),
                    "start_ticks": studio_module._process_creation_ticks(os.getpid()),
                    "launch_token": "",
                },
            ),
            (
                "process-mismatch", "shared-instance",
                {
                    "instance_id": "shared-instance", "pid": 999999,
                    "start_ticks": "stale-ticks", "launch_token": "",
                },
            ),
        ]
        for label, health_instance, runtime_template in cases:
            with self.subTest(label=label):
                port = free_port()
                data_dir = self.root / f"数据 复用拒绝 {label}"
                data_dir.mkdir(parents=True, exist_ok=True)
                payload = {**self._health_factory(data_dir)(), "instance_id": health_instance}
                runtime_path = data_dir / "serve-runtime.json"
                before_runtime = None
                if runtime_template is not None:
                    runtime_path.write_text(json.dumps({
                        **runtime_template, "port": port,
                    }, ensure_ascii=False), encoding="utf-8")
                    before_runtime = runtime_path.read_bytes()
                self._fake_health_server(port, lambda p=payload: p)
                rc, out = self._run_background(port, data_dir)
                self.assertEqual(rc, 1, out)
                self.assertEqual(json.loads(out.strip().splitlines()[-1])["status"], "failed")
                if before_runtime is not None:
                    self.assertTrue(runtime_path.read_bytes() == before_runtime,
                                     "reuse rejection must not modify another instance's runtime record")
                status, health = http_json(f"http://127.0.0.1:{port}/api/health")
                self.assertEqual(status, 200)
                self.assertEqual(health["service"], "sn-image-studio")

    def _fixed_health_payload(self, data_dir, *, api_version=None, include_api_version=True,
                              with_config_version=True, implementation="1.2.0"):
        cfg = studio_module.Configuration(None, cwd=self.child, environ=clean_env())
        bridge = studio_module.AgentBridge(None, None, studio_module.DEFAULT_AGENT_TIMEOUT)
        config_public = cfg.public()
        if not with_config_version:
            config_public.pop("config_version", None)
        payload = {
            "service": "sn-image-studio",
            "instance_id": "fixed-instance-id",
            "implementation_version": implementation,
            "work_dir": str(self.child.resolve()),
            "data_dir": str(data_dir),
            "max_input_images": studio_module.MAX_INPUT_IMAGES,
            "rewrite_available": bool(bridge.public()["available"]),
            "rewrite_mode": "acp",
            "configuration": config_public,
            "agent": bridge.public(),
        }
        if include_api_version:
            payload["api_version"] = api_version
        return payload

    def test_fixed_old_protocol_health_response_is_refused_and_service_survives(self):
        for label, overrides in (
            ("old-api-5", {"api_version": 5, "with_config_version": False}),
            ("missing-api", {"include_api_version": False}),
        ):
            with self.subTest(label=label):
                port = free_port()
                data_dir = self.root / f"数据 旧协议 {label}"
                payload = self._fixed_health_payload(data_dir, **overrides)
                self._fake_health_server(port, lambda p=payload: p)
                rc, out = self._run_background(port, data_dir)
                self.assertEqual(rc, 1, out)
                self.assertEqual(json.loads(out.strip().splitlines()[-1])["status"], "failed")
                self.assertFalse((data_dir / "serve-runtime.json").exists(),
                                 "a rejected old service must never be adopted or killed")
                status, health = http_json(f"http://127.0.0.1:{port}/api/health")
                self.assertEqual(status, 200)
                self.assertEqual(health["service"], "sn-image-studio")

    def test_fixed_new_protocol_health_response_is_reused(self):
        port = free_port()
        data_dir = self.root / "数据 新协议复用"
        instance_id = "reuse-instance-id"
        payload = self._fixed_health_payload(data_dir, api_version=6)
        payload["instance_id"] = instance_id
        data_dir.mkdir(parents=True, exist_ok=True)
        runtime_path = data_dir / "serve-runtime.json"
        runtime_path.write_text(json.dumps({
            "pid": os.getpid(), "port": port, "instance_id": instance_id,
            "launch_token": "", "start_ticks": studio_module._process_creation_ticks(os.getpid()),
        }, ensure_ascii=False), encoding="utf-8")
        runtime_before = runtime_path.read_bytes()
        self._fake_health_server(port, lambda: payload)
        with patch.object(
            studio_module.subprocess, "Popen",
            side_effect=AssertionError("reuse must not launch a child"),
        ):
            rc, out = self._run_background(port, data_dir)
        self.assertEqual(rc, 0, out)
        reply = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(reply["reused"], reply)
        self.assertEqual(reply["configuration"]["env_file"], str(self.parent / ".env"))
        self.assertTrue(runtime_path.read_bytes() == runtime_before,
                         "reuse must keep the matched runtime record unchanged")

    def test_launcher_timeout_stops_owned_service_tree_without_orphan(self):
        port = free_port()
        data_dir = self.root / "数据 超时清理"
        spawned, spawn_side_effect = self._capture_popen()
        caught = None
        rc = None
        out = ""
        observed = {}
        try:
            try:
                with (
                    patch.object(studio_module, "probe", return_value=None),
                    patch.object(
                        studio_module, "_probe_health",
                        return_value=(None, "connection"), create=True,
                    ),
                    patch.object(studio_module.subprocess, "Popen", side_effect=spawn_side_effect),
                ):
                    rc, out = self._run_background(port, data_dir)
            except BaseException as exc:
                caught = exc
            observed = self._observe_after_launcher(port, data_dir)
        finally:
            self._cleanup_captured_launch(spawned, data_dir)
        self.assertIsNone(caught, repr(caught))
        self.assertEqual(rc, 1, out)
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(payload.get("status"), "failed", payload)
        self.assertEqual(payload.get("error_code"), "startupTimeout", payload)
        self.assertFalse(observed["process_alive"], "the owned background server must not survive a timeout")
        self.assertFalse(observed["responsive"], "health endpoint must stop responding after launcher timeout")
        self.assertFalse(observed["port_open"], "listener port must close after launcher timeout")
        with socket.socket() as probe_sock:
            probe_sock.bind(("127.0.0.1", port))

    def test_probe_rejects_malformed_health_structures(self):
        baseline = {
            "service": "sn-image-studio",
            "instance_id": "fixture-instance-id",
            "api_version": studio_module.API_VERSION,
            "implementation_version": studio_module.IMPLEMENTATION_VERSION,
            "work_dir": str(self.child.resolve()),
            "data_dir": str(self.root / "数据 严格响应"),
            "max_input_images": studio_module.MAX_INPUT_IMAGES,
            "rewrite_available": False,
            "rewrite_mode": "acp",
            "configuration": {"explicit_env_file": False},
            "agent": {"launch_id": "fixture-agent"},
        }
        wrong_types = {
            **baseline,
            "instance_id": 99,
            "api_version": "6",
            "implementation_version": 7,
            "work_dir": 123,
            "data_dir": None,
            "max_input_images": "5",
            "rewrite_available": 1,
            "rewrite_mode": 5,
            "configuration": ["bad"],
            "agent": "bad",
        }
        variants = [
            ("empty-array", b"[]"),
            ("json-null", b"null"),
            ("json-string", b'"sn-image-studio"'),
            ("invalid-json", b"{"),
            ("configuration-null", json.dumps({**baseline, "configuration": None}).encode()),
            ("agent-null", json.dumps({**baseline, "agent": None}).encode()),
            ("wrong-field-types", json.dumps(wrong_types).encode()),
            ("missing-instance", json.dumps({
                k: v for k, v in baseline.items() if k != "instance_id"
            }).encode()),
            ("empty-instance", json.dumps({**baseline, "instance_id": ""}).encode()),
            ("empty-service", json.dumps({**baseline, "service": ""}).encode()),
        ]
        for label, raw in variants:
            with self.subTest(label=label):
                port = free_port()
                response_body = raw

                class Handler(http.server.BaseHTTPRequestHandler):
                    payload = response_body

                    def log_message(self, *args):
                        pass

                    def do_GET(self):
                        body = type(self).payload
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    result = studio_module.probe(port)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(5)
                self.assertIsNone(result, f"malformed health must be rejected: {label}")

    def _capture_popen(self):
        spawned = []
        real_popen = studio_module.subprocess.Popen

        def is_owned_serve(command, env):
            if not isinstance(env, dict):
                return False
            token = env.get("SN_LAUNCH_TOKEN")
            if not isinstance(token, str) or not token:
                return False
            if not isinstance(command, (list, tuple)):
                return False
            parts = [
                os.fspath(part) if isinstance(part, (str, os.PathLike)) else None
                for part in command
            ]
            if any(part is None for part in parts):
                return False
            return "serve" in parts and any(Path(part).name == "studio.py" for part in parts)

        def spawn(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            command = args[0] if args else kwargs.get("args", ())
            env = kwargs.get("env") or {}
            if is_owned_serve(command, env):
                spawned.append({
                    "child": child,
                    "token": env.get("SN_LAUNCH_TOKEN"),
                    "pid": child.pid,
                    "identity": studio_module._process_creation_ticks(child.pid),
                    "command": tuple(command),
                })
            return child

        return spawned, spawn

    def _cleanup_captured_launch(self, spawned, data_dir):
        failures = []
        for entry in list(spawned):
            child = entry.get("child") if isinstance(entry, dict) else entry[0]
            token = entry.get("token") if isinstance(entry, dict) else entry[1]
            pid = entry.get("pid") if isinstance(entry, dict) else getattr(child, "pid", None)
            identity = entry.get("identity") if isinstance(entry, dict) else None
            if child is not None:
                if child.poll() is not None:
                    pass
                elif not isinstance(pid, int):
                    failures.append("测试兜底清理失败：进程标识无效，未发送终止信号")
                else:
                    state, current = studio_module._runtime_process_state(pid)
                    if state == "dead":
                        pass
                    elif state == "unavailable":
                        failures.append(
                            f"测试兜底清理失败：进程身份无法确认（pid {pid}），未发送终止信号"
                        )
                    elif identity is None or current != identity:
                        failures.append(
                            f"测试兜底清理失败：进程身份不一致（pid {pid}），未发送终止信号"
                        )
                    else:
                        try:
                            studio_module._stop_launch_child(child)
                        except Exception as exc:
                            failures.append(studio_module._cleanup_failure_text(
                                "测试兜底启动子进程清理失败", exc,
                            ))
            if isinstance(token, str) and token:
                try:
                    studio_module._stop_verified_runtime(data_dir, token)
                except Exception as exc:
                    failures.append(studio_module._cleanup_failure_text(
                        "测试兜底运行记录实例清理失败", exc,
                    ))
        if failures:
            raise AssertionError("；".join(failures))

    def _observe_after_launcher(self, port, data_dir):
        process_alive = False
        process_state = "unknown"
        server_pid = None
        runtime_instance_id = None
        health_instance_id = None
        try:
            runtime = json.loads((data_dir / "serve-runtime.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            runtime = None
        if isinstance(runtime, dict):
            server_pid = runtime.get("pid")
            runtime_instance_id = runtime.get("instance_id")
            ticks = runtime.get("start_ticks")
            if isinstance(server_pid, int) and ticks is not None:
                process_state, identity = studio_module._runtime_process_state(server_pid)
                process_alive = process_state == "alive" and identity == ticks
        responsive = False
        try:
            status, payload = http_json(f"http://127.0.0.1:{port}/api/health", timeout=1)
            responsive = (
                status == 200 and isinstance(payload, dict)
                and payload.get("service") == "sn-image-studio"
            )
            if responsive:
                health_instance_id = payload.get("instance_id")
        except OSError:
            pass
        with socket.socket() as check_sock:
            check_sock.settimeout(1)
            port_open = check_sock.connect_ex(("127.0.0.1", port)) == 0
        return {
            "process_alive": process_alive, "process_state": process_state,
            "responsive": responsive, "port_open": port_open, "pid": server_pid,
            "instance_id": runtime_instance_id, "health_instance_id": health_instance_id,
        }

    def test_real_child_malformed_health_responses_cleanup_without_residual(self):
        cases = [
            ("empty-array", lambda value: []),
            ("configuration-null", lambda value: {**value, "configuration": None}),
            ("agent-null", lambda value: {**value, "agent": None}),
            ("invalid-json", lambda value: (_ for _ in ()).throw(
                json.JSONDecodeError("invalid json", "{", 0))),
            ("wrong-types", lambda value: {
                **value, "configuration": "bad", "agent": [], "work_dir": 123,
                "data_dir": None, "api_version": "6", "implementation_version": 7,
                "max_input_images": "5", "rewrite_available": 1, "rewrite_mode": 5,
                "instance_id": None,
            }),
        ]
        for label, mutate in cases:
            with self.subTest(label=label):
                port = free_port()
                data_dir = self.root / f"数据 异常健康 {label}"
                real_api = studio_module.api_call
                state = {"health_calls": 0}

                def wrapped(asked_port, route, body=None, timeout=5, *,
                            _real=real_api, _mutate=mutate, _state=state, _port=port):
                    if asked_port == _port and route == "/api/health":
                        _state["health_calls"] += 1
                        if _state["health_calls"] == 1:
                            raise OSError("initial probe sees free port")
                    result = _real(asked_port, route, body=body, timeout=timeout)
                    if asked_port == _port and route == "/api/health":
                        return _mutate(result)
                    return result

                spawned, spawn_side_effect = self._capture_popen()
                caught = None
                rc = None
                out = ""
                observed = {}
                try:
                    try:
                        with (
                            patch.object(studio_module, "api_call", side_effect=wrapped),
                            patch.object(studio_module.subprocess, "Popen", side_effect=spawn_side_effect),
                        ):
                            rc, out = self._run_background(port, data_dir)
                    except BaseException as exc:
                        caught = exc
                    observed = self._observe_after_launcher(port, data_dir)
                finally:
                    self._cleanup_captured_launch(spawned, data_dir)
                self.assertIsNone(caught, f"launcher crashed instead of cleaning up: {caught!r}")
                self.assertEqual(rc, 1, out)
                payload = json.loads(out.strip().splitlines()[-1])
                self.assertEqual(payload.get("status"), "failed", payload)
                self.assertEqual(payload.get("error_code"), "healthResponseInvalid", payload)
                self.assertFalse(
                    observed["process_alive"],
                    f"owned server alive after launcher returned (pid={observed['pid']})",
                )
                self.assertFalse(observed["responsive"], "health endpoint still responsive after launcher returned")
                self.assertFalse(observed["port_open"], "port still listening after launcher returned")
                with socket.socket() as probe_sock:
                    probe_sock.bind(("127.0.0.1", port))

    def test_real_child_keyboard_interrupt_during_startup_cleans_owned_service(self):
        port = free_port()
        data_dir = self.root / "数据 启动中断"
        real_api = studio_module.api_call
        state = {"initial": True}

        def wrapped(asked_port, route, body=None, timeout=5):
            if asked_port == port and route == "/api/health":
                if state["initial"]:
                    state["initial"] = False
                    raise OSError("initial probe sees free port")
                real_api(asked_port, route, body=body, timeout=timeout)
                raise KeyboardInterrupt("r10-startup-interrupt")
            return real_api(asked_port, route, body=body, timeout=timeout)

        spawned, spawn_side_effect = self._capture_popen()
        caught = None
        rc = None
        out = ""
        observed = {}
        try:
            try:
                with (
                    patch.object(studio_module, "api_call", side_effect=wrapped),
                    patch.object(studio_module.subprocess, "Popen", side_effect=spawn_side_effect),
                ):
                    rc, out = self._run_background(port, data_dir)
            except BaseException as exc:
                caught = exc
            observed = self._observe_after_launcher(port, data_dir)
        finally:
            self._cleanup_captured_launch(spawned, data_dir)
        self.assertIsInstance(caught, KeyboardInterrupt)
        self.assertIn("r10-startup-interrupt", str(caught))
        self.assertIsNone(rc, "interrupted startup must not report success")
        self.assertFalse(
            observed["process_alive"],
            f"owned server alive after interrupt return (pid={observed['pid']})",
        )
        self.assertFalse(observed["responsive"], "health endpoint still responsive after interrupt return")
        self.assertFalse(observed["port_open"], "port still listening after interrupt return")

    def test_launch_failure_reports_original_reason_and_cleanup_failure_without_token(self):
        port = free_port()
        data_dir = self.root / "数据 清理失败信息"
        launch_token = "fixture-" + os.urandom(16).hex()
        healthy = {**self._health_factory(data_dir)(), "instance_id": "competitor-instance"}

        class FakeChild:
            pid = 43211

            def poll(self):
                return None

        with (
            patch.object(studio_module, "probe", side_effect=[None, healthy]),
            patch.object(
                studio_module, "_probe_health",
                side_effect=[(healthy, "ok")], create=True,
            ),
            patch.object(studio_module.secrets, "token_hex", return_value=launch_token),
            patch.object(studio_module.subprocess, "Popen", return_value=FakeChild()),
            patch.object(
                studio_module, "_stop_launch_child",
                side_effect=RuntimeError("SECRET-CHILD-CLEANUP-MARKER"),
            ),
            patch.object(
                studio_module, "_stop_verified_runtime",
                side_effect=RuntimeError("SECRET-RUNTIME-CLEANUP-MARKER"),
            ),
        ):
            rc, out = self._run_background(port, data_dir)
        self.assertEqual(rc, 1, out)
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(payload.get("status"), "failed", payload)
        self.assertEqual(payload.get("error_code"), "launchOwnershipMismatch", payload)
        error = payload.get("error", "")
        self.assertIn("健康检查", error)
        self.assertIn("启动子进程清理失败", error)
        self.assertIn("运行记录实例清理失败", error)
        self.assertNotIn("SECRET-CHILD-CLEANUP-MARKER", out)
        self.assertNotIn("SECRET-RUNTIME-CLEANUP-MARKER", out)
        self.assertFalse(launch_token in out, "launch token exposed")

    def test_launch_failure_categories_and_marker_redaction(self):
        class AliveChild:
            pid = 43211

            def poll(self):
                return None

        class ExitedChild:
            pid = 43212
            returncode = 7

            def poll(self):
                return 7

        def run_case(port, side_effect, *, child=None, expected=None, forbidden=()):
            data_dir = self.root / f"数据 失败分类 {expected[0]}"
            with (
                patch.object(studio_module, "probe", return_value=None),
                patch.object(
                    studio_module, "_probe_health", side_effect=side_effect, create=True,
                ),
                patch.object(
                    studio_module.subprocess, "Popen",
                    return_value=child if child is not None else AliveChild(),
                ),
                patch.object(studio_module, "_stop_launch_child", return_value=None),
                patch.object(studio_module, "_stop_verified_runtime", return_value=False),
            ):
                rc, out = self._run_background(port, data_dir)
            payload = json.loads(out.strip().splitlines()[-1])
            self.assertEqual(rc, 1, out)
            self.assertEqual(payload.get("status"), "failed", payload)
            self.assertEqual(payload.get("error_code"), expected[0], payload)
            self.assertIn(expected[1], payload.get("error", ""), payload)
            for marker in forbidden:
                self.assertNotIn(marker, out, f"raw marker leaked into failure output: {marker}")

        run_case(
            free_port(), [(None, "malformed")],
            expected=("healthResponseInvalid", "健康响应格式异常"),
        )
        run_case(
            free_port(), [(None, "status")],
            expected=("healthStatusInvalid", "健康响应状态异常"),
        )
        run_case(
            free_port(), lambda *a, **k: (None, "connection"),
            expected=("startupTimeout", "启动超时"),
        )
        run_case(
            free_port(), [(None, "connection")], child=ExitedChild(),
            expected=("childExited", "子进程在就绪前退出"),
            forbidden=("exit-marker-not-present",),
        )

        structured_port = free_port()
        marker_data_dir = self.root / "数据 标记响应"
        base_healthy = self._health_factory(marker_data_dir)()
        marker_healthy = {
            **base_healthy,
            "configuration": {
                **base_healthy["configuration"],
                "env_file": "FOREIGN-PATH-MARKER-R10",
                "save_target": "FOREIGN-SAVE-MARKER-R10",
            },
            "work_dir": "FOREIGN-WORK-MARKER-R10",
        }
        marker_data_dir.mkdir(parents=True, exist_ok=True)
        with (
            patch.object(studio_module, "probe", side_effect=[None, marker_healthy]),
            patch.object(
                studio_module, "_probe_health",
                side_effect=[(marker_healthy, "ok")], create=True,
            ),
            patch.object(studio_module.subprocess, "Popen", return_value=AliveChild()),
            patch.object(studio_module, "_stop_launch_child", return_value=None),
            patch.object(studio_module, "_stop_verified_runtime", return_value=False),
        ):
            rc, out = self._run_background(structured_port, marker_data_dir)
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(rc, 1, out)
        self.assertEqual(payload.get("error_code"), "launchOwnershipMismatch", payload)
        self.assertIn("健康检查", payload.get("error", ""))
        for marker in (
            "FOREIGN-PATH-MARKER-R10", "FOREIGN-SAVE-MARKER-R10", "FOREIGN-WORK-MARKER-R10",
        ):
            self.assertNotIn(marker, out)

        exception_port = free_port()
        exception_dir = self.root / "数据 异常脱敏"
        with (
            patch.object(
                studio_module, "probe",
                side_effect=[None, ValueError("RAW-EXCEPTION-MARKER-R10")],
            ),
            patch.object(
                studio_module, "_probe_health",
                side_effect=ValueError("RAW-EXCEPTION-MARKER-R10"), create=True,
            ),
            patch.object(studio_module.subprocess, "Popen", return_value=AliveChild()),
            patch.object(studio_module, "_stop_launch_child", return_value=None),
            patch.object(studio_module, "_stop_verified_runtime", return_value=False),
        ):
            rc, out = self._run_background(exception_port, exception_dir)
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(rc, 1, out)
        self.assertEqual(payload.get("error_code"), "launchCheckFailed", payload)
        self.assertIn("启动校验异常", payload.get("error", ""))
        self.assertNotIn("RAW-EXCEPTION-MARKER-R10", out)

    def test_launch_interrupt_cleans_and_preserves_original_interrupt_with_cleanup_notes(self):
        port = free_port()
        data_dir = self.root / "数据 中断失败"
        launch_token = "fixture-" + os.urandom(16).hex()

        class FakeChild:
            pid = 43211

            def poll(self):
                return None

        with (
            patch.object(studio_module, "probe", side_effect=[None, KeyboardInterrupt("old-loop-interrupt")]),
            patch.object(
                studio_module, "_probe_health",
                side_effect=KeyboardInterrupt("r10-interrupt-marker"), create=True,
            ),
            patch.object(studio_module.secrets, "token_hex", return_value=launch_token),
            patch.object(studio_module.subprocess, "Popen", return_value=FakeChild()),
            patch.object(
                studio_module, "_stop_launch_child",
                side_effect=RuntimeError("SECRET-CHILD-INTERRUPT-CLEANUP"),
            ),
            patch.object(
                studio_module, "_stop_verified_runtime",
                side_effect=RuntimeError("SECRET-RUNTIME-INTERRUPT-CLEANUP"),
            ),
        ):
            with self.assertRaises(KeyboardInterrupt) as ctx:
                self._run_background(port, data_dir)
        self.assertIn("r10-interrupt-marker", str(ctx.exception))
        notes = "\n".join(getattr(ctx.exception, "__notes__", []))
        self.assertIn("清理失败", notes)
        self.assertIn("启动子进程清理失败", notes)
        self.assertIn("运行记录实例清理失败", notes)
        self.assertNotIn("SECRET-CHILD-INTERRUPT-CLEANUP", notes)
        self.assertNotIn("SECRET-RUNTIME-INTERRUPT-CLEANUP", notes)
        self.assertFalse(launch_token in notes, "launch token exposed")

    def test_stop_launch_child_windows_taskkill_nonzero_reports_unconfirmed_tree(self):
        class FakeOs:
            name = "nt"

        class FakeChild:
            def __init__(self):
                self.pid = 43211
                self.alive = True
                self.wait_calls = 0

            def poll(self):
                return None if self.alive else 0

            def wait(self, timeout=None):
                self.wait_calls += 1
                self.alive = False
                return 0

        class FakeResult:
            returncode = 5
            stdout = b"TASKKILL-RAW-STDOUT-MARKER"
            stderr = b"TASKKILL-RAW-STDERR-MARKER"

        fake = FakeChild()
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(studio_module, "os", FakeOs()),
                patch.object(studio_module.subprocess, "run", return_value=FakeResult()) as run,
            ):
                failures = studio_module._cleanup_launch_owned(
                    Path(tmp), fake, "fixture-token-" + os.urandom(16).hex(),
                )
        self.assertEqual(fake.wait_calls, 1)
        run.assert_called_once()
        self.assertFalse(fake.alive)
        joined = "；".join(failures)
        self.assertIn("启动子进程清理失败", joined)
        self.assertIn("Windows 进程树终止命令返回非零（5）", joined)
        self.assertIn("无法确认后代进程已退出", joined)
        self.assertNotIn("TASKKILL-RAW-STDOUT-MARKER", joined)
        self.assertNotIn("TASKKILL-RAW-STDERR-MARKER", joined)


    def test_probe_classifies_http_error_status(self):
        port = free_port()

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = b'{"service":"sn-image-studio"}'
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            classified = studio_module._probe_health(port)
            probe_value = studio_module.probe(port)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.assertEqual(classified, (None, "status"))
        self.assertIsNone(probe_value)

    def test_runtime_cleanup_identity_unverifiable_reports_unconfirmed(self):
        class DoneChild:
            pid = 43211

            def poll(self):
                return 0

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            token = "fixture-" + os.urandom(16).hex()
            pid, ticks = 43210, 12345
            (data_dir / "serve-runtime.json").write_text(json.dumps({
                "pid": pid, "port": free_port(), "instance_id": "i",
                "launch_token": token, "start_ticks": ticks,
            }), encoding="utf-8")
            with (
                patch.object(studio_module, "_terminate_verified_pid", return_value=False),
                patch.object(studio_module, "_process_creation_ticks", return_value=None),
                patch.object(
                    studio_module, "_runtime_process_state",
                    return_value=("unavailable", None), create=True,
                ),
                patch.object(
                    studio_module.time, "monotonic", side_effect=[0.0, 10.0],
                ),
                patch.object(studio_module.time, "sleep", return_value=None),
            ):
                failures = studio_module._cleanup_launch_owned(data_dir, DoneChild(), token)
        joined = "；".join(failures)
        self.assertIn("运行记录实例清理失败", joined)
        self.assertIn("未确认退出", joined)
        self.assertFalse(token in joined, "launch token exposed")

    def test_runtime_cleanup_confirmed_dead_or_reused_identity_has_no_failure(self):
        class DoneChild:
            pid = 43211

            def poll(self):
                return 0

        for state_identity in ((("dead", None)), (("alive", 67890))):
            with self.subTest(state_identity=state_identity):
                with tempfile.TemporaryDirectory() as tmp:
                    data_dir = Path(tmp)
                    token = "fixture-" + os.urandom(16).hex()
                    (data_dir / "serve-runtime.json").write_text(json.dumps({
                        "pid": 43210, "port": free_port(), "instance_id": "i",
                        "launch_token": token, "start_ticks": 12345,
                    }), encoding="utf-8")
                    with (
                        patch.object(studio_module, "_terminate_verified_pid", return_value=False),
                        patch.object(studio_module, "_process_creation_ticks", return_value=None),
                        patch.object(
                            studio_module, "_runtime_process_state",
                            return_value=state_identity, create=True,
                        ),
                    ):
                        failures = studio_module._cleanup_launch_owned(
                            data_dir, DoneChild(), token,
                        )
                self.assertEqual(failures, [])

    def test_runtime_process_state_detects_real_live_and_dead_process(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            state, ticks = studio_module._runtime_process_state(proc.pid)
            self.assertEqual(state, "alive")
            self.assertIsNotNone(ticks)
            self.assertFalse(studio_module._runtime_instance_stopped(proc.pid, ticks))
            proc.terminate()
            proc.wait(timeout=10)
            deadline = time.monotonic() + 5
            stopped = False
            while time.monotonic() < deadline:
                if studio_module._runtime_instance_stopped(proc.pid, ticks):
                    stopped = True
                    break
                time.sleep(0.05)
            self.assertTrue(stopped, "terminated process must be confirmed stopped")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)

    def _r12_output_failure(self, label, fault, *, cleanup_failure=False):
        port = free_port()
        data_dir = self.root / f"r12 输出失败 {label}"
        spawned, spawn_side_effect = self._capture_popen()
        state = {"success_seen": False, "faults": 0}

        class FailingOutput(io.StringIO):
            def write(self, value):
                if '"instance_start"' in value:
                    state["success_seen"] = True
                if fault == "pipe" or (fault.startswith("write") and '"instance_start"' in value):
                    state["faults"] += 1
                    if fault == "pipe":
                        raise BrokenPipeError("SECRET-P2-PIPE")
                    if fault == "write-interrupt":
                        raise KeyboardInterrupt("SECRET-P2-PRINT-INTERRUPT-MARKER")
                    if fault == "write-runtime":
                        raise RuntimeError("SECRET-P2-RUNTIME")
                    raise OSError("SECRET-P2-WRITE")
                return super().write(value)

            def flush(self):
                if not self.closed and fault.startswith("flush") and not state["faults"]:
                    state["faults"] += 1
                    if fault == "flush-interrupt":
                        raise KeyboardInterrupt("SECRET-P2-FLUSH-INTERRUPT")
                    raise OSError("SECRET-P2-FLUSH")
                super().flush()

        output, diagnostic = FailingOutput(), io.StringIO()

        real_stop = studio_module._stop_launch_child

        def stop_then_fail(child):
            real_stop(child)
            raise RuntimeError("SECRET-P2-CLEANUP-MARKER")

        caught = None
        rc = None
        observed = {}
        try:
            try:
                with (
                    redirect_stderr(diagnostic),
                    patch.object(
                        studio_module, "_stop_launch_child",
                        side_effect=stop_then_fail if cleanup_failure else real_stop,
                    ),
                    patch.object(studio_module.subprocess, "Popen", side_effect=spawn_side_effect),
                ):
                    rc, _ = self._run_background(port, data_dir, output=output)
            except BaseException as exc:
                caught = exc
            observed = self._observe_after_launcher(port, data_dir)
        finally:
            self._cleanup_captured_launch(spawned, data_dir)
        return {
            "state": state, "caught": caught, "rc": rc, "out": output.getvalue(),
            "err": diagnostic.getvalue(),
            "observed": observed, "spawned": spawned, "port": port, "data_dir": data_dir,
        }

    def _assert_owned_token(self, captured, recorded):
        self.assertTrue(
            isinstance(captured, str) and bool(captured) and captured == recorded,
            "runtime token must match the captured launch",
        )

    def test_ownership_assertion_never_reports_token_values(self):
        with self.assertRaises(AssertionError) as caught:
            self._assert_owned_token("captured-marker", "recorded-marker")
        self.assertNotIn("marker", str(caught.exception))

    def test_closed_stdout_preserves_launch_failure(self):
        for flags in ([], ["-u"]):
            for port, expected in ((0, "launchFailed"), (free_port(), "launchOutputFailed")):
                with self.subTest(flags=flags, port=port):
                    directory = self.root / f"pipe-{port}"
                    reader, writer = os.pipe()
                    os.close(reader)
                    with os.fdopen(writer, "wb") as out:
                        result = subprocess.run(
                            [sys.executable, *flags, "-X", "utf8", str(STUDIO_CLI), "serve",
                             "--background", "--port", str(port), "--data-dir", str(directory)],
                            cwd=self.child, env=clean_env(), stdout=out, stderr=subprocess.PIPE, timeout=60,
                            check=False,
                        )
                    if port:
                        runtime = json.loads((directory / "serve-runtime.json").read_text("utf-8"))
                        self.addCleanup(ServiceHandle(runtime["pid"], identity=runtime["start_ticks"]).close)
                        observed = self._observe_after_launcher(port, directory)
                        self.assertFalse(observed["process_alive"] or observed["port_open"])
                    else:
                        self.assertFalse(directory.exists())
                    self.assertEqual(result.returncode, 1)
                    diagnostic = json.loads(result.stderr)
                    self.assertEqual(diagnostic["status"], "failed")
                    self.assertEqual(diagnostic["error_code"], expected)

    def test_failed_health_and_closed_stdout_preserve_cleanup_summary(self):
        real_probe = studio_module._probe_health

        def malformed_once_ready(port):
            value, kind = real_probe(port)
            return (None, "malformed") if value is not None else (value, kind)

        with patch.object(studio_module, "_probe_health", side_effect=malformed_once_ready):
            result = self._r12_output_failure("malformed", "pipe", cleanup_failure=True)
        self.assertIsNone(result["caught"])
        self.assertEqual(result["rc"], 1)
        self.assertEqual(result["state"]["faults"], 1)
        self.assertTrue(result["observed"]["instance_id"])
        self.assertFalse(result["observed"]["process_alive"] or result["observed"]["port_open"])
        payload = json.loads(result["err"])
        self.assertEqual(payload["error_code"], "healthResponseInvalid")
        self.assertIn("启动子进程清理失败", payload["error"])
        self.assertIn("RuntimeError", payload["error"])
        self.assertNotIn("SECRET-P2-", result["out"] + result["err"])

    def test_r12_success_output_failures_clean_real_owned_service(self):
        def assert_cleaned(result, label):
            observed = result["observed"]
            self.assertTrue(result["state"]["success_seen"], label)
            self.assertEqual(result["state"]["faults"], 1)
            self.assertTrue(observed.get("instance_id"), f"{label}: no owned instance observed")
            self.assertEqual(len(result["spawned"]), 1, label)
            entry = result["spawned"][0]
            runtime = json.loads(
                (result["data_dir"] / "serve-runtime.json").read_text(encoding="utf-8")
            )
            self._assert_owned_token(entry["token"], runtime.get("launch_token"))
            self.assertEqual(observed.get("pid"), runtime.get("pid", -1),
                             f"{label}: runtime must describe the recorded owned instance")
            self.assertFalse(
                observed["process_alive"],
                f"{label}: owned server alive after launcher returned (pid={observed.get('pid')})",
            )
            self.assertFalse(observed["responsive"], f"{label}: health endpoint still responsive")
            self.assertFalse(observed["port_open"], f"{label}: port still listening")
            with socket.socket() as probe_sock:
                probe_sock.bind(("127.0.0.1", result["port"]))

        for label, fault, cleanup_failure in (
            ("print-oserror", "write", False),
            ("flush-oserror", "flush", False),
            ("pipe", "pipe", False),
            ("print-oserror-cleanup-failure", "write", True),
            ("runtime-cleanup-failure", "write-runtime", True),
        ):
            with self.subTest(label=label):
                result = self._r12_output_failure(label, fault, cleanup_failure=cleanup_failure)
                assert_cleaned(result, label)
                self.assertIsNone(result["caught"], repr(result["caught"]))
                self.assertEqual(result["rc"], 1, result["out"])
                self.assertEqual(len(result["out"].splitlines()), int(fault == "flush"))
                payload = json.loads(result["err"])
                self.assertEqual(payload.get("status"), "failed", payload)
                self.assertEqual(payload["error_code"], "launchOutputFailed")
                self.assertNotIn("SECRET-P2-", result["out"] + result["err"])
                if cleanup_failure:
                    self.assertIn("启动子进程清理失败", payload.get("error", ""), payload)
                    self.assertIn("RuntimeError", payload.get("error", ""), payload)
                if label == "flush-oserror":
                    lines = result["out"].strip().splitlines()
                    self.assertEqual(json.loads(lines[0]).get("status"), "ok")
                self._promote_captured_cleanup(result["spawned"])

        result = self._r12_output_failure("flush-interrupt", "flush-interrupt")
        assert_cleaned(result, "flush-interrupt")
        self.assertIsInstance(result["caught"], KeyboardInterrupt)
        self.assertIsNone(result["rc"])

        result = self._r12_output_failure(
            "keyboard-interrupt", "write-interrupt", cleanup_failure=False,
        )
        assert_cleaned(result, "keyboard-interrupt")
        self.assertIsInstance(result["caught"], KeyboardInterrupt)
        self.assertIn("SECRET-P2-PRINT-INTERRUPT-MARKER", str(result["caught"]))
        self.assertIsNone(result["rc"])
        self._promote_captured_cleanup(result["spawned"])

        result = self._r12_output_failure(
            "keyboard-interrupt-cleanup-failure", "write-interrupt", cleanup_failure=True,
        )
        assert_cleaned(result, "keyboard-interrupt-cleanup-failure")
        error = result["caught"]
        self.assertIsInstance(error, KeyboardInterrupt)
        self.assertIn("SECRET-P2-PRINT-INTERRUPT-MARKER", str(error))
        notes = "\n".join(getattr(error, "__notes__", []))
        self.assertIn("清理失败", notes)
        self.assertIn("启动子进程清理失败", notes)
        self.assertIn("RuntimeError", notes)
        self.assertNotIn("SECRET-P2-", notes)
        self.assertNotIn("SECRET-P2-", result["out"])
        self._promote_captured_cleanup(result["spawned"])

    def _promote_captured_cleanup(self, spawned):
        for entry in spawned:
            child = entry["child"] if isinstance(entry, dict) else entry[0]
            if child.poll() is None:
                studio_module._stop_launch_child(child)

    def test_r12_log_close_failure_after_spawn_cleans_real_owned_service(self):
        for error_type in (OSError, RuntimeError):
            with self.subTest(error_type=error_type):
                self._check_log_close_failure(error_type)

    def _check_log_close_failure(self, error_type):
        port = free_port()
        data_dir = self.root / f"r12 日志关闭失败 {error_type.__name__}"
        log_path = data_dir / "server.log"
        spawned, spawn_side_effect = self._capture_popen()
        real_open = Path.open
        real_stop = studio_module._stop_launch_child

        def stop(child):
            real_stop(child)
            if error_type is RuntimeError:
                raise RuntimeError("SECRET-P2-CLEANUP-MARKER")

        class FailingCloseLog:
            def __init__(self, wrapped):
                self._wrapped = wrapped
                self.closed = False

            def __enter__(self):
                self._wrapped.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                self._wrapped.close()
                self.closed = True
                if exc_type is None:
                    raise error_type("SECRET-P2-LOG-CLOSE-MARKER")
                return False

            def __getattr__(self, name):
                return getattr(self._wrapped, name)

        def wrapped_open(path_self, *args, **kwargs):
            handle = real_open(path_self, *args, **kwargs)
            if Path(path_self) == log_path:
                return FailingCloseLog(handle)
            return handle

        caught = None
        rc = None
        out = ""
        observed = {}
        try:
            try:
                with (
                    patch.object(Path, "open", new=wrapped_open),
                    patch.object(studio_module, "_stop_launch_child", side_effect=stop),
                    patch.object(studio_module.subprocess, "Popen", side_effect=spawn_side_effect),
                ):
                    rc, out = self._run_background(port, data_dir)
            except BaseException as exc:
                caught = exc
            observed = self._observe_after_launcher(port, data_dir)
        finally:
            self._cleanup_captured_launch(spawned, data_dir)
        self.assertIsNone(caught, repr(caught))
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(spawned), 1)
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(payload.get("status"), "failed", payload)
        if error_type is RuntimeError:
            self.assertIn("启动子进程清理失败", payload["error"])
            self.assertIn("RuntimeError", payload["error"])
        self.assertNotIn("SECRET-P2-", out)
        self.assertFalse(observed["process_alive"], observed)
        self.assertFalse(observed["responsive"], observed)
        self.assertFalse(observed["port_open"], observed)
        with socket.socket() as probe_sock:
            probe_sock.bind(("127.0.0.1", port))
        self._promote_captured_cleanup(spawned)

    def test_r12_reused_service_output_failure_never_stops_existing_service(self):
        port = free_port()
        data_dir = self.root / "r12 复用输出失败"
        launched = launch_background(port, data_dir, self.child)
        self.assertEqual(launched.returncode, 0, launched.stdout + launched.stderr)
        reply = json.loads(launched.stdout.strip().splitlines()[-1])
        handle = ServiceHandle(reply["pid"], identity=reply.get("instance_start"))
        self.addCleanup(handle.close)
        _, health = http_json(f"http://127.0.0.1:{port}/api/health")
        instance_id = health["instance_id"]
        real_print = print

        def reuse_output_failure(*args, **kwargs):
            if args and isinstance(args[0], str) and '"reused": true' in args[0]:
                raise OSError("SECRET-P2-REUSE-OUTPUT-MARKER")
            return real_print(*args, **kwargs)

        diagnostic = io.StringIO()
        with (
            redirect_stderr(diagnostic),
            patch("builtins.print", side_effect=reuse_output_failure),
            patch.object(
                studio_module.subprocess, "Popen",
                side_effect=AssertionError("reused service must not spawn another child"),
            ),
        ):
            rc, out = self._run_background(port, data_dir)
        self.assertEqual(rc, 1, out)
        self.assertEqual(out, "")
        self.assertNotIn("SECRET-P2-", diagnostic.getvalue())
        self.assertEqual(json.loads(diagnostic.getvalue())["error_code"], "launchOutputFailed")
        status, still = http_json(f"http://127.0.0.1:{port}/api/health")
        self.assertEqual(status, 200, still)
        self.assertEqual(still["instance_id"], instance_id,
                         "an existing reused service must survive output failure")
        handle.close()

    @unittest.skipUnless(os.name == "nt", "Windows taskkill process-tree fallback")
    def test_r12_taskkill_nonzero_capture_and_live_service_fallback(self):
        port = free_port()
        data_dir = self.root / "r12 taskkill 非零真服务"
        spawned, spawn_side_effect = self._capture_popen()

        def entry_parts(entry):
            if isinstance(entry, dict):
                return entry["child"], entry.get("token")
            if hasattr(entry, "child"):
                return entry.child, getattr(entry, "token", None)
            return entry[0], entry[1]

        def safety_stop():
            for entry in list(spawned):
                child, token = entry_parts(entry)
                if child is not None and child.poll() is None:
                    try:
                        studio_module._stop_launch_child(child)
                    except Exception:
                        pass
                if isinstance(token, str) and token:
                    try:
                        studio_module._stop_verified_runtime(data_dir, token)
                    except Exception:
                        pass

        self.addCleanup(safety_stop)
        real_run = subprocess.run

        def fake_taskkill_run(cmd, *args, **kwargs):
            if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).lower().endswith("taskkill"):
                return real_run(
                    [sys.executable, "-c", "import sys; sys.exit(1)"],
                    capture_output=True, check=False,
                )
            return real_run(cmd, *args, **kwargs)

        caught = None
        rc = None
        out = ""
        observed = {}
        cleanup_observed = {}
        try:
            try:
                with (
                    patch.object(studio_module, "probe", return_value=None),
                    patch.object(
                        studio_module, "_probe_health",
                        return_value=(None, "malformed"), create=True,
                    ),
                    patch.object(studio_module.subprocess, "run", side_effect=fake_taskkill_run),
                    patch.object(studio_module, "_stop_verified_runtime", return_value=False),
                    patch.object(studio_module.subprocess, "Popen", side_effect=spawn_side_effect),
                ):
                    rc, out = self._run_background(port, data_dir)
            except BaseException as exc:
                caught = exc
            observed = self._observe_after_launcher(port, data_dir)
        finally:
            self._cleanup_captured_launch(spawned, data_dir)
            cleanup_observed = self._observe_after_launcher(port, data_dir)
        self.assertIsNone(caught, repr(caught))
        self.assertEqual(rc, 1, out)
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(payload.get("error_code"), "healthResponseInvalid", payload)
        error = payload.get("error", "")
        self.assertIn("Windows 进程树终止命令返回非零（1）", error)
        self.assertIn("服务实例尚未退出", error)
        self.assertEqual(len(spawned), 1, "taskkill/dummy Popen must not be captured as serve launch")
        entry = spawned[0]
        runtime = json.loads((data_dir / "serve-runtime.json").read_text(encoding="utf-8"))
        if isinstance(entry, dict):
            self._assert_owned_token(entry.get("token"), runtime.get("launch_token"))
            self.assertTrue("serve" in entry.get("command", ()))
        else:
            child, token = entry_parts(entry)
            self._assert_owned_token(token, runtime.get("launch_token"))
            self.assertTrue(child.poll() is not None)
        self.assertTrue(observed.get("instance_id"), observed)
        self.assertEqual(observed.get("instance_id"), observed.get("health_instance_id"), observed)
        self.assertTrue(observed["process_alive"], observed)
        self.assertTrue(observed["responsive"], observed)
        self.assertTrue(observed["port_open"], observed)
        self.assertNotEqual(observed.get("process_state"), "dead")
        self.assertFalse(cleanup_observed["process_alive"], cleanup_observed)
        self.assertFalse(cleanup_observed["responsive"], cleanup_observed)
        self.assertFalse(cleanup_observed["port_open"], cleanup_observed)
        with socket.socket() as probe_sock:
            probe_sock.bind(("127.0.0.1", port))

    def test_r12_captured_fallback_states_and_failure_reporting(self):
        class FakeChild:
            def __init__(self, pid, alive=True):
                self.pid = pid
                self.alive = alive

            def poll(self):
                return None if self.alive else 0

        def entry(pid, alive=True, identity="identity", token=None):
            return {
                "child": FakeChild(pid, alive), "token": token, "pid": pid,
                "identity": identity, "command": ("python", "studio.py", "serve"),
            }

        data_dir = self.root / "r12 兜底状态"
        dead = entry(43221, alive=False, token="dead-token")
        with (
            patch.object(studio_module, "_runtime_process_state",
                         side_effect=AssertionError("dead must not query identity")),
            patch.object(studio_module, "_stop_launch_child",
                         side_effect=AssertionError("dead must not be signalled")),
            patch.object(studio_module, "_stop_verified_runtime", return_value=False),
        ):
            self._cleanup_captured_launch([dead], data_dir)
        self.assertEqual(dead["child"].poll(), 0)

        own_stops = []
        with (
            patch.object(studio_module, "_runtime_process_state",
                         return_value=("alive", "identity")),
            patch.object(studio_module, "_stop_launch_child",
                         side_effect=lambda child: own_stops.append(child.pid)),
        ):
            self._cleanup_captured_launch([entry(43222)], data_dir)
        self.assertEqual(own_stops, [43222])

        for label, state_identity, expected in (
            ("unavailable", ("unavailable", None), "身份无法确认"),
            ("mismatch", ("alive", "other-identity"), "身份不一致"),
        ):
            with self.subTest(label=label):
                with (
                    patch.object(studio_module, "_runtime_process_state",
                                 return_value=state_identity),
                    patch.object(studio_module, "_stop_launch_child",
                                 side_effect=AssertionError("foreign/unverified pid must not be signalled")),
                ):
                    with self.assertRaises(AssertionError) as ctx:
                        self._cleanup_captured_launch([entry(43223, identity="identity")], data_dir)
                message = str(ctx.exception)
                self.assertIn(expected, message)
                self.assertIn("未发送终止信号", message)

        token = "fixture-secret-" + os.urandom(8).hex()
        with (
            patch.object(studio_module, "_runtime_process_state",
                         return_value=("alive", "identity")),
            patch.object(
                studio_module, "_stop_launch_child",
                side_effect=RuntimeError("SECRET-P3-FALLBACK-CHILD-MARKER"),
            ),
            patch.object(
                studio_module, "_stop_verified_runtime",
                side_effect=RuntimeError("SECRET-P3-FALLBACK-RUNTIME-MARKER"),
            ),
        ):
            with self.assertRaises(AssertionError) as ctx:
                self._cleanup_captured_launch([entry(43224, token=token)], data_dir)
        message = str(ctx.exception)
        self.assertIn("测试兜底启动子进程清理失败", message)
        self.assertIn("测试兜底运行记录实例清理失败", message)
        self.assertIn("RuntimeError", message)
        self.assertNotIn("SECRET-P3-FALLBACK", message)
        self.assertNotIn(token, message)


class NoProcfsIdentityTests(unittest.TestCase):
    """Simulated POSIX without procfs: trusted fallback vs missing/mismatch."""

    def test_fallback_identity_accepts_trusted_and_rejects_missing_or_mismatch(self):
        with patch.object(studio_module, "_procfs_start_identity", return_value=("unavailable", None)):
            with patch.object(studio_module, "_fallback_posix_identity", return_value=(True, "ps:Thu Dec 24 01:00:00 2026")):
                self.assertEqual(
                    studio_module._posix_process_identity(4321),
                    (True, "ps:Thu Dec 24 01:00:00 2026"),
                )
            with patch.object(studio_module, "_fallback_posix_identity", return_value=(True, None)):
                self.assertEqual(studio_module._posix_process_identity(4321), (True, None))

        runtime = {"launch_token": "launch-token", "port": 4318, "pid": 4321, "start_ticks": "ps:stamp"}
        with patch.object(studio_module, "_process_creation_ticks", return_value="ps:stamp"):
            self.assertTrue(studio_module._runtime_owned(runtime, "launch-token", 4318))
        with patch.object(studio_module, "_process_creation_ticks", return_value=None):
            self.assertFalse(studio_module._runtime_owned(runtime, "launch-token", 4318),
                             "two missing identities must never be treated as matching")
        with patch.object(studio_module, "_process_creation_ticks", return_value="ps:other"):
            self.assertFalse(studio_module._runtime_owned(runtime, "launch-token", 4318))
        self.assertFalse(studio_module._runtime_owned({**runtime, "start_ticks": None}, "launch-token", 4318))

    def test_terminate_verified_pid_refuses_unverifiable_and_kills_only_verified(self):
        with patch.object(studio_module, "_process_start_identity", return_value=(True, None)):
            self.assertFalse(studio_module._terminate_verified_pid(4321, "ps:stamp"))
        with patch.object(studio_module, "_process_start_identity", return_value=(True, "ps:other")):
            self.assertFalse(studio_module._terminate_verified_pid(4321, "ps:stamp"))

        class FakePosixOs:
            name = "posix"

            def __init__(self):
                self.calls = []

            def getpgid(self, pid):
                return pid

            def getpgrp(self):
                return 1

            def killpg(self, pgid, sig):
                self.calls.append((pgid, sig))

        fake_os = FakePosixOs()
        with (
            patch.object(studio_module, "_process_start_identity", return_value=(True, "ps:stamp")),
            patch.object(studio_module, "os", fake_os),
        ):
            self.assertTrue(studio_module._terminate_verified_pid(4321, "ps:stamp"))
        self.assertEqual(fake_os.calls, [(4321, 15)])


if __name__ == "__main__":
    unittest.main()
