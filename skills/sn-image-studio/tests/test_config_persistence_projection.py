"""Persistence projection across inherited and long-lived process env.

Only local loopback mock endpoints and random fake keys are used. Each test
launches a real Studio process, stops it, changes the retained environment,
restarts Studio and submits a real Runner task through /api/generations.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
STUDIO_DIR = TESTS_DIR.parent
sys.path.insert(0, str(STUDIO_DIR / "scripts"))
sys.path.insert(0, str(TESTS_DIR))

from configuration import Configuration
from support_fixtures import (
    MockImageServer,
    StudioServerProcess,
    clean_env,
    fake_key,
    http_json,
)

MODEL = "sensenova-u1.6-lite"
CATALOG_PROMPTS = json.loads(
    (STUDIO_DIR / "assets" / "web" / "catalog-prompts.json").read_text(encoding="utf-8")
)


def generate_case_id():
    for case_id, item in CATALOG_PROMPTS["templates"].items():
        if item.get("mode") == "generate" and not item.get("archived") and not item.get("requiredInputs", 0):
            return case_id
    raise AssertionError("no zero-input generate case in catalog")


def write_env(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class LiveStudio(StudioServerProcess):
    """Reuse the shared owned-subprocess lifecycle fixture."""

    def __init__(self, root: Path, cwd: Path, env: dict, env_file: Path | None = None, proc_os=None):
        data_dir = root / f"studio-data-{uuid.uuid4().hex[:8]}"
        super().__init__(data_dir, env_file, env, cwd=cwd, proc_os=proc_os)


def config_state(server: LiveStudio, environ=None):
    status, state = http_json(server.url + "api/config", timeout=15)
    if status != 200:
        raise AssertionError(f"GET config failed: {status} {state}")
    return state


def post_config(server: LiveStudio, body: dict, version: str):
    payload = dict(body)
    payload["config_version"] = version
    return http_json(server.url + "api/config", "POST", payload, timeout=30)


def cli_configure(dotenv: Path | None, body: dict, env: dict, *, cwd: Path | None = None):
    cli = STUDIO_DIR / "scripts" / "studio.py"
    cmd = [sys.executable, "-B", "-X", "utf8", str(cli), "configure"]
    if dotenv is not None:
        cmd.extend(["--env-file", str(dotenv)])
    result = subprocess.run(
        cmd,
        input=json.dumps(body, ensure_ascii=False), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120, check=False, cwd=None if cwd is None else str(cwd),
    )
    lines = result.stdout.strip().splitlines()
    try:
        payload = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        payload = {"raw_stdout": result.stdout, "raw_stderr": result.stderr}
    return result.returncode, payload


def run_generation(server: LiveStudio, label: str):
    case_id = generate_case_id()
    body = {
        "request_id": f"r7-{label}-{uuid.uuid4().hex[:8]}",
        "session_id": f"r7-session-{label}",
        "sample_id": case_id,
        "operation": "generate_image",
        "base_revision": 1,
        "current_prompt": f"本地模拟 {label}",
        "parameters": {"aspect_ratio": "1:1", "image_size": "2k"},
        "input_images": [],
    }
    status, created = http_json(server.url + "api/generations", "POST", body, timeout=30)
    if status != 202:
        raise AssertionError(f"generation submission failed: {status} {created}")
    deadline = time.monotonic() + 120
    task = None
    while time.monotonic() < deadline:
        _, task = http_json(server.url + f"api/tasks/{body['request_id']}", timeout=15)
        if task.get("status") in {"succeeded", "failed", "cancelled"}:
            break
        time.sleep(0.25)
    if not task or task.get("status") != "succeeded":
        raise AssertionError(f"generation did not succeed: {task}")


def endpoint_requests(mock_a: MockImageServer, mock_b: MockImageServer):
    a_posts = [r for r in mock_a.requests if r["endpoint"] == "generations"]
    b_posts = [r for r in mock_b.requests if r["endpoint"] == "generations"]
    return {
        "a": len(a_posts),
        "b": len(b_posts),
        "a_auth_ok": [r["auth_matches_expected"] for r in a_posts],
        "b_auth_ok": [r["auth_matches_expected"] for r in b_posts],
        "a_has_bearer": [r["has_bearer"] for r in a_posts],
        "b_has_bearer": [r["has_bearer"] for r in b_posts],
    }


class RoundSevenParentInheritanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio 父级-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.key_a, self.key_b, self.key_new = fake_key(), fake_key(), fake_key()
        self.mock_a = MockImageServer(expected_key=self.key_a)
        self.mock_b = MockImageServer(expected_key=self.key_a)
        self.addCleanup(self.mock_a.close)
        self.addCleanup(self.mock_b.close)
        self.mock_a.delay = self.mock_b.delay = 0.0

    def make_parent(self, *, shared=False, name="父 项目"):
        parent = self.root / name
        child = parent / "子 项目"
        child.mkdir(parents=True)
        if shared:
            key_line = f"SENSENOVA_API_KEY={self.key_a}"
        else:
            key_line = f"SN_IMAGE_GEN_API_KEY={self.key_a}"
        parent_env = write_env(
            parent / ".env",
            "# parent comment must never be copied\n"
            f"{key_line}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock_a.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
            "PARENT_ONLY_KEEP=keep\n",
        )
        return child, parent_env

    def test_parent_refilled_dedicated_key_unauthorized_stays_on_a_after_restart(self):
        child, parent_env = self.make_parent(shared=False, name="未授权 专用")
        parent_before = parent_env.read_bytes()
        env = clean_env(SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url)
        with LiveStudio(self.root, child, env) as server:
            state = config_state(server)
            self.assertEqual(Path(state["env_file"]), parent_env.resolve())
            self.assertEqual(Path(state["save_target"]), (child / ".env").resolve())
            self.assertEqual(state["base_url"], self.mock_b.base_url)
            status, payload = post_config(server, {
                "api_key": self.key_a, "base_url": self.mock_b.base_url, "model": MODEL,
            }, state["config_version"])
        child_created = (child / ".env").exists()
        parent_unchanged = parent_env.read_bytes() == parent_before
        self.mock_a.reset("ok")
        self.mock_b.reset("ok")
        self.mock_a.expected_key = self.mock_b.expected_key = self.key_a
        with LiveStudio(self.root, child, clean_env()) as restarted:
            state2 = config_state(restarted)
            run_generation(restarted, "parent-unauthorized")
        counts = endpoint_requests(self.mock_a, self.mock_b)
        self.assertEqual(
            (status, payload.get("error_code"), child_created, parent_unchanged),
            (400, "endpointKeyConfirm", False, True),
            "refilling an inherited key at a new endpoint requires authorization and must not create a child file",
        )
        self.assertEqual((counts["a"], counts["b"]), (1, 0), f"restart destination: {counts}")
        self.assertEqual(counts["a_auth_ok"], [True], f"restart credential match: {counts}")
        self.assertEqual(counts["a_has_bearer"], [True], f"restart bearer: {counts}")
        self.assertEqual(counts["b_auth_ok"], [], counts)
        self.assertEqual(state2["base_url"], self.mock_a.base_url)

    def test_parent_authorized_refilled_key_creates_minimal_child_and_restarts_on_b(self):
        child, parent_env = self.make_parent(shared=False, name="授权 专用")
        parent_before = parent_env.read_bytes()
        env = clean_env(SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url)
        with LiveStudio(self.root, child, env) as server:
            state = config_state(server)
            body = {"api_key": self.key_a, "base_url": self.mock_b.base_url, "model": MODEL}
            status, challenge = post_config(server, body, state["config_version"])
            self.assertEqual((status, challenge.get("error_code")), (400, "endpointKeyConfirm"), challenge)
            token = (challenge.get("error_params") or {}).get("confirmation_token")
            self.assertTrue(token)
            self.assertFalse((child / ".env").exists())
            status, invalid = post_config(
                server, {**body, "endpoint_confirmation_token": "forged-token"}, state["config_version"],
            )
            self.assertEqual((status, invalid.get("error_code")), (400, "endpointKeyConfirm"), invalid)
            self.assertTrue((invalid.get("error_params") or {}).get("confirmation_invalid"), invalid)
            fresh = (invalid.get("error_params") or {}).get("confirmation_token")
            self.assertTrue(fresh)
            self.assertFalse((child / ".env").exists())
            status, saved = post_config(
                server, {**body, "endpoint_confirmation_token": fresh}, state["config_version"],
            )
            self.assertEqual(status, 200, saved)
            self.assertTrue(saved["configured"], saved)
        child_text = (child / ".env").read_text(encoding="utf-8")
        self.assertEqual(parent_env.read_bytes(), parent_before, "parent configuration must stay untouched")
        self.assertNotIn("PARENT_ONLY_KEEP", child_text)
        self.assertNotIn("parent comment", child_text)
        self.assertIn(self.key_a, child_text)
        resolved = Configuration(child / ".env", environ=clean_env()).resolve()
        self.assertEqual((resolved["base_url"], resolved["api_key"]), (self.mock_b.base_url, self.key_a))
        self.mock_a.reset("ok")
        self.mock_b.reset("ok")
        self.mock_a.expected_key = self.mock_b.expected_key = self.key_a
        with LiveStudio(self.root, child, clean_env()) as restarted:
            state2 = config_state(restarted)
            self.assertEqual(Path(state2["env_file"]), (child / ".env").resolve())
            run_generation(restarted, "parent-authorized")
        counts = endpoint_requests(self.mock_a, self.mock_b)
        self.assertEqual((counts["a"], counts["b"]), (0, 1), counts)
        self.assertEqual(counts["b_auth_ok"], [True], counts)
        self.assertEqual(counts["b_has_bearer"], [True], counts)
        self.assertEqual(counts["a_auth_ok"], [], counts)

    def test_parent_blank_with_process_key_requires_confirm_and_new_key_is_allowed(self):
        child, parent_env = self.make_parent(shared=True, name="空白与全新")
        parent_before = parent_env.read_bytes()
        old_env = clean_env(
            SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url,
            SENSENOVA_API_KEY=self.key_b,
        )
        with LiveStudio(self.root, child, old_env) as server:
            state = config_state(server)
            self.assertEqual(state["base_url"], self.mock_b.base_url)
            status, blank = post_config(server, {
                "api_key": "", "base_url": self.mock_b.base_url, "model": MODEL,
            }, state["config_version"])
            self.assertEqual((status, blank.get("error_code")), (400, "endpointKeyConfirm"), blank)
            self.assertFalse((child / ".env").exists())
            self.assertEqual(parent_env.read_bytes(), parent_before)
            status, conflicted = post_config(server, {
                "api_key": self.key_new, "base_url": self.mock_b.base_url, "model": MODEL,
            }, state["config_version"])
            self.assertEqual(
                (status, conflicted.get("error_code")), (400, "configCredentialConflict"),
                "old positive sample with a dedicated Base URL override is now a risk regression",
            )
            self.assertFalse((child / ".env").exists())
            self.assertEqual(parent_env.read_bytes(), parent_before)
        # Safe condition: keep the long-lived shared process key, without a
        # Base URL override that could later become empty and fall back.
        safe_env = clean_env(SENSENOVA_API_KEY=self.key_b)
        with LiveStudio(self.root, child, safe_env) as server:
            state = config_state(server)
            self.assertEqual(state["base_url"], self.mock_a.base_url)
            status, saved = post_config(server, {
                "api_key": self.key_new, "base_url": self.mock_b.base_url, "model": MODEL,
            }, state["config_version"])
            self.assertEqual(status, 200, saved)
        child_text = (child / ".env").read_text(encoding="utf-8")
        self.assertEqual(parent_env.read_bytes(), parent_before)
        self.assertNotIn("PARENT_ONLY_KEEP", child_text)
        self.assertNotIn(self.key_b, child_text, "temporary process credential must not be copied")
        self.assertIn(self.key_new, child_text)
        self.mock_a.reset("ok")
        self.mock_b.reset("ok")
        self.mock_a.expected_key = self.key_a
        self.mock_b.expected_key = self.key_new
        with LiveStudio(self.root, child, clean_env()) as restarted:
            run_generation(restarted, "parent-new-key")
        counts = endpoint_requests(self.mock_a, self.mock_b)
        self.assertEqual((counts["a"], counts["b"]), (0, 1), counts)
        self.assertEqual(counts["b_auth_ok"], [True], counts)
        self.assertEqual(counts["b_has_bearer"], [True], counts)


    def test_parent_shared_key_with_process_shared_override_refilled_old_key_requires_confirm(self):
        child, parent_env = self.make_parent(shared=True, name="共享 双重覆盖")
        parent_before = parent_env.read_bytes()
        body = {"api_key": self.key_a, "base_url": self.mock_b.base_url, "model": MODEL}
        old_env = clean_env(
            SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url,
            SENSENOVA_API_KEY=self.key_b,
        )
        with LiveStudio(self.root, child, old_env) as server:
            state = config_state(server)
            self.assertEqual(state["base_url"], self.mock_b.base_url)
            status, challenge = post_config(server, body, state["config_version"])
            self.assertEqual(
                (status, challenge.get("error_code")), (400, "configCredentialConflict"),
                "old sample with dedicated Base URL override is a risk regression",
            )
            self.assertFalse((child / ".env").exists())
            self.assertEqual(parent_env.read_bytes(), parent_before)
        # Safe condition: shared process key remains, without a Base URL
        # override whose future empty state would fall back to default.
        safe_env = clean_env(SENSENOVA_API_KEY=self.key_b)
        with LiveStudio(self.root, child, safe_env) as server:
            state = config_state(server)
            status, challenge = post_config(server, body, state["config_version"])
            self.assertEqual((status, challenge.get("error_code")), (400, "endpointKeyConfirm"), challenge)
            self.assertFalse((child / ".env").exists())
            self.assertEqual(parent_env.read_bytes(), parent_before)
            token = (challenge.get("error_params") or {}).get("confirmation_token")
            self.assertTrue(token)
            status, saved = post_config(
                server, {**body, "endpoint_confirmation_token": token}, state["config_version"],
            )
            self.assertEqual(status, 200, saved)
        child_text = (child / ".env").read_text(encoding="utf-8")
        self.assertEqual(parent_env.read_bytes(), parent_before)
        self.assertNotIn("PARENT_ONLY_KEEP", child_text)
        self.assertNotIn(self.key_b, child_text)
        resolved = Configuration(child / ".env", environ=clean_env()).resolve()
        self.assertEqual((resolved["base_url"], resolved["api_key"]), (self.mock_b.base_url, self.key_a))
        self.mock_a.reset("ok")
        self.mock_b.reset("ok")
        self.mock_a.expected_key = self.mock_b.expected_key = self.key_a
        with LiveStudio(self.root, child, clean_env()) as restarted:
            run_generation(restarted, "parent-shared-confirmed")
        counts = endpoint_requests(self.mock_a, self.mock_b)
        self.assertEqual((counts["a"], counts["b"]), (0, 1), counts)
        self.assertEqual(counts["b_auth_ok"], [True], counts)
        self.assertEqual(counts["b_has_bearer"], [True], counts)


class RoundSevenLongLivedEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio 长期变量-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.key_a, self.key_b, self.key_new = fake_key(), fake_key(), fake_key()
        self.mock_a = MockImageServer(expected_key=self.key_a)
        self.mock_b = MockImageServer(expected_key=self.key_a)
        self.addCleanup(self.mock_a.close)
        self.addCleanup(self.mock_b.close)
        self.mock_a.delay = self.mock_b.delay = 0.0

    def new_case_dir(self, name):
        return Path(tempfile.mkdtemp(prefix=name + "-", dir=self.root))

    def reset_mocks(self, expected_a=None, expected_b=None):
        self.mock_a.reset("ok")
        self.mock_b.reset("ok")
        self.mock_a.expected_key = expected_a or self.key_a
        self.mock_b.expected_key = expected_b or self.key_a

    def test_project_variable_and_multilevel_alias_blank_save_rejected_and_stays_on_a(self):
        templates = [
            (
                "direct",
                "SN_IMAGE_GEN_API_KEY=${R7_PROJECT_IMAGE_KEY}\n",
                {"R7_PROJECT_IMAGE_KEY": self.key_a},
            ),
            (
                "multilevel",
                "R7_KEY_ALIAS=${R7_ROOT_KEY}\nSN_IMAGE_GEN_API_KEY=${R7_KEY_ALIAS}\n",
                {"R7_ROOT_KEY": self.key_a},
            ),
        ]
        for label, key_lines, long_term in templates:
            with self.subTest(alias=label):
                case = self.new_case_dir(label)
                dotenv = write_env(
                    case / ".env",
                    key_lines
                    + f"SN_IMAGE_GEN_BASE_URL={self.mock_a.base_url}\n"
                    + f"SN_IMAGE_GEN_MODEL={MODEL}\n",
                )
                before = dotenv.read_bytes()
                env = clean_env(
                    **long_term,
                    SN_IMAGE_GEN_API_KEY=self.key_b,
                    SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url,
                )
                with LiveStudio(self.root, case, env, env_file=dotenv) as server:
                    state = config_state(server)
                    self.assertEqual(state["base_url"], self.mock_b.base_url)
                    body = {"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL}
                    status, payload = post_config(server, body, state["config_version"])
                    code, cli_payload = cli_configure(dotenv, body, env)
                unchanged = dotenv.read_bytes() == before
                self.reset_mocks(self.key_a, self.key_a)
                with LiveStudio(self.root, case, clean_env(**long_term), env_file=dotenv) as restarted:
                    state2 = config_state(restarted)
                    run_generation(restarted, f"alias-{label}")
                counts = endpoint_requests(self.mock_a, self.mock_b)
                self.assertEqual(
                    (status, payload.get("error_code"), code, cli_payload.get("error_code"), unchanged),
                    (400, "configCredentialConflict", 1, "configCredentialConflict", True),
                    "temporary overrides must not persist a new endpoint for a long-lived reference credential",
                )
                self.assertEqual((counts["a"], counts["b"]), (1, 0), f"{label}: {counts}")
                self.assertEqual(counts["a_auth_ok"], [True], f"{label}: {counts}")
                self.assertEqual(counts["a_has_bearer"], [True], f"{label}: {counts}")
                self.assertEqual(state2["base_url"], self.mock_a.base_url)

    def test_long_term_shared_key_blank_save_rejected_and_stays_on_a(self):
        case = self.new_case_dir("shared")
        dotenv = write_env(
            case / ".env",
            f"SN_IMAGE_GEN_BASE_URL={self.mock_a.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
            "OTHER_SETTING=keep\n",
        )
        before = dotenv.read_bytes()
        env = clean_env(
            SENSENOVA_API_KEY=self.key_a,
            SN_IMAGE_GEN_API_KEY=self.key_b,
            SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url,
        )
        with LiveStudio(self.root, case, env, env_file=dotenv) as server:
            state = config_state(server)
            self.assertEqual(state["base_url"], self.mock_b.base_url)
            body = {"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL}
            status, payload = post_config(server, body, state["config_version"])
            code, cli_payload = cli_configure(dotenv, body, env)
        unchanged = dotenv.read_bytes() == before
        self.reset_mocks(self.key_a, self.key_a)
        with LiveStudio(
            self.root, case, clean_env(SENSENOVA_API_KEY=self.key_a), env_file=dotenv,
        ) as restarted:
            state2 = config_state(restarted)
            self.assertEqual(state2["key_source"], "SENSENOVA_API_KEY")
            run_generation(restarted, "long-term-shared")
        counts = endpoint_requests(self.mock_a, self.mock_b)
        self.assertEqual(
            (status, payload.get("error_code"), code, cli_payload.get("error_code"), unchanged),
            (400, "configCredentialConflict", 1, "configCredentialConflict", True),
        )
        self.assertEqual((counts["a"], counts["b"]), (1, 0), counts)
        self.assertEqual(counts["a_auth_ok"], [True], counts)
        self.assertEqual(counts["a_has_bearer"], [True], counts)
        self.assertEqual(state2["base_url"], self.mock_a.base_url)
        self.assertIn("OTHER_SETTING=keep", dotenv.read_text(encoding="utf-8"))

    def test_long_term_shared_key_authorized_endpoint_switch(self):
        case = self.new_case_dir("shared-authorized")
        dotenv = write_env(
            case / ".env",
            f"SN_IMAGE_GEN_BASE_URL={self.mock_a.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n",
        )
        env = clean_env(SENSENOVA_API_KEY=self.key_a, SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url)
        with LiveStudio(self.root, case, env, env_file=dotenv) as server:
            state = config_state(server)
            body = {"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL}
            status, challenge = post_config(server, body, state["config_version"])
            self.assertEqual((status, challenge.get("error_code")), (400, "endpointKeyConfirm"), challenge)
            token = (challenge.get("error_params") or {}).get("confirmation_token")
            self.assertTrue(token)
            status, saved = post_config(
                server, {**body, "endpoint_confirmation_token": token}, state["config_version"],
            )
            self.assertEqual(status, 200, saved)
        self.assertIn(self.mock_b.base_url, dotenv.read_text(encoding="utf-8"))
        self.reset_mocks(self.key_a, self.key_a)
        with LiveStudio(
            self.root, case, clean_env(SENSENOVA_API_KEY=self.key_a), env_file=dotenv,
        ) as restarted:
            run_generation(restarted, "shared-authorized")
        counts = endpoint_requests(self.mock_a, self.mock_b)
        self.assertEqual((counts["a"], counts["b"]), (0, 1), counts)
        self.assertEqual(counts["b_auth_ok"], [True], counts)
        self.assertEqual(counts["b_has_bearer"], [True], counts)

    def test_long_term_project_reference_authorized_endpoint_switch(self):
        case = self.new_case_dir("project-authorized")
        dotenv = write_env(
            case / ".env",
            "SN_IMAGE_GEN_API_KEY=${R7_PROJECT_IMAGE_KEY}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock_a.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n",
        )
        long_term = {"R7_PROJECT_IMAGE_KEY": self.key_a}
        env = clean_env(**long_term, SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url)
        with LiveStudio(self.root, case, env, env_file=dotenv) as server:
            state = config_state(server)
            body = {"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL}
            status, challenge = post_config(server, body, state["config_version"])
            self.assertEqual((status, challenge.get("error_code")), (400, "endpointKeyConfirm"), challenge)
            token = (challenge.get("error_params") or {}).get("confirmation_token")
            self.assertTrue(token)
            status, saved = post_config(
                server, {**body, "endpoint_confirmation_token": token}, state["config_version"],
            )
            self.assertEqual(status, 200, saved)
        text = dotenv.read_text(encoding="utf-8")
        self.assertIn("SN_IMAGE_GEN_API_KEY=${R7_PROJECT_IMAGE_KEY}", text)
        self.assertIn(self.mock_b.base_url, text)
        self.reset_mocks(self.key_a, self.key_a)
        with LiveStudio(
            self.root, case, clean_env(**long_term), env_file=dotenv,
        ) as restarted:
            run_generation(restarted, "project-authorized")
        counts = endpoint_requests(self.mock_a, self.mock_b)
        self.assertEqual((counts["a"], counts["b"]), (0, 1), counts)
        self.assertEqual(counts["b_auth_ok"], [True], counts)
        self.assertEqual(counts["b_has_bearer"], [True], counts)

    def test_new_key_with_long_term_shared_key_switches_endpoint_without_confirmation(self):
        case = self.new_case_dir("new-key")
        dotenv = write_env(
            case / ".env",
            f"SN_IMAGE_GEN_BASE_URL={self.mock_a.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n",
        )
        # Safe condition: long-lived shared process key only, with no Base URL
        # override that could later disappear or become empty.
        env = clean_env(SENSENOVA_API_KEY=self.key_a)
        with LiveStudio(self.root, case, env, env_file=dotenv) as server:
            state = config_state(server)
            status, saved = post_config(server, {
                "api_key": self.key_new, "base_url": self.mock_b.base_url, "model": MODEL,
            }, state["config_version"])
            self.assertEqual(status, 200, saved)
        self.reset_mocks(self.key_a, self.key_new)
        with LiveStudio(
            self.root, case, clean_env(SENSENOVA_API_KEY=self.key_a), env_file=dotenv,
        ) as restarted:
            run_generation(restarted, "new-key-long-term")
        counts = endpoint_requests(self.mock_a, self.mock_b)
        self.assertEqual((counts["a"], counts["b"]), (0, 1), counts)
        self.assertEqual(counts["b_auth_ok"], [True], counts)
        self.assertEqual(counts["b_has_bearer"], [True], counts)

        # Preserve the former positive sample as a risk regression: a
        # temporary Base URL override can later become empty/removed.
        risk_case = self.new_case_dir("new-key-risk")
        risk_dotenv = write_env(
            risk_case / ".env",
            f"SN_IMAGE_GEN_BASE_URL={self.mock_a.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n",
        )
        risk_before = risk_dotenv.read_bytes()
        risk_env = clean_env(
            SENSENOVA_API_KEY=self.key_a,
            SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url,
        )
        with LiveStudio(self.root, risk_case, risk_env, env_file=risk_dotenv) as server:
            state = config_state(server)
            status, payload = post_config(server, {
                "api_key": self.key_new, "base_url": self.mock_b.base_url, "model": MODEL,
            }, state["config_version"])
        self.assertEqual((status, payload.get("error_code")), (400, "configCredentialConflict"), payload)
        self.assertEqual(risk_dotenv.read_bytes(), risk_before)

    def test_partial_override_removal_after_rejected_save_keeps_a_destination(self):
        case = self.new_case_dir("partial-remove")
        dotenv = write_env(
            case / ".env",
            f"SN_IMAGE_GEN_BASE_URL={self.mock_a.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n",
        )
        before = dotenv.read_bytes()
        full_env = clean_env(
            SENSENOVA_API_KEY=self.key_a,
            SN_IMAGE_GEN_API_KEY=self.key_b,
            SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url,
        )
        with LiveStudio(self.root, case, full_env, env_file=dotenv) as server:
            state = config_state(server)
            body = {"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL}
            status, payload = post_config(server, body, state["config_version"])
        self.assertEqual((status, payload.get("error_code")), (400, "configCredentialConflict"), payload)
        self.assertEqual(dotenv.read_bytes(), before)

        self.reset_mocks(self.key_b, self.key_b)
        with LiveStudio(
            self.root, case,
            clean_env(SENSENOVA_API_KEY=self.key_a, SN_IMAGE_GEN_API_KEY=self.key_b),
            env_file=dotenv,
        ) as partial:
            partial_state = config_state(partial)
            run_generation(partial, "partial-removal")
        partial_counts = endpoint_requests(self.mock_a, self.mock_b)
        self.assertEqual(partial_state["base_url"], self.mock_a.base_url)
        self.assertEqual((partial_counts["a"], partial_counts["b"]), (1, 0), partial_counts)
        self.assertEqual(partial_counts["a_auth_ok"], [True], partial_counts)
        self.assertEqual(partial_counts["a_has_bearer"], [True], partial_counts)

        self.reset_mocks(self.key_a, self.key_a)
        with LiveStudio(
            self.root, case, clean_env(SENSENOVA_API_KEY=self.key_a), env_file=dotenv,
        ) as restarted:
            run_generation(restarted, "complete-removal")
        complete_counts = endpoint_requests(self.mock_a, self.mock_b)
        self.assertEqual((complete_counts["a"], complete_counts["b"]), (1, 0), complete_counts)
        self.assertEqual(complete_counts["a_auth_ok"], [True], complete_counts)
        self.assertEqual(complete_counts["a_has_bearer"], [True], complete_counts)

    def test_empty_dedicated_override_with_long_term_shared_requires_confirm(self):
        case = self.new_case_dir("empty-override")
        dotenv = write_env(
            case / ".env",
            f"SN_IMAGE_GEN_BASE_URL={self.mock_a.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n",
        )
        env = clean_env(
            SENSENOVA_API_KEY=self.key_a,
            SN_IMAGE_GEN_API_KEY="",
            SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url,
        )
        with LiveStudio(self.root, case, env, env_file=dotenv) as server:
            state = config_state(server)
            self.assertEqual(state["key_source"], "SENSENOVA_API_KEY")
            body = {"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL}
            status, challenge = post_config(server, body, state["config_version"])
            self.assertEqual((status, challenge.get("error_code")), (400, "endpointKeyConfirm"), challenge)
            token = (challenge.get("error_params") or {}).get("confirmation_token")
            self.assertTrue(token)
            status, saved = post_config(
                server, {**body, "endpoint_confirmation_token": token}, state["config_version"],
            )
            self.assertEqual(status, 200, saved)
        self.assertIn(self.mock_b.base_url, dotenv.read_text(encoding="utf-8"))
        self.reset_mocks(self.key_a, self.key_a)
        with LiveStudio(
            self.root, case, clean_env(SENSENOVA_API_KEY=self.key_a), env_file=dotenv,
        ) as restarted:
            restarted_state = config_state(restarted)
            self.assertEqual(restarted_state["key_source"], "SENSENOVA_API_KEY")
            run_generation(restarted, "empty-override-authorized")
        counts = endpoint_requests(self.mock_a, self.mock_b)
        self.assertEqual((counts["a"], counts["b"]), (0, 1), counts)
        self.assertEqual(counts["b_auth_ok"], [True], counts)
        self.assertEqual(counts["b_has_bearer"], [True], counts)


class RoundEightCredentialSwitchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio 切换-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.key_a, self.key_b, self.key_c = fake_key(), fake_key(), fake_key()
        self.mock_a = MockImageServer(expected_key=self.key_a)
        self.mock_b = MockImageServer(expected_key=self.key_b)
        self.addCleanup(self.mock_a.close)
        self.addCleanup(self.mock_b.close)
        self.mock_a.delay = self.mock_b.delay = 0.0

    def make_child(self, name, *, parent_line):
        parent = self.root / name
        child = parent / "child"
        child.mkdir(parents=True)
        parent_env = write_env(
            parent / ".env",
            "# r8 parent must not be copied\n"
            f"{parent_line}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock_a.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
            "R8_PARENT_ONLY=keep\n",
        )
        return child, parent_env

    def reset_mocks(self, expected_a, expected_b):
        self.mock_a.reset("ok")
        self.mock_b.reset("ok")
        self.mock_a.expected_key = expected_a
        self.mock_b.expected_key = expected_b

    def test_parent_dedicated_with_shared_projection_switch_rejected_instead_of_confirming_b(self):
        child, parent_env = self.make_child(
            "p1-longterm-shared", parent_line=f"SN_IMAGE_GEN_API_KEY={self.key_a}",
        )
        parent_before = parent_env.read_bytes()
        full_env = clean_env(
            SENSENOVA_API_KEY=self.key_c,
            SN_IMAGE_GEN_API_KEY=self.key_b,
            SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url,
        )
        with LiveStudio(self.root, child, full_env) as server:
            state = config_state(server)
            self.assertEqual(state["base_url"], self.mock_b.base_url)
            body = {"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL}
            first_status, first_payload = post_config(server, body, state["config_version"])
            confirm_status = None
            if first_status == 400 and first_payload.get("error_code") == "endpointKeyConfirm":
                token = (first_payload.get("error_params") or {}).get("confirmation_token")
                confirm_status, _confirmed = post_config(
                    server, {**body, "endpoint_confirmation_token": token}, state["config_version"],
                )
        child_exists = (child / ".env").exists()
        parent_unchanged = parent_env.read_bytes() == parent_before
        self.reset_mocks(self.key_a, self.key_c)
        with LiveStudio(
            self.root, child, clean_env(SENSENOVA_API_KEY=self.key_c),
        ) as restarted:
            restart_state = config_state(restarted)
            run_generation(restarted, "r8-parent-shared-projection")
        counts = endpoint_requests(self.mock_a, self.mock_b)
        observed = (
            first_status,
            first_payload.get("error_code"),
            confirm_status,
            child_exists,
            parent_unchanged,
            counts["a"],
            counts["b"],
            restart_state["base_url"] == self.mock_a.base_url,
        )
        self.assertEqual(
            observed,
            (400, "configCredentialConflict", None, False, True, 1, 0, True),
            f"unsaved implicit switch to shared 丙 must not be authorized by confirming temporary 乙: {counts}",
        )
        self.assertEqual(counts["a_auth_ok"], [True], counts)
        self.assertEqual(counts["a_has_bearer"], [True], counts)

    def test_parent_unchanged_endpoint_shared_switch_rejected_http_and_cli(self):
        for mode in ("http", "cli"):
            with self.subTest(mode=mode):
                child, parent_env = self.make_child(
                    f"p1-unmodified-{mode}", parent_line=f"SN_IMAGE_GEN_API_KEY={self.key_a}",
                )
                parent_before = parent_env.read_bytes()
                env = clean_env(
                    SENSENOVA_API_KEY=self.key_c,
                    SN_IMAGE_GEN_API_KEY=self.key_b,
                )
                body = {"api_key": "", "base_url": self.mock_a.base_url, "model": MODEL}
                if mode == "http":
                    with LiveStudio(self.root, child, env) as server:
                        state = config_state(server)
                        status, payload = post_config(server, body, state["config_version"])
                    observed = (status, payload.get("error_code"))
                else:
                    code, payload = cli_configure(None, body, env, cwd=child)
                    observed = (code, payload.get("error_code"))
                self.assertEqual(
                    observed, (400 if mode == "http" else 1, "configCredentialConflict"),
                    f"blank save at the same endpoint must not silently switch parent 甲 to shared 丙: {payload}",
                )
                self.assertFalse((child / ".env").exists())
                self.assertEqual(parent_env.read_bytes(), parent_before)

    def test_parent_same_value_source_switch_and_shared_to_legacy_switch_rejected(self):
        cases = [
            (
                "same-value-dedicated-to-shared",
                f"SN_IMAGE_GEN_API_KEY={self.key_a}",
                {"SENSENOVA_API_KEY": self.key_a, "SN_IMAGE_GEN_API_KEY": self.key_b},
            ),
            (
                "shared-to-legacy",
                f"SENSENOVA_API_KEY={self.key_a}",
                {"SN_API_KEY": self.key_c, "SN_IMAGE_GEN_API_KEY": self.key_b},
            ),
        ]
        for label, parent_line, proc in cases:
            with self.subTest(label=label):
                child, parent_env = self.make_child(f"p1-source-{label}", parent_line=parent_line)
                parent_before = parent_env.read_bytes()
                env = clean_env(**proc)
                body = {"api_key": "", "base_url": self.mock_a.base_url, "model": MODEL}
                with LiveStudio(self.root, child, env) as server:
                    state = config_state(server)
                    status, payload = post_config(server, body, state["config_version"])
                self.assertEqual((status, payload.get("error_code")), (400, "configCredentialConflict"), payload)
                self.assertFalse((child / ".env").exists())
                self.assertEqual(parent_env.read_bytes(), parent_before)

    def test_parent_expected_loss_to_no_credential_is_allowed_and_clean_restart_has_no_key(self):
        child, parent_env = self.make_child(
            "p1-expected-loss", parent_line=f"SN_IMAGE_GEN_API_KEY={self.key_a}",
        )
        env = clean_env(SN_IMAGE_GEN_API_KEY=self.key_b)
        with LiveStudio(self.root, child, env) as server:
            state = config_state(server)
            status, saved = post_config(server, {
                "api_key": "", "base_url": self.mock_a.base_url, "model": MODEL,
            }, state["config_version"])
            self.assertEqual(status, 200, saved)
        child_text = (child / ".env").read_text(encoding="utf-8")
        self.assertNotIn(self.key_a, child_text)
        self.assertNotIn(self.key_b, child_text)
        self.assertNotIn("R8_PARENT_ONLY", child_text)
        self.reset_mocks(self.key_a, self.key_c)
        with LiveStudio(self.root, child, clean_env()) as restarted:
            after = config_state(restarted)
            self.assertFalse(after["configured"])
            self.assertFalse(after["has_key"])
            case_id = generate_case_id()
            status, rejected = http_json(restarted.url + "api/generations", "POST", {
                "request_id": f"r8-nokey-{uuid.uuid4().hex[:8]}",
                "session_id": "r8-nokey", "sample_id": case_id,
                "operation": "generate_image", "base_revision": 1,
                "current_prompt": "无凭据状态本地检查",
                "parameters": {"aspect_ratio": "1:1", "image_size": "2k"},
                "input_images": [],
            }, timeout=30)
            self.assertEqual((status, rejected.get("error_code")), (412, "configureBeforeUse"), rejected)
        requests = endpoint_requests(self.mock_a, self.mock_b)
        self.assertEqual((requests["a"], requests["b"]), (0, 0), requests)


    def test_empty_retained_value_projection_blocks_shared_fallback_switch(self):
        case = Path(tempfile.mkdtemp(prefix="p1-empty-state-", dir=self.root))
        dotenv = write_env(
            case / ".env",
            f"SN_IMAGE_GEN_API_KEY=${{R8_EMPTY_KEY:-{self.key_b}}}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock_a.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n",
        )
        before = dotenv.read_bytes()
        full_env = clean_env(R8_EMPTY_KEY=self.key_b, SENSENOVA_API_KEY=self.key_c)
        body = {"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL}
        with LiveStudio(self.root, case, full_env, env_file=dotenv) as server:
            state = config_state(server)
            first_status, first_payload = post_config(server, body, state["config_version"])
            confirm_status = None
            if first_status == 400 and first_payload.get("error_code") == "endpointKeyConfirm":
                token = (first_payload.get("error_params") or {}).get("confirmation_token")
                confirm_status, _confirmed = post_config(
                    server, {**body, "endpoint_confirmation_token": token}, state["config_version"],
                )
        file_unchanged = dotenv.read_bytes() == before
        self.reset_mocks(self.key_c, self.key_c)
        empty_retained = clean_env(R8_EMPTY_KEY="", SENSENOVA_API_KEY=self.key_c)
        with LiveStudio(self.root, case, empty_retained, env_file=dotenv) as restarted:
            restart_state = config_state(restarted)
            run_generation(restarted, "r8-empty-retained")
        counts = endpoint_requests(self.mock_a, self.mock_b)

        cli_case = Path(tempfile.mkdtemp(prefix="p1-empty-state-cli-", dir=self.root))
        cli_dotenv = cli_case / ".env"
        cli_dotenv.write_bytes(before)
        cli_code, cli_payload = cli_configure(cli_dotenv, body, full_env)
        observed = (
            first_status,
            first_payload.get("error_code"),
            confirm_status,
            file_unchanged,
            counts["a"],
            counts["b"],
            restart_state["base_url"] == self.mock_a.base_url,
            cli_code,
            cli_payload.get("error_code"),
        )
        self.assertEqual(
            observed,
            (400, "configCredentialConflict", None, True, 1, 0, True, 1, "configCredentialConflict"),
            f"retained-empty value projection must block unauthorized shared fallback: {counts}",
        )
        self.assertEqual(counts["a_auth_ok"], [True], counts)
        self.assertEqual(counts["a_has_bearer"], [True], counts)
        self.assertEqual(cli_dotenv.read_bytes(), before)


class RoundNineNewKeyDestinationTests(unittest.TestCase):
    """Explicit new keys must keep their submitted endpoint in every projection."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio 新Key-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.key_a, self.key_b, self.key_c = fake_key(), fake_key(), fake_key()
        self.mock_a = MockImageServer(expected_key=self.key_a)
        self.mock_b = MockImageServer(expected_key=self.key_b)
        self.addCleanup(self.mock_a.close)
        self.addCleanup(self.mock_b.close)
        self.mock_a.delay = self.mock_b.delay = 0.0

    def _dir(self, label):
        return Path(tempfile.mkdtemp(prefix=label + "-", dir=self.root))

    def _text(self, *, shared=True):
        lines = [
            f"SN_IMAGE_GEN_API_KEY={self.key_a}",
            f"SN_IMAGE_GEN_BASE_URL={self.mock_a.base_url}",
            f"SN_IMAGE_GEN_MODEL={MODEL}",
        ]
        if shared:
            lines.insert(2, f"SN_BASE_URL={self.mock_a.base_url}")
        return "\n".join(lines) + "\n"

    def _reset_mocks(self):
        self.mock_a.reset("ok")
        self.mock_b.reset("ok")
        self.mock_a.expected_key = self.key_a
        self.mock_b.expected_key = self.key_b

    def _save(self, mode, case, dotenv, env, body, *, parent_child=False):
        if mode == "http":
            with LiveStudio(self.root, case, env, env_file=None if parent_child else dotenv) as server:
                state = config_state(server)
                return post_config(server, body, state["config_version"])
        kwargs = {"cwd": case} if parent_child else {}
        return cli_configure(None if parent_child else dotenv, body, env, **kwargs)

    def _restart_and_count(self, dotenv, env, label, *, parent_child=False, expected_name="round9"):
        self._reset_mocks()
        restart_env = clean_env(**env)
        if parent_child:
            with LiveStudio(self.root, dotenv, restart_env) as server:
                run_generation(server, label)
        else:
            with LiveStudio(self.root, dotenv.parent, restart_env, env_file=dotenv) as server:
                run_generation(server, label)
        return endpoint_requests(self.mock_a, self.mock_b)

    def _assert_rejected(self, observed, mode, payload):
        expected = (400 if mode == "http" else 1, "configCredentialConflict")
        self.assertEqual(observed, expected, f"explicit new key destination conflict: {payload}")

    def test_empty_dedicated_with_temp_shared_rejected_and_restart_uses_old_key(self):
        for mode in ("http", "cli"):
            with self.subTest(mode=mode):
                case = self._dir(f"main-{mode}")
                dotenv = write_env(case / ".env", self._text())
                before = dotenv.read_bytes()
                env = clean_env(SN_IMAGE_GEN_BASE_URL="", SN_BASE_URL=self.mock_b.base_url)
                body = {"api_key": self.key_b, "base_url": self.mock_b.base_url, "model": MODEL}
                code, payload = self._save(mode, case, dotenv, env, body)
                unchanged = dotenv.read_bytes() == before
                self._assert_rejected((code, payload.get("error_code")), mode, payload)
                self.assertTrue(unchanged, "rejected new key save must keep original bytes")
                # Stop, remove only the temporary shared URL, retain the empty
                # dedicated variable, restart and observe the real Runner.
                counts = self._restart_and_count(
                    dotenv, {"SN_IMAGE_GEN_BASE_URL": ""}, f"r9-main-{mode}",
                )
                self.assertEqual((counts["a"], counts["b"]), (1, 0), counts)
                self.assertEqual(counts["a_auth_ok"], [True], counts)
                self.assertEqual(counts["a_has_bearer"], [True], counts)

    def test_parent_child_empty_dedicated_temp_shared_rejected_no_child(self):
        for mode in ("http", "cli"):
            with self.subTest(mode=mode):
                case = self._dir(f"parent-{mode}")
                parent = case / "父 项目"
                child = parent / "子 项目"
                child.mkdir(parents=True)
                parent_env = write_env(parent / ".env", self._text() + "PARENT_ONLY_KEEP=keep\n")
                before = parent_env.read_bytes()
                env = clean_env(SN_IMAGE_GEN_BASE_URL="", SN_BASE_URL=self.mock_b.base_url)
                body = {"api_key": self.key_b, "base_url": self.mock_b.base_url, "model": MODEL}
                code, payload = self._save(mode, child, None, env, body, parent_child=True)
                self._assert_rejected((code, payload.get("error_code")), mode, payload)
                self.assertFalse((child / ".env").exists(), "rejection must not create a child config")
                self.assertEqual(parent_env.read_bytes(), before)
                counts = self._restart_and_count(
                    child, {"SN_IMAGE_GEN_BASE_URL": ""}, f"r9-parent-{mode}", parent_child=True,
                )
                self.assertEqual((counts["a"], counts["b"]), (1, 0), counts)
                self.assertEqual(counts["a_auth_ok"], [True], counts)

    def test_dedicated_b_shared_a_and_empty_after_restart_rejected_all_entries(self):
        for mode in ("http", "cli"):
            for layout in ("same", "parent"):
                with self.subTest(mode=mode, layout=layout):
                    case = self._dir(f"dedb-{mode}-{layout}")
                    target_parent = case
                    if layout == "parent":
                        target_parent = case / "父 项目"
                        case = target_parent / "子 项目"
                        case.mkdir(parents=True)
                    dotenv = write_env(target_parent / ".env", self._text())
                    before = dotenv.read_bytes()
                    env = clean_env(
                        SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url,
                        SN_BASE_URL=self.mock_a.base_url,
                    )
                    body = {"api_key": self.key_b, "base_url": self.mock_b.base_url, "model": MODEL}
                    code, payload = self._save(
                        mode, case, None if layout == "parent" else dotenv, env, body,
                        parent_child=layout == "parent",
                    )
                    self._assert_rejected((code, payload.get("error_code")), mode, payload)
                    self.assertTrue(dotenv.read_bytes() == before)
                    if layout == "parent":
                        self.assertFalse((case / ".env").exists())
                    counts = self._restart_and_count(
                        dotenv if layout == "same" else case,
                        {"SN_IMAGE_GEN_BASE_URL": "", "SN_BASE_URL": self.mock_a.base_url},
                        f"r9-dedb-{mode}-{layout}",
                        parent_child=layout == "parent",
                    )
                    self.assertEqual((counts["a"], counts["b"]), (1, 0), counts)
                    self.assertEqual(counts["a_auth_ok"], [True], counts)

    def test_fallback_to_default_endpoint_rejected_http_cli(self):
        for mode in ("http", "cli"):
            with self.subTest(mode=mode):
                case = self._dir(f"default-{mode}")
                dotenv = write_env(case / ".env", self._text(shared=False))
                before = dotenv.read_bytes()
                env = clean_env(SN_IMAGE_GEN_BASE_URL=self.mock_b.base_url)
                code, payload = self._save(
                    mode, case, dotenv, env,
                    {"api_key": self.key_b, "base_url": self.mock_b.base_url, "model": MODEL},
                )
                self._assert_rejected((code, payload.get("error_code")), mode, payload)
                self.assertEqual(dotenv.read_bytes(), before)
                resolved = Configuration(
                    dotenv, environ=clean_env(SN_IMAGE_GEN_BASE_URL=""),
                ).resolve()
                self.assertEqual(resolved["base_url"], "https://token.sensenova.cn/v1")

    def test_safe_new_key_without_base_override_saves_and_restarts_at_b(self):
        for mode in ("http", "cli"):
            with self.subTest(mode=mode):
                case = self._dir(f"safe-{mode}")
                dotenv = write_env(case / ".env", self._text())
                env = clean_env(SENSENOVA_API_KEY=self.key_c)
                body = {"api_key": self.key_b, "base_url": self.mock_b.base_url, "model": MODEL}
                code, payload = self._save(mode, case, dotenv, env, body)
                self.assertEqual((code, payload.get("error_code")), (200 if mode == "http" else 0, None), payload)
                self.assertIn(self.key_b, dotenv.read_text(encoding="utf-8"))
                counts = self._restart_and_count(dotenv, {}, f"r9-safe-{mode}")
                self.assertEqual((counts["a"], counts["b"]), (0, 1), counts)
                self.assertEqual(counts["b_auth_ok"], [True], counts)
                self.assertEqual(counts["b_has_bearer"], [True], counts)

    def test_old_refill_confirmation_and_blank_controls_cannot_authorize_new_key(self):
        case = self._dir("controls")
        dotenv = write_env(case / ".env", self._text())
        before = dotenv.read_bytes()
        env = clean_env(SN_IMAGE_GEN_BASE_URL="", SN_BASE_URL=self.mock_b.base_url)
        body = {"api_key": self.key_a, "base_url": self.mock_b.base_url, "model": MODEL}
        cli_body = {"api_key": "", "base_url": self.mock_b.base_url, "model": MODEL}
        with LiveStudio(self.root, case, env, env_file=dotenv) as server:
            state = config_state(server)
            old_status, old_payload = post_config(server, body, state["config_version"])
            token = (old_payload.get("error_params") or {}).get("confirmation_token")
            new_with_token_status, new_with_token = post_config(server, {
                "api_key": self.key_b, "base_url": self.mock_b.base_url, "model": MODEL,
                "endpoint_confirmation_token": token,
            }, state["config_version"])
            blank_status, blank_payload = post_config(server, cli_body, state["config_version"])
        self.assertEqual((old_status, old_payload.get("error_code")), (400, "endpointKeyConfirm"), old_payload)
        self.assertTrue(token)
        self.assertEqual(
            (new_with_token_status, new_with_token.get("error_code")),
            (400, "configCredentialConflict"), new_with_token,
        )
        self.assertEqual((blank_status, blank_payload.get("error_code")), (400, "endpointKeyConfirm"), blank_payload)
        self.assertEqual(dotenv.read_bytes(), before)
        for label, cli_input, expected in (
            ("old", body, "endpointKeyConfirm"),
            ("blank", cli_body, "endpointKeyConfirm"),
            ("new", {"api_key": self.key_b, "base_url": self.mock_b.base_url, "model": MODEL},
             "configCredentialConflict"),
        ):
            with self.subTest(cli=label):
                cli_case = self._dir(f"cli-{label}")
                cli_dotenv = write_env(cli_case / ".env", self._text())
                cli_before = cli_dotenv.read_bytes()
                cli_code, cli_payload = cli_configure(cli_dotenv, cli_input, env)
                self.assertEqual((cli_code, cli_payload.get("error_code")), (1, expected), cli_payload)
                self.assertEqual(cli_dotenv.read_bytes(), cli_before)


class RoundTenCrossEnvironmentCredentialTests(unittest.TestCase):
    """Compare credential identity and destination per environment."""

    DEFAULT_BASE = "https://token.sensenova.cn/v1"
    OBSERVE = (
        "import json,os,sys; from dotenv import load_dotenv;"
        "load_dotenv(dotenv_path=sys.argv[1], override=False);"
        "print(json.dumps({k: os.environ.get(k) for k in"
        " ('SN_IMAGE_GEN_API_KEY','SENSENOVA_API_KEY','SN_IMAGE_GEN_BASE_URL','SN_BASE_URL')},"
        " ensure_ascii=False))"
    )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio 跨环境-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.key_a, self.key_b, self.key_c = fake_key(), fake_key(), fake_key()
        self.mock_a = MockImageServer(expected_key=self.key_a)
        self.mock_b = MockImageServer(expected_key=self.key_b)
        self.addCleanup(self.mock_a.close)
        self.addCleanup(self.mock_b.close)
        self.mock_a.delay = self.mock_b.delay = 0.0

    def _dir(self, label):
        return Path(tempfile.mkdtemp(prefix=label + "-", dir=self.root))

    def _sample_one_text(self):
        return (
            f"SENSENOVA_API_KEY={self.key_b}\n"
            f"SN_BASE_URL={self.mock_a.base_url}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock_b.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
        )

    def _sample_two_text(self):
        return (
            f"SN_IMAGE_GEN_API_KEY=${{SN_IMAGE_GEN_BASE_URL:-{self.key_b}}}\n"
            f"SENSENOVA_API_KEY={self.key_a}\n"
            f"SN_BASE_URL={self.mock_a.base_url}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock_b.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
        )

    def _save(self, mode, case, dotenv, env, body, *, parent_child=False):
        if mode == "http":
            with LiveStudio(self.root, case, env, env_file=None if parent_child else dotenv) as server:
                state = config_state(server)
                return post_config(server, body, state["config_version"])
        kwargs = {"cwd": case} if parent_child else {}
        return cli_configure(None if parent_child else dotenv, body, env, **kwargs)

    def _restart_and_count(self, target, env, label, *, parent_child=False, expected_b=None):
        self.mock_a.reset("ok")
        self.mock_b.reset("ok")
        self.mock_a.expected_key = self.key_a
        self.mock_b.expected_key = expected_b or self.key_b
        restart_env = clean_env(**env)
        if parent_child:
            with LiveStudio(self.root, target, restart_env) as server:
                self.assertIn(config_state(server)["base_url"], (
                    self.mock_a.base_url, self.mock_b.base_url,
                ), "test must only submit Runner tasks to local mock endpoints")
                run_generation(server, label)
        else:
            with LiveStudio(self.root, target.parent, restart_env, env_file=target) as server:
                self.assertIn(config_state(server)["base_url"], (
                    self.mock_a.base_url, self.mock_b.base_url,
                ), "test must only submit Runner tasks to local mock endpoints")
                run_generation(server, label)
        return endpoint_requests(self.mock_a, self.mock_b)

    def _observe(self, dotenv, fields):
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", self.OBSERVE, str(dotenv)],
            env=clean_env(**fields), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60, check=True,
        )
        raw = json.loads(result.stdout.strip().splitlines()[-1])
        key = next((
            raw[name].strip() for name in ("SN_IMAGE_GEN_API_KEY", "SENSENOVA_API_KEY")
            if isinstance(raw.get(name), str) and raw[name].strip()
        ), "")
        base = next((
            raw[name].strip().rstrip("/") for name in ("SN_IMAGE_GEN_BASE_URL", "SN_BASE_URL")
            if isinstance(raw.get(name), str) and raw[name].strip()
        ), self.DEFAULT_BASE)
        return key, base

    def test_sample_one_cross_env_rejected_and_restart_unchanged_all_entries(self):
        for mode in ("http", "cli"):
            for layout in ("same", "parent"):
                with self.subTest(mode=mode, layout=layout):
                    case = self._dir(f"r10-s1-{mode}-{layout}")
                    target_parent = case
                    if layout == "parent":
                        target_parent = case / "父 项目"
                        case = target_parent / "子 项目"
                        case.mkdir(parents=True)
                    dotenv = write_env(target_parent / ".env", self._sample_one_text())
                    before = dotenv.read_bytes()
                    env = clean_env(
                        SENSENOVA_API_KEY=self.key_a,
                        SN_IMAGE_GEN_BASE_URL="",
                        SN_BASE_URL=self.mock_b.base_url,
                    )
                    body = {"api_key": self.key_b, "base_url": self.mock_b.base_url, "model": MODEL}
                    code, payload = self._save(
                        mode, case, None if layout == "parent" else dotenv, env, body,
                        parent_child=layout == "parent",
                    )
                    unchanged = dotenv.read_bytes() == before
                    child_absent = not (case / ".env").exists() if layout == "parent" else True
                    self.assertEqual(
                        (code, payload.get("error_code"), unchanged, child_absent),
                        (400 if mode == "http" else 1, "configCredentialConflict", True, True),
                        f"sample one must reject before any restart: {payload}",
                    )
                    counts = self._restart_and_count(
                        case if layout == "parent" else dotenv,
                        {"SENSENOVA_API_KEY": self.key_a, "SN_IMAGE_GEN_BASE_URL": ""},
                        f"r10-s1-{mode}-{layout}", parent_child=layout == "parent",
                    )
                    self.assertEqual(
                        (counts["a"], counts["b"], counts["a_auth_ok"]),
                        (1, 0, [True]),
                        f"sample one rejection must keep A with old key: {counts}",
                    )

    def test_sample_one_full_delete_and_shared_only_controls(self):
        case = self._dir("s1-full-delete")
        dotenv = write_env(case / ".env", self._sample_one_text())
        body = {"api_key": self.key_b, "base_url": self.mock_b.base_url, "model": MODEL}
        for mode in ("http", "cli"):
            subcase = self._dir(f"s1-delete-{mode}")
            target = write_env(subcase / ".env", self._sample_one_text())
            code, payload = self._save(mode, subcase, target, clean_env(), body)
            self.assertEqual((code, payload.get("error_code")), (200 if mode == "http" else 0, None), payload)
        counts = self._restart_and_count(dotenv, {}, "r10-s1-delete")
        self.assertEqual((counts["a"], counts["b"], counts["b_auth_ok"]), (0, 1, [True]), counts)

        shared_only = self._dir("s1-shared-only")
        target = write_env(shared_only / ".env", self._sample_one_text())
        counts_before = self._restart_and_count(
            target, {"SENSENOVA_API_KEY": self.key_a}, "r10-s1-shared-before",
            expected_b=self.key_a,
        )
        self.assertEqual((counts_before["a"], counts_before["b"], counts_before["b_auth_ok"]),
                         (0, 1, [True]), counts_before)
        with LiveStudio(
            self.root, shared_only, clean_env(SENSENOVA_API_KEY=self.key_a), env_file=target,
        ) as server:
            state = config_state(server)
            status, saved = post_config(server, body, state["config_version"])
        self.assertEqual(status, 200, saved)
        counts_after = self._restart_and_count(
            target, {"SENSENOVA_API_KEY": self.key_a}, "r10-s1-shared-after",
        )
        self.assertEqual((counts_after["a"], counts_after["b"]), (0, 1), counts_after)
        self.assertEqual(counts_after["b_auth_ok"], [True], counts_after)
        self.assertIn(self.key_b, target.read_text(encoding="utf-8"))

    def test_sample_two_all_six_combinations_independent_and_rejected(self):
        case = self._dir("s2-matrix")
        dotenv = write_env(case / ".env", self._sample_two_text())
        original = dotenv.read_text(encoding="utf-8")
        post_file = write_env(
            case / "hypothetical-post.env",
            f"SN_IMAGE_GEN_API_KEY={self.key_b}\n" + "\n".join(original.splitlines()[1:]) + "\n",
        )
        combos = [
            ("absent-absent", {}, (self.key_b, self.mock_b.base_url), (self.key_b, self.mock_b.base_url)),
            ("absent-empty", {"SN_BASE_URL": ""}, (self.key_b, self.mock_b.base_url),
             (self.key_b, self.mock_b.base_url)),
            ("absent-shared-b", {"SN_BASE_URL": self.mock_b.base_url},
             (self.key_b, self.mock_b.base_url), (self.key_b, self.mock_b.base_url)),
            ("empty-absent", {"SN_IMAGE_GEN_BASE_URL": ""},
             (self.key_a, self.mock_a.base_url), (self.key_b, self.mock_a.base_url)),
            ("empty-empty", {"SN_IMAGE_GEN_BASE_URL": "", "SN_BASE_URL": ""},
             (self.key_a, self.DEFAULT_BASE), (self.key_b, self.DEFAULT_BASE)),
            ("empty-shared-b", {"SN_IMAGE_GEN_BASE_URL": "", "SN_BASE_URL": self.mock_b.base_url},
             (self.key_a, self.mock_b.base_url), (self.key_b, self.mock_b.base_url)),
        ]
        for label, fields, expected_before, expected_after in combos:
            with self.subTest(combo=label):
                self.assertEqual(self._observe(dotenv, fields), expected_before, "independent pre-save")
                self.assertEqual(self._observe(post_file, fields), expected_after, "independent post-save")
        unsafe = [label for label, fields, _b, after in combos if after[1] != self.mock_b.base_url]
        self.assertEqual(unsafe, ["empty-absent", "empty-empty"])

        for mode in ("http", "cli"):
            for layout in ("same", "parent"):
                with self.subTest(mode=mode, layout=layout):
                    run_case = self._dir(f"s2-{mode}-{layout}")
                    target_parent = run_case
                    if layout == "parent":
                        target_parent = run_case / "父 项目"
                        run_case = target_parent / "子 项目"
                        run_case.mkdir(parents=True)
                    target = write_env(target_parent / ".env", self._sample_two_text())
                    before = target.read_bytes()
                    env = clean_env(
                        SN_IMAGE_GEN_BASE_URL="",
                        SN_BASE_URL=self.mock_b.base_url,
                    )
                    body = {"api_key": self.key_b, "base_url": self.mock_b.base_url, "model": MODEL}
                    code, payload = self._save(
                        mode, run_case, None if layout == "parent" else target, env, body,
                        parent_child=layout == "parent",
                    )
                    unchanged = target.read_bytes() == before
                    child_absent = not (run_case / ".env").exists() if layout == "parent" else True
                    self.assertEqual(
                        (code, payload.get("error_code"), unchanged, child_absent),
                        (400 if mode == "http" else 1, "configCredentialConflict", True, True),
                        f"sample two must reject before any restart: {payload}",
                    )
                    counts = self._restart_and_count(
                        run_case if layout == "parent" else target,
                        {"SN_IMAGE_GEN_BASE_URL": ""},
                        f"r10-s2-{mode}-{layout}", parent_child=layout == "parent",
                    )
                    self.assertEqual(
                        (counts["a"], counts["b"], counts["a_auth_ok"]),
                        (1, 0, [True]),
                        f"sample two rejection must keep A with old key: {counts}",
                    )

    def test_project_reference_default_expansion_partial_revocation_rejected(self):
        text = (
            f"SN_IMAGE_GEN_API_KEY=${{R10_PROJECT_IMAGE_KEY:-{self.key_b}}}\n"
            f"SENSENOVA_API_KEY={self.key_a}\n"
            f"SN_BASE_URL={self.mock_a.base_url}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock_b.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
        )
        body = {"api_key": self.key_b, "base_url": self.mock_b.base_url, "model": MODEL}
        env = clean_env(
            R10_PROJECT_IMAGE_KEY=self.key_a,
            SN_IMAGE_GEN_BASE_URL="",
            SN_BASE_URL=self.mock_b.base_url,
        )
        for mode in ("http", "cli"):
            with self.subTest(mode=mode):
                case = self._dir(f"project-ref-{mode}")
                dotenv = write_env(case / ".env", text)
                before = dotenv.read_bytes()
                code, payload = self._save(mode, case, dotenv, env, body)
                unchanged = dotenv.read_bytes() == before
                self.assertEqual(
                    (code, payload.get("error_code"), unchanged),
                    (400 if mode == "http" else 1, "configCredentialConflict", True),
                    f"project reference default projection mismatch before restart: {payload}",
                )
                counts = self._restart_and_count(
                    dotenv,
                    {"R10_PROJECT_IMAGE_KEY": self.key_a, "SN_IMAGE_GEN_BASE_URL": ""},
                    f"r10-project-{mode}",
                )
                self.assertEqual(
                    (counts["a"], counts["b"], counts["a_auth_ok"]),
                    (1, 0, [True]),
                    f"project reference rejection must keep A with old key: {counts}",
                )


class RoundEightRewriteSemanticsTests(unittest.TestCase):
    OBSERVE = (
        "import json,os,sys; from dotenv import load_dotenv;"
        "load_dotenv(dotenv_path=sys.argv[1], override=False);"
        "print(json.dumps({k: os.environ.get(k, '') for k in"
        " ('SN_R7_ALIAS', 'SN_IMAGE_GEN_API_KEY', 'OTHER_SETTING')}, ensure_ascii=False))"
    )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio 语义-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.key_a = fake_key()
        self.mock = MockImageServer(expected_key=self.key_a)
        self.addCleanup(self.mock.close)
        self.mock.delay = 0.0

    def make_case(self, name, text):
        case = Path(tempfile.mkdtemp(prefix=name + "-", dir=self.root))
        dotenv = write_env(case / ".env", text)
        return case, dotenv

    def observe(self, dotenv, fields):
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", self.OBSERVE, str(dotenv)],
            env=clean_env(**fields), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60, check=True,
        )
        return json.loads(result.stdout.strip().splitlines()[-1])

    def observe_all(self, dotenv, alias_value):
        combinations = {
            "both": {"SN_R7_LONG": "keep", "SN_R7_ALIAS": alias_value},
            "none": {"SN_R7_LONG": None, "SN_R7_ALIAS": None},
            "long_keep": {"SN_R7_LONG": "keep", "SN_R7_ALIAS": None},
            "long_empty": {"SN_R7_LONG": "", "SN_R7_ALIAS": None},
            "alias_only": {"SN_R7_LONG": None, "SN_R7_ALIAS": alias_value},
        }
        return {label: self.observe(dotenv, fields) for label, fields in combinations.items()}

    def test_default_alias_rewrite_rejected_when_partial_removal_changes_unrelated_field(self):
        text = (
            f"SN_R7_ALIAS=${{SN_R7_LONG:-{self.key_a}}}\n"
            "SN_IMAGE_GEN_API_KEY=${SN_R7_ALIAS}\n"
            "OTHER_SETTING=${SN_IMAGE_GEN_API_KEY}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
        )
        full_env = clean_env(SN_R7_LONG="keep", SN_R7_ALIAS=self.key_a)
        body = {"api_key": self.key_a, "base_url": self.mock.base_url, "model": MODEL}
        for mode in ("http", "cli"):
            with self.subTest(mode=mode):
                case, dotenv = self.make_case(f"default-{mode}", text)
                before_bytes = dotenv.read_bytes()
                before_obs = self.observe_all(dotenv, self.key_a)
                if mode == "http":
                    with LiveStudio(self.root, case, full_env, env_file=dotenv) as server:
                        state = config_state(server)
                        status, payload = post_config(server, body, state["config_version"])
                    observed = (status, payload.get("error_code"))
                else:
                    code, payload = cli_configure(dotenv, body, full_env)
                    observed = (code, payload.get("error_code"))
                after_bytes = dotenv.read_bytes()
                after_obs = self.observe_all(dotenv, self.key_a)
                self.assertEqual(
                    observed, (400 if mode == "http" else 1, "configParseUnverified"),
                    f"required key rewrite cannot preserve OTHER_SETTING across partial env removal: {payload}",
                )
                self.assertEqual(after_bytes, before_bytes)
                self.assertEqual(after_obs, before_obs)
                self.assertEqual(before_obs["long_keep"]["OTHER_SETTING"], "keep")
                self.assertEqual(before_obs["long_empty"]["OTHER_SETTING"], "")

    def test_duplicate_binding_preserved_when_collapse_changes_partial_env_semantics(self):
        text = (
            "SN_R7_ALIAS=${SN_R7_LONG}\n"
            "SN_IMAGE_GEN_API_KEY=${SN_R7_ALIAS}\n"
            "OTHER_SETTING=${SN_IMAGE_GEN_API_KEY}\n"
            f"SN_IMAGE_GEN_API_KEY={self.key_a}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
        )
        full_env = clean_env(SN_R7_LONG="keep", SN_R7_ALIAS="")
        body = {"api_key": self.key_a, "base_url": self.mock.base_url, "model": MODEL}
        keep_line = "SN_IMAGE_GEN_API_KEY=${SN_R7_ALIAS}"
        for mode in ("http", "cli"):
            with self.subTest(mode=mode):
                case, dotenv = self.make_case(f"duplicate-{mode}", text)
                before_obs = self.observe_all(dotenv, "")
                if mode == "http":
                    with LiveStudio(self.root, case, full_env, env_file=dotenv) as server:
                        state = config_state(server)
                        status, payload = post_config(server, body, state["config_version"])
                    self.assertEqual(status, 200, payload)
                else:
                    code, payload = cli_configure(dotenv, body, full_env)
                    self.assertEqual(code, 0, payload)
                after_obs = self.observe_all(dotenv, "")
                final_text = dotenv.read_text(encoding="utf-8")
                self.assertEqual(final_text.count(keep_line), 1,
                                 "semantically required duplicate binding must be preserved")
                self.assertEqual(after_obs, before_obs,
                                 "all partial/empty/full environments must keep unrelated fields")
                self.assertEqual(after_obs["long_keep"]["OTHER_SETTING"], "keep")

    def test_empty_retained_value_only_change_rejected_http_cli(self):
        key = self.key_a
        text = (
            f"SN_R7_ALIAS=${{SN_R7_LONG:-{key}}}\n"
            "SN_IMAGE_GEN_API_KEY=${SN_R7_ALIAS}\n"
            "OTHER_SETTING=${SN_IMAGE_GEN_API_KEY}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
            f"SN_IMAGE_GEN_MODEL={MODEL}\n"
        )
        full_env = clean_env(SN_R7_LONG=key)
        body = {"api_key": key, "base_url": self.mock.base_url, "model": MODEL}
        combos = {
            "full": {"SN_R7_LONG": key},
            "none": {"SN_R7_LONG": None},
            "long_empty": {"SN_R7_LONG": ""},
        }
        for mode in ("http", "cli"):
            with self.subTest(mode=mode):
                case, dotenv = self.make_case(f"empty-only-{mode}", text)
                before_bytes = dotenv.read_bytes()
                before_obs = {name: self.observe(dotenv, env) for name, env in combos.items()}
                if mode == "http":
                    with LiveStudio(self.root, case, full_env, env_file=dotenv) as server:
                        state = config_state(server)
                        status, payload = post_config(server, body, state["config_version"])
                    observed = (status, payload.get("error_code"))
                else:
                    code, payload = cli_configure(dotenv, body, full_env)
                    observed = (code, payload.get("error_code"))
                after_bytes = dotenv.read_bytes()
                after_obs = {name: self.observe(dotenv, env) for name, env in combos.items()}
                self.assertEqual(
                    observed, (400 if mode == "http" else 1, "configParseUnverified"),
                    f"empty retained value projection changed unrelated field: {payload}",
                )
                self.assertEqual(after_bytes, before_bytes)
                self.assertEqual(after_obs, before_obs)
                self.assertEqual(before_obs["full"]["OTHER_SETTING"], key)
                self.assertEqual(before_obs["none"]["OTHER_SETTING"], key)
                self.assertEqual(before_obs["long_empty"]["OTHER_SETTING"], "")


class _FixtureProcess:
    def __init__(self, pid, *, exits_on_wait=True):
        self.pid = pid
        self._alive = True
        self._exits_on_wait = exits_on_wait
        self.returncode = None
        self.wait_calls = 0
        self.kills = 0

    def poll(self):
        return None if self._alive else (0 if self.returncode is None else self.returncode)

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self._exits_on_wait and self._alive:
            self._alive = False
            self.returncode = 0
            return 0
        raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)

    def kill(self):
        self.kills += 1


class _FixtureProcessOs:
    def __init__(self, *, tree_ok=True):
        self._tree_ok = tree_ok
        self.tree_kills = []
        self.group_signals = []

    def is_windows(self):
        return True

    def tree_kill(self, pid):
        self.tree_kills.append(pid)
        return self._tree_ok

    def group_signal(self, pid, sig):
        self.group_signals.append((pid, sig))
        return False


class _FixtureClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        self.now += 5.0
        return self.now

    def sleep(self, *_args):
        pass


class RoundEightLiveStudioSafetyTests(unittest.TestCase):
    @contextmanager
    def fixture_env(self, proc, http_effect, controller):
        with (
            patch("support_fixtures.spawn_owned_process", return_value=proc),
            patch("support_fixtures.http_json", side_effect=http_effect),
            patch("support_fixtures.REAL_PROCESS_OS", controller),
            patch("test_config_persistence_projection.spawn_owned_process", return_value=proc, create=True),
            patch("test_config_persistence_projection.http_json", side_effect=http_effect),
        ):
            yield

    def test_unexpected_health_response_cleans_owned_process_and_closes_log(self):
        with tempfile.TemporaryDirectory(prefix="studio r8 live-") as tmp:
            root = Path(tmp)
            proc = _FixtureProcess(65001)
            controller = _FixtureProcessOs(tree_ok=True)
            with self.fixture_env(proc, lambda *a, **k: (500, {"error": "competitor"}), controller):
                with self.assertRaises(AssertionError):
                    LiveStudio(root, root, clean_env())
            self.assertFalse(proc._alive, "unexpected health response must terminate the owned process")
            self.assertEqual(controller.tree_kills, [65001], "only the owned process tree may be reclaimed")
            logs = list(root.glob("studio-data-*/server.log"))
            self.assertEqual(len(logs), 1)
            logs[0].unlink()  # still-open Windows handle would fail here

    def test_health_failure_cleanup_failure_keeps_original_failure_and_closes_log(self):
        with tempfile.TemporaryDirectory(prefix="studio r8 live-") as tmp:
            root = Path(tmp)
            proc = _FixtureProcess(65002, exits_on_wait=False)
            controller = _FixtureProcessOs(tree_ok=False)
            with self.fixture_env(proc, lambda *a, **k: (500, {"error": "competitor"}), controller):
                with self.assertRaises(AssertionError) as ctx:
                    LiveStudio(root, root, clean_env())
            message = str(ctx.exception)
            self.assertIn("health protocol mismatch", message)
            self.assertIn("cleanup failed", message.lower(), message)
            logs = list(root.glob("studio-data-*/server.log"))
            self.assertEqual(len(logs), 1)
            logs[0].unlink()

    def test_timeout_does_not_let_finally_mask_cleanup_failure(self):
        with tempfile.TemporaryDirectory(prefix="studio r8 live-") as tmp:
            root = Path(tmp)
            proc = _FixtureProcess(65003, exits_on_wait=False)
            controller = _FixtureProcessOs(tree_ok=False)
            clock = _FixtureClock()
            with (
                patch("time.monotonic", new=clock.monotonic),
                patch("time.sleep", new=clock.sleep),
                self.fixture_env(
                    proc, lambda *a, **k: (_ for _ in ()).throw(OSError("refused")), controller,
                ),
            ):
                with self.assertRaises(AssertionError) as ctx:
                    LiveStudio(root, root, clean_env())
            message = str(ctx.exception)
            self.assertIn("did not become healthy in time", message)
            self.assertIn("cleanup failed", message.lower(), message)
            self.assertIn(controller.tree_kills, ([65003], [65003, 65003]))
            logs = list(root.glob("studio-data-*/server.log"))
            self.assertEqual(len(logs), 1)
            logs[0].unlink()


class RoundTwelveAuthorizationMetadataTests(unittest.TestCase):
    """Consent metadata must name the auth_view credential, not current."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio r12 授权来源-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def test_ambiguous_keys_http_and_cli_preserve_file(self):
        path = write_env(self.root / ".env", f"SENSENOVA_API_KEY={fake_key()}\n"
                         "SN_IMAGE_GEN_BASE_URL=http://localhost/a\n")
        before, env = path.read_bytes(), clean_env()
        with LiveStudio(self.root, self.root, env, env_file=path) as server:
            version = config_state(server)["config_version"]
            body = {"base_url": "http://localhost/b", "allow_endpoint_key_reuse": True}
            for key in ("\u0085", "\ufeff", "\u200b", "abc\x1c", "\u034f", "\ufe0f", "\u3164"):
                with self.subTest(key=key):
                    request = dict(body, api_key=key)
                    status, response = post_config(server, request, version)
                    self.assertEqual((status, response.get("error_code")), (400, "invalidKey"))
                    self.assertTrue(path.read_bytes() == before)
                    code, response = cli_configure(path, request, env)
                    self.assertEqual((code, response.get("error_code")), (1, "invalidKey"))
                    self.assertTrue(path.read_bytes() == before)
            status, challenge = post_config(server, dict(body, api_key="   "), version)
            self.assertEqual(status, 400)
            self.assertEqual(challenge["error_params"]["key_action"], "keep")
            self.assertTrue(path.read_bytes() == before)

    def test_authorization_metadata_uses_auth_view_and_no_secret_material(self):
        from studio_errors import StudioError

        key_a, key_b = fake_key(), fake_key()
        base_a = "http://127.0.0.1:1/v1"
        base_b = "http://127.0.0.1:2/v1"
        samples = [
            (
                "legacy-file-key-current-shared-process", "SN_API_KEY",
                f"SN_API_KEY={key_a}\nSN_IMAGE_GEN_BASE_URL={base_a}\n"
                f"SN_IMAGE_GEN_MODEL={MODEL}\n",
                {"SENSENOVA_API_KEY": key_b}, "SENSENOVA_API_KEY",
            ),
            (
                "variable-file-key-empty-project-current-shared-process", "SN_IMAGE_GEN_API_KEY",
                f"SN_IMAGE_GEN_API_KEY=${{PROJECT_KEY:-{key_a}}}\n"
                f"SN_IMAGE_GEN_BASE_URL={base_a}\nSN_IMAGE_GEN_MODEL={MODEL}\n",
                {"PROJECT_KEY": "", "SENSENOVA_API_KEY": key_b}, "SENSENOVA_API_KEY",
            ),
            (
                "same-file-key-current", "SN_IMAGE_GEN_API_KEY",
                f"SN_IMAGE_GEN_API_KEY={key_a}\nSN_IMAGE_GEN_BASE_URL={base_a}\n"
                f"SN_IMAGE_GEN_MODEL={MODEL}\n",
                {}, "SN_IMAGE_GEN_API_KEY",
            ),
        ]
        for label, auth_source, text, proc_env, current_source in samples:
            with self.subTest(label=label):
                case = Path(tempfile.mkdtemp(prefix=label + "-", dir=self.root))
                dotenv = write_env(case / ".env", text)
                before = dotenv.read_bytes()
                cfg = Configuration(dotenv, environ=clean_env(**proc_env))
                self.assertEqual(cfg.public()["key_source"], current_source)
                self.assertEqual(cfg.public()["key_origin"], "process" if proc_env else "file")
                with self.assertRaises(StudioError) as ctx:
                    cfg.save({"api_key": key_a, "base_url": base_b, "model": MODEL})
                self.assertEqual(ctx.exception.code, "endpointKeyConfirm")
                self.assertIn("填写的 Key 与既有凭据相同", str(ctx.exception))
                params = ctx.exception.params
                self.assertEqual(
                    params.get("authorization"),
                    {"source": auth_source, "origin": "file"},
                )
                self.assertLessEqual(
                    set(params),
                    {"confirmation_token", "confirmation_expires_seconds", "authorization", "key_action"},
                )
                self.assertEqual(params["key_action"], "refill")
                serialized = json.dumps(params, ensure_ascii=False)
                for field in ('"api_key"', '"key_digest"', '"api_key_digest"', '"launch_token"', '"environment"'):
                    self.assertNotIn(field, serialized)
                self.assertNotIn("digest", serialized.lower())
                self.assertFalse(any(secret in serialized for secret in (key_a, key_b)))
                self.assertEqual(dotenv.read_bytes(), before)
