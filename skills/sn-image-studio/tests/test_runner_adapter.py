from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
STUDIO_DIR = TESTS_DIR.parent
SKILLS_DIR = STUDIO_DIR.parent
BASE_SCRIPTS = SKILLS_DIR / "sn-image-base" / "scripts"
sys.path.insert(0, str(STUDIO_DIR / "scripts"))
sys.path.insert(0, str(BASE_SCRIPTS))

import studio as studio_module
from catalog import case_context, load_catalog
from configuration import Configuration
from runner_adapter import (
    build_runner_command,
    run_image_call,
    run_task_image,
)
from sn_image_base.generation.sensenova import SensenovaText2ImageClient
from studio_errors import StudioError
from support_fixtures import (
    MockImageServer,
    clean_env,
    data_url,
    fake_key,
    http_json,
    png_bytes,
)


def make_payload(case_id, request_id, prompt, images=(), roles=(), **extra):
    context = case_context(case_id)
    payload = {
        "schema_version": 1,
        "request_id": request_id,
        "session_id": "sess-test-001",
        "sample_id": case_id,
        "operation": "generate_image",
        "base_revision": 1,
        "case_revision": context["revision"],
        "current_prompt": prompt,
        "input_images": list(images),
        "input_image_roles": list(roles),
        "parameters": {"aspect_ratio": "auto", "image_size": "2k"},
    }
    payload.update(extra)
    return payload


def pick_case(mode, min_required=0, max_required=5, need_dimensions=False):
    for case_id, item in load_catalog()["templates"].items():
        req = item.get("requiredInputs", 0)
        if item.get("mode") == mode and min_required <= req <= max_required and not item.get("archived"):
            if need_dimensions and not (item.get("width") and item.get("height")):
                continue
            return case_id
    raise AssertionError(f"No case for mode={mode}")


class CommandAndValidationTests(unittest.TestCase):
    def test_runner_command_shapes(self):
        generate = build_runner_command("p.txt", "out.png", [], "3:4", "4k", "blurry, watermark")
        self.assertIn("sn-image-generate", generate)
        self.assertIn("sn-image-edit", build_runner_command("p.txt", "out.png", ["a.png"], "3:4", "2k"))
        self.assertIn("-B", generate[:4])
        self.assertIn("-X", generate[:4])
        self.assertEqual(generate[0], str(Path(sys.executable).absolute()))
        for token in ("--no-retry", "--no-fallback", "--no-prompt-extend", "--no-watermark", "--self-correction"):
            self.assertIn(token, generate)
        self.assertEqual(generate[generate.index("--image-size") + 1], "4k")
        self.assertEqual(generate[generate.index("--aspect-ratio") + 1], "3:4")
        self.assertEqual(generate[generate.index("--response-format") + 1], "b64_json")
        self.assertEqual(generate[generate.index("--negative-prompt") + 1], "blurry, watermark")

        five = [f"img{i}.png" for i in range(5)]
        edit = build_runner_command("p.txt", "out.png", five, "3:4", "4k", "must-not-appear")
        self.assertEqual(edit[edit.index("--images") + 1: edit.index("--images") + 6], five)
        self.assertEqual(edit[edit.index("--image-size") + 1], "auto")
        self.assertNotIn("--aspect-ratio", edit)
        self.assertNotIn("--negative-prompt", edit)
        self.assertNotIn("must-not-appear", edit)
        self.assertIn("--no-retry", edit)

    def test_validate_task_image_boundaries(self):
        gen_case = pick_case("generate", 0, 0)
        valid_ids = [f"asset_{i:02d}" for i in range(6)]
        for count in (0, 1, 5):
            body = make_payload(gen_case, f"req-{count}", "hello", images=valid_ids[:count])
            result = studio_module.validate_task(body)
            self.assertEqual(len(result["input_images"]), count)
            self.assertEqual(result["creation_mode"], "edit" if count else "generate")
        with self.assertRaises(StudioError) as ctx:
            studio_module.validate_task(make_payload(gen_case, "req-6", "hello", images=valid_ids))
        self.assertEqual(ctx.exception.code, "tooManyInputImages")
        self.assertEqual(ctx.exception.params["count"], 6)

        edit_case = pick_case("edit", 1, 3)
        ctx_case = case_context(edit_case)
        body = make_payload(edit_case, "req-min", "edit me", images=valid_ids[: max(0, ctx_case["required_inputs"] - 1)])
        with self.assertRaises(StudioError) as ctx:
            studio_module.validate_task(body)
        self.assertEqual(ctx.exception.code, "requiredImages")

        for bad_ratio in ("4:1", "1:4", "abc"):
            with self.assertRaises(StudioError):
                studio_module.validate_task(make_payload(gen_case, "req-r", "p", parameters={"aspect_ratio": bad_ratio, "image_size": "2k"}))
        ok_ratio = studio_module.validate_task(make_payload(gen_case, "req-r2", "p", parameters={"aspect_ratio": "2560:1600", "image_size": "2k"}))
        self.assertEqual(ok_ratio["parameters"]["aspect_ratio"], "2560:1600")


class RunnerHttpIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio runner 测试-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.key = fake_key()
        self.mock = MockImageServer(expected_key=self.key)
        self.addCleanup(self.mock.close)
        self.dotenv = self.root / ".env"
        self.write_dotenv()

    def write_dotenv(self, extra=""):
        self.dotenv.write_text(
            f"# offline fixture\nSN_IMAGE_GEN_API_KEY={self.key}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\nSN_IMAGE_GEN_MODEL_TYPE=sensenova\n" + extra,
            encoding="utf-8",
        )

    def make_store(self):
        env = clean_env(SN_ENV_FILE=str(self.dotenv))
        config = Configuration(self.dotenv, environ=env)
        assets = studio_module.Assets(self.root / "assets")
        tasks_dir = self.root / "tasks"
        store = studio_module.TaskStore(
            tasks_dir,
            lambda task, run_dir: studio_module.run_image(task, run_dir, config, assets),
            assets.get,
        )
        server = studio_module.make_server(0, store, config, assets)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop_all():
            server.shutdown()
            server.server_close()
            store.pool.shutdown(wait=True)
            thread.join(timeout=5)

        self.addCleanup(stop_all)
        base = f"http://127.0.0.1:{server.server_port}"
        return store, assets, base

    def submit_and_wait(self, base, payload, timeout=90):
        status, body = http_json(base + "/api/generations", "POST", payload)
        self.assertEqual(status, 202, body)
        request_id = body["request_id"]
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            status, last = http_json(base + f"/api/tasks/{request_id}")
            self.assertEqual(status, 200)
            self.assertNotIn(self.key, json.dumps(last, ensure_ascii=False))
            if last["status"] in {"succeeded", "failed", "cancelled"}:
                return last
            time.sleep(0.2)
        raise AssertionError(f"Task did not finish: {last}")

    def upload(self, base, index, color):
        status, body = http_json(base + "/api/assets", "POST", {
            "data_url": data_url(png_bytes((40 + index * 2, 32), (color, 30 + index * 5, 90, 255))),
            "file_name": f"ref-{index}.png",
        })
        self.assertEqual(status, 201, body)
        return body["asset_id"]

    def test_text_to_image_prompt_fidelity_params_and_asset_registration(self):
        import urllib.request

        base = self.make_store()[2]
        self.mock.reset("ok")
        case_id = pick_case("generate", 0, 0, need_dimensions=True)
        prompt = '第一行：山水海报\n第二行 "引号" 与中文\n{"ratio": "16:9", "title": "桂林"}'
        context = case_context(case_id)
        expected_size = SensenovaText2ImageClient._resolve_size("2k", f"{context['width']}:{context['height']}")
        payload = make_payload(case_id, "gen-http-1", prompt)
        task = self.submit_and_wait(base, payload)
        self.assertEqual(task["status"], "succeeded", task)
        posts = self.mock.matching("generations")
        self.assertEqual(len(posts), 1)
        self.assertEqual(len(self.mock.matching("edits")), 0)
        sent = posts[0]
        self.assertTrue(sent["auth_matches_expected"])
        self.assertEqual(sent["prompt"], prompt)
        self.assertEqual(sent["size"], expected_size)
        self.assertIs(sent["watermark"], False)
        self.assertIs(sent["prompt_extend"], False)
        self.assertIs(sent["self_correction"], True)
        self.assertEqual(sent["response_format"], "b64_json")
        response = task["response"]
        self.assertEqual(response["operation"], "generate")
        self.assertEqual(response["submitted_prompt"], prompt)
        self.assertEqual(response["model"], "sensenova-u1.6-lite")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        raw = opener.open(base + response["image_url"], timeout=10).read()
        self.assertTrue(raw.startswith(b"\x89PNG"))
        run_dir = Path(self.root) / "tasks" / task["request_id"]
        self.assertTrue((run_dir / "result.png").is_file())
        self.assertEqual((run_dir / "submitted-prompt.txt").read_text(encoding="utf-8"), prompt)

    def test_negative_prompt_generate_only_and_4k_size(self):
        base = self.make_store()[2]
        self.mock.reset("ok")
        case_id = pick_case("generate", 0, 0)
        body = make_payload(case_id, "gen-neg-1", "一只猫", parameters={"aspect_ratio": "16:9", "image_size": "4k", "negative_prompt": "模糊、低清"})
        task = self.submit_and_wait(base, body)
        self.assertEqual(task["status"], "succeeded", task)
        sent = self.mock.matching("generations")[0]
        self.assertEqual(sent["size"], SensenovaText2ImageClient._resolve_size("4k", "16:9"))
        self.assertEqual(sent["prompt"], "一只猫\nAvoid: 模糊、低清")
        self.assertEqual(task["response"]["submitted_prompt"], "一只猫")

        ids = [self.upload(base, 0, 40)]
        body2 = make_payload(pick_case("edit", 1, 5), "edit-neg-1", "改成海报", images=ids,
                             parameters={"aspect_ratio": "1:1", "image_size": "2k", "negative_prompt": "不要出现"})
        task2 = self.submit_and_wait(base, body2)
        self.assertEqual(task2["status"], "succeeded", task2)
        edit_sent = self.mock.matching("edits")[0]
        self.assertEqual(edit_sent["prompt"], "改成海报")
        self.assertEqual(edit_sent["size"], "auto")
        self.assertEqual(edit_sent["images_count"], 1)

    def test_edit_one_and_five_images_order_and_6_rejected(self):
        base = self.make_store()[2]
        edit_case = pick_case("edit", 1, 5)
        for count in (1, 5):
            self.mock.reset("ok")
            ids = [self.upload(base, i, 20 + i * 30) for i in range(count)]
            ordered = list(reversed(ids))
            body = make_payload(edit_case, f"edit-count-{count}", f"有序改图 {count}", images=ordered,
                                parameters={"aspect_ratio": "16:9", "image_size": "4k"})
            task = self.submit_and_wait(base, body)
            self.assertEqual(task["status"], "succeeded", task)
            self.assertEqual(len(self.mock.matching("edits")), 1)
            self.assertEqual(len(self.mock.matching("generations")), 0)
            sent = self.mock.matching("edits")[0]
            self.assertEqual(sent["images_count"], count)
            self.assertEqual(sent["size"], "auto")
            expected_pixels = [[20 + (count - 1 - idx) * 30, 30 + (count - 1 - idx) * 5, 90, 255] for idx in range(count)]
            self.assertEqual([info["pixel"] for info in sent["images_info"]], expected_pixels)
        self.mock.reset("ok")
        six_ids = [self.upload(base, i, 10 + i) for i in range(6)]
        status, body = http_json(base + "/api/generations", "POST", make_payload(edit_case, "edit-six", "六张", images=six_ids))
        self.assertEqual(status, 400)
        self.assertEqual(body["error_code"], "tooManyInputImages")
        self.assertEqual(len(self.mock.requests), 0)

    def test_duplicate_request_id_and_idempotent_execute_result(self):
        base = self.make_store()[2]
        self.mock.reset("ok")
        case_id = pick_case("generate", 0, 0)
        body = make_payload(case_id, "dup-req-1", "original prompt")
        first = self.submit_and_wait(base, body)
        self.assertEqual(first["status"], "succeeded")
        status, again = http_json(base + "/api/generations", "POST", body)
        self.assertEqual(status, 202, again)
        time.sleep(0.8)
        self.assertEqual(len(self.mock.requests), 1)
        status, conflict = http_json(base + "/api/generations", "POST", {**body, "current_prompt": "changed"})
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error_code"], "duplicateTaskId")
        self.assertEqual(len(self.mock.requests), 1)

        calls = []
        store = studio_module.TaskStore(self.root / "mbox-tasks", lambda t, d: calls.append(t["request_id"]) or {"asset_id": "x"})

        class FakeBridge:
            harness = "codex"
            launch_id = "fake-launch"

            def public(self):
                return {"available": True, "message": "ok"}

        store.bridge = FakeBridge()
        case_ctx = case_context(case_id)
        with patch.object(store.pool, "submit", return_value=None):
            store.submit({
                "request_id": "acp-dup-1", "session_id": "s1", "sample_id": case_id,
                "operation": "rewrite_prompt", "base_revision": 1, "current_prompt": "p",
                "user_request": "change", "case_revision": case_ctx["revision"],
                "generate_after_rewrite": True,
            })
        with store.condition:
            stored = store.tasks["acp-dup-1"]
            stored["status"] = "running"
            stored["phase"] = "rewriting"
            store._save(stored)
        token = store.get("acp-dup-1")["execution_token"]
        response = {"new_prompt": "revised prompt", "summary": "ok", "changes": ["theme"]}
        r1 = store.execute_result("acp-dup-1", token, response)
        r2 = store.execute_result("acp-dup-1", token, response)
        self.assertEqual(r1["status"], "succeeded")
        self.assertEqual(r2["status"], "succeeded")
        self.assertEqual(len(calls), 1, "duplicate ACP receipt must not run a second paid generation")
        with self.assertRaises(FileExistsError):
            store.execute_result("acp-dup-1", token, {**response, "new_prompt": "different"})
        self.assertEqual(len(calls), 1)

    def test_error_statuses_single_post_and_key_redaction(self):
        base = self.make_store()[2]
        case_id = pick_case("generate", 0, 0)
        for idx, (mode, expect_http) in enumerate((("err401", 401), ("err429", 429), ("err503", 503), ("bad_png", None), ("drop", None))):
            with self.subTest(mode=mode):
                self.mock.reset(mode)
                task = self.submit_and_wait(base, make_payload(case_id, f"err-{mode}-{idx}", "trigger error"))
                self.assertEqual(task["status"], "failed", task)
                self.assertEqual(len(self.mock.requests), 1, f"{mode} must issue exactly one POST")
                error_text = task.get("error", "")
                if expect_http is not None:
                    self.assertIn(f"HTTP {expect_http}", error_text)
                self.assertNotIn(self.key, json.dumps(task, ensure_ascii=False))
                disk_text = (Path(self.root) / "tasks" / task["request_id"] / "task.json").read_text(encoding="utf-8")
                self.assertNotIn(self.key, disk_text)
                self.assertFalse(task.get("image") and task["image"].get("asset_id"))

        self.mock.reset("err503")
        import subprocess

        runner = BASE_SCRIPTS / "sn_agent_runner.py"
        env = clean_env(SN_ENV_FILE=str(self.dotenv), SN_IMAGE_GEN_API_KEY=self.key, SN_IMAGE_GEN_BASE_URL=self.mock.base_url)
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(runner), "sn-image-generate", "--prompt", "direct", "--no-fallback",
             "--save-path", str(self.root / "direct.png"), "-o", "json"],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(len(self.mock.requests), 3, "base client default max_retries=2 means 3 attempts on 503")

    def test_http_timeout_is_single_post_and_reports_uncertainty(self):
        import runner_adapter as ra

        base = self.make_store()[2]
        self.mock.reset("slow")
        self.mock.delay = 5.0
        case_id = pick_case("generate", 0, 0)
        with patch.object(ra, "IMAGE_RESPONSE_TIMEOUT", 1.0):
            task = self.submit_and_wait(base, make_payload(case_id, "timeout-1", "slow request"), timeout=40)
        self.assertEqual(task["status"], "failed", task)
        self.assertEqual(len(self.mock.requests), 1)
        self.assertTrue("Timeout" in task["error"] or "timeout" in task["error"].lower(), task["error"])
        self.assertNotIn(self.key, task["error"])
        time.sleep(1.0)
        self.assertEqual(len(self.mock.requests), 1)

    def test_legacy_sn_api_key_end_to_end_runner_auth(self):
        legacy_dotenv = self.root / "legacy-only.env"
        legacy_dotenv.write_text(f"SN_API_KEY={self.key}\nSN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n", encoding="utf-8")
        env = clean_env(SN_ENV_FILE=str(legacy_dotenv))
        config = Configuration(None, environ=env)
        self.assertEqual(config.env_file, legacy_dotenv)
        self.assertEqual(config.public()["key_source"], "SN_API_KEY")
        assets = studio_module.Assets(self.root / "legacy-assets")
        case_id = pick_case("generate", 0, 0)
        body = studio_module.validate_task(make_payload(case_id, "legacy-run-1", "legacy key test"))
        self.mock.reset("ok")
        result = run_task_image(body, self.root / "legacy-task", config, assets)
        self.assertEqual(len(self.mock.matching("generations")), 1)
        self.assertTrue(self.mock.matching("generations")[0]["auth_matches_expected"])
        self.assertTrue(result["asset_id"])


class AdapterResultEdgeCaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio adapter edge-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.key = fake_key()
        dotenv = self.root / ".env"
        dotenv.write_text(f"SN_IMAGE_GEN_API_KEY={self.key}\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:1/v1\n", encoding="utf-8")
        self.config = Configuration(dotenv, environ=clean_env(SN_ENV_FILE=str(dotenv)))

    def run_with_script(self, script):
        cmd = [sys.executable, "-B", "-c", script]
        with patch("runner_adapter.build_runner_command", return_value=cmd):
            return run_image_call(
                self.config, "p", [], self.root / "run" / "result.png", self.root / "run" / "p.txt",
                aspect_ratio="1:1", allowed_root=self.root / "run",
            )

    def test_exit_3_without_json_reports_update_reason_and_redacts(self):
        script = (
            "import sys;"
            f"sys.stderr.write('[UPDATE REQUIRED] custom policy reason; token={self.key}\\n');"
            "sys.exit(3)"
        )
        with self.assertRaises(StudioError) as ctx:
            self.run_with_script(script)
        self.assertEqual(ctx.exception.code, "updateRequired")
        self.assertIn("custom policy reason", str(ctx.exception))
        self.assertNotIn(self.key, str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))

    def test_nonzero_without_json_and_empty_stdout_and_bad_json(self):
        for script in (
            "import sys; sys.stderr.write('fatal boom'); sys.exit(1)",
            "import sys; sys.exit(0)",
            "print('not json at all')",
        ):
            with self.subTest(script=script), self.assertRaises(StudioError):
                self.run_with_script(script)

    def test_output_outside_task_dir_and_invalid_image_rejected(self):
        outside = self.root / "outside.png"
        outside.write_bytes(png_bytes())
        script_outside = (
            "import json;"
            f"print(json.dumps({{'status': 'ok', 'output': {str(outside)!r}, 'model': 'm'}}))"
        )
        with self.assertRaises(StudioError) as ctx:
            self.run_with_script(script_outside)
        self.assertIn("不在本任务目录内", str(ctx.exception))

        script_bad_img = (
            "import json, pathlib;"
            f"p = pathlib.Path({str(self.root / 'run' / 'result.png')!r});"
            "p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b'corrupt');"
            f"print(json.dumps({{'status': 'ok', 'output': str(p), 'model': 'm'}}))"
        )
        with self.assertRaises(StudioError) as ctx:
            self.run_with_script(script_bad_img)
        self.assertIn("不是有效图片", str(ctx.exception))

    def test_exit_zero_with_status_failed_is_failure(self):
        script = "import json; print(json.dumps({'status': 'failed', 'error': 'status failed despite rc0'}))"
        with self.assertRaises(StudioError) as ctx:
            self.run_with_script(script)
        self.assertIn("status failed despite rc0", str(ctx.exception))
