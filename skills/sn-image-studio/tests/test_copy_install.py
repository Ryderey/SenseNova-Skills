"""Seven-skill temporary copy-install layout verification (run with SN_RUN_COPY_INSTALL_TEST=1).

Builds a clean temporary skills directory containing only the seven skills plus an
unrelated host skill, creates sn-image-base/.venv via uv (without optional ACP),
and verifies Doctor, Studio and Layers from an unrelated working directory.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STUDIO_DIR = TESTS_DIR.parent
SKILLS_DIR = STUDIO_DIR.parent

sys.path.insert(0, str(TESTS_DIR))

from support_fixtures import (  # noqa: E402
    MockImageServer,
    clean_env,
    fake_key,
    http_json,
    spawn_owned_process,
    terminate_process_tree,
)

SEVEN = (
    "sn-image-base", "sn-image-doctor", "sn-infographic", "sn-image-imitate",
    "sn-image-resume", "sn-image-studio", "sn-image-to-layers",
)


@unittest.skipIf(os.environ.get("SN_RUN_COPY_INSTALL_TEST") != "1", "Set SN_RUN_COPY_INSTALL_TEST=1 to run copy-install layout checks")
@unittest.skipIf(shutil.which("uv") is None, "uv is required to build the copy-install shared venv")
class CopyInstallLayoutTests(unittest.TestCase):
    def test_copy_install_layout_end_to_end(self):
        temp = tempfile.TemporaryDirectory(prefix="独立 复制安装-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        unrelated_cwd = root / "unrelated workdir"
        unrelated_cwd.mkdir()
        skills_root = root / "skills"
        skills_root.mkdir()
        for name in SEVEN:
            shutil.copytree(
                SKILLS_DIR / name, skills_root / name,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".ruff_cache"),
            )
        unrelated = skills_root / "sn-unrelated-skill"
        unrelated.mkdir()
        (unrelated / "SKILL.md").write_text("# unrelated skill\n", encoding="utf-8")

        venv_dir = skills_root / "sn-image-base" / ".venv"
        rel_py = "Scripts/python.exe" if os.name == "nt" else "bin/python"
        venv_py = venv_dir / rel_py
        uv = shutil.which("uv")
        base_req = skills_root / "sn-image-base" / "requirements.txt"
        for cmd in (
            [uv, "venv", "--python", "3.12", str(venv_dir)],
            [uv, "pip", "install", "--python", str(venv_py), "-r", str(base_req)],
            [uv, "pip", "check", "--python", str(venv_py)],
        ):
            r = subprocess.run(cmd, cwd=unrelated_cwd, env=clean_env(), capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=300, check=False)
            self.assertEqual(r.returncode, 0, f"{cmd} failed: {r.stdout}\n{r.stderr}")

        self.assertTrue((skills_root / "sn-image-to-layers" / ".gitattributes").is_file())
        self.assertTrue((skills_root / "sn-image-studio" / ".env.example").is_file())
        self.assertTrue((skills_root / "sn-image-to-layers" / "scripts" / "runtime" / "src" / "pptx-template.pptx").is_file())

        # Sibling base and shared interpreter resolution inside the copied Studio.
        probe_code = (
            "import sys, pathlib, json;"
            f"sys.path.insert(0, {str(skills_root / 'sn-image-studio' / 'scripts')!r});"
            "import runtime_env;"
            "print(json.dumps({'base': str(runtime_env.find_base_skill_dir()), 'py': str(runtime_env.shared_python())}))"
        )
        probe = subprocess.run([str(venv_py), "-B", "-X", "utf8", "-c", probe_code], cwd=unrelated_cwd, env=clean_env(), capture_output=True, text=True, encoding="utf-8", check=True)
        resolved = json.loads(probe.stdout.strip().splitlines()[-1])
        self.assertEqual(Path(resolved["base"]), (skills_root / "sn-image-base").resolve())
        self.assertEqual(Path(resolved["py"]), Path(venv_py).absolute())

        key = fake_key()
        mock = MockImageServer(expected_key=key)
        self.addCleanup(mock.close)
        dotenv = root / "config 配置.env"
        dotenv.write_text(
            f"# copy install fixture\nSENSENOVA_API_KEY={key}\nSN_IMAGE_GEN_BASE_URL={mock.base_url}\nSN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
            encoding="utf-8",
        )
        doctor_py = skills_root / "sn-image-doctor" / "scripts" / "check_environment.py"
        fresh_layers_cache = root / "empty layers cache"

        def run_py(args, extra_env=None, timeout=180):
            env = clean_env(SENSENOVA_API_KEY=key, SN_IMAGE_GEN_BASE_URL=mock.base_url, **(extra_env or {}))
            return subprocess.run(
                [str(venv_py), "-B", "-X", "utf8", *[str(a) for a in args]],
                cwd=unrelated_cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False,
            )

        # Default Doctor passes without ACP and with missing Layers cache (non-blocking optional runtimes).
        base_doc = run_py([doctor_py, "--no-update-check", "--verbose"], {"LAYER_SKILL_CACHE": fresh_layers_cache})
        self.assertEqual(base_doc.returncode, 0, base_doc.stdout + base_doc.stderr)
        self.assertIn(str(Path(venv_py).absolute()), base_doc.stdout)
        for name in SEVEN:
            self.assertIn(f"[OK] {name}", base_doc.stdout)
        self.assertNotIn(key, base_doc.stdout + base_doc.stderr)

        # Explicit opt-in requirements fail with on-demand guidance when optional pieces are missing.
        need_acp = run_py([doctor_py, "--no-update-check", "--require-acp"], {"LAYER_SKILL_CACHE": fresh_layers_cache})
        self.assertEqual(need_acp.returncode, 1)
        self.assertIn("requirements-acp.txt", need_acp.stdout)
        need_layers = run_py([doctor_py, "--no-update-check", "--require-layers"], {"LAYER_SKILL_CACHE": fresh_layers_cache})
        self.assertEqual(need_layers.returncode, 1)
        self.assertIn("Layers", need_layers.stdout)

        # Missing new skill and mixed VERSION detection (restored in finally).
        layers_dir = skills_root / "sn-image-to-layers"
        moved_dir = root / "sn-image-to-layers-moved-outside"
        shutil.move(str(layers_dir), str(moved_dir))
        try:
            missing_res = run_py([doctor_py, "--no-update-check"])
            self.assertEqual(missing_res.returncode, 1)
            self.assertIn("Missing skill: sn-image-to-layers", missing_res.stdout)
        finally:
            shutil.move(str(moved_dir), str(layers_dir))
        version_file = skills_root / "sn-image-studio" / "VERSION"
        original_version = version_file.read_bytes()
        version_file.write_text("9.9.9\n", encoding="utf-8")
        try:
            mixed = run_py([doctor_py, "--no-update-check"])
            self.assertEqual(mixed.returncode, 1)
            self.assertIn("mixed VERSION files", mixed.stdout)
        finally:
            version_file.write_bytes(original_version)

        # Catalog and Studio doctor via copied scripts from unrelated cwd.
        catalog_py = skills_root / "sn-image-studio" / "scripts" / "catalog.py"
        cat = run_py([catalog_py, "validate"])
        self.assertEqual(cat.returncode, 0, cat.stdout + cat.stderr)
        self.assertEqual(json.loads(cat.stdout)["cases"], 61)
        studio_py = skills_root / "sn-image-studio" / "scripts" / "studio.py"
        sdoc = run_py([studio_py, "doctor", "--env-file", dotenv])
        self.assertEqual(sdoc.returncode, 0, sdoc.stdout + sdoc.stderr)
        self.assertTrue(json.loads(sdoc.stdout)["image_ready"])

        # Launch copied Studio server (no ACP SDK in this venv) and verify direct generate + rewrite disabled.
        port = 0
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        data_dir = root / "studio 数据目录"
        log_path = root / "studio-server.log"
        log_file = open(log_path, "wb")
        server_env = clean_env(SN_ENV_FILE=str(dotenv))
        proc = spawn_owned_process(
            [str(venv_py), "-B", "-X", "utf8", str(studio_py), "serve", "--port", str(port),
             "--data-dir", str(data_dir), "--env-file", str(dotenv), "--language", "zh-CN"],
            cwd=unrelated_cwd, env=server_env, stdout=log_file, stderr=log_file,
        )
        base_url = f"http://127.0.0.1:{port}"
        try:
            deadline = time.monotonic() + 25
            health = None
            while time.monotonic() < deadline:
                status, health = http_json(base_url + "/api/health", timeout=1)
                if status == 200:
                    break
                time.sleep(0.2)
            self.assertIsNotNone(health)
            self.assertTrue(health["configuration"]["configured"], health["configuration"])
            self.assertFalse(health["agent"]["sdk_available"])
            self.assertFalse(health["agent"]["available"])
            self.assertEqual(health["max_input_images"], 5)

            catalog_json = skills_root / "sn-image-studio" / "assets" / "web" / "catalog-prompts.json"
            templates = json.loads(catalog_json.read_text(encoding="utf-8"))["templates"]
            gen_id, gen_item = next((k, v) for k, v in templates.items() if v.get("mode") == "generate" and v.get("requiredInputs", 0) == 0 and not v.get("archived"))

            mock.reset("ok")
            body = {
                "request_id": "copy-gen-1", "session_id": "copy-session", "sample_id": gen_id,
                "operation": "generate_image", "base_revision": 1, "current_prompt": "copy install prompt",
                "parameters": {"aspect_ratio": "1:1", "image_size": "2k"}, "input_images": [],
            }
            status, created = http_json(base_url + "/api/generations", "POST", body)
            self.assertEqual(status, 202, created)
            task = None
            for _ in range(120):
                _, task = http_json(base_url + f"/api/tasks/{body['request_id']}")
                if task["status"] in {"succeeded", "failed", "cancelled"}:
                    break
                time.sleep(0.3)
            self.assertEqual(task["status"], "succeeded", task)
            self.assertEqual(len(mock.matching("generations")), 1)
            self.assertEqual(mock.matching("generations")[0]["prompt"], "copy install prompt")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            raw_png = opener.open(base_url + task["response"]["image_url"], timeout=10).read()
            self.assertEqual(raw_png[:4], b"\x89PNG")

            rw_body = {
                "request_id": "copy-rw-1", "session_id": "copy-session", "sample_id": gen_id,
                "operation": "rewrite_prompt", "base_revision": 1, "current_prompt": gen_item["originalPrompt"],
                "user_request": "change theme", "input_images": [],
            }
            status, rw = http_json(base_url + "/api/rewrites", "POST", rw_body)
            self.assertEqual(status, 400, rw)
            self.assertEqual(rw.get("error_code"), "configureAgent")
            self.assertEqual(len(mock.requests), 1, "rewrite attempt without ACP must not call model API")
        finally:
            terminate_process_tree(proc)
            log_file.close()
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        self.assertNotIn(key, log_text)

        # Layers commands via copied scripts and the copy's shared interpreter:
        host_py = layers_dir / "scripts" / "host.py"
        plan_out = subprocess.run([str(venv_py), '-B', '-X', 'utf8', str(host_py), 'plan-prompt'], cwd=unrelated_cwd, env=clean_env(), capture_output=True, timeout=30, check=False)
        self.assertEqual(plan_out.returncode, 0)
        self.assertIn(b"layer-plan-v15", plan_out.stdout)

        layers_cache = root / "复制 分层 cache"
        env_setup = clean_env(LAYER_SKILL_CACHE=str(layers_cache), PYTHONUTF8="1")
        setup = subprocess.run([str(venv_py), '-B', '-X', 'utf8', str(host_py), 'setup'], cwd=unrelated_cwd, env=env_setup, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=1200, check=False)
        self.assertEqual(setup.returncode, 0, setup.stderr + setup.stdout)
        # Second setup with broken network / offline flags reuses cache cleanly.
        offline = subprocess.run([str(venv_py), '-B', '-X', 'utf8', str(host_py), 'setup'], cwd=unrelated_cwd, env=dict(env_setup, UV_OFFLINE='1', npm_config_offline='true', HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1', NO_PROXY=''), capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=180, check=False)
        self.assertEqual(offline.returncode, 0, offline.stderr + offline.stdout)
        doc_layers = run_py([doctor_py, "--no-update-check", "--require-layers"], {"LAYER_SKILL_CACHE": layers_cache})
        self.assertEqual(doc_layers.returncode, 0, doc_layers.stdout + doc_layers.stderr)

        # Minimal 1-layer background_script pipeline runs offline via copied host.py.
        from PIL import Image

        src_path = root / "分层 原图.png"
        Image.new("RGB", (64, 64), (51, 102, 153)).save(src_path)
        plan_path = root / "分层 plan.json"
        plan_path.write_text(json.dumps({
            "schema_version": "layer-plan-v15", "coordinate_system": "original_pixels_xyxy",
            "boxes": [{
                "id": "b001", "kind": "background", "label": "纯色底", "z_index": 0, "bbox": [0, 0, 64, 64],
                "recognition": {"includes": ["蓝色底"]},
                "reconstruction": {"method": "background_script", "evidence": "纯色背景", "parameters": {"type": "solid", "color": "#336699"}},
            }],
        }, ensure_ascii=False), encoding="utf-8")
        run_dir = root / "分层 run 目录"
        for cmd_args, expected_rc in (
            (["prepare", "--input", src_path, "--plan", plan_path, "--run", run_dir], 0),
            (["render-local", "--run", run_dir], 0),
            (["finish", "--run", run_dir], 0),
        ):
            r = subprocess.run([str(venv_py), '-B', '-X', 'utf8', str(host_py), *[str(a) for a in cmd_args]], cwd=unrelated_cwd, env=clean_env(LAYER_SKILL_CACHE=str(layers_cache)), capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=300, check=False)
            self.assertEqual(r.returncode, expected_rc, f"{cmd_args[0]}: {r.stdout}\n{r.stderr}")
        result_json = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result_json["status"], "rendered")
        self.assertTrue(Path(result_json["products"]["pptx"]).is_file())
        with Image.open(result_json["products"]["preview"]) as preview:
            px = preview.convert("RGBA").getpixel((32, 32))
            self.assertTrue(abs(px[0] - 51) <= 5 and abs(px[1] - 102) <= 5 and abs(px[2] - 153) <= 5, px)
