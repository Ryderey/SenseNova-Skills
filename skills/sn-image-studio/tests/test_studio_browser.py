from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STUDIO_DIR = TESTS_DIR.parent
sys.path.insert(0, str(STUDIO_DIR / "scripts"))
sys.path.insert(0, str(TESTS_DIR))

from configuration import Configuration
from support_fixtures import (
    Browser,
    MockImageServer,
    StudioServerProcess,
    clean_env,
    data_url,
    fake_key,
    find_chrome,
    http_json,
    png_bytes,
)

CATALOG_PROMPTS = json.loads((TESTS_DIR.parent / "assets" / "web" / "catalog-prompts.json").read_text(encoding="utf-8"))
STORAGE_KEY = "sensenova-image-studio-design-v2"


def find_case_id(mode, required=None):
    for case_id, item in CATALOG_PROMPTS["templates"].items():
        if item.get("mode") == mode and not item.get("archived") and (required is None or item.get("requiredInputs", 0) == required):
            return case_id
    raise AssertionError(f"No case for {mode} required={required}")


@unittest.skipIf(find_chrome() is None, "Chrome or Edge is required for browser UI tests")
class StudioBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.browser = Browser()
        cls.chrome_key = None

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="studio browser 测试-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.key = fake_key()
        self.mock = MockImageServer(expected_key=self.key)
        self.addCleanup(self.mock.close)
        self.browser.exceptions()  # drain exceptions recorded by earlier tests

    def open_studio(self, server, query="?lang=zh-CN"):
        self.browser.navigate(server.url)
        self.browser.wait_for(
            f"location.href === {json.dumps(server.url)} && document.readyState === 'complete'",
            timeout=20,
        )
        self.browser.eval(
            "try { localStorage.clear(); } catch (e) {} "
            "window.__openStudioBeforeReload = true; true"
        )
        target_url = server.url + query
        self.browser.navigate(target_url)
        # The app consumes ?lang=... via history.replaceState, so verify a new
        # document via a cross-navigation marker. Galleries render before
        # connectAgent()'s first /api/health response; also wait until that
        # response populates the configuration UI so late initialization
        # cannot clear a test's consent or bump the form version mid-save.
        self.browser.wait_for(
            "typeof window.__openStudioBeforeReload === 'undefined' && "
            "document.querySelectorAll('.sample-card').length > 0 && "
            "document.querySelector('#config-target').textContent.trim().length > 0",
            timeout=20,
        )

    def write_dotenv(self, with_key=True):
        dotenv = self.root / ".env"
        lines = ["# preserved comment line"]
        if with_key:
            lines.append(f"SENSENOVA_API_KEY={self.key}")
        lines.append(f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}")
        lines.append("SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite")
        dotenv.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return dotenv

    def start_server(self, dotenv, language="zh-CN", extra_env=None):
        env = clean_env(
            STUDIO_PYTHON=sys.executable,
            NO_PROXY="127.0.0.1,localhost",
            **(extra_env or {}),
        )
        server = StudioServerProcess(self.root / "data", dotenv, env, language=language)
        self.addCleanup(server.close)
        return server

    def upload_files_to_disk(self, count):
        folder = self.root / f"inputs-{time.time_ns()}"
        folder.mkdir(parents=True, exist_ok=True)
        files = []
        for i in range(count):
            p = folder / f"参考图 {i}.png"
            p.write_bytes(png_bytes((48 + i * 4, 36), (30 + i * 35, 70, 150, 255)))
            files.append(p)
        return files

    def select_case_in_ui(self, case_id):
        self.browser.eval(f"document.querySelector('[data-sample={json.dumps(case_id)}]').click(); true")
        time.sleep(0.2)

    def type_prompt_in_ui(self, text):
        script = (
            "(() => { const el = document.querySelector('#prompt-editor');"
            f"el.value = {json.dumps(text, ensure_ascii=False)};"
            "el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('blur')); return el.value; })()"
        )
        self.browser.eval(script)

    def task_status_text(self):
        return self.browser.eval("document.querySelector('#task-status').textContent")

    def test_settings_dialog_no_key_autopen_save_and_endpoint_confirm(self):
        dotenv = self.write_dotenv(with_key=False)
        server = self.start_server(dotenv)
        self.open_studio(server)
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=20)
        target_text = self.browser.eval("document.querySelector('#config-target').textContent")
        self.assertIn(str(dotenv), target_text)

        self.browser.eval(
            f"document.querySelector('#config-key').value = {json.dumps(self.key)};"
            "document.querySelector('#config-key').dispatchEvent(new Event('input', {bubbles: true}));"
            "document.querySelector('#save-configuration').click(); true"
        )
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === false", timeout=15)
        text = dotenv.read_text(encoding="utf-8")
        self.assertIn(f"SN_IMAGE_GEN_API_KEY=\"{self.key}\"", text)
        self.assertIn("# preserved comment line", text)
        ls_dump = self.browser.eval("JSON.stringify(Object.values(localStorage))")
        self.assertNotIn(self.key, ls_dump, "API key must never be cached in browser localStorage")

        # Reopen settings and switch endpoint while leaving key blank: confirmation gate appears.
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        before_save = dotenv.read_text(encoding="utf-8")
        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true})); true"
        )
        self.assertTrue(self.browser.eval("document.querySelector('#config-endpoint-confirm-box').hidden === false"))
        self.assertTrue(self.browser.eval("document.querySelector('#config-key').value === ''"), "raw key never repopulated")
        shot_dir = os.environ.get("STUDIO_TEST_EVIDENCE_DIR")
        if shot_dir:
            self.browser.screenshot(Path(shot_dir) / "studio-settings-endpoint-confirm.png")
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        time.sleep(0.8)
        self.assertTrue(self.browser.eval("document.querySelector('#configuration-dialog').open === true"))
        self.assertIn("端点已变更", self.browser.eval("document.querySelector('#config-error').textContent"))
        self.assertEqual(dotenv.read_text(encoding="utf-8"), before_save)

        self.browser.eval(
            "document.querySelector('#config-endpoint-confirm').checked = true;"
            "document.querySelector('#save-configuration').click(); true"
        )
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === false", timeout=15)
        _, cfg = http_json(server.url + "api/config")
        self.assertEqual(cfg["base_url"], self.mock.alt_base_url)
        self.assertEqual(dotenv.read_text(encoding="utf-8").count("SN_IMAGE_GEN_API_KEY="), 1)
        self.assertIn(self.key, dotenv.read_text(encoding="utf-8"))
        self.assertEqual(self.browser.exceptions(), [])

    def test_endpoint_confirm_cleared_by_edits_and_stale_response_ignored(self):
        dotenv = self.write_dotenv(with_key=True)
        server = self.start_server(dotenv)
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        before = dotenv.read_text(encoding="utf-8")
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)

        def set_url(value):
            self.browser.eval(
                f"document.querySelector('#config-base-url').value = {json.dumps(value)};"
                "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true})); true"
            )

        # A -> B, tick consent, then edit to C: the old consent is cleared.
        set_url(self.mock.alt_base_url)
        self.assertTrue(self.browser.eval("document.querySelector('#config-endpoint-confirm-box').hidden === false"))
        self.browser.eval("document.querySelector('#config-endpoint-confirm').checked = true; true")
        set_url(self.mock.base_url + "/v3")
        self.assertTrue(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked === false"),
                        "editing the endpoint must clear the previous consent")
        # Typing a key and clearing it again also clears consent.
        self.browser.eval(
            "document.querySelector('#config-key').value = 'typed-fake-key';"
            "document.querySelector('#config-key').dispatchEvent(new Event('input', {bubbles: true}));"
            "document.querySelector('#config-endpoint-confirm').checked = true;"
            "document.querySelector('#config-key').value = '';"
            "document.querySelector('#config-key').dispatchEvent(new Event('input', {bubbles: true})); true"
        )
        self.assertTrue(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked === false"))
        # Saving to C without consent is blocked; nothing reaches the file.
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        time.sleep(0.6)
        self.assertTrue(self.browser.eval("document.querySelector('#configuration-dialog').open === true"))
        self.assertEqual(dotenv.read_text(encoding="utf-8"), before)
        # Back to the original address, then another change: fresh confirmation again.
        set_url(self.mock.alt_base_url)
        self.browser.eval("document.querySelector('#config-endpoint-confirm').checked = true; true")
        set_url(self.mock.base_url)
        set_url(self.mock.alt_base_url + "/v4")
        self.assertTrue(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked === false"))
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        time.sleep(0.6)
        self.assertEqual(dotenv.read_text(encoding="utf-8"), before)
        self.assertEqual(self.browser.exceptions(), [])

        # A late response for an older form version must neither revive
        # consent nor overwrite the newer input nor save.
        self.browser.eval(
            "(() => { const realFetch = window.fetch.bind(window); window.__delayNext = true;"
            " window.fetch = async (url, opts) => {"
            " if (String(url).includes('/api/config') && opts && opts.method === 'POST' && window.__delayNext) {"
            " window.__delayNext = false; await new Promise(resolve => setTimeout(resolve, 1200)); }"
            " return realFetch(url, opts); }; return true; })()"
        )
        set_url(self.mock.alt_base_url)
        self.browser.eval(
            "document.querySelector('#config-endpoint-confirm').checked = true;"
            "document.querySelector('#save-configuration').click(); true"
        )
        time.sleep(0.2)
        set_url(self.mock.base_url + "/stale")
        time.sleep(1.8)
        self.assertTrue(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked === false"))
        self.assertTrue(self.browser.eval("document.querySelector('#config-base-url').value.endsWith('/stale')"),
                        "a stale response must not overwrite newer input")
        self.assertEqual(dotenv.read_text(encoding="utf-8"), before, "a stale response must not save")

        # The current change still confirms normally with one ticked save.
        set_url(self.mock.alt_base_url)
        self.browser.eval(
            "document.querySelector('#config-endpoint-confirm').checked = true;"
            "document.querySelector('#save-configuration').click(); true"
        )
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === false", timeout=15)
        text = dotenv.read_text(encoding="utf-8")
        self.assertIn(self.mock.alt_base_url, text)
        self.assertEqual(text.count("SN_IMAGE_GEN_API_KEY=") + text.count("SENSENOVA_API_KEY="), 1)
        self.assertEqual(self.browser.exceptions(), [])

    def test_old_checked_page_rejects_other_instance_key_change_and_reauthorizes(self):
        key_jia, key_yi, key_new = self.key, fake_key(), fake_key()
        mock_a = self.mock
        mock_b = MockImageServer(expected_key=key_yi)
        self.addCleanup(mock_b.close)
        mock_a.delay = mock_b.delay = 0.0
        mock_a.expected_key = key_jia
        dotenv = self.root / "阻断 配置" / ".env"
        dotenv.parent.mkdir(parents=True)
        dotenv.write_text(
            f"SENSENOVA_API_KEY={key_jia}\nSN_IMAGE_GEN_BASE_URL={mock_a.base_url}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
            encoding="utf-8",
        )
        server = self.start_server(dotenv)
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(mock_b.base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true}));"
            "document.querySelector('#config-endpoint-confirm').checked = true; true"
        )
        self.assertTrue(self.browser.eval("document.querySelector('#config-endpoint-confirm-box').hidden === false"))

        other = Configuration(dotenv, environ=clean_env())
        other.save({"api_key": key_yi, "base_url": mock_a.base_url, "model": "sensenova-u1.6-lite"})
        other_bytes = dotenv.read_bytes()
        other_stat = dotenv.stat()
        self.assertIn(key_yi.encode(), other_bytes)

        self.browser.eval(
            "(() => { window.__configPosts = []; const realFetch = window.fetch.bind(window);"
            " window.fetch = async (url, opts) => {"
            "  if (!String(url).includes('/api/config') || !opts || opts.method !== 'POST') return realFetch(url, opts);"
            "  let hasVersion = false, hasToken = false;"
            "  try { const b = JSON.parse(opts.body || '{}'); hasVersion = typeof b.config_version === 'string'; hasToken = typeof b.endpoint_confirmation_token === 'string'; } catch {}"
            "  const response = await realFetch(url, opts); let code = null;"
            "  try { code = (await response.clone().json()).error_code || null; } catch {}"
            "  window.__configPosts.push({status: response.status, error_code: code, has_version: hasVersion, has_token: hasToken});"
            "  return response; }; return true; })()"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("window.__configPosts.length >= 1", timeout=10)
        time.sleep(1.0)
        posts = self.browser.eval("window.__configPosts")
        self.assertEqual(
            posts,
            [{"status": 409, "error_code": "configVersionConflict", "has_version": True, "has_token": False}],
            "one click on the stale page must issue exactly one version-conflict request",
        )
        self.assertTrue(self.browser.eval("document.querySelector('#configuration-dialog').open === true"))
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))
        self.assertIn("重新读取", self.browser.eval("document.querySelector('#config-error').textContent"))
        self.assertEqual(dotenv.read_bytes(), other_bytes, "external credential must not be overwritten")
        self.assertEqual(dotenv.stat().st_ino, other_stat.st_ino, "config file identity must stay intact")

        self.browser.eval("document.querySelector('#reload-configuration').click(); true")
        self.browser.wait_for(
            f"document.querySelector('#config-base-url').value === {json.dumps(mock_a.base_url)}"
            " && document.querySelector('#config-error').textContent === ''",
            timeout=10,
        )
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))

        def run_task(label):
            case_id = find_case_id("generate", 0)
            body = {
                "request_id": f"browser-race-{label}", "session_id": "browser-race",
                "sample_id": case_id, "operation": "generate_image", "base_revision": 1,
                "current_prompt": f"浏览器阻断路径 {label}",
                "parameters": {"aspect_ratio": "1:1", "image_size": "2k"}, "input_images": [],
            }
            status, created = http_json(server.url + "api/generations", "POST", body)
            self.assertEqual(status, 202, created)
            deadline = time.monotonic() + 60
            task = None
            while time.monotonic() < deadline:
                _, task = http_json(server.url + f"api/tasks/{body['request_id']}")
                if task["status"] in {"succeeded", "failed", "cancelled"}:
                    break
                time.sleep(0.25)
            self.assertEqual(task["status"], "succeeded", task)

        def generation_state(label):
            a_posts, b_posts = mock_a.matching("generations"), mock_b.matching("generations")
            return len(a_posts), len(b_posts), [p["auth_matches_expected"] for p in a_posts], [p["auth_matches_expected"] for p in b_posts]

        mock_a.expected_key = key_yi
        run_task("reloaded-a")
        a_n, b_n, a_match, b_match = generation_state("reloaded-a")
        self.assertEqual((a_n, b_n), (1, 0), "reloaded config must use A with the external credential")
        self.assertTrue(all(a_match), "A must receive the externally written credential")
        self.assertEqual(b_match, [])

        before = len(self.browser.eval("window.__configPosts"))
        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(mock_b.base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true}));"
            "document.querySelector('#config-endpoint-confirm').checked = true; true"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === false", timeout=15)
        posts = self.browser.eval("window.__configPosts")[before:]
        self.assertEqual(
            [(p["status"], p["error_code"], p["has_version"], p["has_token"]) for p in posts],
            [(400, "endpointKeyConfirm", True, False), (200, None, True, True)],
            "a fresh explicit consent may confirm once for the current form version",
        )
        self.assertTrue(mock_b.base_url in dotenv.read_text(encoding="utf-8"))
        mock_b.expected_key = key_yi
        run_task("authorized-b")
        a_n, b_n, a_match, b_match = generation_state("authorized-b")
        self.assertEqual((a_n, b_n), (1, 1), "only the newly authorized task may reach B")
        self.assertEqual(b_match, [True])

        before = len(self.browser.eval("window.__configPosts"))
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(mock_a.base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true}));"
            f"document.querySelector('#config-key').value = {json.dumps(key_new)};"
            "document.querySelector('#config-key').dispatchEvent(new Event('input', {bubbles: true})); true"
        )
        self.assertTrue(self.browser.eval("document.querySelector('#config-endpoint-confirm-box').hidden === true"))
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === false", timeout=15)
        posts = self.browser.eval("window.__configPosts")[before:]
        self.assertEqual([(p["status"], p["has_version"]) for p in posts], [(200, True)],
                         "a genuinely new dedicated key switches endpoints without confirmation")
        mock_a.expected_key = key_new
        run_task("new-key-a")
        a_n, b_n, a_match, b_match = generation_state("new-key-a")
        self.assertEqual((a_n, b_n), (2, 1))
        self.assertEqual(a_match, [True, True])
        self.assertNotIn(key_new, self.browser.eval("document.body.innerText"))
        self.assertEqual(self.browser.exceptions(), [])

    def test_invalid_held_confirm_clears_consent_without_automatic_retry(self):
        dotenv = self.write_dotenv(with_key=True)
        before = dotenv.read_text(encoding="utf-8")
        server = self.start_server(dotenv)
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true}));"
            "document.querySelector('#config-endpoint-confirm').checked = true; true"
        )
        # Closing and reopening the dialog must not restore the old tick/consent.
        self.browser.eval("document.querySelector('[data-close-dialog=\"configuration-dialog\"]').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === false", timeout=10)
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))

        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true}));"
            "document.querySelector('#config-endpoint-confirm').checked = true; true"
        )
        self.browser.eval(
            "(() => { window.__posts = []; window.__corruptOnce = true;"
            " const realFetch = window.fetch.bind(window); window.fetch = async (url, opts) => {"
            "  if (!String(url).includes('/api/config') || !opts || opts.method !== 'POST') return realFetch(url, opts);"
            "  let payload = JSON.parse(opts.body || '{}'); let requestOpts = opts;"
            "  const hadToken = typeof payload.endpoint_confirmation_token === 'string';"
            "  if (hadToken && window.__corruptOnce) { window.__corruptOnce = false; payload.endpoint_confirmation_token = 'forged-token'; requestOpts = { ...opts, body: JSON.stringify(payload) }; }"
            "  const response = await realFetch(url, requestOpts); let code = null, invalid = false;"
            "  try { const data = await response.clone().json(); code = data.error_code || null; invalid = Boolean(data.error_params && data.error_params.confirmation_invalid); } catch {}"
            "  window.__posts.push({status: response.status, error_code: code, had_token: hadToken, invalid});"
            "  return response; }; return true; })()"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("window.__posts.length >= 2", timeout=10)
        time.sleep(1.0)
        posts = self.browser.eval("window.__posts")
        self.assertEqual(len(posts), 2, "an invalid held token must never trigger another auto retry")
        self.assertEqual(
            [(p["status"], p["error_code"], p["had_token"], p["invalid"]) for p in posts],
            [(400, "endpointKeyConfirm", False, False), (400, "endpointKeyConfirm", True, True)],
        )
        self.assertTrue(self.browser.eval("document.querySelector('#configuration-dialog').open === true"))
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"),
                         "invalid confirmation must clear consent")
        self.assertEqual(dotenv.read_text(encoding="utf-8"), before, "rejected confirmation must not write")

        before_retry = len(posts)
        self.browser.eval("document.querySelector('#config-endpoint-confirm').checked = true; true")
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === false", timeout=15)
        posts = self.browser.eval("window.__posts")[before_retry:]
        self.assertEqual(
            [(p["status"], p["error_code"], p["had_token"], p["invalid"]) for p in posts],
            [(400, "endpointKeyConfirm", False, False), (200, None, True, False)],
        )
        self.assertIn(self.mock.alt_base_url, dotenv.read_text(encoding="utf-8"))
        self.assertEqual(self.browser.exceptions(), [])

    def test_new_page_prompts_refresh_on_old_service_api_version(self):
        import http.server
        import threading
        import urllib.parse

        web_dir = STUDIO_DIR / "assets" / "web"

        class OldService(http.server.SimpleHTTPRequestHandler):
            extensions_map = {
                **http.server.SimpleHTTPRequestHandler.extensions_map,
                ".js": "text/javascript; charset=utf-8",
            }

            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(web_dir), **kwargs)

            def log_message(self, *args):
                pass

            def do_GET(self):
                path = urllib.parse.urlsplit(self.path).path
                if path == "/api/health":
                    body = json.dumps({
                        "service": "sn-image-studio", "api_version": 5,
                        "implementation_version": "1.2.0", "agent": {},
                        "configuration": {"configured": False, "image_ready": False, "has_key": False},
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if path == "/api/catalog":
                    body = (web_dir / "catalog-prompts.json").read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                return super().do_GET()

        old = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OldService)
        old.daemon_threads = True
        thread = threading.Thread(target=old.serve_forever, daemon=True)
        thread.start()
        try:
            self.browser.navigate(f"http://127.0.0.1:{old.server_port}/?lang=zh-CN")
            self.browser.wait_for(
                "document.querySelector('#service-note').textContent.includes('版本不兼容')", timeout=20
            )
            note = self.browser.eval("document.querySelector('#service-note').textContent")
            self.assertIn("刷新", note)
            self.assertIn("重启", note)
            self.assertFalse(self.browser.eval("document.querySelector('#configuration-dialog').open"))
        finally:
            old.shutdown()
            old.server_close()
            thread.join(5)
        self.assertEqual(self.browser.exceptions(), [])

    def test_browser_direct_generate_edit_limits_and_refresh_preview(self):
        dotenv = self.write_dotenv(with_key=True)
        server = self.start_server(dotenv)
        self.open_studio(server)
        self.browser.wait_for("document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open", timeout=20)

        gen_case = find_case_id("generate", 0)
        self.select_case_in_ui(gen_case)
        prompt = "浏览器直生测试：海边日落\n保留中文换行 \"quotes\""
        self.type_prompt_in_ui(prompt)
        self.browser.eval("document.querySelector('#generate-button').click(); true")
        self.browser.wait_for(
            "(() => { const i = document.querySelector('#result-image'); return i.src.includes('/api/assets/') && i.complete && i.naturalWidth > 0 && document.querySelector('#task-status').textContent.includes('图片已生成'); })()",
            timeout=90,
        )
        self.assertEqual(len(self.mock.matching("generations")), 1)
        self.assertEqual(len(self.mock.matching("edits")), 0)
        self.assertEqual(self.mock.matching("generations")[0]["prompt"], prompt)
        self.assertNotIn(self.key, self.browser.eval("document.body.innerText"))

        # Refresh page: result preview restores from local storage + backend without a new POST.
        first_src = self.browser.eval("document.querySelector('#result-image').src")
        self.browser.navigate(server.url + "?lang=zh-CN")
        self.browser.wait_for(
            f"document.querySelector('#result-image').src === {json.dumps(first_src)} && document.querySelector('#result-image').naturalWidth > 0",
            timeout=20,
        )
        time.sleep(1.0)
        self.assertEqual(len(self.mock.matching("generations")), 1, "refresh must not trigger another paid generation")
        shot_dir = os.environ.get("STUDIO_TEST_EVIDENCE_DIR")
        if shot_dir:
            self.browser.screenshot(Path(shot_dir) / "studio-generated-result.png")

        # Upload 5 reference images via real file input: controls disabled, limit enforced at 5.
        files5 = self.upload_files_to_disk(5)
        self.browser.set_files("#file-input", files5)
        self.browser.wait_for("document.querySelectorAll('.upload-tile').length === 5", timeout=10)
        self.assertTrue(self.browser.eval("document.querySelector('#ratio').disabled"))
        self.assertTrue(self.browser.eval("document.querySelector('#image-size').disabled"))
        self.browser.set_files("#file-input", self.upload_files_to_disk(1))
        time.sleep(0.5)
        self.assertEqual(self.browser.eval("document.querySelectorAll('.upload-tile').length"), 5)
        self.assertIn("5", self.browser.eval("document.querySelector('#toast').textContent"))

        self.mock.reset("ok")
        prev_src = self.browser.eval("document.querySelector('#result-image').src")
        self.type_prompt_in_ui("把五张参考图融合成海报，标题：春")
        self.browser.eval("document.querySelector('#generate-button').click(); true")
        self.browser.wait_for(
            f"(() => {{ const i = document.querySelector('#result-image'); return i.src !== {json.dumps(prev_src)} && i.src.includes('/api/assets/') && i.complete && i.naturalWidth > 0 && document.querySelector('#task-status').textContent.includes('图片已生成'); }})()",
            timeout=90,
        )
        self.assertEqual(len(self.mock.matching("edits")), 1)
        self.assertEqual(len(self.mock.matching("generations")), 0)
        self.assertEqual(self.mock.matching("edits")[0]["images_count"], 5)
        self.assertEqual(self.mock.matching("edits")[0]["size"], "auto")

        # Server enforces 5 even for direct fetch from browser context.
        too_many = self.browser.eval(
            "(async () => { const r = await fetch('/api/generations', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Image-Studio': '1'}, "
            f"body: JSON.stringify({{request_id: 'browser-6-img', session_id: 's-browser', sample_id: {json.dumps(gen_case)}, operation: 'generate_image', base_revision: 1, current_prompt: 'six', input_images: {json.dumps(['a','b','c','d','e','f'])}, parameters: {{aspect_ratio: 'auto', image_size: '2k'}}}})}});"
            "return {status: r.status, body: await r.json()}; })()"
        )
        self.assertEqual(too_many["status"], 400)
        self.assertEqual(too_many["body"]["error_code"], "tooManyInputImages")
        self.assertEqual(self.browser.exceptions(), [])

    def test_over_limit_restored_draft_not_truncated_and_blocks_submit(self):
        dotenv = self.write_dotenv(with_key=True)
        server = self.start_server(dotenv)
        asset_ids = []
        for i in range(7):
            status, asset = http_json(server.url + "api/assets", "POST", {
                "data_url": data_url(png_bytes((32, 32), (i * 30, 80, 120, 255))), "file_name": f"old-{i}.png",
            })
            self.assertEqual(status, 201)
            asset_ids.append(asset["asset_id"])

        case_id = find_case_id("generate", 0)
        self.open_studio(server)
        self.browser.wait_for("document.querySelectorAll('.sample-card').length > 0", timeout=20)
        saved = {
            "sessionId": "sess-restore-over", "selected": case_id, "displayed": case_id,
            "drafts": {}, "ratio": "auto", "imageSize": "2k", "viewed": [], "lastTask": None,
            "imageResults": {},
            "uploads": [
                {"assetId": aid, "role": "", "roleIsDefault": True,
                 "file": {"name": f"old-{i}.png", "type": "image/png", "size": 100}}
                for i, aid in enumerate(asset_ids)
            ],
        }
        self.browser.eval(
            f"localStorage.setItem({json.dumps(STORAGE_KEY)}, {json.dumps(json.dumps(saved, ensure_ascii=False))}); true"
        )
        self.browser.navigate(server.url + "?lang=zh-CN")
        self.browser.wait_for("document.querySelectorAll('.upload-tile').length === 7", timeout=20)
        self.assertTrue(self.browser.eval("document.querySelector('#upload-limit-note').hidden === false"))
        note = self.browser.eval("document.querySelector('#upload-limit-note').textContent")
        self.assertIn("7", note)
        self.assertIn("5", note)

        self.mock.reset("ok")
        self.browser.eval("document.querySelector('#generate-button').click(); true")
        time.sleep(1.5)
        self.assertEqual(len(self.mock.requests), 0, "over-limit restored draft must never reach the model API")
        self.assertIn("5", self.browser.eval("document.querySelector('#toast').textContent"))

        # Remove two tiles -> 5 remain, limit note hides, submission unblocked (upload count reaches <=5).
        for _ in range(2):
            self.browser.eval(
                "(() => { const t = document.querySelectorAll('.upload-tile')[0]; const btns = t.querySelectorAll('.mini-button'); btns[btns.length - 1].click(); return true; })()"
            )
            time.sleep(0.2)
        self.assertEqual(self.browser.eval("document.querySelectorAll('.upload-tile').length"), 5)
        self.assertTrue(self.browser.eval("document.querySelector('#upload-limit-note').hidden === true"))

    def test_browser_error_messages_for_401_and_503_and_log_redaction(self):
        dotenv = self.write_dotenv(with_key=True)
        server = self.start_server(dotenv)
        self.open_studio(server)
        self.browser.wait_for("document.querySelectorAll('.sample-card').length > 0", timeout=20)
        self.browser.wait_for("document.querySelector('#service-note').textContent.includes('已配置')", timeout=20)
        case_id = find_case_id("generate", 0)

        for mode in ("err401", "err503"):
            self.mock.reset(mode)
            self.select_case_in_ui(case_id)
            self.type_prompt_in_ui(f"触发模拟错误 {mode}")
            self.browser.eval("document.querySelector('#generate-button').click(); true")
            self.browser.wait_for("document.querySelector('#task-status').textContent.includes('生成失败')", timeout=60)
            status_text = self.task_status_text()
            if mode == "err401":
                self.assertIn("授权", status_text)
            else:
                self.assertIn("503", status_text)
            self.assertEqual(len(self.mock.requests), 1, f"{mode} must make one POST from browser flow")
            self.assertNotIn(self.key, self.browser.eval("document.body.innerText"))
            self.assertNotIn(self.key, self.browser.eval("JSON.stringify(Object.values(localStorage))"))
            self.assertNotIn(self.key, server.log_text())

        for task_json in (self.root / "data" / "tasks").glob("*/task.json"):
            self.assertNotIn(self.key, task_json.read_text(encoding="utf-8"))
        self.assertEqual(self.browser.exceptions(), [])

    def test_delayed_first_confirmation_after_close_never_retries_or_saves(self):
        dotenv = self.write_dotenv(with_key=True)
        server = self.start_server(dotenv)
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        before = dotenv.read_text(encoding="utf-8")
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true}));"
            "document.querySelector('#config-endpoint-confirm').checked = true; true"
        )
        self.browser.eval(
            "(() => { window.__configRequests = []; window.__firstResponseReady = false;"
            " const realFetch = window.fetch.bind(window); let delayOnce = true;"
            " window.fetch = async (url, opts) => {"
            "  if (!(String(url).includes('/api/config') && opts && opts.method === 'POST')) return realFetch(url, opts);"
            "  let body = {}; try { body = JSON.parse(opts.body || '{}'); } catch {}"
            "  window.__configRequests.push({has_token: typeof body.endpoint_confirmation_token === 'string'});"
            "  const response = await realFetch(url, opts);"
            "  window.__firstResponseReady = true;"
            "  if (delayOnce) { delayOnce = false; await new Promise(resolve => setTimeout(resolve, 1200)); }"
            "  return response; }; return true; })()"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("window.__firstResponseReady === true", timeout=10)
        self.browser.eval("document.querySelector('#configuration-dialog').close(); true")
        time.sleep(1.8)
        self.assertEqual(self.browser.eval("window.__configRequests.length"), 1,
                         "a delayed confirmation response after close must not trigger a retry")
        self.assertEqual(dotenv.read_text(encoding="utf-8"), before)
        self.assertFalse(self.browser.eval("document.querySelector('#configuration-dialog').open"))
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))
        self.assertEqual(self.browser.exceptions(), [])

    def test_delayed_reload_never_overwrites_newer_input(self):
        dotenv = self.write_dotenv(with_key=True)
        server = self.start_server(dotenv)
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        before = dotenv.read_text(encoding="utf-8")
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.browser.eval(
            "(() => { window.__reloadResponseReady = false; const realFetch = window.fetch.bind(window);"
            " let delayOnce = true; window.fetch = async (url, opts) => {"
            "  const isGet = String(url).includes('/api/config') && (!opts || !opts.method || opts.method === 'GET');"
            "  if (!isGet) return realFetch(url, opts);"
            "  const response = await realFetch(url, opts); window.__reloadResponseReady = true;"
            "  if (delayOnce) { delayOnce = false; await new Promise(resolve => setTimeout(resolve, 1200)); }"
            "  return response; }; return true; })()"
        )
        self.browser.eval("document.querySelector('#reload-configuration').click(); true")
        self.browser.wait_for("window.__reloadResponseReady === true", timeout=10)
        self.assertTrue(self.browser.eval("document.querySelector('#save-configuration').disabled"))
        newer_url = "http://127.0.0.1:65530/v9"
        newer_key = fake_key()
        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(newer_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true}));"
            f"document.querySelector('#config-key').value = {json.dumps(newer_key)};"
            "document.querySelector('#config-key').dispatchEvent(new Event('input', {bubbles: true})); true"
        )
        time.sleep(1.8)
        self.assertEqual(self.browser.eval("document.querySelector('#config-base-url').value"), newer_url,
                         "a late reload response must not overwrite newer address input")
        self.assertEqual(self.browser.eval("document.querySelector('#config-key').value"), newer_key,
                         "a late reload response must not clear newer key input")
        self.assertEqual(dotenv.read_text(encoding="utf-8"), before)
        self.assertEqual(self.browser.exceptions(), [])

    def test_process_override_cannot_rebind_persistent_browser_credential(self):
        key_b = fake_key()
        dotenv = self.root / ".env"
        dotenv.write_text(
            "# preserved process-view fixture\n"
            f"SN_IMAGE_GEN_API_KEY={self.key}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
            encoding="utf-8",
        )
        server = self.start_server(dotenv, extra_env={
            "SN_IMAGE_GEN_API_KEY": key_b,
            "SN_IMAGE_GEN_BASE_URL": self.mock.alt_base_url,
        })
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        before = dotenv.read_text(encoding="utf-8")
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.assertEqual(self.browser.eval("document.querySelector('#config-base-url').value"), self.mock.alt_base_url)
        self.browser.eval(
            "(() => { window.__posts = []; const realFetch = window.fetch.bind(window);"
            " window.fetch = async (url, opts) => {"
            "  const response = await realFetch(url, opts);"
            "  if (String(url).includes('/api/config') && opts && opts.method === 'POST') {"
            "   let code = null; try { code = (await response.clone().json()).error_code || null; } catch {}"
            "   window.__posts.push({status: response.status, code});"
            "  } return response; }; return true; })()"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("window.__posts.length >= 1", timeout=10)
        posts = self.browser.eval("window.__posts")
        self.assertEqual(posts[0]["status"], 400, posts)
        self.assertEqual(dotenv.read_text(encoding="utf-8"), before,
                         "process overrides must not silently rewrite the persisted credential endpoint")
        self.assertTrue(self.browser.eval("document.querySelector('#configuration-dialog').open"))
        self.assertEqual(self.browser.exceptions(), [])

    def test_single_base_override_browser_requires_confirmation_for_file_key(self):
        dotenv = self.root / ".env"
        dotenv.write_text(
            "# persisted key fixture\n"
            f"SN_IMAGE_GEN_API_KEY={self.key}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
            encoding="utf-8",
        )
        server = self.start_server(dotenv, extra_env={
            "SN_IMAGE_GEN_BASE_URL": self.mock.alt_base_url,
        })
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        before = dotenv.read_text(encoding="utf-8")
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.assertEqual(self.browser.eval("document.querySelector('#config-base-url').value"), self.mock.alt_base_url)
        self.browser.eval(
            "(() => { window.__posts = []; const realFetch = window.fetch.bind(window);"
            " window.fetch = async (url, opts) => {"
            "  const response = await realFetch(url, opts);"
            "  if (String(url).includes('/api/config') && opts && opts.method === 'POST') {"
            "   let code = null; try { code = (await response.clone().json()).error_code || null; } catch {}"
            "   window.__posts.push({status: response.status, code});"
            "  } return response; }; return true; })()"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("window.__posts.length >= 1", timeout=10)
        first = self.browser.eval("window.__posts")
        self.assertEqual(first[0], {"status": 400, "code": "endpointKeyConfirm"}, first)
        self.assertEqual(dotenv.read_text(encoding="utf-8"), before)
        self.assertTrue(self.browser.eval("document.querySelector('#configuration-dialog').open"))
        self.assertTrue(
            self.browser.eval("document.querySelector('#config-endpoint-confirm-box').hidden === false"),
            "persisted credential endpoint change must show the explicit consent control",
        )
        self.browser.eval(
            "document.querySelector('#config-endpoint-confirm').checked = true;"
            "document.querySelector('#save-configuration').click(); true"
        )
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === false", timeout=15)
        text = dotenv.read_text(encoding="utf-8")
        self.assertIn(self.mock.alt_base_url, text)
        self.assertIn(f"SN_IMAGE_GEN_API_KEY={self.key}", text)
        resolved = Configuration(dotenv, environ=clean_env()).resolve()
        self.assertEqual(resolved["base_url"], self.mock.alt_base_url)
        self.assertEqual(resolved["api_key"], self.key)
        self.assertEqual(self.browser.exceptions(), [])

    def test_rapid_close_reopen_keeps_new_consent_after_late_close_event(self):
        dotenv = self.write_dotenv(with_key=True)
        server = self.start_server(dotenv)
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        alt_url = json.dumps(self.mock.alt_base_url)
        raw_state = self.browser.eval(
            "(async () => {"
            " const dialog = document.querySelector('#configuration-dialog');"
            " const events = [];"
            " dialog.addEventListener('close', () => events.push('close'), {once: true});"
            " dialog.close(); events.push('close-requested');"
            " document.querySelector('#model-settings').click(); events.push('reopened');"
            f" const input = document.querySelector('#config-base-url'); input.value = {alt_url};"
            " input.dispatchEvent(new Event('input', {bubbles: true}));"
            " document.querySelector('#config-endpoint-confirm').checked = true; events.push('ticked');"
            " await new Promise(resolve => setTimeout(resolve, 80));"
            " return JSON.stringify({open: dialog.open,"
            " checked: document.querySelector('#config-endpoint-confirm').checked, events});"
            "})()"
        )
        state = json.loads(raw_state)
        self.assertTrue(state["open"])
        self.assertIn("close", state["events"], "the browser must dispatch the old close event")
        self.assertGreater(
            state["events"].index("close"), state["events"].index("reopened"),
            f"expected the old close event after reopen: {state['events']}",
        )
        self.assertTrue(state["checked"], "a stale close event must not clear the reopened form's consent")
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === false", timeout=15)
        self.assertIn(self.mock.alt_base_url, dotenv.read_text(encoding="utf-8"))
        self.assertEqual(self.browser.exceptions(), [])

    def test_awaited_close_invalidates_old_session_before_reopen(self):
        dotenv = self.write_dotenv(with_key=True)
        server = self.start_server(dotenv)
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        before = dotenv.read_text(encoding="utf-8")
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true}));"
            "document.querySelector('#config-endpoint-confirm').checked = true; true"
        )
        self.browser.eval(
            "(() => { window.__oldSessionPosts = []; const realFetch = window.fetch.bind(window);"
            " let delayOnce = true; window.fetch = async (url, opts) => {"
            "  if (!(String(url).includes('/api/config') && opts && opts.method === 'POST')) return realFetch(url, opts);"
            "  window.__oldSessionPosts.push(true);"
            "  const response = await realFetch(url, opts);"
            "  if (delayOnce) { delayOnce = false; await new Promise(resolve => setTimeout(resolve, 1200)); }"
            "  return response; }; return true; })()"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("window.__oldSessionPosts.length === 1", timeout=10)
        raw_closed = self.browser.eval(
            "(async () => { const dialog = document.querySelector('#configuration-dialog');"
            " const closed = new Promise(resolve => dialog.addEventListener('close', resolve, {once: true}));"
            " dialog.close(); await closed;"
            " return JSON.stringify({open: dialog.open, checked:"
            " document.querySelector('#config-endpoint-confirm').checked}); })()"
        )
        closed_state = json.loads(raw_closed)
        self.assertFalse(closed_state["open"])
        self.assertFalse(closed_state["checked"], "completed close must clear old consent")
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        newer_url = "http://127.0.0.1:65531/v9"
        newer_key = fake_key()
        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(newer_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true}));"
            f"document.querySelector('#config-key').value = {json.dumps(newer_key)};"
            "document.querySelector('#config-key').dispatchEvent(new Event('input', {bubbles: true})); true"
        )
        time.sleep(1.6)
        self.assertEqual(self.browser.eval("window.__oldSessionPosts.length"), 1,
                         "an old response after close/reopen must never trigger a retry")
        self.assertEqual(self.browser.eval("document.querySelector('#config-base-url').value"), newer_url)
        self.assertEqual(self.browser.eval("document.querySelector('#config-key').value"), newer_key)
        self.assertTrue(self.browser.eval("document.querySelector('#configuration-dialog').open"))
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))
        self.assertEqual(dotenv.read_text(encoding="utf-8"), before)
        self.assertEqual(self.browser.exceptions(), [])

    def start_discovered_server(self, cwd, extra_env=None):
        env = clean_env(NO_PROXY="127.0.0.1,localhost", **(extra_env or {}))
        server = StudioServerProcess(self.root / "data", None, env, cwd=cwd)
        self.addCleanup(server.close)
        return server

    def test_parent_inherited_refilled_key_browser_requires_confirmation_before_child_created(self):
        parent = self.root / "父 浏览器"
        child = parent / "子 目录"
        child.mkdir(parents=True)
        parent_env = parent / ".env"
        parent_env.write_text(
            "# parent comment must not be copied\n"
            f"SN_IMAGE_GEN_API_KEY={self.key}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n"
            "PARENT_ONLY_KEEP=keep\n",
            encoding="utf-8",
        )
        parent_before = parent_env.read_bytes()
        server = self.start_discovered_server(child, extra_env={
            "SN_IMAGE_GEN_BASE_URL": self.mock.alt_base_url,
        })
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.assertEqual(self.browser.eval("document.querySelector('#config-base-url').value"), self.mock.alt_base_url)
        self.browser.eval(
            f"document.querySelector('#config-key').value = {json.dumps(self.key)};"
            "document.querySelector('#config-key').dispatchEvent(new Event('input', {bubbles: true})); true"
        )
        self.browser.eval(
            "(() => { window.__r7Posts = []; const realFetch = window.fetch.bind(window);"
            " window.fetch = async (url, opts) => {"
            "  const response = await realFetch(url, opts);"
            "  if (String(url).includes('/api/config') && opts && opts.method === 'POST') {"
            "   let code = null; try { code = (await response.clone().json()).error_code || null; } catch {}"
            "   window.__r7Posts.push({status: response.status, code});"
            "  } return response; }; return true; })()"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("window.__r7Posts.length >= 1", timeout=15)
        first = self.browser.eval("window.__r7Posts")
        self.assertEqual(first[0], {"status": 400, "code": "endpointKeyConfirm"}, first)
        self.assertFalse((child / ".env").exists(), "unconfirmed parent reuse must not create the child file")
        self.assertEqual(parent_env.read_bytes(), parent_before)
        self.assertTrue(self.browser.eval("document.querySelector('#configuration-dialog').open"))
        self.assertFalse(
            self.browser.eval("document.querySelector('#config-endpoint-confirm-box').hidden"),
            "the confirmation control must be shown before creating the child file",
        )
        self.browser.eval(
            "document.querySelector('#config-endpoint-confirm').checked = true;"
            "document.querySelector('#save-configuration').click(); true"
        )
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === false", timeout=15)
        self.assertEqual(parent_env.read_bytes(), parent_before)
        child_text = (child / ".env").read_text(encoding="utf-8")
        self.assertNotIn("PARENT_ONLY_KEEP", child_text)
        self.assertNotIn("parent comment", child_text)
        resolved = Configuration(child / ".env", environ=clean_env()).resolve()
        self.assertEqual((resolved["base_url"], resolved["api_key"]), (self.mock.alt_base_url, self.key))
        self.assertEqual(self.browser.exceptions(), [])

    def test_long_term_project_alias_blank_save_browser_is_conflict_and_keeps_file(self):
        dotenv = self.root / ".env"
        dotenv.write_text(
            "# long-term project alias\n"
            "SN_IMAGE_GEN_API_KEY=${R7_PROJECT_IMAGE_KEY}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
            encoding="utf-8",
        )
        before = dotenv.read_bytes()
        server = self.start_server(dotenv, extra_env={
            "R7_PROJECT_IMAGE_KEY": self.key,
            "SN_IMAGE_GEN_API_KEY": fake_key(),
            "SN_IMAGE_GEN_BASE_URL": self.mock.alt_base_url,
        })
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.assertEqual(self.browser.eval("document.querySelector('#config-base-url').value"), self.mock.alt_base_url)
        self.assertEqual(self.browser.eval("document.querySelector('#config-key').value"), "")
        self.browser.eval(
            "(() => { window.__r7Conflict = []; const realFetch = window.fetch.bind(window);"
            " window.fetch = async (url, opts) => {"
            "  const response = await realFetch(url, opts);"
            "  if (String(url).includes('/api/config') && opts && opts.method === 'POST') {"
            "   let code = null; try { code = (await response.clone().json()).error_code || null; } catch {}"
            "   window.__r7Conflict.push({status: response.status, code});"
            "  } return response; }; return true; })()"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("window.__r7Conflict.length >= 1", timeout=15)
        posts = self.browser.eval("window.__r7Conflict")
        self.assertEqual(posts[0], {"status": 400, "code": "configCredentialConflict"}, posts)
        self.assertEqual(dotenv.read_bytes(), before)
        self.assertTrue(self.browser.eval("document.querySelector('#configuration-dialog').open"))
        self.assertTrue(self.browser.eval("document.querySelector('#config-error').textContent.trim().length > 0"))
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))
        self.assertEqual(self.browser.exceptions(), [])

    def test_parent_long_term_shared_projection_switch_browser_is_conflict(self):
        parent = self.root / "父 长期共享"
        child = parent / "子 目录"
        child.mkdir(parents=True)
        parent_env = parent / ".env"
        parent_env.write_text(
            "# r8 parent comment\n"
            f"SN_IMAGE_GEN_API_KEY={self.key}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n"
            "R8_PARENT_ONLY=keep\n",
            encoding="utf-8",
        )
        parent_before = parent_env.read_bytes()
        server = self.start_discovered_server(child, extra_env={
            "SENSENOVA_API_KEY": fake_key(),
            "SN_IMAGE_GEN_API_KEY": fake_key(),
            "SN_IMAGE_GEN_BASE_URL": self.mock.alt_base_url,
        })
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.assertEqual(self.browser.eval("document.querySelector('#config-base-url').value"), self.mock.alt_base_url)
        self.assertEqual(self.browser.eval("document.querySelector('#config-key').value"), "")
        self.browser.eval(
            "(() => { window.__r8Conflict = []; const realFetch = window.fetch.bind(window);"
            " window.fetch = async (url, opts) => {"
            "  const response = await realFetch(url, opts);"
            "  if (String(url).includes('/api/config') && opts && opts.method === 'POST') {"
            "   let code = null; try { code = (await response.clone().json()).error_code || null; } catch {}"
            "   window.__r8Conflict.push({status: response.status, code});"
            "  } return response; }; return true; })()"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("window.__r8Conflict.length >= 1", timeout=15)
        posts = self.browser.eval("window.__r8Conflict")
        self.assertEqual(posts[0], {"status": 400, "code": "configCredentialConflict"}, posts)
        self.assertFalse((child / ".env").exists())
        self.assertEqual(parent_env.read_bytes(), parent_before)
        self.assertTrue(self.browser.eval("document.querySelector('#configuration-dialog').open"))
        self.assertTrue(self.browser.eval("document.querySelector('#config-error').textContent.trim().length > 0"))
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))
        self.assertEqual(self.browser.exceptions(), [])

    def test_explicit_new_key_empty_dedicated_shared_override_browser_is_conflict(self):
        mock_b = MockImageServer(expected_key=self.key)
        self.addCleanup(mock_b.close)
        key_b = fake_key()
        dotenv = self.root / ".env"
        dotenv.write_text(
            "# r9 explicit new key destination\n"
            f"SN_IMAGE_GEN_API_KEY={self.key}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
            f"SN_BASE_URL={self.mock.base_url}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
            encoding="utf-8",
        )
        before = dotenv.read_bytes()
        server = self.start_server(dotenv, extra_env={
            "SN_IMAGE_GEN_BASE_URL": "",
            "SN_BASE_URL": mock_b.base_url,
        })
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.assertEqual(self.browser.eval("document.querySelector('#config-base-url').value"), mock_b.base_url)
        self.browser.eval(
            f"document.querySelector('#config-key').value = {json.dumps(key_b)};"
            "document.querySelector('#config-key').dispatchEvent(new Event('input', {bubbles: true})); true"
        )
        self.browser.eval(
            "(() => { window.__r9Conflict = []; const realFetch = window.fetch.bind(window);"
            " window.fetch = async (url, opts) => {"
            "  const response = await realFetch(url, opts);"
            "  if (String(url).includes('/api/config') && opts && opts.method === 'POST') {"
            "   let code = null; try { code = (await response.clone().json()).error_code || null; } catch {}"
            "   window.__r9Conflict.push({status: response.status, code});"
            "  } return response; }; return true; })()"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("window.__r9Conflict.length >= 1", timeout=15)
        posts = self.browser.eval("window.__r9Conflict")
        self.assertEqual(posts[0], {"status": 400, "code": "configCredentialConflict"}, posts)
        self.assertEqual(dotenv.read_bytes(), before)
        self.assertTrue(self.browser.eval("document.querySelector('#configuration-dialog').open"))
        error_text = self.browser.eval("document.querySelector('#config-error').textContent.trim()")
        self.assertTrue(error_text)
        self.assertNotIn(key_b, error_text)
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))
        self.assertEqual(self.browser.exceptions(), [])

    def _assert_r10_browser_save_conflict(self, dotenv, server, entered_key, label):
        before = dotenv.read_bytes()
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.browser.eval(
            f"document.querySelector('#config-key').value = {json.dumps(entered_key)};"
            "document.querySelector('#config-key').dispatchEvent(new Event('input', {bubbles: true})); true"
        )
        self.browser.eval(
            f"(() => {{ window.{label} = []; const realFetch = window.fetch.bind(window);"
            " window.fetch = async (url, opts) => {"
            "  const response = await realFetch(url, opts);"
            "  if (String(url).includes('/api/config') && opts && opts.method === 'POST') {"
            "   let code = null; try { code = (await response.clone().json()).error_code || null; } catch {}"
            f"   window.{label}.push({{status: response.status, code}});"
            "  } return response; }; return true; })()"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for(f"window.{label}.length >= 1", timeout=15)
        posts = self.browser.eval(f"window.{label}")
        self.assertEqual(posts[0], {"status": 400, "code": "configCredentialConflict"}, posts)
        self.assertEqual(dotenv.read_bytes(), before)
        self.assertTrue(self.browser.eval("document.querySelector('#configuration-dialog').open"))
        error_text = self.browser.eval("document.querySelector('#config-error').textContent.trim()")
        self.assertTrue(error_text)
        self.assertNotIn(entered_key, error_text)
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))
        self.assertEqual(self.browser.exceptions(), [])

    def test_r10_sample_one_cross_env_browser_conflict(self):
        mock_b = MockImageServer(expected_key=self.key)
        self.addCleanup(mock_b.close)
        old_key, new_key = fake_key(), fake_key()
        dotenv = self.root / ".env"
        dotenv.write_text(
            "# r10 sample one\n"
            f"SENSENOVA_API_KEY={new_key}\n"
            f"SN_BASE_URL={self.mock.base_url}\n"
            f"SN_IMAGE_GEN_BASE_URL={mock_b.base_url}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
            encoding="utf-8",
        )
        server = self.start_server(dotenv, extra_env={
            "SENSENOVA_API_KEY": old_key,
            "SN_IMAGE_GEN_BASE_URL": "",
            "SN_BASE_URL": mock_b.base_url,
        })
        self._assert_r10_browser_save_conflict(dotenv, server, new_key, "__r10S1Conflict")

    def test_r10_sample_two_cross_env_browser_conflict(self):
        mock_b = MockImageServer(expected_key=self.key)
        self.addCleanup(mock_b.close)
        old_key, new_key = fake_key(), fake_key()
        dotenv = self.root / ".env"
        dotenv.write_text(
            "# r10 sample two\n"
            f"SN_IMAGE_GEN_API_KEY=${{SN_IMAGE_GEN_BASE_URL:-{new_key}}}\n"
            f"SENSENOVA_API_KEY={old_key}\n"
            f"SN_BASE_URL={self.mock.base_url}\n"
            f"SN_IMAGE_GEN_BASE_URL={mock_b.base_url}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
            encoding="utf-8",
        )
        server = self.start_server(dotenv, extra_env={
            "SN_IMAGE_GEN_BASE_URL": "",
            "SN_BASE_URL": mock_b.base_url,
        })
        self._assert_r10_browser_save_conflict(dotenv, server, new_key, "__r10S2Conflict")

    def _r12_start_server(self, label, dotenv, extra_env):
        env = clean_env(
            STUDIO_PYTHON=sys.executable,
            NO_PROXY="127.0.0.1,localhost",
            **(extra_env or {}),
        )
        server = StudioServerProcess(self.root / f"r12-data-{label}", dotenv, env, language="zh-CN")
        self.addCleanup(server.close)
        return server

    def _r12_run_generation(self, server, label):
        case_id = find_case_id("generate", 0)
        body = {
            "request_id": f"r12-{label}-{time.time_ns()}",
            "session_id": f"r12-session-{label}",
            "sample_id": case_id,
            "operation": "generate_image",
            "base_revision": 1,
            "current_prompt": f"浏览器授权 {label}",
            "parameters": {"aspect_ratio": "1:1", "image_size": "2k"},
            "input_images": [],
        }
        status, created = http_json(server.url + "api/generations", "POST", body, timeout=30)
        self.assertEqual(status, 202, created)
        deadline = time.monotonic() + 60
        task = None
        while time.monotonic() < deadline:
            _, task = http_json(server.url + f"api/tasks/{body['request_id']}", timeout=15)
            if task.get("status") in {"succeeded", "failed", "cancelled"}:
                break
            time.sleep(0.25)
        self.assertEqual(task and task.get("status"), "succeeded", task)

    def _run_r12_auth_prompt_sample(self, label, file_text, extra_env, expected_source, key_a, key_b,
                                    *, language="zh-CN", current="SENSENOVA_API_KEY"):
        mock_b = MockImageServer(expected_key=key_a)
        self.addCleanup(mock_b.close)
        mock_b.delay = self.mock.delay = 0.0
        self.mock.reset("ok")
        mock_b.reset("ok")
        self.mock.expected_key = key_b
        dotenv = self.root / f"r12-{label}.env"
        dotenv.write_text(file_text, encoding="utf-8")
        before = dotenv.read_bytes()
        server = self._r12_start_server(label, dotenv, extra_env)
        self.open_studio(server, query=f"?lang={language}")
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        current_source = self.browser.eval("document.querySelector('#config-source').textContent")
        self.assertIn("凭据来源" if language == "zh-CN" else "Current effective credential", current_source)
        self.assertIn(current, current_source)
        if current in extra_env:
            self.assertIn(f"进程环境变量 {current}", current_source)
        else:
            self.assertIn(f"the {current} entry in the local config file", current_source)
        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(mock_b.base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true}));"
            f"document.querySelector('#config-key').value = {json.dumps(key_a)};"
            "document.querySelector('#config-key').dispatchEvent(new Event('input', {bubbles: true})); true"
        )
        self.assertTrue(self.browser.eval("document.querySelector('#config-key').value") == key_a)
        self.assertTrue(self.browser.eval("document.querySelector('#config-endpoint-confirm-box').hidden"))
        self.browser.eval(
            "(() => { window.__r12Posts = []; const realFetch = window.fetch.bind(window);"
            " window.fetch = async (url, opts) => {"
            "  const response = await realFetch(url, opts);"
            "  if (String(url).includes('/api/config') && opts && opts.method === 'POST') {"
            "   let body = {}, data = null;"
            "   try { body = JSON.parse(opts.body || '{}'); } catch {}"
            "   try { data = await response.clone().json(); } catch {}"
            "   window.__r12Posts.push({status: response.status,"
            "    code: data && data.error_code || null,"
            "    has_token: typeof body.endpoint_confirmation_token === 'string',"
            "    params: data && data.error_params || null});"
            "  } return response; }; return true; })()"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for(
            "window.__r12Posts.length === 1"
            " && document.querySelector('#config-endpoint-confirm-box').hidden === false"
            " && document.querySelector('#config-endpoint-note').textContent.trim().length > 0",
            timeout=15,
        )
        posts = self.browser.eval("window.__r12Posts")
        first = posts[0]
        self.assertEqual(
            (first["status"], first["code"], first["has_token"]),
            (400, "endpointKeyConfirm", False),
        )
        params = first["params"] or {}
        self.assertEqual(
            params.get("authorization"),
            {"source": expected_source, "origin": "file"},
        )
        self.assertLessEqual(
            set(params),
            {"confirmation_token", "confirmation_expires_seconds", "authorization", "key_action"},
        )
        self.assertEqual(params["key_action"], "refill")
        runtime = json.loads((server.data_dir / "serve-runtime.json").read_text(encoding="utf-8"))
        launch_token = runtime.get("launch_token")
        self.assertTrue(launch_token)
        serialized_params = json.dumps(params, ensure_ascii=False)
        for secret in (key_a, key_b, launch_token):
            self.assertFalse(secret in serialized_params, "unexpected secret in confirmation metadata")
        note = self.browser.eval("document.querySelector('#config-endpoint-note').textContent")
        expected = (
            f"本次填写的 Key 与本地配置文件中的 {expected_source} 相同。确认后，该 Key 将用于新地址。"
            if language == "zh-CN" else
            f"The key you entered matches the {expected_source} entry in the local config file. "
            "Confirm to use this key at the new address."
        )
        self.assertFalse(any(secret in note for secret in (key_a, key_b, launch_token)))
        self.assertEqual(note, expected)
        self.assertIn(current, self.browser.eval("document.querySelector('#config-source').textContent"))
        self.assertTrue(self.browser.eval("document.querySelector('#config-key').value") == key_a)
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))
        self.assertEqual(dotenv.read_bytes(), before)
        self.browser.eval(
            "document.querySelector('#config-endpoint-confirm').checked = true;"
            "document.querySelector('#save-configuration').click(); true"
        )
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === false", timeout=15)
        posts = self.browser.eval("window.__r12Posts")
        self.assertEqual(len(posts), 2)
        self.assertEqual(
            (posts[1]["status"], posts[1]["code"], posts[1]["has_token"]),
            (200, None, True),
        )
        saved_text = dotenv.read_text(encoding="utf-8")
        self.assertTrue(mock_b.base_url in saved_text)
        self.assertTrue(key_a in saved_text)
        self.assertEqual(self.browser.exceptions(), [])
        server.close()
        self.mock.expected_key = key_b
        mock_b.expected_key = key_a
        restarted = self._r12_start_server(label + "-restart", dotenv, extra_env)
        self.mock.reset("ok")
        mock_b.reset("ok")
        self._r12_run_generation(restarted, label)
        a_posts = self.mock.matching("generations")
        b_posts = mock_b.matching("generations")
        self.assertEqual(len(a_posts), 0, "authorized migration must not contact the old endpoint")
        self.assertEqual(len(b_posts), 1)
        self.assertTrue(b_posts[0]["has_bearer"])
        self.assertTrue(b_posts[0]["auth_matches_expected"],
                        "the restarted Runner must send the authorized file credential")
        restarted.close()
        self.assertEqual(self.browser.exceptions(), [])

    def test_r12_browser_auth_prompt_samples_match_auth_view_and_runner(self):
        key_a, key_b = fake_key(), fake_key()
        base_a = self.mock.base_url
        cases = [
            (
                "legacy-shared-current",
                f"SN_API_KEY={key_a}\nSN_IMAGE_GEN_BASE_URL={base_a}\n"
                "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
                {"SENSENOVA_API_KEY": key_b},
                "SN_API_KEY",
            ),
            (
                "variable-empty-project-shared-current",
                f"SN_IMAGE_GEN_API_KEY=${{PROJECT_KEY:-{key_a}}}\n"
                f"SN_IMAGE_GEN_BASE_URL={base_a}\nSN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
                {"PROJECT_KEY": "", "SENSENOVA_API_KEY": key_b},
                "SN_IMAGE_GEN_API_KEY",
            ),
        ]
        for label, file_text, extra_env, expected_source in cases:
            with self.subTest(label=label):
                self.browser.exceptions()
                self._run_r12_auth_prompt_sample(
                    label, file_text, extra_env, expected_source, key_a, key_b,
                )

    def test_refill_same_source_and_same_name_different_origin(self):
        a, b = fake_key(), fake_key()
        for name, env, lang in (
            ("SN_IMAGE_GEN_API_KEY", {}, "en"),
            ("SENSENOVA_API_KEY", {"SENSENOVA_API_KEY": b}, "zh-CN"),
        ):
            with self.subTest(name=name):
                self._run_r12_auth_prompt_sample(
                    lang, f"{name}={a}\nSN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
                    "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
                    env, name, a, b, language=lang, current=name,
                )

    def test_reload_excluded_during_both_confirmation_posts(self):
        for scenario in ("save", "reopen", "edit"):
            with self.subTest(scenario=scenario):
                self._check_pending_save(scenario)

    def _check_pending_save(self, scenario):
        server = self.start_server(self.write_dotenv())
        self.open_studio(server)
        self.browser.eval(
            "document.querySelector('#model-settings').click();"
            f"document.querySelector('#config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input',{bubbles:true}));"
            "window.pending = []; window.reads = 0;"
            "const original = window.fetch.bind(window);"
            "window.fetch = async (url, options) => {"
            " if (!String(url).includes('/api/config')) return original(url, options);"
            " if (options?.method !== 'POST') { window.reads++; return original(url, options); }"
            " const response = await original(url, options);"
            " await new Promise(resolve => window.pending.push(resolve)); return response;"
            "};document.querySelector('#config-endpoint-confirm').click();"
            "document.querySelector('#save-configuration').click();true"
        )
        for index in (0, 1):
            self.browser.wait_for(f"window.pending.length === {index + 1}")
            if index == 1 and scenario == "reopen":
                self.browser.eval("document.querySelector('#configuration-dialog').close();"
                                  "document.querySelector('#model-settings').click();true")
            if index == 1 and scenario == "edit":
                self.browser.eval("document.querySelector('#config-base-url').value += '/draft';"
                                  "document.querySelector('#config-base-url').dispatchEvent(new Event('input'));true")
            self.browser.eval("document.querySelector('#reload-configuration').click();true")
            self.assertEqual(self.browser.eval("window.reads"), 0)
            self.browser.eval(f"window.pending[{index}]();true")
        self.browser.wait_for("!document.querySelector('#save-configuration').disabled")
        if scenario == "save":
            self.assertFalse(self.browser.eval("document.querySelector('#configuration-dialog').open"))
            self.browser.eval("document.querySelector('#model-settings').click();true")
        elif scenario == "edit":
            self.assertTrue(self.browser.eval("document.querySelector('#config-base-url').value.endsWith('/draft')"))
            self.assertIn("尚未保存", self.browser.eval("document.querySelector('#config-error').textContent"))
            self.browser.eval("document.querySelector('#reload-configuration').click();true")
            self.browser.wait_for("!document.querySelector('#reload-configuration').disabled")
        self.assertTrue(self.browser.eval("document.querySelector('#configuration-dialog').open"))
        self.assertEqual(self.browser.eval("document.querySelector('#config-base-url').value"),
                         self.mock.alt_base_url)
        self.assertEqual(http_json(server.url + "api/config")[1]["base_url"], self.mock.alt_base_url)
        server.close()

    def test_failed_reload_discards_consent_and_unlocks_the_form(self):
        path = self.write_dotenv()
        before = path.read_bytes()
        self.open_studio(self.start_server(path))
        self.browser.eval(
            "document.querySelector('#model-settings').click();"
            f"document.querySelector('#config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input'));"
            "document.querySelector('#config-endpoint-confirm').click();"
            "const original = window.fetch.bind(window);"
            "window.fetch = async () => { window.fetch = original; throw new Error('offline'); };"
            "document.querySelector('#reload-configuration').click();true"
        )
        self.browser.wait_for("!document.querySelector('#reload-configuration').disabled")
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))
        self.assertFalse(self.browser.eval("document.querySelector('#save-configuration').disabled"))
        self.assertIn("重新读取配置失败", self.browser.eval("document.querySelector('#config-error').textContent"))
        self.assertTrue(path.read_bytes() == before)
        self.browser.eval("document.querySelector('#reload-configuration').click();true")
        self.browser.wait_for("!document.querySelector('#reload-configuration').disabled")
        self.assertEqual(self.browser.eval("document.querySelector('#config-base-url').value"), self.mock.base_url)

    def test_invalid_invisible_keys_never_prompt_or_post(self):
        path = self.write_dotenv()
        before = path.read_bytes()
        server = self.start_server(path)
        for lang, error in (("zh-CN", "API Key 格式无效。"), ("en", "The API key format is invalid.")):
            self.open_studio(server, query=f"?lang={lang}")
            self.browser.eval(
                "document.querySelector('#model-settings').click();"
                f"document.querySelector('#config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
                "window.posts = 0; const original = window.fetch.bind(window);"
                "window.fetch = (url, opts) => { if (opts?.method === 'POST') window.posts++;"
                " return original(url, opts); };true"
            )
            for key in ("\u0085", "\ufeff", "\u200b", "abc\x1c", "\u034f", "\ufe0f", "\u3164"):
                self.browser.eval(
                    f"document.querySelector('#config-key').value = {json.dumps(key)};"
                    "document.querySelector('#config-key').dispatchEvent(new Event('input'));"
                    "document.querySelector('#save-configuration').click();true"
                )
                self.assertTrue(self.browser.eval("document.querySelector('#config-endpoint-confirm-box').hidden"))
                self.assertEqual(self.browser.eval("document.querySelector('#config-error').textContent"), error)
                self.assertEqual(self.browser.eval("window.posts"), 0)
                self.assertTrue(path.read_bytes() == before)
            self.browser.eval("document.querySelector('#config-key').value = '   ';"
                              "document.querySelector('#config-key').dispatchEvent(new Event('input'));true")
            self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm-box').hidden"))

    def test_blank_consent_names_current_source_before_first_click(self):
        for lang, origin, expected in (
            ("zh-CN", "file", "你将沿用当前凭据（本地配置文件中的 SENSENOVA_API_KEY）。确认后，该凭据将用于新地址。"),
            ("en", "process", "You are keeping the current credential (the process environment variable "
             "SENSENOVA_API_KEY). Confirm to use it at the new address."),
        ):
            with self.subTest(origin=origin):
                server = self._r12_start_server(
                    origin, self.write_dotenv(with_key=origin == "file"),
                    {"SENSENOVA_API_KEY": self.key} if origin == "process" else {},
                )
                self.open_studio(server, query=f"?lang={lang}")
                self.browser.eval(
                    "document.querySelector('#model-settings').click();"
                    f"document.querySelector('#config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
                    "document.querySelector('#config-base-url').dispatchEvent(new Event('input',{bubbles:true}));true"
                )
                self.assertEqual(self.browser.eval("document.querySelector('#config-endpoint-note').textContent"), expected)
                self.browser.eval("document.querySelector('#config-endpoint-confirm').click();"
                                  "document.querySelector('#save-configuration').click();true")
                self.browser.wait_for("!document.querySelector('#configuration-dialog').open", timeout=10)
                server.close()

    def test_challenge_action_change_requires_new_consent(self):
        self.open_studio(self.start_server(self.write_dotenv()), query="?lang=en")
        self.browser.eval(
            "document.querySelector('#model-settings').click();"
            f"document.querySelector('#config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input'));"
            "window.posts = 0;"
            "window.fetch = async () => { window.posts++;"
            " return new Response(JSON.stringify({error_code:'endpointKeyConfirm', error_params:{"
            "  key_action:'refill', authorization:{source:'SENSENOVA_API_KEY', origin:'file'},"
            "  confirmation_token:'fixture-only'}}), {status:400}); };"
            "document.querySelector('#config-endpoint-confirm').click();"
            "document.querySelector('#save-configuration').click();true"
        )
        self.browser.wait_for("!document.querySelector('#save-configuration').disabled")
        self.assertEqual(self.browser.eval("window.posts"), 1)
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))
        self.assertIn("The key you entered matches", self.browser.eval(
            "document.querySelector('#config-endpoint-note').textContent"))

    def test_first_challenge_different_from_preview_requires_new_consent(self):
        server = self.start_server(self.write_dotenv(with_key=True))
        self.open_studio(server)
        self.browser.eval(
            "document.querySelector('#model-settings').click();"
            f"document.querySelector('#config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input',{bubbles:true}));"
            "window.pendingPosts = 0;"
            "const previousFetch = window.fetch.bind(window);"
            "window.fetch = async (url, opts) => {"
            " if (!String(url).includes('/api/config') || opts?.method !== 'POST') return previousFetch(url, opts);"
            " window.pendingPosts++;"
            " return new Response(JSON.stringify({error_code:'endpointKeyConfirm',error_params:{"
            "  key_action:'keep',authorization:{source:'SN_API_KEY', origin:'file'},confirmation_token:'fixture-only'"
            " }}), {status:400});"
            "};true"
        )
        self.assertIn("SENSENOVA_API_KEY", self.browser.eval("document.querySelector('#config-endpoint-note').textContent"))
        self.browser.eval("document.querySelector('#config-endpoint-confirm').click();"
                          "document.querySelector('#save-configuration').click();true")
        self.browser.wait_for("window.pendingPosts && !document.querySelector('#save-configuration').disabled")
        self.assertEqual(self.browser.eval("window.pendingPosts"), 1)
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))
        self.assertIn("SN_API_KEY", self.browser.eval("document.querySelector('#config-endpoint-note').textContent"))

    def test_r12_browser_unknown_auth_source_neutral_and_target_change_reconfirms(self):
        dotenv = self.write_dotenv(with_key=True)
        server = self.start_server(dotenv)
        self.open_studio(server)
        self.browser.wait_for(
            "document.querySelectorAll('.sample-card').length > 0 && !document.querySelector('#configuration-dialog').open",
            timeout=20,
        )
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true})); true"
        )
        # Unknown/invalid authorization metadata must render a neutral note,
        # never the current key_source or attacker-controlled source text.
        self.browser.eval(
            "(() => { window.__r12Unknown = []; const realFetch = window.fetch.bind(window);"
            " window.fetch = async (url, opts) => {"
            "  if (!(String(url).includes('/api/config') && opts && opts.method === 'POST')) return realFetch(url, opts);"
            "  window.__r12Unknown.push(JSON.parse(opts.body || '{}'));"
            "  return new Response(JSON.stringify({status: 'failed', error_code: 'endpointKeyConfirm',"
            "   error: '端点已变更', error_params: {confirmation_token: 'tok-neutral',"
            "   confirmation_expires_seconds: 300, confirmation_invalid: true, key_action:'keep',"
            "   authorization: {source: 'INJECTED_SOURCE_MARKER', origin: 'file'}}}),"
            "   {status: 400, headers: {'Content-Type': 'application/json'}});"
            " }; return true; })()"
        )
        self.browser.eval(
            "document.querySelector('#config-endpoint-confirm').checked = true;"
            "document.querySelector('#save-configuration').click(); true"
        )
        self.browser.wait_for(
            "window.__r12Unknown.length === 1"
            " && document.querySelector('#config-endpoint-note').textContent.trim().length > 0",
            timeout=10,
        )
        time.sleep(0.5)
        self.assertEqual(len(self.browser.eval("window.__r12Unknown")), 1,
                         "invalid consent must never auto-retry")
        note = self.browser.eval("document.querySelector('#config-endpoint-note').textContent")
        self.assertEqual(note, "无法确定凭据来源。Key 已留空，确认后将沿用当前凭据访问新地址。")
        self.assertNotIn("SENSENOVA_API_KEY", note)
        self.assertNotIn("INJECTED_SOURCE_MARKER", note)
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))

        # Reload a clean dialog and synthetic server responses whose auth target
        # changes after the first token was displayed: old tick/token must not carry over.
        self.browser.eval("document.querySelector('#reload-configuration').click(); true")
        self.browser.wait_for(
            "document.querySelector('#config-base-url').value === "
            f"{json.dumps(self.mock.base_url)} && document.querySelector('#config-error').textContent === ''",
            timeout=10,
        )
        self.browser.eval(
            "(() => { window.__r12Change = []; let step = 0; const realFetch = window.fetch.bind(window);"
            " window.fetch = async (url, opts) => {"
            "  if (String(url).includes('/api/config') && opts && opts.method === 'GET') return realFetch(url, opts);"
            "  if (!(String(url).includes('/api/config') && opts && opts.method === 'POST')) return realFetch(url, opts);"
            "  const body = JSON.parse(opts.body || '{}');"
            "  window.__r12Change.push({has_token: typeof body.endpoint_confirmation_token === 'string',"
            "   token: body.endpoint_confirmation_token || null});"
            "  step += 1;"
            "  const auth = step === 1"
            "   ? {source: 'SENSENOVA_API_KEY', origin: 'file'}"
            "   : {source: 'SENSENOVA_API_KEY', origin: 'process'};"
            "  const token = step === 1 ? 'tok-first' : 'tok-second';"
            "  return new Response(JSON.stringify({status: 'failed', error_code: 'endpointKeyConfirm',"
            "   error: '端点已变更', error_params: {confirmation_token: token,"
            "   confirmation_expires_seconds: 300, authorization: auth, key_action:'keep'}}),"
            "   {status: 400, headers: {'Content-Type': 'application/json'}});"
            " }; return true; })()"
        )
        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true}));"
            "document.querySelector('#config-endpoint-confirm').checked = true; true"
        )
        self.browser.eval("document.querySelector('#save-configuration').click(); true")
        self.browser.wait_for("window.__r12Change.length >= 2", timeout=10)
        time.sleep(0.8)
        changes = self.browser.eval("window.__r12Change")
        self.assertEqual(len(changes), 2, "authorization target change must not reuse the old token")
        self.assertEqual(
            [(c["has_token"], c["token"]) for c in changes],
            [(False, None), (True, "tok-first")], changes,
        )
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"),
                         "changed authorization target must require fresh consent")
        changed_note = self.browser.eval("document.querySelector('#config-endpoint-note').textContent")
        self.assertIn("SENSENOVA_API_KEY", changed_note)
        self.assertIn("进程环境变量", changed_note)
        self.assertNotIn("SN_API_KEY", changed_note.replace("SENSENOVA_API_KEY", ""))
        self.assertEqual(self.browser.exceptions(), [])

    def _r14_install_config_fetch_wrapper(self, mode):
        self.browser.eval(
            "(() => { window.__r14 = {mode: " + json.dumps(mode)
            + ", posts: [], gets: 0, genPosts: 0, rewritePosts: 0, failGet: false};"
            " const realFetch = window.fetch.bind(window);"
            " window.fetch = async (url, opts) => {"
            "  const target = String(url); const method = (opts && opts.method) || 'GET';"
            "  if (target.includes('/api/config') && method === 'POST') {"
            "   const body = String((opts && opts.body) || '');"
            "   const hasToken = body.includes('endpoint_confirmation_token');"
            "   window.__r14.posts.push(hasToken ? 'token' : 'plain');"
            "   if (window.__r14.mode === 'no-write-throw' && window.__r14.posts.length === 1) {"
            "    throw new TypeError('lost before server write');"
            "   }"
            "   const response = await realFetch(url, opts);"
            "   let parsed = null; try { parsed = await response.clone().json(); } catch {}"
            "   const ok = response.ok && parsed !== null;"
            "   if (ok && (window.__r14.mode === 'partial-fields' || window.__r14.mode === 'partial-fields-offline')) {"
            "    delete parsed.key_source; delete parsed.key_origin; delete parsed.warnings;"
            "    if (window.__r14.mode.endsWith('-offline')) window.__r14.failGet = true;"
            "    return new Response(JSON.stringify(parsed), {status:200, headers:{'Content-Type':'application/json'}});"
            "   }"
            "   if (ok && (window.__r14.mode === 'blank-version' || window.__r14.mode === 'blank-version-offline')) {"
            "    parsed.config_version = '   ';"
            "    if (window.__r14.mode.endsWith('-offline')) window.__r14.failGet = true;"
            "    return new Response(JSON.stringify(parsed), {status:200, headers:{'Content-Type':'application/json'}});"
            "   }"
            "   if (ok && window.__r14.mode === 'empty-success') return new Response('{}', {status:200});"
            "   if (ok && window.__r14.mode === 'generic-error') return new Response('{}', {status:400});"
            "   if (ok && window.__r14.mode === 'server-error') return new Response('{}', {status:500});"
            "   if (window.__r14.mode === 'truncate-retry' && hasToken && ok) {"
            "    return new Response('{\"status\":\"ok\"', {status: 200,"
            "     headers: {'Content-Type': 'application/json'}});"
            "   }"
            "   if (window.__r14.mode === 'throw-retry' && hasToken && ok) {"
            "    throw new TypeError('lost confirmation response');"
            "   }"
            "   if (window.__r14.mode === 'new-key-throw' && !hasToken && ok) {"
            "    throw new TypeError('lost new key response');"
            "   }"
            "   if (window.__r14.mode === 'fail-get-recovery' && hasToken && ok) {"
            "    window.__r14.failGet = true;"
            "    throw new TypeError('lost response before recovery');"
            "   }"
            "   return response;"
            "  }"
            "  if (target.includes('/api/config') && method === 'GET') {"
            "   window.__r14.gets++;"
            "   if (window.__r14.failGet) throw new TypeError('config read offline');"
            "  }"
            "  if (target.includes('/api/generations') && method === 'POST') window.__r14.genPosts++;"
            "  if (target.includes('/api/rewrites') && method === 'POST') window.__r14.rewritePosts++;"
            "  return realFetch(url, opts);"
            " }; return true; })()"
        )

    def _r14_type_generate_prompt(self, text):
        self.select_case_in_ui(find_case_id("generate", 0))
        self.type_prompt_in_ui(text)

    def _r14_click_generate_and_wait(self):
        self.browser.eval("document.querySelector('#generate-button').click(); true")
        self.browser.wait_for(
            "document.querySelector('#task-status').textContent.includes('图片已生成')",
            timeout=90,
        )

    def test_r14_indeterminate_save_verifies_server_snapshot_without_resubmit(self):
        cases = [
            ("truncate-retry", 2, ["plain", "token"], True),
            ("throw-retry", 2, ["plain", "token"], True),
            ("new-key-throw", 1, ["plain"], True),
            ("no-write-throw", 1, ["plain"], False),
            ("empty-success", 2, ["plain", "token"], True),
            ("generic-error", 2, ["plain", "token"], True),
            ("server-error", 2, ["plain", "token"], True),
        ]
        for mode, post_count, expected_posts, written in cases:
            with self.subTest(mode=mode):
                self.browser.exceptions()
                key_new = fake_key() if mode == "new-key-throw" else None
                mock_b = MockImageServer(expected_key=key_new or self.key)
                self.addCleanup(mock_b.close)
                mock_b.delay = self.mock.delay = 0.0
                self.mock.reset("ok")
                mock_b.reset("ok")
                dotenv = self.root / f"r14-{mode}.env"
                dotenv.write_text(
                    f"SN_IMAGE_GEN_API_KEY={self.key}\n"
                    f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
                    "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
                    encoding="utf-8",
                )
                before = dotenv.read_bytes()
                server = self._r12_start_server(f"r14-{mode}", dotenv, {})
                self.open_studio(server)
                self._r14_type_generate_prompt(f"r14 保存核对 {mode}")
                self._r14_install_config_fetch_wrapper(mode)
                self.browser.eval("document.querySelector('#model-settings').click(); true")
                self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
                self.browser.eval(
                    f"document.querySelector('#config-base-url').value = {json.dumps(mock_b.base_url)};"
                    "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true})); true"
                )
                if key_new:
                    self.browser.eval(
                        f"document.querySelector('#config-key').value = {json.dumps(key_new)};"
                        "document.querySelector('#config-key').dispatchEvent(new Event('input', {bubbles: true})); true"
                    )
                else:
                    self.browser.eval(
                        "document.querySelector('#config-endpoint-confirm').checked = true; true"
                    )
                self.browser.eval("document.querySelector('#save-configuration').click(); true")
                self.browser.wait_for(
                    f"window.__r14.posts.length === {post_count}"
                    " && !document.querySelector('#save-configuration').disabled",
                    timeout=15,
                )
                time.sleep(0.3)
                self.assertEqual(self.browser.eval("window.__r14.posts"), expected_posts,
                                 "an indeterminate response must never trigger another write")
                self.assertGreaterEqual(self.browser.eval("window.__r14.gets"), 1,
                                        "the page must verify a fresh server configuration snapshot")
                expected_base = mock_b.base_url if written else self.mock.base_url
                self.assertEqual(
                    self.browser.eval("document.querySelector('#config-base-url').value"), expected_base,
                )
                self.assertEqual(
                    self.browser.eval("document.querySelector('#config-error').textContent"), "",
                    "verified save result must not remain a failure prompt",
                )
                self.assertNotIn(
                    "未确认", self.browser.eval("document.querySelector('#service-note').textContent"),
                )
                if written:
                    text = dotenv.read_text(encoding="utf-8")
                    self.assertIn(mock_b.base_url, text)
                    if key_new:
                        self.assertIn(key_new, text)
                else:
                    self.assertEqual(dotenv.read_bytes(), before)

                self.browser.eval(
                    "if (document.querySelector('#configuration-dialog').open)"
                    " document.querySelector('#configuration-dialog').close(); true"
                )
                self.mock.expected_key = self.key
                mock_b.expected_key = key_new or self.key
                self.mock.reset("ok")
                mock_b.reset("ok")
                self._r14_click_generate_and_wait()
                a_generations = self.mock.matching("generations")
                b_generations = mock_b.matching("generations")
                if written:
                    self.assertEqual(a_generations, [], "verified endpoint B must be used")
                    self.assertEqual(len(b_generations), 1, b_generations)
                    self.assertTrue(b_generations[0]["auth_matches_expected"])
                else:
                    self.assertEqual(len(a_generations), 1, a_generations)
                    self.assertTrue(a_generations[0]["auth_matches_expected"])
                    self.assertEqual(b_generations, [], "unwritten save must keep endpoint A")
                server.close()
                self.assertEqual(self.browser.exceptions(), [])

    def test_upload_cannot_submit_with_pending_or_changed_settings(self):
        for mode, button in (("fail-get-recovery", "generate-button"),
                             ("fail-get-recovery", "rewrite-generate-button"),
                             ("normal", "generate-button")):
            with self.subTest(mode=mode, button=button):
                data = self.root / f"upload-{mode}-{button}"
                command = json.dumps([sys.executable, str(TESTS_DIR / "fake_acp_agent.py"),
                                      "ok", str(data / "agent.json")])
                server = StudioServerProcess(
                    data, self.write_dotenv(), clean_env(),
                    extra_args=["--harness", "codex", "--acp-command", command],
                )
                self.addCleanup(server.close)
                self.open_studio(server)
                self._r14_type_generate_prompt("upload guard")
                self._r14_install_config_fetch_wrapper(mode)
                self.browser.set_files("#file-input", self.upload_files_to_disk(1))
                self.browser.wait_for("document.querySelectorAll('.upload-tile').length === 1")
                self.browser.eval(
                    "window.q = id => document.getElementById(id);"
                    "const original = window.fetch.bind(window);"
                    "window.fetch = async (url, opts) => { const result = await original(url, opts);"
                    " if (url === '/api/assets') await new Promise(resolve => window.releaseUpload = resolve);"
                    " return result; };"
                    "q('prompt-input').value = 'rewrite'; q('prompt-input').dispatchEvent(new Event('input'));"
                    f"q('{button}').click();true"
                )
                self.browser.wait_for("typeof window.releaseUpload === 'function'", timeout=15)
                self.browser.eval(
                    "q('model-settings').click();"
                    f"q('config-base-url').value = {json.dumps(self.mock.alt_base_url)};"
                    "q('config-base-url').dispatchEvent(new Event('input'));"
                    "q('config-endpoint-confirm').click();q('save-configuration').click();true"
                )
                self.browser.wait_for("window.__r14.posts.length === 2 && !q('save-configuration').disabled")
                self.assertEqual(self.browser.eval("q('service-note').textContent.includes('未确认')"),
                                 mode == "fail-get-recovery")
                self.browser.eval("window.releaseUpload();true")
                self.browser.wait_for("!q('generate-button').disabled", timeout=12)
                self.assertEqual(self.browser.eval("window.__r14.genPosts + window.__r14.rewritePosts"), 0)
                self.assertFalse(self.mock.requests)
                self.assertFalse((data / "agent.json").exists())
                server.close()

    def test_r14_unconfirmed_save_blocks_tasks_until_reload_verifies(self):
        mock_b = MockImageServer(expected_key=self.key)
        self.addCleanup(mock_b.close)
        mock_b.delay = self.mock.delay = 0.0
        self.mock.reset("ok")
        mock_b.reset("ok")
        dotenv = self.root / "r14-recovery.env"
        dotenv.write_text(
            "# r14 response-loss recovery\n"
            f"SN_IMAGE_GEN_API_KEY={self.key}\n"
            f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
            "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
            encoding="utf-8",
        )
        server = self._r12_start_server("r14-recovery", dotenv, {})
        self.open_studio(server)
        draft_text = "r14 保留草稿并等待核实"
        self._r14_type_generate_prompt(draft_text)
        self._r14_install_config_fetch_wrapper("fail-get-recovery")
        self.browser.eval("document.querySelector('#model-settings').click(); true")
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.browser.eval(
            f"document.querySelector('#config-base-url').value = {json.dumps(mock_b.base_url)};"
            "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true}));"
            "document.querySelector('#config-endpoint-confirm').checked = true;"
            "document.querySelector('#save-configuration').click(); true"
        )
        self.browser.wait_for(
            "window.__r14.posts.length === 2 && !document.querySelector('#save-configuration').disabled",
            timeout=15,
        )
        self.assertEqual(self.browser.eval("window.__r14.posts"), ["plain", "token"])
        self.assertGreaterEqual(self.browser.eval("window.__r14.gets"), 1)
        self.assertIn(
            "未确认", self.browser.eval("document.querySelector('#service-note').textContent"),
            "indeterminate save must stay visibly unverified when reconciliation fails",
        )
        self.assertFalse(self.browser.eval("document.querySelector('#config-endpoint-confirm').checked"))
        self.assertIn(mock_b.base_url, dotenv.read_text(encoding="utf-8"))

        # Closing and reopening, trying to submit generation/rewrite, or retaining
        # the prompt draft must never clear the temporary task block.
        self.browser.eval(
            "document.querySelector('#configuration-dialog').close();"
            "document.querySelector('#generate-button').click(); true"
        )
        time.sleep(0.4)
        self.assertEqual(self.browser.eval("window.__r14.genPosts"), 0)
        self.assertEqual(self.mock.matching("generations"), [])
        self.assertEqual(mock_b.matching("generations"), [])
        self.browser.eval(
            "document.querySelector('#configuration-dialog').close();"
            "document.querySelector('#rewrite-button').click(); true"
        )
        time.sleep(0.4)
        self.assertEqual(self.browser.eval("window.__r14.rewritePosts"), 0)
        self.browser.eval(
            "document.querySelector('#configuration-dialog').close();"
            "document.querySelector('#model-settings').click(); true"
        )
        self.browser.wait_for("document.querySelector('#configuration-dialog').open === true", timeout=10)
        self.assertIn("未确认", self.browser.eval("document.querySelector('#service-note').textContent"))
        self.assertIn("未确认", self.browser.eval("document.querySelector('#config-error').textContent"))
        self.assertIn(draft_text, self.browser.eval("document.querySelector('#prompt-editor').value"))

        self.browser.eval("document.querySelector('#reload-configuration').click(); true")
        self.browser.wait_for(
            "window.__r14.gets >= 2 && !document.querySelector('#reload-configuration').disabled",
            timeout=10,
        )
        self.assertIn("未确认", self.browser.eval("document.querySelector('#service-note').textContent"))
        self.assertIn("重新读取", self.browser.eval("document.querySelector('#config-error').textContent"))
        self.assertEqual(self.browser.eval("window.__r14.genPosts"), 0)
        self.assertEqual(self.browser.eval("window.__r14.rewritePosts"), 0)

        self.browser.eval("window.__r14.failGet = false; true")
        self.browser.eval("document.querySelector('#reload-configuration').click(); true")
        self.browser.wait_for(
            f"document.querySelector('#config-base-url').value === {json.dumps(mock_b.base_url)}"
            " && document.querySelector('#config-error').textContent === ''"
            " && !document.querySelector('#reload-configuration').disabled",
            timeout=10,
        )
        self.assertIn("已配置", self.browser.eval("document.querySelector('#service-note').textContent"))
        self.assertEqual(self.browser.eval("window.__r14.posts"), ["plain", "token"],
                         "recovery must not automatically resend a config write")
        self.assertEqual(self.mock.matching("generations"), [])
        self.assertEqual(mock_b.matching("generations"), [])

        self.browser.eval(
            "if (document.querySelector('#configuration-dialog').open)"
            " document.querySelector('#configuration-dialog').close(); true"
        )
        self._r14_click_generate_and_wait()
        a_generations = self.mock.matching("generations")
        b_generations = mock_b.matching("generations")
        self.assertEqual(a_generations, [])
        self.assertEqual(len(b_generations), 1, b_generations)
        self.assertTrue(b_generations[0]["auth_matches_expected"])
        self.assertEqual(self.browser.eval("window.__r14.genPosts"), 1)
        self.assertEqual(self.browser.eval("window.__r14.rewritePosts"), 0)
        server.close()
        self.assertEqual(self.browser.exceptions(), [])

    def test_r15_incomplete_success_snapshots_require_verification(self):
        for mode in ("partial-fields", "blank-version", "partial-fields-offline",
                     "blank-version-offline"):
            with self.subTest(mode=mode):
                self.browser.exceptions()
                mock_b = MockImageServer(expected_key=self.key)
                self.addCleanup(mock_b.close)
                mock_b.delay = self.mock.delay = 0.0
                self.mock.reset("ok")
                mock_b.reset("ok")
                dotenv = self.root / f"r15-{mode}.env"
                dotenv.write_text(
                    f"SN_IMAGE_GEN_API_KEY={self.key}\n"
                    f"SN_IMAGE_GEN_BASE_URL={self.mock.base_url}\n"
                    "SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite\n",
                    encoding="utf-8",
                )
                server = self._r12_start_server(f"r15-{mode}", dotenv, {})
                self.open_studio(server)
                self._r14_type_generate_prompt(f"r15 响应校验 {mode}")
                self._r14_install_config_fetch_wrapper(mode)
                self.browser.eval("document.querySelector('#model-settings').click(); true")
                self.browser.wait_for(
                    "document.querySelector('#configuration-dialog').open === true", timeout=10,
                )
                self.browser.eval(
                    f"document.querySelector('#config-base-url').value = {json.dumps(mock_b.base_url)};"
                    "document.querySelector('#config-base-url').dispatchEvent(new Event('input', {bubbles: true}));"
                    "document.querySelector('#config-endpoint-confirm').checked = true;"
                    "document.querySelector('#save-configuration').click(); true"
                )
                self.browser.wait_for(
                    "window.__r14.posts.length === 2"
                    " && !document.querySelector('#save-configuration').disabled",
                    timeout=15,
                )
                self.assertGreaterEqual(
                    self.browser.eval("window.__r14.gets"), 1,
                    "an incomplete success snapshot must trigger verification",
                )
                offline = mode.endswith("-offline")
                if offline:
                    self.browser.wait_for(
                        "document.querySelector('#config-error').textContent.includes('未确认')",
                        timeout=10,
                    )
                    self.assertIn(
                        "未确认", self.browser.eval("document.querySelector('#service-note').textContent"),
                    )
                    self.browser.eval(
                        "document.querySelector('#configuration-dialog').close();"
                        "document.querySelector('#generate-button').click(); true"
                    )
                    time.sleep(0.4)
                    self.assertEqual(self.browser.eval("window.__r14.genPosts"), 0)
                    self.assertFalse(self.mock.requests)
                    self.assertFalse(mock_b.requests)
                    self.browser.eval(
                        "window.__r14.failGet = false;"
                        "if (!document.querySelector('#configuration-dialog').open)"
                        " document.querySelector('#model-settings').click(); true"
                    )
                    self.browser.wait_for(
                        "document.querySelector('#configuration-dialog').open === true", timeout=10,
                    )
                    self.browser.eval("document.querySelector('#reload-configuration').click(); true")
                    self.browser.wait_for(
                        f"document.querySelector('#config-base-url').value === {json.dumps(mock_b.base_url)}"
                        " && document.querySelector('#config-error').textContent === ''"
                        " && !document.querySelector('#reload-configuration').disabled",
                        timeout=10,
                    )
                else:
                    self.browser.wait_for(
                        f"document.querySelector('#config-base-url').value === {json.dumps(mock_b.base_url)}"
                        " && document.querySelector('#config-error').textContent === ''"
                        " && !document.querySelector('#reload-configuration').disabled",
                        timeout=10,
                    )
                    self.assertTrue(
                        self.browser.eval("document.querySelector('#configuration-dialog').open"),
                        "verified success response must pass through the configuration dialog check",
                    )
                    self.assertNotIn(
                        "来源未知",
                        self.browser.eval("document.querySelector('#config-source').textContent"),
                    )
                self.assertIn("已配置", self.browser.eval("document.querySelector('#service-note').textContent"))
                self.browser.eval(
                    "if (document.querySelector('#configuration-dialog').open)"
                    " document.querySelector('#configuration-dialog').close(); true"
                )
                self._r14_click_generate_and_wait()
                self.assertEqual(self.mock.matching("generations"), [])
                b_generations = mock_b.matching("generations")
                self.assertEqual(len(b_generations), 1, b_generations)
                self.assertTrue(b_generations[0]["auth_matches_expected"])
                server.close()
                self.assertEqual(self.browser.exceptions(), [])
