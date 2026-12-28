from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import unittest
import urllib.parse
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILLS_ROOT = REPO_ROOT / "skills"
SCOPE_SCRIPT = SKILLS_ROOT / "sn-image-doctor" / "scripts" / "check_repository_scope.py"

SEVEN_SKILLS = {
    "sn-image-base",
    "sn-image-doctor",
    "sn-image-imitate",
    "sn-image-resume",
    "sn-image-studio",
    "sn-image-to-layers",
    "sn-infographic",
}


def load_scope_module():
    spec = importlib.util.spec_from_file_location("scope_check", SCOPE_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git_ls_files(root: Path, *args: str) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z", *args],
        cwd=root, check=True, capture_output=True,
    )
    return [
        entry for entry in result.stdout.decode("utf-8", "surrogateescape").split("\0") if entry
    ]


def _prospective_files(root: Path) -> list[str]:
    """Live tracked files plus untracked non-ignored files: what `git add -A` would track.

    Read-only listing; never simulates an index, so no blobs are ever written
    into the repository object database.
    """
    live_tracked = [p for p in _git_ls_files(root, "--cached") if (root / p).exists()]
    untracked = _git_ls_files(root, "--others", "--exclude-standard")
    return sorted(set(live_tracked) | set(untracked))


def prospective_tracked_files() -> list[str]:
    return _prospective_files(REPO_ROOT)


def _read_as_text(path: Path) -> tuple[str | None, str]:
    """Return (text, kind) with kind in {"text", "binary", "unreadable"}."""
    try:
        data = path.read_bytes()
    except OSError:
        return None, "unreadable"
    if not data:
        return "", "text"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16"), "text"
        except UnicodeDecodeError:
            return None, "unreadable"
    try:
        return data.decode("utf-8-sig"), "text"
    except UnicodeDecodeError:
        pass
    if b"\x00" in data[:8192]:
        return None, "binary"
    suspicious = sum(1 for byte in data if byte < 9 or 13 < byte < 32 or byte > 126)
    if suspicious > len(data) * 0.30:
        return None, "binary"
    return None, "unreadable"


def _candidate_secret_values() -> list[str]:
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        return []
    text, _kind = _read_as_text(env_file)
    values: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw = line.partition("=")
        value = raw.strip().strip('"').strip("'")
        if len(value) >= 8 and re.search(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", key, re.IGNORECASE):
            values.append(value)
    return values


def compile_forbidden_rules() -> list[tuple[str, re.Pattern[str]]]:
    """Machine-derived leak rules; no personal constants are hardcoded here.

    Returns (rule_id, compiled pattern) pairs. Every needle is computed from
    the runtime environment so the same rules stay valid on any machine.
    """
    rules: list[tuple[str, re.Pattern[str]]] = []

    def add(rule_id: str, needle: str) -> None:
        rules.append((rule_id, re.compile(re.escape(needle), re.IGNORECASE)))

    home = str(Path.home())
    if len(home) >= 6:
        add("user-home-dir", home)
        add("user-home-dir", home.replace("\\", "/"))
    add("repo-abs-path", str(REPO_ROOT))
    add("repo-abs-path", REPO_ROOT.as_posix())
    for value in _candidate_secret_values():
        add("local-credential-value", value)
    return rules


def _private_dir_name() -> str:
    # Assembled from parts so this scanner's own source never contains a
    # literal private-dir path token.
    return "." + "tmp"


def _is_private_target(normalized: str, *, allow_directory: bool = False) -> bool:
    """True when the normalized target names a path in the private dir."""
    name = _private_dir_name().lower()
    parts = [part.lower() for part in normalized.split("/")]
    for index, part in enumerate(parts):
        if part == name and index + 1 < len(parts):
            return True
        if allow_directory and part == name and index == len(parts) - 1:
            return True
    return False


def _normalize_reference(
    raw: str, source_rel: str | None = None, *, allow_directory: bool = False,
) -> str | None:
    """Normalize a reference target independently of local file existence."""
    value = raw.strip().strip("`'\"“”‘’")
    value = value.removeprefix("<").removesuffix(">")
    # Only markdown specials are unescaped; Windows separators like \d stay.
    value = re.sub(r"\\([()\[\]<> ])", r"\1", value)
    if not value or value.startswith("#"):
        return None
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", value) and not re.match(r"^[A-Za-z]:[\\/]", value):
        scheme = value.split(":", 1)[0].lower()
        if scheme != "file":
            return None
        try:
            parts = urllib.parse.urlsplit(value)
        except ValueError:
            return None
        value = parts.path
        if parts.netloc and parts.netloc.lower() != "localhost":
            value = "//" + parts.netloc + value
        value = urllib.parse.unquote(value).replace("\\", "/")
    else:
        value = value.split("#", 1)[0].split("?", 1)[0]
        value = urllib.parse.unquote(value).replace("\\", "/")
    if not value:
        return None
    candidates = {posixpath.normpath(value)}
    if source_rel and not value.startswith("/") and not re.match(r"^[A-Za-z]:/", value):
        base = posixpath.dirname(source_rel.replace("\\", "/"))
        candidates.add(posixpath.normpath(posixpath.join(base, value)))
    for candidate in candidates:
        if _is_private_target(candidate, allow_directory=allow_directory):
            return candidate
    return None


_MD_LINK_PATTERN = re.compile(r"!?\[[^\]]*\]\(\s*(<[^>\n]*>|(?:[^()\s]|\([^()]*\))+)")
_MD_DEF_PATTERN = re.compile(r"(?m)^\s{0,3}\[[^\]]+\]:\s*(\S+)")
_BARE_TOKEN_PATTERN = re.compile(r"[^\s<>\"'`()\[\]{}，。；：！？、（）《》【】]+")
_SCHEME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_URL_START_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]+://")
_URL_STOP_CHARS = frozenset("<>\"'`{}，。；：！？、（）《》【】")
_FILE_URI_PATTERN = re.compile(
    r"(?i)(?<![A-Za-z0-9+.-])file:/{1,3}[^\s<>\"'`()\[\]{}，。；：！？、（）《》【】]+"
)
_EMBEDDED_PATH_PATTERN = re.compile(r"(?<![A-Za-z0-9_./\\-])\.{1,2}[A-Za-z0-9_-]+[\\/].*")


def _link_reference_targets(text: str) -> list[str]:
    targets: list[str] = []
    for pattern in (_MD_LINK_PATTERN, _MD_DEF_PATTERN):
        targets.extend(match.group(1) for match in pattern.finditer(text))
    return targets


def _url_spans(text: str) -> list[tuple[int, int]]:
    spans = []
    position = 0
    length = len(text)
    while True:
        match = _URL_START_PATTERN.search(text, position)
        if match is None:
            return spans
        start = match.start()
        index = match.end()
        depth = 0
        bracket_depth = 0
        while index < length:
            char = text[index]
            if char.isspace() or char in _URL_STOP_CHARS:
                break
            if char == "(":
                depth += 1
            elif char == ")":
                if depth == 0:
                    break
                depth -= 1
            elif char == "[":
                bracket_depth += 1
            elif char == "]":
                if bracket_depth == 0:
                    break
                bracket_depth -= 1
            index += 1
        spans.append((start, index))
        position = max(index, match.end())


def _mask_public_urls(text: str) -> str:
    parts = []
    last = 0
    for start, end in _url_spans(text):
        parts.append(text[last:start])
        span = text[start:end]
        parts.append(span if span.lower().startswith("file://") else " " * len(span))
        last = end
    parts.append(text[last:])
    return "".join(parts)


def _strip_urls(text: str) -> str:
    parts = []
    last = 0
    for start, end in _url_spans(text):
        parts.append(text[last:start])
        last = end
    parts.append(text[last:])
    return "".join(parts)


def _embedded_path_targets(token: str) -> list[str]:
    """Path suffix candidates inside non-URL text, including encoded separators."""
    variants: list[str] = []
    for value in (token, urllib.parse.unquote(token)):
        masked = _strip_urls(value)
        variants.append(masked)
        decoded = urllib.parse.unquote(masked)
        if decoded != masked:
            variants.append(decoded)
    targets: list[str] = []
    seen: set[str] = set()
    for value in variants:
        for embedded in _EMBEDDED_PATH_PATTERN.finditer(value):
            fragment = embedded.group(0)
            if fragment and fragment != token and fragment not in seen:
                seen.add(fragment)
                targets.append(fragment)
    return targets


def _text_reference_targets(text: str) -> list[str]:
    """Candidate reference targets: links, definitions, bare/Unicode paths, assignments."""
    targets = _link_reference_targets(text)
    masked_text = _mask_public_urls(text)
    for start, end in _url_spans(masked_text):
        if masked_text[start:end].lower().startswith("file://"):
            targets.append(masked_text[start:end])
    for match in _FILE_URI_PATTERN.finditer(masked_text):
        targets.append(match.group(0).rstrip(".,;:!?。，、；：！？"))
    for match in _BARE_TOKEN_PATTERN.finditer(masked_text):
        token = match.group(0).rstrip(".,;:!?。，、；：！？")
        if not token:
            continue
        targets.append(token)
        if _SCHEME_PATTERN.match(token):
            targets.extend(_embedded_path_targets(token))
            continue
        spans = _url_spans(token)
        for index, char in enumerate(token):
            if char == "=" and not any(start <= index < end for start, end in spans):
                rhs = token[index + 1:].strip("`'\"“”‘’")
                if rhs:
                    targets.append(rhs)
                break
        targets.extend(_embedded_path_targets(token))
    return targets


def has_internal_reference(text: str, source_rel: str | None = None) -> bool:
    for target in _link_reference_targets(text):
        if _normalize_reference(target, source_rel, allow_directory=True) is not None:
            return True
    for target in _text_reference_targets(text):
        if _normalize_reference(target, source_rel) is not None:
            return True
    return False


def find_text_violations(entries: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Scan (label, text) pairs; report (label, rule_id) without echoing matches."""
    rules = compile_forbidden_rules()
    violations: list[tuple[str, str]] = []
    for label, text in entries:
        for rule_id, pattern in rules:
            if pattern.search(text):
                violations.append((label, rule_id))
                break
        else:
            if has_internal_reference(text, label):
                violations.append((label, "internal-notes-ref"))
    return violations


def count_loose_objects(git_dir: Path) -> int:
    objects = git_dir / "objects"
    if not objects.is_dir():
        return 0
    return sum(
        1
        for bucket in objects.iterdir()
        if bucket.is_dir() and len(bucket.name) == 2
        for item in bucket.iterdir()
        if item.is_file()
    )


class DistributionFileSetTests(unittest.TestCase):
    def test_prospective_release_files_pass_scope_and_contain_required_assets(self):
        files = prospective_tracked_files()
        file_set = set(files)
        scope = load_scope_module()

        self.assertFalse(any(p.startswith(".tmp/") for p in file_set), "private .tmp files must not be distributed")
        self.assertNotIn(".env", file_set)
        for rel in files:
            reason = scope.violation(Path(rel))
            self.assertIsNone(reason, f"{rel} failed scope violation(): {reason}")

        required_exact = {
            ".env.example",
            "release.json",
            "skills/sn-image-studio/.env.example",
            "skills/sn-image-studio/requirements-acp.txt",
            "skills/sn-image-studio/VERSION",
            "skills/sn-image-to-layers/VERSION",
            "skills/sn-image-to-layers/.gitattributes",
            "skills/sn-image-to-layers/scripts/runtime/package-lock.json",
            "skills/sn-image-to-layers/scripts/runtime/vendor/texture-material.json",
            "skills/sn-image-to-layers/scripts/runtime/fonts/Twemoji-LICENSE.md",
            "skills/sn-image-to-layers/scripts/runtime/src/pptx-template.pptx",
        }
        for name in SEVEN_SKILLS:
            required_exact.add(f"skills/{name}/SKILL.md")
            required_exact.add(f"skills/{name}/VERSION")
        for doc in ("sn-image-studio.md", "sn-image-studio_cn.md", "sn-image-to-layers.md", "sn-image-to-layers_cn.md"):
            required_exact.add(f"docs/{doc}")
        missing = sorted(required_exact - file_set)
        self.assertEqual(missing, [], f"required files missing from distribution set: {missing}")

        webp_on_disk = {
            p.relative_to(REPO_ROOT).as_posix()
            for p in (SKILLS_ROOT / "sn-image-studio" / "assets" / "web").rglob("*.webp")
        }
        self.assertGreater(len(webp_on_disk), 50)
        self.assertTrue(webp_on_disk.issubset(file_set), "all Studio WebP assets must be included in distribution")
        vendor_py = {f"skills/sn-image-to-layers/scripts/runtime/vendor/texture_material/{n}.py" for n in ("__init__", "contract", "engine")}
        self.assertTrue(vendor_py.issubset(file_set))

        template = REPO_ROOT / "skills/sn-image-to-layers/scripts/runtime/src/pptx-template.pptx"
        with zipfile.ZipFile(template) as z:
            self.assertIsNone(z.testzip())
            self.assertIn("ppt/presentation.xml", z.namelist())

        vendor_dir = SKILLS_ROOT / "sn-image-to-layers/scripts/runtime/vendor"
        manifest = json.loads((vendor_dir / "texture-material.json").read_text(encoding="utf-8"))
        for rel, digest in manifest["files"].items():
            self.assertEqual(hashlib.sha256((vendor_dir / rel).read_bytes()).hexdigest(), digest, rel)

    def test_prospective_listing_writes_no_objects_into_repository(self):
        before = count_loose_objects(REPO_ROOT / ".git")
        files = prospective_tracked_files()
        after = count_loose_objects(REPO_ROOT / ".git")
        self.assertTrue(files)
        self.assertEqual(after, before, "prospective listing must not write blobs into .git/objects")

    def test_prospective_listing_matches_git_add_a_in_sandbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = Path(tmp) / "repo"
            sandbox.mkdir()

            def git(*args, env=None):
                return subprocess.run(
                    ["git", *args], cwd=sandbox, env=env, check=True, capture_output=True,
                )

            git("init", "-q")
            (sandbox / ".gitignore").write_bytes(b"ignored.txt\n")
            (sandbox / "kept.txt").write_bytes(b"v1\n")
            (sandbox / "dropped.txt").write_bytes(b"v1\n")
            git("add", "-A")
            git("-c", "user.email=dev@example.com", "-c", "user.name=dev", "commit", "-qm", "init")
            (sandbox / "kept.txt").write_bytes(b"v2\n")
            (sandbox / "dropped.txt").unlink()
            (sandbox / "added.txt").write_bytes(b"new\n")
            (sandbox / "ignored.txt").write_bytes(b"skip\n")
            (sandbox / "nested").mkdir()
            (sandbox / "nested" / "deep.txt").write_bytes(b"deep\n")

            env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"))
            git("add", "-A", env=env)
            expected = {
                entry for entry in git("ls-files", "-z", env=env).stdout.decode("utf-8").split("\0") if entry
            }
            self.assertEqual(set(_prospective_files(sandbox)), expected)

    def test_publishable_text_has_no_machine_local_content(self):
        files = prospective_tracked_files()
        entries: list[tuple[str, str]] = []
        unreadable: list[str] = []
        for rel in files:
            text, kind = _read_as_text(REPO_ROOT / rel)
            if kind == "text":
                entries.append((rel, text))
            elif kind == "unreadable":
                unreadable.append(rel)
        self.assertEqual(
            unreadable, [],
            f"text files could not be decoded; inspect them manually instead of skipping: {unreadable}",
        )
        self.assertEqual(
            find_text_violations(entries), [],
            "publishable files leak machine-local content (file, rule); matched text is not echoed",
        )

    def test_distribution_set_contains_no_credential_files(self):
        offenders = [
            p for p in prospective_tracked_files()
            if re.search(r"(^|/)\.env$|\.pem$|\.key$|id_rsa|\.p12$|\.pfx$", p)
        ]
        self.assertEqual(offenders, [], f"credential-like files must not be distributed: {offenders}")

    def test_leak_rules_detect_planted_samples_and_allow_placeholders(self):
        active_rules = {rule_id for rule_id, _pattern in compile_forbidden_rules()}
        planted: list[tuple[str, str, str]] = []
        if "user-home-dir" in active_rules:
            planted.append(("sample-home.md", f"report saved to {Path.home()}\\out\\summary.md", "user-home-dir"))
        planted.append(("sample-root.md", f"checkout: {REPO_ROOT}/skills/x.py", "repo-abs-path"))
        for label, text, rule in planted:
            self.assertEqual(find_text_violations([(label, text)]), [(label, rule)], label)

        notes_dir = REPO_ROOT / _private_dir_name()
        notes_dir.mkdir(exist_ok=True)
        notes_name = "leak-scan-sample-" + str(os.getpid()) + ".md"
        sample = notes_dir / notes_name
        sample.write_text("scratch\n", encoding="utf-8")
        try:
            text = "see " + _private_dir_name() + "/" + notes_name + " for details"
            self.assertEqual(
                find_text_violations([("sample-notes.md", text)]),
                [("sample-notes.md", "internal-notes-ref")],
            )
        finally:
            sample.unlink(missing_ok=True)

        placeholders = (
            "Set SENSENOVA_API_KEY in .env (see .env.example).\n"
            "Clone into any directory, e.g. /path/to/SenseNova-Skills or C:\\Users\\<you>\\repos.\n"
            "Local scratch files live in a git-ignored folder.\n"
        )
        self.assertEqual(find_text_violations([("clean.md", placeholders)]), [])


class InternalReferenceDetectionTests(unittest.TestCase):
    """Reference-target detection independent of local file existence."""

    def test_existing_and_missing_targets_all_forms_are_flagged(self):
        notes = _private_dir_name()
        cases = [
            ("bare.md", f"see {notes}/handoff.md for details"),
            ("missing-target.md", f"see {notes}/does-not-exist-anywhere.md"),
            ("inline-link.md", f"[notes]({notes}/plan.md)"),
            ("link-inline-parens.md", f"read ([notes]({notes}/plan.md))."),
            ("image.md", f"![shot]({notes}/shot.png)"),
            ("ref-definition.md", f"[note]: {notes}/review.md \"Title\""),
            ("nested-relative.md", f"[notes](../{notes}/deep/repair-plan.md)"),
            ("windows-separator.md", f"see {notes}\\draft.md and more"),
            ("percent-encoded.md", f"[notes]({notes}%2Fsession.md)"),
            ("anchor-and-query.md", f"[notes]({notes}/plan.md#section-1?raw=1)"),
            ("line-end-punctuation.md", f"read ({notes}/summary.md)."),
            ("absolute-path.md", f"D:/work/{notes}/notes.md"),
        ]
        for label, text in cases:
            with self.subTest(label=label):
                self.assertEqual(
                    find_text_violations([(label, text)]),
                    [(label, "internal-notes-ref")],
                )

    def test_round3_variant_file_uri_unicode_encoded_and_assignment_references(self):
        notes = _private_dir_name()
        upper = notes.upper()
        percent = "." + "%" + "74mp"
        cases = [
            ("case-variant.md", f"see {upper}/plan.md"),
            ("file-uri.md", f"open file:///C:/work/{notes}/plan.md"),
            ("file-uri-encoded.md", f"open file:///C:/work/{percent}/plan.md"),
            ("chinese-bare.md", f"详见 {notes}/计划.md。"),
            ("bare-encoded.md", f"打开 {percent}/plan.md"),
            ("assignment.md", f"path={upper}/notes.md"),
            ("assignment-space.md", f"path = {notes}/notes.md"),
            ("ref-title.md", f'[n]: <{notes}/plan.md> "Title"'),
            ("nested-relative.md", f"[x](docs/../{notes}/deep/nested.md#part?raw=1)"),
            ("inline-parens.md", f"([see]({notes}/plan.md))"),
        ]
        for label, text in cases:
            with self.subTest(label=label):
                self.assertEqual(find_text_violations([(label, text)]), [(label, "internal-notes-ref")])

    def test_round3_public_urls_extensions_and_unrelated_file_uris_stay_clean(self):
        notes = _private_dir_name()
        entries = [
            ("public.md", f"https://example.com/{notes}/guide.md and file:///etc/hosts"),
            ("ext.md", "build-output.tmp, cache.tmp.bak, notes.TMP.txt and a .tmp folder name"),
            ("generic.md", "Place temporary files in a git-ignored folder; see README.md."),
        ]
        self.assertEqual(find_text_violations(entries), [])

    def test_review_chinese_adjacent_and_directory_links_detected_url_queries_clean(self):
        notes = _private_dir_name()
        encoded = "." + "%" + "74mp"
        cases = [
            ("chinese-adjacent.md", f"详见{notes}/计划.md"),
            ("chinese-adjacent-encoded.md", f"详见{encoded}/计划.md"),
            ("chinese-adjacent-encoded-slash.md", f"详见{encoded}%2F计划.md"),
            ("directory-link.md", f"[详情]({notes}/)"),
            ("directory-link-bare.md", f"[详情]({notes})"),
            ("directory-definition.md", f"[detail]: <{notes}/> \"Title\""),
            ("pseudo-scheme-path.md", f"path:{notes}/notes.md"),
            ("pseudo-scheme-file-url.md", f"path:file:///{notes}/notes.md"),
            ("pseudo-scheme-file-single-slash.md", f"path:file:/{notes}/notes.md"),
        ]
        for label, text in cases:
            with self.subTest(label=label):
                self.assertEqual(find_text_violations([(label, text)]), [(label, "internal-notes-ref")])
        clean_entries = [
            ("query.md", f"See https://example.com/search?q={notes}/notes and more."),
            ("query-assignment.md", f"See https://example.com/search?path=foo&q={notes}/notes for details."),
            ("url-assignment.md", f"url=https://example.com/search?path=foo&q={notes}/notes end"),
            ("url-chinese-prefix.md", f"详见https://example.com/search?q={notes}/notes"),
            ("url-encoded-query.md", f"url=https://example.com/search?q={encoded}/notes end"),
            ("url-paren-query.md", f"See https://example.com/search?q=({notes}/b) end."),
            ("url-paren-assignment.md", f"url=https://example.com/search?q=({notes}/b) end"),
            ("url-paren-link.md", f"[detail](https://example.com/search?q=({notes}/b))"),
            ("url-nested-paren.md", f"See https://example.com/?a=(({notes}/b)) end."),
            ("url-nested-paren-link.md", f"[detail](https://example.com/?a=(({notes}/b)))"),
            ("url-mixed-bracket-query.md", f"See https://example.com/?a=([{notes}/b]) end."),
            ("url-mixed-bracket-link.md", f"[detail](https://example.com/?a=([{notes}/b]))"),
            ("prose-dir.md", f"The private notes folder {notes}/ is ignored by git."),
        ]
        self.assertEqual(find_text_violations(clean_entries), [])

    def test_studio_lock_temp_and_legacy_names_are_gitignored(self):
        names = [
            ".env", ".env.save.lock", ".env.deadbeef.tmp",
            "..env.save.lock", "..env.deadbeef.tmp", ".env.example",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            shutil.copyfile(REPO_ROOT / ".gitignore", repo / ".gitignore")
            for name in names:
                (repo / name).write_text("fixture\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
            status = {}
            for name in names:
                plain = subprocess.run(
                    ["git", "check-ignore", "--no-index", name],
                    cwd=repo, capture_output=True, text=True, encoding="utf-8", check=False,
                )
                verbose = subprocess.run(
                    ["git", "check-ignore", "-v", "--no-index", name],
                    cwd=repo, capture_output=True, text=True, encoding="utf-8", check=False,
                )
                status[name] = (plain.returncode == 0, verbose.stdout.strip())
                if plain.returncode == 0:
                    self.assertIn(":", status[name][1], "verbose rule output expected for ignored path")
                    pattern = status[name][1].split("\t", 1)[0].rsplit(":", 1)[-1]
                    self.assertFalse(pattern.startswith("!"), f"{name} matched only a negation rule")
        for name in names:
            if name == ".env.example":
                self.assertFalse(status[name][0], f"{name} must stay distributable")
            else:
                self.assertTrue(status[name][0], f"{name} must be ignored by .gitignore")
        for name in (".env.save.lock", ".env.deadbeef.tmp", "..env.save.lock"):
            verbose = subprocess.run(
                ["git", "check-ignore", "-v", "--no-index", name],
                cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(verbose.returncode, 0, f"{name} must be ignored in the working repo")
            self.assertIn(name, verbose.stdout)

    def test_public_docs_temp_extensions_urls_and_scanner_self_are_clean(self):
        notes = _private_dir_name()
        entries = [
            ("docs/public.md", "See INSTALL.md and https://example.com/guide for setup."),
            ("docs/usage.md", "Scratch files use the .tmp extension, e.g. build-output.tmp or cache.tmp.bak."),
            ("docs/urls.md", f"Download https://example.com/{notes}/plan.md or ftp://host/{notes}/x."),
            ("docs/dir-only.md", f"The private notes folder {notes}/ is ignored by git."),
            (".gitignore", f"/{notes}/\n*.log\n"),
            ("docs/generic.md", "Clone into C:\\Users\\<you>\\repos\\demo or /path/to/demo."),
            ("docs/readme.md", f"Temporary exports live under build/ and end with .tmp, never under {notes} alone."),
        ]
        self.assertEqual(find_text_violations(entries), [])
        # The scanner source itself must stay clean under its own rules.
        scanner_text = _read_as_text(Path(__file__))[0]
        self.assertIsNotNone(scanner_text)
        self.assertEqual(find_text_violations([("scanner-under-test.py", scanner_text)]), [])


if __name__ == "__main__":
    unittest.main()
