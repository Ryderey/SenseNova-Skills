"""Configuration-flow integration: real Runner, two loopback endpoints, fake keys.

Checks the effective credential and endpoint before writing and validates
the protocol before CLI, web and ACP tasks spawn a runner. Only the
local MockImageServer is contacted: endpoint A at base_url (/v1) and endpoint
B at alt_base_url (/alt/v1). All credentials are fake fixture values.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
STUDIO_DIR = TESTS_DIR.parent
SKILLS_DIR = STUDIO_DIR.parent
sys.path.insert(0, str(STUDIO_DIR / "scripts"))

import configuration as configuration_module  # noqa: E402
import studio as studio_module  # noqa: E402
from configuration import (  # noqa: E402
    Configuration,
    resolve_effective,
    validate_effective_image_config,
)
from runner_adapter import run_image_call  # noqa: E402
from studio_errors import StudioError  # noqa: E402
from support_fixtures import (  # noqa: E402
    MockImageServer,
    ThreadExceptionGuard,
    clean_env,
    fake_key,
    http_json,
)

IMAGES_CLI = STUDIO_DIR / "scripts" / "images.py"
MODEL = "sensenova-u1.6-lite"
BASE_SCRIPTS = SKILLS_DIR / "sn-image-base" / "scripts"
BASE_PROBE = (
    "import json, sys;"
    f"sys.path.insert(0, {str(BASE_SCRIPTS)!r});"
    "from sn_image_base.configs import global_configs as c;"
    "print(json.dumps({'api_key': c.SN_IMAGE_GEN_API_KEY, 'base_url': c.SN_IMAGE_GEN_BASE_URL.rstrip('/')}))"
)


def write_env(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def run_images_cli(dotenv: Path, save_dir: Path, prompt="端点切换回归测试") -> subprocess.CompletedProcess:
    prompt_file = save_dir / "prompt.txt"
    prompt_file.parent.mkdir(parents=True, exist_ok=True)
    prompt_file.write_text(prompt, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(IMAGES_CLI),
         "--env-file", str(dotenv), "--prompt-file", str(prompt_file),
         "--save-path", str(save_dir / "out.png"), "--aspect-ratio", "1:1", "--image-size", "2k"],
        env=clean_env(SN_ENV_FILE=str(dotenv), SN_SKILLS_NO_UPDATE_CHECK="1"),
        cwd=str(tempfile.gettempdir()), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=300, check=False,
    )


def generations_on(mock, prefix: str):
    with mock._lock:
        return [r for r in mock.requests if r["endpoint"] == "generations" and r["path"].startswith(prefix)]


KELVIN_KEY_FIELD = "SN_IMAGE_GEN_API_\u212aEY"
DOTENV_ENV_PROBE = (
    "import json, os, sys;"
    "from dotenv import load_dotenv;"
    "load_dotenv(dotenv_path=sys.argv[1], override=False);"
    "fields = ('SN_IMAGE_GEN_API_KEY', 'SN_IMAGE_GEN_BASE_URL', 'SN_IMAGE_GEN_MODEL',"
    f" 'SENSENOVA_API_KEY', 'OTHER_SETTING', {KELVIN_KEY_FIELD!r});"
    "print(json.dumps({name: os.environ.get(name, '') for name in fields}, ensure_ascii=False))"
)


class EndpointSwitchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio 配置流程-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.key_a = fake_key()
        self.key_shared = fake_key()
        self.mock = MockImageServer(expected_key=self.key_a)
        self.addCleanup(self.mock.close)
        self.mock.delay = 0.0

    def child_config(self, file_text: str, proc: dict | None = None) -> tuple[Configuration, Path]:
        dotenv = write_env(self.root / "子 工作目录" / ".env", file_text)
        # clean_env keeps the real process env (SystemRoot, PATH, ...) while
        # stripping inherited SN_*/SENSENOVA_* and proxy vars, then applies the
        # requested overrides — so the Runner subprocess runs with a sane env.
        return Configuration(dotenv, environ=clean_env(**(proc or {}))), dotenv

    def test_process_key_shadows_new_key_rejects_save_and_sends_zero_requests(self):
        key_b = fake_key()
        cfg, dotenv = self.child_config(
            f"SN_IMAGE_GEN_API_KEY={self.key_a}\nSN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n",
            proc={"SN_IMAGE_GEN_API_KEY": "proc-old-fake-key"},
        )
        before = dotenv.read_bytes()
        mock_b_base = self.mock.alt_base_url
        with self.assertRaises(StudioError) as ctx:
            cfg.save({"api_key": key_b, "base_url": mock_b_base, "model": MODEL})
        self.assertEqual(ctx.exception.code, "keyOverriddenByProcess")
        self.assertIn("SN_IMAGE_GEN_API_KEY", str(ctx.exception))
        self.assertEqual(dotenv.read_bytes(), before, "rejected save must not touch the file")
        self.assertEqual(len(self.mock.requests), 0, "no model request may happen for a rejected save")

    def test_same_key_endpoint_switch_requires_confirm_then_runner_posts_once_to_b(self):
        cfg, dotenv = self.child_config(
            f"SN_IMAGE_GEN_API_KEY={self.key_a}\nSN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n",
        )
        with self.assertRaises(StudioError) as ctx:
            cfg.save({"api_key": "", "base_url": self.mock.alt_base_url, "model": MODEL})
        self.assertEqual(ctx.exception.code, "endpointKeyConfirm")
        # A legacy boolean must not bypass confirmation on the direct/HTTP path.
        with self.assertRaises(StudioError) as ctx2:
            cfg.save({"api_key": self.key_a, "base_url": self.mock.alt_base_url, "model": MODEL,
                      "allow_endpoint_key_reuse": True})
        self.assertEqual(ctx2.exception.code, "endpointKeyConfirm", "re-entering the same key is still reuse")
        token = ctx2.exception.params["confirmation_token"]
        saved = cfg.save({
            "api_key": self.key_a, "base_url": self.mock.alt_base_url,
            "model": MODEL, "endpoint_confirmation_token": token,
        })
        self.assertTrue(saved["configured"])
        self.assertIn(self.mock.alt_base_url, dotenv.read_text(encoding="utf-8"))
        self.mock.expected_key = self.key_a
        save_dir = self.root / "生成 输出"
        result = run_image_call(
            cfg, "双端点切换后的生图", [], save_dir / "out.png", save_dir / "prompt.txt",
            aspect_ratio="1:1", image_size="2k", allowed_root=save_dir,
        )
        self.assertEqual(result["operation"], "generate")
        posts = generations_on(self.mock, "/alt/v1")
        self.assertEqual(len(posts), 1, posts)
        self.assertEqual(posts[0]["auth"], f"Bearer {self.key_a}")
        self.assertEqual(generations_on(self.mock, "/v1"), [], "endpoint A must receive nothing after the switch")

    def test_quoted_key_with_comment_normalizes_and_still_requires_confirm(self):
        cfg, dotenv = self.child_config(
            f'SN_IMAGE_GEN_API_KEY="{self.key_a}" # trailing comment\n'
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n",
        )
        self.assertEqual(cfg.resolve()["api_key"], self.key_a)
        with self.assertRaises(StudioError) as ctx:
            cfg.save({"api_key": "", "base_url": self.mock.alt_base_url, "model": MODEL})
        self.assertEqual(ctx.exception.code, "endpointKeyConfirm")
        self.assertEqual(generations_on(self.mock, "/alt/v1"), [])
        token = ctx.exception.params["confirmation_token"]
        saved = cfg.save({"api_key": "", "base_url": self.mock.alt_base_url,
                          "model": MODEL, "endpoint_confirmation_token": token})
        self.assertTrue(saved["configured"])
        save_dir = self.root / "引号 输出"
        run_image_call(cfg, "引号注释 Key 切换", [], save_dir / "out.png", save_dir / "prompt.txt",
                       aspect_ratio="1:1", image_size="2k", allowed_root=save_dir)
        posts = generations_on(self.mock, "/alt/v1")
        self.assertEqual(len(posts), 1, posts)
        self.assertEqual(posts[0]["auth"], f"Bearer {self.key_a}", "comment must not leak into the credential")
        self.assertEqual(generations_on(self.mock, "/v1"), [])

    def test_variable_reference_key_requires_confirm_and_runner_uses_expanded_key(self):
        cfg, dotenv = self.child_config(
            f"SN_IMAGE_GEN_API_KEY=${{DEMO_LOCAL_VAR}}\nSN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n",
            proc={"DEMO_LOCAL_VAR": self.key_a},
        )
        self.assertEqual(cfg.resolve()["api_key"], self.key_a)
        with self.assertRaises(StudioError) as ctx:
            cfg.save({"api_key": "", "base_url": self.mock.alt_base_url, "model": MODEL})
        self.assertEqual(ctx.exception.code, "endpointKeyConfirm")
        self.assertEqual(generations_on(self.mock, "/alt/v1"), [])
        token = ctx.exception.params["confirmation_token"]
        saved = cfg.save({"api_key": "", "base_url": self.mock.alt_base_url,
                          "model": MODEL, "endpoint_confirmation_token": token})
        self.assertTrue(saved["configured"])
        save_dir = self.root / "变量 输出"
        run_image_call(cfg, "变量引用 Key 切换", [], save_dir / "out.png", save_dir / "prompt.txt",
                       aspect_ratio="1:1", image_size="2k", allowed_root=save_dir)
        posts = generations_on(self.mock, "/alt/v1")
        self.assertEqual(len(posts), 1, posts)
        self.assertEqual(posts[0]["auth"], f"Bearer {self.key_a}")
        self.assertEqual(generations_on(self.mock, "/v1"), [])

    def test_shared_key_plus_new_image_key_switches_endpoint_and_authorizes_new_key(self):
        cfg, dotenv = self.child_config(
            f"SENSENOVA_API_KEY={self.key_shared}\nSN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n",
        )
        key_b = fake_key()
        saved = cfg.save({"api_key": key_b, "base_url": self.mock.alt_base_url, "model": MODEL})
        self.assertTrue(saved["configured"])
        self.mock.expected_key = key_b
        save_dir = self.root / "共享 Key 输出"
        run_image_call(cfg, "共享 Key 场景生图", [], save_dir / "out.png", save_dir / "prompt.txt",
                       aspect_ratio="1:1", image_size="2k", allowed_root=save_dir)
        posts = generations_on(self.mock, "/alt/v1")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["auth"], f"Bearer {key_b}", "runner must send the new image-specific key")
        self.assertNotIn(self.key_shared, posts[0]["auth"])

    def test_legacy_alias_and_blank_process_key_resolution_and_runner_env(self):
        dotenv = write_env(self.root / "legacy.env", "SN_API_KEY=legacy-fake-key\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n")
        cfg = Configuration(dotenv, environ={})
        self.assertEqual(cfg.resolve()["api_key"], "legacy-fake-key")
        self.assertEqual(cfg.resolve()["key_source"], "SN_API_KEY")
        env = cfg.runner_env()
        self.assertEqual(env["SN_IMAGE_GEN_API_KEY"], "legacy-fake-key")
        self.assertFalse("SN_API_KEY-injected" in json.dumps(env))
        # Blank process variable shadows the file value for resolve and runner alike.
        blank = Configuration(dotenv, environ={"SN_API_KEY": ""})
        self.assertEqual(blank.resolve()["api_key"], "")
        self.assertIsNone(blank.runner_env().get("SN_IMAGE_GEN_API_KEY"), "runner must not backfill the file secret")
        # Explicit file wins over discovery; parent .env stays unread.
        parent = self.root / "父 项目"
        write_env(parent / ".env", "SENSENOVA_API_KEY=parent-fake-key\n")
        explicit = Configuration(self.root / "legacy.env", environ={}, cwd=parent)
        self.assertEqual(explicit.resolve()["api_key"], "legacy-fake-key")

    def test_snapshot_keeps_its_credential_when_file_adds_specific_key_later(self):
        cfg, dotenv = self.child_config(
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\nSN_IMAGE_GEN_MODEL={MODEL}\n"
            f"SN_IMAGE_GEN_MODEL_TYPE=sensenova\n",
            proc={"SENSENOVA_API_KEY": self.key_shared},
        )
        self.assertEqual(cfg.resolve()["api_key"], self.key_shared)
        execution = cfg.execution_context()
        self.assertEqual(execution["env"].get("SN_IMAGE_GEN_API_KEY"), self.key_shared,
                         "the snapshot must pin its credential under the highest-priority name")
        new_key = fake_key()
        with dotenv.open("a", encoding="utf-8") as stream:
            stream.write(f"SN_IMAGE_GEN_API_KEY={new_key}\n")
        self.assertEqual(cfg.resolve()["api_key"], new_key, "live config now prefers the new specific key")
        save_dir = self.root / "快照 固定"
        try:
            run_image_call(cfg, "快照凭据固定", [], save_dir / "out.png", save_dir / "prompt.txt",
                           aspect_ratio="1:1", image_size="2k", allowed_root=save_dir, execution=execution)
        except StudioError:
            pass  # the mock only accepts its expected key; the sent header is what matters
        posts = generations_on(self.mock, "/v1")
        self.assertEqual(len(posts), 1, posts)
        self.assertEqual(posts[0]["auth"], f"Bearer {self.key_shared}",
                         "a snapshotted task must keep the snapshot credential")


def runs_on(server, kind="generations"):
    with server._lock:
        return [r for r in server.requests if r["endpoint"] == kind]


class RoundThreeBlockingRaceTests(unittest.TestCase):
    """Late child target and same-file rewrite before lock."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio 三路阻断-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.key_jia = fake_key()
        self.key_yi = fake_key()
        self.key_new = fake_key()
        self.mock_a = MockImageServer(expected_key=self.key_jia)
        self.mock_b = MockImageServer(expected_key=self.key_yi)
        self.addCleanup(self.mock_a.close)
        self.addCleanup(self.mock_b.close)
        self.mock_a.delay = 0.0
        self.mock_b.delay = 0.0

    def _env_text(self, key, base_url):
        return (
            f"SN_IMAGE_GEN_API_KEY={key}\nSN_IMAGE_GEN_BASE_URL={base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\nSN_IMAGE_GEN_MODEL_TYPE=sensenova\n"
        )

    def _run_task(self, cfg, label):
        save_dir = self.root / f"任务 输出 {label}"
        run_image_call(
            cfg, f"阻断路径 {label}", [], save_dir / "out.png", save_dir / "prompt.txt",
            aspect_ratio="1:1", image_size="2k", allowed_root=save_dir,
        )

    def _assert_counts(self, label, a_count, b_count, expected_a, expected_b):
        posts_a, posts_b = runs_on(self.mock_a), runs_on(self.mock_b)
        self.assertEqual(len(posts_a), a_count, f"{label}: endpoint A request count")
        self.assertEqual(len(posts_b), b_count, f"{label}: endpoint B request count")
        if posts_a and a_count:
            self.assertTrue(posts_a[-1]["auth_matches_expected"], f"{label}: A credential match")
        if posts_b and b_count:
            self.assertTrue(posts_b[-1]["auth_matches_expected"], f"{label}: B credential match")

    def test_r3_late_child_target_blocks_stale_parent_save_and_reload_selects_child(self):
        parent = self.root / "父 项目"
        child = parent / "子 工作目录"
        child.mkdir(parents=True)
        parent_env = write_env(parent / ".env", self._env_text(self.key_jia, self.mock_a.base_url))
        parent_before = (parent_env.read_bytes(), parent_env.stat().st_mtime_ns)
        stale = Configuration(environ=clean_env(), cwd=child)
        self.assertFalse(stale.explicit)
        self.assertEqual(stale.env_file, parent_env.resolve())
        self.assertEqual(stale.save_target, child / ".env")
        self.assertFalse((child / ".env").exists())

        other = Configuration(child / ".env", environ=clean_env())
        other.save({"api_key": self.key_yi, "base_url": self.mock_a.base_url, "model": MODEL})
        child_env = child / ".env"
        child_bytes = child_env.read_bytes()
        self.assertIn(self.key_yi.encode(), child_bytes)
        self.assertNotIn(self.key_jia.encode(), child_bytes)

        with self.assertRaises(StudioError) as ctx:
            stale.save({"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL})
        self.assertEqual(ctx.exception.code, "saveTargetConflict")
        self.assertEqual(child_env.read_bytes(), child_bytes, "late child config must stay intact")
        self.assertEqual((parent_env.read_bytes(), parent_env.stat().st_mtime_ns), parent_before,
                         "parent config must stay intact")

        fresh = Configuration(environ=clean_env(), cwd=child)
        self.assertFalse(fresh.discovered_from_parent)
        self.assertEqual(fresh.env_file, child_env.resolve())
        self.assertEqual(fresh.resolve()["api_key"], self.key_yi, "reload must select the child config")

        self.mock_a.expected_key = self.key_yi
        self._run_task(fresh, "重读子配置")
        self._assert_counts("重读子配置后任务", 1, 0, self.key_yi, self.key_new)

        with self.assertRaises(StudioError) as confirm:
            fresh.save({"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL})
        self.assertEqual(confirm.exception.code, "endpointKeyConfirm")
        fresh.save({"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL,
                    "endpoint_confirmation_token": confirm.exception.params["confirmation_token"]})
        self.mock_b.expected_key = self.key_yi
        self._run_task(fresh, "授权乙到B")
        self._assert_counts("显式授权后任务", 1, 1, self.key_yi, self.key_yi)

        fresh.save({"api_key": self.key_new, "base_url": self.mock_b.base_url, "model": MODEL})
        self.mock_b.expected_key = self.key_new
        self._run_task(fresh, "专用新Key")
        self._assert_counts("新专用Key任务", 1, 2, self.key_yi, self.key_new)
        self.assertIn(self.key_new.encode(), child_env.read_bytes())

    def test_r3_same_file_rewrite_before_lock_after_snapshot_is_conflict(self):
        import configuration as configuration_module

        child = self.root / "同文件 竞争"
        child.mkdir()
        target = write_env(child / ".env", self._env_text(self.key_jia, self.mock_a.base_url))
        competitor = self._env_text(self.key_yi, self.mock_a.base_url).encode()
        cfg = Configuration(environ=clean_env(), cwd=child)
        self.assertEqual(cfg.env_file, target.resolve())
        self.assertEqual(cfg.save_target, target)

        real_check = configuration_module._path_has_reparse_component
        injections = {"count": 0}

        def racing_check(path):
            if injections["count"] == 0:
                injections["count"] += 1
                target.write_bytes(competitor)
            return real_check(path)

        with patch.object(configuration_module, "_path_has_reparse_component", side_effect=racing_check):
            with self.assertRaises(StudioError) as ctx:
                cfg.save({"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL})
        self.assertEqual(injections["count"], 1, "race injection must execute exactly once")
        self.assertEqual(ctx.exception.code, "saveTargetConflict")
        self.assertEqual(target.read_bytes(), competitor, "external winner must remain intact")

        fresh = Configuration(environ=clean_env(), cwd=child)
        self.assertEqual(fresh.resolve()["api_key"], self.key_yi)
        self.mock_a.expected_key = self.key_yi
        self._run_task(fresh, "同文件冲突后重读")
        self._assert_counts("冲突后重读任务", 1, 0, self.key_yi, self.key_new)

        with self.assertRaises(StudioError) as confirm:
            fresh.save({"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL})
        self.assertEqual(confirm.exception.code, "endpointKeyConfirm")
        fresh.save({"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL,
                    "endpoint_confirmation_token": confirm.exception.params["confirmation_token"]})
        self.mock_b.expected_key = self.key_yi
        self._run_task(fresh, "同文件授权乙到B")
        self._assert_counts("同文件显式授权任务", 1, 1, self.key_yi, self.key_yi)

    def test_r1a_ordered_duplicate_expansion_matches_base_layer(self):
        child = self.root / "顺序 变量"
        child.mkdir()
        env_file = write_env(
            child / ".env",
            "ALIAS=first\n"
            "SN_IMAGE_GEN_API_KEY=${ALIAS}\n"
            "ALIAS=second\n"
            "SN_IMAGE_GEN_BASE_URL=" + self.mock_a.base_url + "\n",
        )
        cfg = Configuration(env_file, environ=clean_env())
        self.assertEqual(cfg.resolve()["api_key"], "first",
                         "an assignment expands in file order, before later redefinition")
        probe = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", BASE_PROBE],
            env=clean_env(SN_ENV_FILE=str(env_file)), capture_output=True, text=True,
            encoding="utf-8", check=True,
        )
        base = json.loads(probe.stdout.strip().splitlines()[-1])
        self.assertEqual(cfg.resolve()["api_key"], base["api_key"])
        self.assertEqual(cfg.resolve()["base_url"].rstrip("/"), base["base_url"])
        self.mock_a.expected_key = "first"
        save_dir = self.root / "顺序变量 输出"
        run_image_call(cfg, "顺序变量 Runner 认证", [], save_dir / "out.png", save_dir / "prompt.txt",
                       aspect_ratio="1:1", image_size="2k", allowed_root=save_dir)
        self._assert_counts("R1a 顺序展开任务", 1, 0, "first", self.key_new)


class R4ControlCharPreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio R4预检-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.key = fake_key()
        self.mock = MockImageServer(expected_key=self.key)
        self.addCleanup(self.mock.close)
        self.mock.delay = 0.0
        self.gen_id = next(
            key for key, item in json.loads(
                (STUDIO_DIR / "assets" / "web" / "catalog-prompts.json").read_text(encoding="utf-8")
            )["templates"].items()
            if item.get("mode") == "generate" and item.get("requiredInputs", 0) == 0 and not item.get("archived")
        )
        self.bad_file = write_env(
            self.root / "坏地址 配置" / ".env",
            f'SN_IMAGE_GEN_API_KEY={self.key}\n'
            'SN_IMAGE_GEN_BASE_URL="http://127.0.0.1:12\n3/v1"\n'
            f"SN_IMAGE_GEN_MODEL={MODEL}\nSN_IMAGE_GEN_MODEL_TYPE=sensenova\n",
        )

    def test_runner_and_cli_reject_control_url_before_spawn(self):
        import runner_adapter

        cfg = Configuration(self.bad_file, environ=clean_env())
        self.assertFalse(cfg.public()["image_ready"])
        save_dir = self.root / "直接 输出"
        with patch.object(runner_adapter.subprocess, "run", side_effect=AssertionError("runner spawned")):
            with self.assertRaises(StudioError) as ctx:
                run_image_call(cfg, "控制字符预检", [], save_dir / "out.png", save_dir / "prompt.txt",
                               aspect_ratio="1:1", image_size="2k", allowed_root=save_dir)
        self.assertEqual(ctx.exception.code, "invalidBaseURL")
        self.assertEqual(len(self.mock.requests), 0)

        cli = run_images_cli(self.bad_file, self.root / "cli 预检输出")
        self.assertNotEqual(cli.returncode, 0, cli.stdout + cli.stderr)
        payload = json.loads(cli.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["status"], "failed")
        self.assertIn("Base URL", payload["error"])
        self.assertEqual(len(self.mock.requests), 0, "CLI preflight must prevent any model POST")

        proc_file = write_env(self.root / "nul 配置" / ".env", "SN_IMAGE_GEN_API_KEY=nul-fake-key\n")
        env = clean_env(SN_IMAGE_GEN_BASE_URL="http://127.0.0.1:12\x003/v1", SN_IMAGE_GEN_MODEL=MODEL)
        proc_cfg = Configuration(proc_file, environ=env)
        self.assertFalse(proc_cfg.public()["image_ready"])
        with self.assertRaises(StudioError) as proc_ctx:
            run_image_call(proc_cfg, "NUL 预检", [], save_dir / "nul.png", save_dir / "nul.txt",
                           aspect_ratio="1:1", image_size="2k", allowed_root=save_dir)
        self.assertEqual(proc_ctx.exception.code, "invalidBaseURL")
        self.assertEqual(len(self.mock.requests), 0)

    def test_web_and_acp_image_paths_block_before_runner(self):
        cfg = Configuration(self.bad_file, environ=clean_env())
        runner_calls = []

        def forbidden_runner(*args, **kwargs):
            runner_calls.append(args)
            raise AssertionError("image runner must not be called for a bad URL")

        guard = threading.Lock()
        store = studio_module.TaskStore(
            self.root / "tasks", image_runner=forbidden_runner, config_snapshot=cfg.resolve,
            execution_builder=cfg.execution_context, config_guard=guard,
        )
        assets = studio_module.Assets(self.root / "assets")
        server = studio_module.make_server(0, store, cfg, assets, config_guard=guard)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            body = {
                "request_id": "web-r4-bad", "session_id": "r4", "sample_id": self.gen_id,
                "operation": "generate_image", "base_revision": 1, "current_prompt": "控制字符网页",
                "parameters": {"aspect_ratio": "1:1", "image_size": "2k"}, "input_images": [],
            }
            status, rejected = http_json(f"http://127.0.0.1:{server.server_port}/api/generations", "POST", body)
            self.assertEqual(status, 412, rejected)
            self.assertFalse(cfg.public()["image_ready"])

            # Direct store path (and ACP result path) also preflight before spawn.
            created = store.submit(body)
            deadline = time.monotonic() + 20
            task = None
            while time.monotonic() < deadline:
                task = store.get(created["request_id"])
                if task["status"] in {"succeeded", "failed"}:
                    break
                time.sleep(0.05)
            self.assertEqual(task["status"], "failed", task)
            self.assertEqual(task["error_code"], "invalidBaseURL")

            acp_task = {
                "request_id": "acp-r4-bad", "status": "running", "phase": "connecting",
                "operation": "rewrite_prompt", "generate_after_rewrite": True,
                "execution_token": "acp-r4-token", "current_prompt": "base", "fingerprint": "f",
                "base_revision": 1, "session_id": "r4", "sample_id": self.gen_id, "input_images": [],
            }
            store.tasks[acp_task["request_id"]] = acp_task
            result = store.execute_result(acp_task["request_id"], acp_task["execution_token"],
                                          {"new_prompt": "updated", "summary": "s", "changes": []})
            self.assertEqual(result["status"], "failed", result)
            self.assertEqual(result["error_code"], "invalidBaseURL")
        finally:
            server.shutdown()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            server.server_close()
            store.pool.shutdown(wait=True)
        self.assertEqual(runner_calls, [], "no web/ACP preflight path may spawn the image runner")
        self.assertEqual(len(self.mock.requests), 0, "no model POST may be sent for a bad URL")


class PreSpawnValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio 前置校验-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.mock = MockImageServer(expected_key=fake_key())
        self.addCleanup(self.mock.close)
        self.mock.delay = 0.0

    def _dotenv(self, text: str) -> Path:
        return write_env(self.root / f"case-{abs(hash(text)) % 9999}.env", text)

    def _cli_failure(self, text: str) -> str:
        dotenv = self._dotenv(text)
        result = run_images_cli(dotenv, self.root / "cli 输出")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["status"], "failed")
        self.assertNotIn(self.mock.expected_key, result.stdout + result.stderr)
        return payload["error"]

    def test_cli_rejects_bad_configs_without_any_model_post(self):
        cases = [
            f"SN_IMAGE_GEN_API_KEY=fake-cli-key\nSN_IMAGE_GEN_BASE_URL={self.mock.base_url}\nSN_IMAGE_GEN_MODEL_TYPE=nano-banana\nSN_IMAGE_GEN_MODEL=nano-banana-pro\n",
            f"SN_IMAGE_GEN_API_KEY=fake-cli-key\nSN_IMAGE_GEN_BASE_URL={self.mock.base_url}\nSN_IMAGE_GEN_MODEL=gpt-image-1\n",
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\nSN_IMAGE_GEN_MODEL={MODEL}\n",
            f"SN_IMAGE_GEN_API_KEY=fake-cli-key\nSN_IMAGE_GEN_BASE_URL=http://user:pass@127.0.0.1:9/v1\nSN_IMAGE_GEN_MODEL={MODEL}\n",
        ]
        for text in cases:
            with self.subTest(text=text):
                error = self._cli_failure(text)
                self.assertTrue(error)
        self.assertEqual(len(self.mock.requests), 0, "rejected configs must never reach the model endpoint")

    def test_cli_valid_config_posts_once_with_exact_header(self):
        key = fake_key()
        dotenv = self._dotenv(
            f"SN_IMAGE_GEN_API_KEY={key}\nSN_IMAGE_GEN_BASE_URL={self.mock.base_url}\nSN_IMAGE_GEN_MODEL={MODEL}\n"
        )
        self.mock.expected_key = key
        result = run_images_cli(dotenv, self.root / "cli 正常输出")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["status"], "ok")
        posts = generations_on(self.mock, "/v1")
        self.assertEqual(len(posts), 1, posts)
        self.assertEqual(posts[0]["auth"], f"Bearer {key}")
        self.assertTrue(posts[0]["auth_matches_expected"])

    def test_runner_side_validation_matches_web_codes(self):
        dotenv = self._dotenv(
            f"SN_IMAGE_GEN_API_KEY=fake-runner-key\nSN_IMAGE_GEN_BASE_URL={self.mock.base_url}\nSN_IMAGE_GEN_MODEL_TYPE=openai\nSN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n"
        )
        cfg = Configuration(dotenv, environ={})
        env = cfg.runner_env()
        with self.assertRaises(StudioError) as ctx:
            validate_effective_image_config(resolve_effective(cfg.env_file, env))
        self.assertEqual(ctx.exception.code, "protocolUnsupported")


class DirectHttpAndCliConfirmTests(unittest.TestCase):
    """Direct HTTP (token-gated) and one-shot CLI (legacy boolean) paths."""

    def setUp(self):
        self._torn_down = False
        self._server = None
        self._thread = None
        self._store = None
        self._temp = None
        self._thread_guard = ThreadExceptionGuard()
        self._thread_guard.install()
        self.addCleanup(self._teardown)

        self._temp = tempfile.TemporaryDirectory(prefix="studio 直连确认-")
        self.root = Path(self._temp.name)
        self.key = fake_key()
        self.dotenv = write_env(
            self.root / "项目 配置" / ".env",
            f"SN_IMAGE_GEN_API_KEY={self.key}\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
        )
        self.cfg = Configuration(self.dotenv, environ=clean_env())
        self._store = studio_module.TaskStore(
            self.root / "tasks", image_runner=lambda *a, **k: {},
            config_snapshot=self.cfg.resolve,
        )
        self._server = studio_module.make_server(
            0, self._store, self.cfg, studio_module.Assets(self.root / "assets"),
            config_guard=threading.Lock(),
        )
        self._thread_guard.guard_server(self._server)
        self.port = self._server.server_port
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def _teardown(self):
        if self._torn_down:
            return
        self._torn_down = True
        failures = []
        try:
            if self._server is not None:
                self._server.shutdown()
                if self._thread is not None:
                    self._thread.join(5)
                    if self._thread.is_alive():
                        failures.append("HTTP server thread did not exit within 5s")
                self._server.server_close()
            if self._store is not None:
                self._store.pool.shutdown(wait=True)
        finally:
            if self._temp is not None:
                self._temp.cleanup()
            try:
                self._thread_guard.restore()
                self._thread_guard.check()
            except AssertionError as exc:
                failures.append(str(exc))
        if failures:
            raise AssertionError("; ".join(failures))

    def config_state(self):
        status, state = http_json(self.base + "/api/config")
        self.assertEqual(status, 200, state)
        return state

    def post_config(self, body, *, config_version=None, include_version=True):
        payload = dict(body)
        if include_version:
            payload["config_version"] = (
                self.config_state()["config_version"] if config_version is None else config_version
            )
        return http_json(self.base + "/api/config", "POST", payload)

    def test_forged_legacy_and_replayed_confirmation_rejected(self):
        before = self.dotenv.read_bytes()
        body = {"api_key": "", "base_url": "http://127.0.0.1:10/v1", "model": MODEL}
        status, payload = self.post_config(body)
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload["error_code"], "endpointKeyConfirm")
        token = payload["error_params"]["confirmation_token"]
        self.assertTrue(token)

        for forged in ({"endpoint_confirmation_token": "forged-token"}, {"allow_endpoint_key_reuse": True}):
            status, err = self.post_config({**body, **forged})
            self.assertEqual(status, 400, err)
            self.assertEqual(err["error_code"], "endpointKeyConfirm")
            self.assertEqual(self.dotenv.read_bytes(), before, "invalid confirmations must not write")

        status, saved = self.post_config({**body, "endpoint_confirmation_token": token})
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["base_url"], "http://127.0.0.1:10/v1")
        # The consumed token cannot authorize another endpoint change.
        status, replay = self.post_config({
            "api_key": "", "base_url": "http://127.0.0.1:11/v1", "model": MODEL,
            "endpoint_confirmation_token": token,
        })
        self.assertEqual(status, 400, replay)
        self.assertEqual(replay["error_code"], "endpointKeyConfirm")
        self.assertIn("127.0.0.1:10/v1", self.dotenv.read_text(encoding="utf-8"))

    def test_another_instance_save_invalidates_earlier_confirmation(self):
        body = {"api_key": "", "base_url": "http://127.0.0.1:10/v1", "model": MODEL}
        status, payload = self.post_config(body)
        self.assertEqual(status, 400, payload)
        token1 = payload["error_params"]["confirmation_token"]
        # A second Studio instance (another page) saves a different endpoint.
        other = Configuration(self.dotenv, environ=clean_env())
        with self.assertRaises(StudioError) as ctx:
            other.save({"api_key": "", "base_url": "http://127.0.0.1:12/v1", "model": MODEL})
        self.assertEqual(ctx.exception.code, "endpointKeyConfirm")
        other.save({"api_key": "", "base_url": "http://127.0.0.1:12/v1", "model": MODEL,
                    "endpoint_confirmation_token": ctx.exception.params["confirmation_token"]})
        self.assertIn("127.0.0.1:12/v1", self.dotenv.read_text(encoding="utf-8"))
        # The first instance's token is bound to the old version: refused.
        status, err = self.post_config({**body, "endpoint_confirmation_token": token1})
        self.assertEqual(status, 400, err)
        self.assertEqual(err["error_code"], "endpointKeyConfirm")
        text = self.dotenv.read_text(encoding="utf-8")
        self.assertIn("127.0.0.1:12/v1", text)
        self.assertNotIn("127.0.0.1:10/v1", text)

    def test_same_endpoint_and_new_key_switches_still_work_over_http(self):
        status, same = self.post_config({"api_key": "", "base_url": "http://127.0.0.1:9/v1", "model": MODEL})
        self.assertEqual(status, 200, same)
        new_key = fake_key()
        status, switched = self.post_config({"api_key": new_key, "base_url": "http://127.0.0.1:10/v1", "model": MODEL})
        self.assertEqual(status, 200, switched)
        self.assertIn("127.0.0.1:10/v1", self.dotenv.read_text(encoding="utf-8"))
        self.assertIn(new_key, self.dotenv.read_text(encoding="utf-8"))

    def test_missing_expired_or_forged_config_version_is_rejected_409(self):
        before = self.dotenv.read_bytes()
        body = {"api_key": "", "base_url": "http://127.0.0.1:10/v1", "model": MODEL}
        status, missing = self.post_config(body, include_version=False)
        self.assertEqual(status, 409, missing)
        self.assertEqual(missing["error_code"], "configVersionConflict")
        status, forged = self.post_config(body, config_version="forged-version-token")
        self.assertEqual(status, 409, forged)
        self.assertEqual(forged["error_code"], "configVersionConflict")

        version = self.config_state()["config_version"]
        configuration_module._CONFIG_VERSIONS[version]["expires"] = 0
        status, expired = self.post_config(body, config_version=version)
        self.assertEqual(status, 409, expired)
        self.assertEqual(expired["error_code"], "configVersionConflict")
        self.assertEqual(self.dotenv.read_bytes(), before, "rejected versions must not touch the file")

    def test_key_change_invalidates_old_version_even_when_has_key_unchanged(self):
        before = self.config_state()
        self.assertTrue(before["has_key"])
        new_key = fake_key()
        status, saved = self.post_config({
            "api_key": new_key, "base_url": before["base_url"], "model": MODEL,
        })
        self.assertEqual(status, 200, saved)
        self.assertTrue(saved["has_key"], "has_key stays true while the credential changed")
        changed_bytes = self.dotenv.read_bytes()
        status, stale = self.post_config({
            "api_key": "", "base_url": "http://127.0.0.1:10/v1", "model": MODEL,
        }, config_version=before["config_version"])
        self.assertEqual(status, 409, stale)
        self.assertEqual(stale["error_code"], "configVersionConflict")
        self.assertEqual(self.dotenv.read_bytes(), changed_bytes,
                         "stale version must not overwrite the new credential")

    def test_invalid_held_confirm_returns_new_token_but_old_operation_rejected(self):
        before = self.dotenv.read_bytes()
        body = {"api_key": "", "base_url": "http://127.0.0.1:10/v1", "model": MODEL}
        version = self.config_state()["config_version"]
        status, first = http_json(self.base + "/api/config", "POST", {**body, "config_version": version})
        self.assertEqual(status, 400, first)
        self.assertEqual(first["error_code"], "endpointKeyConfirm")
        self.assertNotIn("confirmation_invalid", first["error_params"])
        old_token = first["error_params"]["confirmation_token"]
        self.cfg._confirmations[old_token]["expires"] = 0  # simulate an expired held confirm

        status, invalid = http_json(self.base + "/api/config", "POST", {
            **body, "config_version": version, "endpoint_confirmation_token": old_token,
        })
        self.assertEqual(status, 400, invalid)
        self.assertEqual(invalid["error_code"], "endpointKeyConfirm")
        self.assertTrue(invalid["error_params"]["confirmation_invalid"])
        new_token = invalid["error_params"]["confirmation_token"]
        self.assertTrue(new_token)
        self.assertNotEqual(new_token, old_token)
        self.assertEqual(self.dotenv.read_bytes(), before, "invalid confirm must not write")
        # A fresh explicit confirmation for the current version can still save.
        status, saved = http_json(self.base + "/api/config", "POST", {
            **body, "config_version": version, "endpoint_confirmation_token": new_token,
        })
        self.assertEqual(status, 200, saved)
        self.assertIn("127.0.0.1:10/v1", self.dotenv.read_text(encoding="utf-8"))

    def test_cli_configure_keeps_legacy_boolean_for_one_shot_call(self):
        cli = STUDIO_DIR / "scripts" / "studio.py"
        before = self.dotenv.read_bytes()
        body = {"api_key": "", "base_url": "http://127.0.0.1:10/v1", "model": MODEL}
        without = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(cli), "configure", "--env-file", str(self.dotenv)],
            input=json.dumps(body), env=clean_env(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120, check=False,
        )
        self.assertEqual(without.returncode, 1, without.stdout + without.stderr)
        self.assertEqual(self.dotenv.read_bytes(), before, "CLI without confirmation must not write")
        with_boolean = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(cli), "configure", "--env-file", str(self.dotenv)],
            input=json.dumps({**body, "allow_endpoint_key_reuse": True}), env=clean_env(),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
        )
        self.assertEqual(with_boolean.returncode, 0, with_boolean.stdout + with_boolean.stderr)
        self.assertIn("127.0.0.1:10/v1", self.dotenv.read_text(encoding="utf-8"))


class RoundFourConfigSaveTests(unittest.TestCase):
    """Verify configuration rewrites through real HTTP, CLI and load_dotenv(override=False)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio 四轮配置-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def write_fixture(self, name: str, text: str) -> Path:
        case_dir = Path(tempfile.mkdtemp(prefix=name + "-", dir=self.root))
        dotenv = case_dir / ".env"
        dotenv.write_bytes(text.encode("utf-8"))
        return dotenv

    def dotenv_env(self, dotenv: Path) -> dict:
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", DOTENV_ENV_PROBE, str(dotenv)],
            env=clean_env(), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60, check=True,
        )
        return json.loads(result.stdout.strip().splitlines()[-1])

    @contextmanager
    def running_http(self, dotenv: Path, environ: dict | None = None):
        cfg = Configuration(dotenv, environ=clean_env(**(environ or {})))
        data_dir = Path(tempfile.mkdtemp(prefix="r4-http-", dir=self.root))
        store = studio_module.TaskStore(
            data_dir / "tasks", image_runner=lambda *a, **k: {},
            config_snapshot=cfg.resolve,
        )
        server = studio_module.make_server(
            0, store, cfg, studio_module.Assets(data_dir / "assets"),
            config_guard=threading.Lock(),
        )
        guard = ThreadExceptionGuard()
        guard.install()
        guard.guard_server(server)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        failures = []
        try:
            yield f"http://127.0.0.1:{server.server_port}", cfg, store, server
        finally:
            server.shutdown()
            thread.join(5)
            if thread.is_alive():
                failures.append("HTTP server thread did not exit within 5s")
            server.server_close()
            store.pool.shutdown(wait=True)
            guard.restore()
            try:
                guard.check()
            except AssertionError as exc:
                failures.append(str(exc))
            if failures:
                raise AssertionError("; ".join(failures))

    def save_http(self, dotenv: Path, body: dict, environ: dict | None = None):
        with self.running_http(dotenv, environ=environ) as (base, _cfg, _store, _server):
            status, state = http_json(base + "/api/config")
            self.assertEqual(status, 200, state)
            payload = dict(body)
            if "config_version" in state:
                payload["config_version"] = state["config_version"]
            return http_json(base + "/api/config", "POST", payload)

    def save_cli(self, dotenv: Path, body: dict, environ: dict | None = None):
        cli = STUDIO_DIR / "scripts" / "studio.py"
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(cli), "configure", "--env-file", str(dotenv)],
            input=json.dumps(body, ensure_ascii=False), env=clean_env(**(environ or {})),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
        )
        lines = result.stdout.strip().splitlines()
        try:
            payload = json.loads(lines[-1]) if lines else {}
        except json.JSONDecodeError:
            payload = {"raw_stdout": result.stdout, "raw_stderr": result.stderr}
        return result.returncode, payload

    def save_via(self, mode: str, dotenv: Path, body: dict, environ: dict | None = None):
        return (
            self.save_http(dotenv, body, environ=environ)
            if mode == "http" else self.save_cli(dotenv, body, environ=environ)
        )

    def assert_saved(self, mode: str, outcome, payload: dict):
        code, _payload = outcome
        expected = 200 if mode == "http" else 0
        self.assertEqual(code, expected, payload)
        self.assertTrue(payload.get("configured"), payload)

    def test_report_sample_one_multiline_key_like_line_http_cli(self):
        shared = fake_key()
        base = "http://127.0.0.1:9/v1"
        other_value = "first\nSN_IMAGE_GEN_API_KEY=placeholder\nlast"
        other_block = f"OTHER_SETTING='{other_value}'"
        template = (
            f"SENSENOVA_API_KEY={shared}\n"
            f"SN_IMAGE_GEN_BASE_URL={base}\n"
            f"{other_block}\n"
        )
        actions = [
            ("same-key", shared, shared),
            ("new-key", fake_key(), None),
            ("blank-key", "", shared),
        ]
        for mode in ("http", "cli"):
            for label, entered, expected_key in actions:
                resolved_key = entered if expected_key is None else expected_key
                with self.subTest(mode=mode, action=label):
                    dotenv = self.write_fixture(f"r4-s1-{mode}-{label}", template)
                    before = self.dotenv_env(dotenv)
                    self.assertEqual(before["OTHER_SETTING"], other_value)
                    self.assertEqual(before["SENSENOVA_API_KEY"], shared)
                    body = {"api_key": entered, "base_url": base, "model": MODEL}
                    outcome = self.save_via(mode, dotenv, body)
                    self.assert_saved(mode, outcome, outcome[1])
                    payload = outcome[1]
                    dumped = json.dumps(payload, ensure_ascii=False)
                    self.assertNotIn(shared, dumped)
                    if entered:
                        self.assertNotIn(entered, dumped)
                    raw = dotenv.read_text(encoding="utf-8")
                    self.assertEqual(raw.count(other_block), 1, raw)
                    self.assertNotIn(entered or shared, other_block)
                    after = self.dotenv_env(dotenv)
                    self.assertEqual(after["OTHER_SETTING"], other_value)
                    self.assertEqual(after["SENSENOVA_API_KEY"], shared)
                    outside = raw.replace(other_block, "")
                    if entered:
                        self.assertEqual(after["SN_IMAGE_GEN_API_KEY"], entered)
                        self.assertEqual(outside.count("SN_IMAGE_GEN_API_KEY="), 1, raw)
                    else:
                        self.assertEqual(after.get("SN_IMAGE_GEN_API_KEY", ""), "")
                        self.assertEqual(outside.count("SN_IMAGE_GEN_API_KEY="), 0, raw)
                    resolved = Configuration(dotenv, environ=clean_env()).resolve()
                    self.assertEqual(resolved["api_key"], resolved_key)
                    self.assertEqual(resolved["base_url"], base)

    def test_report_sample_two_multiline_url_line_and_comment_http_cli(self):
        shared = fake_key()
        base = "http://127.0.0.1:8/v1"
        other_value = "first\nSN_IMAGE_GEN_BASE_URL=example\nlast"
        other_block = f"OTHER_SETTING='{other_value}'"
        template = (
            f"SENSENOVA_API_KEY={shared}\n"
            f"SN_IMAGE_GEN_BASE_URL={base} # keep endpoint comment\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
            f"{other_block}\n"
        )
        actions = [
            ("same-key", shared, shared),
            ("new-key", fake_key(), None),
            ("blank-key", "", shared),
        ]
        for mode in ("http", "cli"):
            for label, entered, expected_key in actions:
                resolved_key = entered if expected_key is None else expected_key
                with self.subTest(mode=mode, action=label):
                    dotenv = self.write_fixture(f"r4-s2-{mode}-{label}", template)
                    before = self.dotenv_env(dotenv)
                    self.assertEqual(before["OTHER_SETTING"], other_value)
                    self.assertEqual(before["SN_IMAGE_GEN_BASE_URL"], base)
                    body = {"api_key": entered, "base_url": base, "model": MODEL}
                    outcome = self.save_via(mode, dotenv, body)
                    self.assert_saved(mode, outcome, outcome[1])
                    payload = outcome[1]
                    dumped = json.dumps(payload, ensure_ascii=False)
                    self.assertNotIn(shared, dumped)
                    if entered:
                        self.assertNotIn(entered, dumped)
                    raw = dotenv.read_text(encoding="utf-8")
                    self.assertEqual(raw.count(other_block), 1, raw)
                    self.assertEqual(raw.count("# keep endpoint comment"), 1, raw)
                    before_other = raw.split("OTHER_SETTING=", 1)[0]
                    top_lines = [
                        line for line in before_other.splitlines()
                        if line.lower().startswith("sn_image_gen_base_url=")
                    ]
                    self.assertEqual(len(top_lines), 1, raw)
                    self.assertIn("# keep endpoint comment", top_lines[0])
                    after = self.dotenv_env(dotenv)
                    self.assertEqual(after["OTHER_SETTING"], other_value)
                    self.assertEqual(after["SN_IMAGE_GEN_BASE_URL"], base)
                    self.assertEqual(after["SENSENOVA_API_KEY"], shared)
                    outside = raw.replace(other_block, "")
                    if entered:
                        self.assertEqual(after["SN_IMAGE_GEN_API_KEY"], entered)
                        self.assertEqual(outside.count("SN_IMAGE_GEN_API_KEY="), 1, raw)
                    else:
                        self.assertEqual(after.get("SN_IMAGE_GEN_API_KEY", ""), "")
                        self.assertEqual(outside.count("SN_IMAGE_GEN_API_KEY="), 0, raw)
                    resolved = Configuration(dotenv, environ=clean_env()).resolve()
                    self.assertEqual(resolved["api_key"], resolved_key)
                    self.assertEqual(resolved["base_url"], base)
                    self.assertEqual(resolved["model"], MODEL)

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive environment semantics")
    def test_report_sample_three_windows_lowercase_reference_and_duplicates_http_cli(self):
        shared = fake_key()
        base = "http://127.0.0.1:9/v1"
        ref_block = "OTHER_SETTING=${sn_image_gen_base_url}"
        template = (
            f"SENSENOVA_API_KEY={shared}\n"
            f"sn_image_gen_base_url={base} # keep lower endpoint\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
            f"{ref_block}\n"
        )
        actions = [
            ("same-key", shared, shared),
            ("new-key", fake_key(), None),
            ("blank-key", "", shared),
        ]
        for mode in ("http", "cli"):
            for label, entered, expected_key in actions:
                resolved_key = entered if expected_key is None else expected_key
                with self.subTest(mode=mode, action=label):
                    dotenv = self.write_fixture(f"r4-s3-{mode}-{label}", template)
                    before = self.dotenv_env(dotenv)
                    self.assertEqual(before["OTHER_SETTING"], base)
                    self.assertEqual(before["SN_IMAGE_GEN_BASE_URL"], base)
                    self.assertEqual(before["SENSENOVA_API_KEY"], shared)
                    body = {"api_key": entered, "base_url": base, "model": MODEL}
                    outcome = self.save_via(mode, dotenv, body)
                    self.assert_saved(mode, outcome, outcome[1])
                    payload = outcome[1]
                    dumped = json.dumps(payload, ensure_ascii=False)
                    self.assertNotIn(shared, dumped)
                    if entered:
                        self.assertNotIn(entered, dumped)
                    raw = dotenv.read_text(encoding="utf-8")
                    self.assertEqual(raw.count(ref_block), 1, raw)
                    self.assertEqual(raw.count("# keep lower endpoint"), 1, raw)
                    self.assertEqual(raw.lower().count("sn_image_gen_base_url="), 1, raw)
                    before_other = raw.split("OTHER_SETTING=", 1)[0]
                    self.assertIn("# keep lower endpoint", before_other)
                    after = self.dotenv_env(dotenv)
                    self.assertEqual(after["OTHER_SETTING"], base)
                    self.assertEqual(after["SN_IMAGE_GEN_BASE_URL"], base)
                    self.assertEqual(after["SENSENOVA_API_KEY"], shared)
                    outside = raw.replace(ref_block, "")
                    if entered:
                        self.assertEqual(after["SN_IMAGE_GEN_API_KEY"], entered)
                        self.assertEqual(outside.count("SN_IMAGE_GEN_API_KEY="), 1, raw)
                    else:
                        self.assertEqual(after.get("SN_IMAGE_GEN_API_KEY", ""), "")
                        self.assertEqual(outside.count("SN_IMAGE_GEN_API_KEY="), 0, raw)
                    resolved = Configuration(dotenv, environ=clean_env()).resolve()
                    self.assertEqual(resolved["api_key"], resolved_key)
                    self.assertEqual(resolved["base_url"], base)

        control_value = "first\nlast"
        control_block = f"OTHER_SETTING='{control_value}'"
        control_template = (
            f"SENSENOVA_API_KEY={shared}\n"
            f"SN_IMAGE_GEN_BASE_URL={base} # keep upper endpoint\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
            "UPPER_REF=${SN_IMAGE_GEN_BASE_URL}\n"
            f"{control_block}\n"
        )
        for mode in ("http", "cli"):
            with self.subTest(mode=mode, action="uppercase-control"):
                dotenv = self.write_fixture(f"r4-s3-{mode}-control", control_template)
                body = {"api_key": "", "base_url": base, "model": MODEL}
                outcome = self.save_via(mode, dotenv, body)
                self.assert_saved(mode, outcome, outcome[1])
                raw = dotenv.read_text(encoding="utf-8")
                self.assertEqual(raw.count("# keep upper endpoint"), 1, raw)
                self.assertEqual(raw.count(control_block), 1, raw)
                self.assertEqual(raw.count("UPPER_REF=${SN_IMAGE_GEN_BASE_URL}"), 1, raw)
                probe = subprocess.run(
                    [sys.executable, "-B", "-X", "utf8", "-c",
                     "import json, os, sys; from dotenv import load_dotenv;"
                     "load_dotenv(dotenv_path=sys.argv[1], override=False);"
                     "print(json.dumps({k: os.environ.get(k, '') for k in"
                     " ('UPPER_REF', 'OTHER_SETTING', 'SENSENOVA_API_KEY')}))",
                     str(dotenv)],
                    env=clean_env(), capture_output=True, text=True, encoding="utf-8", check=True,
                )
                values = json.loads(probe.stdout.strip().splitlines()[-1])
                self.assertEqual(values["UPPER_REF"], base)
                self.assertEqual(values["OTHER_SETTING"], control_value)

    def test_report_s1_a_duplicate_key_definition_order_http_cli(self):
        shared = fake_key()
        base = "http://127.0.0.1:9/v1"
        other_line = "OTHER_SETTING=${SN_IMAGE_GEN_API_KEY}"
        key_line = f"SN_IMAGE_GEN_API_KEY={shared} # keep"
        template = (
            "SN_IMAGE_GEN_API_KEY=\n"
            f"{other_line}\n"
            f"{key_line}\n"
            f"SN_IMAGE_GEN_BASE_URL={base}\n"
        )
        actions = [
            ("same-key", shared, shared),
            ("new-key", fake_key(), None),
            ("blank-key", "", shared),
        ]
        for mode in ("http", "cli"):
            for label, entered, expected_key in actions:
                resolved_key = entered if expected_key is None else expected_key
                with self.subTest(mode=mode, action=label):
                    dotenv = self.write_fixture(f"r5-a-{mode}-{label}", template)
                    before = self.dotenv_env(dotenv)
                    self.assertEqual(before["OTHER_SETTING"], "")
                    self.assertEqual(before["SN_IMAGE_GEN_API_KEY"], shared)
                    body = {"api_key": entered, "base_url": base, "model": MODEL}
                    outcome = self.save_via(mode, dotenv, body)
                    self.assert_saved(mode, outcome, outcome[1])
                    payload = outcome[1]
                    dumped = json.dumps(payload, ensure_ascii=False)
                    self.assertNotIn(shared, dumped)
                    if entered:
                        self.assertNotIn(entered, dumped)
                    raw = dotenv.read_text(encoding="utf-8")
                    self.assertEqual(raw.count(other_line), 1, raw)
                    self.assertEqual(raw.count("# keep"), 1, raw)
                    after = self.dotenv_env(dotenv)
                    self.assertEqual(after["OTHER_SETTING"], "", "ordered reference must keep its earlier empty value")
                    self.assertEqual(after["SN_IMAGE_GEN_API_KEY"], entered or shared)
                    self.assertEqual(after["SENSENOVA_API_KEY"], "")
                    resolved = Configuration(dotenv, environ=clean_env()).resolve()
                    self.assertEqual(resolved["api_key"], resolved_key)
                    self.assertEqual(resolved["key_source"], "SN_IMAGE_GEN_API_KEY")
                    self.assertEqual(resolved["base_url"], base)

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive environment semantics")
    def test_report_s1_b_case_variant_shadowing_reference_http_cli(self):
        shared = fake_key()
        base = "http://127.0.0.1:9/v1"
        ref_line = "OTHER_SETTING=${sn_image_gen_base_url}"
        template = (
            f"SENSENOVA_API_KEY={shared}\n"
            f"SN_IMAGE_GEN_BASE_URL={base}\n"
            f"sn_image_gen_base_url={base} # keep\n"
            f"{ref_line}\n"
        )
        actions = [
            ("same-key", shared, shared),
            ("new-key", fake_key(), None),
            ("blank-key", "", shared),
        ]
        for mode in ("http", "cli"):
            for label, entered, expected_key in actions:
                resolved_key = entered if expected_key is None else expected_key
                with self.subTest(mode=mode, action=label):
                    dotenv = self.write_fixture(f"r5-b-{mode}-{label}", template)
                    before = self.dotenv_env(dotenv)
                    self.assertEqual(before["OTHER_SETTING"], base)
                    self.assertEqual(before["SN_IMAGE_GEN_BASE_URL"], base)
                    body = {"api_key": entered, "base_url": base, "model": MODEL}
                    outcome = self.save_via(mode, dotenv, body)
                    self.assert_saved(mode, outcome, outcome[1])
                    payload = outcome[1]
                    dumped = json.dumps(payload, ensure_ascii=False)
                    self.assertNotIn(shared, dumped)
                    if entered:
                        self.assertNotIn(entered, dumped)
                    raw = dotenv.read_text(encoding="utf-8")
                    self.assertEqual(raw.count(ref_line), 1, raw)
                    lower_lines = [
                        line for line in raw.splitlines()
                        if line.startswith("sn_image_gen_base_url=")
                    ]
                    self.assertEqual(len(lower_lines), 1, raw)
                    self.assertIn(base, lower_lines[0])
                    self.assertIn("# keep", lower_lines[0])
                    after = self.dotenv_env(dotenv)
                    self.assertEqual(after["OTHER_SETTING"], base)
                    self.assertEqual(after["SN_IMAGE_GEN_BASE_URL"], base)
                    self.assertEqual(after["SENSENOVA_API_KEY"], shared)
                    self.assertEqual(after["SN_IMAGE_GEN_API_KEY"], entered or "")
                    resolved = Configuration(dotenv, environ=clean_env()).resolve()
                    self.assertEqual(resolved["api_key"], resolved_key)
                    self.assertEqual(
                        resolved["key_source"],
                        "SN_IMAGE_GEN_API_KEY" if entered else "SENSENOVA_API_KEY",
                    )
                    self.assertEqual(resolved["base_url"], base)

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive environment semantics")
    def test_report_s2_c_kelvin_name_is_not_dedicated_field_http_cli(self):
        shared = fake_key()
        base = "http://127.0.0.1:9/v1"
        kelvin_line = f"{KELVIN_KEY_FIELD}=placeholder # keep"
        template = (
            f"SENSENOVA_API_KEY={shared}\n"
            f"{kelvin_line}\n"
            f"SN_IMAGE_GEN_BASE_URL={base}\n"
        )
        actions = [
            ("same-key", shared, shared),
            ("new-key", fake_key(), None),
            ("blank-key", "", shared),
        ]
        for mode in ("http", "cli"):
            for label, entered, expected_key in actions:
                resolved_key = entered if expected_key is None else expected_key
                with self.subTest(mode=mode, action=label):
                    dotenv = self.write_fixture(f"r5-c-{mode}-{label}", template)
                    before = self.dotenv_env(dotenv)
                    self.assertEqual(before[KELVIN_KEY_FIELD], "placeholder")
                    self.assertEqual(before["SN_IMAGE_GEN_API_KEY"], "")
                    self.assertEqual(before["SENSENOVA_API_KEY"], shared)
                    body = {"api_key": entered, "base_url": base, "model": MODEL}
                    outcome = self.save_via(mode, dotenv, body)
                    self.assert_saved(mode, outcome, outcome[1])
                    payload = outcome[1]
                    dumped = json.dumps(payload, ensure_ascii=False)
                    self.assertNotIn(shared, dumped)
                    if entered:
                        self.assertNotIn(entered, dumped)
                    raw = dotenv.read_text(encoding="utf-8")
                    self.assertEqual(raw.count(kelvin_line), 1, raw)
                    outside = raw.replace(kelvin_line, "")
                    if entered:
                        self.assertEqual(outside.count("SN_IMAGE_GEN_API_KEY="), 1, raw)
                    else:
                        self.assertEqual(outside.count("SN_IMAGE_GEN_API_KEY="), 0, raw)
                    after = self.dotenv_env(dotenv)
                    self.assertEqual(after[KELVIN_KEY_FIELD], "placeholder")
                    self.assertEqual(after["SN_IMAGE_GEN_API_KEY"], entered or "")
                    self.assertEqual(after["SENSENOVA_API_KEY"], shared)
                    resolved = Configuration(dotenv, environ=clean_env()).resolve()
                    self.assertEqual(resolved["api_key"], resolved_key)
                    self.assertEqual(
                        resolved["key_source"],
                        "SN_IMAGE_GEN_API_KEY" if entered else "SENSENOVA_API_KEY",
                    )
                    self.assertEqual(resolved["base_url"], base)

    def test_report_s2_d_bare_declaration_shadow_http_cli(self):
        shared = fake_key()
        base = "http://127.0.0.1:9/v1"
        template = (
            "SN_IMAGE_GEN_API_KEY=placeholder\n"
            "SN_IMAGE_GEN_API_KEY\n"
            f"SENSENOVA_API_KEY={shared}\n"
            f"SN_IMAGE_GEN_BASE_URL={base}\n"
        )
        actions = [
            ("same-key", shared, shared),
            ("new-key", fake_key(), None),
            ("blank-key", "", shared),
        ]
        for mode in ("http", "cli"):
            for label, entered, expected_key in actions:
                resolved_key = entered if expected_key is None else expected_key
                with self.subTest(mode=mode, action=label):
                    dotenv = self.write_fixture(f"r5-d-{mode}-{label}", template)
                    before = self.dotenv_env(dotenv)
                    self.assertEqual(before["SN_IMAGE_GEN_API_KEY"], "")
                    self.assertEqual(before["SENSENOVA_API_KEY"], shared)
                    body = {"api_key": entered, "base_url": base, "model": MODEL}
                    outcome = self.save_via(mode, dotenv, body)
                    self.assert_saved(mode, outcome, outcome[1])
                    payload = outcome[1]
                    dumped = json.dumps(payload, ensure_ascii=False)
                    self.assertNotIn(shared, dumped)
                    if entered:
                        self.assertNotIn(entered, dumped)
                    raw = dotenv.read_text(encoding="utf-8")
                    if entered:
                        self.assertNotIn(
                            "SN_IMAGE_GEN_API_KEY\n", raw,
                            "bare declaration must not shadow an explicitly written dedicated key",
                        )
                    after = self.dotenv_env(dotenv)
                    self.assertEqual(after["SN_IMAGE_GEN_API_KEY"], entered or "")
                    self.assertEqual(after["SENSENOVA_API_KEY"], shared)
                    resolved = Configuration(dotenv, environ=clean_env()).resolve()
                    self.assertEqual(resolved["api_key"], resolved_key)
                    self.assertEqual(
                        resolved["key_source"],
                        "SN_IMAGE_GEN_API_KEY" if entered else "SENSENOVA_API_KEY",
                    )
                    self.assertEqual(resolved["base_url"], base)

    def test_report_s3_invalid_quote_rejected_without_writing_http_cli(self):
        shared = fake_key()
        base = "http://127.0.0.1:9/v1"
        template = (
            f"SENSENOVA_API_KEY={shared}\n"
            f"SN_IMAGE_GEN_BASE_URL={base}\n"
            "OTHER_SETTING='first\n"
            "SN_IMAGE_GEN_API_KEY=placeholder\n"
            "last\n"
        )
        actions = [
            ("same-key", shared),
            ("new-key", fake_key()),
            ("blank-key", ""),
        ]
        for mode in ("http", "cli"):
            for label, entered in actions:
                with self.subTest(mode=mode, action=label):
                    dotenv = self.write_fixture(f"r5-quote-{mode}-{label}", template)
                    before = dotenv.read_bytes()
                    body = {"api_key": entered, "base_url": base, "model": MODEL}
                    code, payload = self.save_via(mode, dotenv, body)
                    if mode == "http":
                        self.assertEqual(code, 400, payload)
                    else:
                        self.assertEqual(code, 1, payload)
                    self.assertEqual(payload.get("error_code"), "configParseUnverified", payload)
                    self.assertEqual(dotenv.read_bytes(), before, "invalid syntax must leave the file byte-identical")
                    dumped = json.dumps(payload, ensure_ascii=False)
                    self.assertNotIn(shared, dumped)
                    if entered:
                        self.assertNotIn(entered, dumped)

    def assert_runner_destination(self, dotenv, mock_a, mock_b, *, expect_a, expect_b, label):
        mock_a.reset("ok")
        mock_b.reset("ok")
        save_dir = Path(tempfile.mkdtemp(prefix="r6-runner-", dir=self.root))
        result = run_images_cli(dotenv, save_dir, label)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        reqs_a = [item for item in mock_a.requests if item["endpoint"] == "generations"]
        reqs_b = [item for item in mock_b.requests if item["endpoint"] == "generations"]
        self.assertEqual(len(reqs_a), expect_a, f"{label}: server A request count")
        self.assertEqual(len(reqs_b), expect_b, f"{label}: server B request count")
        for item in (*reqs_a, *reqs_b):
            self.assertTrue(item["has_bearer"], f"{label}: missing bearer auth")
            self.assertTrue(item["auth_matches_expected"], f"{label}: auth header mismatch")

    def test_p1_single_base_override_requires_file_credential_authorization(self):
        key_a, key_new = fake_key(), fake_key()
        mock_a = MockImageServer(expected_key=key_a)
        mock_b = MockImageServer(expected_key=key_a)
        self.addCleanup(mock_a.close)
        self.addCleanup(mock_b.close)
        mock_a.delay = mock_b.delay = 0.0
        template = (
            f"SN_IMAGE_GEN_API_KEY={key_a}\n"
            f"SN_IMAGE_GEN_BASE_URL={mock_a.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
        )
        overrides = {"SN_IMAGE_GEN_BASE_URL": mock_b.base_url}

        dotenv = self.write_fixture("r6-p1-base-http", template)
        before = dotenv.read_bytes()
        with self.running_http(dotenv, environ=overrides) as (base, _cfg, _store, _server):
            status, state = http_json(base + "/api/config")
            self.assertEqual(status, 200, state)
            self.assertEqual(state["base_url"], mock_b.base_url)
            body = {
                "api_key": "", "base_url": mock_b.base_url, "model": MODEL,
                "config_version": state["config_version"],
            }
            status, err = http_json(base + "/api/config", "POST", body)
            self.assertEqual(status, 400, err)
            self.assertEqual(err.get("error_code"), "endpointKeyConfirm", err)
            token = (err.get("error_params") or {}).get("confirmation_token")
            self.assertTrue(token)
            self.assertEqual(dotenv.read_bytes(), before, "unconfirmed persisted endpoint change must not write")
            status, saved = http_json(
                base + "/api/config", "POST", {**body, "endpoint_confirmation_token": token},
            )
            self.assertEqual(status, 200, saved)
            self.assertTrue(saved["configured"], saved)
        probe = self.dotenv_env(dotenv)
        self.assertEqual(probe["SN_IMAGE_GEN_BASE_URL"], mock_b.base_url)
        self.assertEqual(probe["SN_IMAGE_GEN_API_KEY"], key_a)
        self.assert_runner_destination(
            dotenv, mock_a, mock_b, expect_a=0, expect_b=1,
            label="single base override confirmed restart",
        )

        same_key_file = self.write_fixture("r6-p1-base-same-key", template)
        same_before = same_key_file.read_bytes()
        code, payload = self.save_http(
            same_key_file,
            {"api_key": key_a, "base_url": mock_b.base_url, "model": MODEL},
            environ=overrides,
        )
        self.assertEqual(code, 400, payload)
        self.assertEqual(payload.get("error_code"), "endpointKeyConfirm", payload)
        self.assertEqual(same_key_file.read_bytes(), same_before)

        new_key_file = self.write_fixture("r6-p1-base-new-key", template)
        new_key_before = new_key_file.read_bytes()
        code, payload = self.save_http(
            new_key_file,
            {"api_key": key_new, "base_url": mock_b.base_url, "model": MODEL},
            environ=overrides,
        )
        self.assertEqual(code, 400, payload)
        self.assertEqual(payload.get("error_code"), "configCredentialConflict", payload)
        self.assertEqual(new_key_file.read_bytes(), new_key_before,
                         "base override can later become empty; new key save must be refused")

        safe_new_file = self.write_fixture("r6-p1-base-new-key-safe", template)
        code, payload = self.save_http(
            safe_new_file,
            {"api_key": key_new, "base_url": mock_b.base_url, "model": MODEL},
            environ={},
        )
        self.assertEqual(code, 200, payload)
        probe_new = self.dotenv_env(safe_new_file)
        self.assertEqual(probe_new["SN_IMAGE_GEN_BASE_URL"], mock_b.base_url)
        self.assertEqual(probe_new["SN_IMAGE_GEN_API_KEY"], key_new)
        mock_b.expected_key = key_new
        self.assert_runner_destination(
            safe_new_file, mock_a, mock_b, expect_a=0, expect_b=1,
            label="safe new key without base override restart",
        )

        cli_file = self.write_fixture("r6-p1-base-cli", template)
        cli_before = cli_file.read_bytes()
        code, payload = self.save_cli(
            cli_file,
            {"api_key": "", "base_url": mock_b.base_url, "model": MODEL},
            environ=overrides,
        )
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload.get("error_code"), "endpointKeyConfirm", payload)
        self.assertEqual(cli_file.read_bytes(), cli_before)

    def test_p1_single_key_override_blank_save_keeps_file_credential_for_restart(self):
        key_a, key_b = fake_key(), fake_key()
        mock_a = MockImageServer(expected_key=key_a)
        mock_b = MockImageServer(expected_key=key_b)
        self.addCleanup(mock_a.close)
        self.addCleanup(mock_b.close)
        mock_a.delay = mock_b.delay = 0.0
        template = (
            f"SN_IMAGE_GEN_API_KEY={key_a}\n"
            f"SN_IMAGE_GEN_BASE_URL={mock_a.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
        )
        overrides = {"SN_IMAGE_GEN_API_KEY": key_b}
        for mode in ("http", "cli"):
            with self.subTest(mode=mode):
                dotenv = self.write_fixture(f"r6-p1-key-{mode}", template)
                outcome = self.save_via(
                    mode, dotenv,
                    {"api_key": "", "base_url": mock_a.base_url, "model": MODEL},
                    environ=overrides,
                )
                self.assert_saved(mode, outcome, outcome[1])
                probe = self.dotenv_env(dotenv)
                self.assertEqual(probe["SN_IMAGE_GEN_API_KEY"], key_a)
                self.assertEqual(probe["SN_IMAGE_GEN_BASE_URL"], mock_a.base_url)
                self.assert_runner_destination(
                    dotenv, mock_a, mock_b, expect_a=1, expect_b=0,
                    label=f"single key override restart {mode}",
                )

    def test_p1_double_process_override_never_rebinds_file_credential(self):
        key_a, key_b = fake_key(), fake_key()
        mock_a = MockImageServer(expected_key=key_a)
        mock_b = MockImageServer(expected_key=key_b)
        self.addCleanup(mock_a.close)
        self.addCleanup(mock_b.close)
        mock_a.delay = mock_b.delay = 0.0
        template = (
            f"SN_IMAGE_GEN_API_KEY={key_a}\n"
            f"SN_IMAGE_GEN_BASE_URL={mock_a.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
        )
        overrides = {
            "SN_IMAGE_GEN_API_KEY": key_b,
            "SN_IMAGE_GEN_BASE_URL": mock_b.base_url,
        }
        for mode in ("http", "cli"):
            with self.subTest(mode=mode):
                dotenv = self.write_fixture(f"r6-p1-double-{mode}", template)
                before = dotenv.read_bytes()
                blank_body = {"api_key": "", "base_url": mock_b.base_url, "model": MODEL}
                code, payload = self.save_via(mode, dotenv, blank_body, environ=overrides)
                if mode == "http":
                    self.assertEqual(code, 400, payload)
                else:
                    self.assertEqual(code, 1, payload)
                self.assertEqual(payload.get("error_code"), "configCredentialConflict", payload)
                dumped = json.dumps(payload, ensure_ascii=False)
                self.assertNotIn(key_a, dumped)
                self.assertNotIn(key_b, dumped)
                self.assertEqual(dotenv.read_bytes(), before)
                for label, entered in (("same-process-key", key_b), ("old-file-key", key_a), ("new-key", fake_key())):
                    code, payload = self.save_via(
                        mode, dotenv,
                        {"api_key": entered, "base_url": mock_b.base_url, "model": MODEL},
                        environ=overrides,
                    )
                    if mode == "http":
                        self.assertEqual(code, 400, (label, payload))
                    else:
                        self.assertEqual(code, 1, (label, payload))
                    self.assertEqual(payload.get("error_code"), "keyOverriddenByProcess", (label, payload))
                    self.assertNotIn(entered, json.dumps(payload, ensure_ascii=False))
                    self.assertEqual(dotenv.read_bytes(), before)
                cleaned = Configuration(dotenv, environ=clean_env()).resolve()
                self.assertEqual(cleaned["api_key"], key_a)
                self.assertEqual(cleaned["base_url"], mock_a.base_url)
                self.assert_runner_destination(
                    dotenv, mock_a, mock_b, expect_a=1, expect_b=0,
                    label=f"double override restart {mode}",
                )

    def test_p2_temporary_process_alias_never_leaks_into_other_field(self):
        base = "http://127.0.0.1:9/v1"
        cases = [
            (
                "direct-alias",
                f"SN_IMAGE_GEN_API_KEY=${{SN_R5_ALIAS}}\n"
                "OTHER_SETTING=${SN_IMAGE_GEN_API_KEY}\n"
                f"SN_IMAGE_GEN_BASE_URL={base}\n",
                lambda value: {"SN_R5_ALIAS": value},
            ),
            (
                "multi-level-alias",
                "SN_R5_MID=${SN_R5_ROOT}\n"
                "SN_IMAGE_GEN_API_KEY=${SN_R5_MID}\n"
                "OTHER_SETTING=${SN_IMAGE_GEN_API_KEY}\n"
                f"SN_IMAGE_GEN_BASE_URL={base}\n",
                lambda value: {"SN_R5_ROOT": value},
            ),
        ]
        for label, template, make_env in cases:
            alias_value = fake_key()
            for mode in ("http", "cli"):
                with self.subTest(case=label, mode=mode):
                    dotenv = self.write_fixture(f"r6-p2-{label}-{mode}", template)
                    before = dotenv.read_bytes()
                    before_env = self.dotenv_env(dotenv)
                    self.assertEqual(before_env["OTHER_SETTING"], "")
                    self.assertEqual(before_env["SN_IMAGE_GEN_API_KEY"], "")
                    proc = make_env(alias_value)
                    self.assertEqual(
                        Configuration(dotenv, environ=clean_env(**proc)).resolve()["api_key"],
                        alias_value,
                    )
                    outcome = self.save_via(
                        mode, dotenv,
                        {"api_key": alias_value, "base_url": base, "model": MODEL},
                        environ=proc,
                    )
                    code, payload = outcome
                    if mode == "http":
                        self.assertEqual(code, 400, payload)
                    else:
                        self.assertEqual(code, 1, payload)
                    self.assertEqual(payload.get("error_code"), "configParseUnverified", payload)
                    self.assertNotIn(alias_value, json.dumps(payload, ensure_ascii=False))
                    self.assertEqual(dotenv.read_bytes(), before)
                    after_env = self.dotenv_env(dotenv)
                    self.assertEqual(after_env["OTHER_SETTING"], "")
                    self.assertEqual(after_env["SN_IMAGE_GEN_API_KEY"], "")

    def test_p4_empty_dedicated_process_key_hint_names_blocking_variable(self):
        base = "http://127.0.0.1:9/v1"
        shared_file = fake_key()
        shared_process = fake_key()
        new_key = fake_key()
        dotenv = self.write_fixture(
            "r6-empty-dedicated",
            f"SENSENOVA_API_KEY={shared_file}\nSN_IMAGE_GEN_BASE_URL={base}\n",
        )
        before = dotenv.read_bytes()
        blocking_env = {"SN_IMAGE_GEN_API_KEY": "", "SENSENOVA_API_KEY": shared_process}
        for mode in ("http", "cli"):
            with self.subTest(mode=mode):
                dotenv.write_bytes(before)
                code, payload = self.save_via(
                    mode, dotenv,
                    {"api_key": new_key, "base_url": base, "model": MODEL},
                    environ=blocking_env,
                )
                if mode == "http":
                    self.assertEqual(code, 400, payload)
                else:
                    self.assertEqual(code, 1, payload)
                self.assertEqual(payload.get("error_code"), "keyOverriddenByProcess", payload)
                message = payload.get("error", "")
                self.assertIn("SN_IMAGE_GEN_API_KEY", message)
                self.assertNotIn("SENSENOVA_API_KEY", message,
                                 "empty dedicated variable is the blocker, not the shared variable")
                self.assertEqual(dotenv.read_bytes(), before)
        code, payload = self.save_via(
            "http", dotenv,
            {"api_key": new_key, "base_url": base, "model": MODEL},
            environ={"SENSENOVA_API_KEY": shared_process},
        )
        self.assertEqual(code, 200, payload)
        probe = self.dotenv_env(dotenv)
        self.assertEqual(probe["SN_IMAGE_GEN_API_KEY"], new_key)
        self.assertEqual(probe["SENSENOVA_API_KEY"], shared_file)

    def test_p4_config_route_scopes_task_exceptions_and_hides_secrets(self):
        shared = fake_key()
        base = "http://127.0.0.1:9/v1"
        dotenv = self.write_fixture(
            "r6-route-exceptions",
            f"SENSENOVA_API_KEY={shared}\nSN_IMAGE_GEN_BASE_URL={base}\n",
        )
        before = dotenv.read_bytes()
        with self.running_http(dotenv) as (url, cfg, _store, _server):
            status, state = http_json(url + "/api/config")
            self.assertEqual(status, 200, state)
            body = {
                "api_key": "", "base_url": base, "model": MODEL,
                "config_version": state["config_version"],
            }
            for exc_type in (FileExistsError, OverflowError):
                with self.subTest(exc=exc_type.__name__):
                    leak = fake_key()
                    with patch.object(cfg, "save", side_effect=exc_type(f"boom {shared} {leak}")):
                        status, payload = http_json(url + "/api/config", "POST", body)
                    self.assertEqual(status, 400, payload)
                    self.assertNotIn(payload.get("error_code"), {"duplicateTaskId", "queueFull"}, payload)
                    dumped = json.dumps(payload, ensure_ascii=False)
                    self.assertNotIn(shared, dumped)
                    self.assertNotIn(leak, dumped)
                    self.assertNotIn("boom", dumped)
        self.assertEqual(dotenv.read_bytes(), before)

    def test_non_utf8_http_get_post_and_generic_redaction_never_reread(self):
        shared = fake_key()
        base = "http://127.0.0.1:9/v1"
        valid = f"SENSENOVA_API_KEY={shared}\nSN_IMAGE_GEN_BASE_URL={base}\n"
        bad = (
            "SN_IMAGE_GEN_API_KEY=leak-fake-key\n"
            f"SN_IMAGE_GEN_BASE_URL={base}\n"
        ).encode("utf-8") + b"BROKEN=\xff\xfe\n"
        dotenv = self.write_fixture("r4-nonutf8-http", valid)
        with self.running_http(dotenv) as (url, cfg, _store, _server):
            status, before = http_json(url + "/api/config")
            self.assertEqual(status, 200, before)
            old_version = before["config_version"]
            dotenv.write_bytes(bad)

            status, after = http_json(url + "/api/config")
            self.assertEqual(status, 200, after)
            self.assertFalse(after["configured"], after)
            self.assertNotIn("config_version", after)
            self.assertTrue(any("UTF-8" in item for item in after["missing"]), after)
            self.assertNotIn("leak-fake-key", json.dumps(after, ensure_ascii=False))

            submitted = fake_key()
            body = {
                "api_key": submitted, "base_url": base, "model": MODEL,
                "config_version": old_version,
            }
            real_read = Path.read_bytes
            reads = []

            def counting_read(path_self, *args, **kwargs):
                if path_self == dotenv:
                    reads.append(path_self)
                return real_read(path_self, *args, **kwargs)

            with patch.object(Path, "read_bytes", counting_read):
                status, rejected = http_json(url + "/api/config", "POST", body)
            self.assertEqual(len(reads), 1, "save read failure must not re-read for error handling")
            self.assertEqual(status, 400, rejected)
            self.assertEqual(rejected.get("error_code"), "configReadFailed", rejected)
            self.assertIn("UTF-8", rejected.get("error", ""))
            rejected_dump = json.dumps(rejected, ensure_ascii=False)
            self.assertNotIn(submitted, rejected_dump)
            self.assertNotIn("leak-fake-key", rejected_dump)
            self.assertEqual(dotenv.read_bytes(), bad)

            reads.clear()
            leak_fake = fake_key()
            with (
                patch.object(
                    cfg, "save",
                    side_effect=ValueError(f"simulated generic failure {shared} {leak_fake}"),
                ),
                patch.object(Path, "read_bytes", counting_read),
            ):
                status, generic = http_json(url + "/api/config", "POST", body)
            self.assertEqual(reads, [], "generic error redaction must never re-read a failed config")
            self.assertEqual(status, 400, generic)
            generic_dump = json.dumps(generic, ensure_ascii=False)
            self.assertNotIn(shared, generic_dump)
            self.assertNotIn(leak_fake, generic_dump)
            self.assertNotIn("simulated generic failure", generic_dump)
            self.assertTrue(generic.get("error"), generic)
            self.assertEqual(dotenv.read_bytes(), bad)

    def test_non_utf8_cli_configure_and_doctor_return_readable_json(self):
        base = "http://127.0.0.1:9/v1"
        bad = (
            "SN_IMAGE_GEN_API_KEY=leak-fake-key\n"
            f"SN_IMAGE_GEN_BASE_URL={base}\n"
        ).encode("utf-8") + b"BROKEN=\xff\xfe\n"
        dotenv = self.write_fixture("r4-nonutf8-cli", "")
        dotenv.write_bytes(bad)
        submitted = fake_key()
        body = {"api_key": submitted, "base_url": base, "model": MODEL}
        code, payload = self.save_cli(dotenv, body)
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload.get("status"), "failed", payload)
        self.assertEqual(payload.get("error_code"), "configReadFailed", payload)
        self.assertIn("UTF-8", payload.get("error", ""))
        dumped = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(submitted, dumped)
        self.assertNotIn("leak-fake-key", dumped)
        self.assertEqual(dotenv.read_bytes(), bad)

        cli = STUDIO_DIR / "scripts" / "studio.py"
        doctor = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(cli), "doctor", "--env-file", str(dotenv)],
            env=clean_env(), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120, check=False,
        )
        self.assertEqual(doctor.returncode, 2, doctor.stdout + doctor.stderr)
        self.assertNotIn("Traceback", doctor.stderr)
        doctor_payload = json.loads(doctor.stdout.strip().splitlines()[-1])
        self.assertFalse(doctor_payload["configured"])
        self.assertNotIn("config_version", doctor_payload)
        self.assertTrue(any("UTF-8" in item for item in doctor_payload["missing"]), doctor_payload)
        self.assertNotIn("leak-fake-key", json.dumps(doctor_payload, ensure_ascii=False))
        self.assertEqual(dotenv.read_bytes(), bad)

        prompt_dir = Path(tempfile.mkdtemp(prefix="r4-images-cli-", dir=self.root))
        prompt_file = prompt_dir / "prompt.txt"
        prompt_file.write_text("non-utf8 config check\n", encoding="utf-8")
        images_proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(IMAGES_CLI),
             "--env-file", str(dotenv), "--prompt-file", str(prompt_file),
             "--save-path", str(prompt_dir / "out.png")],
            env=clean_env(SN_ENV_FILE=str(dotenv)), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120, check=False,
        )
        self.assertEqual(images_proc.returncode, 1, images_proc.stdout + images_proc.stderr)
        self.assertNotIn("Traceback", images_proc.stderr)
        images_payload = json.loads(images_proc.stdout.strip().splitlines()[-1])
        self.assertEqual(images_payload.get("status"), "failed", images_payload)
        self.assertIn("UTF-8", images_payload.get("error", ""))
        self.assertNotIn("leak-fake-key", json.dumps(images_payload, ensure_ascii=False))
        self.assertEqual(dotenv.read_bytes(), bad)

    def test_verification_waits_for_write_and_retires_late_requests(self):
        path = self.write_fixture("verify-order", f"SN_IMAGE_GEN_API_KEY={fake_key()}\n")
        with self.running_http(path) as (base, cfg, store, _server):
            url = base + "/api/config"
            version = http_json(url)[1]["config_version"]
            headers = {"X-Studio-Verify-Version": version}
            before = path.read_bytes()
            current = http_json(url, extra_headers=headers)[1]["config_version"]
            self.assertNotEqual(current, version)
            body = {"config_version": version, "api_key": fake_key(), "base_url": "http://localhost/new"}
            code, rejected = http_json(url, "POST", body)
            self.assertEqual((code, rejected["write_outcome"]), (409, "rejected"))
            self.assertTrue(path.read_bytes() == before)

            entered, release = threading.Event(), threading.Event()
            real_save = cfg.save

            def pause(*args, **kwargs):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError
                return real_save(*args, **kwargs)

            from concurrent.futures import ThreadPoolExecutor

            body["config_version"] = current
            with patch.object(cfg, "save", side_effect=pause), ThreadPoolExecutor(2) as pool:
                write = pool.submit(http_json, url, "POST", body)
                try:
                    self.assertTrue(entered.wait(3))
                    read = pool.submit(http_json, url, extra_headers={"X-Studio-Verify-Version": current})
                    with self.assertRaises(TimeoutError):
                        read.result(timeout=0.3)
                finally:
                    release.set()
                self.assertEqual(write.result()[0], 200)
                self.assertEqual(read.result()[1]["base_url"], body["base_url"])
            for route, operation in (("generations", "generate_image"), ("rewrites", "rewrite_prompt")):
                code, error = http_json(base + "/api/" + route, "POST",
                                        {"operation": operation, "config_version": current})
                self.assertEqual((code, error["error_code"]), (409, "configurationChanged"))
            self.assertFalse(store.tasks)

    def test_failed_post_commit_snapshot_is_not_a_rejection(self):
        path = self.write_fixture("commit-response", f"SN_IMAGE_GEN_API_KEY={fake_key()}\n")
        with self.running_http(path) as (base, cfg, _store, _server):
            url = base + "/api/config"
            body = {"config_version": http_json(url)[1]["config_version"],
                    "api_key": fake_key(), "base_url": "http://localhost/new"}
            with patch.object(cfg, "public", side_effect=OSError("private-detail")):
                status, error = http_json(url, "POST", body)
            self.assertEqual((status, error["error_code"]), (500, "configSaveUnconfirmed"))
            self.assertNotIn("write_outcome", error)
            self.assertNotIn("private-detail", json.dumps(error))
            self.assertEqual(http_json(url)[1]["base_url"], body["base_url"])

    def test_confirmation_token_is_bound_to_key_action_over_http(self):
        key_a = fake_key()
        base_a = "http://127.0.0.1:9/v1"
        base_b = "http://127.0.0.1:10/v1"
        bodies = {
            "keep": {"api_key": "", "base_url": base_b, "model": MODEL},
            "refill": {"api_key": key_a, "base_url": base_b, "model": MODEL},
            "new_key": {"api_key": fake_key(), "base_url": base_b, "model": MODEL},
            "original_url": {"api_key": key_a, "base_url": base_a, "model": MODEL},
        }
        for first_action, second_action in (
            ("keep", "refill"),
            ("refill", "keep"),
            ("keep", "keep"),
            ("refill", "refill"),
            ("keep", "new_key"),
            ("keep", "original_url"),
        ):
            with self.subTest(first=first_action, second=second_action):
                case = Path(tempfile.mkdtemp(prefix="r14-keyaction-", dir=self.root))
                dotenv = write_env(
                    case / ".env",
                    f"SN_IMAGE_GEN_BASE_URL={base_a}\nSN_IMAGE_GEN_MODEL={MODEL}\n",
                )
                before = dotenv.read_bytes()
                environ = {"SENSENOVA_API_KEY": key_a}
                with self.running_http(dotenv, environ=environ) as (base, _cfg, _store, _server):
                    status, state = http_json(base + "/api/config")
                    self.assertEqual(status, 200, state)
                    version = state["config_version"]
                    status, first = http_json(base + "/api/config", "POST", {
                        **bodies[first_action], "config_version": version,
                    })
                    self.assertEqual((status, first.get("error_code")), (400, "endpointKeyConfirm"), first)
                    params = first["error_params"]
                    self.assertEqual(params.get("key_action"), first_action, params)
                    token = params["confirmation_token"]
                    self.assertTrue(token)
                    status, second = http_json(base + "/api/config", "POST", {
                        **bodies[second_action], "config_version": version,
                        "endpoint_confirmation_token": token,
                    })
                    if first_action != second_action and second_action in {"keep", "refill"}:
                        self.assertEqual(
                            (status, second.get("error_code")), (400, "endpointKeyConfirm"), second,
                        )
                        self.assertTrue(second["error_params"].get("confirmation_invalid"), second)
                        self.assertEqual(second["error_params"].get("key_action"), second_action)
                        self.assertEqual(dotenv.read_bytes(), before,
                                         "cross-action token must not write the target")
                        fresh = second["error_params"]["confirmation_token"]
                        self.assertTrue(fresh and fresh != token)
                        status, saved = http_json(base + "/api/config", "POST", {
                            **bodies[second_action], "config_version": version,
                            "endpoint_confirmation_token": fresh,
                        })
                    else:
                        saved = second
                    self.assertEqual(status, 200, saved)
                text = dotenv.read_text(encoding="utf-8")
                self.assertIn(bodies[second_action]["base_url"], text)
                if bodies[second_action]["api_key"]:
                    self.assertIn(bodies[second_action]["api_key"], text)
                else:
                    self.assertNotIn(key_a, text)


    def test_confirmation_token_is_bound_to_actual_issued_version(self):
        dotenv = self.write_fixture(
            "r15-confirm-version",
            f"SN_IMAGE_GEN_API_KEY={fake_key()}\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
        )
        with self.running_http(dotenv, environ={}) as (base, _cfg, _store, _server):
            url = base + "/api/config"
            state = http_json(url)[1]
            version1 = state["config_version"]
            body = {"api_key": "", "base_url": "http://127.0.0.1:10/v1", "model": MODEL}
            status, first = http_json(url, "POST", {**body, "config_version": version1})
            self.assertEqual((status, first["error_code"]), (400, "endpointKeyConfirm"))
            old_token = first["error_params"]["confirmation_token"]
            status, rotated = http_json(url, extra_headers={"X-Studio-Verify-Version": version1})
            self.assertEqual(status, 200, rotated)
            version2 = rotated["config_version"]
            self.assertNotEqual(version2, version1)
            before = dotenv.read_bytes()
            status, invalid = http_json(url, "POST", {
                **body, "config_version": version2, "endpoint_confirmation_token": old_token,
            })
            self.assertEqual((status, invalid["error_code"]), (400, "endpointKeyConfirm"))
            self.assertTrue(invalid["error_params"]["confirmation_invalid"])
            fresh = invalid["error_params"]["confirmation_token"]
            self.assertTrue(fresh and fresh != old_token)
            self.assertEqual(dotenv.read_bytes(), before)
            status, saved = http_json(url, "POST", {
                **body, "config_version": version2, "endpoint_confirmation_token": fresh,
            })
            self.assertEqual(status, 200, saved)
            self.assertIn("http://127.0.0.1:10/v1", dotenv.read_text(encoding="utf-8"))

    def test_task_snapshot_survives_save_version_expiry_but_save_does_not(self):
        dotenv = self.write_fixture(
            "r15-version-separation",
            f"SN_IMAGE_GEN_API_KEY={fake_key()}\nSN_IMAGE_GEN_BASE_URL=http://localhost/a\n",
        )
        case_id = next(
            key for key, value in studio_module.load_catalog()["templates"].items()
            if value["mode"] == "generate" and not value.get("requiredInputs") and not value.get("archived")
        )

        def task_body(request_id, version=None):
            body = {
                "request_id": request_id, "session_id": "r15-version", "sample_id": case_id,
                "operation": "generate_image", "base_revision": 1, "current_prompt": "version probe",
            }
            if version is not None:
                body["config_version"] = version
            return body

        with self.running_http(dotenv, environ={}) as (base, cfg, _store, _server):
            url = base + "/api/config"
            version1 = http_json(url)[1]["config_version"]
            configuration_module._CONFIG_VERSIONS[version1]["expires"] = time.monotonic() + 0.1
            health = http_json(base + "/api/health")[1]
            version2 = health["configuration"]["config_version"]
            self.assertNotEqual(version2, version1, "near-expiry token must yield a fresh one")
            self.assertGreaterEqual(
                configuration_module._CONFIG_VERSIONS[version2]["expires"] - time.monotonic(),
                cfg._VERSION_TTL / 2,
            )
            time.sleep(0.15)
            for request_id, version in (("r15-fresh", version2), ("r15-expired", version1)):
                status, task = http_json(base + "/api/generations", "POST", task_body(request_id, version))
                self.assertEqual(status, 202, task)
            before = dotenv.read_bytes()
            status, rejected = http_json(url, "POST", {
                "config_version": version1, "api_key": fake_key(), "base_url": "http://localhost/b",
                "model": MODEL,
            })
            self.assertEqual((status, rejected["error_code"]), (409, "configVersionConflict"))
            self.assertEqual(dotenv.read_bytes(), before)
            dotenv.write_text(
                f"SN_IMAGE_GEN_API_KEY={fake_key()}\nSN_IMAGE_GEN_BASE_URL=http://localhost/c\n",
                encoding="utf-8",
            )
            status, stale = http_json(base + "/api/generations", "POST", task_body("r15-stale", version1))
            self.assertEqual((status, stale["error_code"]), (409, "configurationChanged"))

    def test_historical_credential_source_blocked_over_http_until_removed(self):
        secret = fake_key()
        dotenv = self.write_fixture("r15-history", "SN_IMAGE_GEN_API_KEY=${WORKSPACE_VALUE}\n")
        with self.running_http(dotenv, environ={"WORKSPACE_VALUE": secret}) as (base, cfg, _store, _server):
            status, initial = http_json(base + "/api/config")
            self.assertEqual(status, 200, initial)
            self.assertTrue(initial["configured"])
            dotenv.write_text(
                "SN_IMAGE_GEN_API_KEY=replacement-fake-key\n"
                "SN_IMAGE_GEN_BASE_URL=http://localhost/${WORKSPACE_VALUE}\n",
                encoding="utf-8",
            )
            before = dotenv.read_bytes()
            for route in ("/api/config", "/api/health"):
                status, view = http_json(base + route)
                self.assertEqual(status, 200, view)
                configuration = view["configuration"] if route == "/api/health" else view
                self.assertFalse(configuration["configured"])
                self.assertNotIn("config_version", configuration)
                self.assertNotIn(secret, json.dumps(view, ensure_ascii=False))
            status, rejected = http_json(base + "/api/config", "POST", {
                "api_key": "", "base_url": "http://localhost/safe", "model": MODEL,
            })
            self.assertEqual((status, rejected["error_code"]), (400, "privateConfigReference"))
            self.assertEqual(dotenv.read_bytes(), before)
            cfg._environ.pop("WORKSPACE_VALUE", None)
            status, recovered = http_json(base + "/api/config")
            self.assertEqual(status, 200, recovered)
            self.assertTrue(recovered["configured"])
            self.assertIn("config_version", recovered)
            self.assertEqual(recovered["base_url"], "http://localhost")
            self.assertNotIn(secret, json.dumps(recovered, ensure_ascii=False))


class ThreadExceptionGuardTests(unittest.TestCase):
    def test_background_thread_exception_fails_the_main_test_thread(self):
        guard = ThreadExceptionGuard()
        guard.install()
        try:
            worker = threading.Thread(
                target=lambda: (_ for _ in ()).throw(RuntimeError("fixture worker boom")),
                name="negative-worker", daemon=True,
            )
            worker.start()
            worker.join(5)
        finally:
            guard.restore()
        with self.assertRaises(AssertionError) as ctx:
            guard.check()
        self.assertIn("RuntimeError", str(ctx.exception))
        self.assertIn("fixture worker boom", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
