"""Bootstrap the portable renderer in a writable cache, then run the host CLI.

The shared interpreter only manages the cache and launches Node; Node uses the
dedicated cache venv via TEXT_PYTHON. Legacy interpreter.txt files are ignored.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNTIME = HERE / "runtime"
REQUIREMENTS = RUNTIME / "requirements.txt"
PACKAGE_LOCK = RUNTIME / "package-lock.json"
CACHE_LAYOUT_VERSION = 2
PYTHON_IMPORT_CHECK = (
    "import PIL, fontTools, uharfbuzz, pathops, scipy, cv2, numpy; print('py-deps-ok')"
)
NODE_REQUIRE_CHECK = (
    "require('sharp');require('mathjax-full/js/mathjax.js');console.log('node-deps-ok')"
)


def venv_python(venv_dir: Path) -> Path:
    relative = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    return Path(venv_dir).absolute() / relative


def resolve_node() -> str | None:
    return shutil.which("node")


def resolve_npm(node_path: str | None = None) -> str | None:
    if os.name == "nt":
        for name in ("npm.cmd", "npm.bat", "npm.exe"):
            found = shutil.which(name)
            if found:
                return found
        if node_path:
            sibling = Path(node_path).parent / "npm.cmd"
            if sibling.is_file():
                return str(sibling)
        found = shutil.which("npm")
        if found and Path(found).suffix.lower() in {".cmd", ".bat", ".exe"}:
            return found
        return None
    return shutil.which("npm")


def resolve_uv() -> str | None:
    return shutil.which("uv.exe" if os.name == "nt" else "uv") or shutil.which("uv")


def child_env(extra=None) -> dict:
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    if extra:
        env.update(extra)
    return env


def probe_node(node: str | None) -> tuple[str, int, str]:
    if not node:
        return "not found", 0, ""
    try:
        ver = subprocess.run(
            [node, "--version"], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=20, check=False,
        ).stdout.strip()
        abi = subprocess.run(
            [node, "-p", "process.versions.modules"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=20, check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "error", 0, ""
    try:
        major = int(ver.lstrip("v").split(".")[0])
    except ValueError:
        major = 0
    return ver or "unknown", major, abi


def cache_paths(cache: Path, abi: str) -> tuple[Path, Path]:
    payload = {
        "layout": CACHE_LAYOUT_VERSION,
        "platform": sys.platform,
        "os_name": os.name,
        "machine": platform.machine().lower(),
        "python_exe": str(Path(sys.executable).absolute()),
        "python_version": list(sys.version_info[:3]),
        "node_abi": abi,
        "package_lock_sha256": hashlib.sha256(PACKAGE_LOCK.read_bytes()).hexdigest(),
        "requirements_sha256": hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest(),
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    base = cache / f"v{CACHE_LAYOUT_VERSION}-{digest[:24]}"
    return base, venv_python(base / "venv")


def verify_python_deps(python: Path, base: Path, timeout: float = 120) -> tuple[bool, str]:
    if not python.is_file():
        return False, "venv python executable is missing"
    try:
        result = subprocess.run(
            [str(python), "-B", "-c", PYTHON_IMPORT_CHECK],
            cwd=str(base), env=child_env(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"python dependency check failed: {type(exc).__name__}"
    if result.returncode == 0 and "py-deps-ok" in result.stdout:
        return True, "python modules verified"
    detail = (result.stderr or result.stdout or "").strip()[-400:]
    return False, f"python modules failed: {detail}"


def verify_node_deps(base: Path, node: str | None, timeout: float = 60) -> tuple[bool, str]:
    if not node:
        return False, "node is missing"
    for package in ("sharp", "mathjax-full"):
        if not (base / "node_modules" / package).is_dir():
            return False, f"node_modules/{package} is missing"
    try:
        result = subprocess.run(
            [node, "-e", NODE_REQUIRE_CHECK],
            cwd=str(base), env=child_env(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"node dependency check failed: {type(exc).__name__}"
    if result.returncode == 0 and "node-deps-ok" in result.stdout:
        return True, "sharp and mathjax-full verified"
    detail = (result.stderr or result.stdout or "").strip()[-400:]
    return False, f"node modules failed: {detail}"


def runtime_status(base: Path, python: Path, node: str | None) -> tuple[bool, str]:
    if not (base / "ready").is_file():
        return False, "not installed for this cache key"
    py_ok, py_detail = verify_python_deps(python, base)
    if not py_ok:
        return False, py_detail
    node_ok, node_detail = verify_node_deps(base, node)
    if not node_ok:
        return False, node_detail
    return True, "dependencies verified"


@contextlib.contextmanager
def exclusive_lock(lock_path: Path, timeout: float = 1800):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    stream = open(lock_path, "a+b")  # noqa: SIM115
    deadline = time.monotonic() + timeout
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt

            while not acquired:
                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for setup lock {lock_path}") from exc
                    time.sleep(0.25)
        else:
            import fcntl

            while not acquired:
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for setup lock {lock_path}") from exc
                    time.sleep(0.25)
        yield
    finally:
        try:
            if acquired:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()


def rmtree_retry(path: Path) -> None:
    for attempt in range(5):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt == 4:
                raise
            time.sleep(0.4 * (attempt + 1))


def doctor(cache: Path, node: str | None) -> int:
    """Report prerequisites without installing or downloading anything."""
    checks = []

    def add(name, ok, detail):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    python_ok = sys.version_info >= (3, 10)
    add("python", python_ok, f"{sys.version.split()[0]} ({sys.executable})" + ("" if python_ok else " (need 3.10+)"))
    node_ver, node_major, abi = probe_node(node)
    add("node", bool(node) and node_major >= 22, f"{node_ver} ({node})" if node else "not found on PATH; install Node.js 22+")
    npm_cmd = resolve_npm(node)
    uv_cmd = resolve_uv()
    add("npm", bool(npm_cmd), (npm_cmd or "not found on PATH") + " (needed for setup)")
    add("uv", bool(uv_cmd), (uv_cmd or "not found on PATH") + " (needed for setup)")

    cache_ok = False
    try:
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cache):
            pass
        cache_ok = True
    except OSError as error:
        cache_ok = False
        add("cache", False, f"{cache}: {error}")
    if cache_ok:
        add("cache", True, str(cache))

    base, python = cache_paths(cache, abi)
    ready_ok, ready_detail = runtime_status(base, python, node)
    add("dependencies", ready_ok, str(base) + " (" + ready_detail + ")")
    ready_to_run = bool(python_ok and node and node_major >= 22 and cache_ok and ready_ok)
    install_tools_ready = bool(npm_cmd and uv_cmd)
    if ready_to_run and not install_tools_ready:
        next_step = "Cache is ready for offline reuse; install npm/uv only to build another runtime cache."
    elif ready_to_run:
        next_step = None
    elif not (node and node_major >= 22) or not python_ok or not cache_ok:
        next_step = "Fix Python 3.10+, Node.js 22+ and cache writability checks first; host.py doctor never installs them."
    elif not install_tools_ready:
        next_step = f"Missing setup tools (npm={bool(npm_cmd)}, uv={bool(uv_cmd)}); install them or point LAYER_SKILL_CACHE at a prepared cache."
    else:
        next_step = f"Run host.py setup with this Python to install into {base}; LAYER_SKILL_CACHE={cache}."
    print(json.dumps({
        "status": "ready" if ready_to_run else "missing",
        "ready": ready_to_run,
        "cache_ready": ready_ok,
        "install_tools_ready": install_tools_ready,
        "checks": checks,
        "cache_dir": str(base),
        "launcher_python": str(Path(sys.executable).absolute()),
        "next": next_step,
    }, ensure_ascii=False, indent=2))
    return 0 if ready_to_run else 1


def run_checked(argv, cwd, label, timeout=1800):
    try:
        result = subprocess.run(
            [str(a) for a in argv], cwd=str(cwd) if cwd else None, env=child_env(),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{label} timed out after {timeout} seconds") from exc
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "").strip()[-1500:]
        raise RuntimeError(f"{label} failed (exit {result.returncode}): {tail}")
    return result


def setup_runtime(cache: Path, node: str | None, base: Path, python: Path, node_major: int) -> int:
    if sys.version_info < (3, 10):
        raise SystemExit("Select Python 3.10 or newer for host.py setup.")
    if not node or node_major < 22:
        raise SystemExit("Install Node.js 22+ and place node on PATH before running host.py setup.")
    ready_ok, _ = runtime_status(base, python, node)
    if ready_ok:
        print(f"Runtime ready: {base}")
        return 0
    uv_cmd = resolve_uv()
    npm_cmd = resolve_npm(node)
    if not uv_cmd:
        raise SystemExit("uv is required on PATH for first-time setup (or point LAYER_SKILL_CACHE to a prepared cache for offline reuse).")
    if not npm_cmd:
        raise SystemExit("npm is required alongside Node.js for first-time setup (or point LAYER_SKILL_CACHE to a prepared cache).")

    cache.mkdir(parents=True, exist_ok=True)
    try:
        with exclusive_lock(cache / f".{base.name}.setup.lock"):
            ready_ok, _ = runtime_status(base, python, node)
            if ready_ok:
                print(f"Runtime ready: {base}")
                return 0
            base.mkdir(parents=True, exist_ok=True)
            (base / "ready").unlink(missing_ok=True)
            venv_dir = base / "venv"
            if venv_dir.exists():
                rmtree_retry(venv_dir)
            node_modules_dir = base / "node_modules"
            if node_modules_dir.exists():
                # A killed npm ci can leave partial trees that npm fails to
                # remove reliably on Windows with ENOTEMPTY; clean first.
                rmtree_retry(node_modules_dir)
            for name in ("package.json", "package-lock.json"):
                shutil.copyfile(RUNTIME / name, base / name)
            run_checked([npm_cmd, "ci", "--no-audit", "--no-fund"], base, "npm ci")
            run_checked([uv_cmd, "venv", "--python", str(Path(sys.executable).absolute()), venv_dir], base, "uv venv")
            run_checked([uv_cmd, "pip", "install", "--python", python, "-r", REQUIREMENTS.resolve()], base, "uv pip install")
            run_checked([uv_cmd, "pip", "check", "--python", python], base, "uv pip check")
            py_ok, py_detail = verify_python_deps(python, base)
            if not py_ok:
                raise RuntimeError(py_detail)
            node_ok, node_detail = verify_node_deps(base, node)
            if not node_ok:
                raise RuntimeError(node_detail)
            marker_tmp = None
            try:
                # Exclusive unique temp in the same directory, fully written
                # and closed before the atomic replace publishes it.
                fd, tmp_name = tempfile.mkstemp(dir=base, prefix=f".ready-{os.getpid()}-", suffix=".tmp")
                marker_tmp = Path(tmp_name)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(json.dumps(
                        {"layout": CACHE_LAYOUT_VERSION, "python": str(Path(sys.executable).absolute()), "created_at": time.time()},
                        ensure_ascii=False,
                    ))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(marker_tmp, 0o600)
                os.replace(marker_tmp, base / "ready")
                marker_tmp = None
            finally:
                # Only this process's unpublished temp file is removed, inside
                # the lock; other markers and the published ready stay intact.
                if marker_tmp is not None:
                    marker_tmp.unlink(missing_ok=True)
    except SystemExit:
        raise
    except Exception as exc:
        # The lock was already released here, so another process may have
        # published a fresh ready marker; failures must never touch it.
        # Lock timeouts and lock-open errors also land here without ever
        # holding the lock -- the cache is left exactly as found.
        raise SystemExit(f"Layer runtime setup failed: {exc}") from exc
    print(f"Runtime ready: {base}")
    return 0


USAGE = (
    "host.py doctor | setup | plan-prompt | prepare --input IMG --plan JSON --run NEW_DIR [--jobs N] "
    "| render-local --run DIR [--fonts DIR] [--jobs N] | tasks --run DIR | import --run DIR --batch JSON "
    "| finish --run DIR [--fonts DIR] [--jobs N] | editor --run DIR [--port N]\n"
    "Local rendering defaults to min(available CPUs, pending script layers). Use --jobs N to set the layer limit."
)


def sync_script_tree(base: Path) -> Path:
    files = sorted(
        p for p in HERE.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and "node_modules" not in p.parts and p.suffix != ".pyc"
    )
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.relative_to(HERE).as_posix().encode("utf-8") + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    target = base / digest.hexdigest()[:20]
    if not target.is_dir():
        with tempfile.TemporaryDirectory(dir=base) as temp:
            tree = Path(temp) / "scripts"
            shutil.copytree(HERE, tree, ignore=shutil.ignore_patterns("__pycache__", "node_modules", "*.pyc"))
            try:
                tree.rename(target)
            except OSError:
                if not target.is_dir():
                    raise
    return target


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = sys.argv[1:]
    cache = Path(os.environ.get("LAYER_SKILL_CACHE") or (Path.home() / ".cache" / "sn-image-to-layers")).expanduser().resolve()
    if args and args[0] == "doctor":
        raise SystemExit(doctor(cache, resolve_node()))
    if args and args[0] == "plan-prompt":
        sys.stdout.buffer.write((HERE.parent / "references" / "planning.md").read_bytes())
        sys.stdout.buffer.flush()
        return
    if not args or args[0] in ("--help", "-h"):
        print(USAGE)
        return
    if sys.version_info < (3, 10):
        raise SystemExit("Select Python 3.10 or newer for host.py.")
    node = resolve_node()
    _, node_major, abi = probe_node(node)
    base, python = cache_paths(cache, abi)
    if args[0] == "setup":
        raise SystemExit(setup_runtime(cache, node, base, python, node_major))
    if not node or node_major < 22:
        raise SystemExit("Install Node.js 22+ and place node on PATH.")
    probe = subprocess.run(
        [node, str(HERE / "host-options.cjs"), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=child_env(), check=False,
    )
    if probe.returncode:
        sys.stderr.write(probe.stderr)
        raise SystemExit(probe.returncode)
    geometry_workers = int((probe.stdout or "0").strip() or "0")
    if not (base / "ready").is_file() or not python.is_file():
        raise SystemExit(
            f"Layer runtime is not installed for this cache entry ({base}). "
            "Run host.py setup with the same shared Python and LAYER_SKILL_CACHE first."
        )
    target = sync_script_tree(base)
    if args[0] == "editor":
        parser = argparse.ArgumentParser()
        parser.add_argument("--run", type=Path, required=True)
        parser.add_argument("--port", type=int, default=0)
        options = parser.parse_args(args[1:])
        result = json.loads((options.run / "result.json").read_text(encoding="utf-8"))
        raw_output = Path(result["output"])
        generation = raw_output if raw_output.is_absolute() else (options.run / raw_output).resolve()
        cmd = [
            str(python), str((target / "runtime" / "src" / "editor_server.py").resolve()),
            str(generation.resolve()), "--host", "127.0.0.1", "--port", str(options.port),
        ]
        env = child_env({"TEXT_PYTHON": str(python)})
        raise SystemExit(subprocess.call(cmd, env=env))
    env = child_env({"TEXT_PYTHON": str(python), "LAYER_SKILL_REVISION": target.name})
    if geometry_workers > 4:
        env.setdefault("UV_THREADPOOL_SIZE", str(geometry_workers))
    raise SystemExit(subprocess.call([node, str(target / "host.mjs"), *args], env=env))


if __name__ == "__main__":
    main()
