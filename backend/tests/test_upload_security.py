# -*- coding: utf-8 -*-
"""Security tests for EPUB/TXT uploads, Zip Slip/Bomb protection, 413 JSON, and wsgi entrypoint."""
import io
import os
from pathlib import Path
import sys
import zipfile

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import app_new  # noqa: E402
from epub_quality_report import _iter_epub_chapter_hrefs  # noqa: E402


@pytest.fixture
def upload_client(tmp_path, monkeypatch):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(app_new, "UPLOAD_FOLDER", upload_dir)
    import app_state
    monkeypatch.setattr(app_state, "UPLOAD_FOLDER", upload_dir)
    import routes.projects_bp as projects_bp
    monkeypatch.setattr(projects_bp, "UPLOAD_FOLDER", upload_dir)

    app_new.app.config["TESTING"] = True
    with app_new.app.test_client() as client:
        yield client, upload_dir


def _build_zip_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    buf.seek(0)
    return buf


def test_zip_slip_epub_rejected_with_400_json(upload_client):
    client, upload_dir = upload_client
    for bad_path in ("../evil.txt", "sub/../../escape.txt", "/abs/path.txt"):
        payload = _build_zip_bytes([
            ("mimetype", b"application/epub+zip"),
            (bad_path, b"malicious"),
        ])
        resp = client.post(
            "/api/upload",
            data={"file": (payload, "malicious.epub")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 400
        assert resp.is_json
        body = resp.get_json()
        assert body["status"] == "error"
        assert "不安全路徑" in body["error"]
        assert list(upload_dir.iterdir()) == []


def test_invalid_non_zip_epub_rejected_with_400_json(upload_client):
    client, upload_dir = upload_client
    payload = io.BytesIO(b"this is definitely not a zip epub archive")
    resp = client.post(
        "/api/upload",
        data={"file": (payload, "fake.epub")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert resp.is_json
    body = resp.get_json()
    assert body["status"] == "error"
    assert "ZIP" in body["error"]
    assert list(upload_dir.iterdir()) == []


def test_zip_bomb_entry_limit_and_size_limit_rejected_with_400(upload_client):
    client, upload_dir = upload_client
    # Entry count > 2000
    many_entries = [(f"OEBPS/file_{i}.txt", b"x") for i in range(2005)]
    payload = _build_zip_bytes(many_entries)
    resp = client.post(
        "/api/upload",
        data={"file": (payload, "many_entries.epub")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert resp.is_json
    assert "2000" in resp.get_json()["error"]
    assert list(upload_dir.iterdir()) == []

    # High compression ratio > 150 MB uncompressed
    big_uncompressed = _build_zip_bytes([
        ("OEBPS/huge.xhtml", b"A" * (155 * 1024 * 1024)),
    ])
    resp2 = client.post(
        "/api/upload",
        data={"file": (big_uncompressed, "bomb.epub")},
        content_type="multipart/form-data",
    )
    assert resp2.status_code == 400
    assert resp2.is_json
    assert "150MB" in resp2.get_json()["error"]
    assert list(upload_dir.iterdir()) == []


def test_oversized_upload_returns_413_json(upload_client):
    client, _ = upload_client
    assert app_new.app.config["MAX_CONTENT_LENGTH"] == 25 * 1024 * 1024
    oversized = io.BytesIO(b"x" * (25 * 1024 * 1024 + 1024))
    resp = client.post(
        "/api/upload",
        data={"file": (oversized, "too_big.txt")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 413
    assert resp.is_json
    body = resp.get_json()
    assert body["status"] == "error"
    assert "25MB" in body["error"]


def test_defusedxml_blocks_xxe_in_epub_container(tmp_path):
    xxe_epub = tmp_path / "xxe.epub"
    xxe_container = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        '<container version="1.0"><rootfiles>'
        '<rootfile full-path="OEBPS/content.opf"/>'
        '</rootfiles></container>'
    )
    with zipfile.ZipFile(xxe_epub, "w") as zf:
        zf.writestr("META-INF/container.xml", xxe_container)
        zf.writestr("OEBPS/ch1.xhtml", "<html><body><p>Hello</p></body></html>")

    with zipfile.ZipFile(xxe_epub, "r") as zf:
        # _iter_epub_chapter_hrefs safely catches defusedxml EntitiesForbidden and falls back to sorted entries
        hrefs = _iter_epub_chapter_hrefs(zf)
    assert hrefs == ["OEBPS/ch1.xhtml"]


def test_wsgi_exposes_working_flask_app():
    from backend import wsgi as backend_wsgi

    assert backend_wsgi.app is app_new.app
    backend_wsgi.app.config["TESTING"] = True
    with backend_wsgi.app.test_client() as client:
        home = client.get("/")
        assert home.status_code == 200
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.is_json
