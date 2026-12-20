"""Turn whatever was uploaded into one normalized, size-capped .tar.gz.

Accepts .zip / .tar.gz / .tgz / .tar, or a single .html / .py / .js file.
Output is deterministic (same input -> same sha256) and never contains absolute
paths, '..' segments, links, devices, .git, node_modules or .env files.
"""
import gzip
import hashlib
import io
import json
import mimetypes
import posixpath
import shlex
import tarfile
import zipfile
from dataclasses import dataclass

from ..config import config

KINDS = ("static", "python", "node")

_SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", "__MACOSX", ".venv", "venv",
    ".idea", ".vscode", ".pytest_cache", ".mypy_cache",
}
_PY_ENTRIES = ("main.py", "app.py", "server.py", "run.py")
_NODE_ENTRIES = ("server.js", "index.js", "app.js", "main.js")

Files = dict[str, tuple[bytes, bool]]   # path -> (content, executable)


class BundleError(ValueError):
    """The upload can't be turned into a deployable bundle (message is user-facing)."""


@dataclass(frozen=True)
class Bundle:
    kind: str
    start_command: str
    data: bytes
    sha256: str
    file_count: int
    unpacked_size: int


# ── reading uploads ──────────────────────────────────────────────────────────

def _clean_path(name: str) -> str | None:
    """Normalized relative path; None means 'skip this entry'. Raises on traversal."""
    p = name.replace("\\", "/")
    if p.startswith("/") or (len(p) > 1 and p[1] == ":"):
        raise BundleError(f"Unsafe path in archive: {name!r}")
    parts = [x for x in p.split("/") if x not in ("", ".")]
    if not parts:
        return None
    if ".." in parts:
        raise BundleError(f"Unsafe path in archive: {name!r}")
    base = parts[-1]
    if (
        any(x in _SKIP_DIRS for x in parts[:-1])
        or base in (".DS_Store", ".env")
        or (base.startswith(".env.") and not base.endswith((".example", ".sample", ".template")))
        or base.endswith(".pyc")
    ):
        return None
    return "/".join(parts)


def _check(count: int, total: int) -> None:
    if count > config.DEPLOYER_MAX_FILES:
        raise BundleError(f"Too many files (limit {config.DEPLOYER_MAX_FILES}).")
    if total > config.DEPLOYER_MAX_UNPACKED_BYTES:
        raise BundleError(
            f"Unpacked size exceeds {config.DEPLOYER_MAX_UNPACKED_BYTES // (1024 * 1024)} MiB."
        )


def _read_zip(raw: bytes) -> Files:
    out: Files = {}
    seen: set[str] = set()
    total = 0

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue

                path = _clean_path(info.filename)
                if path is None:
                    continue

                if path in seen:
                    raise BundleError(
                        f"Duplicate file path in archive: {path!r}"
                    )
                seen.add(path)

                total += info.file_size
                _check(len(seen), total)

                content = zf.read(info)

                if len(content) != info.file_size:
                    raise BundleError(
                        f"Invalid archive entry size: {path!r}"
                    )

                out[path] = (
                    content,
                    bool((info.external_attr >> 16) & 0o111)
                )

    except BundleError:
        raise
    except (
        zipfile.BadZipFile,
        RuntimeError,
        NotImplementedError,
        OSError
    ) as exc:
        raise BundleError(
            "Could not read that .zip (corrupt or password-protected?)."
        ) from exc

    return out



def _read_tar(raw: bytes) -> Files:
    out: Files = {}
    seen: set[str] = set()
    total = 0

    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
            for member in tf:
                if not member.isfile():
                    continue

                path = _clean_path(member.name)
                if path is None:
                    continue

                if path in seen:
                    raise BundleError(
                        f"Duplicate file path in archive: {path!r}"
                    )
                seen.add(path)

                total += member.size
                _check(len(seen), total)

                source = tf.extractfile(member)
                if source is None:
                    raise BundleError(
                        f"Could not read archive entry: {path!r}"
                    )

                content = source.read()

                if len(content) != member.size:
                    raise BundleError(
                        f"Invalid archive entry size: {path!r}"
                    )

                out[path] = (
                    content,
                    bool(member.mode & 0o111)
                )

    except BundleError:
        raise
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise BundleError(
            "Could not read that tar archive."
        ) from exc

    return out


def _strip_common_root(files: Files) -> Files:
    """site/index.html + site/css/a.css  ->  index.html + css/a.css"""
    firsts = {p.split("/", 1)[0] for p in files}
    if len(firsts) == 1 and all("/" in p for p in files):
        return {p.split("/", 1)[1]: v for p, v in files.items()}
    return files


# ── detection ────────────────────────────────────────────────────────────────

def _package(files: Files) -> dict:
    entry = files.get("package.json")
    if not entry:
        return {}
    try:
        data = json.loads(entry[0].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _has_start_script(pkg: dict) -> bool:
    scripts = pkg.get("scripts")
    return isinstance(scripts, dict) and bool(scripts.get("start"))


def _detect(files: Files) -> str:
    pkg = _package(files)
    if "package.json" in files and (
        _has_start_script(pkg) or pkg.get("main") or any(e in files for e in _NODE_ENTRIES)
    ):
        return "node"
    if "requirements.txt" in files or any(e in files for e in _PY_ENTRIES):
        return "python"
    if "index.html" in files:
        return "static"
    if "package.json" in files:
        return "node"
    raise BundleError(
        "Couldn't tell what this is. Include an index.html (website), main.py or "
        "requirements.txt (Python) or package.json (Node.js), or pick the type explicitly."
    )


def _resolve_start(kind: str, files: Files, custom: str) -> str:
    if kind == "static":
        return ""
    if custom:
        return custom
    root_files = [p for p in files if "/" not in p]
    if kind == "python":
        for entry in _PY_ENTRIES:
            if entry in files:
                return f"python {shlex.quote(entry)}"
        py = [p for p in root_files if p.endswith(".py")]
        if len(py) == 1:
            return f"python {shlex.quote(py[0])}"
        raise BundleError(
            "No Python entry point found. Name it main.py or app.py, or enter a start "
            "command, e.g. python -m uvicorn app:app --host 0.0.0.0 --port $PORT"
        )
    pkg = _package(files)
    if _has_start_script(pkg):
        return "npm start"
    main = pkg.get("main")
    if isinstance(main, str):
        main = posixpath.normpath(main)
        if main in files:
            return f"node {shlex.quote(main)}"
    for entry in _NODE_ENTRIES:
        if entry in files:
            return f"node {shlex.quote(entry)}"
    js = [p for p in root_files if p.endswith((".js", ".mjs", ".cjs"))]
    if len(js) == 1:
        return f"node {shlex.quote(js[0])}"
    raise BundleError(
        'No Node.js entry point found. Add a "start" script to package.json, name your '
        "file server.js or index.js, or enter a start command."
    )


def _clean_command(command: str) -> str:
    command = (command or "").strip()
    if len(command) > 300 or any(c in command for c in "\n\r\0"):
        raise BundleError("The start command must be one line, under 300 characters.")
    return command


# ── packing ──────────────────────────────────────────────────────────────────

def _pack(files: Files) -> bytes:
    dirs = sorted({
        "/".join(p.split("/")[:i])
        for p in files
        for i in range(1, len(p.split("/")))
    })
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tf:
            for d in dirs:
                info = tarfile.TarInfo(d)
                info.type, info.mode, info.mtime = tarfile.DIRTYPE, 0o755, 0
                tf.addfile(info)
            for path in sorted(files):
                content, executable = files[path]
                info = tarfile.TarInfo(path)
                info.size, info.mtime = len(content), 0
                info.mode = 0o755 if executable else 0o644
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def process_upload(
    filename: str, raw: bytes, kind: str = "auto", start_command: str = ""
) -> Bundle:
    name = posixpath.basename((filename or "").replace("\\", "/")) or "upload"
    lower = name.lower()
    custom = _clean_command(start_command)
    implied: str | None = None
    archive = False

    if lower.endswith(".zip"):
        files, archive = _read_zip(raw), True
    elif lower.endswith((".tar.gz", ".tgz", ".tar")):
        files, archive = _read_tar(raw), True
    elif lower.endswith((".html", ".htm")):
        files, implied = {"index.html": (raw, False)}, "static"
    elif lower.endswith((".py", ".js", ".mjs", ".cjs")):
        path = _clean_path(name)
        if path is None:
            raise BundleError("Unsupported file name.")
        files = {path: (raw, False)}
        implied = "python" if lower.endswith(".py") else "node"
    else:
        raise BundleError("Unsupported file. Upload a .zip, .tar.gz, .html, .py or .js file.")

    if implied and kind not in ("auto", implied):
        raise BundleError(f"A single {implied} file can only be deployed as '{implied}'.")
    if not files:
        raise BundleError(
            "Nothing to deploy: the archive is empty once .git, node_modules and .env are skipped."
        )
    if archive:
        files = _strip_common_root(files)

    kind = implied or (kind if kind != "auto" else _detect(files))
    if kind not in KINDS:
        raise BundleError(f"Unknown type {kind!r}.")

    if kind == "static" and "index.html" not in files:
        html = [p for p in files if "/" not in p and p.lower().endswith((".html", ".htm"))]
        if len(html) != 1:
            raise BundleError("A website needs an index.html at its top level.")
        files["index.html"] = files[html[0]]

    command = _resolve_start(kind, files, custom)
    data = _pack(files)
    if len(data) > config.DEPLOYER_MAX_BUNDLE_BYTES:
        raise BundleError(
            f"Bundle is {len(data) // 1024} KiB compressed; the limit is "
            f"{config.DEPLOYER_MAX_BUNDLE_BYTES // 1024} KiB. Remove build output, media or "
            "dependencies (.git and node_modules are skipped automatically)."
        )
    return Bundle(
        kind=kind,
        start_command=command,
        data=data,
        sha256=hashlib.sha256(data).hexdigest(),
        file_count=len(files),
        unpacked_size=sum(len(c) for c, _ in files.values()),
    )


# ── serving a static bundle (simulated backend) ──────────────────────────────

_site_cache: dict[str, dict[str, bytes]] = {}


def read_files(data: bytes, sha256: str) -> dict[str, bytes]:
    cached = _site_cache.get(sha256)
    if cached is None:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            cached = {m.name: tf.extractfile(m).read() for m in tf if m.isfile()}
        if len(_site_cache) >= 8:
            _site_cache.clear()
        _site_cache[sha256] = cached
    return cached


def lookup_static(data: bytes, sha256: str, request_path: str) -> tuple[bytes, str] | None:
    files = read_files(data, sha256)
    rel = posixpath.normpath("/" + request_path).lstrip("/")
    candidates = [] if (not rel or request_path.endswith("/")) else [rel]
    candidates.append(posixpath.join(rel, "index.html") if rel else "index.html")
    for candidate in candidates:
        if candidate in files:
            ctype = mimetypes.guess_type(candidate)[0] or "application/octet-stream"
            return files[candidate], ctype
    return None