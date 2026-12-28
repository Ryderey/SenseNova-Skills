from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STUDIO_DIR = TESTS_DIR.parent
sys.path.insert(0, str(STUDIO_DIR / "scripts"))

import studio as studio_module
from agent_bridge import WorkspaceClient
from catalog import load_catalog
from configuration import Configuration
from support_fixtures import (
    MockImageServer,
    StudioServerProcess,
    clean_env,
    data_url,
    fake_key,
    http_json,
    png_bytes,
)

ACP_AVAILABLE = importlib.util.find_spec("acp") is not None
FAKE_AGENT = TESTS_DIR / "fake_acp_agent.py"


def pick_case(mode, min_required=0):
    for case_id, item in load_catalog()["templates"].items():
        if (item.get("mode") == mode and item.get("requiredInputs", 0) == min_required and not item.get("archived")
                and not item.get("originalPrompt", "").strip().startswith(("{", "["))):
            return case_id
    raise AssertionError("No suitable case found")


@unittest.skipUnless(ACP_AVAILABLE, "Optional agent-client-protocol SDK is not installed (requirements-acp.txt)")
class StudioAcpIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio acp 测试-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.key = fake_key()
        self.mock = MockImageServer(expected_key=self.key)
        self.addCleanup(self.mock.close)

    def start_studio(self, mode, extra_env=None, *, alias=False):
        run_dir = self.root / f"case-{mode}-{time.time_ns()}"
        run_dir.mkdir(parents=True)
        dotenv = run_dir / ".env"
        dotenv.write_text(
            f"SENSENOVA_API_KEY={self.key}\nSN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\nSN_IMAGE_GEN_MODEL_TYPE=sensenova\n",
            encoding="utf-8",
        )
        log_path = run_dir / "fake-agent-log.json"
        if alias:
            dotenv.write_text("HOP=${PROJECT_IMAGE_VALUE}\nSN_IMAGE_GEN_API_KEY=${HOP}\n"
                              "SN_CHAT_API_KEY=${PROJECT_CHAT_VALUE}\n"
                              f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n", encoding="utf-8")
        command = json.dumps([sys.executable, str(FAKE_AGENT), mode, str(log_path)])
        env = clean_env(
            SN_ENV_FILE=str(dotenv),
            SENSENOVA_API_KEY=self.key,
            SN_API_KEY="decoy-legacy-key-never-leak",
            SN_TEXT_API_KEY="decoy-text-key-never-leak",
            **(extra_env or {}),
        )
        if alias:
            env.pop("SENSENOVA_API_KEY")
            env.update(PROJECT_IMAGE_VALUE=self.key, PROJECT_CHAT_VALUE=fake_key(), KEEP_LOGIN="preserved")
        server = StudioServerProcess(
            run_dir / "data", dotenv, env, language="zh-CN",
            extra_args=["--harness", "codex", "--acp-command", command],
        )
        self.addCleanup(server.close)
        return server, log_path

    def wait_task(self, base, request_id, timeout=120):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            status, last = http_json(base + f"/api/tasks/{request_id}")
            self.assertEqual(status, 200)
            self.assertNotIn(self.key, json.dumps(last, ensure_ascii=False))
            self.assertNotIn("decoy-legacy-key-never-leak", json.dumps(last, ensure_ascii=False))
            if last["status"] in {"succeeded", "failed", "cancelled"}:
                return last
            time.sleep(0.3)
        raise AssertionError(f"ACP task did not finish: {last}")

    def submit_rewrite(self, base, case_id, text, generate_after, images=()):
        from catalog import case_context

        ctx = case_context(case_id)
        status, body = http_json(base + "/api/rewrites", "POST", {
            "schema_version": 1,
            "request_id": f"acp-{time.time_ns()}",
            "session_id": "acp-test-session",
            "sample_id": case_id,
            "operation": "rewrite_prompt",
            "base_revision": 1,
            "case_revision": ctx["revision"],
            "current_prompt": text,
            "user_request": "换成春天主题并保留标题",
            "preserve_style": True,
            "prompt_language": "zh-CN",
            "generate_after_rewrite": generate_after,
            "input_images": list(images),
            "input_image_roles": ["原始照片"] if images else [],
            "parameters": {"aspect_ratio": "1:1", "image_size": "2k"},
        })
        self.assertEqual(status, 202, body)
        self.assertNotIn("execution_token", body)
        return body["request_id"]

    def read_log(self, log_path, timeout=60):
        """Only a log carrying complete=true counts as final.

        The file existing, a first parseable JSON or the task page showing
        success are never sufficient on their own.
        """
        deadline = time.monotonic() + timeout
        last_seen = None
        while time.monotonic() < deadline:
            if log_path.is_file():
                try:
                    value = json.loads(log_path.read_text(encoding="utf-8"))
                except ValueError:
                    value = None
                if isinstance(value, dict) and value.get("complete") is True:
                    return value
                last_seen = value
            time.sleep(0.2)
        if isinstance(last_seen, dict):
            state = "complete" if last_seen.get("complete") else "incomplete"
            runs = len(last_seen.get("terminal_runs", []) or [])
        else:
            state, runs = "missing", 0
        raise AssertionError(
            f"Fake ACP agent log never became final after {timeout}s "
            f"(state: {state}, terminal_runs seen so far: {runs}, phase: read_log)"
        )

    def test_terminal_uses_filtered_agent_environment(self):
        path = self.root / ".env"
        path.write_text("HOP=${PROJECT_IMAGE_VALUE}\nSN_IMAGE_GEN_API_KEY=${HOP}\n"
                        "SENSENOVA_API_KEY=${PROJECT_SHARED_VALUE}\nSENSENOVA_API_KEY=other\n"
                        "SN_CHAT_API_KEY=${PROJECT_CHAT_VALUE}\n", encoding="utf-8")
        shared = fake_key()
        env = clean_env(PROJECT_IMAGE_VALUE=fake_key(), PROJECT_CHAT_VALUE=fake_key(), KEEP_LOGIN="preserved",
                        PROJECT_SHARED_VALUE=shared, SENSENOVA_API_KEY=shared)
        config = Configuration(path, environ=env)
        client = WorkspaceClient(self.root, lambda event: None, environment=config.agent_environment())
        (self.root / "execute_task.py").write_text(
            "import os, sys\n"
            "sys.exit(int('PROJECT_IMAGE_VALUE' in os.environ or 'PROJECT_CHAT_VALUE' in os.environ "
            "or 'PROJECT_SHARED_VALUE' in os.environ "
            "or os.environ.get('KEEP_LOGIN') != 'preserved'))\n", encoding="utf-8",
        )

        async def run_terminal():
            terminal = await client.create_terminal(
                "test", "python", ["execute_task.py", "--result", "rewrite-result.json"],
            )
            result = await client.wait_for_terminal_exit("test", terminal.terminal_id)
            self.assertEqual(result.exit_code, 0)

        asyncio.run(run_terminal())

    def test_env_probe_pure_rewrite_zero_posts_and_permissions(self):
        server, log_path = self.start_studio("env_probe", alias=True)
        self.assertTrue(server.health["agent"]["available"], server.health["agent"])
        self.mock.reset("ok")
        case_id = pick_case("edit", 1)
        status, asset = http_json(server.url + "api/assets", "POST", {
            "data_url": data_url(png_bytes((50, 40), (200, 30, 40, 255))), "file_name": "input.png",
        })
        self.assertEqual(status, 201)
        rid = self.submit_rewrite(server.url, case_id, "春天 标题", False, [asset["asset_id"]])
        task = self.wait_task(server.url, rid)
        self.assertEqual(task["status"], "succeeded", task)
        self.assertIn("revised-by-offline-acp", task["response"]["new_prompt"])
        self.assertNotIn("image", task)
        self.assertEqual(len(self.mock.requests), 0, "pure rewrite must make zero image API calls")

        log = self.read_log(log_path)
        self.assertEqual(log["leaked_sn_env_keys"], [], "no SN_* or SENSENOVA_* keys may reach ACP subprocess")
        self.assertFalse(log["inherited_alias"])
        self.assertTrue(log["kept_login"])
        self.assertEqual(log["image_blocks"], 1)
        self.assertEqual(log["expected_input_assets"], 1)
        self.assertEqual(log.get("outside_permission_outcome"), "cancelled")
        self.assertEqual(len(log.get("terminal_runs", [])), 1)
        self.assertEqual([r["code"] for r in log["terminal_runs"]], [0])
        self.assertNotIn(self.key, server.log_text())
        self.assertNotIn("decoy-legacy-key-never-leak", server.log_text())

    def test_rewrite_then_generate_one_post_even_without_polling(self):
        server, log_path = self.start_studio("ok")
        self.mock.reset("ok")
        case_id = pick_case("generate", 0)
        rid = self.submit_rewrite(server.url, case_id, "一张咖啡海报，标题 Spring", True)
        # Do not poll for 2 seconds: backend must keep owning the task when browser is closed.
        time.sleep(2.0)
        task = self.wait_task(server.url, rid)
        self.assertEqual(task["status"], "succeeded", task)
        self.assertIn("revised-by-offline-acp", task["response"]["new_prompt"])
        self.assertIn("image", task, task)
        self.assertIn("asset_id", task["image"])
        self.assertEqual(len(self.mock.matching("generations")), 1)
        self.assertEqual(len(self.mock.matching("edits")), 0)
        self.assertEqual(self.mock.matching("generations")[0]["prompt"], task["response"]["new_prompt"])
        self.assertEqual(len(self.read_log(log_path)["terminal_runs"]), 1)

    def test_agent_finishes_without_script_reports_no_result_and_zero_posts(self):
        server, log_path = self.start_studio("no_script")
        self.mock.reset("ok")
        rid = self.submit_rewrite(server.url, pick_case("generate", 0), "测试提示词", True)
        task = self.wait_task(server.url, rid)
        self.assertEqual(task["status"], "failed", task)
        self.assertEqual(task.get("error_code"), "agentNoResult", task)
        self.assertEqual(len(self.mock.requests), 0)
        log = self.read_log(log_path)
        self.assertEqual(log.get("terminal_runs", []), [], "missing callback must show zero terminal runs")

    def test_slow_final_log_is_waited_out_with_exact_single_run(self):
        server, log_path = self.start_studio("slow_log")
        self.mock.reset("ok")
        rid = self.submit_rewrite(server.url, pick_case("generate", 0), "延迟落盘测试", True)
        task = self.wait_task(server.url, rid)
        self.assertEqual(task["status"], "succeeded", task)
        self.assertEqual(len(self.mock.matching("generations")), 1)
        log = self.read_log(log_path)
        self.assertTrue(log.get("slow_log_delayed"), "delayed final write must still be awaited")
        self.assertEqual(len(log["terminal_runs"]), 1)
        self.assertEqual([r["code"] for r in log["terminal_runs"]], [0])
        self.assertEqual(len(self.mock.matching("generations")), 1)

    def test_extra_script_callbacks_never_re_bill(self):
        server, log_path = self.start_studio("extra_call")
        self.mock.reset("ok")
        rid = self.submit_rewrite(server.url, pick_case("generate", 0), "额外回调测试", True)
        task = self.wait_task(server.url, rid)
        self.assertEqual(task["status"], "succeeded", task)
        log = self.read_log(log_path)
        self.assertEqual(len(log["terminal_runs"]), 3, log["terminal_runs"])
        self.assertEqual([r["code"] for r in log["terminal_runs"]], [0, 0, 0])
        self.assertEqual(len(self.mock.matching("generations")), 1, "extra callbacks must not re-bill")

    def test_double_script_invocation_still_one_generation(self):
        server, log_path = self.start_studio("double_call")
        self.mock.reset("ok")
        rid = self.submit_rewrite(server.url, pick_case("generate", 0), "双重回调测试", True)
        task = self.wait_task(server.url, rid)
        self.assertEqual(task["status"], "succeeded", task)
        log = self.read_log(log_path)
        self.assertEqual(len(log["terminal_runs"]), 2)
        self.assertEqual([r["code"] for r in log["terminal_runs"]], [0, 0])
        self.assertEqual(len(self.mock.matching("generations")), 1, "replayed execute_task must not re-bill")

    def test_cancel_during_rewrite_keeps_cancelled_and_zero_posts(self):
        server, _ = self.start_studio("cancel_me")
        self.mock.reset("ok")
        rid = self.submit_rewrite(server.url, pick_case("generate", 0), "取消测试", False)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            _, task = http_json(server.url + f"/api/tasks/{rid}")
            if task.get("status") == "running" and task.get("acp_session_id"):
                break
            time.sleep(0.2)
        else:
            self.fail(f"ACP session was not established before cancel: {task}")
        status, cancelled = http_json(server.url + f"/api/tasks/{rid}/cancel", "POST", {})
        self.assertEqual(status, 200, cancelled)
        self.assertEqual(cancelled["status"], "cancelled")
        time.sleep(1.5)
        _, after = http_json(server.url + f"/api/tasks/{rid}")
        self.assertEqual(after["status"], "cancelled")
        self.assertEqual(len(self.mock.requests), 0)


class StudioTaskLifecycleTests(unittest.TestCase):
    def test_cancel_refused_once_generating_and_restart_marks_unconfirmed_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = studio_module.TaskStore(root / "tasks", image_runner=lambda t, d: {})
            with store.condition:
                store.tasks["generating-task"] = {
                    "request_id": "generating-task", "status": "running", "phase": "generating",
                    "operation": "generate_image", "fingerprint": "x",
                }
                store._save(store.tasks["generating-task"])
            with self.assertRaises(FileExistsError):
                store.cancel("generating-task")
            # Simulate service restart with a running task.json on disk:
            restarted = studio_module.TaskStore(root / "tasks", image_runner=lambda t, d: {})
            loaded = restarted.get("generating-task")
            self.assertEqual(loaded["status"], "failed")
            self.assertEqual(loaded["error_code"], "serviceRestarted")
            restarted.pool.shutdown(wait=True)
            store.pool.shutdown(wait=True)

    def test_queued_rewrite_fails_closed_when_config_blocks_new_alias(self):
        from unittest import mock

        from agent_bridge import AgentBridge
        from studio_errors import StudioError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / ".env"
            env_file.write_text(
                "SN_IMAGE_GEN_API_KEY=fixture-image\n", encoding="utf-8",
            )
            cfg = Configuration(
                env_file, environ=clean_env(PROJECT_IMAGE_VALUE=fake_key()),
            )
            self.assertTrue(cfg.public()["configured"])
            env_file.write_text(
                "SN_IMAGE_GEN_API_KEY=replacement-fake-key\n"
                "SENSENOVA_API_KEY=${PROJECT_IMAGE_VALUE}\n"
                "SN_IMAGE_GEN_BASE_URL=http://localhost/${PROJECT_IMAGE_VALUE}\n",
                encoding="utf-8",
            )
            bridge = AgentBridge(harness="codex", command=[sys.executable, "unused"])
            bridge.configuration = cfg
            with mock.patch(
                "agent_bridge.asyncio.create_subprocess_exec",
                side_effect=AssertionError("ACP subprocess must not start"),
            ) as spawn:
                with self.assertRaises(StudioError) as caught:
                    bridge.run(
                        {"request_id": "race-task", "input_assets": []},
                        root / "agent", lambda event: None, None,
                    )
                self.assertEqual(caught.exception.code, "privateConfigReference")
            spawn.assert_not_called()

    def test_queued_rewrite_reresolves_discovered_source_before_acp_start(self):
        import threading

        from agent_bridge import WorkspaceClient
        from catalog import case_context

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child = root / "parent" / "child"
            child.mkdir(parents=True)
            (root / "parent" / ".env").write_text(
                "SN_IMAGE_GEN_API_KEY=parent-fixture\n", encoding="utf-8",
            )
            secret = fake_key()
            release = threading.Event()

            class QueueBridge:
                harness = "codex"

                def __init__(self, configuration):
                    self.configuration = configuration

                def public(self):
                    return {
                        "available": True, "message": "ok", "harness": self.harness,
                        "label": "Codex", "transport": "acp", "status": "ready_to_connect",
                    }

                def run(self, task, directory, on_event, cancelled):
                    if task["request_id"].startswith("blocker"):
                        release.wait(30)
                        return
                    client = WorkspaceClient(
                        directory, lambda event: None,
                        environment=self.configuration.agent_environment(),
                    )
                    self.captured = dict(client.environment)
                    raise RuntimeError("captured-environment")

            cfg = Configuration(cwd=child, environ=clean_env(PROJECT_IMAGE_VALUE=secret))
            bridge = QueueBridge(cfg)
            store = studio_module.TaskStore(root / "tasks", bridge=bridge)
            try:
                case_id = pick_case("generate", 0)
                ctx = case_context(case_id)

                def body(request_id):
                    return {
                        "request_id": request_id, "session_id": "queue-test",
                        "sample_id": case_id, "operation": "rewrite_prompt",
                        "base_revision": 1, "case_revision": ctx["revision"],
                        "current_prompt": "排队期间切换配置来源",
                        "user_request": "保持原主题", "preserve_style": True,
                        "prompt_language": "zh-CN", "generate_after_rewrite": False,
                        "input_images": [], "input_image_roles": [],
                        "parameters": {"aspect_ratio": "1:1", "image_size": "2k"},
                    }

                def wait_status(request_id, status, timeout=30):
                    deadline = time.monotonic() + timeout
                    while time.monotonic() < deadline:
                        task = store.get(request_id)
                        if task and task["status"] == status:
                            return task
                        time.sleep(0.05)
                    raise AssertionError(f"{request_id} never reached {status}")

                store.submit(body("blocker-a"))
                store.submit(body("blocker-b"))
                wait_status("blocker-a", "running")
                wait_status("blocker-b", "running")
                rewrite_id = "rewrite-switch"
                store.submit(body(rewrite_id))
                wait_status(rewrite_id, "queued")
                (child / ".env").write_text(
                    "SN_IMAGE_GEN_API_KEY=${PROJECT_IMAGE_VALUE}\n"
                    "SN_IMAGE_GEN_BASE_URL=http://localhost:9/\n", encoding="utf-8",
                )
                wait_status(rewrite_id, "queued")
                release.set()
                wait_status(rewrite_id, "failed", timeout=60)
            finally:
                release.set()
                store.pool.shutdown(wait=True)
            env = getattr(bridge, "captured", None)
            self.assertIsNotNone(env)
            self.assertFalse("PROJECT_IMAGE_VALUE" in env)
            self.assertFalse(any(secret == value for value in env.values()))
