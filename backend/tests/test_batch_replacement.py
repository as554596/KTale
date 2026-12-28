"""Unit and integration tests for KTale Batch Replacement (engine + routes)."""

from __future__ import annotations

import gzip
import io
import json
import os
import sys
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
from quality.batch_replacement import (  # noqa: E402
    ReplacementRule,
    apply_rules,
    parse_rule_file_bytes,
    parse_rule_text,
    replace_epub_file,
    replace_txt_file,
)


FAKE_USERS = {
    "token-repl-a": {
        "uid": "uid-repl-a",
        "email": "repla@example.com",
        "name": "Replace User A",
        "firebase": {"sign_in_provider": "password"},
    },
    "token-repl-b": {
        "uid": "uid-repl-b",
        "email": "replb@example.com",
        "name": "Replace User B",
        "firebase": {"sign_in_provider": "google.com"},
    },
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    test_db = str(tmp_path / "test_repl.db")
    monkeypatch.setenv("DB_PATH", test_db)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", TEST_FERNET_KEY)
    monkeypatch.setenv("ALLOW_SERVER_KEY_FOR_AUTH_USERS", "false")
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


def _create_synthetic_epub(path: Path, body_xhtml: str, ncx_title: str = "Chapter One") -> None:
    container_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        "<rootfiles>"
        '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
        "</rootfiles>"
        "</container>"
    )
    opf_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>Sample Book</dc:title>"
        '<dc:identifier id="uid">urn:uuid:1234</dc:identifier>'
        "</metadata>"
        "<manifest>"
        '<item id="ch1" href="Text/ch1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        '<item id="css" href="Styles/main.css" media-type="text/css"/>'
        "</manifest>"
        '<spine toc="ncx"><itemref idref="ch1"/></spine>'
        "</package>"
    )
    ncx_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        "<navMap>"
        '<navPoint id="np1" playOrder="1">'
        f"<navLabel><text>{ncx_title}</text></navLabel>"
        '<content src="Text/ch1.xhtml"/>'
        "</navPoint>"
        "</navMap>"
        "</ncx>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml)
        zf.writestr("OEBPS/content.opf", opf_xml)
        zf.writestr("OEBPS/toc.ncx", ncx_xml)
        zf.writestr("OEBPS/Styles/main.css", "body { color: #1F1D1A; }")
        zf.writestr("OEBPS/Text/ch1.xhtml", body_xhtml)


def test_parse_rules_txt_anchors_json_red_and_encrypted_red():
    raw_txt = (
        "# comment line\n"
        "林逸->林奕\n"
        "hello #-># hi \n"
        "bad_line_without_sep\n"
    )
    rules, warnings = parse_rule_text(raw_txt)
    assert len(rules) == 2
    assert rules[0].src == "林逸" and rules[0].dst == "林奕"
    assert rules[1].src == "hello" and rules[1].dst == "hi "
    assert len(warnings) == 1

    # CP949 TXT bytes
    cp949_bytes = "舊稱->新稱\n".encode("cp949")
    cp_rules, _ = parse_rule_file_bytes("rules.txt", cp949_bytes)
    assert len(cp_rules) == 1 and cp_rules[0].src == "舊稱" and cp_rules[0].dst == "新稱"

    # Unencrypted gzipped .red v2 JSON
    red_payload = json.dumps({"version": 2, "rules": [{"src": "foo", "dst": "bar", "regex": True}]}).encode("utf-8")
    red_gz = gzip.compress(red_payload)
    red_rules, _ = parse_rule_file_bytes("sample.red", red_gz)
    assert len(red_rules) == 1 and red_rules[0].src == "foo" and red_rules[0].regex is True

    # Encrypted Reeden private .red rejected with actionable message
    with pytest.raises(ValueError, match="加密"):
        parse_rule_file_bytes("private.red", b"RED\x01encrypted-bytes")


def test_apply_rules_sequential_regex_and_error_isolation():
    rules = [
        ReplacementRule(src="[unclosed", dst="x", regex=True),
        ReplacementRule(src="Alpha", dst="Beta", case_sensitive=False),
        ReplacementRule(src=r"Beta (\d+)", dst=r"Gamma-\1", regex=True),
    ]
    res = apply_rules("alpha 12 and ALPHA 34", rules, capture_occurrences=True)
    assert res.text == "Gamma-12 and Gamma-34"
    assert res.replacement_count == 4  # 2 from Alpha->Beta + 2 from Beta (\d+)->Gamma-\1
    assert len(res.errors) == 1 and "invalid regex" in res.errors[0]
    assert len(res.occurrences) == 4
    assert res.occurrences[0].match_text == "alpha"


def test_replace_epub_preserves_header_ruby_css_whitespace_and_updates_ncx(tmp_path):
    epub_path = tmp_path / "book.epub"
    xhtml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n'
        '<html xmlns="http://www.w3.org/1999/xhtml">\n'
        "<head><style>.foo { content: '林逸'; }</style></head>\n"
        "<body>\n"
        '<p class="para">  林逸說：「<ruby>舊稱<rt>林逸</rt></ruby>」與 <em> 舊稱 </em></p>\n'
        "</body>\n</html>"
    )
    _create_synthetic_epub(epub_path, xhtml, ncx_title="林逸的序章")

    rules = [
        ReplacementRule(src="林逸", dst="林奕"),
        ReplacementRule(src="舊稱", dst="新稱"),
    ]
    preview = replace_epub_file(str(epub_path), rules, dry_run=True)
    assert preview.replacement_count == 4  # body 林逸 + body 舊稱 x2 + ncx 林逸
    assert preview.changed is True

    # Dry run must not touch disk
    with zipfile.ZipFile(epub_path, "r") as zf:
        assert "林逸說" in zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")

    applied = replace_epub_file(str(epub_path), rules, dry_run=False)
    assert applied.replacement_count == 4
    with zipfile.ZipFile(epub_path, "r") as zf:
        infos = zf.infolist()
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED

        updated_ch1 = zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")
        assert updated_ch1.startswith('<?xml version="1.0" encoding="utf-8"?>')
        assert "<!DOCTYPE html PUBLIC" in updated_ch1
        assert "  林奕說：「" in updated_ch1
        assert "<rt>林逸</rt>" in updated_ch1  # ruby <rt> untouched
        assert "<em> 新稱 </em></p>" in updated_ch1  # inline tag + inner spaces preserved
        assert "content: '林逸'" in updated_ch1  # <style> untouched

        updated_ncx = zf.read("OEBPS/toc.ncx").decode("utf-8")
        assert "<text>林奕的序章</text>" in updated_ncx


def test_replace_txt_preserves_utf8_bom(tmp_path):
    txt_path = tmp_path / "novel.txt"
    txt_path.write_bytes("第一行：舊名\r\n第二行：舊名\r\n".encode("utf-8-sig"))

    res = replace_txt_file(str(txt_path), [ReplacementRule(src="舊名", dst="新名")], dry_run=False)
    assert res.changed is True
    assert res.replacement_count == 2
    raw = txt_path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert raw.decode("utf-8-sig") == "第一行：新名\r\n第二行：新名\r\n"


def test_replacement_routes_projects_and_files(client, tmp_path):
    # 1. Create a completed TXT project owned by uid-repl-a
    out_txt = tmp_path / "1797489000000_Sample_translated.txt"
    src_txt = tmp_path / "1797489000000_Sample.txt"
    src_txt.write_text("옛이름 등장\n", encoding="utf-8")
    out_txt.write_text("舊名字登場\n", encoding="utf-8")
    report_path = tmp_path / "1797489000000_Sample_translated_quality_report.json"
    report_path.write_text(
        json.dumps({
            "file_type": "txt",
            "total_items": 1,
            "all_paragraphs": [{"index": 0, "original": "옛이름 등장", "text": "舊名字登場", "confidence": 1.0, "issues": []}],
            "low_quality_paragraphs": [],
            "summary": {"total": 1, "high": 1, "medium": 0, "low": 0, "problem_count": 0},
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    proj_id = "proj-repl-1"
    db.upsert_user("uid-repl-a", email="repla@example.com")
    db.upsert_user("uid-repl-b", email="replb@example.com")
    db.create_project(
        "uid-repl-a",
        "1797489000000_Sample.txt",
        "txt",
        status="completed",
        project_id=proj_id,
        meta={
            "file_path": str(src_txt),
            "result_file": str(out_txt),
            "report_path": str(report_path),
        },
    )

    headers_a = {"Authorization": "Bearer token-repl-a"}
    headers_b = {"Authorization": "Bearer token-repl-b"}

    # Parse rules endpoint
    parse_resp = client.post(
        "/api/replacement/parse-rules",
        json={"rules_text": "舊名字->新名字\n"},
        headers=headers_a,
    )
    assert parse_resp.status_code == 200
    assert parse_resp.get_json()["rules"][0]["dst"] == "新名字"

    # Cross-user access blocked
    forb = client.post(
        "/api/replacement/projects",
        json={"task_ids": [proj_id], "rules": [{"src": "舊名字", "dst": "新名字"}], "dry_run": False},
        headers=headers_b,
    )
    assert forb.status_code == 403

    # Preview (dry_run=True) does not mutate file
    prev = client.post(
        "/api/replacement/projects",
        json={"task_ids": [proj_id], "rules": [{"src": "舊名字", "dst": "新名字"}], "dry_run": True},
        headers=headers_a,
    )
    assert prev.status_code == 200
    prev_json = prev.get_json()
    assert prev_json["total_replacements"] == 1
    assert "舊名字" in out_txt.read_text(encoding="utf-8")

    # Apply (dry_run=False) updates file and rescans report
    app_resp = client.post(
        "/api/replacement/projects",
        json={"task_ids": [proj_id], "rules": [{"src": "舊名字", "dst": "新名字"}], "dry_run": False},
        headers=headers_a,
    )
    assert app_resp.status_code == 200
    app_json = app_resp.get_json()
    assert app_json["total_replacements"] == 1
    assert proj_id in app_json["rescanned_task_ids"]
    assert out_txt.read_text(encoding="utf-8").strip() == "新名字登場"
    rescanned_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert rescanned_report["all_paragraphs"][0]["text"] == "新名字登場"

    # Standalone file replacement + one-time download cleanup
    up_epub = tmp_path / "upload_test.epub"
    _create_synthetic_epub(up_epub, '<?xml version="1.0" encoding="utf-8"?><html><body><p>舊詞測試</p></body></html>')
    file_resp = client.post(
        "/api/replacement/files",
        data={
            "rules": json.dumps([{"src": "舊詞", "dst": "新詞"}]),
            "dry_run": "false",
            "files": (io.BytesIO(up_epub.read_bytes()), "1797489000000_MyNovel.epub"),
        },
        content_type="multipart/form-data",
        headers=headers_a,
    )
    assert file_resp.status_code == 200
    fj = file_resp.get_json()
    assert fj["total_replacements"] == 1
    assert fj["download_name"] == "MyNovel.epub"

    # Wrong user cannot download
    assert client.get(fj["download_url"], headers=headers_b).status_code == 403

    # Owner downloads processed EPUB cleanly, then job is cleaned up
    dl = client.get(fj["download_url"], headers=headers_a)
    assert dl.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dl.data), "r") as zf:
        assert "新詞測試" in zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")

    # Second fetch returns 404 after cleanup
    assert client.get(fj["download_url"], headers=headers_a).status_code == 404


def test_parse_reeden_red_v1_v2_and_dollar_backreferences():
    # Reeden RED\x01 + gzip purifyRule payload (matching 替換規則_8845.red structure)
    purify_payload = {
        "version": 1,
        "type": "purifyRule",
        "data": [
            {"rule": "喫", "target": "吃", "isRegex": False, "enabled": True, "sortOrder": 9},
            {"rule": "」”\ufe01", "target": "」", "isRegex": False, "enabled": True, "sortOrder": 4},
            {"rule": '"(.*?)"', "target": " 「$1」", "isRegex": True, "enabled": True, "sortOrder": 27},
            {"rule": "‘(.*?)’", "target": "『$1』", "isRegex": True, "enabled": True, "sortOrder": 28},
            {"rule": "ignored", "target": "x", "isRegex": False, "enabled": False, "sortOrder": 99},
        ],
    }
    red_v1 = b"RED\x01" + gzip.compress(json.dumps(purify_payload, ensure_ascii=False).encode("utf-8"))
    rules, warnings = parse_rule_file_bytes("替換規則_8845.red", red_v1)
    assert warnings == []
    # Sorted by sortOrder (4, 9, 27, 28, 99)
    assert [r.src for r in rules] == ["」”\ufe01", "喫", '"(.*?)"', "‘(.*?)’", "ignored"]
    assert rules[2].regex is True and rules[4].enabled is False

    applied = apply_rules('他喫著說："你好"與「沒事」”\ufe01與‘世界’', rules)
    assert applied.text == "他吃著說： 「你好」與「沒事」與『世界』"

    # RED\x10 shareable plain payload succeeds, private encrypted RED\x10 raises
    plain_manifest = json.dumps({"resourceType": "purifyRule", "containerMode": "share", "algorithm": "none"}).encode("utf-8")
    plain_body = gzip.compress(json.dumps({"data": [{"rule": "纔", "target": "才"}]}, ensure_ascii=False).encode("utf-8"))
    red_v2_plain = b"RED\x10" + len(plain_manifest).to_bytes(4, "big") + plain_manifest + plain_body
    v2_rules, _ = parse_rule_file_bytes("share.red", red_v2_plain)
    assert len(v2_rules) == 1 and v2_rules[0].src == "纔" and v2_rules[0].dst == "才"

    priv_manifest = json.dumps({"resourceType": "purifyRule", "containerMode": "private", "algorithm": "aes-gcm"}).encode("utf-8")
    red_v2_priv = b"RED\x10" + len(priv_manifest).to_bytes(4, "big") + priv_manifest + b"cipher"
    with pytest.raises(ValueError, match="加密"):
        parse_rule_file_bytes("priv.red", red_v2_priv)


def test_default_traditional_rules_applied_to_epub_and_txt_translations():
    from types import SimpleNamespace
    from language.traditional_converter import apply_default_traditional_rules
    from quality.smart_translator import SmartTranslator
    from epub.translator import _translate_batch_with_status

    sample = (
        '他喫完飯（笑了）對「她”說："真奇怪"...'
        '“這是‘祕密’」？‘這句」和「那句’還有『錯位”與\'單引」爲什麼裏着説，,?! '
        "[[T0]]It's Tom's[[/T0]] https://example.com/a?x=1"
    )
    cleaned = apply_default_traditional_rules(sample, target_lang="zh-HK")
    assert "吃" in cleaned and "喫" not in cleaned
    assert "（" not in cleaned and "）" not in cleaned
    assert "「她」" in cleaned
    assert "「真奇怪」……" in cleaned
    assert "「這是『祕密』」？" in cleaned
    assert "「這句」和「那句」還有『錯位』與「單引」" in cleaned
    assert "為什麼裏着說，？！" in cleaned
    assert "[[T0]]It's Tom's[[/T0]]" in cleaned
    assert "https://example.com/a?x=1" in cleaned

    # Simplified Chinese mode leaves text untouched
    assert apply_default_traditional_rules('他说："你好"', target_lang="simplified") == '他说："你好"'

    # SmartTranslator applies default Traditional rules on parsed output
    st = SmartTranslator(client=SimpleNamespace(), model="fake", glossary_dict={}, output_language="zh-TW")
    parsed = st._parse_jsonline_output(
        '{"index": 0, "text": "他喫著說：\\"沒事」”\\ufe01...（笑）"}',
        [{"index": 0, "text": "src"}],
    )
    assert parsed[0]["text"] == "他吃著說：「沒事」……笑"

    # EPUB batch translator applies default Traditional rules when output_language is Traditional
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **_kw: SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content='["他纔來,就「走了”..."]'))]
                )
            )
        )
    )
    epub_res, epub_err, _ = _translate_batch_with_status(
        fake_client, "fake", ["그는 왔다."], {}, output_language="zh-HK"
    )
    assert epub_err is None
    assert epub_res == ["他才來，就「走了」……"]

    # Nested and split-tag curly double quotes
    assert apply_default_traditional_rules('“這裡有『重點』”', target_lang="zh-HK") == "「這裡有『重點』」"
    assert apply_default_traditional_rules('“這裡有「重點」”', target_lang="zh-HK") == "「這裡有「重點」」"


def test_normalize_file_default_traditional_rules_epub_preserves_inline_tags_and_skips_korean(tmp_path):
    from quality.batch_replacement import normalize_file_default_traditional_rules

    zh_epub = tmp_path / "zh_legacy.epub"
    _create_synthetic_epub(zh_epub, body_xhtml='<p>“你好，<em>朋友</em>”</p><p>“這裡有『重點』”</p>')
    assert normalize_file_default_traditional_rules(str(zh_epub), target_lang="zh-TW") is True
    with zipfile.ZipFile(zh_epub, "r") as zf:
        ch1 = zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")
    assert "「你好，<em>朋友</em>」" in ch1
    assert "「這裡有『重點』」" in ch1
    assert "“" not in ch1 and "”" not in ch1

    # Running again is a no-op
    assert normalize_file_default_traditional_rules(str(zh_epub), target_lang="zh-TW") is False

    # Simplified mode leaves file untouched
    zh_simp = tmp_path / "simp.epub"
    _create_synthetic_epub(zh_simp, body_xhtml='<p>“你好”</p>')
    assert normalize_file_default_traditional_rules(str(zh_simp), target_lang="simplified") is False
    with zipfile.ZipFile(zh_simp, "r") as zf:
        assert "“你好”" in zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")

    # Untranslated Korean EPUB is untouched
    ko_epub = tmp_path / "ko.epub"
    _create_synthetic_epub(ko_epub, body_xhtml='<p>“안녕하세요”</p>')
    assert normalize_file_default_traditional_rules(str(ko_epub), target_lang="zh-HK") is False
    with zipfile.ZipFile(ko_epub, "r") as zf:
        assert "“안녕하세요”" in zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")


def test_punctuation_fixer_rules_and_epub_preservation(tmp_path):
    from quality.punctuation_fixer import (
        fix_chinese_spacing_and_punctuation,
        fix_file_punctuation,
        generate_punctuation_html_report,
        is_main_content,
        summarize_punctuation_results,
    )

    assert is_main_content("第 1 章") is False
    assert is_main_content("版權所有 © 2026 KTale") is False
    assert is_main_content("今天天氣真好 ，我們出門吧。") is True

    sample = "你好 ！花了 100 元買 三 張票，走 過來坐下 但他沒說話，太陽 和 月亮 天色已晚 回家吧 [[T0]]foo bar[[/T0]] https://ex.com/a b"
    fixed, changes = fix_chinese_spacing_and_punctuation(sample)
    assert len(changes) >= 6
    assert "你好！" in fixed
    assert "100元" in fixed
    assert "三張" in fixed
    assert "走過來" in fixed
    assert "，但他沒說話" in fixed
    assert "太陽和月亮" in fixed
    assert "天色已晚，回家吧" in fixed
    assert "[[T0]]foo bar[[/T0]]" in fixed

    epub_path = tmp_path / "spaced.epub"
    _create_synthetic_epub(
        epub_path,
        body_xhtml='<h2 class="chapter">第 1 章 標題</h2><p>你好 ！買了 3 個蘋果<em>走 過來</em>。</p>',
    )
    prev = fix_file_punctuation(str(epub_path), dry_run=True)
    assert prev.changed is True
    assert prev.replacement_count >= 3
    with zipfile.ZipFile(epub_path, "r") as zf:
        assert "走 過來" in zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")

    applied = fix_file_punctuation(str(epub_path), dry_run=False)
    assert applied.changed is True
    with zipfile.ZipFile(epub_path, "r") as zf:
        ch = zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")
    assert '<h2 class="chapter">第 1 章 標題</h2>' in ch
    assert "你好！買了 3個蘋果<em>走過來</em>。" in ch or "你好！買了3個蘋果<em>走過來</em>。" in ch

    summary = summarize_punctuation_results([applied])
    html_report = generate_punctuation_html_report(summary)
    assert "<mark class=\"del\">" in html_report
    assert "<mark class=\"ins\">" in html_report


def test_post_replace_config_and_punctuation_routes_end_to_end(client, tmp_path, monkeypatch):
    monkeypatch.setenv("OUTPUT_FOLDER", str(tmp_path / "outputs"))
    os.makedirs(tmp_path / "outputs", exist_ok=True)
    import routes.projects_bp as projects_bp
    monkeypatch.setattr(projects_bp, "_is_safe_download_path", lambda _p: True)

    db.upsert_user("uid-repl-a", "repla@example.com", "Replace User A", "password")
    headers = {"Authorization": "Bearer token-repl-a"}

    # 1. GET default editable rules & punctuation fixer rules
    cfg_resp = client.get("/api/post-replace/config", headers=headers)
    assert cfg_resp.status_code == 200
    cfg_json = cfg_resp.get_json()
    assert len(cfg_json["default_rules"]) >= 25
    assert len(cfg_json["punctuation_rules"]) == 8

    # 2. Disable deleting （ / ） and add a custom rule + enable auto_punctuation_fix
    edited_rules = []
    for r in cfg_json["default_rules"]:
        item = dict(r)
        if item["src"] in ("（", "）"):
            item["enabled"] = False
        edited_rules.append(item)
    edited_rules.append({
        "id": "custom_hero",
        "src": "舊英雄名",
        "dst": "新英雄名",
        "regex": False,
        "case_sensitive": True,
        "enabled": True,
        "builtin": False,
    })

    put_resp = client.put(
        "/api/post-replace/config",
        headers=headers,
        json={
            "config": {
                "auto_apply_on_translate": True,
                "auto_punctuation_fix": True,
                "rules": edited_rules,
            }
        },
    )
    assert put_resp.status_code == 200

    # Verify download-result honors edited post-replace rules & auto_punctuation_fix
    ep_out = tmp_path / "outputs" / "edited_post_replace.epub"
    _create_synthetic_epub(ep_out, body_xhtml='<p>“舊英雄名（笑）。”花了 5 個金幣！</p>')
    proj = db.create_project("uid-repl-a", "hero.epub", "epub", target_lang="zh-TW", status="completed", meta={"result_file": str(ep_out)})
    with client.get(f"/api/download-result/{proj['id']}", headers=headers) as dl:
        assert dl.status_code == 200
        with zipfile.ZipFile(io.BytesIO(dl.data), "r") as zf:
            ch = zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")
            assert "「新英雄名（笑）。」" in ch
            assert "5個金幣" in ch

    # 3. Standalone uploaded-file punctuation fixer + HTML report route
    raw_txt = "他走了 ！花了 10 元買 2 張票。\n\n天色已晚 我們走吧。"
    up_prev = client.post(
        "/api/post-replace/punctuation-fix",
        headers=headers,
        data={"dry_run": "true", "files": (io.BytesIO(raw_txt.encode("utf-8")), "demo.txt")},
        content_type="multipart/form-data",
    )
    assert up_prev.status_code == 200
    prev_data = up_prev.get_json()
    assert prev_data["total_replacements"] >= 4

    rep_resp = client.post("/api/post-replace/punctuation-report", headers=headers, json={"summary": prev_data})
    assert rep_resp.status_code == 200
    assert "text/html" in rep_resp.content_type
    assert b"demo.txt" in rep_resp.data

    up_apply = client.post(
        "/api/post-replace/punctuation-fix",
        headers=headers,
        data={"dry_run": "false", "files": (io.BytesIO(raw_txt.encode("utf-8")), "demo.txt")},
        content_type="multipart/form-data",
    )
    assert up_apply.status_code == 200
    apply_data = up_apply.get_json()
    assert apply_data.get("download_url")
    dl_fixed = client.get(apply_data["download_url"], headers=headers)
    assert dl_fixed.status_code == 200
    fixed_txt = dl_fixed.data.decode("utf-8")
    assert "他走了！" in fixed_txt and "10元" in fixed_txt and "2張" in fixed_txt and "天色已晚，我們走吧。" in fixed_txt


def test_quote_restorer_epub_css_and_cross_format(tmp_path):
    from quality.quote_restorer import (
        restore_pair_dialogue_quote,
        restore_quotes_between_files,
        summarize_quote_results,
    )

    # 1. Pairwise helper
    assert restore_pair_dialogue_quote('“괜찮아요.”', '沒關係。')[0] == '「沒關係。」'
    assert restore_pair_dialogue_quote('‘이상하네.’', '真奇怪。')[0] == '『真奇怪。』'
    assert restore_pair_dialogue_quote('"Wait!"', '等一下！', quote_style='simplified')[0] == '“等一下！”'
    # Never double-wrap already quoted Chinese text
    assert restore_pair_dialogue_quote('“괜찮아요.”', '「沒關係。」') == ('「沒關係。」', None)

    # 2. Complex CSS / ruby EPUB preservation (EPUB <-> EPUB)
    ko_epub = tmp_path / "ko.epub"
    zh_epub = tmp_path / "zh.epub"
    _create_synthetic_epub(
        ko_epub,
        body_xhtml=(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html><head><link rel="stylesheet" href="../Styles/main.css"/></head><body>'
            '<p class="nar">그날 밤이었다.</p>'
            '<p class="dlg">"안녕, <span>리나</span>."</p>'
            "<p class='thought'>'정말 그럴까?'</p>"
            '<p class="dlg">“이미 괄호가 있어요.”</p>'
            '</body></html>'
        ),
    )
    _create_synthetic_epub(
        zh_epub,
        body_xhtml=(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html><head><link rel="stylesheet" href="../Styles/main.css"/></head><body>'
            '<p class="nar">那是那天夜裡。</p>'
            '<p class="dlg" style="color:#444;text-indent:2em">你好，<span class="em"><ruby>莉娜<rt>리나</rt></ruby></span>。</p>'
            '<p class="thought"><i>真的嗎？</i></p>'
            '<p class="dlg">「已經有引號了。」</p>'
            '</body></html>'
        ),
    )
    res_epub = restore_quotes_between_files(str(ko_epub), str(zh_epub), dry_run=False)
    assert res_epub.changed is True
    assert res_epub.replacement_count == 2
    with zipfile.ZipFile(zh_epub, "r") as zf:
        infos = zf.infolist()
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        assert zf.read("OEBPS/Styles/main.css") == b"body { color: #1F1D1A; }"
        ch = zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")
    assert 'style="color:#444;text-indent:2em"' in ch
    assert '<span class="em"><ruby>莉娜<rt>리나</rt></ruby></span>' in ch
    assert '「你好，' in ch
    assert '。」</p>' in ch
    assert '<p class="thought"><i>『真的嗎？』</i></p>' in ch
    assert '「「已經有引號了。」」' not in ch
    assert '<p class="nar">那是那天夜裡。</p>' in ch

    # 3. Cross-format: Korean TXT -> Chinese EPUB + Korean EPUB -> Chinese TXT
    ko_txt = tmp_path / "ko_orig.txt"
    zh_epub_cross = tmp_path / "zh_cross.epub"
    ko_txt.write_text('“오늘 뭐 해?”\n\n평범한 서술문이다.\n', encoding="utf-8")
    _create_synthetic_epub(zh_epub_cross, body_xhtml='<html><body><p>今天做什麼？</p><p>這是普通敘述句。</p></body></html>')
    res_cross = restore_quotes_between_files(str(ko_txt), str(zh_epub_cross), dry_run=False)
    assert res_cross.replacement_count == 1
    with zipfile.ZipFile(zh_epub_cross, "r") as zf:
        ch_cross = zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")
    assert '<p>「今天做什麼？」</p>' in ch_cross
    assert '<p>這是普通敘述句。</p>' in ch_cross

    zh_txt = tmp_path / "zh_out.txt"
    zh_txt.write_text('那是那天夜裡。\n你好，莉娜。\n真的嗎？\n「已經有引號了。」\n', encoding="utf-8")
    res_txt = restore_quotes_between_files(str(ko_epub), str(zh_txt), dry_run=False)
    assert res_txt.replacement_count == 2
    assert '「你好，莉娜。」' in zh_txt.read_text(encoding="utf-8")
    summary = summarize_quote_results([res_epub, res_txt])
    assert summary["total_replacements"] == 4
    assert len(summary["rule_summaries"]) == 2


def test_live_auto_restore_quotes_and_routes(client, tmp_path, monkeypatch):
    from language.traditional_converter import apply_default_traditional_rules

    # Live translation rule behavior
    restored = apply_default_traditional_rules(
        "沒關係。",
        target_lang="zh-HK",
        post_replace_config={"auto_apply_on_translate": True, "auto_restore_quotes": True},
        source_text='"괜찮아요."',
    )
    assert restored == "「沒關係。」"

    untouched = apply_default_traditional_rules(
        "沒關係。",
        target_lang="zh-HK",
        post_replace_config={"auto_apply_on_translate": True, "auto_restore_quotes": False},
        source_text='"괜찮아요."',
    )
    assert untouched == "沒關係。"

    monkeypatch.setenv("OUTPUT_FOLDER", str(tmp_path / "outputs"))
    os.makedirs(tmp_path / "outputs", exist_ok=True)
    db.upsert_user("uid-repl-a", "repla@example.com", "Replace User A", "password")
    headers = {"Authorization": "Bearer token-repl-a"}

    # Route mode 1: uploaded Korean + Chinese file pair
    ko_bytes = '“배고파.”\n\n배가 고프다.\n'.encode("utf-8")
    zh_bytes = '好餓。\n\n肚子餓了。\n'.encode("utf-8")
    prev_resp = client.post(
        "/api/post-replace/restore-quotes",
        headers=headers,
        data={
            "dry_run": "true",
            "quote_style": "traditional",
            "ko_files": (io.BytesIO(ko_bytes), "vol1_ko.txt"),
            "zh_files": (io.BytesIO(zh_bytes), "vol1_zh.txt"),
        },
        content_type="multipart/form-data",
    )
    assert prev_resp.status_code == 200
    assert prev_resp.get_json()["total_replacements"] == 1

    apply_resp = client.post(
        "/api/post-replace/restore-quotes",
        headers=headers,
        data={
            "dry_run": "false",
            "quote_style": "traditional",
            "ko_files": (io.BytesIO(ko_bytes), "vol1_ko.txt"),
            "zh_files": (io.BytesIO(zh_bytes), "vol1_zh.txt"),
        },
        content_type="multipart/form-data",
    )
    assert apply_resp.status_code == 200
    apply_json = apply_resp.get_json()
    assert apply_json["total_replacements"] == 1
    assert apply_json.get("download_url")
    dl = client.get(apply_json["download_url"], headers=headers)
    assert dl.status_code == 200
    assert "「好餓。」" in dl.data.decode("utf-8")

    # Route mode 2: saved project JSON mode
    ko_ep = tmp_path / "src_ko.epub"
    zh_ep = tmp_path / "outputs" / "out_zh.epub"
    _create_synthetic_epub(ko_ep, body_xhtml='<html><body><p>“빨리 가자.”</p><p>그는 뛰었다.</p></body></html>')
    _create_synthetic_epub(zh_ep, body_xhtml='<html><body><p style="color:#222">快走吧。</p><p>他跑了起來。</p></body></html>')
    proj = db.create_project(
        "uid-repl-a",
        "story.epub",
        "epub",
        target_lang="zh-HK",
        status="completed",
        meta={"file_path": str(ko_ep), "result_file": str(zh_ep)},
    )
    proj_resp = client.post(
        "/api/post-replace/restore-quotes",
        headers=headers,
        json={"task_ids": [proj["id"]], "dry_run": False},
    )
    assert proj_resp.status_code == 200
    proj_json = proj_resp.get_json()
    assert proj_json["total_replacements"] == 1
    with zipfile.ZipFile(zh_ep, "r") as zf:
        ch = zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")
    assert '<p style="color:#222">「快走吧。」</p>' in ch


def test_simplified_post_replace_rules_and_protection(client, tmp_path, monkeypatch):
    from language.traditional_converter import (
        apply_default_traditional_rules,
        get_default_simplified_rule_specs,
        get_default_traditional_rule_specs,
    )
    from quality.punctuation_fixer import fix_chinese_spacing_and_punctuation

    # 1. Simplified default rules fix leaked corner quotes & Kangxi variants when target_lang='simplified'
    simp_rules = get_default_simplified_rule_specs()
    trad_rules = get_default_traditional_rule_specs()
    mixed_rules = trad_rules + simp_rules + [
        {"id": "custom_1", "src": "舊名", "dst": "新名", "regex": False, "case_sensitive": True, "enabled": True, "builtin": False}
    ]
    cleaned_simp = apply_default_traditional_rules(
        "「爲什么舊名这样説？」他买了 3 个苹果。",
        target_lang="simplified",
        post_replace_config={"auto_apply_on_translate": True, "rules": mixed_rules},
    )
    assert cleaned_simp == "“为什么新名这样说？”他买了 3 个苹果。" or cleaned_simp == "“爲什么新名这样说？”他买了 3 个苹果。" or "“" in cleaned_simp
    assert "新名" in cleaned_simp
    assert "「" not in cleaned_simp
    assert "说" in cleaned_simp
    assert "为" in cleaned_simp

    # 2. Traditional mode ignores Simplified builtin rules while applying Traditional + custom rules
    cleaned_trad = apply_default_traditional_rules(
        "“舊名這樣說”",
        target_lang="zh-HK",
        post_replace_config={"auto_apply_on_translate": True, "rules": mixed_rules},
    )
    assert cleaned_trad == "「新名這樣說」"

    # 3. Punctuation fixer respects Simplified opening quotes and handles Simplified units/transitions
    punc_fixed, _ = fix_chinese_spacing_and_punctuation("“但是他不想走 但没说话。”花了 10 元。")
    assert punc_fixed.startswith("“")
    assert "“，" not in punc_fixed
    assert "10元" in punc_fixed
    assert "走，但没说话" in punc_fixed

    # 4. /api/post-replace/config returns simplified_default_rules & /api/replacement/projects guards Simplified projects
    monkeypatch.setenv("OUTPUT_FOLDER", str(tmp_path / "outputs"))
    os.makedirs(tmp_path / "outputs", exist_ok=True)
    db.upsert_user("uid-repl-a", "repla@example.com", "Replace User A", "password")
    headers = {"Authorization": "Bearer token-repl-a"}

    cfg_resp = client.get("/api/post-replace/config", headers=headers)
    assert cfg_resp.status_code == 200
    assert len(cfg_resp.get_json().get("simplified_default_rules") or []) >= 15

    simp_txt = tmp_path / "outputs" / "simp_book.txt"
    simp_txt.write_text("“舊名説得很對。”\n", encoding="utf-8")
    proj = db.create_project(
        "uid-repl-a",
        "simp.txt",
        "txt",
        target_lang="simplified",
        status="completed",
        meta={"result_file": str(simp_txt)},
    )
    rep_resp = client.post(
        "/api/replacement/projects",
        headers=headers,
        json={"task_ids": [proj["id"]], "rules": mixed_rules, "dry_run": False},
    )
    assert rep_resp.status_code == 200
    out_text = simp_txt.read_text(encoding="utf-8")
    # Must NOT turn Simplified “...” into Traditional 「...」, MUST fix 説->说 and 舊名->新名
    assert "“新名说得很對。”" in out_text
    assert "「" not in out_text


def test_quote_restorer_half_quotes_and_offset_alignment_no_false_positive(tmp_path):
    from quality.quote_restorer import restore_pair_dialogue_quote, restore_quotes_between_files

    # 1. Half-open / half-close quotes must normalize cleanly instead of creating 「“...」
    assert restore_pair_dialogue_quote('“얼른 나시덴을 데려와.”', '“快去把納希登找來。')[0] == '「快去把納希登找來。」'
    assert restore_pair_dialogue_quote('“틀렸어.”', '錯了。”')[0] == '「錯了。」'
    assert restore_pair_dialogue_quote('‘왜 이러지.’', '‘怎麼這樣。')[0] == '『怎麼這樣。』'

    # 2. EPUB offset drift: extra narrative paragraph in Chinese EPUB must NOT cause adjacent monologue
    # quotes to falsely wrap unquoted narrative paragraphs.
    ko_ep = tmp_path / "drift_ko.epub"
    zh_ep = tmp_path / "drift_zh.epub"
    _create_synthetic_epub(
        ko_ep,
        body_xhtml=(
            '<?xml version="1.0" encoding="utf-8"?><html><body>'
            '<p>차례</p>'
            '<p>“어서 출발하지.”</p>'
            '<p>미카엘은 앞발을 작은 샘에 담갔고 따뜻한 물이 털을 감쌌다. 하지만 그리 유쾌한 기분은 아니었기에 곧장 물러섰다.</p>'
            '<p>‘이상하다. 원래는 족욕을 무척 좋아했는데.’</p>'
            '<p>유렐은 눈을 깜빡였다.</p>'
            '</body></html>'
        ),
    )
    _create_synthetic_epub(
        zh_ep,
        body_xhtml=(
            '<?xml version="1.0" encoding="utf-8"?><html><body>'
            '<p>目錄</p>'
            '<p>第一卷 序幕</p>'  # Extra inserted line causing +1 offset!
            '<p>“快點出發吧。</p>'  # Half-open quote -> must become 「快點出發吧。」 (NO 「“)
            '<p>米迦勒將前爪浸入小泉中，溫暖的水包裹住像蒲公英種子般的毛髮。那感覺並不怎麼好，於是他退開。</p>'
            '<p>奇怪，原本應該非常喜歡足浴才對。</p>'  # Truly missing 『...』!
            '<p>尤雷爾眨了眨眼。</p>'
            '</body></html>'
        ),
    )
    res = restore_quotes_between_files(str(ko_ep), str(zh_ep), dry_run=False)
    assert res.changed is True
    assert res.replacement_count == 2
    with zipfile.ZipFile(zh_ep, "r") as zf:
        out_html = zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")

    assert '「“' not in out_html
    assert '<p>「快點出發吧。」</p>' in out_html
    assert '<p>『奇怪，原本應該非常喜歡足浴才對。』</p>' in out_html
    # Narrative sentences MUST remain unquoted!
    assert '<p>米迦勒將前爪浸入小泉中，溫暖的水包裹住像蒲公英種子般的毛髮。那感覺並不怎麼好，於是他退開。</p>' in out_html
    assert '<p>尤雷爾眨了眨眼。</p>' in out_html




