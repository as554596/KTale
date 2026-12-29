"""Tests for Quality Checker API JSON guarantees and error handlers."""

from __future__ import annotations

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


FAKE_USERS = {
    "token-qc-a": {
        "uid": "uid-qc-a",
        "email": "qca@example.com",
        "name": "QC User A",
        "firebase": {"sign_in_provider": "password"},
    },
    "token-qc-b": {
        "uid": "uid-qc-b",
        "email": "qcb@example.com",
        "name": "QC User B",
        "firebase": {"sign_in_provider": "google.com"},
    },
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    test_db = str(tmp_path / "test_qc.db")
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


def test_unknown_api_routes_and_method_errors_return_json_never_html(client):
    for method, path in (
        ("GET", "/api/does-not-exist"),
        ("GET", "/api/quality-report/"),
        ("POST", "/api/unknown/nested/route"),
    ):
        resp = client.open(path, method=method)
        assert resp.status_code == 404
        assert resp.is_json
        assert "application/json" in resp.content_type
        assert b"<!doctype" not in resp.data.lower()
        body = resp.get_json()
        assert body["status"] == 404
        assert body["error"]

    wrong_method = client.get("/api/retry-paragraph")
    assert wrong_method.status_code == 405
    assert wrong_method.is_json
    assert "application/json" in wrong_method.content_type
    assert wrong_method.get_json()["status"] == 405


def test_api_internal_error_returns_json_500(client, monkeypatch):
    monkeypatch.setitem(app_new.app.config, "TESTING", False)
    monkeypatch.setitem(app_new.app.config, "PROPAGATE_EXCEPTIONS", False)
    monkeypatch.setattr(
        db,
        "check_project_ownership",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    resp = client.get(
        "/api/quality-report/any_id",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert resp.status_code == 500
    assert resp.is_json
    assert "application/json" in resp.content_type
    assert b"<!doctype" not in resp.data.lower()
    body = resp.get_json()
    assert body["status"] == 500
    assert body["error"]
    assert "RuntimeError: boom" in body["detail"]


def test_quality_report_valid_json_and_error_responses(client, tmp_path):
    # Unknown task returns JSON 404
    missing = client.get("/api/quality-report/nonexistent_task")
    assert missing.status_code == 404
    assert missing.is_json
    assert missing.get_json()["error"]

    # Upsert user A and create completed project with SQLite chunks + quality issue
    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    db.upsert_user("uid-qc-b", "qcb@example.com", "QC User B", "google.com")
    src_path = str(tmp_path / "missing_file.epub")
    db.create_project(
        project_id="qc_proj_1",
        user_uid="uid-qc-a",
        filename="sample.epub",
        file_type="epub",
        source_lang="ko",
        target_lang="zh",
        status="completed",
        meta={"file_path": src_path, "stats": {"retried": 1}},
    )
    c0 = db.upsert_chunk(
        project_id="qc_proj_1",
        chapter_idx=0,
        chunk_idx=0,
        source_text="원문 첫 번째",
        translated_text="譯文第一段",
        status="completed",
        user_uid="uid-qc-a",
    )
    c1 = db.upsert_chunk(
        project_id="qc_proj_1",
        chapter_idx=0,
        chunk_idx=1,
        source_text="원문 두 번째",
        translated_text="譯文第二段",
        status="completed",
        user_uid="uid-qc-a",
    )

    # Guest trying to read User A's report gets JSON 401
    guest_res = client.get("/api/quality-report/qc_proj_1")
    assert guest_res.status_code == 401
    assert guest_res.is_json

    # User B gets JSON 403
    user_b_res = client.get(
        "/api/quality-report/qc_proj_1",
        headers={"Authorization": "Bearer token-qc-b"},
    )
    assert user_b_res.status_code == 403
    assert user_b_res.is_json

    # User A gets valid JSON report constructed from SQLite chunks
    user_a_res = client.get(
        "/api/quality-report/qc_proj_1",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert user_a_res.status_code == 200
    assert user_a_res.is_json
    payload = user_a_res.get_json()
    assert payload["status"] == "success"
    report = payload["report"]
    assert report["summary"]["total"] == 2
    assert len(report["all_paragraphs"]) == 2
    assert c0["chunk_idx"] == 0
    assert c1["chunk_idx"] == 1

    # Guest retry without API key returns JSON 400
    retry_missing_key = client.post(
        "/api/retry-paragraph",
        json={"original": "테스트"},
    )
    assert retry_missing_key.status_code == 400
    assert retry_missing_key.is_json
    assert retry_missing_key.get_json()["error"]


def test_epub_binary_file_does_not_crash_quality_report_with_500(client, tmp_path):
    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    epub_file = tmp_path / "binary_book.epub"
    # Include invalid UTF-8 bytes (0x8d) mimicking a ZIP/EPUB archive on disk
    epub_file.write_bytes(b"PK\x03\x04\x14\x00\x00\x00\x08\x00\x00\x00\x8d\x9e\xff")

    db.create_project(
        project_id="qc_epub_proj",
        user_uid="uid-qc-a",
        filename="binary_book.epub",
        file_type="epub",
        source_lang="ko",
        target_lang="zh",
        status="completed",
        meta={"file_path": str(epub_file)},
    )

    resp = client.get(
        "/api/quality-report/qc_epub_proj",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert resp.status_code == 404
    assert resp.is_json
    assert "EPUB" in resp.get_json()["error"]


def _write_test_epub(epub_path: Path, body_paragraphs: list[str], css_text: str = "body { color: #1F1D1A; }"):
    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
        '</container>'
    )
    content_opf = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<manifest>'
        '<item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="css" href="style.css" media-type="text/css"/>'
        '</manifest>'
        '<spine><itemref idref="ch1"/></spine>'
        '</package>'
    )
    p_html = "".join(f"<p>{text}</p>" for text in body_paragraphs)
    ch1_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml">'
        '<head><link rel="stylesheet" href="style.css"/></head>'
        f'<body>{p_html}</body></html>'
    )
    with zipfile.ZipFile(epub_path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", content_opf, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/style.css", css_text, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/ch1.xhtml", ch1_xhtml, compress_type=zipfile.ZIP_DEFLATED)


def test_epub_quality_report_generation_read_and_writeback(client, tmp_path):
    from smart_translator import generate_epub_quality_report

    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    src_epub = tmp_path / "novel.epub"
    out_epub = tmp_path / "novel_translated.epub"

    _write_test_epub(src_epub, ["첫 번째 문장입니다.", "강태풍은 조용히 문을 열었다."])
    _write_test_epub(out_epub, ["這是第一句。", "강태풍은 靜靜地打開了門。"])

    report = generate_epub_quality_report(
        source_epub_path=str(src_epub),
        output_epub_path=str(out_epub),
        glossary=[{"src": "강태풍", "dst": "姜泰風"}],
        stats={"translated": 2, "retried": 0},
    )
    assert report["file_type"] == "epub"
    assert report["summary"]["total"] == 2
    assert report["summary"]["low_quality_count"] == 1
    assert report["all_paragraphs"][1]["chapter_href"] == "OEBPS/ch1.xhtml"
    assert report["all_paragraphs"][1]["node_index"] == 1
    assert "untranslated" in report["all_paragraphs"][1]["issue_types"]
    assert any("原文未翻譯" in iss for iss in report["all_paragraphs"][1]["issues"])

    report_json_path = tmp_path / "novel_translated_quality_report.json"
    assert report_json_path.exists()

    db.create_project(
        project_id="qc_epub_full",
        user_uid="uid-qc-a",
        filename="novel.epub",
        file_type="epub",
        source_lang="ko",
        target_lang="zh",
        status="completed",
        meta={"file_path": str(src_epub), "result_file": str(out_epub)},
    )

    get_res = client.get(
        "/api/quality-report/qc_epub_full",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert get_res.status_code == 200
    assert get_res.is_json
    body = get_res.get_json()
    assert body["status"] == "success"
    assert body["file_type"] == "epub"
    assert len(body["report"]["all_paragraphs"]) == 2
    assert body["report"]["all_paragraphs"][1]["chapter_href"] == "OEBPS/ch1.xhtml"

    # Write edited translation back into both JSON report and EPUB archive
    upd_res = client.post(
        "/api/update-translation",
        headers={"Authorization": "Bearer token-qc-a"},
        json={
            "task_id": "qc_epub_full",
            "paragraphs": [{"index": 1, "text": "姜泰風靜靜地打開了門。"}],
        },
    )
    assert upd_res.status_code == 200
    assert upd_res.get_json()["status"] == "success"

    updated_report = json.loads(report_json_path.read_text(encoding="utf-8"))
    assert updated_report["all_paragraphs"][1]["text"] == "姜泰風靜靜地打開了門。"
    assert updated_report["all_paragraphs"][1]["translated_text"] == "姜泰風靜靜地打開了門。"
    assert updated_report["summary"]["low_quality_count"] == 0

    with zipfile.ZipFile(out_epub, "r") as zf:
        assert zf.namelist()[0] == "mimetype"
        assert zf.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
        assert zf.read("OEBPS/style.css").decode("utf-8") == "body { color: #1F1D1A; }"
        xhtml_text = zf.read("OEBPS/ch1.xhtml").decode("utf-8")
        assert "這是第一句。" in xhtml_text
        assert "姜泰風靜靜地打開了門。" in xhtml_text
        assert "강태풍은" not in xhtml_text


def test_lazy_epub_quality_report_generation_on_get(client, tmp_path):
    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    src_epub = tmp_path / "legacy_book.epub"
    out_epub = tmp_path / "legacy_book_translated.epub"

    _write_test_epub(src_epub, ["강태풍은 웃었다.", "두 번째 문단입니다."])
    _write_test_epub(out_epub, ["강태풍은 笑了。", "這是第二段。"])

    db.create_project(
        project_id="qc_epub_lazy",
        user_uid="uid-qc-a",
        filename="legacy_book.epub",
        file_type="epub",
        source_lang="ko",
        target_lang="zh",
        status="completed",
        meta={"file_path": str(src_epub), "result_file": str(out_epub)},
    )
    db.save_glossary(
        "uid-qc-a",
        "qc_epub_lazy",
        [{"src": "강태풍", "dst": "姜泰風", "info": "人名"}],
        replace=True,
    )

    expected_report_path = tmp_path / "legacy_book_translated_quality_report.json"
    assert not expected_report_path.exists()

    res = client.get(
        "/api/quality-report/qc_epub_lazy",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert res.status_code == 200
    assert res.is_json
    payload = res.get_json()
    assert payload["status"] == "success"
    assert payload["file_type"] == "epub"
    report = payload["report"]
    assert report["summary"]["total"] == 2
    assert report["summary"]["low_quality_count"] == 1
    assert any("術語不一致" in iss or "原文未翻譯" in iss for iss in report["all_paragraphs"][0]["issues"])
    assert expected_report_path.exists()


def test_calibrated_confidence_anomalies_and_glossary_longest_match():
    from smart_translator import evaluate_translation_quality

    # 1. Normal KO -> ZH (~55% length ratio) scores >= 90% with zero issues
    ok = evaluate_translation_quality(
        "강태풍은 오늘 서울 시내의 오래된 서점에서 책을 한 권 샀다.",
        "姜泰風今天在首爾市區的老書店裡買了一本書。",
        glossary=[{"src": "강태풍", "dst": "姜泰風"}],
    )
    assert ok["confidence"] >= 0.90
    assert ok["issue_types"] == []
    assert ok["issues"] == []

    # 2. Untranslated identical Korean text -> 0% ('untranslated')
    untrans = evaluate_translation_quality("강태풍은 웃었다.", "강태풍은 웃었다.")
    assert untrans["confidence"] == 0.0
    assert "untranslated" in untrans["issue_types"]

    # 3. Partial Hangul residue (20-79%) -> 10% ('untranslated')
    partial_hangul = evaluate_translation_quality(
        "강태풍은 서류를 검토했다.",
        "姜泰風 검토했다 這些文件。",
    )
    assert partial_hangul["confidence"] == 0.10
    assert "untranslated" in partial_hangul["issue_types"]

    # 4. Empty output -> 0% ('empty')
    empty = evaluate_translation_quality("테스트 문장입니다.", "   ")
    assert empty["confidence"] == 0.0
    assert "empty" in empty["issue_types"]

    # 5. Severe truncation (< 0.32 for >= 20 source chars) -> -50 ('truncated')
    trunc = evaluate_translation_quality(
        "그는 오랫동안 어두운 복도를 걸으며 지난날의 기억들을 하나씩 떠올렸다.",
        "他走著。",
    )
    assert trunc["confidence"] == 0.50
    assert "truncated" in trunc["issue_types"]

    # 6. Model output anomaly (<think> leak) -> <= 40% ('anomaly')
    anom = evaluate_translation_quality(
        "강태풍은 조용히 대답했다.",
        "<think>思索中</think>姜泰風靜靜地回答。",
    )
    assert anom["confidence"] <= 0.40
    assert "anomaly" in anom["issue_types"]

    # 7. Placeholder guard -> -35 ('placeholder')
    ph = evaluate_translation_quality("[[T0]]강태풍[[T1]]", "姜泰風")
    assert ph["confidence"] == 0.65
    assert "placeholder" in ph["issue_types"]

    # 8. Glossary-only mismatch deducts -15 (scores 0.85, NOT 0.55) and longest-match-first avoids false short-form mismatch
    gloss = evaluate_translation_quality(
        "이해든은 WS 본부에서 일한다.",
        "李凱文在WS總部工作。",
        glossary=[
            {"src": "이해든", "dst": "李海燈"},
            {"src": "해든", "dst": "海燈"},
            {"src": "WS 본부", "dst": "WS總部"},
        ],
    )
    assert gloss["confidence"] == 0.85
    assert gloss["issue_types"] == ["glossary"]
    assert len(gloss["issues"]) == 1
    assert "이해든" in gloss["issues"][0]


def test_stale_v1_epub_report_auto_upgrades_to_v2(client, tmp_path):
    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    src_epub = tmp_path / "v1_book.epub"
    out_epub = tmp_path / "v1_book_translated.epub"
    _write_test_epub(src_epub, ["강태풍은 조용히 걸었다."])
    _write_test_epub(out_epub, ["姜泰風靜靜地走著。"])

    stale_report = tmp_path / "v1_book_translated_quality_report.json"
    stale_report.write_text(
        json.dumps({
            "file_type": "epub",
            "summary": {"total": 1, "low_quality_count": 1},
            "all_paragraphs": [{"index": 0, "original": "강태풍은 조용히 걸었다.", "text": "姜泰風靜靜地走著。", "confidence": 0.55}],
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    db.create_project(
        project_id="qc_v1_upgrade",
        user_uid="uid-qc-a",
        filename="v1_book.epub",
        file_type="epub",
        source_lang="ko",
        target_lang="zh",
        status="completed",
        meta={"file_path": str(src_epub), "result_file": str(out_epub)},
    )

    res = client.get(
        "/api/quality-report/qc_v1_upgrade",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert res.status_code == 200
    body = res.get_json()
    report = body["report"]
    assert report["report_version"] == 4
    assert report["all_paragraphs"][0]["confidence"] >= 0.90
    assert report["summary"]["problem_count"] == 0

    persisted = json.loads(stale_report.read_text(encoding="utf-8"))
    assert persisted["report_version"] == 4


def test_stale_v2_epub_report_auto_upgrades_to_v3(client, tmp_path):
    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    src_epub = tmp_path / "v2_book.epub"
    out_epub = tmp_path / "v2_book_translated.epub"
    _write_test_epub(src_epub, ["우상희는 복도에 서서 조용히 웃었다."])
    _write_test_epub(out_epub, ["禹相희站在走廊裡靜靜地笑了。"])

    stale_v2 = tmp_path / "v2_book_translated_quality_report.json"
    stale_v2.write_text(
        json.dumps({
            "report_version": 2,
            "file_type": "epub",
            "summary": {"total": 1, "problem_count": 0, "low_quality_count": 0},
            "all_paragraphs": [{"index": 0, "original": "우상희는 복도에 서서 조용히 웃었다.", "text": "禹相희站在走廊裡靜靜地笑了。", "confidence": 1.0, "issues": []}],
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    db.create_project(
        project_id="qc_v2_upgrade",
        user_uid="uid-qc-a",
        filename="v2_book.epub",
        file_type="epub",
        source_lang="ko",
        target_lang="zh",
        status="completed",
        meta={"file_path": str(src_epub), "result_file": str(out_epub)},
    )

    res = client.get(
        "/api/quality-report/qc_v2_upgrade",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert res.status_code == 200
    report = res.get_json()["report"]
    assert report["report_version"] == 4
    assert report["summary"]["problem_count"] == 1
    assert any("韓文殘留" in iss for iss in report["all_paragraphs"][0]["issues"])

    persisted = json.loads(stale_v2.read_text(encoding="utf-8"))
    assert persisted["report_version"] == 4


def test_quality_report_query_modes_and_pagination(client, tmp_path):
    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    txt_src = tmp_path / "paged.txt"
    txt_out = tmp_path / "paged_translated.txt"
    txt_src.write_text("source", encoding="utf-8")
    txt_out.write_text("translated", encoding="utf-8")

    items = [
        {"index": 0, "original": "문장 0", "source_text": "문장 0", "text": "句子零", "translated_text": "句子零", "confidence": 1.0, "issue_types": [], "issues": []},
        {"index": 1, "original": "문장 1", "source_text": "문장 1", "text": "문장 1", "translated_text": "문장 1", "confidence": 0.0, "issue_types": ["untranslated"], "issues": ["原文未翻譯（與原文相同）"]},
        {"index": 2, "original": "문장 2", "source_text": "문장 2", "text": "句子二", "translated_text": "句子二", "confidence": 0.95, "issue_types": [], "issues": []},
        {"index": 3, "original": "문장 3", "source_text": "문장 3", "text": "句子희", "translated_text": "句子희", "confidence": 0.65, "issue_types": ["untranslated"], "issues": ["韓文殘留（含未譯字元：희）"]},
        {"index": 4, "original": "문장 4", "source_text": "문장 4", "text": "句子四", "translated_text": "句子四", "confidence": 0.98, "issue_types": [], "issues": []},
    ]
    report_path = tmp_path / "paged_translated_quality_report.json"
    report_path.write_text(
        json.dumps({
            "report_version": 3,
            "file_type": "txt",
            "summary": {"total": 5, "problem_count": 2, "low_quality_count": 2},
            "low_quality_paragraphs": [items[1], items[3]],
            "all_paragraphs": items,
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    db.create_project(
        project_id="qc_paged",
        user_uid="uid-qc-a",
        filename="paged.txt",
        file_type="txt",
        status="completed",
        meta={"file_path": str(txt_src), "result_file": str(txt_out)},
    )

    # 1. mode=problems
    prob_res = client.get(
        "/api/quality-report/qc_paged?mode=problems",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert prob_res.status_code == 200
    prob_data = prob_res.get_json()
    assert prob_data["total_items"] == 5
    assert prob_data["has_all_items"] is False
    assert prob_data["report"]["summary"]["total"] == 5
    assert [p["index"] for p in prob_data["report"]["all_paragraphs"]] == [1, 3]

    # 2. mode=all paginated
    page1 = client.get(
        "/api/quality-report/qc_paged?mode=all&offset=0&limit=2",
        headers={"Authorization": "Bearer token-qc-a"},
    ).get_json()
    assert [p["index"] for p in page1["report"]["all_paragraphs"]] == [0, 1]
    assert page1["has_more"] is True
    assert page1["total_items"] == 5

    last_page = client.get(
        "/api/quality-report/qc_paged?mode=all&offset=4&limit=2",
        headers={"Authorization": "Bearer token-qc-a"},
    ).get_json()
    assert [p["index"] for p in last_page["report"]["all_paragraphs"]] == [4]
    assert last_page["has_more"] is False

    # 3. Default (no query params) stays backwards-compatible
    full = client.get(
        "/api/quality-report/qc_paged",
        headers={"Authorization": "Bearer token-qc-a"},
    ).get_json()
    assert len(full["report"]["all_paragraphs"]) == 5


def test_korean_glossary_boundary_and_stray_hangul_detection():
    from smart_translator import evaluate_translation_quality

    glossary = [
        {"src": "대리", "dst": "代理"},
        {"src": "이사", "dst": "理事"},
    ]

    # Compound / overlapping words must NOT trigger false glossary mismatches
    no_false_pos = evaluate_translation_quality(
        "거실 바닥은 대리석이고 대리운전 기사도 왔으며 남이사 사이사이 걸었다.",
        "客廳地板是大理石，代駕司機也來了，別人管不著地在縫隙間走著。",
        glossary=glossary,
    )
    assert no_false_pos["issue_types"] == []
    assert no_false_pos["confidence"] >= 0.90

    # Standalone with Korean particles MUST match and flag if missing in translation
    real_miss = evaluate_translation_quality(
        "이 대리는 우 이사가 온다고 말했다.",
        "李主任說吳先生要來。",
        glossary=glossary,
    )
    assert real_miss["issue_types"] == ["glossary"]
    assert len(real_miss["issues"]) == 2

    # Single stray Hangul char in Chinese output flagged with 韓文殘留 even with empty glossary
    stray = evaluate_translation_quality(
        "우상희는 천천히 고개를 끄덕였다.",
        "禹相희慢慢地點了點頭。",
        glossary=[],
    )
    assert "hangul_leak" in stray["issue_types"]
    assert "untranslated" not in stray["issue_types"]
    assert stray["confidence"] <= 0.65
    assert any("韓文殘留" in iss and "희" in iss for iss in stray["issues"])


def test_batch_missing_index_triggers_split_retry_without_shifting():
    from types import SimpleNamespace
    from smart_translator import SmartTranslator

    calls = []

    class FakeCompletions:
        def create(self, **kwargs):
            user_msg = kwargs["messages"][1]["content"]
            calls.append(user_msg)
            # Detect indices requested in JSONLINE block
            req_items = []
            ord_map = {"첫": 0, "두": 1, "세": 2, "네": 3}
            for line in user_msg.splitlines():
                line = line.strip()
                if line.startswith("{"):
                    try:
                        obj = json.loads(line)
                        if "index" in obj:
                            req_items.append((str(obj["index"]), int(obj["index"])))
                        elif len(obj) == 1:
                            k, txt = next(iter(obj.items()))
                            if str(k).isdigit():
                                g_idx = next((v for tok, v in ord_map.items() if str(txt).startswith(tok)), int(k))
                                req_items.append((str(k), g_idx))
                    except Exception:
                        pass
            req_indices = [g for _, g in req_items]

            # First full batch omits index 1 to simulate line drop/merge
            if req_indices == [0, 1, 2, 3]:
                out = "\n".join([
                    json.dumps({"0": "譯文零"}, ensure_ascii=False, separators=(",", ":")),
                    json.dumps({"2": "譯文二"}, ensure_ascii=False, separators=(",", ":")),
                    json.dumps({"3": "譯文三"}, ensure_ascii=False, separators=(",", ":")),
                ])
            else:
                # Split/single retry returns via [i] marker format for the missing index
                out = "\n".join([
                    f"[{local_k}] 譯文{g_idx}" for local_k, g_idx in req_items
                ])
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=out))],
                usage=SimpleNamespace(total_tokens=10),
            )

    fake_client = SimpleNamespace(
        base_url="https://api.deepseek.com",
        chat=SimpleNamespace(completions=FakeCompletions()),
    )

    translator = SmartTranslator(
        client=fake_client,
        model="deepseek-chat",
        glossary_dict={},
        chunk_size=4,
        context_lines=0,
    )
    paragraphs = [
        {"index": 0, "text": "첫 번째 문장입니다."},
        {"index": 1, "text": "두 번째 문장입니다."},
        {"index": 2, "text": "세 번째 문장입니다."},
        {"index": 3, "text": "네 번째 문장입니다."},
    ]
    results = translator.translate_paragraphs(paragraphs)

    assert [r["index"] for r in results] == [0, 1, 2, 3]
    assert results[0]["text"] == "譯文零"
    assert results[1]["text"] == "譯文1"
    assert results[2]["text"] == "譯文二"
    assert results[3]["text"] == "譯文三"
    assert len(calls) >= 2


def test_hangul_leak_vs_untranslated_separation():
    from smart_translator import evaluate_translation_quality

    leak_name = evaluate_translation_quality(
        "우상희는 서류를 건넸다.",
        "禹相희遞出了文件。",
    )
    assert "hangul_leak" in leak_name["issue_types"]
    assert "untranslated" not in leak_name["issue_types"]

    leak_sfx = evaluate_translation_quality(
        "그녀는 고개를 쓱 돌렸다.",
        "她把頭쓱轉過去。",
    )
    assert "hangul_leak" in leak_sfx["issue_types"]
    assert "untranslated" not in leak_sfx["issue_types"]

    full_untrans = evaluate_translation_quality(
        "그녀는 고개를 돌렸다.",
        "그녀는 고개를 돌렸다.",
    )
    assert "untranslated" in full_untrans["issue_types"]
    assert "hangul_leak" not in full_untrans["issue_types"]


def test_dismiss_persists_excludes_from_problems_and_undoes(client, tmp_path):
    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    txt_src = tmp_path / "dismiss_book.txt"
    txt_out = tmp_path / "dismiss_book_translated.txt"
    txt_src.write_text("source", encoding="utf-8")
    txt_out.write_text("translated", encoding="utf-8")

    items = [
        {"index": 0, "chapter_href": "OEBPS/ch2.xhtml", "original": "문장 0", "source_text": "문장 0", "text": "句子零", "translated_text": "句子零", "confidence": 1.0, "issue_types": [], "issues": []},
        {"index": 1, "chapter_href": "OEBPS/ch1.xhtml", "original": "문장 1", "source_text": "문장 1", "text": "禹相희", "translated_text": "禹相희", "confidence": 0.65, "issue_types": ["hangul_leak"], "issues": ["韓文殘留（含未譯字元：희）"]},
        {"index": 2, "chapter_href": "OEBPS/ch1.xhtml", "original": "문장 2", "source_text": "문장 2", "text": "李凱文", "translated_text": "李凱文", "confidence": 0.85, "issue_types": ["glossary"], "issues": ["術語不一致：이해든 應譯為 李海燈"]},
    ]
    report_path = tmp_path / "dismiss_book_translated_quality_report.json"
    report_path.write_text(
        json.dumps({"report_version": 4, "file_type": "txt", "all_paragraphs": items}, ensure_ascii=False),
        encoding="utf-8",
    )

    db.create_project(
        project_id="qc_dismiss",
        user_uid="uid-qc-a",
        filename="dismiss_book.txt",
        file_type="txt",
        status="completed",
        meta={"file_path": str(txt_src), "result_file": str(txt_out)},
    )

    # Initial mode=problems returns both 1 and 2 plus chapters & per-category summary
    r1 = client.get("/api/quality-report/qc_dismiss?mode=problems", headers={"Authorization": "Bearer token-qc-a"}).get_json()
    assert r1["report"]["summary"]["problem_count"] == 2
    assert r1["report"]["summary"]["missed_count"] == 1
    assert r1["report"]["summary"]["glossary_count"] == 1
    assert r1["chapters"] == ["OEBPS/ch1.xhtml", "OEBPS/ch2.xhtml"]
    assert [p["index"] for p in r1["report"]["all_paragraphs"]] == [1, 2]

    # Dismiss index 2
    d_res = client.post(
        "/api/quality-report/qc_dismiss/dismiss",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"index": 2, "dismissed": True},
    )
    assert d_res.status_code == 200
    d_json = d_res.get_json()
    assert d_json["dismissed"] is True
    assert d_json["summary"]["problem_count"] == 1
    assert d_json["summary"]["glossary_count"] == 0

    # Verify excluded from mode=problems
    r2 = client.get("/api/quality-report/qc_dismiss?mode=problems", headers={"Authorization": "Bearer token-qc-a"}).get_json()
    assert [p["index"] for p in r2["report"]["all_paragraphs"]] == [1]

    # Undo dismiss
    u_res = client.post(
        "/api/quality-report/qc_dismiss/dismiss",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"index": 2, "dismissed": False},
    )
    assert u_res.status_code == 200
    assert u_res.get_json()["summary"]["problem_count"] == 2
    r3 = client.get("/api/quality-report/qc_dismiss?mode=problems", headers={"Authorization": "Bearer token-qc-a"}).get_json()
    assert [p["index"] for p in r3["report"]["all_paragraphs"]] == [1, 2]


def test_context_endpoint_slice_and_boundaries(client, tmp_path):
    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    txt_src = tmp_path / "ctx_book.txt"
    txt_out = tmp_path / "ctx_book_translated.txt"
    txt_src.write_text("source", encoding="utf-8")
    txt_out.write_text("translated", encoding="utf-8")

    items = [
        {"index": i, "chapter_href": "OEBPS/ch1.xhtml", "source_text": f"원문 {i}", "translated_text": f"譯文 {i}", "confidence": 1.0, "issues": [], "issue_types": []}
        for i in range(10)
    ]
    report_path = tmp_path / "ctx_book_translated_quality_report.json"
    report_path.write_text(
        json.dumps({"report_version": 4, "file_type": "txt", "all_paragraphs": items}, ensure_ascii=False),
        encoding="utf-8",
    )

    db.create_project(
        project_id="qc_ctx",
        user_uid="uid-qc-a",
        filename="ctx_book.txt",
        file_type="txt",
        status="completed",
        meta={"file_path": str(txt_src), "result_file": str(txt_out)},
    )

    mid = client.get("/api/quality-report/qc_ctx/context?index=5&radius=2", headers={"Authorization": "Bearer token-qc-a"})
    assert mid.status_code == 200
    assert [it["index"] for it in mid.get_json()["items"]] == [3, 4, 5, 6, 7]

    start = client.get("/api/quality-report/qc_ctx/context?index=0&radius=2", headers={"Authorization": "Bearer token-qc-a"})
    assert start.status_code == 200
    assert [it["index"] for it in start.get_json()["items"]] == [0, 1, 2]

    end = client.get("/api/quality-report/qc_ctx/context?index=9&radius=2", headers={"Authorization": "Bearer token-qc-a"})
    assert end.status_code == 200
    assert [it["index"] for it in end.get_json()["items"]] == [7, 8, 9]


def test_quality_checker_static_assets_and_firebase_bridge(client):
    html_res = client.get("/quality_checker.html")
    assert html_res.status_code == 200
    html_text = html_res.get_data(as_text=True)
    assert 'href="/css/quality_checker.css"' in html_text
    assert 'src="/js/firebase_bridge.js"' in html_text

    css_res = client.get("/css/quality_checker.css")
    assert css_res.status_code == 200
    assert ".qc-context-drawer" in css_res.get_data(as_text=True)

    fb_res = client.get("/js/firebase_bridge.js")
    assert fb_res.status_code == 200
    assert "window.ktaleFirebase" in fb_res.get_data(as_text=True)


def test_batch_retry_isolates_failures_reports_counts_and_persists_successes(client, tmp_path, monkeypatch):
    from types import SimpleNamespace

    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    src_txt = tmp_path / "batch_iso.txt"
    out_txt = tmp_path / "batch_iso_translated.txt"
    src_txt.write_text("문장 0\n\n문장 1\n\n문장 2", encoding="utf-8")
    out_txt.write_text("문장 0\n\n문장 1\n\n문장 2", encoding="utf-8")

    items = [
        {"index": 0, "original": "첫 번째 문장입니다.", "source_text": "첫 번째 문장입니다.", "text": "첫 번째 문장입니다.", "translated_text": "첫 번째 문장입니다.", "confidence": 0.0, "issue_types": ["untranslated"], "issues": ["原文未翻譯"]},
        {"index": 1, "original": "두 번째 문장입니다.", "source_text": "두 번째 문장입니다.", "text": "두 번째 문장입니다.", "translated_text": "두 번째 문장입니다.", "confidence": 0.0, "issue_types": ["untranslated"], "issues": ["原文未翻譯"]},
        {"index": 2, "original": "세 번째 문장입니다.", "source_text": "세 번째 문장입니다.", "text": "세 번째 문장입니다.", "translated_text": "세 번째 문장입니다.", "confidence": 0.0, "issue_types": ["untranslated"], "issues": ["原文未翻譯"]},
    ]
    report_path = tmp_path / "batch_iso_translated_quality_report.json"
    report_path.write_text(
        json.dumps({"report_version": 4, "file_type": "txt", "all_paragraphs": items}, ensure_ascii=False),
        encoding="utf-8",
    )
    db.create_project(
        project_id="qc_batch_iso",
        user_uid="uid-qc-a",
        filename="batch_iso.txt",
        file_type="txt",
        source_lang="ko",
        target_lang="zh-HK",
        status="completed",
        meta={"file_path": str(src_txt), "result_file": str(out_txt)},
    )

    class FakeCompletions:
        def create(self, **kwargs):
            user_msg = kwargs["messages"][1]["content"]
            req_items = []
            ord_map = {"첫": 0, "두": 1, "세": 2}
            for line in user_msg.splitlines():
                line = line.strip()
                if line.startswith("{"):
                    try:
                        obj = json.loads(line)
                        if "index" in obj:
                            req_items.append((str(obj["index"]), int(obj["index"])))
                        elif len(obj) == 1:
                            k, txt = next(iter(obj.items()))
                            if str(k).isdigit():
                                g_idx = next((v for tok, v in ord_map.items() if str(txt).startswith(tok)), int(k))
                                req_items.append((str(k), g_idx))
                    except Exception:
                        pass
            req_indices = [g for _, g in req_items]
            # Fail index 1 completely (simulate refusal / error), succeed 0 and 2
            if 1 in req_indices and len(req_indices) == 1:
                raise RuntimeError("model refused paragraph 1")
            lines = []
            for local_k, g_idx in req_items:
                if g_idx == 1:
                    continue  # omit 1 in batch to trigger isolated single retry failure
                lines.append(json.dumps({local_k: f"這是第 {g_idx} 段的新譯文。"}, ensure_ascii=False, separators=(",", ":")))
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="\n".join(lines)))],
                usage=SimpleNamespace(total_tokens=10),
            )

    class FakeQcClient:
        def __init__(self, **_kwargs):
            self.base_url = "https://api.deepseek.com"
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr("openai.OpenAI", FakeQcClient)

    resp = client.post(
        "/api/batch-retry",
        headers={"Authorization": "Bearer token-qc-a", "X-User-API-Key": "sk-test-qc"},
        json={
            "task_id": "qc_batch_run_1",
            "report_task_id": "qc_batch_iso",
            "persist": True,
            "batch_size": 3,
            "output_language": "zh-HK",
            "paragraphs": [
                {"index": 0, "original": "첫 번째 문장입니다."},
                {"index": 1, "original": "두 번째 문장입니다."},
                {"index": 2, "original": "세 번째 문장입니다."},
            ],
            "glossary": [],
        },
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "success"
    assert body["total_count"] == 3
    assert body["succeeded_count"] == 2
    assert body["failed_count"] == 1
    assert body["failed_indices"] == [1]
    assert body["persisted"] is True

    by_idx = {t["index"]: t for t in body["translations"]}
    assert by_idx[0]["ok"] is True
    assert by_idx[0]["translation"] == "這是第 0 段的新譯文。"
    assert by_idx[1]["ok"] is False
    assert by_idx[2]["ok"] is True

    # Succeeded items must be persisted to the report on disk even though item 1 failed
    saved_report = json.loads(report_path.read_text(encoding="utf-8"))
    saved_by_idx = {p["index"]: p for p in saved_report["all_paragraphs"]}
    assert saved_by_idx[0]["text"] == "這是第 0 段的新譯文。"
    assert saved_by_idx[2]["text"] == "這是第 2 段的新譯文。"
    assert saved_by_idx[1]["text"] == "두 번째 문장입니다."


def test_quality_retry_defaults_to_translation_prompt_and_allows_override(client, monkeypatch):
    from types import SimpleNamespace

    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    trans_prompt = db.create_prompt(
        user_uid="uid-qc-a",
        name="武俠翻譯風格",
        category="translation",
        content="使用冷峻武俠繁體書面語。",
        is_default=True,
    )
    quality_prompt = db.create_prompt(
        user_uid="uid-qc-a",
        name="嚴格校對風格",
        category="quality",
        content="逐字還原語氣與人稱。",
        is_default=False,
    )
    db.set_settings("uid-qc-a", {
        "translate_prompt_id": trans_prompt["id"],
        "translate_prompt": "使用冷峻武俠繁體書面語。",
    })

    captured_prompts = []

    class FakeCompletions:
        def create(self, **kwargs):
            messages = kwargs.get("messages") or []
            user_msg = "\n".join(m.get("content", "") for m in messages if m.get("role") == "user")
            captured_prompts.append(user_msg)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='{"index": 0, "text": "已重譯的武俠句。"}')
                    )
                ],
                usage=SimpleNamespace(total_tokens=10),
            )

    class FakeQcClient:
        def __init__(self, **_kwargs):
            self.base_url = "https://api.deepseek.com"
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr("openai.OpenAI", FakeQcClient)

    # 1. No explicit prompt -> automatically inherits user's translation prompt
    r1 = client.post(
        "/api/retry-paragraph",
        headers={"Authorization": "Bearer token-qc-a", "X-User-API-Key": "sk-test-qc"},
        json={"original": "무림의 고수가 나타났다.", "glossary": []},
    )
    assert r1.status_code == 200, r1.get_json()
    assert "使用冷峻武俠繁體書面語。" in captured_prompts[-1]

    # 2. Explicit prompt_id -> overrides with chosen Prompt Library item
    r2 = client.post(
        "/api/batch-retry",
        headers={"Authorization": "Bearer token-qc-a", "X-User-API-Key": "sk-test-qc"},
        json={
            "paragraphs": [{"index": 0, "original": "무림의 고수가 나타났다."}],
            "glossary": [],
            "prompt_id": quality_prompt["id"],
        },
    )
    assert r2.status_code == 200, r2.get_json()
    assert "逐字還原語氣與人稱。" in captured_prompts[-1]

    # 3. Explicit use_system_default=True -> sends no custom style instructions
    r3 = client.post(
        "/api/retry-paragraph",
        headers={"Authorization": "Bearer token-qc-a", "X-User-API-Key": "sk-test-qc"},
        json={
            "original": "무림의 고수가 나타났다.",
            "glossary": [],
            "use_system_default": True,
        },
    )
    assert r3.status_code == 200, r3.get_json()
    assert "[Style & Content Instructions]" not in captured_prompts[-1]


def test_batch_retry_concurrency_runs_in_parallel_and_persists_safely(client, tmp_path, monkeypatch):
    import threading
    import time
    from types import SimpleNamespace

    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    src_txt = tmp_path / "conc.txt"
    out_txt = tmp_path / "conc_translated.txt"
    report_path = tmp_path / "conc_translated_quality_report.json"

    items = [
        {
            "index": i,
            "original": f"문장 {i} 입니다.",
            "text": f"문장 {i} 입니다.",
            "confidence": 10.0,
            "issue_types": ["untranslated"],
            "issues": ["原文未翻譯"],
        }
        for i in range(6)
    ]
    src_txt.write_text("\n".join(p["original"] for p in items), encoding="utf-8")
    out_txt.write_text("\n".join(p["text"] for p in items), encoding="utf-8")
    report_path.write_text(
        json.dumps({"summary": {"total": 6, "low_quality_count": 6}, "all_paragraphs": items}, ensure_ascii=False),
        encoding="utf-8",
    )
    db.create_project(
        project_id="qc_batch_conc",
        user_uid="uid-qc-a",
        filename="conc.txt",
        file_type="txt",
        source_lang="ko",
        target_lang="zh-HK",
        status="completed",
        meta={"file_path": str(src_txt), "result_file": str(out_txt)},
    )

    state_lock = threading.Lock()
    active_calls = 0
    max_observed_parallel = 0

    class FakeCompletions:
        def create(self, **kwargs):
            nonlocal active_calls, max_observed_parallel
            with state_lock:
                active_calls += 1
                max_observed_parallel = max(max_observed_parallel, active_calls)
            time.sleep(0.06)
            try:
                user_msg = kwargs["messages"][1]["content"]
                lines = []
                for line in user_msg.splitlines():
                    s = line.strip()
                    if s.startswith("{"):
                        try:
                            obj = json.loads(s)
                            if "index" in obj:
                                idx = obj["index"]
                                lines.append(json.dumps({"index": idx, "text": f"並發重譯第 {idx} 句。"}, ensure_ascii=False))
                            elif len(obj) == 1:
                                import re as _re
                                k, src_txt = next(iter(obj.items()))
                                m = _re.search(r"(\d+)", str(src_txt))
                                g_idx = m.group(1) if m else k
                                lines.append(json.dumps({k: f"並發重譯第 {g_idx} 句。"}, ensure_ascii=False, separators=(",", ":")))
                        except Exception:
                            pass
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="\n".join(lines)))],
                    usage=SimpleNamespace(total_tokens=10),
                )
            finally:
                with state_lock:
                    active_calls -= 1

    class FakeQcClient:
        def __init__(self, **_kwargs):
            self.base_url = "https://api.deepseek.com"
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr("openai.OpenAI", FakeQcClient)

    resp = client.post(
        "/api/batch-retry",
        headers={"Authorization": "Bearer token-qc-a", "X-User-API-Key": "sk-test-qc"},
        json={
            "task_id": "qc_batch_conc_1",
            "report_task_id": "qc_batch_conc",
            "persist": True,
            "batch_size": 2,
            "concurrency": 3,
            "output_language": "zh-HK",
            "paragraphs": [{"index": i, "original": f"문장 {i} 입니다."} for i in range(6)],
            "glossary": [],
        },
    )
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert body["succeeded_count"] == 6
    assert body["failed_count"] == 0
    assert body["persisted"] is True
    assert max_observed_parallel >= 2

    saved_report = json.loads(report_path.read_text(encoding="utf-8"))
    saved_by_idx = {p["index"]: p for p in saved_report["all_paragraphs"]}
    for i in range(6):
        assert saved_by_idx[i]["text"] == f"並發重譯第 {i} 句。"


def test_download_result_filenames_use_title_zh_format(client, tmp_path, monkeypatch):
    from urllib.parse import unquote
    from routes.projects_bp import _build_zh_download_filename

    assert _build_zh_download_filename("novel.epub", Path("novel_translated.epub")) == "novel.zh.epub"
    assert _build_zh_download_filename("novel.zh.epub", Path("novel_translated.epub")) == "novel.zh.epub"
    assert _build_zh_download_filename("novel.epub.zh.epub", Path("novel.epub")) == "novel.zh.epub"
    assert _build_zh_download_filename("韓文小說.txt", Path("uuid_translated.txt")) == "韓文小說.zh.txt"
    assert _build_zh_download_filename("1797302074431_MyBook.epub", Path("1797302074431_MyBook_translated.epub")) == "MyBook.zh.epub"
    assert _build_zh_download_filename("1797302074431_MyBook.txt", Path("1797302074431_MyBook_translated.txt")) == "MyBook.zh.txt"
    assert _build_zh_download_filename("1984.epub", Path("1984_translated.epub")) == "1984.zh.epub"

    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    monkeypatch.setattr("routes.projects_bp._is_safe_download_path", lambda _p: True)
    monkeypatch.setattr("routes.projects_bp._user_owns_file_path", lambda *_a: True)

    epub_out = tmp_path / "korean_book_translated.epub"
    _write_test_epub(epub_out, ["測試內容。"])
    db.create_project(
        project_id="dl_epub_1",
        user_uid="uid-qc-a",
        filename="韓文小說.epub",
        file_type="epub",
        status="completed",
        meta={"result_file": str(epub_out)},
    )
    resp_epub = client.get(
        "/api/download-result/dl_epub_1",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert resp_epub.status_code == 200
    disp_epub = resp_epub.headers.get("Content-Disposition", "")
    assert "filename*=" in disp_epub or "filename=" in disp_epub
    assert unquote(disp_epub).endswith(".zh.epub") or ".zh.epub" in unquote(disp_epub)
    assert "韓文小說.zh.epub" in unquote(disp_epub)
    assert ".zh.zh." not in unquote(disp_epub)
    assert ".epub.zh." not in unquote(disp_epub)

    txt_out = tmp_path / "my_story_smart_translated.txt"
    txt_out.write_text("譯文內容", encoding="utf-8")
    db.create_project(
        project_id="dl_txt_1",
        user_uid="uid-qc-a",
        filename="my.story.txt",
        file_type="txt",
        status="completed",
        meta={"result_file": str(txt_out)},
    )
    resp_txt = client.get(
        "/api/download-result/dl_txt_1",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert resp_txt.status_code == 200
    disp_txt = resp_txt.headers.get("Content-Disposition", "")
    assert "my.story.zh.txt" in unquote(disp_txt)

    ts_epub = tmp_path / "1797302074431_MyBook_translated.epub"
    _write_test_epub(ts_epub, ["時間戳測試。"])
    db.create_project(
        project_id="dl_ts_epub",
        user_uid="uid-qc-a",
        filename="1797302074431_MyBook.epub",
        file_type="epub",
        status="completed",
        meta={"result_file": str(ts_epub)},
    )
    resp_ts_epub = client.get(
        "/api/download-result/dl_ts_epub",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert resp_ts_epub.status_code == 200
    disp_ts_epub = unquote(resp_ts_epub.headers.get("Content-Disposition", ""))
    assert "MyBook.zh.epub" in disp_ts_epub
    assert "1797302074431_" not in disp_ts_epub

    ts_txt = tmp_path / "1797302074431_MyBook_translated.txt"
    ts_txt.write_text("譯文", encoding="utf-8")
    resp_ts_txt = client.get(
        f"/api/download/{ts_txt}",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert resp_ts_txt.status_code == 200
    disp_ts_txt = unquote(resp_ts_txt.headers.get("Content-Disposition", ""))
    assert "MyBook.zh.txt" in disp_ts_txt
    assert "1797302074431_" not in disp_ts_txt


def test_batch_retry_noncontiguous_indices_local_jsonline_and_error_isolation(client, tmp_path, monkeypatch):
    from types import SimpleNamespace

    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    src_txt = tmp_path / "noncontig.txt"
    out_txt = tmp_path / "noncontig_translated.txt"
    report_path = tmp_path / "noncontig_translated_quality_report.json"

    items = [
        {"index": i, "original": f"원문 {i} 문장입니다.", "text": f"譯文 {i}", "confidence": 1.0, "issue_types": [], "issues": []}
        for i in range(150)
    ]
    for bad_idx in (105, 142, 148):
        items[bad_idx]["text"] = items[bad_idx]["original"]
        items[bad_idx]["confidence"] = 0.0
        items[bad_idx]["issue_types"] = ["untranslated"]
        items[bad_idx]["issues"] = ["原文未翻譯"]

    src_txt.write_text("\n".join(p["original"] for p in items), encoding="utf-8")
    out_txt.write_text("\n".join(p["text"] for p in items), encoding="utf-8")
    report_path.write_text(
        json.dumps({"report_version": 4, "file_type": "txt", "all_paragraphs": items}, ensure_ascii=False),
        encoding="utf-8",
    )
    db.create_project(
        project_id="qc_noncontig",
        user_uid="uid-qc-a",
        filename="noncontig.txt",
        file_type="txt",
        source_lang="ko",
        target_lang="zh-HK",
        status="completed",
        meta={"file_path": str(src_txt), "result_file": str(out_txt)},
    )

    class FakeCompletions:
        def create(self, **kwargs):
            user_msg = kwargs["messages"][1]["content"]
            if "원문 142" in user_msg:
                raise RuntimeError("HTTP 400 invalid content filter")
            # Simulate model outputting local index 0 even when paragraph index is 105 or 148
            tag = "105" if "원문 105" in user_msg else "148"
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"index": 0, "text": f"重譯第 {tag} 段成功。"}, ensure_ascii=False)))],
                usage=SimpleNamespace(total_tokens=15),
            )

    class FakeQcClient:
        def __init__(self, **_kwargs):
            self.base_url = "https://api.deepseek.com"
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr("openai.OpenAI", FakeQcClient)
    monkeypatch.setattr("routes.quality_bp.time.sleep", lambda _s: None)

    resp = client.post(
        "/api/batch-retry",
        headers={"Authorization": "Bearer token-qc-a", "X-User-API-Key": "sk-test-qc"},
        json={
            "task_id": "qc_noncontig_run",
            "report_task_id": "qc_noncontig",
            "persist": True,
            "batch_size": 1,
            "concurrency": 1,
            "output_language": "zh-HK",
            "paragraphs": [
                {"index": 105, "original": "원문 105 문장입니다.", "context": ["원문 104 문장입니다."]},
                {"index": 142, "original": "원문 142 문장입니다.", "context": ["원문 141 문장입니다."]},
                {"index": 148, "original": "원문 148 문장입니다.", "context": ["원문 147 문장입니다."]},
            ],
            "glossary": [],
        },
    )
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert body["succeeded_count"] == 2
    assert body["failed_count"] == 1
    assert body["failed_indices"] == [142]
    assert "HTTP 400 invalid content filter" in body["errors"]["142"]
    by_idx = {t["index"]: t for t in body["translations"]}
    assert by_idx[105]["ok"] is True
    assert by_idx[105]["translation"] == "重譯第 105 段成功。"
    assert by_idx[142]["ok"] is False
    assert "HTTP 400 invalid content filter" in by_idx[142]["error"]
    assert by_idx[148]["ok"] is True
    assert by_idx[148]["translation"] == "重譯第 148 段成功。"

    saved_report = json.loads(report_path.read_text(encoding="utf-8"))
    saved_by_idx = {p["index"]: p for p in saved_report["all_paragraphs"]}
    assert saved_by_idx[105]["text"] == "重譯第 105 段成功。"
    assert saved_by_idx[148]["text"] == "重譯第 148 段成功。"
    assert saved_by_idx[142]["text"] == "원문 142 문장입니다."


def test_default_backend_rate_limit_is_unrestricted(monkeypatch):
    import app_state
    monkeypatch.delenv("MAX_REQUESTS_PER_MINUTE", raising=False)
    monkeypatch.delenv("MAX_BATCH_REQUESTS_PER_MINUTE", raising=False)
    with app_state._rate_limit_lock:
        app_state._rate_limit_buckets.clear()
        app_state._batch_rate_limit_buckets.clear()
    with app_new.app.test_request_context("/api/batch-retry"):
        for _ in range(200):
            assert app_state._check_bucket_rate_limit(app_state._rate_limit_buckets, "MAX_REQUESTS_PER_MINUTE", 0) is None
            assert app_state._check_bucket_rate_limit(app_state._batch_rate_limit_buckets, "MAX_BATCH_REQUESTS_PER_MINUTE", 0) is None


def test_download_batch_zip_packages_and_dedups_and_enforces_ownership(client, tmp_path, monkeypatch):
    import io
    import zipfile

    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    db.upsert_user("uid-qc-b", "qcb@example.com", "QC User B", "password")
    monkeypatch.setattr("routes.projects_bp._is_safe_download_path", lambda _p: True)
    monkeypatch.setattr("routes.projects_bp._user_owns_file_path", lambda *_a: True)

    ep1 = tmp_path / "vol1_translated.epub"
    ep2 = tmp_path / "vol2_translated.epub"
    txt3 = tmp_path / "vol3_translated.txt"
    other = tmp_path / "other_translated.txt"
    _write_test_epub(ep1, ["第一卷。"])
    _write_test_epub(ep2, ["第二卷同名。"])
    txt3.write_text("第三卷正文。", encoding="utf-8")
    other.write_text("別人的書。", encoding="utf-8")

    db.create_project(
        project_id="zip_v1",
        user_uid="uid-qc-a",
        filename="1797302074431_NovelVol.epub",
        file_type="epub",
        status="completed",
        meta={"result_file": str(ep1)},
    )
    db.create_project(
        project_id="zip_v2",
        user_uid="uid-qc-a",
        filename="NovelVol.epub",
        file_type="epub",
        status="completed",
        meta={"result_file": str(ep2)},
    )
    db.create_project(
        project_id="zip_v3",
        user_uid="uid-qc-a",
        filename="第三卷.txt",
        file_type="txt",
        status="completed",
        meta={"result_file": str(txt3)},
    )
    db.create_project(
        project_id="zip_other",
        user_uid="uid-qc-b",
        filename="Secret.txt",
        file_type="txt",
        status="completed",
        meta={"result_file": str(other)},
    )

    resp = client.post(
        "/api/download-batch-zip",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"task_ids": ["zip_v1", "zip_v2", "zip_v3"], "archive_name": "all_vols"},
    )
    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.data), "r") as zf:
        names = zf.namelist()
        assert "NovelVol.zh.epub" in names
        assert "NovelVol (2).zh.epub" in names
        assert "第三卷.zh.txt" in names
        assert zf.read("第三卷.zh.txt").decode("utf-8") == "第三卷正文。"

    # Default archive_name uses clean book title -> <書名>.zh.zip
    resp_default_name = client.post(
        "/api/download-batch-zip",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"task_ids": ["zip_v1", "zip_v2"]},
    )
    assert resp_default_name.status_code == 200
    assert "NovelVol.zh.zip" in resp_default_name.headers.get("Content-Disposition", "")

    # Requesting another user's project (mixed or alone) must be rejected
    resp_mixed = client.post(
        "/api/download-batch-zip",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"task_ids": ["zip_v1", "zip_other"]},
    )
    assert resp_mixed.status_code in (403, 404)

    resp_unauth = client.post(
        "/api/download-batch-zip",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"task_ids": ["zip_other"]},
    )
    assert resp_unauth.status_code in (403, 404)


def test_multi_project_glossary_sync_via_put_and_recount(client, tmp_path):
    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    db.upsert_user("uid-qc-b", "qcb@example.com", "QC User B", "password")

    txt1 = tmp_path / "v1.txt"
    txt2 = tmp_path / "v2.txt"
    txt1.write_text("강태호 walked into the room. 강태호 smiled.", encoding="utf-8")
    txt2.write_text("강태호 drew his sword.", encoding="utf-8")

    db.create_project(
        project_id="sync_v1",
        user_uid="uid-qc-a",
        filename="v1.txt",
        file_type="txt",
        status="uploaded",
        meta={"file_path": str(txt1)},
    )
    db.create_project(
        project_id="sync_v2",
        user_uid="uid-qc-a",
        filename="v2.txt",
        file_type="txt",
        status="uploaded",
        meta={"file_path": str(txt2)},
    )
    db.create_project(
        project_id="sync_other",
        user_uid="uid-qc-b",
        filename="other.txt",
        file_type="txt",
        status="uploaded",
        meta={"file_path": str(txt2)},
    )

    glossary_payload = [{"src": "강태호", "dst": "姜泰浩", "category": "人名", "frequency": 0}]
    put_resp = client.put(
        "/api/projects/sync_v1/glossary",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"glossary": glossary_payload, "project_ids": ["sync_v1", "sync_v2", "sync_other"]},
    )
    assert put_resp.status_code == 200
    g1 = db.get_glossary("uid-qc-a", "sync_v1")
    g2 = db.get_glossary("uid-qc-a", "sync_v2")
    g_other = db.get_glossary("uid-qc-b", "sync_other")
    assert len(g1) == 1 and g1[0]["target_term"] == "姜泰浩"
    assert len(g2) == 1 and g2[0]["target_term"] == "姜泰浩"
    assert g_other == []

    recount_resp = client.post(
        "/api/glossary/recount",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"project_id": "sync_v1", "project_ids": ["sync_v1", "sync_v2"], "glossary": glossary_payload},
    )
    assert recount_resp.status_code == 200
    recount_data = recount_resp.get_json()
    recount_entry = recount_data["glossary"][0]
    freq = recount_entry.get("frequency", recount_entry.get("count", 0))
    assert freq >= 2
    assert db.get_glossary("uid-qc-a", "sync_v1")[0]["frequency"] == freq
    assert db.get_glossary("uid-qc-a", "sync_v2")[0]["frequency"] == freq


def test_group_ungroup_and_delete_series_projects(client, tmp_path):
    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    db.upsert_user("uid-qc-b", "qcb@example.com", "QC User B", "password")

    pids = []
    for i in range(1, 4):
        pid = f"ser_v{i}"
        pids.append(pid)
        db.create_project(
            project_id=pid,
            user_uid="uid-qc-a",
            filename=f"Novel_{i}.epub",
            file_type="epub",
            status="uploaded",
            meta={"file_path": str(tmp_path / f"Novel_{i}.epub")},
        )
    db.save_glossary("uid-qc-a", "ser_v1", [{"src": "이현", "dst": "李賢", "category": "人名", "frequency": 12}], replace=True)

    db.create_project(
        project_id="ser_foreign",
        user_uid="uid-qc-b",
        filename="Other.epub",
        file_type="epub",
        status="uploaded",
    )

    # Grouping foreign project fails with 403
    bad_resp = client.post(
        "/api/projects/group",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"project_ids": ["ser_v1", "ser_foreign"], "series_title": "Test"},
    )
    assert bad_resp.status_code == 403

    # Group volumes 1..3 cleanly and share glossary across all 3
    grp_resp = client.post(
        "/api/projects/group",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"project_ids": pids, "series_title": "Novel (1～3卷)"},
    )
    assert grp_resp.status_code == 200
    grp_data = grp_resp.get_json()
    sid = grp_data["series_id"]
    assert grp_data["series_title"] == "Novel (1～3卷)"
    assert grp_data["synced_glossary_count"] == 1

    for idx, pid in enumerate(pids, start=1):
        proj = db.get_project(pid, "uid-qc-a")
        assert proj["meta"]["series_id"] == sid
        assert proj["meta"]["series_title"] == "Novel (1～3卷)"
        assert proj["meta"]["volume_index"] == idx
        assert db.get_glossary("uid-qc-a", pid)[0]["target_term"] == "李賢"

    # Ungroup clears series metadata
    ungrp_resp = client.post(
        "/api/projects/ungroup",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"series_id": sid},
    )
    assert ungrp_resp.status_code == 200
    for pid in pids:
        proj = db.get_project(pid, "uid-qc-a")
        assert proj["meta"].get("series_id", "") == ""

    # Re-group and delete the entire series at once
    grp2_resp = client.post(
        "/api/projects/group",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"project_ids": pids, "series_title": "Novel"},
    )
    sid2 = grp2_resp.get_json()["series_id"]
    del_resp = client.delete(
        f"/api/projects/series/{sid2}",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert del_resp.status_code == 200
    assert set(del_resp.get_json()["deleted_ids"]) == set(pids)
    for pid in pids:
        assert db.get_project(pid, "uid-qc-a") is None


def test_rename_single_project_and_series(client, tmp_path):
    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    db.upsert_user("uid-qc-b", "qcb@example.com", "QC User B", "password")

    db.create_project(
        project_id="ren_v1",
        user_uid="uid-qc-a",
        filename="1798000_韓文原名 1권.epub",
        file_type="epub",
        status="uploaded",
        meta={"file_path": str(tmp_path / "v1.epub")},
    )
    db.create_project(
        project_id="ren_v2",
        user_uid="uid-qc-a",
        filename="韓文原名 2권.epub",
        file_type="epub",
        status="uploaded",
        meta={"file_path": str(tmp_path / "v2.epub")},
    )

    # Foreign user cannot rename
    forb = client.put(
        "/api/projects/ren_v1/rename",
        headers={"Authorization": "Bearer token-qc-b"},
        json={"name": "偷改書名"},
    )
    assert forb.status_code == 403

    # Empty name fails with 400
    empty_resp = client.put(
        "/api/projects/ren_v1/rename",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"name": "   "},
    )
    assert empty_resp.status_code == 400

    # Valid rename preserves .epub extension automatically and cleans slashes
    ok_resp = client.put(
        "/api/projects/ren_v1/rename",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"name": "中文書名 / 第1卷"},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.get_json()["filename"] == "中文書名 第1卷.epub"
    assert db.get_project("ren_v1", "uid-qc-a")["filename"] == "中文書名 第1卷.epub"

    # Group into a series and rename series title
    grp = client.post(
        "/api/projects/group",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"project_ids": ["ren_v1", "ren_v2"], "series_title": "舊合集名稱"},
    )
    sid = grp.get_json()["series_id"]

    s_ren = client.put(
        f"/api/projects/series/{sid}/rename",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"series_title": "新合集書名 (1～2卷)"},
    )
    assert s_ren.status_code == 200
    assert s_ren.get_json()["series_title"] == "新合集書名 (1～2卷)"
    assert db.get_project("ren_v1", "uid-qc-a")["meta"]["series_title"] == "新合集書名 (1～2卷)"
    assert db.get_project("ren_v2", "uid-qc-a")["meta"]["series_title"] == "新合集書名 (1～2卷)"


def test_batch_retry_multi_sentence_single_api_call_with_selective_fallback(client, tmp_path, monkeypatch):
    from types import SimpleNamespace

    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    src_txt = tmp_path / "batch10.txt"
    out_txt = tmp_path / "batch10_translated.txt"
    report_path = tmp_path / "batch10_translated_quality_report.json"

    items = [
        {"index": i, "original": f"한국어 문장 {i} 입니다.", "text": f"한국어 문장 {i} 입니다.", "confidence": 0.0, "issues": ["原文未翻譯"], "issue_types": ["untranslated"]}
        for i in range(5)
    ]
    src_txt.write_text("\n\n".join(p["original"] for p in items), encoding="utf-8")
    out_txt.write_text("\n\n".join(p["text"] for p in items), encoding="utf-8")
    report_path.write_text(
        json.dumps({"file_type": "txt", "total_items": 5, "all_paragraphs": items, "summary": {"total": 5, "problem_count": 5}}, ensure_ascii=False),
        encoding="utf-8",
    )
    db.create_project(
        project_id="qc_multi_batch",
        user_uid="uid-qc-a",
        filename="batch10.txt",
        file_type="txt",
        source_lang="ko",
        target_lang="zh-HK",
        status="completed",
        meta={"file_path": str(src_txt), "result_file": str(out_txt)},
    )

    api_call_counts = {"calls": 0}

    class FakeCompletions:
        def create(self, **kwargs):
            api_call_counts["calls"] += 1
            user_msg = kwargs["messages"][1]["content"]
            lines = []
            for line in user_msg.splitlines():
                s = line.strip()
                if s.startswith("{"):
                    try:
                        obj = json.loads(s)
                        if "index" in obj:
                            idx = obj["index"]
                            lines.append(json.dumps({"index": idx, "text": f"整批重譯第 {idx} 句成功。"}, ensure_ascii=False))
                        elif len(obj) == 1:
                            k = next(iter(obj.keys()))
                            lines.append(json.dumps({k: f"整批重譯第 {k} 句成功。"}, ensure_ascii=False, separators=(",", ":")))
                    except Exception:
                        pass
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="\n".join(lines)))],
                usage=SimpleNamespace(total_tokens=40),
            )

    class FakeQcClient:
        def __init__(self, **_kwargs):
            self.base_url = "https://api.deepseek.com"
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr("openai.OpenAI", FakeQcClient)

    resp = client.post(
        "/api/batch-retry",
        headers={"Authorization": "Bearer token-qc-a", "X-User-API-Key": "sk-test-qc"},
        json={
            "task_id": "qc_multi_batch_run",
            "report_task_id": "qc_multi_batch",
            "persist": True,
            "batch_size": 10,
            "concurrency": 1,
            "output_language": "zh-HK",
            "paragraphs": [{"index": i, "original": f"한국어 문장 {i} 입니다."} for i in range(5)],
            "glossary": [],
        },
    )
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert body["succeeded_count"] == 5
    assert body["failed_count"] == 0
    assert api_call_counts["calls"] == 1  # All 5 sentences translated in 1 batched API call!

    # Verify batch_retry injects only matching glossary terms (plus DB fallback & sibling_note)
    db.save_glossary(
        "uid-qc-a",
        "qc_multi_batch",
        [
            {"src": "한국어", "dst": "韓語", "category": "專有名詞", "sibling_note": "語言名"},
            {"src": "존재하지않는단어", "dst": "不存在的詞", "category": "其他"},
        ],
        replace=True,
    )
    captured_batch_prompts = []

    class GlossaryCheckCompletions:
        def create(self, **kwargs):
            user_msg = kwargs["messages"][1]["content"]
            captured_batch_prompts.append(user_msg)
            lines = []
            for line in user_msg.splitlines():
                s = line.strip()
                if s.startswith("{"):
                    try:
                        obj = json.loads(s)
                        if "index" in obj:
                            idx = obj["index"]
                            lines.append(json.dumps({"index": idx, "text": f"含術語韓語譯文 {idx}。"}, ensure_ascii=False))
                        elif len(obj) == 1:
                            k = next(iter(obj.keys()))
                            lines.append(json.dumps({k: f"含術語韓語譯文 {k}。"}, ensure_ascii=False, separators=(",", ":")))
                    except Exception:
                        pass
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="\n".join(lines)))],
                usage=SimpleNamespace(total_tokens=20),
            )

    monkeypatch.setattr("openai.OpenAI", lambda **_kw: SimpleNamespace(base_url="https://api.deepseek.com", chat=SimpleNamespace(completions=GlossaryCheckCompletions())))
    resp_gl = client.post(
        "/api/batch-retry",
        headers={"Authorization": "Bearer token-qc-a", "X-User-API-Key": "sk-test-qc"},
        json={
            "task_id": "qc_multi_batch_gl",
            "report_task_id": "qc_multi_batch",
            "persist": False,
            "batch_size": 10,
            "paragraphs": [{"index": 0, "original": "한국어 문장 0 입니다."}],
            "glossary": [],
        },
    )
    assert resp_gl.status_code == 200
    assert "한국어 -> 韓語(語言名)" in captured_batch_prompts[-1]
    assert "존재하지않는단어" not in captured_batch_prompts[-1]


def test_unexpected_english_leak_detection_and_v4_backfill(client, tmp_path):
    from quality.epub_quality_report import evaluate_translation_quality

    # 1. Source without English + stray English in translation -> flagged as anomaly
    ev1 = evaluate_translation_quality("그녀는 조용히 말했다.", "她突然說了hello world。", source_lang="ko", target_lang="zh")
    assert "anomaly" in ev1["issue_types"]
    assert any("未預期英文外洩" in iss for iss in ev1["issues"])
    assert ev1["confidence"] <= 0.4

    # CJK-ASCII boundary (no spaces around English word)
    ev2 = evaluate_translation_quality("이것은 책이다.", "這是the書", source_lang="ko", target_lang="zh")
    assert "anomaly" in ev2["issue_types"]
    assert any("the" in iss for iss in ev2["issues"])

    # 2. Source WITH English, allowed acronym/unit, or glossary English term -> not flagged
    ev_src_en = evaluate_translation_quality("그녀는 hello라고 말했다.", "她說了 hello。", source_lang="ko", target_lang="zh")
    assert "anomaly" not in ev_src_en["issue_types"]

    ev_acronym = evaluate_translation_quality(
        "에이아이 시스템과 키 180센티.",
        "啟動 AI 系統，身高 180cm。",
        source_lang="ko",
        target_lang="zh",
    )
    assert "anomaly" not in ev_acronym["issue_types"]

    ev_glossary = evaluate_translation_quality(
        "길드 마스터",
        "Guild 會長",
        glossary=[{"src": "길드", "dst": "Guild"}],
        source_lang="ko",
        target_lang="zh",
    )
    assert "anomaly" not in ev_glossary["issue_types"]

    # 3. Cached report_version=4 without english_leak_checked gets backfilled on GET
    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    txt_src = tmp_path / "en_leak.txt"
    txt_out = tmp_path / "en_leak_translated.txt"
    txt_src.write_text("문장 하나\n문장 둘", encoding="utf-8")
    txt_out.write_text("第一句\n第二句 chapter 壞掉了", encoding="utf-8")

    report_path = tmp_path / "en_leak_translated_quality_report.json"
    items = [
        {"index": 0, "original": "문장 하나", "source_text": "문장 하나", "text": "第一句", "translated_text": "第一句", "confidence": 1.0, "issue_types": [], "issues": []},
        {"index": 1, "original": "문장 둘", "source_text": "문장 둘", "text": "第二句 chapter 壞掉了", "translated_text": "第二句 chapter 壞掉了", "confidence": 1.0, "issue_types": [], "issues": []},
    ]
    report_path.write_text(
        json.dumps({
            "report_version": 4,
            "file_type": "txt",
            "summary": {"total": 2, "problem_count": 0, "low_quality_count": 0},
            "low_quality_paragraphs": [],
            "all_paragraphs": items,
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    db.create_project(
        project_id="qc_en_leak_v4",
        user_uid="uid-qc-a",
        filename="en_leak.txt",
        file_type="txt",
        source_lang="ko",
        target_lang="zh",
        status="completed",
        meta={"file_path": str(txt_src), "result_file": str(txt_out)},
    )

    res = client.get(
        "/api/quality-report/qc_en_leak_v4",
        headers={"Authorization": "Bearer token-qc-a"},
    )
    assert res.status_code == 200
    report = res.get_json()["report"]
    assert report["report_version"] == 4
    assert report["english_leak_checked"] is True
    assert report["summary"]["problem_count"] == 1
    assert "anomaly" in report["all_paragraphs"][1]["issue_types"]
    assert any("未預期英文外洩" in iss and "chapter" in iss for iss in report["all_paragraphs"][1]["issues"])

    persisted = json.loads(report_path.read_text(encoding="utf-8"))
    assert persisted["english_leak_checked"] is True
    assert persisted["summary"]["problem_count"] == 1


def test_transoria_model_anomalies_truncation_and_line_drift():
    from quality.epub_quality_report import evaluate_translation_quality

    # 1. Model anomaly samples (from model_anomalies.json)
    eng_leak = evaluate_translation_quality(
        "그는 방에 들어오더니 그녀에게 괜찮다고 말했다.",
        "He walked into the room and she said that it was fine.",
        source_lang="ko",
        target_lang="zh",
    )
    assert "anomaly" in eng_leak["issue_types"]
    assert eng_leak["confidence"] <= 0.4

    wrapper = evaluate_translation_quality(
        "그는 고개를 끄덕였다.",
        "譯文：他點了點頭。",
        source_lang="ko",
        target_lang="zh",
    )
    assert "anomaly" in wrapper["issue_types"]

    echo = evaluate_translation_quality(
        "This should not come back unchanged.",
        "This should not come back unchanged.",
        source_lang="en",
        target_lang="ko",
    )
    assert "untranslated" in echo["issue_types"]

    clean = evaluate_translation_quality(
        "그는 방에 들어왔다.",
        "他走進了房間。",
        source_lang="ko",
        target_lang="zh",
    )
    assert clean["issue_types"] == []
    assert clean["confidence"] >= 0.9

    # 2. Word-level truncation + line-break drift
    trunc = evaluate_translation_quality(
        "그녀는 문을 천천히 열고 안으로 들어갔다.",
        "她慢慢打開門走進裡面然後",
        source_lang="ko",
        target_lang="zh",
    )
    assert "truncated" in trunc["issue_types"]

    drift = evaluate_translation_quality(
        "그녀가 조용히 웃었다.",
        "她安靜地\n笑了。",
        source_lang="ko",
        target_lang="zh",
    )
    assert "line_break" in drift["issue_types"]


def test_ai_review_gating_malformed_lines_and_api_apply(client, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from quality.quality_checker import (
        ReviewItem,
        classify_failure_type,
        gate_proposal,
        parse_review_reply,
    )

    # 1. Reply parsing recovers valid JSONL even alongside malformed lines, and rejects ambiguous fragments
    raw = (
        '{"id": "1", "old": "我的手腕", "new": "自己的手腕", "issue": "pronoun", "reason": "敘事為第三人稱"}\n'
        'not json line at all\n'
        '{"id": "2", "old": "他", "new": "她", "issue": "gender", "reason": "ambiguous"}\n'
    )
    props = {p.segment_id: p for p in parse_review_reply(raw, items_by_id={"1": "切薩雷低頭看著我的手腕。", "2": "他看著他。"})}
    assert props["1"].dst == "切薩雷低頭看著自己的手腕。"
    assert props["1"].unplaced == ""
    assert props["2"].unplaced == "他"

    # 2. Safety gate blocks source residue, glossary drop, duplicate translation, and unsupported numbers
    item1 = ReviewItem("1", "체사레는 제 손목을 내려다보았다.", "切薩雷低頭看著我的手腕。")
    assert gate_proposal(props["1"], item1)["accepted"] is True

    item2 = ReviewItem("2", "그녀가 웃었다.", "他看著他。")
    rej_ambig = gate_proposal(props["2"], item2)
    assert rej_ambig["accepted"] is False and rej_ambig["failed"] == ["fragment_not_found"]

    bad_residue = parse_review_reply('{"id": "1", "dst": "체사레 看著自己的手腕。"}', items_by_id={"1": "切薩雷低頭看著我的手腕。"})[0]
    assert gate_proposal(bad_residue, item1)["accepted"] is False

    bad_gl = parse_review_reply('{"id": "1", "dst": "齊薩雷低頭看著自己的手腕。"}', items_by_id={"1": "切薩雷低頭看著我的手腕。"})[0]
    gl_rej = gate_proposal(bad_gl, item1, glossary=[{"src": "체사레", "dst": "切薩雷"}])
    assert gl_rej["accepted"] is False and gl_rej["failed"] == ["glossary_dropped"]

    bad_num = parse_review_reply('{"id": "3", "dst": "來了30個人。"}', items_by_id={"3": "來了三個人。"})[0]
    num_rej = gate_proposal(bad_num, ReviewItem("3", "세 명이 왔다.", "來了三個人。"))
    assert num_rej["accepted"] is False and "number_unsupported" in num_rej["failed"]

    # 3. Failure classification taxonomy matches Transoria rules
    assert classify_failure_type("", "Error code: 429 Too Many Requests")[0] == "rateLimit"
    assert classify_failure_type("", "Request timed out after 30s")[0] == "timeout"
    assert classify_failure_type("", "finish_reason='length'")[0] == "outputLimit"

    # 4. API /ai-review & /ai-review/apply preserve original until user accepts
    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")
    txt_src = tmp_path / "ai_rev.txt"
    txt_out = tmp_path / "ai_rev_translated.txt"
    txt_src.write_text("체사레는 소매를 걷었다.\n체사레는 제 손목을 내려다보았다.", encoding="utf-8")
    txt_out.write_text("切薩雷卷起了袖子。\n切薩雷低頭看著我的手腕。", encoding="utf-8")
    report_path = tmp_path / "ai_rev_translated_quality_report.json"
    items = [
        {"index": 0, "original": "체사레는 소매를 걷었다.", "source_text": "체사레는 소매를 걷었다.", "text": "切薩雷卷起了袖子。", "translated_text": "切薩雷卷起了袖子。", "confidence": 1.0, "issue_types": [], "issues": []},
        {"index": 1, "original": "체사레는 제 손목을 내려다보았다.", "source_text": "체사레는 제 손목을 내려다보았다.", "text": "切薩雷低頭看著我的手腕。", "translated_text": "切薩雷低頭看著我的手腕。", "confidence": 0.75, "issue_types": ["other"], "issues": ["代詞疑似誤用"]},
    ]
    report_path.write_text(json.dumps({"report_version": 4, "english_leak_checked": True, "file_type": "txt", "all_paragraphs": items}, ensure_ascii=False), encoding="utf-8")
    db.create_project(
        project_id="qc_ai_rev",
        user_uid="uid-qc-a",
        filename="ai_rev.txt",
        file_type="txt",
        source_lang="ko",
        target_lang="zh-TW",
        status="completed",
        meta={"file_path": str(txt_src), "result_file": str(txt_out)},
    )

    call_count = {"n": 0}

    class ReviewCompletions:
        def create(self, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise RuntimeError("429 rate limit")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"id": "1", "old": "我的手腕", "new": "自己的手腕", "issue": "pronoun", "reason": "第三人稱敘事"}'))],
                usage=SimpleNamespace(total_tokens=55),
            )

    monkeypatch.setattr("openai.OpenAI", lambda **_kw: SimpleNamespace(base_url="https://api.deepseek.com", chat=SimpleNamespace(completions=ReviewCompletions())))
    monkeypatch.setattr("time.sleep", lambda *_a: None)

    rev_resp = client.post(
        "/api/quality-report/qc_ai_rev/ai-review",
        headers={"Authorization": "Bearer token-qc-a", "X-User-API-Key": "sk-test-qc"},
        json={"indices": [1]},
    )
    assert rev_resp.status_code == 200
    rev_body = rev_resp.get_json()
    assert call_count["n"] == 2  # recovered on 429 retry
    assert len(rev_body["suggestions"]) == 1
    assert rev_body["suggestions"][0]["suggested_dst"] == "切薩雷低頭看著自己的手腕。"
    # Original output file must NOT be mutated before explicit apply!
    assert "我的手腕" in txt_out.read_text(encoding="utf-8")

    apply_resp = client.post(
        "/api/quality-report/qc_ai_rev/ai-review/apply",
        headers={"Authorization": "Bearer token-qc-a"},
        json={"action": "accept", "indices": [1]},
    )
    assert apply_resp.status_code == 200
    assert apply_resp.get_json()["applied_count"] == 1
    assert "自己的手腕" in txt_out.read_text(encoding="utf-8")


def test_smart_translator_inline_boundary_and_recovery_guard():
    from types import SimpleNamespace
    from quality.smart_translator import SmartTranslator

    translator = SmartTranslator(client=SimpleNamespace(), model="fake", glossary_dict={})
    chunk = [{"index": 0, "text": "First\nemphasis\nending.", "inline_slot_count": 3}]
    translated = [{"index": 0, "text": "前面強調詞結尾。", "issues": [], "issue_types": [], "confidence": 1.0}]
    failed = translator._check_quality(chunk, translated)
    assert failed == [0]
    assert "inline_boundary" in translated[0]["issue_types"]
    assert translated[0]["confidence"] <= 0.55

    # Recovery must not overwrite an existing usable candidate when retry fails alignment
    translator._translate_chunk = lambda *_a, **_kw: [{"index": 0, "text": "", "issues": ["批次對齊失敗"], "confidence": 0.0}]
    kept = translator._retry_failed_items(chunk, translated, [0], [])
    assert kept[0]["text"] == "前面強調詞結尾。"


def test_epub_parser_skips_xml_declaration_doctype_and_matches_quality_nodes(tmp_path):
    import zipfile
    from epub.enhanced_epub_parser import EnhancedEPUBParser
    from quality.epub_quality_report import _extract_epub_nodes

    epub_src = tmp_path / "xhtml11.epub"
    epub_out = tmp_path / "xhtml11_translated.epub"
    xhtml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n'
        '<html xmlns="http://www.w3.org/1999/xhtml">\n'
        '<head><title>원본 제목</title></head>\n'
        '<body>\n'
        '  <p>첫 번째 문장입니다.</p>\n'
        '  <p>두 번째 문장입니다.</p>\n'
        '</body>\n'
        '</html>\n'
    )
    with zipfile.ZipFile(epub_src, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr("OEBPS/content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0"><manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine></package>')
        zf.writestr("OEBPS/ch1.xhtml", xhtml)

    parser = EnhancedEPUBParser()
    extracted = parser.extract_text_from_epub(str(epub_src))
    qc_nodes = _extract_epub_nodes(str(epub_src))

    assert [n["text"] for n in extracted] == ["첫 번째 문장입니다.", "두 번째 문장입니다."]
    assert [n["text"] for n in qc_nodes] == [n["text"] for n in extracted]
    assert [n["index"] for n in extracted] == [n["node_index"] for n in qc_nodes]

    parser.translate_epub(
        str(epub_src),
        {
            "OEBPS/ch1.xhtml": [
                {"index": 0, "original": "첫 번째 문장입니다.", "text": "第一句譯文。"},
                {"index": 1, "original": "두 번째 문장입니다.", "text": "第二句譯文。"},
            ]
        },
        str(epub_out),
    )

    with zipfile.ZipFile(epub_out, "r") as zf:
        out_html = zf.read("OEBPS/ch1.xhtml").decode("utf-8")
    assert '<?xml version="1.0" encoding="utf-8"?>' in out_html
    assert '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">' in out_html
    assert "「1.0」" not in out_html
    assert "「utf-8」" not in out_html
    assert "第一句譯文。" in out_html
    assert "第二句譯文。" in out_html


def test_epub_batch_translation_halves_on_count_mismatch_and_adjacent_duplicate():
    from types import SimpleNamespace
    from epub.translator import _translate_batch_with_status

    calls = []

    class MismatchThenCleanCompletions:
        def create(self, **kwargs):
            usr = kwargs["messages"][-1]["content"]
            calls.append(usr)
            items = json.loads(usr.split("[Translate Paragraphs]\n")[1].split("\n\nReturn ONLY")[0])
            if len(items) == 2:
                # Simulate LLM returning 3 items (translating [Context] + 2 items) -> must NOT shift or accept!
                out = ["前文錯誤翻譯。", "翻譯A。", "翻譯B。"]
            elif "첫 번째" in items[0]:
                # On solo retry with context, first attempt simulates context bleed (2 items), second without context cleanly gives 1
                out = ["前文翻譯。", "這才是第一句正譯。"] if "[Context" in usr else ["這才是第一句正譯。"]
            else:
                out = ["這才是第二句正譯。"]
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(out, ensure_ascii=False)))]
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=MismatchThenCleanCompletions()))
    translated, err, retried = _translate_batch_with_status(
        fake_client,
        "fake-model",
        ["첫 번째 완전히 다른 원문입니다.", "두 번째로 완전히 다른 문장입니다."],
        {},
        context_texts=["이전 배치의 마지막 문장입니다."],
    )
    assert err is None
    assert translated == ["這才是第一句正譯。", "這才是第二句正譯。"]
    assert retried >= 1
    assert len(calls) >= 3


def test_quality_report_flags_adjacent_duplicate_when_source_differs():
    from quality.epub_quality_report import build_quality_report_v2

    rep = build_quality_report_v2(
        [
            {
                "index": 0,
                "chapter_href": "OEBPS/ch1.xhtml",
                "source_text": "아침에 일어나 창문을 열었다.",
                "translated_text": "早上醒來打開了窗戶，陽光照進房間。",
            },
            {
                "index": 1,
                "chapter_href": "OEBPS/ch1.xhtml",
                "source_text": "갑자기 마법사가 문을 두드렸다.",
                "translated_text": "早上醒來打開了窗戶，陽光照進房間。",
            },
        ],
        rescore=True,
    )
    p1 = rep["all_paragraphs"][1]
    assert "anomaly" in p1["issue_types"]
    assert any("高度相似" in msg for msg in p1["issues"])
    assert p1["confidence"] <= 0.35


def test_rescan_and_zero_token_repair_epub_endpoints(client, tmp_path):
    import zipfile

    db.upsert_user("uid-qc-a", "qca@example.com", "QC User A", "password")

    # 1. Rescan stale v4 TXT report with adjacent near-duplicate translation & preserved dismissed flag
    src_txt = tmp_path / "rescan.txt"
    out_txt = tmp_path / "rescan_translated.txt"
    src_txt.write_text("문장 0\n\n문장 1", encoding="utf-8")
    out_txt.write_text("譯文 0\n\n譯文 1", encoding="utf-8")
    stale_v4 = {
        "report_version": 4,
        "english_leak_checked": True,
        "file_type": "txt",
        "all_paragraphs": [
            {
                "index": 0,
                "original": "아침에 일어나 창문을 열었다.",
                "source_text": "아침에 일어나 창문을 열었다.",
                "text": "早上醒來打開了窗戶，陽光照進房間。",
                "translated_text": "早上醒來打開了窗戶，陽光照進房間。",
                "confidence": 1.0,
                "issue_types": [],
                "issues": [],
                "dismissed": True,
            },
            {
                "index": 1,
                "original": "갑자기 마법사가 문을 두드렸다.",
                "source_text": "갑자기 마법사가 문을 두드렸다.",
                "text": "早上醒來打開了窗戶，陽光照進房間。",
                "translated_text": "早上醒來打開了窗戶，陽光照進房間。",
                "confidence": 1.0,
                "issue_types": [],
                "issues": [],
            },
        ],
    }
    (tmp_path / "rescan_translated_quality_report.json").write_text(json.dumps(stale_v4, ensure_ascii=False), encoding="utf-8")
    db.create_project(
        project_id="qc_rescan_txt",
        user_uid="uid-qc-a",
        filename="rescan.txt",
        file_type="txt",
        status="completed",
        meta={"file_path": str(src_txt), "result_file": str(out_txt)},
    )
    res_resp = client.post("/api/quality-report/qc_rescan_txt/rescan", headers={"Authorization": "Bearer token-qc-a"})
    assert res_resp.status_code == 200
    assert res_resp.get_json()["summary"]["problem_count"] == 1
    rep_after = client.get("/api/quality-report/qc_rescan_txt?mode=all", headers={"Authorization": "Bearer token-qc-a"}).get_json()["report"]["all_paragraphs"]
    assert rep_after[0]["dismissed"] is True
    assert "anomaly" in rep_after[1]["issue_types"]

    # 2. Repair broken EPUB (had <?xml version= 「1.0」...> & offset chunk_idx in DB) with 0 API calls
    src_epub = tmp_path / "broken_book.epub"
    out_epub = tmp_path / "broken_book_translated.epub"
    clean_xhtml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n'
        '<html xmlns="http://www.w3.org/1999/xhtml">\n'
        '<head><title>1장</title></head>\n'
        '<body>\n'
        '  <p>첫 번째 문장입니다.</p>\n'
        '  <p>두 번째 문장입니다.</p>\n'
        '</body>\n'
        '</html>\n'
    )
    broken_xhtml = (
        '<?xml version= 「1.0」 encoding= 「utf-8」?>\n'
        '<!DOCTYPE html PUBLIC 「-//W3C//DTD XHTML 1.1//EN」 「http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd」>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml">\n'
        '<head><title>第一章</title></head>\n'
        '<body>\n'
        '  <p>第一句已存譯文。</p>\n'
        '  <p>第二句已存譯文。</p>\n'
        '</body>\n'
        '</html>\n'
    )
    for ep, content in ((src_epub, clean_xhtml), (out_epub, broken_xhtml)):
        with zipfile.ZipFile(ep, "w") as zf:
            zf.writestr("mimetype", "application/epub+zip")
            zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
            zf.writestr("OEBPS/content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0"><manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine></package>')
            zf.writestr("OEBPS/ch1.xhtml", content)

    db.create_project(
        project_id="qc_repair_ep",
        user_uid="uid-qc-a",
        filename="broken_book.epub",
        file_type="epub",
        status="completed",
        meta={"file_path": str(src_epub), "result_file": str(out_epub)},
    )
    db.upsert_chunks_batch("qc_repair_ep", [
        {"chapter_idx": 0, "chunk_idx": 0, "source_text": 'xml version="1.0" encoding="utf-8"?', "translated_text": '<?xml version= 「1.0」 encoding= 「utf-8」?>', "status": "completed", "source_hash": db.compute_source_hash('xml version="1.0" encoding="utf-8"?')},
        {"chapter_idx": 0, "chunk_idx": 3, "source_text": "첫 번째 문장입니다.", "translated_text": "第一句已存譯文。", "status": "completed", "source_hash": db.compute_source_hash("첫 번째 문장입니다.")},
        {"chapter_idx": 0, "chunk_idx": 4, "source_text": "두 번째 문장입니다.", "translated_text": "第二句已存譯文。", "status": "completed", "source_hash": db.compute_source_hash("두 번째 문장입니다.")},
    ], user_uid="uid-qc-a")

    repair_resp = client.post("/api/quality-report/qc_repair_ep/repair-epub", headers={"Authorization": "Bearer token-qc-a"})
    assert repair_resp.status_code == 200
    rbody = repair_resp.get_json()
    assert rbody["repaired_nodes"] == 2
    assert rbody["matched_translations"] == 2

    with zipfile.ZipFile(out_epub, "r") as zf:
        fixed_html = zf.read("OEBPS/ch1.xhtml").decode("utf-8")
    assert '<?xml version="1.0" encoding="utf-8"?>' in fixed_html
    assert '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">' in fixed_html
    assert "「1.0」" not in fixed_html
    assert "第一句已存譯文。" in fixed_html
    assert "第二句已存譯文。" in fixed_html


def test_person_glossary_filter_and_skip_single_char_person_names():
    from quality.epub_quality_report import build_quality_report_v2, evaluate_translation_quality

    glossary = [
        {"src": "한", "dst": "韓", "category": "男性人名"},
        {"src": "케이", "dst": "K", "category": "人名"},
        {"src": "이해든", "dst": "李海燈", "category": "男性人名"},
        {"src": "마법탑", "dst": "魔法塔", "category": "場所"},
        {"src": "기", "dst": "氣", "category": "專有名詞"},
    ]

    # Single-char person names ("한"->"韓", "케이"->"K") must NOT trigger glossary mismatch
    ev_single_person = evaluate_translation_quality(
        "한 번만 케이가 웃었다.",
        "凱伊只笑了一次。",
        glossary=glossary,
    )
    assert "glossary" not in ev_single_person["issue_types"]
    assert ev_single_person["glossary_person"] is False

    # Non-person 1-char term ("기"->"氣") is still checked
    ev_single_non_person = evaluate_translation_quality(
        "몸속의 기가 흘렀다.",
        "體內的能量流動著。",
        glossary=glossary,
    )
    assert "glossary" in ev_single_non_person["issue_types"]
    assert ev_single_non_person["glossary_person"] is False

    # Multi-char person name mismatch sets glossary_person=True
    ev_person = evaluate_translation_quality(
        "이해든은 조용히 문밖으로 나갔다.",
        "李海登靜靜地走出門外。",
        glossary=glossary,
    )
    assert "glossary" in ev_person["issue_types"]
    assert ev_person["glossary_person"] is True

    # Non-person mismatch does NOT set glossary_person=True
    ev_place = evaluate_translation_quality(
        "그는 마법탑으로 향했다.",
        "他朝著法師塔前進。",
        glossary=glossary,
    )
    assert "glossary" in ev_place["issue_types"]
    assert ev_place["glossary_person"] is False

    # Summary tracks both total glossary_count and glossary_person_count
    report = build_quality_report_v2(
        [
            {"index": 0, "source_text": "한 번만 케이가 웃었다.", "translated_text": "凱伊只笑了一次。"},
            {"index": 1, "source_text": "이해든은 조용히 나갔다.", "translated_text": "李海登靜靜地出去了。"},
            {"index": 2, "source_text": "그는 마법탑으로 갔다.", "translated_text": "他去了法師塔。"},
        ],
        glossary=glossary,
        rescore=True,
    )
    assert report["summary"]["glossary_count"] == 2
    assert report["summary"]["glossary_person_count"] == 1
    person_probs = [p for p in report["low_quality_paragraphs"] if p.get("glossary_person")]
    assert len(person_probs) == 1
    assert person_probs[0]["index"] == 1

    frontend_dir = BACKEND_DIR.parent / "frontend"
    qc_html = (frontend_dir / "quality_checker.html").read_text(encoding="utf-8")
    assert 'id="glossaryPersonOnlyCheckbox"' in qc_html
    assert 'id="countGlossaryPerson"' in qc_html
    qc_js = (frontend_dir / "quality_checker.js").read_text(encoding="utf-8")
    assert "onGlossaryPersonOnlyChange" in qc_js
    assert "_isSingleCharPersonGlossaryEntry" in qc_js


def test_untranslated_false_positive_whitelist_and_suspected_separation():
    from quality.epub_quality_report import build_quality_report_v2, evaluate_translation_quality

    # Strictly whitelisted items never trigger untranslated / anomaly / missed counts
    for sample in (
        "ISBN 978-89-12345-67-8",
        "https://example.com/novel/123",
        "contact@ktale.example.com",
        "010-1234-5678",
        "BL",
    ):
        ev = evaluate_translation_quality(sample, sample, source_lang="ko", target_lang="zh")
        assert ev["is_valid"] is True
        assert ev["issue_types"] == []
        assert ev["confidence_score"] == 100

    # Isolated jamo laugh / short onomatopoeia / short ASCII label -> false_positive_suspect (does NOT inflate missed_count)
    ev_jamo = evaluate_translation_quality("ㅋㅋㅋ", "ㅋㅋㅋ", source_lang="ko", target_lang="zh")
    assert ev_jamo["issue_types"] == ["false_positive_suspect"]

    ev_sfx = evaluate_translation_quality("아아아", "아아아", source_lang="ko", target_lang="zh")
    assert ev_sfx["issue_types"] == ["false_positive_suspect"]

    ev_label = evaluate_translation_quality("Chapter 1", "Chapter 1", source_lang="ko", target_lang="zh")
    assert ev_label["issue_types"] == ["false_positive_suspect"]

    # Real untranslated Korean prose still flags untranslated
    ev_real = evaluate_translation_quality("그녀는 조용히 문을 닫았다.", "그녀는 조용히 문을 닫았다.", source_lang="ko", target_lang="zh")
    assert "untranslated" in ev_real["issue_types"]

    # Report containing only whitelisted + suspected false positives has genuine missed_count == 0
    rep = build_quality_report_v2(
        [
            {"index": 0, "source_text": "ISBN 978-89-12345-67-8", "translated_text": "ISBN 978-89-12345-67-8"},
            {"index": 1, "source_text": "BL", "translated_text": "BL"},
            {"index": 2, "source_text": "ㅋㅋㅋ", "translated_text": "ㅋㅋㅋ"},
            {"index": 3, "source_text": "그는 웃었다.", "translated_text": "他笑了。"},
        ],
        rescore=True,
    )
    assert rep["summary"]["missed_count"] == 0
    assert rep["summary"]["untranslated_count"] == 0
    assert rep["summary"]["problem_count"] == 0
    assert rep["summary"]["suspected_false_positive_count"] == 1




