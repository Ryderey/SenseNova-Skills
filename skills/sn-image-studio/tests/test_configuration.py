from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STUDIO_DIR = TESTS_DIR.parent
SKILLS_DIR = STUDIO_DIR.parent
BASE_SCRIPTS = SKILLS_DIR / "sn-image-base" / "scripts"
sys.path.insert(0, str(STUDIO_DIR / "scripts"))

from agent_bridge import WorkspaceClient, child_environment
from configuration import Configuration
from studio_errors import StudioError
from support_fixtures import clean_env, fake_key

BASE_PROBE = (
    "import json, sys;"
    f"sys.path.insert(0, {str(BASE_SCRIPTS)!r});"
    "from sn_image_base.configs import global_configs as c;"
    "print(json.dumps({'api_key': c.SN_IMAGE_GEN_API_KEY, 'base_url': c.SN_IMAGE_GEN_BASE_URL.rstrip('/'),"
    " 'model': c.SN_IMAGE_GEN_MODEL, 'protocol': c.SN_IMAGE_GEN_MODEL_TYPE}))"
)


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio cfg 测试-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def write_env(self, path: Path, text: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def base_resolve(self, env_file, process_env):
        merged = dict(process_env, SN_ENV_FILE=str(env_file))
        env = clean_env(**merged)
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", BASE_PROBE],
            env=env, capture_output=True, text=True, encoding="utf-8", check=True,
        )
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_resolution_equivalence_with_base_configs(self):
        cases = [
            ("SENSENOVA_API_KEY=shared-key\n", {}),
            ("SN_IMAGE_GEN_API_KEY=img-key\nSENSENOVA_API_KEY=shared-key\n", {}),
            ("SN_IMAGE_GEN_API_KEY=img-key\n", {"SN_IMAGE_GEN_API_KEY": "proc-key", "SENSENOVA_API_KEY": "proc-shared"}),
            ("SN_IMAGE_GEN_API_KEY=file-key\n", {"SN_IMAGE_GEN_API_KEY": "   "}),
            ("SN_IMAGE_GEN_API_KEY=file-key\n", {"SN_IMAGE_GEN_API_KEY": ""}),
            ("SN_BASE_URL=http://file-host:9000/v1/\n", {"SN_IMAGE_GEN_BASE_URL": "http://proc-host:8000/v1"}),
            ("SN_IMAGE_GEN_MODEL_TYPE=sensenova\n", {"SN_IMAGE_GEN_MODEL_TYPE": "sensenova"}),
        ]
        for index, (file_text, proc) in enumerate(cases):
            with self.subTest(file_text=file_text, proc=proc):
                dotenv = self.write_env(self.root / f"case-{index}.env", file_text)
                process_env = dict(proc, SN_ENV_FILE=str(dotenv))
                studio_cfg = Configuration(None, environ=process_env)
                studio_val = studio_cfg.resolve()
                base_val = self.base_resolve(dotenv, proc)
                self.assertEqual(studio_val["base_url"], base_val["base_url"])
                self.assertEqual(studio_val["model"], base_val["model"])
                self.assertEqual(studio_val["protocol"], base_val["protocol"])
                self.assertEqual(studio_val["api_key"], base_val["api_key"])

    def test_r1a_ordered_expansion_matrix_matches_base_load_dotenv(self):
        cases = [
            ("duplicate-order", "ALIAS=first\nSN_IMAGE_GEN_API_KEY=${ALIAS}\nALIAS=second\n", {}, "first"),
            ("before-after", "A=one\nB=${A}\nA=two\nC=${A}\nSN_IMAGE_GEN_API_KEY=${B}-${C}\n", {}, "one-two"),
            ("proc-wins", "ALIAS=file\nSN_IMAGE_GEN_API_KEY=${ALIAS}\n", {"ALIAS": "proc"}, "proc"),
            ("blank-proc", "ALIAS=file\nSN_IMAGE_GEN_API_KEY=${ALIAS}\nSENSENOVA_API_KEY=shared\n",
             {"ALIAS": ""}, "shared"),
            ("default", "SN_IMAGE_GEN_API_KEY=${MISSING:-fallback-key}\n", {}, "fallback-key"),
            ("missing-empty", "SENSENOVA_API_KEY=shared\nSN_IMAGE_GEN_API_KEY=${MISSING}\n", {}, "shared"),
            ("export", "export ALIAS=exported\nSN_IMAGE_GEN_API_KEY=${ALIAS}\n", {}, "exported"),
            ("quote-comment", 'ALIAS="quoted" # comment\nSN_IMAGE_GEN_API_KEY=${ALIAS}\n', {}, "quoted"),
            ("case-file-lower", "alias=lower\nSN_IMAGE_GEN_API_KEY=${alias}\n", {}, "lower"),
            ("file-lower-proc-upper", "alias=lower\nSN_IMAGE_GEN_API_KEY=${ALIAS}\n",
             {"ALIAS": "proc"}, "proc"),
            ("specific-blank-shared", "SENSENOVA_API_KEY=shared\nSN_IMAGE_GEN_API_KEY=\n", {}, "shared"),
        ]
        for label, file_text, proc, expected in cases:
            with self.subTest(label=label):
                dotenv = self.write_env(self.root / f"r1a-{label}.env", file_text)
                studio_val = Configuration(dotenv, environ=clean_env(**proc)).resolve()
                base_val = self.base_resolve(dotenv, proc)
                self.assertEqual(studio_val["api_key"], expected)
                for field in ("api_key", "base_url", "model", "protocol"):
                    self.assertEqual(studio_val[field], base_val[field],
                                     f"{label}: {field} must match load_dotenv(override=False)")

    def test_legacy_sn_api_key_is_studio_only_and_mapped_for_runner(self):
        dotenv = self.write_env(self.root / "legacy.env", "SN_API_KEY=legacy-only-key\n")
        base_val = self.base_resolve(dotenv, {"SN_ENV_FILE": str(dotenv)})
        self.assertEqual(base_val["api_key"], "", "original five skills must not start reading SN_API_KEY")
        cfg = Configuration(dotenv, environ={})
        self.assertEqual(cfg.resolve()["api_key"], "legacy-only-key")
        self.assertEqual(cfg.resolve()["key_source"], "SN_API_KEY")
        child = cfg.runner_env()
        self.assertEqual(child["SN_IMAGE_GEN_API_KEY"], "legacy-only-key")
        self.assertEqual(child["SN_ENV_FILE"], str(dotenv))
        self.assertFalse("SN_IMAGE_GEN_API_KEY" in os.environ, "Studio must not mutate its own process env")

    def test_parent_env_discovery_never_modifies_parent_file(self):
        parent = self.root / "父项目"
        child_dir = parent / "child workdir"
        child_dir.mkdir(parents=True)
        parent_env = self.write_env(parent / ".env", "# parent comment\nSENSENOVA_API_KEY=parent-shared-key\nCUSTOM_X=keep\n")
        before = parent_env.read_bytes()
        cfg = Configuration(None, environ={}, cwd=child_dir)
        public = cfg.public()
        self.assertEqual(Path(public["env_file"]), parent_env)
        self.assertEqual(Path(public["save_target"]), child_dir / ".env")
        self.assertTrue(any("父目录" in w for w in public["warnings"]))
        key = fake_key()
        saved = cfg.save({"api_key": key, "base_url": "http://127.0.0.1:8123/v1", "model": "sensenova-u1.6-lite"})
        self.assertTrue(saved["configured"])
        self.assertEqual(parent_env.read_bytes(), before, "parent .env must remain byte-identical")
        child_text = (child_dir / ".env").read_text(encoding="utf-8")
        # The child file must contain only image-specific settings plus the
        # explicitly entered key; parent keys, aliases, comments and unrelated
        # values must never be copied.
        self.assertNotIn("parent-shared-key", child_text)
        self.assertNotIn("CUSTOM_X", child_text)
        self.assertNotIn("# parent comment", child_text)
        self.assertIn(f"SN_IMAGE_GEN_API_KEY={json.dumps(key, ensure_ascii=False)}", child_text)
        self.assertIn("SN_IMAGE_GEN_BASE_URL=", child_text)
        self.assertIn("SN_IMAGE_GEN_MODEL=", child_text)
        self.assertIn('SN_IMAGE_GEN_MODEL_TYPE="sensenova"', child_text)
        self.assertEqual(sorted(line.split("=", 1)[0] for line in child_text.strip().splitlines()),
                         ["SN_IMAGE_GEN_API_KEY", "SN_IMAGE_GEN_BASE_URL", "SN_IMAGE_GEN_MODEL", "SN_IMAGE_GEN_MODEL_TYPE"])
        self.assertEqual(cfg.runner_env()["SN_ENV_FILE"], str(child_dir / ".env"))
        self.assertEqual(cfg.resolve()["api_key"], key)

    def test_empty_key_save_blocked_when_credential_only_from_parent_file(self):
        parent = self.root / "父项目"
        child_dir = parent / "child workdir"
        child_dir.mkdir(parents=True)
        parent_env = self.write_env(parent / ".env", "SENSENOVA_API_KEY=parent-shared-key\n")
        before = parent_env.read_bytes()
        cfg = Configuration(None, environ={}, cwd=child_dir)
        self.assertTrue(cfg.resolve()["api_key"])
        with self.assertRaises(StudioError) as ctx:
            cfg.save({"api_key": "", "base_url": "http://127.0.0.1:8123/v1", "model": "sensenova-u1.6-lite"})
        self.assertEqual(ctx.exception.code, "childKeyRequired")
        self.assertFalse((child_dir / ".env").exists())
        self.assertEqual(parent_env.read_bytes(), before)
        # A process-supplied credential may keep running without being persisted.
        proc_cfg = Configuration(None, environ={"SENSENOVA_API_KEY": "proc-supplied-key"}, cwd=child_dir)
        save_body = {"api_key": "", "base_url": "http://127.0.0.1:8123/v1", "model": "sensenova-u1.6-lite"}
        with self.assertRaises(StudioError) as ctx_confirm:
            proc_cfg.save(save_body)
        self.assertEqual(ctx_confirm.exception.code, "endpointKeyConfirm")
        saved = proc_cfg.save({**save_body, "endpoint_confirmation_token": ctx_confirm.exception.params["confirmation_token"]})
        self.assertTrue(saved["configured"])
        child_text = (child_dir / ".env").read_text(encoding="utf-8")
        self.assertNotIn("proc-supplied-key", child_text)
        self.assertNotIn("parent-shared-key", child_text)
        self.assertEqual(proc_cfg.resolve()["api_key"], "proc-supplied-key")

    def test_atomic_save_preserves_comments_shared_keys_and_hot_reloads(self):
        dotenv = self.write_env(
            self.root / ".env",
            "# top comment\nSENSENOVA_API_KEY=shared-secret-value\n"
            "SN_IMAGE_GEN_API_KEY=old-image-key  # trailing on replaced line\n"
            "MY_CUSTOM=hello # inline\nexport SN_BASE_URL=\"https://old.example.test/v1\"\n",
        )
        env_file_snapshot = os.environ.get("SN_ENV_FILE")
        os.environ.pop("SN_ENV_FILE", None)
        self.addCleanup(lambda: os.environ.__setitem__("SN_ENV_FILE", env_file_snapshot) if env_file_snapshot else None)
        cfg = Configuration(dotenv, environ={})
        new_key = fake_key()
        cfg.save({"api_key": new_key, "base_url": "https://new.example.test/v1", "model": "sensenova-u1.6-lite-fast"})
        text = dotenv.read_text(encoding="utf-8")
        self.assertIn("# top comment", text)
        self.assertIn("SENSENOVA_API_KEY=shared-secret-value", text)
        self.assertIn("MY_CUSTOM=hello # inline", text)
        self.assertIn("export SN_BASE_URL=", text)
        self.assertEqual(text.count("SN_IMAGE_GEN_API_KEY="), 1)
        self.assertNotIn("old-image-key", text)
        self.assertEqual(list(dotenv.parent.glob("*.tmp")), [])
        self.assertEqual(list(dotenv.parent.glob(".*.tmp")), [])
        # Hot reload: same Configuration instance sees new values without re-import.
        self.assertEqual(cfg.public()["base_url"], "https://new.example.test/v1")
        # Save with empty api_key keeps existing key and file still contains it once.
        cfg.save({"api_key": "", "base_url": "https://new.example.test/v1", "model": "sensenova-u1.6-lite"})
        self.assertIn(new_key, dotenv.read_text(encoding="utf-8"))
        self.assertNotIn(new_key, json.dumps(cfg.public(), ensure_ascii=False))
        self.assertFalse(new_key in json.dumps(dict(os.environ)))

    def test_explicit_missing_env_file_never_reads_other_project_and_process_overrides_reported(self):
        other_dir = self.root / "other"
        other_env = self.write_env(other_dir / ".env", "SENSENOVA_API_KEY=other-project-key\nSN_IMAGE_GEN_BASE_URL=http://other:1/v1\n")
        explicit = other_dir / "nested" / "custom.env"
        cfg = Configuration(explicit, environ={"SN_IMAGE_GEN_BASE_URL": "http://proc:2/v1"}, cwd=other_dir)
        resolved = cfg.resolve()
        self.assertEqual(resolved["base_url"], "http://proc:2/v1")
        self.assertEqual(resolved["api_key"], "", "must not fall back to other .env when explicit file missing")
        public = cfg.public()
        self.assertIn("SN_IMAGE_GEN_BASE_URL", public["overridden_fields"])
        self.assertTrue(any("不存在" in w for w in public["warnings"]))
        # A URL that the process env would shadow must be rejected before write.
        with self.assertRaises(StudioError) as ctx:
            cfg.save({"api_key": fake_key(), "base_url": "http://127.0.0.1:9999/v1", "model": "sensenova-u1.6-lite"})
        self.assertEqual(ctx.exception.code, "baseURLOverriddenByProcess")
        self.assertFalse(explicit.is_file())
        # Clearing the overriding variable lets the same save succeed.
        cfg = Configuration(explicit, environ={}, cwd=other_dir)
        cfg.save({"api_key": fake_key(), "base_url": "http://127.0.0.1:9999/v1", "model": "sensenova-u1.6-lite"})
        self.assertTrue(explicit.is_file())
        self.assertIn("other-project-key", other_env.read_text(encoding="utf-8"),
                      "explicit missing file must not copy another project's .env")

    def test_blank_process_env_key_warns_that_it_shadows_file_value(self):
        dotenv = self.write_env(self.root / ".env", "SENSENOVA_API_KEY=file-key-value\n")
        cfg = Configuration(dotenv, environ={"SENSENOVA_API_KEY": ""})
        public = cfg.public()
        self.assertFalse(public["has_key"], "blank process variable blocks dotenv under override=False")
        self.assertTrue(any("空字符串" in w and "SENSENOVA_API_KEY" in w for w in public["warnings"]))

    def test_endpoint_change_requires_confirmation_to_reuse_existing_key(self):
        dotenv = self.write_env(self.root / ".env", f"SN_IMAGE_GEN_API_KEY={fake_key()}\nSN_IMAGE_GEN_BASE_URL=http://one.test/v1\n")
        cfg = Configuration(dotenv, environ={})
        body = {"api_key": "", "base_url": "http://two.test/v1", "model": "sensenova-u1.6-lite"}
        with self.assertRaises(StudioError) as ctx:
            cfg.save(body)
        self.assertEqual(ctx.exception.code, "endpointKeyConfirm")
        self.assertIn("http://one.test/v1", dotenv.read_text(encoding="utf-8"))
        token = ctx.exception.params["confirmation_token"]
        self.assertTrue(token)
        # The legacy boolean must not bypass server-side confirmation on the
        # request path (HTTP default); only the one-shot CLI may allow it.
        with self.assertRaises(StudioError) as ctx2:
            cfg.save({**body, "allow_endpoint_key_reuse": True})
        self.assertEqual(ctx2.exception.code, "endpointKeyConfirm")
        self.assertIn("http://one.test/v1", dotenv.read_text(encoding="utf-8"))
        # A token issued for a different endpoint or config version is refused.
        stale = ctx2.exception.params["confirmation_token"]
        with self.assertRaises(StudioError) as ctx3:
            cfg.save({**body, "base_url": "http://three.test/v1", "endpoint_confirmation_token": stale})
        self.assertEqual(ctx3.exception.code, "endpointKeyConfirm")
        fresh_token = ctx3.exception.params["confirmation_token"]
        saved = cfg.save({**body, "endpoint_confirmation_token": token})
        self.assertTrue(saved["configured"])
        self.assertIn("http://two.test/v1", dotenv.read_text(encoding="utf-8"))
        # One-time: the consumed token cannot authorize another endpoint change.
        with self.assertRaises(StudioError) as ctx4:
            cfg.save({"api_key": "", "base_url": "http://three.test/v1", "model": "sensenova-u1.6-lite",
                      "endpoint_confirmation_token": fresh_token})
        self.assertEqual(ctx4.exception.code, "endpointKeyConfirm")
        # CLI-style one-shot save keeps honoring the explicit boolean.
        dotenv2 = self.write_env(self.root / "cli.env", f"SN_IMAGE_GEN_API_KEY={fake_key()}\nSN_IMAGE_GEN_BASE_URL=http://one.test/v1\n")
        cli_cfg = Configuration(dotenv2, environ={})
        cli_saved = cli_cfg.save({**body, "allow_endpoint_key_reuse": True}, allow_legacy_reuse=True)
        self.assertTrue(cli_saved["configured"])
        self.assertIn("http://two.test/v1", dotenv2.read_text(encoding="utf-8"))

    def test_non_u16_protocol_or_model_keeps_original_and_reports_unconfigured(self):
        dotenv = self.write_env(
            self.root / ".env",
            "SENSENOVA_API_KEY=k1234567890\nSN_IMAGE_GEN_MODEL_TYPE=nano-banana\nSN_IMAGE_GEN_MODEL=nano-banana-pro\n",
        )
        cfg = Configuration(dotenv, environ={})
        public = cfg.public()
        self.assertFalse(public["configured"])
        self.assertTrue(any("SN_IMAGE_GEN_MODEL_TYPE" in m for m in public["missing"]))
        self.assertIn("nano-banana", dotenv.read_text(encoding="utf-8"))


class AgentBridgeSecurityTests(unittest.TestCase):
    def test_child_environment_strips_credentials_case_insensitively(self):
        source = {
            "PATH": "C:/fake-bin", "USERPROFILE": "C:/Users/fixture",
            "OPENAI_API_KEY": "harness-own-login", "ANTHROPIC_API_KEY": "harness-own-anthropic",
            "SN_API_KEY": "legacy", "sn_image_gen_api_key": "lower-image",
            "sN_EnV_FiLe": "C:/other/.env", "SENSENOVA_API_KEY": "shared",
            "sensenova_chat_api_key": "chat", "SN_IMAGE_GEN_BASE_URL": "http://x/v1",
            "SN_CHAT_API_KEY": "chat2", "SN_TEXT_API_KEY": "text", "SN_VISION_API_KEY": "vision",
            "IMAGE_API_KEY": "img", "TEXT_API_KEY": "t2", "CHAT_API_KEY": "c2", "VISION_API_KEY": "v2",
        }
        result = child_environment(source)
        for leaked in ("SN_API_KEY", "sn_image_gen_api_key", "sN_EnV_FiLe", "SENSENOVA_API_KEY",
                       "sensenova_chat_api_key", "SN_IMAGE_GEN_BASE_URL", "IMAGE_API_KEY", "CHAT_API_KEY"):
            self.assertNotIn(leaked, result)
        for key in result:
            self.assertFalse(key.upper().startswith(("SN_", "SENSENOVA_")), key)
        self.assertEqual(result["PATH"], "C:/fake-bin")
        self.assertEqual(result["OPENAI_API_KEY"], "harness-own-login")

    def test_allowed_command_and_path_scope(self):
        with tempfile.TemporaryDirectory(prefix="job dir 中文-") as tmp:
            job = Path(tmp).resolve()
            (job / "execute_task.py").write_text("# stub", encoding="utf-8")
            client = WorkspaceClient(job, lambda event: None)
            script = str(job / "execute_task.py")
            result = str(job / "rewrite-result.json")
            self.assertTrue(client.allowed_command(sys.executable, [script, "--result", result]))
            quoted = shlex.join([sys.executable, script, "--result", result])
            self.assertTrue(client.allowed_command(quoted), quoted)
            if os.name == "nt":
                win_cmd = f'"{sys.executable}" "{script}" --result "{result}"'
                self.assertTrue(client.allowed_command(win_cmd), win_cmd)
            self.assertTrue(client.allowed_command("bash", ["-c", quoted]))
            bad = [
                [sys.executable, script, "--result", str(job / "other.json")],
                [sys.executable, str(job / ".." / "execute_task.py"), "--result", result],
                [sys.executable, "-c", "print(1)"],
                [sys.executable, script, "--result", result, "&&", "dir"],
                ["rm", "-rf", str(job)],
            ]
            for argv in bad:
                self.assertFalse(client.allowed_command(argv[0], argv[1:]), argv)
            self.assertFalse(client.allowed_command(quoted + " && echo hacked"))
            self.assertFalse(client.allowed_command(sys.executable, [script + "x", "--result", result]))
            with self.assertRaises(ValueError):
                client.path(str(job / ".." / "outside.txt"))
            with self.assertRaises(ValueError):
                client.path(str(job / "task-input.json"), write=True)
            self.assertEqual(client.path(result, write=True), Path(result))

    def test_bridge_public_distinguishes_sdk_and_harness_missing(self):
        sys.path.insert(0, str(STUDIO_DIR / "scripts"))
        import importlib.util
        from unittest.mock import patch

        from agent_bridge import AgentBridge

        real_find_spec = importlib.util.find_spec
        with patch.object(importlib.util, "find_spec", side_effect=lambda name: None if name == "acp" else real_find_spec(name)):
            bridge = AgentBridge("codex", ["definitely-missing-codex-acp-binary"])
            info = bridge.public()
            self.assertFalse(info["available"])
            self.assertTrue(any("ACP Python SDK" in m for m in info["missing_requirements"]))
            self.assertTrue(any("definitely-missing-codex-acp-binary" in m for m in info["missing_requirements"]))
            self.assertIn("直接生图不受影响", info["message"])
        with patch("shutil.which", return_value=None):
            bridge = AgentBridge("claude", None)
            info = bridge.public()
            self.assertFalse(info["available"])
            self.assertTrue(info["sdk_available"])
            self.assertTrue(any("claude-agent-acp" in m for m in info["missing_requirements"]))


class RoundTwoConfigRegressionTests(unittest.TestCase):
    """Target safety, parser compatibility and port validation."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio cfg 二轮-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def write_env(self, path: Path, text: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_r3_symlinked_autodiscovered_target_refused_parent_untouched(self):
        parent = self.root / "父项目"
        child = parent / "子目录"
        child.mkdir(parents=True)
        parent_env = self.write_env(
            parent / ".env",
            "SENSENOVA_API_KEY=parent-fake-key\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
        )
        before = (parent_env.read_bytes(), parent_env.stat().st_mtime_ns)
        link = child / ".env"
        try:
            os.symlink(parent_env, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"file symlinks unavailable on this platform: {exc}")
        cfg = Configuration(environ=clean_env(), cwd=child)
        with self.assertRaises(StudioError) as ctx:
            cfg.save({"api_key": fake_key(), "base_url": "http://127.0.0.1:8/v1", "model": "sensenova-u1.6-lite"})
        self.assertEqual(ctx.exception.code, "saveTargetConflict")
        self.assertEqual((parent_env.read_bytes(), parent_env.stat().st_mtime_ns), before,
                         "parent file must stay untouched")
        self.assertTrue(link.is_symlink(), "the link entry itself must not be replaced")

    @unittest.skipUnless(os.name == "nt", "directory junction semantics")
    def test_r3_junctioned_startup_dir_refused_parent_untouched(self):
        parent = self.root / "真实目录"
        parent.mkdir()
        parent_env = self.write_env(
            parent / ".env",
            "SENSENOVA_API_KEY=parent-fake-key\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
        )
        before = (parent_env.read_bytes(), parent_env.stat().st_mtime_ns)
        junction = self.root / "入口联接"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(parent)],
                       capture_output=True, check=True)
        cfg = Configuration(environ=clean_env(), cwd=junction)
        with self.assertRaises(StudioError) as ctx:
            cfg.save({"api_key": fake_key(), "base_url": "http://127.0.0.1:8/v1", "model": "sensenova-u1.6-lite"})
        self.assertEqual(ctx.exception.code, "saveTargetConflict")
        self.assertEqual((parent_env.read_bytes(), parent_env.stat().st_mtime_ns), before)
        self.assertTrue(junction.exists(), "junction must remain intact")

    def test_r3_preexisting_zero_byte_env_accepts_first_save(self):
        child = self.root / "子 项目"
        child.mkdir()
        empty = child / ".env"
        empty.write_bytes(b"")
        cfg = Configuration(environ=clean_env(), cwd=child)
        self.assertEqual(str(cfg.save_target), str(empty))
        key = fake_key()
        saved = cfg.save({"api_key": key, "base_url": "http://127.0.0.1:8/v1", "model": "sensenova-u1.6-lite"})
        self.assertTrue(saved["configured"], saved)
        text = empty.read_text(encoding="utf-8")
        self.assertIn("SN_IMAGE_GEN_API_KEY", text)
        fresh = Configuration(environ=clean_env(), cwd=child)
        self.assertEqual(fresh.resolve()["api_key"], key)
        self.assertEqual(fresh.resolve()["base_url"], "http://127.0.0.1:8/v1")

    def test_r3_concurrent_creation_between_fsync_and_publish_is_conflict(self):
        from unittest.mock import patch as mock_patch

        import configuration as configuration_module

        child = self.root / "并发 新建"
        child.mkdir()
        target = child / ".env"
        competitor = b"COMPETITOR=kept-intact\n"
        real_link = os.link

        def racing_link(src, dst, *args, **kwargs):
            Path(dst).write_bytes(competitor)  # another writer wins the race
            return real_link(src, dst, *args, **kwargs)

        with mock_patch.object(configuration_module.os, "link", side_effect=racing_link):
            cfg = Configuration(environ=clean_env(), cwd=child)
            with self.assertRaises(StudioError) as ctx:
                cfg.save({"api_key": fake_key(), "base_url": "http://127.0.0.1:8/v1", "model": "sensenova-u1.6-lite"})
        self.assertEqual(ctx.exception.code, "saveTargetConflict")
        self.assertEqual(target.read_bytes(), competitor, "competitor content must be preserved")
        residues = [p.name for p in child.iterdir() if p != target and ".tmp" in p.name]
        self.assertEqual(residues, [], "this save's temporary file must be cleaned up")

    def test_r3_external_change_before_lock_read_is_rejected(self):
        from unittest.mock import patch as mock_patch

        import configuration as configuration_module

        child = self.root / "外部 改写"
        child.mkdir()
        target = self.write_env(child / ".env", "SN_IMAGE_GEN_API_KEY=start-fake-key\n")
        competitor = "SN_IMAGE_GEN_API_KEY=other-writer-key\n"
        real_lock = configuration_module._locked_target

        class RacingLock:
            def __init__(self, path):
                self._inner = real_lock(path)

            def __enter__(self):
                target.write_text(competitor, encoding="utf-8")
                return self._inner.__enter__()

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

        with mock_patch.object(configuration_module, "_locked_target", side_effect=RacingLock):
            cfg = Configuration(target, environ=clean_env())
            with self.assertRaises(StudioError) as ctx:
                cfg.save({"api_key": fake_key(), "base_url": "http://127.0.0.1:8/v1", "model": "sensenova-u1.6-lite"})
        self.assertEqual(ctx.exception.code, "saveTargetConflict")
        self.assertEqual(target.read_text(encoding="utf-8"), competitor,
                         "the concurrent winner must stay intact")

    def test_r3_replace_failure_keeps_original_file_and_cleans_temp(self):
        from unittest.mock import patch as mock_patch

        import configuration as configuration_module

        child = self.root / "替换 失败"
        child.mkdir()
        original = "SN_IMAGE_GEN_API_KEY=orig-fake-key\n# keep comment\n"
        target = self.write_env(child / ".env", original)
        with mock_patch.object(configuration_module.os, "replace", side_effect=OSError("disk full")):
            cfg = Configuration(target, environ=clean_env())
            with self.assertRaises(OSError):
                cfg.save({"api_key": fake_key(), "base_url": "http://127.0.0.1:8/v1", "model": "sensenova-u1.6-lite"})
        self.assertEqual(target.read_text(encoding="utf-8"), original)
        residues = [p.name for p in child.iterdir() if p != target and ".tmp" in p.name]
        self.assertEqual(residues, [], "failed replace must not leave temporary files")

    def test_r1a_quoted_key_with_comment_requires_endpoint_confirm(self):
        child = self.root / "注释 引号"
        child.mkdir()
        target = self.write_env(
            child / ".env",
            'SN_IMAGE_GEN_API_KEY="quoted-fake-key" # trailing comment\n'
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
        )
        before = target.read_bytes()
        cfg = Configuration(target, environ=clean_env())
        self.assertEqual(cfg.resolve()["api_key"], "quoted-fake-key")
        with self.assertRaises(StudioError) as ctx:
            cfg.save({"api_key": "", "base_url": "http://127.0.0.1:8/v1", "model": "sensenova-u1.6-lite"})
        self.assertEqual(ctx.exception.code, "endpointKeyConfirm")
        self.assertEqual(target.read_bytes(), before)

    def test_r1a_variable_reference_key_requires_endpoint_confirm(self):
        child = self.root / "变量 引用"
        child.mkdir()
        self.write_env(
            child / ".env",
            "SN_IMAGE_GEN_API_KEY=${DEMO_LOCAL_VAR}\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
        )
        env = clean_env(DEMO_LOCAL_VAR="expanded-fake-key")
        cfg = Configuration(child / ".env", environ=env)
        self.assertEqual(cfg.resolve()["api_key"], "expanded-fake-key",
                         "resolve must expand like the runtime dotenv path")
        with self.assertRaises(StudioError) as ctx:
            cfg.save({"api_key": "", "base_url": "http://127.0.0.1:8/v1", "model": "sensenova-u1.6-lite"})
        self.assertEqual(ctx.exception.code, "endpointKeyConfirm")

    def test_private_references_cannot_become_public_settings(self):
        for source in ("SN_IMAGE_GEN_API_KEY", "SENSENOVA_API_KEY", "SN_API_KEY", "SN_LAUNCH_TOKEN"):
            with self.subTest(source=source):
                secret = fake_key()
                path = self.write_env(self.root / ".env", "ALIAS=${" + source + "}\n"
                                      "SN_IMAGE_GEN_MODEL=${ALIAS}\n")
                cfg = Configuration(path, environ=clean_env(**{source: secret}))
                public = cfg.public()
                self.assertFalse(secret in json.dumps(public))
                self.assertFalse(public["configured"])
                self.assertNotIn("config_version", public)
                before = path.read_bytes()
                for action, args in ((cfg.resolve, ()), (cfg.runner_env, ()), (cfg.save, (public,))):
                    with self.assertRaises(StudioError) as caught:
                        action(*args)
                    self.assertEqual(caught.exception.code, "privateConfigReference")
                    self.assertFalse(secret in str(caught.exception))
                    self.assertTrue(path.read_bytes() == before)

    def test_private_reference_alias_and_process_override(self):
        secret = fake_key()
        path = self.write_env(self.root / ".env",
                              "SN_IMAGE_GEN_API_KEY=${PROJECT_VALUE}\n"
                              "MID=${PROJECT_VALUE}\nSN_BASE_URL=http://localhost/${MID}\n")
        env = clean_env(PROJECT_VALUE=secret, SN_BASE_URL="http://localhost/safe")
        self.assertNotIn("config_version", Configuration(path, environ=env).public())
        path.write_text("ROOT=http://localhost\nSN_BASE_URL=${ROOT}/safe\n", encoding="utf-8")
        cfg = Configuration(path, environ=clean_env(SN_LAUNCH_TOKEN=secret))
        self.assertEqual(cfg.public()["base_url"], "http://localhost/safe")
        self.assertNotIn("SN_LAUNCH_TOKEN", cfg.runner_env().keys())

    def _assert_private_config_blocked(self, path, env, marker):
        cfg = Configuration(path, environ=env)
        public = cfg.public()
        self.assertFalse(public["configured"])
        self.assertNotIn("config_version", public)
        self.assertNotIn(marker, json.dumps(public, ensure_ascii=False))
        before = path.read_bytes()
        for action in (cfg.resolve, cfg.runner_env, lambda: cfg.save(public)):
            with self.assertRaises(StudioError) as caught:
                action()
            self.assertEqual(caught.exception.code, "privateConfigReference")
            self.assertNotIn(marker, str(caught.exception))
            self.assertEqual(path.read_bytes(), before)

    def test_historical_credential_process_sources_block_public_reload_until_removed(self):
        secret = fake_key()
        env = clean_env(WORKSPACE_VALUE=secret, OPENAI_API_KEY="harness-login")
        path = self.write_env(
            self.root / "historical-source.env",
            "SN_IMAGE_GEN_API_KEY=${WORKSPACE_VALUE}\n",
        )
        cfg = Configuration(path, environ=env)
        self.assertTrue(cfg.public()["configured"])
        path.write_text(
            "SN_IMAGE_GEN_API_KEY=replacement-fake-key\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/${WORKSPACE_VALUE}\n",
            encoding="utf-8",
        )
        before = path.read_bytes()
        public = cfg.public()
        self.assertFalse(public["configured"])
        self.assertNotIn("config_version", public)
        self.assertNotIn(secret, json.dumps(public, ensure_ascii=False))
        for action in (cfg.resolve, cfg.runner_env, cfg.execution_context, lambda: cfg.save(public)):
            with self.assertRaises(StudioError) as caught:
                action()
            self.assertEqual(caught.exception.code, "privateConfigReference")
            self.assertNotIn(secret, str(caught.exception))
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse("WORKSPACE_VALUE" in cfg.agent_environment())
        self.assertEqual(cfg.agent_environment().get("OPENAI_API_KEY"), "harness-login")
        env.pop("WORKSPACE_VALUE")
        recovered = cfg.public()
        self.assertTrue(recovered["configured"])
        self.assertIn("config_version", recovered)
        self.assertEqual(recovered["base_url"], "http://localhost")
        self.assertNotIn(secret, json.dumps(recovered, ensure_ascii=False))
        self.assertEqual(cfg.resolve()["base_url"], "http://localhost")

    def test_acp_aliases_follow_assignment_time_process_hits(self):
        login = "harness-login-fixture"
        secret = fake_key()
        cases = [
            (
                "later-default",
                "SN_CHAT_API_KEY=${LATER:-fixture}\n"
                "LATER=${OPENAI_API_KEY}\nSN_IMAGE_GEN_API_KEY=fixture\n",
                {"OPENAI_API_KEY": login, "WORKSPACE_VALUE": secret},
                True,
            ),
            (
                "case-sensitive-default",
                "SN_CHAT_API_KEY=${openai_api_key:-fixture}\nSN_IMAGE_GEN_API_KEY=fixture\n",
                {"OPENAI_API_KEY": login, "WORKSPACE_VALUE": secret},
                True,
            ),
        ]
        for label, text, overrides, keeps_login in cases:
            with self.subTest(case=label):
                path = self.write_env(self.root / f"r15-{label}.env", text)
                cfg = Configuration(path, environ=clean_env(**overrides))
                self.assertTrue(cfg.public()["configured"])
                client = WorkspaceClient(self.root, lambda event: None, environment=cfg.agent_environment())
                if keeps_login:
                    self.assertEqual(client.environment.get("OPENAI_API_KEY"), login)
                else:
                    self.assertFalse("OPENAI_API_KEY" in client.environment)
                self.assertFalse("LATER" in client.environment)
                self.assertEqual(client.environment.get("WORKSPACE_VALUE"), secret)
        for label, text in (
            ("direct", "SN_CHAT_API_KEY=${WORKSPACE_VALUE}\nSN_IMAGE_GEN_API_KEY=fixture\n"),
            ("multi-level", "MID=${WORKSPACE_VALUE}\nSN_IMAGE_GEN_API_KEY=${MID}\nSN_CHAT_API_KEY=fixture\n"),
        ):
            with self.subTest(case=label):
                path = self.write_env(self.root / f"r15-hit-{label}.env", text)
                cfg = Configuration(path, environ=clean_env(
                    WORKSPACE_VALUE=secret, OPENAI_API_KEY=login,
                ))
                self.assertTrue(cfg.public()["configured"])
                client = WorkspaceClient(self.root, lambda event: None, environment=cfg.agent_environment())
                self.assertFalse("WORKSPACE_VALUE" in client.environment)
                self.assertEqual(client.environment.get("OPENAI_API_KEY"), login)
                path.write_text("SN_IMAGE_GEN_API_KEY=changed\nSN_CHAT_API_KEY=changed\n", encoding="utf-8")
                self.assertFalse("WORKSPACE_VALUE" in cfg.agent_environment())
                self.assertEqual(cfg.agent_environment().get("OPENAI_API_KEY"), login)

    def test_acp_aliases_follow_effective_private_values(self):
        login = "harness-login-fixture"
        cases = [
            (
                "file-overwritten",
                "SN_CHAT_API_KEY=${OPENAI_API_KEY}\n"
                "SN_CHAT_API_KEY=fixture-chat\nSN_IMAGE_GEN_API_KEY=fixture-image\n",
                {"OPENAI_API_KEY": login},
            ),
            (
                "process-overridden",
                "SN_CHAT_API_KEY=${OPENAI_API_KEY}\nSN_IMAGE_GEN_API_KEY=fixture-image\n",
                {"OPENAI_API_KEY": login, "SN_CHAT_API_KEY": "process-chat"},
            ),
        ]
        for label, text, env in cases:
            with self.subTest(case=label):
                path = self.write_env(self.root / f"r16-{label}.env", text)
                cfg = Configuration(path, environ=clean_env(**env))
                self.assertTrue(cfg.public()["configured"])
                client = WorkspaceClient(self.root, lambda event: None, environment=cfg.agent_environment())
                self.assertEqual(client.environment.get("OPENAI_API_KEY"), login)

    def test_rejected_config_does_not_persist_protected_process_sources(self):
        secret = fake_key()
        env = clean_env(SN_BASE_URL=f"http://127.0.0.1:19901/{secret}")
        path = self.write_env(
            self.root / "r16-rejected-source.env",
            "SN_IMAGE_GEN_API_KEY=${SN_BASE_URL}\nSN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
        )
        cfg = Configuration(path, environ=env)
        blocked = cfg.public()
        self.assertFalse(blocked["configured"])
        self.assertNotIn("config_version", blocked)
        self.assertNotIn(secret, json.dumps(blocked, ensure_ascii=False))
        path.write_text(
            f"SN_IMAGE_GEN_API_KEY={fake_key()}\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:19902/safe\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
            encoding="utf-8",
        )
        fixed = cfg.public()
        self.assertTrue(fixed["configured"], fixed)
        self.assertEqual(fixed["base_url"], "http://127.0.0.1:19902/safe")
        self.assertIn("config_version", fixed)
        self.assertNotIn(secret, json.dumps(fixed, ensure_ascii=False))

    def test_same_value_process_override_alias_stays_protected_and_excluded(self):
        secret = fake_key()
        env = clean_env(
            WORKSPACE_VALUE=secret, SN_IMAGE_GEN_API_KEY=secret,
            OPENAI_API_KEY="harness-login",
        )
        path = self.write_env(
            self.root / "r17-same-value-override.env",
            "SN_IMAGE_GEN_API_KEY=${WORKSPACE_VALUE}\n",
        )
        cfg = Configuration(path, environ=env)
        initial = cfg.public()
        self.assertTrue(initial["configured"])
        self.assertFalse("WORKSPACE_VALUE" in cfg.agent_environment())
        self.assertEqual(cfg.agent_environment().get("OPENAI_API_KEY"), "harness-login")
        path.write_text(
            "SN_IMAGE_GEN_API_KEY=replacement-fake-key\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/${WORKSPACE_VALUE}\n",
            encoding="utf-8",
        )
        before = path.read_bytes()
        blocked = cfg.public()
        self.assertFalse(blocked["configured"])
        self.assertNotIn("config_version", blocked)
        self.assertNotIn(secret, json.dumps(blocked, ensure_ascii=False))
        with self.assertRaises(StudioError) as caught:
            cfg.save(blocked)
        self.assertEqual(caught.exception.code, "privateConfigReference")
        self.assertNotIn(secret, str(caught.exception))
        self.assertEqual(path.read_bytes(), before)
        env.pop("WORKSPACE_VALUE")
        recovered = cfg.public()
        self.assertTrue(recovered["configured"])
        self.assertIn("config_version", recovered)
        self.assertEqual(recovered["base_url"], "http://localhost")
        self.assertNotIn(secret, json.dumps(recovered, ensure_ascii=False))

    def test_blank_process_key_fallback_alias_stays_protected(self):
        secret = fake_key()
        env = clean_env(
            SN_IMAGE_GEN_API_KEY="", SENSENOVA_API_KEY=secret,
            WORKSPACE_VALUE=secret, OPENAI_API_KEY="harness-login",
        )
        path = self.write_env(
            self.root / "r18-blank-fallback.env",
            "SN_IMAGE_GEN_API_KEY=${WORKSPACE_VALUE}\n",
        )
        cfg = Configuration(path, environ=env)
        initial = cfg.public()
        self.assertTrue(initial["configured"])
        self.assertEqual(initial["key_source"], "SENSENOVA_API_KEY")
        self.assertFalse("WORKSPACE_VALUE" in cfg.agent_environment())
        self.assertEqual(cfg.agent_environment().get("OPENAI_API_KEY"), "harness-login")
        path.write_text(
            "SN_IMAGE_GEN_API_KEY=${WORKSPACE_VALUE}\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/${WORKSPACE_VALUE}\n",
            encoding="utf-8",
        )
        blocked = cfg.public()
        self.assertFalse(blocked["configured"])
        self.assertNotIn("config_version", blocked)
        self.assertNotIn(secret, json.dumps(blocked, ensure_ascii=False))
        with self.assertRaises(StudioError) as caught:
            cfg.save(blocked)
        self.assertEqual(caught.exception.code, "privateConfigReference")
        path.write_text(
            "SN_IMAGE_GEN_API_KEY=fixture-other\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/ok\n",
            encoding="utf-8",
        )
        recovered = cfg.public()
        self.assertTrue(recovered["configured"])
        self.assertNotIn(secret, json.dumps(recovered, ensure_ascii=False))

    def test_duplicate_assignment_blocks_on_first_read_without_commit(self):
        secret = fake_key()
        env = clean_env(SN_IMAGE_GEN_API_KEY=secret, WORKSPACE_VALUE=secret)
        text = (
            "SN_IMAGE_GEN_API_KEY=${WORKSPACE_VALUE}\n"
            "SN_IMAGE_GEN_API_KEY=fixture-other\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/${WORKSPACE_VALUE}\n"
        )
        path = self.write_env(self.root / "r18-dup-first-read.env", text)
        cfg = Configuration(path, environ=env)
        blocked = cfg.public()
        self.assertFalse(blocked["configured"])
        self.assertNotIn("config_version", blocked)
        self.assertNotIn(secret, json.dumps(blocked, ensure_ascii=False))
        self.assertNotIn("WORKSPACE_VALUE", cfg._private_sources)
        self.assertNotIn("WORKSPACE_VALUE", cfg._private_aliases)
        with self.assertRaises(StudioError) as caught:
            cfg.execution_context()
        self.assertEqual(caught.exception.code, "privateConfigReference")
        self.assertNotIn("WORKSPACE_VALUE", cfg._private_sources)
        path.write_text(
            "SN_IMAGE_GEN_API_KEY=fixture-other\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/ok\n",
            encoding="utf-8",
        )
        recovered = cfg.public()
        self.assertTrue(recovered["configured"])
        self.assertEqual(recovered["key_source"], "SN_IMAGE_GEN_API_KEY")
        self.assertNotIn("WORKSPACE_VALUE", cfg._private_sources)
        cfg_retry = Configuration(path, environ=env)
        path.write_text(text, encoding="utf-8")
        blocked_retry = cfg_retry.public()
        self.assertFalse(blocked_retry["configured"])
        self.assertNotIn("WORKSPACE_VALUE", cfg_retry._private_sources)

    def test_split_segment_alias_concat_equals_process_key_is_protected(self):
        secret = fake_key()
        env = clean_env(
            SN_IMAGE_GEN_API_KEY=secret,
            PART_A=secret[:9], PART_B=secret[9:],
        )
        self.assertEqual(env["PART_A"] + env["PART_B"], secret)
        path = self.write_env(
            self.root / "r18-split-segments.env",
            "SN_IMAGE_GEN_API_KEY=${PART_A}${PART_B}\n",
        )
        cfg = Configuration(path, environ=env)
        initial = cfg.public()
        self.assertTrue(initial["configured"])
        agent = cfg.agent_environment()
        self.assertFalse("PART_A" in agent)
        self.assertFalse("PART_B" in agent)
        path.write_text(
            "SN_IMAGE_GEN_API_KEY=${PART_A}${PART_B}\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/${PART_A}${PART_B}\n",
            encoding="utf-8",
        )
        blocked = cfg.public()
        self.assertFalse(blocked["configured"])
        self.assertNotIn("config_version", blocked)
        self.assertNotIn(secret, json.dumps(blocked, ensure_ascii=False))

    def test_lower_priority_key_alias_stays_protected(self):
        secret = fake_key()
        env = clean_env(WORKSPACE_VALUE=secret, OPENAI_API_KEY="harness-login")
        path = self.write_env(
            self.root / "r19-lower-key.env",
            "SN_IMAGE_GEN_API_KEY=fixture-image\nSENSENOVA_API_KEY=${WORKSPACE_VALUE}\n",
        )
        cfg = Configuration(path, environ=env)
        initial = cfg.public()
        self.assertTrue(initial["configured"])
        self.assertEqual(initial["key_source"], "SN_IMAGE_GEN_API_KEY")
        agent = cfg.agent_environment()
        self.assertFalse("WORKSPACE_VALUE" in agent)
        self.assertEqual(agent.get("OPENAI_API_KEY"), "harness-login")
        path.write_text(
            "SN_IMAGE_GEN_API_KEY=replacement-fake-key\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/${WORKSPACE_VALUE}\n",
            encoding="utf-8",
        )
        blocked = cfg.public()
        self.assertFalse(blocked["configured"])
        self.assertNotIn("config_version", blocked)
        self.assertNotIn(secret, json.dumps(blocked, ensure_ascii=False))

    def test_different_value_override_keeps_file_key_alias_protected(self):
        old_secret = fake_key()
        new_secret = fake_key()
        env = clean_env(
            WORKSPACE_VALUE=old_secret, SN_IMAGE_GEN_API_KEY=new_secret,
            OPENAI_API_KEY="harness-login",
        )
        path = self.write_env(
            self.root / "r19-diff-override.env",
            "SN_IMAGE_GEN_API_KEY=${WORKSPACE_VALUE}\n",
        )
        cfg = Configuration(path, environ=env)
        initial = cfg.public()
        self.assertTrue(initial["configured"])
        self.assertEqual(initial["key_source"], "SN_IMAGE_GEN_API_KEY")
        agent = cfg.agent_environment()
        self.assertFalse("WORKSPACE_VALUE" in agent)
        self.assertEqual(agent.get("OPENAI_API_KEY"), "harness-login")
        path.write_text(
            "SN_IMAGE_GEN_API_KEY=replacement-fake-key\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/${WORKSPACE_VALUE}\n",
            encoding="utf-8",
        )
        blocked = cfg.public()
        self.assertFalse(blocked["configured"])
        self.assertNotIn("config_version", blocked)
        self.assertNotIn(old_secret, json.dumps(blocked, ensure_ascii=False))

    def test_shadowed_chat_login_variable_stays_kept(self):
        env = clean_env(
            OPENAI_API_KEY="harness-login", SN_CHAT_API_KEY="process-chat",
            SN_IMAGE_GEN_API_KEY="fixture-image",
        )
        path = self.write_env(
            self.root / "r19-chat-login.env",
            "SN_CHAT_API_KEY=${OPENAI_API_KEY}\nSN_IMAGE_GEN_API_KEY=fixture-image\n",
        )
        cfg = Configuration(path, environ=env)
        self.assertTrue(cfg.public()["configured"])
        self.assertEqual(cfg.agent_environment().get("OPENAI_API_KEY"), "harness-login")
        self.assertNotIn("OPENAI_API_KEY", cfg._private_sources)

    def test_agent_environment_fails_closed_on_unconfirmed_blocked_aliases(self):
        login = "harness-login-fixture"
        secret = fake_key()
        env = clean_env(PROJECT_IMAGE_VALUE=secret, OPENAI_API_KEY=login)
        path = self.write_env(
            self.root / "r21-queue-race.env",
            "SN_IMAGE_GEN_API_KEY=fixture-image\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/safe\n",
        )
        cfg = Configuration(path, environ=env)
        self.assertTrue(cfg.public()["configured"])
        self.assertNotIn("PROJECT_IMAGE_VALUE", cfg._private_aliases)
        path.write_text(
            "SN_IMAGE_GEN_API_KEY=replacement-fake-key\n"
            "SENSENOVA_API_KEY=${PROJECT_IMAGE_VALUE}\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/${PROJECT_IMAGE_VALUE}\n",
            encoding="utf-8",
        )
        with self.assertRaises(StudioError) as caught:
            cfg.agent_environment()
        self.assertEqual(caught.exception.code, "privateConfigReference")
        self.assertNotIn(secret, str(caught.exception))
        path.write_bytes(b"SN_IMAGE_GEN_API_KEY=\xff\xfebroken\n")
        with self.assertRaises(StudioError) as caught:
            cfg.agent_environment()
        self.assertEqual(caught.exception.code, "configReadFailed")

    def test_agent_environment_keeps_confirmed_exclusions_when_blocked(self):
        login = "harness-login-fixture"
        secret = fake_key()
        env = clean_env(PROJECT_IMAGE_VALUE=secret, OPENAI_API_KEY=login)
        path = self.write_env(
            self.root / "r21-confirmed.env",
            "SN_IMAGE_GEN_API_KEY=${PROJECT_IMAGE_VALUE}\n",
        )
        cfg = Configuration(path, environ=env)
        self.assertTrue(cfg.public()["configured"])
        path.write_text(
            "SN_IMAGE_GEN_API_KEY=replacement-fake-key\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/${PROJECT_IMAGE_VALUE}\n",
            encoding="utf-8",
        )
        agent = cfg.agent_environment()
        self.assertFalse("PROJECT_IMAGE_VALUE" in agent)
        self.assertEqual(agent.get("OPENAI_API_KEY"), login)

    def test_agent_environment_reflects_child_source_created_while_idle(self):
        secret = fake_key()
        env = clean_env(PROJECT_IMAGE_VALUE=secret)
        nested = self.root / "switch-child" / "nested"
        nested.mkdir(parents=True)
        self.write_env(self.root / "switch-child" / ".env", "SN_IMAGE_GEN_API_KEY=parent-fixture\n")
        cfg = Configuration(cwd=nested, environ=env)
        self.assertTrue("PROJECT_IMAGE_VALUE" in cfg.agent_environment())
        self.write_env(nested / ".env",
                       "SN_IMAGE_GEN_API_KEY=${PROJECT_IMAGE_VALUE}\n"
                       "SN_IMAGE_GEN_BASE_URL=http://localhost:9/\n")
        agent = cfg.agent_environment()
        self.assertFalse("PROJECT_IMAGE_VALUE" in agent)

    def test_agent_environment_reflects_parent_source_after_child_removed(self):
        secret = fake_key()
        marker = fake_key()
        env = clean_env(PROJECT_IMAGE_VALUE=secret, PARENT_VALUE=marker)
        nested = self.root / "switch-back" / "nested"
        nested.mkdir(parents=True)
        self.write_env(self.root / "switch-back" / ".env", "SN_IMAGE_GEN_API_KEY=${PARENT_VALUE}\n")
        self.write_env(nested / ".env", "SN_IMAGE_GEN_API_KEY=${PROJECT_IMAGE_VALUE}\n")
        cfg = Configuration(cwd=nested, environ=env)
        agent = cfg.agent_environment()
        self.assertFalse("PROJECT_IMAGE_VALUE" in agent)
        self.assertTrue("PARENT_VALUE" in agent)
        (nested / ".env").unlink()
        agent = cfg.agent_environment()
        self.assertFalse("PARENT_VALUE" in agent)
        self.assertFalse("PROJECT_IMAGE_VALUE" in agent)

    def test_agent_environment_matches_public_after_switch(self):
        secret = fake_key()
        env = clean_env(PROJECT_IMAGE_VALUE=secret)
        nested = self.root / "switch-get" / "nested"
        nested.mkdir(parents=True)
        self.write_env(self.root / "switch-get" / ".env", "SN_IMAGE_GEN_API_KEY=parent-fixture\n")
        cfg = Configuration(cwd=nested, environ=env)
        self.write_env(nested / ".env",
                       "SN_IMAGE_GEN_API_KEY=${PROJECT_IMAGE_VALUE}\n"
                       "SN_IMAGE_GEN_BASE_URL=http://localhost:9/\n")
        self.assertTrue(cfg.public()["configured"])
        agent = cfg.agent_environment()
        self.assertFalse("PROJECT_IMAGE_VALUE" in agent)

    def test_agent_environment_fails_closed_when_only_a_public_reference_blocks(self):
        secret = fake_key()
        content = (
            "SN_IMAGE_GEN_API_KEY=fixture-image\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/${PROJECT_API_KEY}\n"
        )
        for mode in ("first-read", "after-safe-read"):
            with self.subTest(mode=mode):
                path = self.write_env(self.root / f"r23-public-ref-{mode}.env", content)
                cfg = Configuration(path, environ=clean_env(PROJECT_API_KEY=secret))
                if mode == "after-safe-read":
                    path.write_text("SN_IMAGE_GEN_API_KEY=fixture-image\n", encoding="utf-8")
                    self.assertTrue(cfg.public()["configured"])
                    path.write_text(content, encoding="utf-8")
                with self.assertRaises(StudioError) as caught:
                    cfg.agent_environment()
                self.assertEqual(caught.exception.code, "privateConfigReference")
                self.assertFalse(secret in str(caught.exception))
                self.assertFalse("PROJECT_API_KEY" in cfg._private_aliases)

    def test_agent_environment_fails_closed_when_block_cites_shadowed_private_source(self):
        secret = fake_key()
        env = clean_env(PROJECT_IMAGE_VALUE=secret, SN_CHAT_API_KEY="process-chat-fixture")
        content = (
            "SN_CHAT_API_KEY=${PROJECT_IMAGE_VALUE}\n"
            "SN_IMAGE_GEN_API_KEY=fixture-image\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/${PROJECT_IMAGE_VALUE}\n"
        )
        for mode in ("first-read", "after-public-read"):
            with self.subTest(mode=mode):
                path = self.write_env(self.root / f"r23-shadowed-{mode}.env", content)
                cfg = Configuration(path, environ=env)
                if mode == "after-public-read":
                    self.assertFalse(cfg.public()["configured"])
                with self.assertRaises(StudioError) as caught:
                    cfg.agent_environment()
                self.assertEqual(caught.exception.code, "privateConfigReference")
                self.assertFalse("PROJECT_IMAGE_VALUE" in cfg._private_aliases)

    def test_agent_environment_fails_closed_when_block_mixes_confirmed_and_new_sources(self):
        secret = fake_key()
        other = fake_key()
        env = clean_env(
            PROJECT_IMAGE_VALUE=secret, WORKSPACE_VALUE=other,
            SN_CHAT_API_KEY="process-chat-fixture",
        )
        path = self.write_env(
            self.root / "r23-mixed.env",
            "SN_IMAGE_GEN_API_KEY=${WORKSPACE_VALUE}\n",
        )
        cfg = Configuration(path, environ=env)
        self.assertTrue(cfg.public()["configured"])
        path.write_text(
            "SN_IMAGE_GEN_API_KEY=${WORKSPACE_VALUE}\n"
            "SN_CHAT_API_KEY=${PROJECT_IMAGE_VALUE}\n"
            "SN_IMAGE_GEN_BASE_URL=http://localhost/${PROJECT_IMAGE_VALUE}\n",
            encoding="utf-8",
        )
        with self.assertRaises(StudioError) as caught:
            cfg.agent_environment()
        self.assertEqual(caught.exception.code, "privateConfigReference")
        self.assertFalse("PROJECT_IMAGE_VALUE" in cfg._private_aliases)
        self.assertTrue("WORKSPACE_VALUE" in cfg._private_aliases)

    def test_config_discovery_conflict_is_localized_and_documented(self):
        i18n = (STUDIO_DIR / "assets" / "web" / "i18n.js").read_text(encoding="utf-8")
        line = next(
            part for part in i18n.splitlines()
            if part.strip().startswith("configDiscoveryConflict:")
        )
        zh, en = line.split("[", 1)[1].rsplit("]", 1)[0].split(",", 1)
        self.assertTrue(zh.strip().strip('"'))
        self.assertTrue(en.strip().strip('"'))
        for doc in (STUDIO_DIR / "SKILL.md",
                    SKILLS_DIR.parent / "docs" / "sn-image-studio.md",
                    SKILLS_DIR.parent / "docs" / "sn-image-studio_cn.md"):
            self.assertIn("configDiscoveryConflict", doc.read_text(encoding="utf-8"))

    def test_overwritten_alias_matching_a_lower_priority_credential_stays_private(self):
        for field in ("SENSENOVA_API_KEY", "SN_API_KEY"):
            for origin in ("file", "process"):
                with self.subTest(field=field, origin=origin):
                    secret = fake_key()
                    env = clean_env(PROJECT_IMAGE_VALUE=secret, OPENAI_API_KEY="independent-login")
                    if origin == "process":
                        env[field] = secret
                    final = secret if origin == "file" else "fixture-other"
                    text = ("SN_IMAGE_GEN_API_KEY=fixture-image\n"
                            f"{field}=${{PROJECT_IMAGE_VALUE}}\n{field}={final}\n")
                    public = "SN_IMAGE_GEN_BASE_URL=http://localhost/${PROJECT_IMAGE_VALUE}\n"
                    path = self.write_env(self.root / ".env", text)
                    cfg = Configuration(path, environ=env)
                    self.assertEqual(cfg.resolve()["key_source"], "SN_IMAGE_GEN_API_KEY")
                    agent = cfg.agent_environment()
                    self.assertFalse("PROJECT_IMAGE_VALUE" in agent)
                    self.assertEqual(agent.get("OPENAI_API_KEY"), "independent-login")

                    for first_read in (True, False):
                        with self.subTest(first_read=first_read):
                            current = Configuration(path, environ=env) if first_read else cfg
                            path.write_text((text if first_read else "SN_IMAGE_GEN_API_KEY=new\n") + public,
                                            encoding="utf-8")
                            before = path.read_bytes()
                            status = current.public()
                            self.assertFalse(status["configured"])
                            self.assertNotIn("config_version", status)
                            self.assertFalse(secret in json.dumps(status))
                            with self.assertRaises(StudioError) as caught:
                                current.save({"api_key": "new"})
                            self.assertEqual(caught.exception.code, "privateConfigReference")
                            self.assertTrue(path.read_bytes() == before)

    def test_overwritten_split_key_matches_field_or_selected_key_but_not_blank_override(self):
        field = "SenseNova_Api_Key" if os.name == "nt" else "SENSENOVA_API_KEY"
        secret = fake_key()
        path = self.write_env(self.root / ".env", "SN_IMAGE_GEN_API_KEY=fixture-image\n"
                              f"{field}=${{LEFT}}${{RIGHT}}\n{field}=fixture-other\n")
        for selected, shared, protected in (("fixture-image", secret, True),
                                            (secret, "", True),
                                            ("fixture-image", "", False)):
            env = clean_env(LEFT=secret[:6], RIGHT=secret[6:],
                            SN_IMAGE_GEN_API_KEY=selected, SENSENOVA_API_KEY=shared)
            cfg = Configuration(path, environ=env)
            self.assertTrue(cfg.public()["configured"])
            agent = cfg.agent_environment()
            for part in ("LEFT", "RIGHT"):
                self.assertEqual(part not in agent, protected)

    def test_overwritten_key_alias_is_ignored_but_final_binding_is_protected(self):
        login = "harness-login-fixture"
        for field in ("SN_IMAGE_GEN_API_KEY", "SENSENOVA_API_KEY", "SN_API_KEY"):
            with self.subTest(field=field, binding="overwritten"):
                path = self.write_env(
                    self.root / f"r20-overwritten-{field}.env",
                    f"{field}=${{OPENAI_API_KEY}}\n{field}=fixture-image\n",
                )
                cfg = Configuration(path, environ=clean_env(OPENAI_API_KEY=login))
                self.assertTrue(cfg.public()["configured"])
                self.assertEqual(cfg.agent_environment().get("OPENAI_API_KEY"), login)
                self.assertNotIn("OPENAI_API_KEY", cfg._private_sources)
            with self.subTest(field=field, binding="final"):
                path = self.write_env(
                    self.root / f"r20-final-{field}.env",
                    f"{field}=fixture-image\n{field}=${{OPENAI_API_KEY}}\n",
                )
                cfg = Configuration(path, environ=clean_env(OPENAI_API_KEY=login))
                self.assertTrue(cfg.public()["configured"])
                self.assertFalse("OPENAI_API_KEY" in cfg.agent_environment())
                self.assertIn("OPENAI_API_KEY", cfg._private_sources)

    def test_declared_secret_fields_and_upstream_aliases_block_public_settings(self):
        for secret_name in ("SN_CHAT_API_KEY", "SN_TEXT_API_KEY", "SN_VISION_API_KEY"):
            with self.subTest(secret=secret_name):
                secret = fake_key()
                path = self.write_env(
                    self.root / f"r14-{secret_name}.env",
                    f"{secret_name}=${{WORKSPACE_VALUE}}\n"
                    "MID=${WORKSPACE_VALUE}\n"
                    "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:19901/${MID}\n",
                )
                self._assert_private_config_blocked(
                    path, clean_env(WORKSPACE_VALUE=secret), secret,
                )

        secret = fake_key()
        path = self.write_env(
            self.root / "r14-multilevel.env",
            "SN_VISION_API_KEY=${LEVEL_A}\n"
            "LEVEL_A=${LEVEL_B}\n"
            "MID=${LEVEL_B}\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:19901/${MID}\n",
        )
        self._assert_private_config_blocked(path, clean_env(LEVEL_B=secret), secret)

        secret = fake_key()
        path = self.write_env(
            self.root / "r14-process-override.env",
            "SN_CHAT_API_KEY=${WORKSPACE_VALUE}\n"
            "MID=${WORKSPACE_VALUE}\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:19901/${MID}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
        )
        env = clean_env(
            WORKSPACE_VALUE=secret, SENSENOVA_API_KEY=fake_key(),
            SN_IMAGE_GEN_BASE_URL="http://127.0.0.1:19901/safe",
        )
        self._assert_private_config_blocked(path, env, secret)

        secret = fake_key()
        path = self.write_env(
            self.root / "r14-public-field-as-secret-source.env",
            f"SN_BASE_URL=http://127.0.0.1:19901/{secret}\n"
            "SN_IMAGE_GEN_API_KEY=${SN_BASE_URL}\n"
            "SN_IMAGE_GEN_BASE_URL=${SN_BASE_URL}/v1\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
        )
        self._assert_private_config_blocked(path, clean_env(), secret)

    def test_ordered_private_sources_and_overwritten_credentials(self):
        marker = fake_key()
        for field in ("SN_CHAT_API_KEY", "SN_TEXT_API_KEY", "SN_VISION_API_KEY",
                      "SN_API_KEY", "SENSENOVA_API_KEY", "SN_IMAGE_GEN_API_KEY"):
            with self.subTest(field=field):
                path = self.write_env(self.root / ".env", f"SN_BASE_URL={marker}\n"
                                      f"{field}=${{SN_BASE_URL}}\n"
                                      "SN_BASE_URL=http://localhost/${SN_BASE_URL}\n")
                self._assert_private_config_blocked(path, clean_env(), marker)
                self._assert_private_config_blocked(path, clean_env(SN_BASE_URL="http://localhost"), marker)
        if os.name == "nt":
            path = self.write_env(self.root / ".env", f"Sn_Base_Url={marker}\n"
                                  "Sn_Chat_Api_Key=${Sn_Base_Url}\n"
                                  "Sn_Base_Url=http://localhost/${Sn_Base_Url}\n"
                                  "SN_CHAT_API_KEY=ignored-second-spelling\n")
            self._assert_private_config_blocked(path, clean_env(), marker)
        path = self.write_env(self.root / ".env", "PROJECT_EDGE=http://localhost/v1\n"
                              "SN_CHAT_API_KEY=${PROJECT_EDGE}\nSN_CHAT_API_KEY=independent\n"
                              "SN_IMAGE_GEN_BASE_URL=${PROJECT_EDGE}\nSN_IMAGE_GEN_API_KEY=fixture\n")
        cfg = Configuration(path, environ=clean_env())
        self.assertTrue(cfg.public()["configured"])
        self.assertEqual(cfg.resolve()["base_url"], "http://localhost/v1")
        self.assertIn("config_version", cfg.save({"api_key": ""}))

    def test_agent_environment_filters_aliases_even_after_a_reload(self):
        path = self.write_env(self.root / ".env", "MID=${WORKSPACE_VALUE}\n"
                              "SN_IMAGE_GEN_API_KEY=${MID}\nSN_CHAT_API_KEY=${OTHER_VALUE}\n")
        env = clean_env(WORKSPACE_VALUE=fake_key(), OTHER_VALUE=fake_key(), OPENAI_API_KEY="login")
        cfg = Configuration(path, environ=env)
        self.assertTrue(cfg.public()["configured"])
        for replacement in (False, True):
            if replacement:
                path.write_text("SN_IMAGE_GEN_API_KEY=changed\n", encoding="utf-8")
            client = WorkspaceClient(self.root, lambda event: None, environment=cfg.agent_environment())
            self.assertFalse({"WORKSPACE_VALUE", "OTHER_VALUE"} & client.environment.keys())
            self.assertTrue(client.environment.get("OPENAI_API_KEY") == "login")

    def test_public_alias_without_credential_flow_remains_allowed(self):
        path = self.write_env(
            self.root / "r14-public-alias.env",
            "ROOT=http://127.0.0.1:9\n"
            "SN_BASE_URL=${ROOT}/v1\n"
            "SN_IMAGE_GEN_BASE_URL=${ROOT}/alt/v1\n"
            f"SN_IMAGE_GEN_API_KEY={fake_key()}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
        )
        cfg = Configuration(path, environ=clean_env())
        public = cfg.public()
        self.assertTrue(public["configured"], public)
        self.assertIn("config_version", public)
        self.assertEqual(public["base_url"], "http://127.0.0.1:9/alt/v1")
        self.assertTrue(cfg.resolve()["api_key"])

    def test_ambiguous_key_input_rejected_before_normalization(self):
        path = self.write_env(self.root / ".env", f"SENSENOVA_API_KEY={fake_key()}\n")
        before = path.read_bytes()
        cfg = Configuration(path, environ=clean_env())
        for key in ("\u0085", "\ufeff", "a\u200bb", "\x1c", "\u034f", "\ufe0f", "\u3164"):
            with self.subTest(key=key):
                loaded = Configuration(path, environ=clean_env(SN_IMAGE_GEN_API_KEY=key))
                if key.strip():
                    self.assertFalse(loaded.public()["image_ready"])
                with self.assertRaises(StudioError) as caught:
                    cfg.save({"api_key": key, "base_url": "http://127.0.0.1:8123/v1",
                              "model": "sensenova-u1.6-lite"})
                self.assertEqual(caught.exception.code, "invalidKey")
                self.assertTrue(path.read_bytes() == before)

    def test_r1a_interpolation_parity_with_base_layer_load_dotenv(self):
        child = self.root / "展开 优先级"
        child.mkdir()
        env_file = self.write_env(
            child / ".env",
            "DEMO_LOCAL_VAR=file-value\nSN_IMAGE_GEN_API_KEY=${DEMO_LOCAL_VAR}\n",
        )
        cfg = Configuration(env_file, environ=clean_env(DEMO_LOCAL_VAR="proc-value"))
        probe = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", BASE_PROBE],
            env=clean_env(DEMO_LOCAL_VAR="proc-value", SN_ENV_FILE=str(env_file)),
            capture_output=True, text=True, encoding="utf-8", check=True,
        )
        base = json.loads(probe.stdout.strip().splitlines()[-1])
        self.assertEqual(cfg.resolve()["api_key"], base["api_key"],
                         "process env wins during expansion exactly like load_dotenv(override=False)")

    def test_r4_invalid_ports_rejected_and_boundaries_parse(self):
        from configuration import is_valid_base_url

        bad = [
            "http://127.0.0.1:abc/v1",
            "http://127.0.0.1:99999/v1",
            "http://127.0.0.1:0/v1",
            "http://127.0.0.1:-1/v1",
            "http://127.0.0.1:/v1",
            "http://[::1/v1",
            "http://127.0.0.1:65536/v1",
        ]
        for url in bad:
            with self.subTest(url=url):
                self.assertFalse(is_valid_base_url(url))
        good = [
            "http://127.0.0.1/v1",
            "https://example.invalid:1/v1",
            "https://example.invalid:65535/v1/path",
            "http://[::1]:8080/v1",
            "http://[2001:db8::1]/v1",
        ]
        for url in good:
            with self.subTest(url=url):
                self.assertTrue(is_valid_base_url(url))

    def test_r4_control_chars_rejected_before_raw_url_parsing(self):
        from configuration import is_valid_base_url

        bad_urls = [
            "http://127.0.0.1:12\t3/v1",
            "http://127.0.0.1:12\n3/v1",
            "http://127.0.0.1:12\r3/v1",
            "http://127.0.0.1:12\x003/v1",
            " \thttp://127.0.0.1:123/v1 ",
        ]
        for url in bad_urls:
            with self.subTest(url=repr(url)):
                self.assertFalse(is_valid_base_url(url))
        self.assertTrue(is_valid_base_url("http://127.0.0.1:123/v1"))
        self.assertTrue(is_valid_base_url(" https://example.invalid:65535/v1 "))

        child = self.root / "控制字符 手工文件"
        child.mkdir()
        for index, raw in enumerate(
            ('"http://127.0.0.1:12\t3/v1"', '"http://127.0.0.1:12\n3/v1"',
             '"http://127.0.0.1:12\r3/v1"', '"http://127.0.0.1:12\x003/v1"'),
        ):
            target = self.write_env(
                child / f".env-{index}",
                f"SN_IMAGE_GEN_API_KEY=fake-control-key\nSN_IMAGE_GEN_BASE_URL={raw}\n",
            )
            # Write exact bytes so Windows newline translation cannot alter
            # the embedded control character being tested.
            target.write_bytes(
                (f"SN_IMAGE_GEN_API_KEY=fake-control-key\nSN_IMAGE_GEN_BASE_URL={raw}\n").encode("utf-8")
            )
            before = target.read_bytes()
            cfg = Configuration(target, environ=clean_env())
            if "\x00" not in raw:
                self.assertEqual(cfg.resolve()["base_url"], raw.strip('"'),
                                 "raw control characters must survive parsing to validation")
            self.assertFalse(cfg.public()["image_ready"])
            with self.assertRaises(StudioError) as ctx:
                cfg.save({"api_key": "", "model": "sensenova-u1.6-lite"})
            self.assertEqual(ctx.exception.code, "invalidBaseURL")
            self.assertEqual(target.read_bytes(), before)
            with self.assertRaises(StudioError) as direct:
                cfg.save({"api_key": "", "base_url": "http://127.0.0.1:12\t3/v1",
                          "model": "sensenova-u1.6-lite"})
            self.assertEqual(direct.exception.code, "invalidBaseURL")
            self.assertEqual(target.read_bytes(), before)

        ok_child = self.root / "控制字符 正常端口"
        ok_child.mkdir()
        ok_target = self.write_env(
            ok_child / ".env",
            "SN_IMAGE_GEN_API_KEY=fake-ok-key\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:123/v1\n",
        )
        ok_cfg = Configuration(ok_target, environ=clean_env())
        self.assertTrue(ok_cfg.public()["image_ready"])

    def test_r4_bad_port_marks_not_ready_and_save_refuses(self):
        child = self.root / "端口 预检"
        child.mkdir()
        target = self.write_env(
            child / ".env",
            "SN_IMAGE_GEN_API_KEY=fake-port-key\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:abc/v1\n",
        )
        before = target.read_bytes()
        cfg = Configuration(target, environ=clean_env())
        self.assertFalse(cfg.public()["image_ready"])
        with self.assertRaises(StudioError) as ctx:
            cfg.save({"api_key": "", "base_url": "http://127.0.0.1:abc/v1", "model": "sensenova-u1.6-lite"})
        self.assertEqual(ctx.exception.code, "invalidBaseURL")
        self.assertEqual(target.read_bytes(), before)


class RoundThreeConfigRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio cfg 三轮-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def test_r3_two_instances_same_old_version_at_most_one_save_succeeds(self):
        from unittest.mock import patch

        import configuration as configuration_module

        child = self.root / "并发 同版本"
        child.mkdir()
        target = child / ".env"
        target.write_text(
            "SN_IMAGE_GEN_API_KEY=old-fake-key\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:8/v1\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
            encoding="utf-8",
        )
        first = Configuration(target, environ=clean_env())
        second = Configuration(target, environ=clean_env())
        real_lock = configuration_module._locked_target
        barrier = threading.Barrier(2)

        class SynchronizedLock:
            def __init__(self, path):
                self._inner = real_lock(path)

            def __enter__(self):
                barrier.wait(timeout=10)
                return self._inner.__enter__()

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

        outcomes = []
        outcome_lock = threading.Lock()
        keys = ["new-key-one", "new-key-two"]

        def worker(cfg, key):
            try:
                cfg.save({"api_key": key, "base_url": "http://127.0.0.1:8/v1",
                          "model": "sensenova-u1.6-lite"})
                outcome = ("ok", key)
            except StudioError as exc:
                outcome = (exc.code, key)
            with outcome_lock:
                outcomes.append(outcome)

        with patch.object(configuration_module, "_locked_target", side_effect=SynchronizedLock):
            threads = [threading.Thread(target=worker, args=(cfg, key))
                       for cfg, key in zip((first, second), keys, strict=True)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
                self.assertFalse(thread.is_alive(), "save worker did not finish")
        self.assertEqual(sum(1 for code, _ in outcomes if code == "ok"), 1, outcomes)
        self.assertEqual([code for code, _ in outcomes if code != "ok"], ["saveTargetConflict"], outcomes)
        winner = next(key for code, key in outcomes if code == "ok")
        loser = next(key for code, key in outcomes if code != "ok")
        text = target.read_text(encoding="utf-8")
        self.assertIn(winner, text)
        self.assertNotIn(loser, text)
        self.assertEqual(Configuration(target, environ=clean_env()).resolve()["api_key"], winner)

    def test_r3_hardlinked_target_refused_without_touching_files(self):
        child = self.root / "硬链接 目标"
        child.mkdir()
        target = child / ".env"
        content = "SN_IMAGE_GEN_API_KEY=hard-fake\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n"
        target.write_text(content, encoding="utf-8")
        sibling = child / "alias.txt"
        try:
            os.link(target, sibling)
        except OSError as exc:
            self.skipTest(f"hardlinks unavailable: {exc}")
        cfg = Configuration(environ=clean_env(), cwd=child)
        with self.assertRaises(StudioError) as ctx:
            cfg.save({"api_key": fake_key(), "base_url": "http://127.0.0.1:8/v1",
                      "model": "sensenova-u1.6-lite"})
        self.assertEqual(ctx.exception.code, "saveTargetConflict")
        self.assertEqual(target.read_text(encoding="utf-8"), content)
        self.assertEqual(sibling.read_text(encoding="utf-8"), content)
        self.assertEqual(target.stat().st_nlink, 2)

    def test_r3_same_content_replacement_after_snapshot_is_conflict(self):
        from unittest.mock import patch

        import configuration as configuration_module

        child = self.root / "同内容 换文件"
        child.mkdir()
        target = child / ".env"
        content = "SN_IMAGE_GEN_API_KEY=same-fake\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n"
        target.write_bytes(content.encode("utf-8"))
        cfg = Configuration(environ=clean_env(), cwd=child)
        replacement = child / "replacement.tmp"
        replacement.write_bytes(target.read_bytes())
        old_identity = os.stat(target).st_ino
        real_check = configuration_module._path_has_reparse_component
        injected = {"count": 0}

        def swap_same_content(path):
            if injected["count"] == 0:
                injected["count"] += 1
                os.replace(replacement, target)
            return real_check(path)

        with patch.object(configuration_module, "_path_has_reparse_component", side_effect=swap_same_content):
            with self.assertRaises(StudioError) as ctx:
                cfg.save({"api_key": fake_key(), "base_url": "http://127.0.0.1:8/v1",
                          "model": "sensenova-u1.6-lite"})
        self.assertEqual(injected["count"], 1)
        self.assertEqual(ctx.exception.code, "saveTargetConflict")
        self.assertEqual(target.read_bytes(), content.encode("utf-8"))
        self.assertNotEqual(os.stat(target).st_ino, old_identity)
        self.assertFalse(replacement.exists())

    def test_r1b_direct_save_version_binding_and_missing_version(self):
        child = self.root / "直接 版本"
        child.mkdir()
        target = child / ".env"
        target.write_text(
            "SN_IMAGE_GEN_API_KEY=version-fake\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
            encoding="utf-8",
        )
        cfg = Configuration(target, environ=clean_env())
        before = target.read_bytes()
        body = {"api_key": fake_key(), "base_url": "http://127.0.0.1:9/v1",
                "model": "sensenova-u1.6-lite"}
        with self.assertRaises(StudioError) as ctx:
            cfg.save(body, require_version=True)
        self.assertEqual(ctx.exception.code, "configVersionConflict")
        self.assertEqual(target.read_bytes(), before)
        version = cfg.public()["config_version"]
        other = Configuration(target, environ=clean_env())
        saved = other.save({**body, "config_version": version}, require_version=True)
        self.assertTrue(saved["configured"], "a same-process Configuration instance shares version state")
        changed = target.read_bytes()
        with self.assertRaises(StudioError) as stale:
            cfg.save({**body, "api_key": "", "config_version": version}, require_version=True)
        self.assertEqual(stale.exception.code, "configVersionConflict")
        self.assertEqual(target.read_bytes(), changed)

    def test_r6_single_dot_lock_is_empty_and_credential_free(self):
        child = self.root / "锁 命名"
        child.mkdir()
        key = fake_key()
        target = child / ".env"
        target.write_text(
            f"SN_IMAGE_GEN_API_KEY={key}\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
            encoding="utf-8",
        )
        cfg = Configuration(target, environ=clean_env())
        with self.assertRaises(StudioError) as ctx:
            cfg.save({"api_key": "", "base_url": "http://127.0.0.1:8/v1", "model": "sensenova-u1.6-lite"})
        self.assertEqual(ctx.exception.code, "endpointKeyConfirm")
        names = {path.name: path for path in child.iterdir()}
        self.assertIn(".env.save.lock", names)
        self.assertIn("..env.save.lock", names,
                      "legacy lock path is also held so old/new Studio builds serialize")
        for lock_name in (".env.save.lock", "..env.save.lock"):
            self.assertEqual(names[lock_name].read_bytes(), b"")
            self.assertNotIn(key.encode(), names[lock_name].read_bytes())
        self.assertEqual([name for name in names if ".tmp" in name], [])


class RoundThreePostfixRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio cfg 复验-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def base_resolve(self, env_file, *texts, proc=None):
        target = env_file
        if texts:
            target.write_text(texts[0], encoding="utf-8")
        env = clean_env(SN_ENV_FILE=str(target), **(proc or {}))
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", BASE_PROBE],
            env=env, capture_output=True, text=True, encoding="utf-8", check=True,
        )
        return json.loads(result.stdout.strip().splitlines()[-1])

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive environment semantics")
    def test_r1_windows_case_variants_resolve_and_save_match_base(self):
        child = self.root / "Windows 大小写"
        child.mkdir()
        target = child / ".env"
        target.write_text(
            "sn_image_gen_api_key=lower-fake-key\n"
            "SN_IMAGE_GEN_API_KEY=upper-fake-key\n"
            "sn_image_gen_base_url=http://127.0.0.1:19/v1\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:20/v1\n",
            encoding="utf-8",
        )
        base = self.base_resolve(target)
        cfg = Configuration(target, environ=clean_env())
        self.assertEqual(cfg.resolve()["api_key"], base["api_key"])
        self.assertEqual(cfg.resolve()["base_url"], base["base_url"])
        self.assertEqual(cfg.resolve()["api_key"], "lower-fake-key")
        self.assertEqual(cfg.resolve()["base_url"], "http://127.0.0.1:19/v1")

        new_key, new_url = fake_key(), "http://127.0.0.1:21/v1"
        cfg.save({"api_key": new_key, "base_url": new_url, "model": "sensenova-u1.6-lite"})
        text = target.read_text(encoding="utf-8")
        self.assertEqual(text.lower().count("sn_image_gen_api_key="), 1, text)
        self.assertEqual(text.lower().count("sn_image_gen_base_url="), 1, text)
        self.assertNotIn("lower-fake-key", text)
        self.assertNotIn("upper-fake-key", text)
        fresh = Configuration(target, environ=clean_env())
        self.assertEqual(fresh.resolve()["api_key"], new_key)
        self.assertEqual(fresh.resolve()["base_url"], new_url)
        base_after = self.base_resolve(target)
        self.assertEqual(base_after["api_key"], new_key)
        self.assertEqual(base_after["base_url"], new_url)

    def test_r3_auto_discovery_parent_source_with_child_target_is_rehandled(self):
        from unittest.mock import patch

        import configuration as configuration_module

        parent = self.root / "父级 项目"
        child = parent / "子 项目"
        child.mkdir(parents=True)
        parent_env = parent / ".env"
        parent_env.write_text(
            "SN_IMAGE_GEN_API_KEY=parent-fake-key\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
            encoding="utf-8",
        )
        cfg = Configuration(environ=clean_env(), cwd=child)
        real_discover = configuration_module.discover_env_file
        created = {"done": False}

        def racing_discover(cwd):
            result = real_discover(cwd)
            if not created["done"]:
                created["done"] = True
                (child / ".env").write_text(
                    "SN_IMAGE_GEN_API_KEY=external-fake-key\n"
                    "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
                    encoding="utf-8",
                )
            return result

        with patch.object(configuration_module, "discover_env_file", side_effect=racing_discover):
            public = cfg.public()
        self.assertEqual(Path(public["env_file"]), (child / ".env").resolve(),
                         "a child created during discovery must be re-discovered, not bound as parent")
        self.assertTrue(public["configured"])
        parent_before = parent_env.read_bytes()
        child_before = (child / ".env").read_bytes()
        with self.assertRaises(StudioError) as ctx:
            cfg.save({
                "api_key": "",
                "base_url": "http://127.0.0.1:8/v1",
                "model": "sensenova-u1.6-lite",
                "config_version": public["config_version"],
            }, require_version=True)
        self.assertEqual(ctx.exception.code, "endpointKeyConfirm")
        self.assertEqual(parent_env.read_bytes(), parent_before)
        self.assertEqual((child / ".env").read_bytes(), child_before)

        child2 = self.root / "持久 冲突" / "子"
        child2.mkdir(parents=True)
        parent2 = child2.parent / ".env"
        parent2.write_text(
            "SN_IMAGE_GEN_API_KEY=persistent-parent\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
            encoding="utf-8",
        )
        cfg2 = Configuration(environ=clean_env(), cwd=child2)
        (child2 / ".env").write_text(
            "SN_IMAGE_GEN_API_KEY=persistent-child\nSN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
            encoding="utf-8",
        )
        before2 = (parent2.read_bytes(), (child2 / ".env").read_bytes())
        with patch.object(
            configuration_module, "discover_env_file", side_effect=lambda cwd: (parent2.resolve(), True),
        ):
            blocked = cfg2.public()
        self.assertFalse(blocked["configured"])
        self.assertNotIn("config_version", blocked)
        with self.assertRaises(StudioError) as blocked_save:
            cfg2.save({"api_key": fake_key(), "base_url": "http://127.0.0.1:8/v1",
                       "model": "sensenova-u1.6-lite"})
        self.assertEqual(blocked_save.exception.code, "saveTargetConflict")
        self.assertEqual((parent2.read_bytes(), (child2 / ".env").read_bytes()), before2)

    def test_r3_blank_key_never_changes_credential_value_or_source(self):
        parent = self.root / "凭据 父级"
        child = parent / "子"
        child.mkdir(parents=True)
        parent_env = parent / ".env"
        parent_env.write_text(
            "SN_IMAGE_GEN_API_KEY=image-specific-fake\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
            encoding="utf-8",
        )
        shared = {"SENSENOVA_API_KEY": "shared-process-fake"}
        cfg = Configuration(environ=clean_env(**shared), cwd=child)
        public = cfg.public()
        self.assertEqual(public["key_source"], "SN_IMAGE_GEN_API_KEY")
        before_parent = parent_env.read_bytes()
        with self.assertRaises(StudioError) as ctx:
            cfg.save({
                "api_key": "",
                "base_url": "http://127.0.0.1:8/v1",
                "model": "sensenova-u1.6-lite",
                "config_version": public["config_version"],
            }, require_version=True)
        self.assertEqual(ctx.exception.code, "childKeyRequired")
        self.assertFalse((child / ".env").exists())
        self.assertEqual(parent_env.read_bytes(), before_parent)

        new_key = fake_key()
        fresh_public = cfg.public()
        saved = cfg.save({
            "api_key": new_key,
            "base_url": "http://127.0.0.1:8/v1",
            "model": "sensenova-u1.6-lite",
            "config_version": fresh_public["config_version"],
        }, require_version=True)
        self.assertTrue(saved["configured"])
        text = (child / ".env").read_text(encoding="utf-8")
        self.assertIn(new_key, text)
        self.assertNotIn("shared-process-fake", text)
        resolved = Configuration(environ=clean_env(**shared), cwd=child).resolve()
        self.assertEqual(resolved["api_key"], new_key)
        self.assertEqual(resolved["base_url"], "http://127.0.0.1:8/v1")

        parent2 = self.root / "同值 换来源"
        child2 = parent2 / "子"
        child2.mkdir(parents=True)
        (parent2 / ".env").write_text(
            "SN_IMAGE_GEN_API_KEY=same-value-fake\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
            encoding="utf-8",
        )
        cfg2 = Configuration(environ=clean_env(SENSENOVA_API_KEY="same-value-fake"), cwd=child2)
        with self.assertRaises(StudioError) as source_change:
            cfg2.save({"api_key": "", "base_url": "http://127.0.0.1:9/v1", "model": "sensenova-u1.6-lite"})
        self.assertEqual(source_change.exception.code, "childKeyRequired")
        self.assertFalse((child2 / ".env").exists())

    def test_r1b_version_registry_binds_process_view_and_stores_digest_only(self):
        import configuration as configuration_module

        parent = self.root / "版本 父级"
        child = parent / "子"
        child.mkdir(parents=True)
        parent_env = parent / ".env"
        parent_env.write_text(
            "SN_IMAGE_GEN_API_KEY=version-parent-fake\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
            encoding="utf-8",
        )
        cfg_none = Configuration(environ=clean_env(), cwd=child)
        cfg_shared = Configuration(environ=clean_env(SENSENOVA_API_KEY="shared-fake"), cwd=child)
        public_none = cfg_none.public()
        public_shared = cfg_shared.public()
        self.assertEqual(public_none["base_url"], public_shared["base_url"])
        self.assertEqual(public_none["base_url"], "http://127.0.0.1:9/v1")
        self.assertNotEqual(public_none["config_version"], public_shared["config_version"],
                            "different save-relevant process views must not share a version token")
        before_parent = parent_env.read_bytes()
        body = {"api_key": "", "base_url": "http://127.0.0.1:8/v1",
                "model": "sensenova-u1.6-lite", "config_version": public_none["config_version"]}
        with self.assertRaises(StudioError) as mismatch:
            cfg_shared.save(body, require_version=True)
        self.assertEqual(mismatch.exception.code, "configVersionConflict")
        with self.assertRaises(StudioError) as blank:
            cfg_none.save(body, require_version=True)
        self.assertEqual(blank.exception.code, "childKeyRequired")
        self.assertEqual(parent_env.read_bytes(), before_parent)
        self.assertFalse((child / ".env").exists())
        for entry in configuration_module._CONFIG_VERSIONS.values():
            self.assertEqual(set(entry), {"digest", "expires"})
            self.assertEqual(len(entry["digest"]), 64)
            self.assertNotIn("version-parent-fake", json.dumps(entry))

    def test_r3_read_failure_never_issues_version_or_overwrites(self):
        from unittest.mock import patch

        child = self.root / "读取 失败"
        child.mkdir()
        target = child / ".env"
        original = (
            "SN_IMAGE_GEN_API_KEY=read-fail-fake\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n"
            "CUSTOM_UNRELATED=keep-me\n"
        )
        target.write_text(original, encoding="utf-8")
        real_read = Path.read_bytes
        state = {"calls": 0}

        def flaky_read(path_self, *args, **kwargs):
            if path_self == target and state["calls"] < 4:
                state["calls"] += 1
                raise PermissionError("simulated read failure")
            return real_read(path_self, *args, **kwargs)

        cfg = Configuration(target, environ=clean_env())
        with patch.object(Path, "read_bytes", flaky_read):
            public = cfg.public()
            self.assertFalse(public["configured"])
            self.assertNotIn("config_version", public)
            self.assertTrue(any("无法读取" in item for item in public["missing"]))
            with self.assertRaises(StudioError) as ctx:
                cfg.save({
                    "api_key": fake_key(),
                    "base_url": "http://127.0.0.1:8/v1",
                    "model": "sensenova-u1.6-lite",
                    "config_version": public.get("config_version"),
                }, require_version=True)
            self.assertEqual(ctx.exception.code, "configReadFailed")
            self.assertGreaterEqual(state["calls"], 2)
        self.assertEqual(target.read_text(encoding="utf-8"), original)
        self.assertIn("CUSTOM_UNRELATED=keep-me", target.read_text(encoding="utf-8"))

    def test_r3_parent_change_during_create_fsync_is_rejected(self):
        from unittest.mock import patch

        import configuration as configuration_module

        parent = self.root / "fsync 父级"
        child = parent / "子"
        child.mkdir(parents=True)
        parent_env = parent / ".env"
        parent_env.write_text(
            "SN_IMAGE_GEN_API_KEY=fsync-parent-fake\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n",
            encoding="utf-8",
        )
        cfg = Configuration(environ=clean_env(), cwd=child)
        real_fsync = os.fsync
        changed = {"done": False}
        changed_text = (
            "SN_IMAGE_GEN_API_KEY=fsync-parent-fake\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n"
            "EXTERNAL_CHANGE=kept\n"
        )

        def racing_fsync(fd):
            real_fsync(fd)
            if not changed["done"]:
                changed["done"] = True
                parent_env.write_text(changed_text, encoding="utf-8")

        with patch.object(configuration_module.os, "fsync", side_effect=racing_fsync):
            with self.assertRaises(StudioError) as ctx:
                cfg.save({
                    "api_key": fake_key(),
                    "base_url": "http://127.0.0.1:9/v1",
                    "model": "sensenova-u1.6-lite",
                })
        self.assertTrue(changed["done"])
        self.assertEqual(ctx.exception.code, "saveTargetConflict")
        self.assertFalse((child / ".env").exists())
        self.assertEqual(parent_env.read_text(encoding="utf-8"), changed_text)
        self.assertEqual([p.name for p in child.iterdir() if ".tmp" in p.name], [])


class RoundFourConfigRewriteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio cfg 四轮-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def test_r4_unverifiable_binding_span_rejects_and_keeps_original(self):
        from unittest.mock import patch

        import configuration as configuration_module

        child = self.root / "不可靠 范围"
        child.mkdir()
        target = child / ".env"
        original = (
            "SN_IMAGE_GEN_API_KEY=keep-fake-key\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n")
        target.write_bytes(original.encode("utf-8"))
        before = target.read_bytes()
        cfg = Configuration(target, environ=clean_env())
        with patch.object(
            configuration_module, "_locate_env_binding_value",
            side_effect=configuration_module._EnvRewriteError("unexpected layout"),
        ):
            with self.assertRaises(StudioError) as ctx:
                cfg.save({"api_key": fake_key(), "base_url": "http://127.0.0.1:8/v1",
                          "model": "sensenova-u1.6-lite"})
        self.assertEqual(ctx.exception.code, "configParseUnverified")
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual([p.name for p in child.iterdir() if ".tmp" in p.name], [])

    def test_r4_explicit_key_requires_verified_top_level_dedicated_field(self):
        from unittest.mock import patch

        import configuration as configuration_module

        child = self.root / "专用 字段"
        child.mkdir()
        target = child / ".env"
        target.write_bytes(
            "SENSENOVA_API_KEY=shared-fake-key\n"
            "SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1\n".encode())
        before = target.read_bytes()
        cfg = Configuration(target, environ=clean_env())
        with patch.object(
            configuration_module, "_env_assigned_names",
            return_value=["SENSENOVA_API_KEY"],
        ):
            with self.assertRaises(StudioError) as ctx:
                cfg.save({"api_key": "shared-fake-key", "base_url": "http://127.0.0.1:9/v1",
                          "model": "sensenova-u1.6-lite"})
        self.assertEqual(ctx.exception.code, "configParseUnverified")
        self.assertEqual(target.read_bytes(), before)

    def test_r4_multiline_target_assignment_and_comment_replaced_as_one_span(self):
        child = self.root / "多行 目标"
        child.mkdir()
        target = child / ".env"
        other_block = "OTHER_SETTING='first\nSN_IMAGE_GEN_BASE_URL=example\nlast'"
        original = (
            "SN_IMAGE_GEN_API_KEY=old-fake-key\n"
            "SN_IMAGE_GEN_BASE_URL='multi\nline' # target comment\n"
            f"{other_block}\n"
        )
        target.write_bytes(original.encode("utf-8"))
        cfg = Configuration(target, environ=clean_env())
        new_key = fake_key()
        cfg.save({"api_key": new_key, "base_url": "http://127.0.0.1:8/v1",
                  "model": "sensenova-u1.6-lite"})
        text = target.read_text(encoding="utf-8")
        self.assertEqual(text.count(other_block), 1, text)
        self.assertNotIn("'multi\nline'", text)
        before_other = text.split("OTHER_SETTING=", 1)[0]
        lines = [line for line in before_other.splitlines() if line.lower().startswith("sn_image_gen_base_url=")]
        self.assertEqual(len(lines), 1, text)
        self.assertIn("# target comment", lines[0])
        resolved = Configuration(target, environ=clean_env()).resolve()
        self.assertEqual(resolved["base_url"], "http://127.0.0.1:8/v1")
        self.assertEqual(resolved["api_key"], new_key)

    def test_r4_non_utf8_direct_read_and_save_use_config_read_failed(self):
        child = self.root / "非 UTF8 直接"
        child.mkdir()
        target = child / ".env"
        bad = b"SN_IMAGE_GEN_API_KEY=leak-fake\nBROKEN=\xff\xfe\n"
        target.write_bytes(bad)
        before = target.read_bytes()
        cfg = Configuration(target, environ=clean_env())
        blocked = cfg.public()
        self.assertFalse(blocked["configured"])
        self.assertNotIn("config_version", blocked)
        self.assertTrue(any("UTF-8" in item for item in blocked["missing"]))
        with self.assertRaises(StudioError) as read_ctx:
            cfg.resolve()
        self.assertEqual(read_ctx.exception.code, "configReadFailed")
        with self.assertRaises(StudioError) as save_ctx:
            cfg.save({"api_key": fake_key(), "base_url": "http://127.0.0.1:8/v1",
                      "model": "sensenova-u1.6-lite"})
        self.assertEqual(save_ctx.exception.code, "configReadFailed")
        self.assertEqual(target.read_bytes(), before)

    def test_r6_duplicate_collapse_validation_is_bounded(self):
        from unittest.mock import patch

        import configuration as configuration_module

        child = self.root / "重复 折叠性能"
        child.mkdir()
        target = child / ".env"
        key = fake_key()
        lines = [
            "SN_IMAGE_GEN_API_KEY=" + key,
            *["SN_IMAGE_GEN_BASE_URL=http://127.0.0.1:9/v1"] * 250,
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite",
        ]
        target.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
        cfg = Configuration(target, environ=clean_env())
        real = configuration_module._validate_rewrite_semantics
        calls = {"n": 0}

        def counting(*args, **kwargs):
            calls["n"] += 1
            return real(*args, **kwargs)

        with patch.object(configuration_module, "_validate_rewrite_semantics", side_effect=counting):
            cfg.save({"api_key": "", "base_url": "http://127.0.0.1:9/v1",
                      "model": "sensenova-u1.6-lite"})
        self.assertLessEqual(calls["n"], 4, "duplicate folding must not revalidate once per candidate")
        resolved = Configuration(target, environ=clean_env()).resolve()
        self.assertEqual(resolved["api_key"], key)
        self.assertEqual(resolved["base_url"], "http://127.0.0.1:9/v1")
