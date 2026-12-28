"""Shared SN_* image configuration for Studio; public status never includes a key.

Semantics match sn_image_base.configs (load_dotenv(override=False) + Field.resolve):
merged values are {**file_values, **process_environ}, first non-blank name wins.
Nothing is loaded into the Studio process environment, so saves hot-reload.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from studio_errors import StudioError

DEFAULT_BASE_URL = "https://token.sensenova.cn/v1"
DEFAULT_MODEL = "sensenova-u1.6-lite"
MAX_INPUT_IMAGES = 5
LEGACY_KEY_NAME = "SN_API_KEY"

KEY_NAMES = ("SN_IMAGE_GEN_API_KEY", "SENSENOVA_API_KEY", LEGACY_KEY_NAME)
PRIVATE_SETTING_NAMES = (
    *KEY_NAMES,
    "SN_CHAT_API_KEY",
    "SN_TEXT_API_KEY",
    "SN_VISION_API_KEY",
    "SN_LAUNCH_TOKEN",
)
BASE_URL_NAMES = ("SN_IMAGE_GEN_BASE_URL", "SN_BASE_URL")
MODEL_NAMES = ("SN_IMAGE_GEN_MODEL",)
PROTOCOL_NAMES = ("SN_IMAGE_GEN_MODEL_TYPE",)
ALL_SETTING_NAMES = (*BASE_URL_NAMES, *MODEL_NAMES, *PROTOCOL_NAMES)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def is_u16_model(model):
    return re.fullmatch(r"sensenova-u1\.6(?:-[a-z0-9._-]+)?", (model or "").lower()) is not None


def is_valid_base_url(url):
    """http(s) URL without credentials, query, fragment or a bad port.

    The port is parsed eagerly: non-numeric, out-of-range values and an
    explicit empty port ("host:") are rejected, while a missing port stays
    valid. Bracketed IPv6 literals with an optional valid port are accepted.
    """
    if not isinstance(url, str):
        return False
    if _CONTROL_CHAR_RE.search(url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if not (
        parts.scheme in {"http", "https"}
        and parts.hostname
        and parts.username is None
        and parts.password is None
        and not parts.query
        and not parts.fragment
    ):
        return False
    if port is not None and not 1 <= port <= 65535:
        return False
    hostinfo = parts.netloc.rsplit("@", 1)[-1]
    return not hostinfo.endswith(":")


def _parse_env_text_ordered(text):
    entries = []
    for line in text.splitlines():
        match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if not match:
            continue
        key, value = match.groups()
        if value.startswith('"'):
            try:
                value = json.loads(value)
            except ValueError:
                value = value.strip('"')
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        if isinstance(value, str):
            entries.append((key, value))
    return entries


def _parse_env_text(text):
    return dict(_parse_env_text_ordered(text))


_POSIX_VAR_PATTERN = re.compile(r"\$\{(?P<name>[^}:]*)(?::-(?P<default>[^}]*))?\}")


def _env_expansion_view(environ):
    """Expansion context matching the child's os.environ lookup semantics.

    On Windows os.environ keys are uppercased, so ${VAR} expansion inside a
    Runner child is effectively case-sensitive over uppercased keys; the
    prediction must use the same view.
    """
    env = os.environ if environ is None else environ
    if os.name == "nt":
        return {str(k).upper(): v for k, v in env.items()}
    return dict(env)


def _expand_value_with_sources(value, context, view, sources):
    used = set()

    def replace(match):
        ref = match.group("name")
        if ref in context:
            resolved = context[ref]
            if ref in view:
                used.add(_env_name_key(ref))
            else:
                used.update(sources.get(ref, ()))
            return resolved if resolved is not None else ""
        default = match.group("default")
        return default if default is not None else ""

    return _POSIX_VAR_PATTERN.sub(replace, value), used


def _expand_ordered_entries(entries, environ):
    """Expand in assignment order and record the process sources actually hit.

    Each assignment is expanded against earlier expanded values plus the
    process environment (which wins on name collisions). A default branch or
    a later assignment that is never read contributes no source.
    """
    view = _env_expansion_view(environ)
    expanded = {}
    sources = {}
    entry_sources = []
    entry_values = []
    for name, value in entries:
        if value is None:
            expanded[name] = None
            sources[name] = set()
            entry_sources.append(set())
            entry_values.append(None)
            continue
        context = {**expanded, **view}
        expanded[name], used = _expand_value_with_sources(value, context, view, sources)
        sources[name] = used
        entry_sources.append(used)
        entry_values.append(expanded[name])
    return expanded, entry_sources, sources, entry_values


def _expand_ordered_values(entries, environ):
    """python-dotenv resolve_variables(override=False) over ordered entries."""
    expanded, _entry_sources, _sources, _entry_values = _expand_ordered_entries(
        entries, environ,
    )
    return expanded


def _parse_ordered_entries(text):
    """Ordered dotenv parse without interpolation, isolated by version."""
    from io import StringIO

    try:
        try:
            from dotenv.main import DotEnv
        except ImportError:
            from dotenv import DotEnv
    except ImportError:
        if _looks_risky_env_text(text):
            raise StudioError(
                "configParseUnverified",
                "缺少 python-dotenv，无法可靠解析配置中的引号、注释或变量引用；请安装依赖后再保存。",
            ) from None
        return _parse_env_text_ordered(text)
    try:
        parser = DotEnv(
            None, stream=StringIO(text), verbose=False, interpolate=False, override=False,
        )
        parse = getattr(parser, "parse", None)
        if not callable(parse):
            raise TypeError("DotEnv.parse unavailable")
        return [(key, value) for key, value in parse() if isinstance(key, str)]
    except TypeError:
        if _looks_risky_env_text(text):
            raise StudioError(
                "configParseUnverified",
                "当前 python-dotenv 版本无法可靠解析配置中的引号、注释或变量引用；请升级依赖后再保存。",
            ) from None
        return _parse_env_text_ordered(text)


def _looks_risky_env_text(text):
    if "${" in text:
        return True
    for line in text.splitlines():
        if "=" not in line:
            continue
        value = line.split("=", 1)[1]
        if any(ch in value for ch in ("\"", "'", "#")):
            return True
    return False


def _env_name_key(name):
    """Canonical name used by the runtime environment on this platform."""
    if not isinstance(name, str):
        return None
    return name.upper() if os.name == "nt" else name


def _env_name_matches(left, right):
    left_key = _env_name_key(left)
    return left_key is not None and left_key == _env_name_key(right)


def _collapse_file_values(expanded):
    if os.name == "nt":
        collapsed = {}
        seen = set()
        for name, value in expanded.items():
            if not isinstance(value, str):
                continue
            canonical = _env_name_key(name)
            if canonical in seen:
                continue
            seen.add(canonical)
            collapsed[name] = value
        return collapsed
    return {k: v for k, v in expanded.items() if isinstance(v, str)}


def _private_source_digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _collapsed_file_sources(expanded, expanded_sources):
    collapsed = {}
    seen = set()
    for name, value in expanded.items():
        if not isinstance(value, str):
            continue
        canonical = _env_name_key(name)
        if os.name == "nt":
            if canonical in seen:
                continue
            seen.add(canonical)
        collapsed[canonical] = expanded_sources.get(name, set())
    return collapsed


def _get_ci_key(mapping, name):
    if name in mapping:
        return name
    if os.name == "nt":
        for key in mapping:
            if _env_name_matches(key, name):
                return key
    return None


def _effective_process_sources(file_values, file_sources, entries, entry_values, entry_sources, environ):
    proc = dict(os.environ if environ is None else environ)
    merged = {**file_values, **proc}
    view = _env_expansion_view(environ)
    private_hits = {}
    # Protect each final image-key file binding even if a higher-priority
    # field or a process override supplies the key used for generation.
    chain_ids = {_env_name_key(name) for name in KEY_NAMES}
    for key_id in chain_ids:
        for source_name in file_sources.get(key_id, ()):
            raw = view.get(source_name)
            if isinstance(raw, str) and raw:
                private_hits[source_name] = raw

    # An earlier assignment can still supply a live credential. Compare its
    # complete expansion with its own field and, for image keys, the selected
    # key. An unrelated login overwritten by a different value stays usable.
    chain_value, _ = _first_non_blank(merged, KEY_NAMES)
    field_values = {
        _env_name_key(name): _first_non_blank(merged, (name,))[0]
        for name in PRIVATE_SETTING_NAMES
    }
    for (name, _raw), expanded_value, used in zip(
        entries, entry_values, entry_sources, strict=True,
    ):
        if not used or not isinstance(expanded_value, str):
            continue
        name_id = _env_name_key(name)
        value = expanded_value.strip()
        if not value or not (
            value == field_values.get(name_id)
            or (name_id in chain_ids and value == chain_value)
        ):
            continue
        for source_name in used:
            raw = view.get(source_name)
            if isinstance(raw, str) and raw:
                private_hits[source_name] = raw
    public_used = set()
    for names in (BASE_URL_NAMES, MODEL_NAMES, PROTOCOL_NAMES):
        for name in names:
            key = _get_ci_key(merged, name)
            if key is None:
                continue
            value = merged[key]
            if not isinstance(value, str) or not value.strip():
                continue
            if key in proc:
                public_used.add(_env_name_key(key))
            else:
                public_used.update(file_sources.get(_env_name_key(key), ()))
            break
    return private_hits, public_used


def _read_env_text(text, environ=None, *, private_aliases=None, private_sources=None):
    """Parse dotenv text exactly like the runtime path, or reject risk.

    Ordered parsing keeps duplicate assignments until expansion completes,
    matching python-dotenv load_dotenv(override=False). Expansion uses the
    explicit environment view only; os.environ is never mutated. On Windows
    the eventual environment is case-insensitive using the same upper-case
    key normalization as os.environ, so the first assignment for a name
    (ignoring case) wins exactly as load_dotenv(override=False).

    The public-reference check runs jointly over historical sources and the
    candidates identified in this same read, so the first read of a leaking
    snapshot is already blocked. Candidates are registered only after the
    check passes, so a failed check leaves no new state behind and a later
    corrected configuration recovers directly.
    """
    entries = _parse_ordered_entries(text)
    expanded, entry_sources, expanded_sources, entry_values = _expand_ordered_entries(
        entries, environ,
    )
    file_values = _collapse_file_values(expanded)
    private_hits = {}
    public_used = set()
    candidate_digests = {}
    joint_sources = dict(private_sources) if private_sources is not None else {}
    if private_aliases is not None or private_sources is not None:
        file_sources = _collapsed_file_sources(expanded, expanded_sources)
        private_hits, public_used = _effective_process_sources(
            file_values, file_sources, entries, entry_values, entry_sources, environ,
        )
        candidate_digests = {
            name: _private_source_digest(raw) for name, raw in private_hits.items()
        }
        joint_sources.update(candidate_digests)
    try:
        _check_public_references(
            entries, environ, joint_sources or None, public_used,
        )
    except StudioError as exc:
        # Transient and never persisted: agent_environment() uses this to
        # refuse returning an environment while the blocked snapshot itself
        # references never-confirmed aliases. Payload and params stay clean
        # so public responses keep their shape.
        candidates = set(private_hits)
        candidates.update(getattr(exc, "involved_aliases", None) or ())
        exc.candidate_aliases = sorted(candidates)
        raise
    if private_aliases is not None:
        private_aliases.update(private_hits)
    if private_sources is not None:
        private_sources.update(candidate_digests)
    return file_values


class _EnvRewriteError(Exception):
    pass


class _EnvBinding(NamedTuple):
    chunk: str
    key: str | None
    error: bool
    assigned: bool
    value: str | None


def _env_binding_chunks(text):
    """Return named binding chunks covering the text exactly.

    Chunks come from python-dotenv's own top-level parser, so complete
    quoted multiline assignments, trailing comments, bare declarations and
    line endings stay one logical binding rather than physical lines.
    """
    try:
        from io import StringIO

        from dotenv.parser import parse_stream
    except ImportError as exc:
        raise _EnvRewriteError("python-dotenv parser unavailable") from exc
    try:
        bindings = list(parse_stream(StringIO(text)))
    except Exception as exc:
        raise _EnvRewriteError("python-dotenv parser failed") from exc
    chunks = []
    offset = 0
    for binding in bindings:
        chunk = binding.original.string
        if not isinstance(chunk, str) or not chunk or not text.startswith(chunk, offset):
            raise _EnvRewriteError("dotenv chunks do not match source text")
        chunks.append(_EnvBinding(
            chunk,
            binding.key,
            bool(binding.error),
            binding.value is not None,
            binding.value,
        ))
        offset += len(chunk)
    if offset != len(text):
        raise _EnvRewriteError("dotenv parser did not cover the whole file")
    return chunks


def _locate_env_key_prefix(chunk):
    length = len(chunk)
    leading = re.match(r"\s*", chunk)
    pos = leading.end() if leading else 0
    export = re.match(r"(?:export[^\S\r\n]+)?", chunk[pos:])
    pos += export.end() if export else 0
    if pos >= length:
        raise _EnvRewriteError("missing key")
    if chunk[pos] == "'":
        key = re.match(r"'[^']+'", chunk[pos:])
    else:
        key = re.match(r"[^=#\s]+", chunk[pos:])
    if not key:
        raise _EnvRewriteError("unparseable key")
    return pos + key.end()


def _locate_env_binding_value(chunk):
    """Split one valid assigned binding into prefix, raw value and suffix."""
    length = len(chunk)
    pos = _locate_env_key_prefix(chunk)
    spaces = re.match(r"[^\S\r\n]*", chunk[pos:])
    pos += spaces.end() if spaces else 0
    if pos >= length or chunk[pos] != "=":
        raise _EnvRewriteError("missing equals sign")
    pos += 1
    spaces = re.match(r"[^\S\r\n]*", chunk[pos:])
    pos += spaces.end() if spaces else 0
    value_start = pos
    if pos < length and chunk[pos] in ("'", '"'):
        quote = chunk[pos]
        pattern = r"'(?:\\.|[^'\\])*'" if quote == "'" else r'"(?:\\.|[^"\\])*"'
        quoted = re.match(pattern, chunk[pos:], re.DOTALL)
        if not quoted:
            raise _EnvRewriteError("unterminated quoted value")
        value_end = pos + quoted.end()
        return chunk[:value_start], chunk[value_start:value_end], chunk[value_end:]
    line_rest = re.match(r"[^\r\n]*", chunk[pos:]).group(0)
    comment = re.search(r"\s+#", line_rest)
    value_end_rel = comment.start() if comment else len(line_rest.rstrip())
    value_end = value_start + value_end_rel
    return chunk[:value_start], chunk[value_start:value_end], chunk[value_end:]


def _rewrite_env_binding_value(binding, value):
    serialized = json.dumps(value, ensure_ascii=False)
    if binding.assigned:
        prefix, _raw_value, suffix = _locate_env_binding_value(binding.chunk)
        return prefix + serialized + suffix
    key_end = _locate_env_key_prefix(binding.chunk)
    return binding.chunk[:key_end] + "=" + serialized + binding.chunk[key_end:]


def _select_update_binding(chunks, indices):
    """Pick the binding whose value controls the file's effective environment."""
    if os.name != "nt":
        return indices[-1]
    order = []
    final_by_spelling = {}
    for index in indices:
        key = chunks[index].key
        if key not in final_by_spelling:
            order.append(key)
            final_by_spelling[key] = []
        final_by_spelling[key].append(index)
    for key in order:
        last = final_by_spelling[key][-1]
        if chunks[last].assigned:
            return last
    return final_by_spelling[order[0]][-1]


def _binding_collapsible(binding):
    return "#" not in binding.chunk and len(binding.chunk.splitlines()) == 1


def _expanded_file_values(text, environ):
    return _expand_ordered_values(_parse_ordered_entries(text), environ)


def _unrelated_from_expanded(expanded, updates):
    targets = tuple(updates)
    values = {}
    for name, value in expanded.items():
        if not isinstance(name, str):
            continue
        if any(_env_name_matches(name, target) for target in targets):
            continue
        values[name] = value
    return values


def _unrelated_env_values(text, updates, environ):
    return _unrelated_from_expanded(_expanded_file_values(text, environ), updates)


def _rewrite_relevant_name_ids(entries, updates):
    """Names whose values can affect target updates or depend on them."""
    references = {}
    dependents = {}
    for source in (entries, tuple(updates.items())):
        for name, value in source:
            name_id = _env_name_key(name)
            if name_id is None:
                continue
            refs = {_env_name_key(ref) for ref in _value_env_references(value)}
            refs.discard(None)
            references.setdefault(name_id, set()).update(refs)
            for ref in refs:
                dependents.setdefault(ref, set()).add(name_id)
    relevant = set()
    pending = {_env_name_key(name) for name in updates}
    pending.discard(None)
    while pending:
        name_id = pending.pop()
        if name_id in relevant:
            continue
        relevant.add(name_id)
        pending.update(references.get(name_id, set()) - relevant)
        pending.update(dependents.get(name_id, set()) - relevant)
    return relevant


def _rewrite_validation_environments(environ, original_entries, updates):
    proc = dict(environ or {})
    relevant = _rewrite_relevant_name_ids(original_entries, updates)
    try:
        return _projection_environments_for(proc, relevant)
    except ValueError as exc:
        raise _EnvRewriteError("too many environment combinations for semantic verification") from exc


def _validate_rewrite_semantics(
    original_text, candidate_text, updates, environ, environments=None, original_entries=None,
):
    try:
        candidate_bindings = _env_binding_chunks(candidate_text.removeprefix("\ufeff"))
    except _EnvRewriteError as exc:
        raise _EnvRewriteError("candidate binding parse failed") from exc
    if any(binding.error for binding in candidate_bindings):
        raise _EnvRewriteError("candidate contains parse errors")
    try:
        if original_entries is None:
            original_entries = _parse_ordered_entries(original_text)
        candidate_entries = _parse_ordered_entries(candidate_text)
    except StudioError as exc:
        raise _EnvRewriteError("semantic comparison parse failed") from exc
    if environments is None:
        environments = _rewrite_validation_environments(environ, original_entries, updates)
    for env in environments:
        before_expanded = _expand_ordered_values(original_entries, env)
        after_expanded = _expand_ordered_values(candidate_entries, env)
        if _unrelated_from_expanded(before_expanded, updates) != _unrelated_from_expanded(after_expanded, updates):
            raise _EnvRewriteError("unrelated variable values changed")
        candidate_values = _collapse_file_values(after_expanded)
        for name, expected in updates.items():
            if _get_ci(candidate_values, name) != expected:
                raise _EnvRewriteError(f"target value mismatch for {name}")


def _rewrite_env_text(text, updates, environ=None):
    """Update target assignments while preserving dotenv evaluation semantics.

    Only binding(s) controlling the effective value are rewritten in place;
    ordered duplicate definitions, references and annotations stay intact.
    Duplicate bindings are collapsed only when removing them provably leaves
    all unrelated variable results and target values unchanged.
    """
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    body = text[1:] if bom else text
    try:
        chunks = _env_binding_chunks(body)
        if any(binding.error for binding in chunks):
            raise _EnvRewriteError("configuration contains parse errors")
        edited = {}
        primary_indices = set()
        append_names = []
        for name in updates:
            indices = [
                index for index, binding in enumerate(chunks)
                if not binding.error and binding.key is not None and _env_name_matches(binding.key, name)
            ]
            if not indices:
                append_names.append(name)
                continue
            primary = _select_update_binding(chunks, indices)
            edited[primary] = _rewrite_env_binding_value(chunks[primary], updates[name])
            primary_indices.add(primary)
        line_ending = "\r\n" if "\r\n" in body else "\n"

        def assemble(removed=frozenset()):
            merged = "".join(
                edited.get(index, binding.chunk)
                for index, binding in enumerate(chunks) if index not in removed
            )
            additions = [
                f"{name}={json.dumps(updates[name], ensure_ascii=False)}{line_ending}"
                for name in append_names
            ]
            if additions:
                if merged and not merged.endswith(("\n", "\r")):
                    merged += line_ending
                merged += "".join(additions)
            return bom + merged

        try:
            original_entries = _parse_ordered_entries(text)
        except StudioError as exc:
            raise _EnvRewriteError("original semantic parse failed") from exc
        environments = _rewrite_validation_environments(environ, original_entries, updates)
        removed = set()
        candidate = assemble()
        _validate_rewrite_semantics(text, candidate, updates, environ, environments, original_entries)
        eligible = [
            index for index, binding in enumerate(chunks)
            if index not in primary_indices
            and _binding_collapsible(binding)
            and binding.key is not None and not binding.error
            and any(_env_name_matches(binding.key, name) for name in updates)
        ]
        if eligible:
            trial = assemble(set(eligible))
            try:
                _validate_rewrite_semantics(text, trial, updates, environ, environments, original_entries)
            except _EnvRewriteError:
                if len(eligible) <= 16:
                    for index in eligible:
                        individual = assemble(removed | {index})
                        try:
                            _validate_rewrite_semantics(
                                text, individual, updates, environ, environments, original_entries,
                            )
                        except _EnvRewriteError:
                            continue
                        removed.add(index)
                        candidate = individual
            else:
                removed.update(eligible)
                candidate = trial
        return candidate
    except _EnvRewriteError as exc:
        raise StudioError(
            "configParseUnverified",
            "无法可靠按 dotenv 语义更新配置；已取消保存，原文件未修改。请检查配置格式后重试。",
        ) from exc


def _env_assigned_names(text):
    body = text[1:] if text.startswith("\ufeff") else text
    try:
        chunks = _env_binding_chunks(body)
    except _EnvRewriteError as exc:
        raise StudioError(
            "configParseUnverified",
            "无法可靠复核保存后的配置顶层赋值；已取消保存，原文件未修改。",
        ) from exc
    return [binding.key for binding in chunks if not binding.error and binding.assigned and isinstance(binding.key, str)]


def read_env_file(path, environ=None):
    path = Path(path)
    try:
        st = path.stat()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise StudioError(
            "configReadFailed",
            "配置文件存在但无法读取；请检查文件权限后重试。",
        ) from exc
    if not stat.S_ISREG(st.st_mode):
        return {}
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise StudioError(
            "configReadFailed",
            "配置文件存在但无法读取；请检查文件权限后重试。",
        ) from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StudioError(
            "configReadFailed",
            "配置文件不是有效的 UTF-8 文本，无法读取；请检查文件编码后重试。",
        ) from exc
    return _read_env_text(text, environ)


def discover_env_file(cwd):
    directory = Path(cwd).resolve()
    for candidate in (directory, *directory.parents):
        dotenv = candidate / ".env"
        if dotenv.is_file():
            return dotenv.resolve(), candidate.resolve() != directory
    return (directory / ".env").resolve(), False


def _get_ci(mapping, name):
    if name in mapping:
        return mapping[name]
    if os.name == "nt":
        for key, value in mapping.items():
            if _env_name_matches(key, name):
                return value
    return None


def _process_binding_view(proc):
    """Save-relevant process-env view, including blank shadowing entries."""
    view = {}
    for name in (*KEY_NAMES, *ALL_SETTING_NAMES):
        raw = _get_ci(proc, name)
        if raw is None or isinstance(raw, str):
            view[name] = raw
        else:
            view[name] = str(raw)
    return view


def _first_non_blank(merged, names, default="", *, preserve_control=False):
    for name in names:
        raw = _get_ci(merged, name)
        if isinstance(raw, str) and raw.strip():
            if preserve_control and _CONTROL_CHAR_RE.search(raw):
                return raw.strip(" "), name
            return raw.strip(), name
    return default, "default"


def resolve_effective_values(file_values, environ):
    """Effective values for the given file content and process env.

    Same precedence as resolve(): process variable wins over the same-named
    file value, a blank process value shadows the file value, and key
    priority is image-specific -> shared -> legacy Studio alias.
    """
    proc = dict(environ if environ is not None else {})
    merged = {**file_values, **proc}
    key, key_source = _first_non_blank(merged, KEY_NAMES)
    base_url, base_source = _first_non_blank(
        merged, BASE_URL_NAMES, DEFAULT_BASE_URL, preserve_control=True,
    )
    model, model_source = _first_non_blank(merged, MODEL_NAMES, DEFAULT_MODEL)
    protocol, protocol_source = _first_non_blank(merged, PROTOCOL_NAMES, "sensenova")
    return {
        "api_key": key,
        "base_url": base_url.rstrip("/"),
        "model": model,
        "protocol": protocol,
        "key_source": key_source,
        "base_url_source": base_source,
        "model_source": model_source,
        "protocol_source": protocol_source,
    }


_KNOWN_SETTING_NAMES = tuple(dict.fromkeys((*KEY_NAMES, *ALL_SETTING_NAMES)))
_MAX_PROJECTION_VARIABLES = 10
_MAX_PROJECTION_ENVIRONMENTS = 4096
_ABSENT_PROJECTION_VALUE = object()


def _projection_environments_for(proc, relevant):
    keys = sorted((key for key in proc if _env_name_key(key) in relevant), key=str)
    if len(keys) > _MAX_PROJECTION_VARIABLES:
        raise ValueError("too many relevant process variables")
    states = []
    total = 1
    for key in keys:
        value = proc[key]
        if isinstance(value, str):
            choices = [_ABSENT_PROJECTION_VALUE, value]
            if value != "":
                choices.append("")
        else:
            choices = [_ABSENT_PROJECTION_VALUE, value]
        states.append((key, choices))
        total *= len(choices)
        if total > _MAX_PROJECTION_ENVIRONMENTS:
            raise ValueError("too many projected environment combinations")
    environments = [{}]
    for key, choices in reversed(states):
        expanded = []
        for env in environments:
            for choice in choices:
                item = dict(env)
                if choice is not _ABSENT_PROJECTION_VALUE:
                    item[key] = choice
                expanded.append(item)
        environments = expanded
    return environments


def _value_env_references(value):
    if not isinstance(value, str):
        return set()
    return {
        match.group("name") for match in _POSIX_VAR_PATTERN.finditer(value)
        if match.group("name")
    }


def _setting_relevant_name_ids(*entry_lists, roots=_KNOWN_SETTING_NAMES):
    """Process names that can affect effective settings via file references."""
    known = {_env_name_key(name) for name in roots}
    references = {}
    for entries in entry_lists:
        for name, value in entries:
            name_id = _env_name_key(name)
            if name_id is None:
                continue
            refs = {_env_name_key(ref) for ref in _value_env_references(value)}
            refs.discard(None)
            references.setdefault(name_id, set()).update(refs)
    relevant = set()
    pending = set(known)
    while pending:
        name_id = pending.pop()
        if name_id in relevant:
            continue
        relevant.add(name_id)
        pending.update(references.get(name_id, set()) - relevant)
    return relevant


def _check_public_references(entries, environ, private_sources=None, public_used=None):
    # Interpolation reads the previous binding, even for X=...${X}.
    # The final environment instead uses the last exact assignment and, on
    # Windows, the first surviving spelling of each case-insensitive name.
    latest = {}
    edges = []
    for index, (name, value) in enumerate(entries):
        edges.append([(ref, latest.get(ref)) for ref in _value_env_references(value)])
        latest[name] = index
    winners = {}
    for name, index in latest.items():
        if entries[index][1] is not None:
            winners.setdefault(_env_name_key(name), index)
    process = _env_expansion_view(environ)

    def sources(roots):
        pending = [winners[name] for name in roots if name in winners]
        bindings = set()
        aliases = set()
        variables = {name for name in roots if process.get(name)}
        while pending:
            index = pending.pop()
            if index in bindings:
                continue
            bindings.add(index)
            for ref, previous in edges[index]:
                canonical = _env_name_key(ref)
                aliases.add(canonical)
                # Include both a process override and the earlier file value
                # that can take effect when the override is removed.
                if previous is None or process.get(ref):
                    variables.add(canonical)
                if previous is not None:
                    pending.append(previous)
                elif canonical not in ALL_SETTING_NAMES and ref in latest:
                    # An unresolved alias may be supplied externally. Include
                    # its declared upstream aliases, never a later URL default.
                    pending.append(latest[ref])
        return bindings, variables, aliases

    public, public_vars, references = sources(ALL_SETTING_NAMES)
    private, private_vars, private_refs = sources(PRIVATE_SETTING_NAMES)
    leaked_name = None
    if private_sources and public_used:
        for name, digest in private_sources.items():
            if name not in public_used:
                continue
            current = process.get(name)
            if isinstance(current, str) and _private_source_digest(current) == digest:
                leaked_name = name
                break
    if (leaked_name is not None or public & private or public_vars & private_vars or any(
        re.search(r"(?:^|_)(?:KEY|TOKEN|SECRET|PASSWORD)$", name.upper())
        for name in references
    )):
        # agent_environment() fails closed unless every sensitive process
        # source this decision actually looked at is already confirmed.
        # Public references and shadowed private sources never appear in
        # private_hits, so they are collected here at the decision itself;
        # only names present in the process environment can reach a child.
        involved = references | private_refs
        if leaked_name is not None:
            involved.add(leaked_name)
        exc = StudioError(
            "privateConfigReference",
            "地址、模型或协议引用了私有变量。请在配置文件中移除该引用后重新读取。",
        )
        exc.involved_aliases = sorted(
            name for name in involved
            if isinstance(process.get(name), str) and process.get(name)
        )
        raise exc


def _projection_environments(environ, *entry_lists):
    """Every retained-variable subset that can influence effective settings.

    Temporary overrides may be removed in any combination while long-lived
    process variables stay. Enumerating the relevant settings dependencies
    replaces ad-hoc comparisons of only the full environment and an empty one.
    """
    proc = dict(environ or {})
    relevant = _setting_relevant_name_ids(*entry_lists)
    try:
        return _projection_environments_for(proc, relevant)
    except ValueError:
        raise StudioError(
            "configCredentialConflict",
            "相关进程环境变量组合过多，无法可靠确认长期保留后的凭据与端点去向；"
            "已拒绝保存，原文件未修改。请清除临时进程变量并重新读取配置后再保存。",
        ) from None


def _resolve_entries(entries, environ):
    return resolve_effective_values(
        _collapse_file_values(_expand_ordered_values(entries, environ)), environ,
    )


def _binding_process_projection(proc, texts):
    relevant = {_env_name_key(name) for name in _KNOWN_SETTING_NAMES}
    for text in texts:
        if isinstance(text, str):
            relevant.update(_env_name_key(name) for name in _value_env_references(text))
    relevant.discard(None)
    return {
        str(key): proc[key]
        for key in sorted(proc, key=str)
        if _env_name_key(key) in relevant
    }


def _state_binding_text(state):
    content = state.get("content")
    return content.decode("utf-8", "replace") if isinstance(content, bytes) else ""


def resolve_effective(env_file, environ):
    return resolve_effective_values(read_env_file(env_file, environ), environ)


def overriding_process_name(names, environ):
    proc = dict(environ if environ is not None else {})
    for name in names:
        raw = _get_ci(proc, name)
        if isinstance(raw, str) and raw.strip():
            return name
    return None


def _stat_is_reparse(st):
    if os.name == "nt":
        attrs = getattr(st, "st_file_attributes", 0)
        return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    return stat.S_ISLNK(st.st_mode)


def _path_has_reparse_component(path):
    """True when any component of the absolute path is a symlink/junction."""
    path = Path(os.path.abspath(str(path)))
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        try:
            st = os.lstat(current)
        except OSError:
            continue
        if _stat_is_reparse(st):
            return True
    return False


def _target_write_state(target):
    """Existence/identity/content/readability of one file (missing != empty).

    Missing, real zero-byte files and unreadable files stay distinct so a
    read failure can never be mistaken for empty content and overwritten.
    """
    target = Path(target)
    missing = {
        "exists": False, "readable": True, "content": b"", "identity": None,
        "nlink": 0, "reparse": False, "error": None,
    }
    try:
        lst = os.lstat(target)
    except FileNotFoundError:
        return missing
    except OSError as exc:
        return {
            "exists": None, "readable": False, "content": None, "identity": None,
            "nlink": 0, "reparse": None, "error": type(exc).__name__,
        }
    reparse = _stat_is_reparse(lst)
    try:
        st = os.stat(target) if reparse else lst
    except OSError as exc:
        return {
            "exists": True, "readable": False, "content": None, "identity": None,
            "nlink": 0, "reparse": reparse, "error": type(exc).__name__,
        }
    try:
        content = target.read_bytes()
    except OSError as exc:
        return {
            "exists": True, "readable": False, "content": None,
            "identity": (st.st_dev, st.st_ino), "nlink": st.st_nlink,
            "reparse": reparse, "error": type(exc).__name__,
        }
    return {
        "exists": True,
        "readable": True,
        "content": content,
        "identity": (st.st_dev, st.st_ino),
        "nlink": st.st_nlink,
        "reparse": reparse,
        "error": None,
    }


_SAVE_LOCK_TIMEOUT = 10.0
_CONFIG_VERSION_LOCK = threading.Lock()
_CONFIG_VERSIONS = {}
_CONFIG_VERSION_LIMIT = 1024


def _lock_paths(target):
    target = Path(target)
    primary = target.parent / f".{target.name.lstrip('.')}.save.lock"
    paths = [primary]
    legacy = target.parent / f".{target.name}.save.lock"
    if legacy != primary:
        # Also take the legacy doubled-dot lock so an already-running old
        # Studio build and this build serialize even when both start together.
        paths.append(legacy)
    return sorted(paths, key=lambda path: path.name)


def _try_lock(fd):
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fd):
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _locked_target(target):
    """Cooperative cross-process lock(s) for one canonical save target.

    Always acquires the single-dot lock name (ignored by .env.* rules) plus,
    for dotfile targets, the doubled-dot legacy compatibility lock so an
    already-running older Studio build and this build serialize even when
    both start together. Lock files are empty, credential-free and never
    unlinked while shared.
    """
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    paths = _lock_paths(target)
    fds = []
    deadline = time.monotonic() + _SAVE_LOCK_TIMEOUT
    try:
        for path in paths:
            try:
                fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
            except OSError as exc:
                raise StudioError(
                    "saveLockUnavailable",
                    f"无法创建保存锁，已取消保存（{exc.strerror or exc}）。",
                ) from exc
            fds.append(fd)
            while True:
                try:
                    _try_lock(fd)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise StudioError("saveLockUnavailable", "等待其他保存操作超时，请稍后重试。") from None
                    time.sleep(0.05)
        yield paths[0]
    finally:
        for fd in reversed(fds):
            try:
                _unlock(fd)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def _valid_key(key):
    # Bearer credentials must be encodable as a visible ASCII header value.
    return bool(re.fullmatch(r"[!-~]{1,4096}", key))


def validate_effective_image_config(eff):
    """Single pre-flight check before any Runner subprocess is spawned.

    Covers direct CLI calls, web submissions and ACP rewrite-then-generate.
    Studio only executes SenseNova U1.6 with a sensenova protocol; other
    explicit base-layer backends remain available outside Studio.
    """
    if not eff["api_key"]:
        raise StudioError("keyRequired", "请先配置 SenseNova API Key 再执行图像任务。")
    if not _valid_key(eff["api_key"]):
        raise StudioError("invalidKey", "API Key 格式无效。")
    if not is_valid_base_url(eff["base_url"]):
        raise StudioError("invalidBaseURL", f"Base URL 无效（来源 {eff['base_url_source']}）；请修正配置后再执行。")
    if not is_u16_model(eff["model"]):
        raise StudioError(
            "invalidModel",
            f"模型 {eff['model'] or '（空）'}（来源 {eff['model_source']}）不属于 sensenova-u1.6 系列；Studio 仅支持 SenseNova U1.6。",
        )
    if eff["protocol"] != "sensenova":
        raise StudioError(
            "protocolUnsupported",
            f"模型协议 {eff['protocol'] or '（空）'}（来源 {eff['protocol_source']}）不受支持；Studio 仅支持 SenseNova U1.6。",
        )
    dependencies = [name for name in ("httpx", "PIL", "dotenv") if importlib.util.find_spec(name) is None]
    if dependencies:
        raise StudioError(
            "missingImageDependencies",
            "缺少共享图像依赖：" + ", ".join(dependencies) + "；请安装 sn-image-base/requirements.txt 或 sn-image-studio/requirements.txt。",
        )
    return eff


class Configuration:
    _VERSION_TTL = 1800.0

    def __init__(self, env_file=None, environ=None, cwd=None):
        self._environ = environ
        raw_cwd = Path(cwd or Path.cwd())
        # Logical startup directory (keeps links/junctions) and its resolved
        # view. Auto-discovery writes only inside the logical directory; the
        # resolved view is used for reading the discovered source.
        self._start_dir = Path(os.path.abspath(str(raw_cwd)))
        self.cwd = raw_cwd.resolve()
        self._confirmations = {}
        self._private_aliases = set()
        self._private_sources = {}
        initial_env = dict(os.environ if environ is None else environ)
        if env_file is not None:
            explicit_text = str(env_file).strip()
        else:
            raw_env = _get_ci(initial_env, "SN_ENV_FILE")
            explicit_text = raw_env.strip() if isinstance(raw_env, str) else ""
        if explicit_text:
            self.explicit = True
            self.env_file = Path(explicit_text).expanduser().resolve()
            self.discovered_from_parent = False
            self._discovery_conflict = False
            self._target_present_at_discovery = os.path.lexists(self.save_target)
        else:
            self.explicit = False
            self._refresh_discovery()

    def _refresh_discovery(self):
        """Re-run auto-discovery; a parent source plus an existing child target
        is a conflict and is re-discovered instead of being bound to a version.
        """
        self._discovery_conflict = False
        if self.explicit:
            self._target_present_at_discovery = os.path.lexists(self.save_target)
            return
        target = self.save_target
        for _attempt in range(4):
            env_file, from_parent = discover_env_file(self.cwd)
            present = os.path.lexists(target)
            self.env_file = env_file
            self.discovered_from_parent = from_parent
            self._target_present_at_discovery = present
            if not (from_parent and present):
                self._discovery_conflict = False
                return
            self._discovery_conflict = True

    def _discover_and_snapshot(self):
        missing = {
            "exists": False, "readable": True, "content": b"", "identity": None,
            "nlink": 0, "reparse": False, "error": None,
        }
        last_source = last_target = missing
        for _attempt in range(4):
            self._refresh_discovery()
            source_state, target_state = self._snapshot_states()
            last_source, last_target = source_state, target_state
            if self._discovery_conflict:
                continue
            if not self.explicit and self.discovered_from_parent and target_state["exists"]:
                self._discovery_conflict = True
                continue
            return source_state, target_state, False
        self._discovery_conflict = True
        return last_source, last_target, True

    def _process_env(self, environ=None):
        if environ is None:
            environ = os.environ if self._environ is None else self._environ
        return {k: v for k, v in environ.items() if not _env_name_matches(k, "SN_LAUNCH_TOKEN")}

    @property
    def save_target(self):
        if self.explicit:
            return self.env_file
        # Auto-discovery always targets the logical startup directory, never
        # a path reached by resolving a symlink/junction elsewhere.
        return self._start_dir / ".env"

    @staticmethod
    def _same_file(left, right):
        try:
            return Path(left).resolve() == Path(right).resolve()
        except OSError:
            return False

    def _snapshot_states(self):
        """Read source and target once each; same file is sampled only once."""
        target = self.save_target
        source_state = _target_write_state(self.env_file)
        if self._same_file(self.env_file, target):
            return source_state, source_state
        return source_state, _target_write_state(target)

    def _values_from_state(self, state, proc):
        if state.get("exists") is False:
            return {}
        if not state.get("readable", True) or state.get("exists") is None:
            raise StudioError(
                "configReadFailed",
                "配置文件存在但无法读取；请检查文件权限后重试。",
            )
        try:
            text = state["content"].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StudioError(
                "configReadFailed",
                "配置文件不是有效的 UTF-8 文本，无法读取；请检查文件编码后重试。",
            ) from exc
        return _read_env_text(
            text, proc, private_aliases=self._private_aliases,
            private_sources=self._private_sources,
        )

    def agent_environment(self):
        # A hot reload can remove the file reference without removing the
        # secret from the service process. Keep excluding previously used
        # names. A queued task can also outlive a source switch (parent .env
        # to a new child file or back), so discovery is re-run here instead
        # of trusting the file recorded earlier; filtering by a stale source
        # would hand new aliases to ACP unfiltered.
        proc = self._process_env()
        source_state, _target_state, discovery_conflict = self._discover_and_snapshot()
        if discovery_conflict:
            raise StudioError(
                "configDiscoveryConflict",
                "自动发现配置文件时检测到父目录配置与保存目标同时存在或并发变化；已停止为代理或终端准备环境。",
            )
        try:
            self._values_from_state(source_state, proc)
        except StudioError as exc:
            candidates = getattr(exc, "candidate_aliases", None)
            if candidates is None:
                raise
            unconfirmed = {
                _env_name_key(name) for name in candidates
                if _env_name_key(name) not in self._private_aliases
            }
            if unconfirmed:
                raise
        return {name: value for name, value in proc.items()
                if _env_name_key(name) not in self._private_aliases}

    @staticmethod
    def _state_binding(state):
        content = state.get("content")
        identity = state.get("identity")
        is_bytes = isinstance(content, (bytes, bytearray))
        return {
            "exists": state.get("exists"),
            "readable": state.get("readable", True),
            "content_sha256": hashlib.sha256(content).hexdigest() if is_bytes else None,
            "content_size": len(content) if is_bytes else None,
            "identity": list(identity) if isinstance(identity, tuple) else identity,
            "nlink": state.get("nlink"),
            "reparse": state.get("reparse"),
            "error": state.get("error"),
        }

    def _binding(self, proc, source_state, target_state, resolved):
        return {
            "explicit": self.explicit,
            "discovered_from_parent": self.discovered_from_parent,
            "start_dir": str(self._start_dir),
            "cwd": str(self.cwd),
            "source_path": str(self.env_file),
            "source_state": self._state_binding(source_state),
            "target_path": str(self.save_target),
            "target_state": self._state_binding(target_state),
            "effective": {
                name: resolved.get(name)
                for name in (
                    "api_key", "base_url", "model", "protocol",
                    "key_source", "base_url_source", "model_source", "protocol_source",
                )
            },
            "process_config": _process_binding_view(proc),
            "process_projection": _binding_process_projection(
                proc,
                (_state_binding_text(source_state), _state_binding_text(target_state)),
            ),
        }

    @staticmethod
    def _binding_digest(binding):
        payload = json.dumps(binding, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _issue_config_version(self, binding):
        digest = self._binding_digest(binding)
        now = time.monotonic()
        with _CONFIG_VERSION_LOCK:
            for token, entry in _CONFIG_VERSIONS.items():
                if entry["digest"] == digest and entry["expires"] - now >= self._VERSION_TTL / 2:
                    return token
            token = secrets.token_urlsafe(24)
            _CONFIG_VERSIONS[token] = {"digest": digest, "expires": now + self._VERSION_TTL}
            while len(_CONFIG_VERSIONS) > _CONFIG_VERSION_LIMIT:
                _CONFIG_VERSIONS.pop(next(iter(_CONFIG_VERSIONS)))
            return token

    def retire_version(self, token):
        # Called under the same service lock as HTTP saves. If verification
        # overtakes a delayed POST, its old version can no longer authorize it.
        with _CONFIG_VERSION_LOCK:
            _CONFIG_VERSIONS.pop(token, None)
        self._confirmations = {
            key: entry for key, entry in self._confirmations.items()
            if entry.get("config_version") != token
        }

    def resolve_for_version(self, version):
        proc = self._process_env()
        source, target = self._snapshot_states()
        resolved = resolve_effective_values(self._values_from_state(source, proc), proc)
        if not self._verify_config_version(
            version, self._binding(proc, source, target, resolved), require_fresh=False,
        ):
            raise StudioError("configurationChanged", "配置已变化，请重新读取配置后再提交任务。")
        return resolved

    def _verify_config_version(self, token, binding, *, require_fresh=True):
        if not isinstance(token, str) or not token:
            return False
        now = time.monotonic()
        with _CONFIG_VERSION_LOCK:
            entry = _CONFIG_VERSIONS.get(token)
            if entry is None:
                return False
            if require_fresh and entry["expires"] <= now:
                return False
            return entry["digest"] == self._binding_digest(binding)

    def resolve(self, environ=None):
        proc = self._process_env(environ)
        values = self._values_from_state(_target_write_state(self.env_file), proc)
        return resolve_effective_values(values, proc)

    def overridden_fields(self, environ=None):
        proc = self._process_env(environ)
        values = self._values_from_state(_target_write_state(self.env_file), proc)
        return self._overridden_from_values(values, proc)

    @staticmethod
    def _overridden_from_values(file_values, proc):
        names = []
        for group in (KEY_NAMES[:2], BASE_URL_NAMES, MODEL_NAMES, PROTOCOL_NAMES):
            for name in group:
                raw = _get_ci(proc, name)
                if isinstance(raw, str) and raw.strip():
                    file_raw = _get_ci(file_values, name)
                    if file_raw is None or str(file_raw).strip() != raw.strip():
                        names.append(name)
                    break
        return names

    def _blocked_public(self, source_state, reason):
        dependencies = [
            name for name in ("httpx", "PIL", "dotenv") if importlib.util.find_spec(name) is None
        ]
        value = resolve_effective_values({}, {})
        return {
            "configured": False,
            "has_key": False,
            "missing": [reason],
            "base_url": value["base_url"],
            "model": value["model"],
            "protocol": value["protocol"],
            "key_source": "default",
            "base_url_source": "default",
            "env_file": str(self.env_file),
            "env_file_exists": bool(source_state.get("exists")),
            "save_target": str(self.save_target),
            "explicit_env_file": self.explicit,
            "overridden_fields": [],
            "warnings": [reason],
            "image_ready": False,
            "missing_dependencies": dependencies,
            "max_input_images": MAX_INPUT_IMAGES,
        }

    def public(self):
        proc = self._process_env()
        source_state, target_state, discovery_conflict = self._discover_and_snapshot()
        if discovery_conflict:
            return self._blocked_public(
                source_state,
                "自动发现配置文件时检测到父目录配置与保存目标同时存在或并发变化；请重新读取配置后再试。",
            )
        if not source_state.get("readable", True) or source_state.get("exists") is None:
            return self._blocked_public(
                source_state,
                "配置文件存在但无法读取；已停止签发保存版本，请检查文件权限后重试。",
            )
        if not target_state.get("readable", True) or target_state.get("exists") is None:
            return self._blocked_public(
                source_state,
                "保存目标存在但无法读取；已停止签发保存版本，请检查文件权限后重试。",
            )
        try:
            file_values = self._values_from_state(source_state, proc)
        except StudioError as exc:
            return self._blocked_public(source_state, str(exc))
        value = resolve_effective_values(file_values, proc)
        missing = []
        warnings = []
        if not value["api_key"]:
            missing.append("SN_IMAGE_GEN_API_KEY 或 SENSENOVA_API_KEY")
        elif not _valid_key(value["api_key"]):
            missing.append("API Key 格式无效。")
        if not is_valid_base_url(value["base_url"]):
            missing.append("有效的 SN_IMAGE_GEN_BASE_URL（或 SN_BASE_URL）")
        if not is_u16_model(value["model"]):
            missing.append("SN_IMAGE_GEN_MODEL 必须属于 sensenova-u1.6 系列（原配置已保留）")
        if value["protocol"] != "sensenova":
            missing.append("SN_IMAGE_GEN_MODEL_TYPE=sensenova（当前值非 sensenova，原配置已保留）")
        dependencies = [
            name for name in ("httpx", "PIL", "dotenv") if importlib.util.find_spec(name) is None
        ]
        target = self.save_target
        env_file_str = str(self.env_file)
        if self.explicit and not source_state["exists"]:
            warnings.append(f"指定的配置文件不存在：{env_file_str}（不会改读其他项目的 .env）")
        elif self.discovered_from_parent:
            warnings.append(f"当前读取父目录配置 {env_file_str}；保存仅写入 {target}，不修改父项目文件。")
        overridden = self._overridden_from_values(file_values, proc)
        if overridden:
            warnings.append("以下字段由进程环境变量优先控制，保存文件不会覆盖它们：" + ", ".join(overridden))
        for group in (KEY_NAMES[:2], BASE_URL_NAMES, MODEL_NAMES, PROTOCOL_NAMES):
            for name in group:
                raw_proc = _get_ci(proc, name)
                raw_file = _get_ci(file_values, name)
                if raw_proc is not None and not raw_proc.strip() and isinstance(raw_file, str) and raw_file.strip():
                    warnings.append(f"进程环境变量 {name} 已存在但为空字符串，按 override=False 会遮蔽文件中的同名值；请用 Remove-Item Env:{name} 清除该进程变量。")
                    break
        configured = not missing
        binding = self._binding(proc, source_state, target_state, value)
        return {
            "configured": configured,
            "has_key": bool(value["api_key"]),
            "missing": missing,
            "base_url": value["base_url"],
            "model": value["model"],
            "protocol": value["protocol"],
            "key_source": value["key_source"],
            "key_origin": self._key_origin(value, proc),
            "base_url_source": value["base_url_source"],
            "env_file": env_file_str,
            "env_file_exists": source_state["exists"],
            "save_target": str(target),
            "explicit_env_file": self.explicit,
            "overridden_fields": overridden,
            "warnings": warnings,
            "image_ready": configured and not dependencies,
            "missing_dependencies": dependencies,
            "max_input_images": MAX_INPUT_IMAGES,
            "config_version": self._issue_config_version(binding),
        }

    def _execution_env(self, resolved, proc):
        env = dict(proc)
        env["SN_ENV_FILE"] = str(self.env_file)
        env["SN_IMAGE_GEN_BASE_URL"] = resolved["base_url"]
        env["SN_IMAGE_GEN_MODEL"] = resolved["model"]
        # The actual protocol is passed through; incompatible values are
        # rejected by validate_effective_image_config before any spawn.
        env["SN_IMAGE_GEN_MODEL_TYPE"] = resolved["protocol"]
        # Always pin the snapshot credential under the highest-priority name:
        # a later file change (for example adding SN_IMAGE_GEN_API_KEY while
        # the snapshot key came from a process variable) must never override
        # the credential a task was validated with. An empty snapshot key stays
        # unset so the child resolution matches that empty state.
        if resolved["api_key"]:
            env["SN_IMAGE_GEN_API_KEY"] = resolved["api_key"]
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def execution_context(self, resolved=None, environ=None):
        """One immutable execution snapshot: effective config + child env.

        Built from a single resolution so the task fingerprint check,
        pre-flight validation, redaction and the Runner environment all
        describe the same configuration version.
        """
        proc = self._process_env(environ)
        if resolved is None:
            values = self._values_from_state(_target_write_state(self.env_file), proc)
            resolved = resolve_effective_values(values, proc)
        return {"effective": dict(resolved), "env": self._execution_env(resolved, proc)}

    def runner_env(self, environ=None):
        proc = self._process_env(environ)
        values = self._values_from_state(_target_write_state(self.env_file), proc)
        resolved = resolve_effective_values(values, proc)
        return self._execution_env(resolved, proc)

    _CONFIRM_TTL = 300.0

    @staticmethod
    def _config_version_digest(resolved):
        payload = {name: resolved.get(name) for name in ("api_key", "base_url", "model", "protocol")}
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    @staticmethod
    def _key_digest(api_key):
        return hashlib.sha256(api_key.encode("utf-8")).hexdigest()

    @staticmethod
    def _key_origin(resolved, proc):
        value = resolved.get("api_key")
        if not value:
            return None
        name = resolved.get("key_source")
        raw = _get_ci(proc, name) if name else None
        if isinstance(raw, str) and raw.strip():
            return "process"
        return "file"

    def _projected_credential_views(self, source_entries, post_entries, proc):
        views = []
        for environ in _projection_environments(proc, source_entries, post_entries):
            views.append((
                _resolve_entries(source_entries, environ),
                _resolve_entries(post_entries, environ),
                environ,
            ))
        return views

    def _credential_identity(self, resolved, environ):
        return (
            resolved["api_key"],
            resolved["key_source"],
            self._key_origin(resolved, environ),
        )

    @staticmethod
    def _endpoint_authorization_public(view, origin):
        source = view.get("key_source") if isinstance(view, dict) else None
        if source not in KEY_NAMES:
            source = None
        if origin not in {"file", "process"}:
            origin = None
        if source is None or origin is None:
            return {"source": None, "origin": None}
        return {"source": source, "origin": origin}

    def _endpoint_reuse_requirements(self, views):
        """Map reused (credential, source, origin, old endpoint, new endpoint)."""
        requirements = {}
        for before, after, environ in views:
            if not before["api_key"] or after["api_key"] != before["api_key"]:
                continue
            if after["base_url"] == before["base_url"]:
                continue
            before_identity = self._credential_identity(before, environ)
            identity = (*before_identity, before["base_url"], after["base_url"])
            requirements.setdefault(identity, before)
        return requirements

    def _prune_confirmations(self):
        now = time.monotonic()
        self._confirmations = {
            token: entry for token, entry in self._confirmations.items()
            if entry["expires"] > now
        }

    def _issue_endpoint_confirmation(
        self, current, target_endpoint, target_key, binding=None, *,
        key_origin=None, key_action=None, config_version=None,
    ):
        self._prune_confirmations()
        token = secrets.token_urlsafe(18)
        self._confirmations[token] = {
            "config_version": config_version,
            "base_version": self._config_version_digest(current),
            "binding_digest": None if binding is None else self._binding_digest(binding),
            "endpoint": target_endpoint,
            "key_digest": self._key_digest(target_key),
            "key_source": current.get("key_source"),
            "key_origin": key_origin,
            "key_action": key_action,
            "expires": time.monotonic() + self._CONFIRM_TTL,
        }
        return token

    def _consume_endpoint_confirmation(
        self, token, current, target_endpoint, target_key, binding=None, *,
        key_origin=None, key_action=None, config_version=None,
    ):
        """One-time confirmation bound to the issued version, snapshot, endpoint, key, source and action."""
        if not isinstance(token, str) or not token:
            return False
        entry = self._confirmations.pop(token, None)
        if entry is None or entry["expires"] <= time.monotonic():
            return False
        if binding is not None and entry.get("binding_digest") != self._binding_digest(binding):
            return False
        return (
            entry.get("config_version") == config_version
            and entry["base_version"] == self._config_version_digest(current)
            and entry["endpoint"] == target_endpoint
            and entry["key_digest"] == self._key_digest(target_key)
            and entry.get("key_source") == current.get("key_source")
            and entry.get("key_origin") == key_origin
            and entry.get("key_action") == key_action
        )

    def save(self, body, *, allow_legacy_reuse=False, require_version=False):
        """Validate and atomically publish the save target.

        The source and target are sampled once as one snapshot; the same file
        is read only once. Inside the cooperative lock both are re-read and
        must match that snapshot before any value is computed or written.
        Discovery remembers whether the target existed; a late target is a
        conflict even when empty, while a preexisting empty file can be filled.
        A config version (when required by the HTTP path) is verified in-lock
        against the snapshot, without exposing any key-derived digest.
        """
        if not isinstance(body, dict):
            raise StudioError("invalidConfig", "配置必须是 JSON 对象。")
        target = self.save_target
        proc = self._process_env()
        source_state, target_state = self._snapshot_states()
        if not source_state.get("readable", True) or source_state.get("exists") is None:
            raise StudioError("configReadFailed", "配置文件存在但无法读取，已取消保存；请检查文件权限后重试。")
        if not target_state.get("readable", True) or target_state.get("exists") is None:
            raise StudioError("configReadFailed", "保存目标存在但无法读取，已取消保存；请检查文件权限后重试。")
        if self._discovery_conflict:
            raise StudioError(
                "saveTargetConflict",
                "自动发现配置文件时检测到父目录配置与保存目标冲突，已阻止写入；请重新读取配置后重试。",
            )
        if target_state["exists"] != self._target_present_at_discovery:
            raise StudioError(
                "saveTargetConflict",
                "保存目标在配置读取期间被并发创建、删除或替换，已阻止写入；请重新读取配置后重试。",
            )
        if not self.explicit and self.discovered_from_parent and (
            self._target_present_at_discovery or target_state["exists"]
        ):
            raise StudioError(
                "saveTargetConflict",
                "读取的父目录配置与已存在的子目录保存目标不能同时作为保存依据，已阻止写入；请重新读取配置后重试。",
            )
        if self.discovered_from_parent and target.resolve() == self.env_file.resolve():
            raise StudioError("saveTargetConflict", "保存目标与读取的父目录配置指向同一文件，已阻止写入。")
        if not self.explicit and _path_has_reparse_component(target):
            raise StudioError(
                "saveTargetConflict",
                "启动目录或保存目标包含符号链接/目录联接，无法保证写入本目录；已阻止自动写入，请显式指定配置文件。",
            )
        baseline = target_state
        if not self.explicit and baseline["exists"] and baseline["nlink"] > 1:
            raise StudioError("saveTargetConflict", "保存目标存在多个硬链接，已阻止覆盖；请先确认该文件。")
        current = resolve_effective_values(self._values_from_state(source_state, proc), proc)
        key = body.get("api_key", "")
        base_url = body.get("base_url", current["base_url"])
        model = body.get("model", current["model"])
        if not all(isinstance(v, str) for v in (key, base_url, model)):
            raise StudioError("invalidConfigFields", "配置字段必须是字符串。")
        raw_base_url = base_url
        if _CONTROL_CHAR_RE.search(raw_base_url):
            raise StudioError("invalidBaseURL", "请填写不含控制字符、凭据、查询参数的 API Base URL。")
        # Match the browser before trimming. Only ordinary spaces can mean
        # "leave blank"; invisible controls must never change consent.
        key, base_url, model = key.strip(" "), base_url.strip().rstrip("/"), model.strip()
        if not key and not current["api_key"]:
            raise StudioError("keyRequired", "请填写 API Key。")
        if key and not _valid_key(key):
            raise StudioError("invalidKey", "API Key 格式无效。")
        if not is_valid_base_url(base_url):
            raise StudioError("invalidBaseURL", "请填写不含凭据、查询参数的 API Base URL。")
        if not is_u16_model(model) or len(model) > 120:
            raise StudioError("invalidModel", "模型名须属于 sensenova-u1.6 系列，具体型号以账号可用项为准。")
        updates = {
            "SN_IMAGE_GEN_BASE_URL": base_url,
            "SN_IMAGE_GEN_MODEL": model,
            "SN_IMAGE_GEN_MODEL_TYPE": "sensenova",
        }
        if key:
            updates["SN_IMAGE_GEN_API_KEY"] = key
        with _locked_target(target):
            locked_source, locked_target = self._snapshot_states()
            if (not locked_source.get("readable", True) or locked_source.get("exists") is None
                    or not locked_target.get("readable", True) or locked_target.get("exists") is None):
                raise StudioError("configReadFailed", "配置文件在保存期间无法读取，已取消保存；请检查文件权限后重试。")
            if locked_source != source_state or locked_target != target_state:
                raise StudioError("saveTargetConflict", "配置或保存目标在此次保存期间已被其他进程修改，请重读配置后重试。")
            if not self.explicit and locked_target["exists"] and (
                locked_target["reparse"] or locked_target["nlink"] > 1
            ):
                raise StudioError("saveTargetConflict", "保存目标在保存期间变为链接或多硬链接文件，已阻止写入。")
            state = locked_target
            binding = self._binding(proc, locked_source, locked_target, current)
            if require_version and not self._verify_config_version(body.get("config_version"), binding):
                raise StudioError("configVersionConflict", "配置版本已变化或页面版本过旧；请刷新页面或重启服务，并重新读取配置后再保存。")
            if locked_source["exists"]:
                try:
                    source_text = locked_source["content"].decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise StudioError(
                        "configReadFailed",
                        "读取的配置文件不是有效的 UTF-8 文本，无法读取；已取消保存。请检查文件编码后重试。",
                    ) from exc
            else:
                source_text = ""
            if state["exists"]:
                try:
                    text = state["content"].decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise StudioError(
                        "configReadFailed",
                        "保存目标不是有效的 UTF-8 文本，无法读取；已取消保存。请检查文件编码后重试。",
                    ) from exc
            else:
                text = ""
            merged_text = _rewrite_env_text(text, updates, proc)
            post_values = _read_env_text(merged_text, proc, private_sources=dict(self._private_sources))
            effective = resolve_effective_values(post_values, proc)
            persist_before = resolve_effective_values(_read_env_text(text, {}), {})
            persist_after = resolve_effective_values(_read_env_text(merged_text, {}), {})
            persist_origin_before = self._key_origin(persist_before, {})
            persist_origin_after = self._key_origin(persist_after, {})
            if persist_after["base_url"] != base_url:
                raise StudioError(
                    "configParseUnverified",
                    "无法确认持久化文件中的 Base URL 与提交值一致；已取消保存，原文件未修改。",
                )
            if persist_after["model"] != model:
                raise StudioError(
                    "configParseUnverified",
                    "无法确认持久化文件中的模型名与提交值一致；已取消保存，原文件未修改。",
                )
            if persist_after["protocol"] != "sensenova":
                raise StudioError(
                    "configParseUnverified",
                    "无法确认持久化文件中的协议配置；已取消保存，原文件未修改。",
                )
            if key:
                assigned_names = _env_assigned_names(merged_text)
                dedicated = any(
                    _env_name_matches(name, "SN_IMAGE_GEN_API_KEY") for name in assigned_names
                )
                file_key = _get_ci(post_values, "SN_IMAGE_GEN_API_KEY")
                valid_key = (
                    dedicated
                    and file_key == key
                    and effective["api_key"] == key
                    and effective["key_source"] == "SN_IMAGE_GEN_API_KEY"
                    and self._key_origin(effective, proc) == "file"
                    and persist_after["api_key"] == key
                    and persist_after["key_source"] == "SN_IMAGE_GEN_API_KEY"
                    and persist_origin_after == "file"
                )
                if not valid_key:
                    process_dedicated = _get_ci(proc, "SN_IMAGE_GEN_API_KEY")
                    process_winner = overriding_process_name(KEY_NAMES, proc)
                    if process_dedicated is not None:
                        winner = "SN_IMAGE_GEN_API_KEY"
                        suffix = (
                            "（其值为空时同样会按 override=False 遮蔽文件同名项）"
                            if isinstance(process_dedicated, str) and not process_dedicated.strip()
                            else ""
                        )
                    else:
                        winner = process_winner
                        suffix = ""
                    if winner is not None:
                        raise StudioError(
                            "keyOverriddenByProcess",
                            f"进程环境变量 {winner} 会遮蔽文件中的新 Key{suffix}，保存后不会生效；请先清除该进程变量（例如 Remove-Item Env:{winner}）再保存。",
                        )
                    raise StudioError(
                        "configParseUnverified",
                        "无法确认顶层专用 API Key 字段已写入并生效；已取消保存，原文件未修改。请检查配置格式后重试。",
                    )
            elif (
                persist_after["api_key"] != persist_before["api_key"]
                or persist_after["key_source"] != persist_before["key_source"]
                or persist_origin_after != persist_origin_before
            ):
                raise StudioError(
                    "configParseUnverified",
                    "保存会改变去除临时进程变量后的持久化凭据；已取消保存，原文件未修改。",
                )
            if base_url != effective["base_url"]:
                winner = overriding_process_name(BASE_URL_NAMES, proc) or "SN_IMAGE_GEN_BASE_URL"
                raise StudioError(
                    "baseURLOverriddenByProcess",
                    f"进程环境变量 {winner} 会遮蔽文件中的 Base URL，保存后不会生效；请先清除该进程变量再保存。",
                )
            if model != effective["model"]:
                winner = overriding_process_name(MODEL_NAMES, proc) or "SN_IMAGE_GEN_MODEL"
                raise StudioError(
                    "modelOverriddenByProcess",
                    f"进程环境变量 {winner} 会遮蔽文件中的模型名，保存后不会生效；请先清除该进程变量再保存。",
                )
            if not key and (
                effective["api_key"] != current["api_key"]
                or effective["key_source"] != current["key_source"]
                or self._key_origin(effective, proc) != self._key_origin(current, proc)
            ):
                raise StudioError(
                    "childKeyRequired",
                    "未填写新 Key，但写入后生效凭据的来源或值会改变（可能改用进程环境变量或失去现有凭据）；请明确填写要保存的 API Key 后再试。",
                )
            conflict_message = (
                "进程覆盖、继承或长期环境视图中的既有凭据、来源或原端点不一致，"
                "保存可能把既有凭据静默改绑到新端点；已拒绝保存，原文件未修改。"
                "请清除相关临时进程变量并重新读取配置后再确认。"
            )
            source_entries = _parse_ordered_entries(source_text)
            post_entries = _parse_ordered_entries(merged_text)
            views = self._projected_credential_views(source_entries, post_entries, proc)
            if key:
                for before, after, environ in views:
                    before_identity = self._credential_identity(before, environ)
                    after_identity = self._credential_identity(after, environ)
                    if before_identity == after_identity:
                        continue
                    if after["api_key"] != key:
                        raise StudioError(
                            "configCredentialConflict",
                            "显式填写的新 Key 在部分环境变量组合中未能生效，且该组合的凭据或来源发生变化；"
                            "已拒绝保存，原文件未修改。请清除相关临时进程变量并重新读取配置后再保存。",
                        )
                    if after["base_url"] != base_url:
                        raise StudioError(
                            "configCredentialConflict",
                            "显式填写的新 Key 在部分环境变量组合中会被发送到你提交的 Base URL 之外"
                            "（其他、回退或默认端点）；已拒绝保存，原文件未修改。"
                            "请清除相关临时进程变量并重新读取配置后再保存。",
                        )
            if not key:
                for before, after, environ in views:
                    before_identity = self._credential_identity(before, environ)
                    after_identity = self._credential_identity(after, environ)
                    if before["api_key"]:
                        if after["api_key"] and before_identity != after_identity:
                            raise StudioError("configCredentialConflict", conflict_message)
                    elif after["api_key"]:
                        raise StudioError("configCredentialConflict", conflict_message)
            requirements = self._endpoint_reuse_requirements(views)
            auth_view = None
            auth_endpoint = None
            auth_key = None
            auth_origin = None
            if requirements:
                if len(requirements) != 1:
                    raise StudioError("configCredentialConflict", conflict_message)
                identity, anchor = next(iter(requirements.items()))
                req_key, req_source, req_origin, _req_from, req_target = identity
                if req_target != base_url:
                    raise StudioError("configCredentialConflict", conflict_message)
                if key:
                    if req_key != key:
                        raise StudioError("configCredentialConflict", conflict_message)
                else:
                    if (req_key, req_source, req_origin) != self._credential_identity(current, proc):
                        raise StudioError("configCredentialConflict", conflict_message)
                auth_view = anchor
                auth_endpoint = req_target
                auth_key = req_key
                auth_origin = req_origin
            if auth_view is not None:
                key_action = "refill" if key else "keep"
                submitted_token = body.get("endpoint_confirmation_token")
                confirmed = False
                confirmation_invalid = False
                if submitted_token:
                    confirmed = self._consume_endpoint_confirmation(
                        submitted_token, auth_view, auth_endpoint, auth_key, binding,
                        key_origin=auth_origin, key_action=key_action,
                        config_version=body.get("config_version"),
                    )
                    if not confirmed:
                        confirmation_invalid = True
                if not confirmed and allow_legacy_reuse and body.get("allow_endpoint_key_reuse") is True:
                    confirmed = True
                if not confirmed:
                    issued = self._issue_endpoint_confirmation(
                        auth_view, auth_endpoint, auth_key, binding,
                        key_origin=auth_origin, key_action=key_action,
                        config_version=body.get("config_version"),
                    )
                    params = {
                        "confirmation_token": issued,
                        "key_action": key_action,
                        "confirmation_expires_seconds": int(self._CONFIRM_TTL),
                        "authorization": self._endpoint_authorization_public(
                            auth_view, auth_origin,
                        ),
                    }
                    if confirmation_invalid:
                        params["confirmation_invalid"] = True
                    message = (
                        "本次填写的 Key 与既有凭据相同。请确认将该 Key 用于新端点。"
                        if key else "Key 已留空。请确认将当前凭据用于新端点。"
                    )
                    raise StudioError("endpointKeyConfirm", message, **params)
            proc_key = overriding_process_name(KEY_NAMES, proc) is not None
            target_has_key = False
            for name in KEY_NAMES:
                raw = _get_ci(post_values, name)
                if isinstance(raw, str) and raw.strip():
                    target_has_key = True
                    break
            if not key and not target_has_key and not proc_key and current["api_key"]:
                raise StudioError(
                    "childKeyRequired",
                    "当前凭据仅来自本子项目之外的配置文件，保存后不会写入该凭据，运行将失去凭据；请填写子项目专用 Key，或显式指定该文件为配置源。",
                )
            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="\n", dir=target.parent,
                    prefix=f".{target.name.lstrip('.')}.", suffix=".tmp", delete=False,
                ) as stream:
                    temp_path = Path(stream.name)
                    stream.write(merged_text)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(temp_path, 0o600)
                after_source, after_target = self._snapshot_states()
                if (not after_source.get("readable", True) or after_source.get("exists") is None
                        or not after_target.get("readable", True) or after_target.get("exists") is None):
                    raise StudioError("configReadFailed", "配置文件在替换前无法读取，已取消保存；请检查文件权限后重试。")
                if after_source != locked_source or after_target != locked_target:
                    raise StudioError("saveTargetConflict", "配置或保存目标在替换前发生变化，请重读配置后重试。")
                if state["exists"]:
                    os.replace(temp_path, target)
                    temp_path = None
                else:
                    try:
                        os.link(temp_path, target)
                    except FileExistsError as exc:
                        raise StudioError("saveTargetConflict", "保存目标在保存期间被并发创建，已阻止覆盖；请重试保存。") from exc
                    except OSError as exc:
                        raise StudioError(
                            "saveTargetConflict",
                            f"当前文件系统无法独占创建保存目标，已取消写入（{exc.strerror or exc}）。",
                        ) from exc
            finally:
                if temp_path is not None:
                    temp_path.unlink(missing_ok=True)
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
        self.env_file = target
        self.discovered_from_parent = False
        self._discovery_conflict = False
        self._target_present_at_discovery = True
        try:
            return self.public()
        except Exception as exc:
            raise StudioError("configSaveUnconfirmed", "配置写入后无法读取，请重新核实。") from exc
