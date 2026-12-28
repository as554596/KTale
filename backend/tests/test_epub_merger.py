"""Tests for lossless EPUB merger and /api/epub/merge API endpoint."""
from __future__ import annotations

import io
import os
import sys
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

TEST_FERNET_KEY = Fernet.generate_key().decode("utf-8")
os.environ.setdefault("DATA_ENCRYPTION_KEY", TEST_FERNET_KEY)

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import _paths  # noqa: E402, F401
import app_new  # noqa: E402
import auth  # noqa: E402
import db  # noqa: E402
from epub.epub_merger import merge_epubs  # noqa: E402

FAKE_USERS = {
    "token-epub-a": {
        "uid": "uid-epub-a",
        "email": "epuba@example.com",
        "name": "EPUB User A",
        "firebase": {"sign_in_provider": "password"},
    },
    "token-epub-b": {
        "uid": "uid-epub-b",
        "email": "epub@example.com",
        "name": "EPUB User B",
        "firebase": {"sign_in_provider": "password"},
    },
}


def _make_synthetic_epub(
    dest: Path,
    *,
    title: str,
    author: str,
    language: str = "zh-TW",
    css_text: str,
    cover_bytes: bytes,
    chapter_text: str,
    chapter_title: str,
    anchor_id: str = "sec1",
    extra_spine_props: str = "",
    cover_mode: str = "epub3",
    ncx_nested: bool = True,
) -> Path:
    """Create a complete EPUB with standardized identical IDs/filenames (`css`, `cover`, `ch1`)."""
    cover_prop = ' properties="cover-image"' if cover_mode == "epub3" else ""
    cover_meta = '<meta name="cover" content="cover"/>' if cover_mode == "epub2" else ""
    ch1_props = f' properties="{extra_spine_props}"' if extra_spine_props else ""

    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
        '</container>'
    )
    opf_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/" unique-identifier="uid" version="3.0">
  <metadata>
    <dc:identifier id="uid">urn:uuid:{uuid.uuid4()}</dc:identifier>
    <dc:title>{title}</dc:title>
    <dc:creator>{author}</dc:creator>
    <dc:language>{language}</dc:language>
    {cover_meta}
  </metadata>
  <manifest>
    <item id="css" href="Styles/style.css" media-type="text/css"/>
    <item id="font1" href="Fonts/font.ttf" media-type="font/ttf"/>
    <item id="cover" href="Images/cover.jpg" media-type="image/jpeg"{cover_prop}/>
    <item id="cover_page" href="Text/cover.xhtml" media-type="application/xhtml+xml"/>
    <item id="ch1" href="Text/ch1.xhtml" media-type="application/xhtml+xml"{ch1_props}/>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
  </manifest>
  <spine toc="ncx">
    <itemref idref="cover_page" linear="no"/>
    <itemref idref="ch1" linear="yes"/>
  </spine>
  <guide>
    <reference type="cover" title="Cover" href="Text/cover.xhtml"/>
  </guide>
</package>"""

    cover_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
        '<link rel="stylesheet" href="../Styles/style.css" type="text/css"/>'
        f'<title>{title} Cover</title></head>'
        '<body><img src="../Images/cover.jpg" alt="cover"/></body></html>'
    )
    ch1_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
        '<link rel="stylesheet" href="../Styles/style.css" type="text/css"/>'
        f'<title>{chapter_title}</title></head>'
        f'<body><h1 id="{anchor_id}">{chapter_title}</h1><p>{chapter_text}</p></body></html>'
    )
    nav_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        '<head><meta charset="utf-8"/><title>TOC</title></head>'
        '<body><nav epub:type="toc" id="toc"><ol>'
        f'<li><a href="Text/ch1.xhtml">{chapter_title}</a>'
        f'<ol><li><a href="Text/ch1.xhtml#{anchor_id}">{chapter_title} 節</a></li></ol></li>'
        '</ol></nav></body></html>'
    )
    nested_point = (
        f'<navPoint id="np-2" playOrder="2"><navLabel><text>{chapter_title} 節</text></navLabel>'
        f'<content src="Text/ch1.xhtml#{anchor_id}"/></navPoint>'
        if ncx_nested
        else ""
    )
    toc_ncx = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        '<head><meta name="dtb:uid" content="urn:uuid:orig"/></head>'
        f'<docTitle><text>{title}</text></docTitle>'
        '<navMap>'
        f'<navPoint id="np-1" playOrder="1"><navLabel><text>{chapter_title}</text></navLabel>'
        f'<content src="Text/ch1.xhtml"/>{nested_point}</navPoint>'
        '</navMap></ncx>'
    )

    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(zipfile.ZipInfo("mimetype"), b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml)
        zf.writestr("OEBPS/content.opf", opf_xml)
        zf.writestr("OEBPS/Styles/style.css", css_text)
        zf.writestr("OEBPS/Fonts/font.ttf", b"FAKEFONT_" + title.encode("utf-8"))
        zf.writestr("OEBPS/Images/cover.jpg", cover_bytes)
        zf.writestr("OEBPS/Text/cover.xhtml", cover_xhtml)
        zf.writestr("OEBPS/Text/ch1.xhtml", ch1_xhtml)
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml)
        zf.writestr("OEBPS/toc.ncx", toc_ncx)
    return dest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    test_db = str(tmp_path / "test_epub_merge.db")
    monkeypatch.setenv("DB_PATH", test_db)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", TEST_FERNET_KEY)
    db.init_db(test_db)

    monkeypatch.setattr(auth, "is_auth_enabled", lambda: True)

    def fake_verify(token: str):
        if token not in FAKE_USERS:
            raise ValueError("Invalid token")
        return FAKE_USERS[token]

    monkeypatch.setattr(auth.firebase_auth, "verify_id_token", fake_verify)
    app_new.tasks.clear()
    app_new.app.config["TESTING"] = True
    with app_new.app.test_client() as test_client:
        yield test_client
    app_new.tasks.clear()


def test_lossless_merge_namespace_isolation_covers_and_toc(tmp_path: Path):
    ep1 = _make_synthetic_epub(
        tmp_path / "vol1.epub",
        title="第一卷",
        author="作者甲",
        language="zh-TW",
        css_text="@font-face { font-family: 'F1'; src: url('../Fonts/font.ttf'); } body { color: #111; }",
        cover_bytes=b"\xff\xd8\xffCOVER_ONE",
        chapter_text="第一卷正文",
        chapter_title="第一章 啟程",
        anchor_id="s1",
        extra_spine_props="svg",
        cover_mode="epub2",
    )
    ep2 = _make_synthetic_epub(
        tmp_path / "vol2.epub",
        title="第二卷",
        author="作者乙",
        language="ko",
        css_text="@font-face { font-family: 'F2'; src: url('../Fonts/font.ttf'); } body { color: #222; }",
        cover_bytes=b"\xff\xd8\xffCOVER_TWO",
        chapter_text="第二卷正文",
        chapter_title="第二章 歸來",
        anchor_id="s2",
        cover_mode="epub3",
    )

    out_path = tmp_path / "merged.epub"
    stats = merge_epubs([ep1, ep2], out_path, title="合集全本")
    assert stats["books_merged"] == 2
    assert stats["spine_count"] == 4
    assert out_path.exists()

    with zipfile.ZipFile(out_path, "r") as zf:
        infos = zf.infolist()
        names = [i.filename for i in infos]

        # 1. mimetype must be entry 0 and ZIP_STORED
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        assert zf.read("mimetype") == b"application/epub+zip"

        # 2. Both CSS, Fonts, Covers, and XHTML exist in isolated OEBPS/book_00N/ subdirs
        assert zf.read("OEBPS/book_001/Styles/style.css").decode("utf-8").startswith("@font-face { font-family: 'F1'")
        assert zf.read("OEBPS/book_002/Styles/style.css").decode("utf-8").startswith("@font-face { font-family: 'F2'")
        assert zf.read("OEBPS/book_001/Images/cover.jpg") == b"\xff\xd8\xffCOVER_ONE"
        assert zf.read("OEBPS/book_002/Images/cover.jpg") == b"\xff\xd8\xffCOVER_TWO"
        assert zf.read("OEBPS/book_001/Fonts/font.ttf") == b"FAKEFONT_" + "第一卷".encode("utf-8")
        assert zf.read("OEBPS/book_002/Fonts/font.ttf") == b"FAKEFONT_" + "第二卷".encode("utf-8")
        # XHTML still points to ../Styles/style.css inside its own isolated subdir
        assert 'href="../Styles/style.css"' in zf.read("OEBPS/book_001/Text/ch1.xhtml").decode("utf-8")
        assert 'href="../Styles/style.css"' in zf.read("OEBPS/book_002/Text/ch1.xhtml").decode("utf-8")

        # No orphaned source content.opf or extra META-INF files
        assert "OEBPS/book_001/content.opf" not in names
        assert "OEBPS/book_002/content.opf" not in names
        assert [n for n in names if n.startswith("META-INF/")] == ["META-INF/container.xml"]

        # 3. Validate master OPF
        opf_root = ET.fromstring(zf.read("OEBPS/content.opf").decode("utf-8"))
        dc_id = opf_root.find(".//{http://purl.org/dc/elements/1.1/}identifier")
        assert dc_id is not None and (dc_id.text or "").startswith("urn:uuid:")
        uuid_str = (dc_id.text or "").split("urn:uuid:", 1)[1]
        uuid.UUID(uuid_str)  # raises if invalid UUID

        lang_el = opf_root.find(".//{http://purl.org/dc/elements/1.1/}language")
        assert lang_el is not None and lang_el.text == "zh-TW"

        manifest_items = list(opf_root.findall(".//{*}manifest/{*}item"))
        manifest_by_id = {it.get("id"): it for it in manifest_items}
        cover_image_items = [it for it in manifest_items if "cover-image" in (it.get("properties") or "").split()]
        assert len(cover_image_items) == 1
        assert cover_image_items[0].get("id") == "b001_cover"
        assert cover_image_items[0].get("href") == "book_001/Images/cover.jpg"

        meta_cover = opf_root.find(".//{*}meta[@name='cover']")
        assert meta_cover is not None and meta_cover.get("content") == "b001_cover"

        # Preserved non-cover manifest properties & spine linear attrs
        assert manifest_by_id["b001_ch1"].get("properties") == "svg"
        spine_refs = list(opf_root.findall(".//{*}spine/{*}itemref"))
        assert [(r.get("idref"), r.get("linear")) for r in spine_refs] == [
            ("b001_cover_page", "no"),
            ("b001_ch1", "yes"),
            ("b002_cover_page", "no"),
            ("b002_ch1", "yes"),
        ]

        # Every file in ZIP (except mimetype, container.xml, content.opf) matches manifest
        manifest_full_paths = {
            f"OEBPS/{urllib.parse.unquote(it.get('href', ''))}" for it in manifest_items
        }
        zip_payload_paths = set(names) - {"mimetype", "META-INF/container.xml", "OEBPS/content.opf"}
        assert manifest_full_paths == zip_payload_paths

        # 4. Validate NCX & NAV nested entries + #fragment preservation + matching dtb:uid
        ncx_root = ET.fromstring(zf.read("OEBPS/toc.ncx").decode("utf-8"))
        dtb_uid = ncx_root.find(".//{*}meta[@name='dtb:uid']")
        assert dtb_uid is not None and dtb_uid.get("content") == dc_id.text

        ncx_srcs = [c.get("src") for c in ncx_root.findall(".//{*}content")]
        assert "book_001/Text/cover.xhtml" in ncx_srcs
        assert "book_001/Text/ch1.xhtml#s1" in ncx_srcs
        assert "book_002/Text/cover.xhtml" in ncx_srcs
        assert "book_002/Text/ch1.xhtml#s2" in ncx_srcs

        nav_text = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        assert 'href="book_001/Text/ch1.xhtml#s1"' in nav_text
        assert 'href="book_002/Text/ch1.xhtml#s2"' in nav_text
        assert "第一卷" in nav_text and "第二卷" in nav_text
        assert "第一章 啟程 節" in nav_text and "第二章 歸來 節" in nav_text


def test_api_epub_merge_uploads_order_cover_and_clean_filename(client, tmp_path):
    ep1 = _make_synthetic_epub(
        tmp_path / "ep1.epub",
        title="Volume One",
        author="Author One",
        css_text="body { margin: 1em; }",
        cover_bytes=b"\xff\xd8\xffORIG1",
        chapter_text="Content 1",
        chapter_title="Ch 1",
    )
    ep2 = _make_synthetic_epub(
        tmp_path / "ep2.epub",
        title="Volume Two",
        author="Author Two",
        css_text="body { margin: 2em; }",
        cover_bytes=b"\xff\xd8\xffORIG2",
        chapter_text="Content 2",
        chapter_title="Ch 2",
    )

    data = {
        "title": "1797302074431_我的合集書",
        "author": "指定作者",
        "items": '[{"type":"file","file_index":1},{"type":"file","file_index":0}]',
        "files": [
            (io.BytesIO(ep1.read_bytes()), "1797302074431_Vol1.epub"),
            (io.BytesIO(ep2.read_bytes()), "1797302074999_Vol2.epub"),
        ],
        "cover": (io.BytesIO(b"\x89PNG\r\n\x1a\nCUSTOM_COVER"), "custom_cover.png"),
    }

    with client.post("/api/epub/merge", data=data, content_type="multipart/form-data") as resp:
        assert resp.status_code == 200
        disp = urllib.parse.unquote(resp.headers.get("Content-Disposition", ""))
        assert "1797302074431_" not in disp
        assert "我的合集書.epub" in disp
        merged_bytes = resp.get_data()

    with zipfile.ZipFile(io.BytesIO(merged_bytes), "r") as zf:
        opf = ET.fromstring(zf.read("OEBPS/content.opf").decode("utf-8"))
        manifest_items = list(opf.findall(".//{*}manifest/{*}item"))
        cover_items = [it for it in manifest_items if "cover-image" in (it.get("properties") or "").split()]
        assert len(cover_items) == 1
        assert cover_items[0].get("id") == "master_cover"
        assert cover_items[0].get("href") == "cover.png"
        assert zf.read("OEBPS/cover.png") == b"\x89PNG\r\n\x1a\nCUSTOM_COVER"

        meta_cover = opf.find(".//{*}meta[@name='cover']")
        assert meta_cover is not None and meta_cover.get("content") == "master_cover"
        creator = opf.find(".//{http://purl.org/dc/elements/1.1/}creator")
        assert creator is not None and creator.text == "指定作者"

        # Respect explicit reversed order: ep2 was placed first as book_001
        assert "Content 2" in zf.read("OEBPS/book_001/Text/ch1.xhtml").decode("utf-8")
        assert "Content 1" in zf.read("OEBPS/book_002/Text/ch1.xhtml").decode("utf-8")


def test_api_epub_merge_saved_projects_and_ownership(client, tmp_path, monkeypatch):
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(app_new, "OUTPUT_FOLDER", str(out_dir))
    import routes.projects_bp as projects_bp
    monkeypatch.setattr(projects_bp, "_is_safe_download_path", lambda p: True)

    p1_out = _make_synthetic_epub(
        out_dir / "1797302074431_Novel1_translated.epub",
        title="小說 1",
        author="譯者",
        css_text="p { line-height: 1.5; }",
        cover_bytes=b"\xff\xd8\xffP1",
        chapter_text="第一冊內容",
        chapter_title="第1卷 第1章",
    )
    p2_out = _make_synthetic_epub(
        out_dir / "1797302074555_Novel2_translated.epub",
        title="小說 2",
        author="譯者",
        css_text="p { line-height: 1.8; }",
        cover_bytes=b"\xff\xd8\xffP2",
        chapter_text="第二冊內容",
        chapter_title="第2卷 第1章",
    )

    db.upsert_user("uid-epub-a", "epuba@example.com", "EPUB User A", "password")
    db.upsert_user("uid-epub-b", "epub@example.com", "EPUB User B", "password")
    db.create_project(
        project_id="proj_m1",
        user_uid="uid-epub-a",
        filename="小說 1.epub",
        file_type="epub",
        status="completed",
        meta={"result_file": str(p1_out)},
    )
    db.create_project(
        project_id="proj_m2",
        user_uid="uid-epub-a",
        filename="小說 2.epub",
        file_type="epub",
        status="completed",
        meta={"result_file": str(p2_out)},
    )

    # Other user must be forbidden
    forbidden = client.post(
        "/api/epub/merge",
        headers={"Authorization": "Bearer token-epub-b"},
        json={"project_ids": ["proj_m1", "proj_m2"]},
    )
    assert forbidden.status_code == 403

    with client.post(
        "/api/epub/merge",
        headers={"Authorization": "Bearer token-epub-a"},
        json={"project_ids": ["proj_m1", "proj_m2"], "title": "小說全集"},
    ) as resp:
        assert resp.status_code == 200
        disp = urllib.parse.unquote(resp.headers.get("Content-Disposition", ""))
        assert "小說全集.epub" in disp
        merged = resp.get_data()

    with zipfile.ZipFile(io.BytesIO(merged), "r") as zf:
        assert "第一冊內容" in zf.read("OEBPS/book_001/Text/ch1.xhtml").decode("utf-8")
        assert "第二冊內容" in zf.read("OEBPS/book_002/Text/ch1.xhtml").decode("utf-8")


def test_strip_fonts_option_and_auto_translate_title(client, tmp_path, monkeypatch):
    from types import SimpleNamespace
    import crypto
    import routes.projects_bp as projects_bp

    ep1 = _make_synthetic_epub(
        tmp_path / "k1.epub",
        title="천사는 천칭이 기울길 기다리지 않는다",
        author="Author K",
        language="ko",
        css_text="@font-face { font-family: 'MyFont'; src: url('../Fonts/font.ttf'); } body { color: #333; }",
        cover_bytes=b"\xff\xd8\xffK1",
        chapter_text="段落一",
        chapter_title="1권",
    )
    ep2 = _make_synthetic_epub(
        tmp_path / "k2.epub",
        title="천사는 천칭이 기울길 기다리지 않는다 2",
        author="Author K",
        language="ko",
        css_text="@font-face { font-family: 'MyFont2'; src: url('../Fonts/font.ttf'); } p { margin: 0; }",
        cover_bytes=b"\xff\xd8\xffK2",
        chapter_text="段落二",
        chapter_title="2권",
    )

    # 1. Direct merge_epubs with strip_fonts=True removes .ttf and @font-face cleanly
    stripped_out = tmp_path / "stripped.epub"
    stats = merge_epubs([ep1, ep2], stripped_out, strip_fonts=True)
    assert stats["fonts_removed"] == 2
    with zipfile.ZipFile(stripped_out, "r") as zf:
        names = zf.namelist()
        assert "OEBPS/book_001/Fonts/font.ttf" not in names
        assert "OEBPS/book_002/Fonts/font.ttf" not in names
        css1 = zf.read("OEBPS/book_001/Styles/style.css").decode("utf-8")
        assert "@font-face" not in css1
        assert "body { color: #333; }" in css1

    # 2. API endpoint with default encrypted translate API config translates Korean title + sets .zh.epub
    db.upsert_user("uid-epub-a", "epuba@example.com", "EPUB User A", "password")
    db.create_api_config(
        user_uid="uid-epub-a",
        label="Default DeepSeek",
        provider="deepseek",
        base_url="https://api.deepseek.com",
        model_name="deepseek-chat",
        api_key_encrypted=crypto.encrypt_secret("sk-default-translate"),
        key_last4="late",
        is_default=True,
    )

    captured_calls = []

    class FakeCompletions:
        def create(self, **kwargs):
            captured_calls.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="天使不會等待天秤傾斜"))],
            )

    monkeypatch.setattr(
        projects_bp,
        "_build_openai_client",
        lambda api_key, base_url, max_concurrency=1: SimpleNamespace(
            chat=SimpleNamespace(completions=FakeCompletions())
        ),
    )

    data = {
        "auto_translate_title": "true",
        "strip_fonts": "true",
        "output_language": "zh-TW",
        "files": [
            (io.BytesIO(ep1.read_bytes()), "천사는 천칭이 기울길 기다리지 않는다 1권.epub"),
            (io.BytesIO(ep2.read_bytes()), "천사는 천칭이 기울길 기다리지 않는다 2권.epub"),
        ],
    }

    with client.post(
        "/api/epub/merge",
        headers={"Authorization": "Bearer token-epub-a"},
        data=data,
        content_type="multipart/form-data",
    ) as resp:
        assert resp.status_code == 200
        assert resp.headers.get("X-Epub-Title-Note") == "translated"
        assert resp.headers.get("X-Epub-Fonts-Removed") == "2"
        disp = urllib.parse.unquote(resp.headers.get("Content-Disposition", ""))
        assert "天使不會等待天秤傾斜 천사는 천칭이 기울길 기다리지 않는다.epub" in disp
        assert ".zh.epub" not in disp
        merged_bytes = resp.get_data()

    assert len(captured_calls) == 1
    assert captured_calls[0]["model"] == "deepseek-chat"
    with zipfile.ZipFile(io.BytesIO(merged_bytes), "r") as zf:
        assert not any(n.endswith(".ttf") for n in zf.namelist())
        opf = ET.fromstring(zf.read("OEBPS/content.opf").decode("utf-8"))
        dc_title = opf.find(".//{http://purl.org/dc/elements/1.1/}title")
        assert dc_title is not None
        assert dc_title.text == "天使不會等待天秤傾斜 천사는 천칭이 기울길 기다리지 않는다"

    # 3. Respects saved translate_api_config_id (non-default custom model/url) & strips <think> blocks
    custom_cfg = db.create_api_config(
        user_uid="uid-epub-a",
        label="Custom Flash",
        provider="custom",
        base_url="https://custom.llm.local/v1",
        model_name="deepseek-flash",
        api_key_encrypted=crypto.encrypt_secret("sk-custom-flash"),
        key_last4="lash",
        is_default=False,
    )
    db.set_settings("uid-epub-a", {"translate_api_config_id": custom_cfg["id"]})
    custom_seen = []

    class CustomCompletions:
        def create(self, **kwargs):
            custom_seen.append(kwargs["model"])
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="<think>reasoning</think>\n天使不會等待天秤傾斜"))],
            )

    monkeypatch.setattr(
        projects_bp,
        "_build_openai_client",
        lambda api_key, base_url, max_concurrency=1: (
            custom_seen.append((api_key, base_url)) or SimpleNamespace(chat=SimpleNamespace(completions=CustomCompletions()))
        ),
    )

    with client.post(
        "/api/epub/merge",
        headers={"Authorization": "Bearer token-epub-a"},
        data={
            "title": "천사는 천칭이 기울길 기다리지 않는다 (1～9卷)",
            "auto_translate_title": "true",
            "strip_fonts": "true",
            "files": [
                (io.BytesIO(ep1.read_bytes()), "1.epub"),
                (io.BytesIO(ep2.read_bytes()), "2.epub"),
            ],
        },
        content_type="multipart/form-data",
    ) as resp2:
        assert resp2.status_code == 200
        assert resp2.headers.get("X-Epub-Title-Note") == "translated"
        assert resp2.headers.get("X-Epub-Fonts-Removed") == "2"
        disp2 = urllib.parse.unquote(resp2.headers.get("Content-Disposition", ""))
        assert "天使不會等待天秤傾斜 천사는 천칭이 기울길 기다리지 않는다.epub" in disp2
        assert ".zh.epub" not in disp2

    assert custom_seen == [("sk-custom-flash", "https://custom.llm.local/v1"), "deepseek-flash"]


def test_merge_and_downloads_auto_normalize_legacy_traditional_punctuation(client, tmp_path, monkeypatch):
    from routes import projects_bp

    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    monkeypatch.setattr(app_new, "OUTPUT_FOLDER", str(out_dir))
    monkeypatch.setattr(projects_bp, "_is_safe_download_path", lambda p: True)

    ep1 = out_dir / "legacy_vol1.epub"
    ep2 = out_dir / "legacy_vol2.epub"
    _make_synthetic_epub(
        ep1,
        title="第一卷",
        author="作者",
        css_text="p{color:#222;}",
        cover_bytes=b"\xff\xd8\xff\xe0",
        chapter_text="“第一卷的對話。”",
        chapter_title="第1章",
    )
    _make_synthetic_epub(
        ep2,
        title="第二卷",
        author="作者",
        css_text="p{color:#222;}",
        cover_bytes=b"\xff\xd8\xff\xe0",
        chapter_text="“第二卷的對話。”",
        chapter_title="第2章",
    )

    db.upsert_user("uid-epub-a", "epuba@example.com", "EPUB User A", "password")
    p1 = db.create_project("uid-epub-a", "vol1.epub", "epub", target_lang="zh-HK", meta={"result_file": str(ep1)})
    p2 = db.create_project("uid-epub-a", "vol2.epub", "epub", target_lang="zh-TW", meta={"result_file": str(ep2)})
    headers = {"Authorization": "Bearer token-epub-a"}

    # 1. Single download normalizes legacy “ ” -> 「 」 without mutating disk source
    with client.get(f"/api/download-result/{p1['id']}", headers=headers) as dl_resp:
        assert dl_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(dl_resp.data), "r") as zf:
            ch = zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")
            assert "「第一卷的對話。」" in ch
            assert "“" not in ch and "”" not in ch

    # 2. Batch ZIP download normalizes every volume
    with client.post(
        "/api/download-batch-zip",
        headers=headers,
        json={"task_ids": [p1["id"], p2["id"]], "archive_name": "測試合集"},
    ) as zip_resp:
        assert zip_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(zip_resp.data), "r") as outer_zf:
            inner_names = outer_zf.namelist()
            assert len(inner_names) == 2
            for name in inner_names:
                with zipfile.ZipFile(io.BytesIO(outer_zf.read(name)), "r") as inner_zf:
                    ch = inner_zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")
                    assert "「" in ch and "」" in ch
                    assert "“" not in ch and "”" not in ch

    # 3. Merge EPUB normalizes legacy volumes automatically
    with client.post(
        "/api/epub/merge",
        headers=headers,
        json={"project_ids": [p1["id"], p2["id"]], "title": "合集測試"},
    ) as merge_resp:
        assert merge_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(merge_resp.data), "r") as merged_zf:
            ch1 = merged_zf.read("OEBPS/book_001/Text/ch1.xhtml").decode("utf-8")
            ch2 = merged_zf.read("OEBPS/book_002/Text/ch1.xhtml").decode("utf-8")
            assert "「第一卷的對話。」" in ch1
            assert "「第二卷的對話。」" in ch2
            assert "“" not in ch1 and "”" not in ch2


def test_txt_multi_volume_merge_toc_editor_cover_and_upload_inheritance(client, tmp_path, monkeypatch):
    from epub.epub_builder import split_txt_into_chapters

    # 1. TXT heading auto-splitter handles Day X, Chapter X, 第X章
    raw_txt = "Day 1: Arrival\n第一天內容。\n\nChapter 2 Departure\n第二天內容。\n\n第3章 重逢\n第三天內容。"
    chapters = split_txt_into_chapters(raw_txt)
    assert [c["title"] for c in chapters] == ["Day 1: Arrival", "Chapter 2 Departure", "第3章 重逢"]

    # 2. Upload Vol 1, add glossary, then upload Vol 2 into same series -> auto-inherits glossary!
    monkeypatch.setenv("UPLOAD_FOLDER", str(tmp_path / "uploads"))
    os.makedirs(tmp_path / "uploads", exist_ok=True)
    import routes.projects_bp as projects_bp
    monkeypatch.setattr(projects_bp, "UPLOAD_FOLDER", str(tmp_path / "uploads"))
    monkeypatch.setattr(projects_bp, "_is_safe_download_path", lambda _p: True)

    db.upsert_user("uid-epub-a", "epuba@example.com", "EPUB User A", "password")
    headers = {"Authorization": "Bearer token-epub-a"}

    up1 = client.post(
        "/api/upload",
        headers=headers,
        data={
            "series_id": "series_inherit_demo",
            "series_title": "Test Novel",
            "volume_index": "1",
            "file": (io.BytesIO("Day 1\n내용".encode("utf-8")), "novel_1.txt"),
        },
        content_type="multipart/form-data",
    )
    assert up1.status_code == 200
    pid1 = up1.get_json()["project_id"]
    db.save_glossary("uid-epub-a", pid1, [{"src": "아렌", "dst": "亞倫", "category": "人名", "approved": True}], replace=True)

    up2 = client.post(
        "/api/upload",
        headers=headers,
        data={
            "series_id": "series_inherit_demo",
            "series_title": "Test Novel",
            "volume_index": "2",
            "file": (io.BytesIO("Chapter 2\n내용2".encode("utf-8")), "novel_2.txt"),
        },
        content_type="multipart/form-data",
    )
    assert up2.status_code == 200
    up2_json = up2.get_json()
    assert up2_json["inherited_glossary_count"] == 1
    pid2 = up2_json["project_id"]
    assert len(db.get_glossary("uid-epub-a", pid2)) == 1

    # 3. Multi-volume TXT merge generates valid EPUB with nav.xhtml, toc.ncx, and fallback SVG cover
    txt_res1 = tmp_path / "vol1_out.txt"
    txt_res2 = tmp_path / "vol2_out.txt"
    txt_res1.write_text("Day 1\n第一卷第一章內容。\n\nDay 2\n第一卷第二章內容。", encoding="utf-8")
    txt_res2.write_text("Chapter 1\n第二卷內容。", encoding="utf-8")
    db.update_project(pid1, user_uid="uid-epub-a", status="completed", meta={"result_file": str(txt_res1)})
    db.update_project(pid2, user_uid="uid-epub-a", status="completed", meta={"result_file": str(txt_res2)})

    with client.post(
        "/api/epub/merge",
        headers=headers,
        json={"project_ids": [pid1, pid2], "title": "TXT 合集測試", "author": "測試作者"},
    ) as merge_resp:
        assert merge_resp.status_code == 200
        merged_bytes = merge_resp.get_data()

    with zipfile.ZipFile(io.BytesIO(merged_bytes), "r") as zf:
        names = zf.namelist()
        assert "OEBPS/nav.xhtml" in names
        assert "OEBPS/toc.ncx" in names
        assert any("cover.svg" in n for n in names)
        nav_txt = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        assert "Day 1" in nav_txt and "Day 2" in nav_txt

    # 4. Inspect chapters -> rename & reorder -> rebuild EPUB with fresh nav.xhtml + toc.ncx
    insp = client.post(
        "/api/epub/inspect-chapters",
        headers=headers,
        json={"project_ids": [pid1, pid2]},
    )
    assert insp.status_code == 200
    insp_ch = insp.get_json()["chapters"]
    assert len(insp_ch) == 3

    edited_ch = [
        {**insp_ch[2], "title": "置頂章節"},
        {**insp_ch[0], "title": "重命名第一天"},
    ]
    with client.post(
        "/api/epub/rebuild-chapters",
        headers=headers,
        json={"title": "重編目錄版", "author": "作者甲", "cover_palette": "crimson", "chapters": edited_ch},
    ) as reb_resp:
        assert reb_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(reb_resp.get_data()), "r") as zf:
            nav = zf.read("OEBPS/nav.xhtml").decode("utf-8")
            ncx = zf.read("OEBPS/toc.ncx").decode("utf-8")
            assert "置頂章節" in nav and "重命名第一天" in nav
            assert "置頂章節" in ncx and "重命名第一天" in ncx
            assert nav.index("置頂章節") < nav.index("重命名第一天")
            assert "#632222" in zf.read("OEBPS/Images/cover.svg").decode("utf-8")

    # 5. Cover candidates endpoint supports Ridibooks, web images, and og:image webpage URLs
    import json
    import urllib.request
    import html as _html
    from epub.epub_builder import fetch_cover_from_url

    class _FakeResp:
        def __init__(self, body: bytes, ctype: str = "text/html; charset=utf-8"):
            self._body = body
            self.headers = {"Content-Type": ctype}
        def read(self, _n=None):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    sample_bing = (
        '<a class="iusc" m="'
        + _html.escape(json.dumps({
            "t": "천사는 천칭이 기울길 기다리지 않는다 - 조아라",
            "murl": "https://cdn.example.com/angel_cover.jpg",
            "turl": "https://ts1.mm.bing.net/th?id=OIP.test",
        }))
        + '"></a>'
    ).encode("utf-8")
    sample_ridi = (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps({
            "props": {"pageProps": {"books": [{"title": "브로드웨이 블루스", "thumbnail": {"xxlarge": "https://img.ridicdn.net/cover/6121000566/xxlarge#1"}}]}}
        })
        + "</script></html>"
    ).encode("utf-8")
    sample_aladin_page = (
        '<!doctype html><html><head>'
        '<meta property="og:image" content="https://image.aladin.co.kr/product/40593/37/cover500/test.jpg">'
        "</head></html>"
    ).encode("utf-8")
    tiny_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"

    def fake_urlopen(req, timeout=5):
        u = req.full_url if hasattr(req, "full_url") else str(req)
        if "ridibooks.com/search" in u:
            return _FakeResp(sample_ridi)
        if "bing.com/images/search" in u:
            return _FakeResp(sample_bing)
        if "aladin.co.kr/m/mseriesitem.aspx" in u:
            return _FakeResp(sample_aladin_page)
        if "image.aladin.co.kr/product/" in u:
            return _FakeResp(tiny_jpg, "image/jpeg")
        return _FakeResp(b"{}", "application/json")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    cov_resp = client.post(
        "/api/epub/cover-candidates",
        headers=headers,
        json={"title": "브로드웨이 블루스", "query": "브로드웨이 블루스 체심 표지"},
    )
    assert cov_resp.status_code == 200
    cov_json = cov_resp.get_json()
    assert cov_json["query"] == "브로드웨이 블루스 체심 표지"
    cands = cov_json["candidates"]
    assert any(c.get("source") == "Ridibooks" and "6121000566" in c.get("url", "") for c in cands)
    assert any(c.get("source") == "網頁圖片" and c.get("url") == "https://cdn.example.com/angel_cover.jpg" for c in cands)
    assert any(c.get("kind") == "svg" for c in cands)

    # Pasting a book webpage URL automatically extracts og:image cover bytes
    import epub.epub_builder as eb
    monkeypatch.setattr(eb, "_is_public_http_url", lambda _u: True)
    extracted_bytes, extracted_name = fetch_cover_from_url("https://www.aladin.co.kr/m/mseriesitem.aspx?SRID=1346124")
    assert extracted_bytes == tiny_jpg
    assert extracted_name == "cover.jpg"

    # 6. Progress endpoint returns live activity timestamp and step label
    import routes.translate_bp as translate_bp
    translate_bp.tasks["t_live_prog"] = {
        "user_uid": "uid-epub-a",
        "status": "processing",
        "step": "translate",
        "step_label": "正文翻譯中",
        "last_activity_at": "2026-12-28T01:30:00Z",
        "progress": {"processed": 12, "total": 40, "percent": 30},
    }
    try:
        prog = client.get("/api/progress/t_live_prog", headers=headers)
        assert prog.status_code == 200
        pj = prog.get_json()
        assert pj["last_activity_at"] == "2026-12-28T01:30:00Z"
        assert pj["step_label"] == "正文翻譯中"
    finally:
        translate_bp.tasks.pop("t_live_prog", None)


def test_toc_untranslated_detection_ai_unification_and_report_integration(client, tmp_path, monkeypatch):
    import json
    from epub.toc_unifier import audit_epub_toc_file, audit_toc_and_title, unify_toc_and_title_with_ai
    from quality.epub_quality_report import generate_epub_quality_report

    # 1. Detect untranslated book title, untranslated chapters (78-79), and period/prefix inconsistencies
    sample_chapters = [
        {"title": "百老匯藍調。74", "preview": "百老匯藍調。74 / 「尤金。」"},
        {"title": "百老滙藍調. 75", "preview": "百老匯藍調。75 / 「沒事吧？」"},
        {"title": "百老匯藍調。76", "preview": "百老匯藍調。76 / 內容"},
        {"title": "브로드웨이 블루스. 78", "preview": "百老匯藍調。78 / 「無法接受……」"},
        {"title": "브로드웨이 블루스. 79", "preview": "百老匯藍調。79 / 把那件襯衫脫下。"},
    ]
    audit = audit_toc_and_title("브로드웨이 블루스", sample_chapters)
    assert audit["book_title_untranslated"] is True
    assert audit["untranslated_indices"] == [3, 4]
    assert set(audit["inconsistent_indices"]) == {0, 1, 2}
    assert audit["has_issues"] is True

    # 2. Template-compressed AI unification + deterministic fallback
    res_det = unify_toc_and_title_with_ai("브로드웨이 블루스", sample_chapters, client=None)
    assert res_det["toc_audit"]["has_issues"] is False
    assert res_det["chapters"][3]["title"] == "百老匯藍調. 78"
    assert res_det["chapters"][0]["title"] == "百老匯藍調. 74"

    # Mock OpenAI client to verify 1-call template AI unification
    class _FakeMsg:
        content = json.dumps({
            "book_title": "百老匯藍調",
            "chapter_templates": {
                "百老匯藍調。{N}": "百老匯藍調. {N}",
                "百老滙藍調. {N}": "百老匯藍調. {N}",
                "브로드웨이 블루스. {N}": "百老匯藍調. {N}",
            },
        }, ensure_ascii=False)

    class _FakeChoice:
        message = _FakeMsg()

    class _FakeResp:
        choices = [_FakeChoice()]

    class _FakeCompletions:
        calls = 0
        def create(self, **kwargs):
            self.calls += 1
            return _FakeResp()

    class _FakeChat:
        completions = _FakeCompletions()

    class _FakeClient:
        chat = _FakeChat()

    fake_cli = _FakeClient()
    res_ai = unify_toc_and_title_with_ai("브로드웨이 블루스", sample_chapters, client=fake_cli, model="test-model")
    assert fake_cli.chat.completions.calls == 1
    assert res_ai["book_title"] == "百老匯藍調"
    assert [c["title"] for c in res_ai["chapters"]] == [
        "百老匯藍調. 74",
        "百老匯藍調. 75",
        "百老匯藍調. 76",
        "百老匯藍調. 78",
        "百老匯藍調. 79",
    ]
    assert res_ai["toc_audit"]["has_issues"] is False

    # 3. EPUB quality report includes toc_audit + POST /api/epub/unify-toc-titles rewrites EPUB cleanly
    from epub.epub_builder import rebuild_epub_chapters

    ep_src = tmp_path / "src_ko.epub"
    ep_out = tmp_path / "translated_broken_toc.epub"
    rebuild_epub_chapters(
        [
            {"title": "브로드웨이 블루스. 74", "paragraphs": ["브로드웨이 블루스. 74", "문장 1."]},
            {"title": "브로드웨이 블루스. 78", "paragraphs": ["브로드웨이 블루스. 78", "문장 2."]},
        ],
        ep_src,
        title="브로드웨이 블루스",
    )
    rebuild_epub_chapters(
        [
            {"title": "百老匯藍調。74", "paragraphs": ["百老匯藍調。74", "句子一。"]},
            {"title": "브로드웨이 블루스. 78", "paragraphs": ["百老匯藍調。78", "句子二。"]},
        ],
        ep_out,
        title="브로드웨이 블루스",
    )
    rep = generate_epub_quality_report(str(ep_src), str(ep_out))
    assert rep["toc_audit"]["book_title_untranslated"] is True
    assert rep["toc_audit"]["untranslated_count"] == 1
    assert rep["summary"]["toc_untranslated_count"] == 1

    db.upsert_user("uid-epub-a", "epuba@example.com", "EPUB User A", "password")
    headers = {"Authorization": "Bearer token-epub-a"}
    import routes.projects_bp as projects_bp
    monkeypatch.setattr(projects_bp, "_is_safe_download_path", lambda _p: True)
    proj = db.create_project(
        "uid-epub-a",
        "broadway.epub",
        "epub",
        target_lang="zh-HK",
        status="completed",
        meta={"file_path": str(ep_src), "result_file": str(ep_out)},
    )

    monkeypatch.setattr(projects_bp, "_build_openai_client", lambda *a, **kw: _FakeClient())
    monkeypatch.setattr(projects_bp, "_resolve_llm_config", lambda *a, **kw: ("fake-k", "https://api.example.com", "test-model"))

    resp = client.post(
        "/api/epub/unify-toc-titles",
        headers=headers,
        json={"project_id": proj["id"], "apply_to_file": True},
    )
    assert resp.status_code == 200
    rdata = resp.get_json()
    assert rdata["book_title"] == "百老匯藍調"
    assert rdata["toc_audit"]["has_issues"] is False

    # Re-audit EPUB file on disk to confirm <dc:title>, toc.ncx, and nav.xhtml were all updated
    after_audit = audit_epub_toc_file(ep_out)
    assert after_audit["book_title"] == "百老匯藍調"
    assert after_audit["has_issues"] is False
    with zipfile.ZipFile(ep_out, "r") as zf:
        assert zf.infolist()[0].filename == "mimetype"
        assert zf.infolist()[0].compress_type == zipfile.ZIP_STORED
        assert any("句子二。" in zf.read(n).decode("utf-8", errors="ignore") for n in zf.namelist() if n.endswith(".xhtml"))

    # 4. Pure book-title cover cleaning strips author prefix, bundle suffix, and volume numbers
    from epub.epub_builder import _build_default_image_query, _clean_cover_search_title
    cleaned = _clean_cover_search_title("[유영하브] 입 벌린 밤 (2) 합본.epub")
    assert cleaned == "입 벌린 밤"
    assert _build_default_image_query(cleaned, author="작자미상") == "입 벌린 밤"

    # 5. Series custom volume reordering persists volume_index in SQLite
    p1 = db.create_project("uid-epub-a", "vol1.epub", "epub", meta={"series_id": "s_ord", "series_title": "Story", "volume_index": 1})
    p2 = db.create_project("uid-epub-a", "vol2.epub", "epub", meta={"series_id": "s_ord", "series_title": "Story", "volume_index": 2})
    reord = client.post(
        "/api/projects/series/reorder",
        headers=headers,
        json={"series_id": "s_ord", "ordered_project_ids": [p2["id"], p1["id"]]},
    )
    assert reord.status_code == 200
    assert (db.get_project(p2["id"], user_uid="uid-epub-a")["meta"] or {}).get("volume_index") == 1
    assert (db.get_project(p1["id"], user_uid="uid-epub-a")["meta"] or {}).get("volume_index") == 2

    # 6. Large 133-chapter rebuild (>600KB chapters payload) succeeds via chapters_file & MAX_FORM_MEMORY_SIZE without HTTP 413
    large_chapters = [
        {"title": f"百老匯藍調. {i}", "body_html": f"<p>{'段落內容測試' * 350}</p>"}
        for i in range(1, 134)
    ]
    large_json = json.dumps(large_chapters, ensure_ascii=False).encode("utf-8")
    assert len(large_json) > 550 * 1024  # Exceeds Werkzeug default 500KB form memory cap
    big_resp = client.post(
        "/api/epub/rebuild-chapters",
        headers=headers,
        data={
            "title": "百老匯藍調",
            "chapters_file": (io.BytesIO(large_json), "chapters.json", "application/json"),
        },
        content_type="multipart/form-data",
    )
    assert big_resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(big_resp.get_data()), "r") as zf:
        nav = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        assert "百老匯藍調. 133" in nav

    # 7. save_only=True updates project's result_file in-place and returns JSON without downloading EPUB binary
    save_only_resp = client.post(
        "/api/epub/rebuild-chapters",
        headers=headers,
        json={
            "title": "百老匯藍調",
            "project_id": proj["id"],
            "save_only": True,
            "chapters": [
                {"title": "百老匯藍調. 1", "paragraphs": ["正文一。"]},
                {"title": "百老匯藍調. 2", "paragraphs": ["正文二。"]},
            ],
        },
    )
    assert save_only_resp.status_code == 200
    assert "application/json" in save_only_resp.content_type
    assert save_only_resp.get_json()["saved"] is True
    assert audit_epub_toc_file(ep_out)["has_issues"] is False
    with zipfile.ZipFile(ep_out, "r") as zf:
        assert "百老匯藍調. 2" in zf.read("OEBPS/nav.xhtml").decode("utf-8")


def test_txt_chapter_regex_presets_custom_preview_and_minimal_token_ai(client, tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    import crypto
    import routes.projects_bp as projects_bp
    from epub.epub_builder import extract_txt_heading_samples_for_ai

    db.upsert_user("uid-epub-a", "epuba@example.com", "EPUB User A", "password")
    db.create_api_config(
        user_uid="uid-epub-a",
        label="Default LLM",
        provider="deepseek",
        base_url="https://api.deepseek.com",
        model_name="deepseek-chat",
        api_key_encrypted=crypto.encrypt_secret("sk-test-regex"),
        key_last4="egex",
        is_default=True,
    )
    headers = {"Authorization": "Bearer token-epub-a"}

    # Build 2 TXT volumes with an unusual custom heading format ("★ Ep.01 - 標題")
    # plus long body prose and short dialogue lines that MUST NOT be matched or leaked to AI prompt.
    body_noise_a = "\n".join([f"這是第一卷第{i}段很長的正文敘述，「這不是章節標題。」" for i in range(1, 35)])
    body_noise_b = "\n".join([f"這是第二卷第{i}段正文內容，主角慢慢走過長街。" for i in range(1, 35)])
    vol1_txt = (
        f"★ Ep.01 - 序幕雨夜\n「你來了？」\n{body_noise_a}\n\n"
        f"★ Ep.02 - 暗巷交易\n{body_noise_a}\n"
    ).encode("utf-8")
    vol2_txt = (
        f"★ Ep.03 - 破曉黎明\n{body_noise_b}\n\n"
        f"★ Ep.04 - 終局序曲\n{body_noise_b}\n"
    ).encode("utf-8")

    # 1. Preset scan returns all presets with counts & reusable preview_token
    prev_resp = client.post(
        "/api/epub/txt-regex-preview",
        headers=headers,
        data={
            "items": '[{"type":"file","file_index":0},{"type":"file","file_index":1}]',
            "files": [
                (io.BytesIO(vol1_txt), "story_1.txt"),
                (io.BytesIO(vol2_txt), "story_2.txt"),
            ],
        },
        content_type="multipart/form-data",
    )
    assert prev_resp.status_code == 200
    pdata = prev_resp.get_json()
    token = pdata["preview_token"]
    assert token
    assert pdata["volume_count"] == 2
    assert len(pdata["presets"]) >= 10
    sym_preset = next(p for p in pdata["presets"] if p["id"] == "symbol_div")
    assert sym_preset["matched_count"] == 4

    # 2. Custom regex test via lightweight JSON preview_token
    custom_resp = client.post(
        "/api/epub/txt-regex-preview",
        headers=headers,
        json={"preview_token": token, "custom_regex": r"^★\s*Ep\.\d+\s*-\s*.+$"},
    )
    assert custom_resp.status_code == 200
    cdata = custom_resp.get_json()
    ap = cdata["active_preview"]
    assert ap["valid"] is True
    assert ap["matched_count"] == 4
    assert [c["title"] for c in ap["chapters"]] == [
        "★ Ep.01 - 序幕雨夜",
        "★ Ep.02 - 暗巷交易",
        "★ Ep.03 - 破曉黎明",
        "★ Ep.04 - 終局序曲",
    ]

    # Invalid regex reports clean valid=False error
    bad_resp = client.post(
        "/api/epub/txt-regex-preview",
        headers=headers,
        json={"preview_token": token, "custom_regex": r"[unclosed("},
    )
    assert bad_resp.status_code == 200
    assert bad_resp.get_json()["active_preview"]["valid"] is False

    # 3. Minimum-token sampling excludes huge body prose and captures only compact heading candidates + negatives
    samples = extract_txt_heading_samples_for_ai([("v1", vol1_txt.decode("utf-8")), ("v2", vol2_txt.decode("utf-8"))])
    assert any("★ Ep.01" in ln for ln in samples["positives"])
    assert "主角慢慢走過長街" not in "\n".join(samples["positives"])
    assert len(samples["positives"]) <= 24

    captured_prompts = []

    class _RegexCompletions:
        def create(self, **kwargs):
            captured_prompts.append(kwargs["messages"])
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='<think>ok</think>{"regex": "^★\\\\s*Ep\\\\.\\\\d+\\\\s*-\\\\s*.+$", "reason": "匹配 ★ Ep.編號 - 標題"}'
                        )
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=180, completion_tokens=32, total_tokens=212),
            )

    monkeypatch.setattr(
        projects_bp,
        "_build_openai_client",
        lambda *a, **kw: SimpleNamespace(chat=SimpleNamespace(completions=_RegexCompletions())),
    )

    ai_resp = client.post(
        "/api/epub/txt-regex-ai",
        headers=headers,
        json={"preview_token": token},
    )
    assert ai_resp.status_code == 200
    ai_json = ai_resp.get_json()
    assert ai_json["regex"] == r"^★\s*Ep\.\d+\s*-\s*.+$"
    assert ai_json["usage"]["total_tokens"] == 212
    assert ai_json["active_preview"]["matched_count"] == 4
    # Confirm compact prompt was tiny (< 1000 chars total) rather than sending the whole novel
    prompt_chars = sum(len(m["content"]) for m in captured_prompts[0])
    assert prompt_chars < 1000

    # 4. Merging TXT volumes with custom chapter_regex splits EPUB nav.xhtml & toc.ncx cleanly (also supports single TXT -> EPUB)
    with client.post(
        "/api/epub/merge",
        headers=headers,
        data={
            "title": "自訂正則合集",
            "chapter_regex": ai_json["regex"],
            "items": '[{"type":"file","file_index":0},{"type":"file","file_index":1}]',
            "files": [
                (io.BytesIO(vol1_txt), "story_1.txt"),
                (io.BytesIO(vol2_txt), "story_2.txt"),
            ],
        },
        content_type="multipart/form-data",
    ) as merge_resp:
        assert merge_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(merge_resp.get_data()), "r") as zf:
            nav = zf.read("OEBPS/nav.xhtml").decode("utf-8")
            ncx = zf.read("OEBPS/toc.ncx").decode("utf-8")
            for ch_name in ["★ Ep.01 - 序幕雨夜", "★ Ep.02 - 暗巷交易", "★ Ep.03 - 破曉黎明", "★ Ep.04 - 終局序曲"]:
                assert ch_name in nav
                assert ch_name in ncx

    with client.post(
        "/api/epub/merge",
        headers=headers,
        data={
            "title": "單卷TXT轉EPUB",
            "chapter_regex": ai_json["regex"],
            "items": '[{"type":"file","file_index":0}]',
            "files": [(io.BytesIO(vol1_txt), "story_1.txt")],
        },
        content_type="multipart/form-data",
    ) as single_resp:
        assert single_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(single_resp.get_data()), "r") as zf:
            nav = zf.read("OEBPS/nav.xhtml").decode("utf-8")
            assert "★ Ep.01 - 序幕雨夜" in nav
            assert "★ Ep.02 - 暗巷交易" in nav


def test_selected_cover_never_falls_back_to_auto_svg_in_txt_or_epub_merge(client, tmp_path, monkeypatch):
    import urllib.request
    import epub.epub_builder as eb
    from epub.epub_builder import build_epub_from_txt_volumes

    db.upsert_user("uid-epub-a", "epuba@example.com", "EPUB User A", "password")
    headers = {"Authorization": "Bearer token-epub-a"}

    fake_ridi_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF_RIDI_COVER_BYTES\xff\xd9"
    requested_urls = []

    class _FakeImgResp:
        headers = {"Content-Type": "image/jpeg"}

        def read(self, _n=None):
            return fake_ridi_jpg

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=8):
        u = req.full_url if hasattr(req, "full_url") else str(req)
        requested_urls.append(u)
        return _FakeImgResp()

    monkeypatch.setattr(eb, "_is_public_http_url", lambda _u: True)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    txt1 = tmp_path / "angel_v1.txt"
    txt2 = tmp_path / "angel_v2.txt"
    txt1.write_text("제1화\n第一卷內容。", encoding="utf-8")
    txt2.write_text("제2화\n第二卷內容。", encoding="utf-8")

    # 1. Multi-volume TXT with selected cover_url (including #1 fragment) -> ONLY JPG cover, ZERO cover.svg
    with client.post(
        "/api/epub/merge",
        headers=headers,
        data={
            "title": "天使不會等待天秤傾斜",
            "cover_url": "https://img.ridicdn.net/cover/102137374/xxlarge#1",
            "items": '[{"type":"file","file_index":0},{"type":"file","file_index":1}]',
            "files": [
                (io.BytesIO(txt1.read_bytes()), "angel_v1.txt"),
                (io.BytesIO(txt2.read_bytes()), "angel_v2.txt"),
            ],
        },
        content_type="multipart/form-data",
    ) as resp:
        assert resp.status_code == 200
        assert requested_urls[-1] == "https://img.ridicdn.net/cover/102137374/xxlarge"
        with zipfile.ZipFile(io.BytesIO(resp.get_data()), "r") as zf:
            names = zf.namelist()
            assert not any(n.endswith(".svg") for n in names)
            assert "OEBPS/Images/cover.jpg" in names
            assert zf.read("OEBPS/Images/cover.jpg") == fake_ridi_jpg
            assert "KTALE EDITION" not in zf.read("OEBPS/Text/cover.xhtml").decode("utf-8")

    # 2. Legacy KTale TXT EPUBs (which already had KTALE EDITION cover.svg) merged with custom cover -> strips old SVG cover pages
    ep_svg_1 = tmp_path / "legacy_svg_1.epub"
    ep_svg_2 = tmp_path / "legacy_svg_2.epub"
    build_epub_from_txt_volumes([(txt1, "卷一")], ep_svg_1, title="卷一")
    build_epub_from_txt_volumes([(txt2, "卷二")], ep_svg_2, title="卷二")

    with client.post(
        "/api/epub/merge",
        headers=headers,
        data={
            "title": "合集自訂封面",
            "cover_url": "https://img.ridicdn.net/cover/102137374/xxlarge#1",
            "items": '[{"type":"file","file_index":0},{"type":"file","file_index":1}]',
            "files": [
                (io.BytesIO(ep_svg_1.read_bytes()), "legacy_svg_1.epub"),
                (io.BytesIO(ep_svg_2.read_bytes()), "legacy_svg_2.epub"),
            ],
        },
        content_type="multipart/form-data",
    ) as resp2:
        assert resp2.status_code == 200
        with zipfile.ZipFile(io.BytesIO(resp2.get_data()), "r") as zf:
            names = zf.namelist()
            assert not any(n.endswith("cover.svg") for n in names)
            assert "OEBPS/cover.jpg" in names
            assert "OEBPS/cover.xhtml" in names
            assert zf.read("OEBPS/cover.jpg") == fake_ridi_jpg
            opf = ET.fromstring(zf.read("OEBPS/content.opf").decode("utf-8"))
            spine_first = opf.find(".//{*}spine/{*}itemref")
            assert spine_first is not None and spine_first.get("idref") == "master_cover_page"


def test_series_toc_save_only_updates_each_volume_in_place(client, tmp_path, monkeypatch):
    import routes.projects_bp as projects_bp
    from epub.epub_builder import rebuild_epub_chapters

    monkeypatch.setattr(projects_bp, "_is_safe_download_path", lambda _p: True)
    db.upsert_user("uid-epub-a", "epuba@example.com", "EPUB User A", "password")
    headers = {"Authorization": "Bearer token-epub-a"}

    ep1 = tmp_path / "series_v1.epub"
    ep2 = tmp_path / "series_v2.epub"
    rebuild_epub_chapters([{"title": "원제 1화", "paragraphs": ["第一卷內容"]}], ep1, title="원제")
    rebuild_epub_chapters([{"title": "원제 2화", "paragraphs": ["第二卷內容"]}], ep2, title="원제")

    p1 = db.create_project("uid-epub-a", "v1.epub", "epub", status="completed", meta={"result_file": str(ep1), "series_id": "s_save"})
    p2 = db.create_project("uid-epub-a", "v2.epub", "epub", status="completed", meta={"result_file": str(ep2), "series_id": "s_save"})

    insp = client.post("/api/epub/inspect-chapters", headers=headers, json={"project_ids": [p1["id"], p2["id"]]})
    assert insp.status_code == 200
    chs = insp.get_json()["chapters"]
    assert chs[0]["source_project_id"] == p1["id"]
    assert chs[1]["source_project_id"] == p2["id"]
    assert chs[0]["title"] == "원제 1화"
    assert chs[1]["title"] == "원제 2화"
    assert chs[0]["volume_label"] == "第1卷"
    assert chs[1]["volume_label"] == "第2卷"

    edited = [
        {**chs[0], "title": "新譯名 第1話"},
        {**chs[1], "title": "新譯名 第2話"},
    ]
    save_resp = client.post(
        "/api/epub/rebuild-chapters",
        headers=headers,
        json={
            "title": "新譯名",
            "project_ids": [p1["id"], p2["id"]],
            "save_only": True,
            "chapters": edited,
        },
    )
    assert save_resp.status_code == 200
    assert "application/json" in save_resp.content_type
    sj = save_resp.get_json()
    assert sj["saved"] is True
    assert sj["saved_count"] == 2

    with zipfile.ZipFile(ep1, "r") as z1, zipfile.ZipFile(ep2, "r") as z2:
        assert "新譯名 第1話" in z1.read("OEBPS/nav.xhtml").decode("utf-8")
        assert "新譯名 第2話" in z2.read("OEBPS/nav.xhtml").decode("utf-8")
        main_css = z1.read("OEBPS/Styles/main.css").decode("utf-8")
        assert "text-align: center;" in main_css
        assert "border-bottom" not in main_css


def test_upload_auto_translates_book_title_when_api_works_and_falls_back_safely(client, tmp_path, monkeypatch):
    from types import SimpleNamespace
    import crypto
    import routes.projects_bp as projects_bp
    from epub.epub_builder import _clean_cover_search_title

    up_dir = tmp_path / "uploads"
    up_dir.mkdir()
    monkeypatch.setattr(projects_bp, "UPLOAD_FOLDER", str(up_dir))
    monkeypatch.setattr(projects_bp, "_is_safe_download_path", lambda _p: True)

    db.upsert_user("uid-epub-a", "epuba@example.com", "EPUB User A", "password")
    headers = {"Authorization": "Bearer token-epub-a"}

    # 1. No API key configured -> upload succeeds cleanly keeping original Korean filename
    r_no_key = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO("본문".encode("utf-8")), "브로드웨이 블루스 - 체심.txt")},
        content_type="multipart/form-data",
    )
    assert r_no_key.status_code == 200
    assert r_no_key.get_json()["filename"] == "브로드웨이 블루스 - 체심.txt"
    assert r_no_key.get_json()["title_translation_note"] == "no_api_key"

    # Configure default encrypted API key
    db.create_api_config(
        user_uid="uid-epub-a",
        label="Title Translator",
        provider="deepseek",
        base_url="https://api.deepseek.com",
        model_name="deepseek-chat",
        api_key_encrypted=crypto.encrypt_secret("sk-title-ok"),
        key_last4="leok",
        is_default=True,
    )

    # 2. When API call fails -> upload STILL succeeds cleanly keeping original filename
    class _BrokenCompletions:
        def create(self, **kwargs):
            raise RuntimeError("API unreachable")

    monkeypatch.setattr(
        projects_bp,
        "_build_openai_client",
        lambda *a, **kw: SimpleNamespace(chat=SimpleNamespace(completions=_BrokenCompletions())),
    )
    r_broken = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO("본문".encode("utf-8")), "뒤집힌 보드.txt")},
        content_type="multipart/form-data",
    )
    assert r_broken.status_code == 200
    assert r_broken.get_json()["filename"] == "뒤집힌 보드.txt"
    assert r_broken.get_json()["title_translation_note"].startswith("llm_error:")

    # 3. Working API -> single upload translates title + multi-volume upload reuses zh_title with only 1 LLM call
    llm_calls = []

    class _WorkingCompletions:
        def create(self, **kwargs):
            llm_calls.append(kwargs["messages"][1]["content"])
            user_txt = kwargs["messages"][1]["content"]
            if "브로드웨이 블루스" in user_txt:
                out = "百老匯藍調"
            else:
                out = "天使不會等待天秤傾斜"
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=out))])

    monkeypatch.setattr(
        projects_bp,
        "_build_openai_client",
        lambda *a, **kw: SimpleNamespace(chat=SimpleNamespace(completions=_WorkingCompletions())),
    )

    r_single = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO("본문".encode("utf-8")), "브로드웨이 블루스 - 체심.txt")},
        content_type="multipart/form-data",
    )
    assert r_single.status_code == 200
    j_single = r_single.get_json()
    assert j_single["filename"] == "百老匯藍調 브로드웨이 블루스 - 체심.txt"
    assert j_single["translated_zh_title"] == "百老匯藍調"
    assert len(llm_calls) == 1

    # Placeholder upload.txt skips LLM
    r_placeholder = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO("hello".encode("utf-8")), "upload.txt")},
        content_type="multipart/form-data",
    )
    assert r_placeholder.status_code == 200
    assert r_placeholder.get_json()["filename"] == "upload.txt"
    assert len(llm_calls) == 1

    # Series vol 1 translates ONCE; vol 2 passes translated_zh_title with 0 additional LLM calls
    r_v1 = client.post(
        "/api/upload",
        headers=headers,
        data={
            "series_id": "s_bi",
            "series_title": "천사는 천칭이 기울길 기다리지 않는다 (1～2卷)",
            "volume_index": "1",
            "file": (io.BytesIO("1권 내용".encode("utf-8")), "천사는 천칭이 기울길 기다리지 않는다 1권.txt"),
        },
        content_type="multipart/form-data",
    )
    assert r_v1.status_code == 200
    j_v1 = r_v1.get_json()
    assert j_v1["translated_zh_title"] == "天使不會等待天秤傾斜"
    assert j_v1["series_title"] == "天使不會等待天秤傾斜 천사는 천칭이 기울길 기다리지 않는다 (1～2卷)"
    assert j_v1["filename"] == "天使不會等待天秤傾斜 천사는 천칭이 기울길 기다리지 않는다 1권.txt"
    assert len(llm_calls) == 2

    r_v2 = client.post(
        "/api/upload",
        headers=headers,
        data={
            "series_id": "s_bi",
            "series_title": j_v1["series_title"],
            "translated_zh_title": j_v1["translated_zh_title"],
            "volume_index": "2",
            "file": (io.BytesIO("2권 내용".encode("utf-8")), "천사는 천칭이 기울길 기다리지 않는다 2권.txt"),
        },
        content_type="multipart/form-data",
    )
    assert r_v2.status_code == 200
    j_v2 = r_v2.get_json()
    assert j_v2["filename"] == "天使不會等待天秤傾斜 천사는 천칭이 기울길 기다리지 않는다 2권.txt"
    assert j_v2["title_translation_note"] == "reused"
    assert len(llm_calls) == 2

    # Cover search helper still isolates original Korean title from bilingual name
    assert _clean_cover_search_title(j_v1["filename"]) == "천사는 천칭이 기울길 기다리지 않는다"


def test_ai_txt_regex_handles_unescaped_json_reasoning_retry_and_exclamation_headings():
    from types import SimpleNamespace
    from epub.epub_builder import extract_txt_heading_samples_for_ai, generate_txt_chapter_regex_with_ai

    txt_sample = (
        "1화. 사랑을 모르는 당신이 불쌍해요!\n"
        "\"잠깐만요!\" 그녀가 소리쳤다.\n"
        "그는 천천히 고개를 저었다.\n\n"
        "2화. 두 번째 만남?\n"
        "본문 문장입니다.\n\n"
        "3화. 세 번째 장!\n"
        "또 다른 본문입니다.\n"
    )
    samples = extract_txt_heading_samples_for_ai([("v1", txt_sample)])
    # Exclamation/question chapter headings must NOT be miscategorized as negatives
    assert not any("1화." in neg for neg in samples["negatives"])
    assert any("1화." in pos for pos in samples["positives"])
    assert samples["clusters"] and samples["clusters"][0]["count"] >= 3

    calls = []

    class _RetryCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                # Simulate thinking model putting output in reasoning_content AND returning a 0-match regex
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="", reasoning_content='{"regex": "^NO_MATCH_999$", "reason": "wrong"}'))],
                    usage=SimpleNamespace(prompt_tokens=120, completion_tokens=80, total_tokens=200),
                )
            # Simulate common LLM single-backslash JSON escape inside regex string: ^\d+화\.
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=r'{"regex": "^\d+화\..+$", "reason": "匹配 數字화. 標題"}'))],
                usage=SimpleNamespace(prompt_tokens=160, completion_tokens=30, total_tokens=190),
            )

    res = generate_txt_chapter_regex_with_ai(
        [("v1", txt_sample)],
        client=SimpleNamespace(chat=SimpleNamespace(completions=_RetryCompletions())),
        model="deepseek-reasoner",
    )
    assert len(calls) == 2
    assert calls[0]["max_tokens"] == 10000
    assert res["regex"] == r"^\d+화\..+$"
    assert res["max_tokens"] == 10000
    assert res["usage"]["total_tokens"] == 390

    # Custom user-specified max_tokens is honored
    calls.clear()
    res_custom = generate_txt_chapter_regex_with_ai(
        [("v1", txt_sample)],
        client=SimpleNamespace(chat=SimpleNamespace(completions=_RetryCompletions())),
        model="deepseek-reasoner",
        max_tokens=16384,
    )
    assert calls[0]["max_tokens"] == 16384
    assert res_custom["max_tokens"] == 16384

    # Both attempts fail -> automatic fallback to best-matching built-in preset
    class _AlwaysBadCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"regex":"^NEVER_MATCH_ANYTHING$","reason":"bad"}'))],
                usage=SimpleNamespace(prompt_tokens=50, completion_tokens=20, total_tokens=70),
            )

    res_fb = generate_txt_chapter_regex_with_ai(
        [("v1", txt_sample)],
        client=SimpleNamespace(chat=SimpleNamespace(completions=_AlwaysBadCompletions())),
        model="deepseek-chat",
    )
    assert "內建規則" in res_fb["reason"]
    assert res_fb["usage"]["total_tokens"] == 140


def test_api_txt_regex_ai_forwards_custom_max_tokens(client, tmp_path, monkeypatch):
    from types import SimpleNamespace
    import routes.projects_bp as pbp

    db.upsert_user("uid-epub-a", "epuba@example.com", "EPUB User A", "password")
    headers = {"Authorization": "Bearer token-epub-a", "X-User-API-Key": "sk-test"}
    txt_p = tmp_path / "chap.txt"
    txt_p.write_text("1화. 시작\n본문입니다.\n\n2화. 전개\n내용입니다.\n", encoding="utf-8")
    proj = db.create_project("uid-epub-a", "chap.txt", "txt", status="uploaded", meta={"file_path": str(txt_p)})

    seen_calls = []

    class _CapCompletions:
        def create(self, **kwargs):
            seen_calls.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=r'{"regex":"^\\d+화\\..+$","reason":"ok"}'))],
                usage=SimpleNamespace(prompt_tokens=40, completion_tokens=15, total_tokens=55),
            )

    monkeypatch.setattr(pbp, "_build_openai_client", lambda *a, **kw: SimpleNamespace(chat=SimpleNamespace(completions=_CapCompletions())))
    resp = client.post(
        "/api/epub/txt-regex-ai",
        headers=headers,
        json={"items": [{"type": "project", "id": proj["id"]}], "model": "deepseek-chat", "max_tokens": 12288},
    )
    assert resp.status_code == 200
    j = resp.get_json()
    assert j["status"] == "success"
    assert j["max_tokens"] == 12288
    assert seen_calls and seen_calls[0]["max_tokens"] == 12288


def test_save_epub_project_meta_updates_title_author_cover_on_series(client, tmp_path):
    import json
    from epub.epub_builder import inspect_chapters_from_file, rebuild_epub_chapters

    db.upsert_user("uid-epub-a", "epuba@example.com", "EPUB User A", "password")
    headers = {"Authorization": "Bearer token-epub-a"}

    ep1 = tmp_path / "tokki1.epub"
    ep2 = tmp_path / "tokki2.epub"
    rebuild_epub_chapters([{"title": "1話", "paragraphs": ["第一卷內容"]}], ep1, title="토끼탕", author="@tokki")
    rebuild_epub_chapters([{"title": "2話", "paragraphs": ["第二卷內容"]}], ep2, title="토끼탕", author="@tokki")

    p1 = db.create_project("uid-epub-a", "토끼탕 1권.epub", "epub", status="completed", meta={"result_file": str(ep1), "series_id": "s_tokki", "series_title": "토끼탕"})
    p2 = db.create_project("uid-epub-a", "토끼탕 2권.epub", "epub", status="completed", meta={"result_file": str(ep2), "series_id": "s_tokki", "series_title": "토끼탕"})

    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01"
        b"\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    resp = client.post(
        "/api/epub/save-project-meta",
        headers=headers,
        data={
            "project_ids": json.dumps([p1["id"], p2["id"]]),
            "title": "兔湯 토끼탕",
            "author": "tokki 新筆名",
            "chapters_titles": json.dumps([
                {"source_href": "OEBPS/Text/ch_001.xhtml", "title": "第1話 新標題", "source_project_id": p1["id"]},
                {"source_href": "OEBPS/Text/ch_001.xhtml", "title": "第2話 新標題", "source_project_id": p2["id"]},
            ]),
            "cover": (io.BytesIO(png_bytes), "new_cover.png"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    j = resp.get_json()
    assert j["saved"] is True
    assert j["saved_count"] == 2
    assert j["updated_epubs"] == 2
    assert j["has_cover"] is True

    # Project metadata persisted (series_title, book_title, author, cover_path)
    u1 = db.get_project(p1["id"], "uid-epub-a")
    u2 = db.get_project(p2["id"], "uid-epub-a")
    assert u1["meta"]["series_title"] == "兔湯 토끼탕"
    assert u2["meta"]["series_title"] == "兔湯 토끼탕"
    assert u1["meta"]["author"] == "tokki 新筆名"
    assert Path(u1["meta"]["cover_path"]).exists()

    # Rebuilt EPUBs reflect updated OPF title, author, PNG cover, and chapter TOC titles in-place
    insp1 = inspect_chapters_from_file(ep1)
    assert insp1["title"] == "兔湯 토끼탕"
    assert insp1["author"] == "tokki 新筆名"
    assert insp1["has_cover"] is True
    assert insp1["chapters"][0]["title"] == "第1話 新標題"
    with zipfile.ZipFile(ep1, "r") as z1, zipfile.ZipFile(ep2, "r") as z2:
        assert "OEBPS/Images/cover.png" in z1.namelist()
        assert "第2話 新標題" in z2.read("OEBPS/nav.xhtml").decode("utf-8")


def test_txt_regex_presets_cover_all_chinese_and_korean_patterns():
    from epub.epub_builder import TXT_CHAPTER_REGEX_PRESETS, compile_chapter_regex

    # Every built-in preset must compile cleanly via both ID and raw pattern string
    by_id = {p["id"]: p["pattern"] for p in TXT_CHAPTER_REGEX_PRESETS}
    assert len(by_id) >= 18
    for pid, pat_str in by_id.items():
        compiled_by_id, _ = compile_chapter_regex(pid)
        compiled_by_pat, _ = compile_chapter_regex(pat_str)
        assert compiled_by_id.pattern == compiled_by_pat.pattern

    cases = {
        "zh_chapter": (["第0012章\t長標題測試", "제1장 서막", "序章"], ["他推門走了進來。"]),
        "classical_light": (["第一回 風雪夜", "제2회 폭풍", "상편"], ["今天天氣不錯。"]),
        "front_matter_chapter": (["簡介 讀一本書", "줄거리 작품 소개", "第3章"], ["「別說話。」"]),
        "body_label_chapter": (["正文 讀一本書", "본문 1화 시작"], ["正文後面還有故事。"]),
        "unit_prefix_num": (["卷五 終焉", "권1 서장", "1부 프롤로그"], ["他點了點頭。"]),
        "ko_chapter": (["12화. 각성", "(3화) 만남", "작가의 말", "외전 1"], ["그녀는 조용히 웃었다."]),
        "en_chapter": (["Section 4 Title", "Book II", "Prologue"], ["Section of this room is dark."]),
        "cjk_num_heading": (["一、開端", "二十四章 決戰", "肆. 標題"], ["她說了一句話。"]),
        "num_dot": (["001 | 標題", "1-2 分支事件", "일. 서막"], ["她等了1小時。"]),
        "num_only": (["12", "一百七十", "일"], ["這是一個句子。"]),
        "num_symbol_title": (["1 ☪ 讀一本書", "12 ★ 첫만남"], ["一共只有 1 個選項。"]),
        "symbol_regular": (["◇ 第21章 讀一本書", "★ 12화 제목", "【第一章 啟程"], ["◇ 這不是章節，因為太長而且沒有關鍵詞標記。"]),
        "bracket_seq_heading": (["[1]001.:讀一本書", "[1]第一章:啟程", "[14]公告:通知", "【標籤】 標題", "[공지] 휴재 안내"], ["[1]"]),
        "brackets": (["『讀一本書』", "(11)讀一本書", "〈외전〉"], ["「這是一句完整的對話，雖然也很短。」"]),
        "title_num": (["讀一本書124", "讀一本書（一） 番外", "제목(완결)"], ["這本書很好看。"]),
        "symbol_div": (["☆、讀一本書", "◆ 새로운 시작", "==="], ["普通句子。"]),
        "markdown_heading": (["===讀一本書===", "標題 ____", "# 第一章"], ["=== 只是對話中的一部分。"]),
        "short_cjk": (["讀一本書", "첫 번째 만남"], ["「你好。」", "這是一句帶句號的話。"]),
    }

    for pid, (positives, negatives) in cases.items():
        pat, _ = compile_chapter_regex(pid)
        for pos in positives:
            assert pat.match(pos), f"Preset {pid!r} should match {pos!r}"
        for neg in negatives:
            assert not pat.match(neg), f"Preset {pid!r} should NOT match {neg!r}"


def test_ai_txt_regex_chapter1_anchor_followup_and_overmatch_preset_guard():
    from types import SimpleNamespace
    from epub.epub_builder import generate_txt_chapter_regex_with_ai

    # Build a 220+ line novel where short reaction lines trigger noisy presets (>45 hits)
    # while true chapters follow "百老匯藍調. N" starting right after an opening blurb.
    short_noise = [
        "他點了點頭", "真的嗎", "我不知道", "這不可能", "算了吧", "別這樣",
        "太好了", "再說吧", "誰知道呢", "應該沒事", "快走吧", "先等等",
    ]
    prose_block = "\n".join([f"基斯看著窗外的街景慢慢說出第{i}句話，心中思緒萬千。" for i in range(1, 36)])
    lines = ["簡介", "1950年代百老匯物語"]
    for ch in range(1, 6):
        lines.append("")
        lines.append(f"百老匯藍調. {ch}")
        lines.extend(short_noise)
        lines.append(prose_block)
    novel_text = "\n".join(lines)

    seen_messages = []

    class _Chapter1RetryCompletions:
        def create(self, **kwargs):
            seen_messages.append(kwargs["messages"])
            if len(seen_messages) == 1:
                # Overly narrow regex that matches ONLY chapter 1 verbatim
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=(
                        '{"chapter1_line":"百老匯藍調. 1","regex":"^百老匯藍調\\\\. 1$","reason":"僅首章"}'
                    )))],
                    usage=SimpleNamespace(prompt_tokens=150, completion_tokens=30, total_tokens=180),
                )
            # Uses follow-up candidates supplied from chapter 1 anchor to generalize to 1..N
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=(
                    '{"chapter1_line":"百老匯藍調. 1","regex":"^百老匯藍調\\\\.\\\\s*\\\\d+$","reason":"依首章推及各章"}'
                )))],
                usage=SimpleNamespace(prompt_tokens=200, completion_tokens=35, total_tokens=235),
            )

    res = generate_txt_chapter_regex_with_ai(
        [("百老匯藍調", novel_text)],
        client=SimpleNamespace(chat=SimpleNamespace(completions=_Chapter1RetryCompletions())),
        model="deepseek-chat",
    )
    assert len(seen_messages) == 2
    first_user_prompt = seen_messages[0][1]["content"]
    retry_user_prompt = seen_messages[1][-1]["content"]
    assert "【開頭原文】" in first_user_prompt
    assert "百老匯藍調. 1" in first_user_prompt
    assert "title_num(5條)" in first_user_prompt
    assert "後續同結構候選行參考" in retry_user_prompt
    assert "百老匯藍調. 2" in retry_user_prompt
    assert res["chapter1_line"] == "百老匯藍調. 1"
    assert res["regex"] == r"^百老匯藍調\.\s*\d+$"

    # When noisy preset enters top-3 candidates, prompt explicitly flags it as 疑過多
    noisy_novel = "\n".join(
        ["★ 01 ★ 開端"] + short_noise * 5 + [prose_block]
        + ["★ 02 ★ 延續"] + short_noise * 5 + [prose_block]
    )
    noisy_prompts = []

    class _CaptureOnly:
        def create(self, **kwargs):
            noisy_prompts.append(kwargs["messages"])
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=(
                    '{"chapter1_line":"★ 01 ★ 開端","regex":"^★\\\\s*\\\\d+\\\\s*★.+$","reason":"match star"}'
                )))],
                usage=SimpleNamespace(prompt_tokens=80, completion_tokens=20, total_tokens=100),
            )

    generate_txt_chapter_regex_with_ai(
        [("star", noisy_novel)],
        client=SimpleNamespace(chat=SimpleNamespace(completions=_CaptureOnly())),
        model="deepseek-chat",
    )
    assert "疑過多" in noisy_prompts[0][1]["content"]

    # If AI fails both attempts, fallback must avoid over-matched noisy short_cjk (60 hits) and pick title_num (5 hits)
    class _AlwaysOvermatchCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"chapter1_line":"百老匯藍調. 1","regex":"^.*$","reason":"too broad"}'))],
                usage=SimpleNamespace(prompt_tokens=50, completion_tokens=10, total_tokens=60),
            )

    fb = generate_txt_chapter_regex_with_ai(
        [("百老匯藍調", novel_text)],
        client=SimpleNamespace(chat=SimpleNamespace(completions=_AlwaysOvermatchCompletions())),
        model="deepseek-chat",
    )
    assert "5 章" in fb["reason"]










