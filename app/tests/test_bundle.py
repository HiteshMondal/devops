import io
import zipfile

import pytest

from src.config import config
from src.deployer.bundle import BundleError, process_upload, read_files


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def test_single_html_becomes_index():
    b = process_upload("About.HTML", b"<p>x</p>")
    assert b.kind == "static"
    assert set(read_files(b.data, b.sha256)) == {"index.html"}


def test_zip_strips_root_and_skips_junk():
    z = _zip({"site/index.html": b"x", "site/css/a.css": b"x", "site/node_modules/a.js": b"x",
              "site/.env": b"S=1", "site/.git/config": b"x"})
    b = process_upload("site.zip", z)
    assert set(read_files(b.data, b.sha256)) == {"index.html", "css/a.css"}


def test_path_traversal_rejected():
    with pytest.raises(BundleError):
        process_upload("x.zip", _zip({"../evil.txt": b"x"}))


def test_python_entry_detected():
    b = process_upload("app.zip", _zip({"main.py": b"x", "requirements.txt": b"flask"}))
    assert (b.kind, b.start_command) == ("python", "python main.py")


def test_node_start_script():
    pkg = b'{"scripts": {"start": "node s.js"}}'
    b = process_upload("n.zip", _zip({"package.json": pkg, "s.js": b"x"}))
    assert (b.kind, b.start_command) == ("node", "npm start")


def test_custom_start_command_wins():
    b = process_upload("a.py", b"print(1)", start_command="python -u a.py")
    assert b.start_command == "python -u a.py"


def test_undetectable_archive_rejected():
    with pytest.raises(BundleError):
        process_upload("x.zip", _zip({"readme.txt": b"x"}))


def test_file_count_limit(monkeypatch):
    monkeypatch.setattr(config, "DEPLOYER_MAX_FILES", 1)
    with pytest.raises(BundleError):
        process_upload("x.zip", _zip({"index.html": b"x", "a.css": b"x"}))


def test_output_is_deterministic():
    z = _zip({"index.html": b"x"})
    assert process_upload("a.zip", z).sha256 == process_upload("a.zip", z).sha256


def test_duplicate_zip_paths_rejected():
    buf = io.BytesIO()

    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("index.html", b"first")
        zf.writestr("index.html", b"second")

    with pytest.raises(BundleError, match="Duplicate file path"):
        process_upload("duplicate.zip", buf.getvalue())


def test_duplicate_normalized_paths_rejected():
    buf = io.BytesIO()

    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("site/index.html", b"first")
        zf.writestr("site/./index.html", b"second")

    with pytest.raises(BundleError, match="Duplicate file path"):
        process_upload("duplicate.zip", buf.getvalue())
