"""Tests for token/latency optimizations in SmartTranslator, smart_translator_txt, and app_new."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet


TEST_FERNET_KEY = Fernet.generate_key().decode("utf-8")
os.environ.setdefault("DATA_ENCRYPTION_KEY", TEST_FERNET_KEY)

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import _paths  # noqa: E402, F401
import app_new  # noqa: E402
import db  # noqa: E402
from smart_translator import STAGE3_SYSTEM_PROMPT, SmartTranslator  # noqa: E402


def _make_fake_client(capture_list, status_sequence=None):
    calls = {"n": 0}

    class _FakeCompletions:
        def create(self, **kwargs):
            calls["n"] += 1
            capture_list.append(kwargs)
            if status_sequence and calls["n"] <= len(status_sequence):
                code = status_sequence[calls["n"] - 1]
                if code:
                    err = RuntimeError(f"HTTP {code}")
                    err.status_code = code
                    err.response = SimpleNamespace(status_code=code, headers={"Retry-After": "0.01"})
                    raise err

            user_msg = kwargs["messages"][-1]["content"]
            out_lines = []
            for raw in user_msg.splitlines():
                raw = raw.strip()
                if raw.startswith("{"):
                    try:
                        obj = json.loads(raw)
                    except Exception:
                        continue
                    if "index" in obj:
                        idx = obj["index"]
                        src_text = obj.get("text", "")
                        target_len = max(6, int(len(src_text) * 0.8))
                        filler = ("譯文內容流暢自然" * ((target_len // 8) + 2))[: max(4, target_len - 1)]
                        translated_text = filler + ("。" if src_text.endswith((".", "。", "!", "?")) else "")
                        out_lines.append(
                            json.dumps({"index": idx, "text": translated_text}, ensure_ascii=False)
                        )
                    elif len(obj) == 1:
                        k, src_text = next(iter(obj.items()))
                        target_len = max(6, int(len(str(src_text)) * 0.8))
                        filler = ("譯文內容流暢自然" * ((target_len // 8) + 2))[: max(4, target_len - 1)]
                        translated_text = filler + ("。" if str(src_text).endswith((".", "。", "!", "?")) else "")
                        out_lines.append(
                            json.dumps({k: translated_text}, ensure_ascii=False, separators=(",", ":"))
                        )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="\n".join(out_lines)))],
                usage=SimpleNamespace(total_tokens=42),
            )

    return SimpleNamespace(
        base_url="https://api.deepseek.com",
        chat=SimpleNamespace(completions=_FakeCompletions()),
    )


def test_per_batch_glossary_filtering_and_omission_when_no_match():
    captured = []
    client = _make_fake_client(captured)
    translator = SmartTranslator(
        client=client,
        model="deepseek-chat",
        glossary_dict={
            "강태풍": "姜泰風",
            "Elena": "艾琳娜",
            "UnusedTerm": "不會出現的詞",
        },
        glossary_notes={"강태풍": "主角", "UnusedTerm": ""},
        chunk_size=1,
        use_adaptive_chunking=False,
    )

    paragraphs = [
        {"index": 0, "text": "강태풍과 elena가 등장했다."},  # Matches Korean + case-insensitive Latin
        {"index": 1, "text": "아무 이름도 없는 평범한 문장입니다."},  # Matches zero terms
    ]
    results = translator.translate_paragraphs(paragraphs)

    assert len(results) == 2
    assert len(captured) == 2

    user_0 = next(req["messages"][-1]["content"] for req in captured if "elena" in req["messages"][-1]["content"].lower())
    assert "[Glossary]" in user_0
    assert "강태풍 -> 姜泰風（主角）" in user_0
    assert "Elena -> 艾琳娜" in user_0
    assert "UnusedTerm" not in user_0

    user_1 = next(req["messages"][-1]["content"] for req in captured if "평범한 문장" in req["messages"][-1]["content"])
    assert "[Glossary]" not in user_1
    assert "UnusedTerm" not in user_1


def test_system_prompt_identical_across_all_batches():
    captured = []
    client = _make_fake_client(captured)
    translator = SmartTranslator(
        client=client,
        model="deepseek-chat",
        glossary_dict={"강태풍": "姜泰風"},
        custom_prompt="請使用台灣繁體小說用語。",
        chunk_size=1,
        use_adaptive_chunking=False,
    )

    paragraphs = [
        {"index": 0, "text": "강태풍은 웃었다."},
        {"index": 1, "text": "그는 문을 닫았다."},
        {"index": 2, "text": "밤이 깊어갔다."},
    ]
    translator.translate_paragraphs(paragraphs)

    system_prompts = [req["messages"][0]["content"] for req in captured]
    assert len(system_prompts) == 3
    assert system_prompts[0] == STAGE3_SYSTEM_PROMPT
    assert len(set(system_prompts)) == 1


def test_character_ceiling_splits_oversized_batches_preserving_order_and_stop_resume():
    captured = []
    client = _make_fake_client(captured)
    translator = SmartTranslator(
        client=client,
        model="deepseek-chat",
        glossary_dict={},
        chunk_size=15,
        use_adaptive_chunking=False,
        max_batch_chars=1800,
    )

    # 8 paragraphs x 700 chars = 5600 chars -> must split cleanly into multiple <=1800-char batches
    paragraphs = [
        {"index": i, "text": f"제{i}문단 " + ("가" * 695)}
        for i in range(8)
    ]

    stop_after_two = {"calls": 0}

    class _CountingClient:
        def __init__(self, inner):
            self.base_url = inner.base_url
            self.chat = self
            self.completions = self
            self._inner = inner

        def create(self, **kwargs):
            stop_after_two["calls"] += 1
            return self._inner.chat.completions.create(**kwargs)

    wrapped = _CountingClient(client)
    translator.client = wrapped

    # Run full first to verify batch char ceiling + ordering
    checkpoint = {}
    all_res = translator.translate_paragraphs(paragraphs, checkpoint_out=checkpoint)
    assert [r["index"] for r in all_res] == list(range(8))
    assert len(captured) >= 4
    for req in captured:
        user_msg = req["messages"][-1]["content"]
        batch_texts = []
        for line in user_msg.splitlines():
            line = line.strip()
            if line.startswith("{"):
                obj = json.loads(line)
                batch_texts.append(obj["text"] if "index" in obj else next(iter(obj.values())))
        batch_chars = sum(len(str(t)) for t in batch_texts)
        assert batch_chars <= 1800 or len(batch_texts) == 1

    # Now stop mid-way after 2 batches and resume via checkpoint without duplicating earlier batches
    captured_stop = []
    stop_calls = {"n": 0}
    partial_cp = {}
    t_stop = SmartTranslator(
        client=_make_fake_client(captured_stop),
        model="deepseek-chat",
        glossary_dict={},
        chunk_size=15,
        use_adaptive_chunking=False,
        max_workers=1,
        max_batch_chars=1800,
    )

    def should_stop():
        return len(captured_stop) >= 2

    partial = t_stop.translate_paragraphs(
        paragraphs,
        should_stop=should_stop,
        checkpoint_out=partial_cp,
    )
    assert t_stop.stopped is True
    assert len(captured_stop) == 2
    assert len(partial) < 8

    captured_resume = []
    t_resume = SmartTranslator(
        client=_make_fake_client(captured_resume),
        model="deepseek-chat",
        glossary_dict={},
        chunk_size=15,
        use_adaptive_chunking=False,
        max_workers=1,
        max_batch_chars=1800,
    )
    resumed = t_resume.translate_paragraphs(
        paragraphs,
        initial_results=list(partial_cp["completed_paragraphs"].values()),
    )
    assert [r["index"] for r in resumed] == list(range(8))
    assert len(captured_stop) + len(captured_resume) == len(captured)


def test_429_backoff_clamping_and_sqlite_wal_pragmas(tmp_path):
    # Verify 429 retry succeeds cleanly
    captured = []
    client = _make_fake_client(captured, status_sequence=[429])
    translator = SmartTranslator(
        client=client,
        model="deepseek-chat",
        glossary_dict={},
        chunk_size=1,
        use_adaptive_chunking=False,
        max_workers=100,
    )
    assert translator.max_workers == 100
    assert SmartTranslator(
        client=client,
        model="deepseek-chat",
        glossary_dict={},
        max_workers=-5,
    ).max_workers == 1

    import smart_translator_txt
    assert smart_translator_txt._clamp_workers(100) == 100
    assert smart_translator_txt._clamp_workers(-5) == 1

    res = translator.translate_paragraphs([{"index": 0, "text": "테스트 문장입니다."}])
    assert len(res) == 1
    assert res[0]["confidence"] > 0
    assert len(captured) == 2


def test_high_concurrency_batch_db_flush_no_sqlite_lock(tmp_path):
    import threading
    import time

    test_db = str(tmp_path / "perf_wal.db")
    db.init_db(test_db)
    db.upsert_user("uid-perf", "perf@example.com", "Perf User", "password", db_path=test_db)
    db.create_project(
        project_id="perf_conc_120",
        user_uid="uid-perf",
        filename="perf_novel.txt",
        file_type="txt",
        source_lang="ko",
        target_lang="zh-HK",
        status="processing",
        db_path=test_db,
    )

    # Verify WAL + busy_timeout=10000 and lifted concurrency caps (up to 900)
    with db.get_connection(test_db) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000

    import app_state
    assert app_state.clamp_concurrency(500) == 500
    assert app_state.clamp_concurrency(1500) == 900

    pool_client = app_state._get_shared_http_client(500)
    assert pool_client._transport._pool._max_connections >= 500

    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0

    class _SlowParallelCompletions:
        def create(self, **kwargs):
            nonlocal in_flight, max_in_flight
            with lock:
                in_flight += 1
                if in_flight > max_in_flight:
                    max_in_flight = in_flight
            try:
                time.sleep(0.05)
                user_msg = kwargs["messages"][-1]["content"]
                out_lines = []
                for raw in user_msg.splitlines():
                    raw = raw.strip()
                    if raw.startswith("{"):
                        obj = json.loads(raw)
                        if "index" in obj:
                            idx = obj["index"]
                            out_lines.append(json.dumps({"index": idx, "text": f"高並發譯文第 {idx} 段。"}, ensure_ascii=False))
                        elif len(obj) == 1:
                            import re as _re
                            k, src_t = next(iter(obj.items()))
                            m = _re.search(r"(\d+)", str(src_t))
                            g_idx = m.group(1) if m else k
                            out_lines.append(json.dumps({k: f"高並發譯文第 {g_idx} 段。"}, ensure_ascii=False, separators=(",", ":")))
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="\n".join(out_lines)))],
                    usage=SimpleNamespace(total_tokens=12),
                )
            finally:
                with lock:
                    in_flight -= 1

    fake_client = SimpleNamespace(
        base_url="https://api.deepseek.com",
        chat=SimpleNamespace(completions=_SlowParallelCompletions()),
    )

    translator = SmartTranslator(
        client=fake_client,
        model="deepseek-chat",
        glossary_dict={},
        chunk_size=1,
        use_adaptive_chunking=False,
        max_workers=500,
    )
    assert translator.max_workers == 500

    paragraphs = [{"index": i, "text": f"원문 문장 {i} 입니다."} for i in range(120)]
    t0 = time.monotonic()
    results = translator.translate_paragraphs(
        paragraphs,
        project_id="perf_conc_120",
        user_uid="uid-perf",
        db_path=test_db,
    )
    elapsed = time.monotonic() - t0

    assert len(results) == 120
    assert [r["index"] for r in results] == list(range(120))
    assert max_in_flight >= 20
    assert elapsed < 3.0  # Sequential 120 * 0.05s would take >= 6.0s

    saved_chunks = db.get_chunks("perf_conc_120", user_uid="uid-perf", db_path=test_db)
    assert len(saved_chunks) == 120
    assert all(c["status"] == "completed" for c in saved_chunks)
    assert saved_chunks[0]["translated_text"] == "高並發譯文第 0 段。"
    assert saved_chunks[119]["translated_text"] == "高並發譯文第 119 段。"

    # Verify SQLite connection opened through db.get_connection has WAL + NORMAL + 10000ms busy_timeout
    db_file = str(tmp_path / "wal_check.db")
    with db.get_connection(db_file) as conn:
        journal = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        sync = conn.execute("PRAGMA synchronous;").fetchone()[0]
        timeout = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
    assert str(journal).lower() == "wal"
    assert int(sync) == 1  # NORMAL == 1
    assert int(timeout) == 10000


def test_stage04_retry_failed_endpoint_patches_epub_and_clears_error_logs(tmp_path, monkeypatch):
    import time
    import zipfile
    import app_state
    import auth

    test_db = str(tmp_path / "retry_epub.db")
    monkeypatch.setenv("DB_PATH", test_db)
    monkeypatch.setenv("ALLOW_SERVER_KEY_FOR_AUTH_USERS", "false")
    db.init_db(test_db)
    monkeypatch.setattr(auth, "is_auth_enabled", lambda: True)
    monkeypatch.setattr(
        auth.firebase_auth,
        "verify_id_token",
        lambda _tok: {"uid": "uid-retry", "email": "retry@example.com", "name": "Retry User", "firebase": {"sign_in_provider": "password"}},
    )

    # Create minimal valid EPUB
    src_epub = tmp_path / "book.epub"
    out_epub = tmp_path / "book_translated.epub"
    xhtml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        '<p>第一段已完成。</p>'
        '<p>실패한 문장입니다.</p>'
        '</body></html>'
    )
    for ep in (src_epub, out_epub):
        with zipfile.ZipFile(ep, "w") as zf:
            zf.writestr("mimetype", "application/epub+zip")
            zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
            zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0"><manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine></package>')
            zf.writestr("ch1.xhtml", xhtml)

    db.upsert_user("uid-retry", "retry@example.com", "Retry User", "password")

    task_id = "epub_retry_task_1"
    db.create_project(
        project_id=task_id,
        user_uid="uid-retry",
        filename="book.epub",
        file_type="epub",
        status="completed",
        meta={"file_path": str(src_epub), "result_file": str(out_epub)},
    )
    app_state.tasks[task_id] = {
        "stage": "translate",
        "user_uid": "uid-retry",
        "project_id": task_id,
        "status": "completed",
        "file_path": str(src_epub),
        "file_type": "epub",
        "result_file": str(out_epub),
        "stats": {
            "total_paragraphs": 2,
            "translated": 1,
            "retried": 0,
            "failed": 1,
            "error_logs": [{"index": 1, "label": "ch1.xhtml #2", "reason": "HTTP 429"}],
            "failed_nodes": [{"index": 1, "file": "ch1.xhtml", "type": "p", "original": "실패한 문장입니다.", "reason": "HTTP 429"}],
        },
        "params": {"file_path": str(src_epub), "file_type": "epub", "glossary": [], "max_workers": 2, "batch_size": 5},
    }

    class FakeCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(["重譯成功之句。"], ensure_ascii=False)))]
            )

    monkeypatch.setattr("openai.OpenAI", lambda **_kw: SimpleNamespace(base_url="https://api.deepseek.com", chat=SimpleNamespace(completions=FakeCompletions())))

    client = app_new.app.test_client()
    resp = client.post(
        f"/api/tasks/{task_id}/retry-failed",
        headers={"Authorization": "Bearer tok", "X-User-API-Key": "sk-test-retry"},
        json={},
    )
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["retry_count"] == 1

    for _ in range(40):
        st = client.get(f"/api/progress/{task_id}", headers={"Authorization": "Bearer tok"}).get_json()
        if st["status"] in ("completed", "error"):
            break
        time.sleep(0.05)

    assert st["status"] == "completed"
    assert st["stats"]["failed"] == 0
    assert st["stats"]["error_logs"] == []
    with zipfile.ZipFile(out_epub, "r") as zf:
        patched = zf.read("ch1.xhtml").decode("utf-8")
    assert "重譯成功之句。" in patched
    assert "第一段已完成。" in patched


def test_epub_streaming_stop_preserves_progress_and_filters_glossary(tmp_path, monkeypatch):
    import zipfile
    import openai
    from translator import _build_batch_prompt, translate_epub_streaming

    # 1. _build_batch_prompt filters glossary_dict to only terms present in texts
    prompt = _build_batch_prompt(
        ["강태호가 검을 뽑았다."],
        {"강태호": "姜泰浩", "백련문": "白蓮門"},
    )
    assert "강태호 -> 姜泰浩" in prompt
    assert "백련문" not in prompt

    # 2. EPUB stop preserves completed batches in SQLite/checkpoint and resume skips them
    test_db = str(tmp_path / "epub_resume.db")
    db.init_db(test_db)
    db.upsert_user("uid-epub-res", "ep@example.com", "EP User", "password", db_path=test_db)
    db.create_project(
        project_id="ep_res_1",
        user_uid="uid-epub-res",
        filename="res.epub",
        file_type="epub",
        status="processing",
        db_path=test_db,
    )

    src_epub = tmp_path / "res.epub"
    xhtml = (
        '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        '<p>첫 번째 문장입니다.</p>'
        '<p>두 번째 문장입니다.</p>'
        '<p>세 번째 문장입니다.</p>'
        '</body></html>'
    )
    with zipfile.ZipFile(src_epub, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0"><manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine></package>')
        zf.writestr("ch1.xhtml", xhtml)

    calls = []
    sys_calls = []
    stop_flag = {"stop": False}

    class FakeAsyncCompletions:
        async def create(self, **kwargs):
            sys_msg = kwargs["messages"][0]["content"]
            msg = kwargs["messages"][-1]["content"]
            assert kwargs["messages"][0]["role"] == "system"
            assert kwargs["messages"][-1]["role"] == "user"
            sys_calls.append(sys_msg)
            calls.append(msg)
            target_part = msg.split("[Translate Paragraphs]")[-1]
            if "첫 번째" in target_part:
                stop_flag["stop"] = True
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(["第一句譯文。"], ensure_ascii=False)))])
            if "두 번째" in target_part:
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(["第二句譯文。"], ensure_ascii=False)))])
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(["第三句譯文。"], ensure_ascii=False)))])

    class FakeAsyncClient:
        def __init__(self, **_kw):
            self.chat = SimpleNamespace(completions=FakeAsyncCompletions())

        async def close(self):
            pass

    monkeypatch.setattr(openai, "AsyncOpenAI", FakeAsyncClient)

    ckpt = {}
    out_path = translate_epub_streaming(
        str(src_epub),
        [],
        "sk-test",
        max_workers=1,
        batch_size=1,
        should_stop=lambda: stop_flag["stop"],
        checkpoint_out=ckpt,
        project_id="ep_res_1",
        user_uid="uid-epub-res",
        db_path=test_db,
    )
    assert len(calls) == 1
    assert len(ckpt["completed_paragraphs"]) == 1

    # Resume using ONLY SQLite cache (empty in-memory checkpoint) -> must skip node 0!
    calls.clear()
    sys_calls.clear()
    stop_flag["stop"] = False
    fresh_ckpt = {}
    res_events = []
    translate_epub_streaming(
        str(src_epub),
        [{"src": "두 번째", "dst": "第二", "info": "專有名詞", "sibling_note": "序數"}],
        "sk-test",
        callback=res_events.append,
        max_workers=1,
        batch_size=1,
        custom_prompt="保持古風文體。",
        output_language="zh-TW",
        should_stop=lambda: False,
        checkpoint_out=fresh_ckpt,
        project_id="ep_res_1",
        user_uid="uid-epub-res",
        db_path=test_db,
    )
    assert len(calls) == 2
    assert len(sys_calls) == 2 and sys_calls[0] == sys_calls[1]  # Identical static system prompt for Context Cache
    assert "台灣" in sys_calls[0] and "保持古風文體。" in sys_calls[0]
    assert "[Context - for reference only, do not translate]" in calls[0]
    assert "첫 번째 문장입니다." in calls[0]  # Preceding context included for node 1
    assert "두 번째 -> 第二(序數)（專有名詞）" in calls[0]
    assert "두 번째 ->" not in calls[1]  # Dynamic glossary omitted when absent in node 2
    assert not any("첫 번째" in c.split("[Translate Paragraphs]")[-1] for c in calls)
    with zipfile.ZipFile(out_path, "r") as zf:
        final_html = zf.read("ch1.xhtml").decode("utf-8")
    assert "第一句譯文。" in final_html
    assert "第二句譯文。" in final_html
    assert "第三句譯文。" in final_html

    # 3. Verify max_batch_chars adaptive splitting in EPUB streaming
    calls.clear()
    sys_calls.clear()
    long_epub = tmp_path / "long_chars.epub"
    long_text = "가" * 150
    long_xhtml = (
        '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        f'<p>{long_text} A</p><p>{long_text} B</p><p>{long_text} C</p>'
        '</body></html>'
    )
    with zipfile.ZipFile(long_epub, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0"><manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine></package>')
        zf.writestr("ch1.xhtml", long_xhtml)

    class LongBatchCompletions:
        async def create(self, **kwargs):
            usr = kwargs["messages"][-1]["content"]
            calls.append(usr)
            target_part = usr.split("[Translate Paragraphs]")[-1]
            json_lines = [ln.strip() for ln in target_part.splitlines() if ln.strip().startswith("{")]
            if json_lines:
                out = "\n".join(
                    json.dumps({str(i): f"長段譯_{i}"}, ensure_ascii=False, separators=(",", ":"))
                    for i in range(len(json_lines))
                )
            else:
                arr_raw = usr.split("[Translate Paragraphs]\n")[1].split("\n\nReturn ONLY")[0]
                items = json.loads(arr_raw)
                out = json.dumps([f"長段譯_{i}" for i in range(len(items))], ensure_ascii=False)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=out))])

    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **_kw: SimpleNamespace(chat=SimpleNamespace(completions=LongBatchCompletions()), close=FakeAsyncClient().close))
    translate_epub_streaming(
        str(long_epub),
        [],
        "sk-test",
        max_workers=1,
        batch_size=10,
        max_batch_chars=220,
    )
    assert len(calls) == 3  # 152 chars each > 220 when combined, so batch_size=10 splits cleanly into 3 batches!


def test_high_concurrency_sdk_no_hidden_retries_epub_queue_and_light_progress(tmp_path, monkeypatch):
    import asyncio
    import time
    import zipfile
    import openai
    import app_state
    import auth
    from translator import translate_epub_streaming

    # 1. Both sync and async OpenAI clients set max_retries=0 so SDK does not multiply retries on 429
    seen_sync_kw = []
    seen_async_kw = []
    monkeypatch.setattr(openai, "OpenAI", lambda **kw: (seen_sync_kw.append(kw), SimpleNamespace())[1])
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: (seen_async_kw.append(kw), SimpleNamespace())[1])

    app_state._build_openai_client("sk-test", "https://api.deepseek.com", max_concurrency=50)
    _, hc = app_state._build_async_openai_client("sk-test", "https://api.deepseek.com", max_concurrency=50)
    asyncio.run(hc.aclose())
    assert seen_sync_kw and seen_sync_kw[0].get("max_retries") == 0
    assert seen_async_kw and seen_async_kw[0].get("max_retries") == 0

    # 2. EPUB worker-queue executes 40 batches concurrently well below sequential time
    big_epub = tmp_path / "fast_concurrent.epub"
    ps = "".join(f"<p>한국어 문단 {i} 테스트입니다.</p>" for i in range(40))
    with zipfile.ZipFile(big_epub, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0"><manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine></package>')
        zf.writestr("ch1.xhtml", f'<html xmlns="http://www.w3.org/1999/xhtml"><body>{ps}</body></html>')

    in_flight = 0
    peak_in_flight = 0
    req_max_tokens = []

    class _FastAsyncCompletions:
        async def create(self, **kwargs):
            nonlocal in_flight, peak_in_flight
            in_flight += 1
            if in_flight > peak_in_flight:
                peak_in_flight = in_flight
            req_max_tokens.append(kwargs.get("max_tokens"))
            try:
                await asyncio.sleep(0.05)
                usr = kwargs["messages"][-1]["content"]
                arr_raw = usr.split("[Translate Paragraphs]\n")[1].split("\n\nReturn ONLY")[0]
                items = json.loads(arr_raw)
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps([f"譯文{j}" for j in range(len(items))], ensure_ascii=False)))]
                )
            finally:
                in_flight -= 1

    class _FastAsyncCli:
        def __init__(self, **_kw):
            self.chat = SimpleNamespace(completions=_FastAsyncCompletions())

        async def close(self):
            pass

    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: _FastAsyncCli(**kw))
    t0 = time.monotonic()
    cb_events = []
    translate_epub_streaming(
        str(big_epub),
        [],
        "sk-test",
        callback=cb_events.append,
        max_workers=40,
        batch_size=1,
    )
    elapsed = time.monotonic() - t0
    assert peak_in_flight >= 20
    assert elapsed < 1.5  # Sequential 40 * 0.05s would take >= 2.0s
    assert all(1536 <= mt < 8192 for mt in req_max_tokens if mt is not None)

    # 3. /api/progress omits heavy failed_nodes while running, includes it when completed
    monkeypatch.setattr(auth, "is_auth_enabled", lambda: False)
    app_state.tasks["prog_light_1"] = {
        "user_uid": None,
        "status": "running",
        "progress": {"current": 5, "total": 100, "percent": 5},
        "stats": {
            "translated": 5,
            "failed": 2,
            "error_logs": [{"index": i, "label": f"#{i}", "reason": "err"} for i in range(75)],
            "failed_nodes": [{"index": i, "original": "raw" * 20} for i in range(200)],
        },
    }
    client = app_new.app.test_client()
    r_run = client.get("/api/progress/prog_light_1").get_json()
    assert "failed_nodes" not in r_run["stats"]
    assert len(r_run["stats"]["error_logs"]) == 50

    app_state.tasks["prog_light_1"]["status"] = "completed"
    r_done = client.get("/api/progress/prog_light_1").get_json()
    assert len(r_done["stats"]["failed_nodes"]) == 200
    assert len(r_done["stats"]["error_logs"]) == 75


def test_stage02_glossary_extract_continuous_pool_and_dynamic_tokens(monkeypatch):
    import threading
    import time
    import glossary_extractor_llm as gel

    seen_pool_sizes = []
    seen_max_tokens = []
    seen_sys_prompts = []
    lock = threading.Lock()
    in_flight = 0
    peak_in_flight = 0

    class _FakeCompletions:
        def create(self, **kwargs):
            nonlocal in_flight, peak_in_flight
            with lock:
                in_flight += 1
                if in_flight > peak_in_flight:
                    peak_in_flight = in_flight
                seen_max_tokens.append(kwargs.get("max_tokens"))
                seen_sys_prompts.append(kwargs["messages"][0]["content"])
            try:
                user_msg = kwargs["messages"][1]["content"]
                # Chunk 0 is intentionally slow; with old wave barrier, chunks 4..11 would stall behind it!
                if "SLOW_CHUNK_0" in user_msg:
                    time.sleep(0.32)
                else:
                    time.sleep(0.02)
                content = json.dumps([{"src": "노아", "dst": "諾亞", "info": "男性人名"}], ensure_ascii=False)
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
            finally:
                with lock:
                    in_flight -= 1

    import app_state
    monkeypatch.setattr(
        app_state,
        "_build_openai_client",
        lambda _k, _u, max_concurrency=10, timeout=None: (
            seen_pool_sizes.append(max_concurrency)
            or SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
        ),
    )

    ext = gel.GlossaryExtractor("sk-test", "https://api.deepseek.com", "deepseek-chat", max_concurrency=32)
    ext._async_creds = None  # Force sync fallback path for this continuous ThreadPoolExecutor test
    assert seen_pool_sizes == [32]

    chunks = ["SLOW_CHUNK_0 노아" if i == 0 else f"FAST_CHUNK_{i} 노아" for i in range(12)]
    cp = {}
    t0 = time.monotonic()
    glossary = ext.extract_from_text_chunks(chunks, concurrency=4, checkpoint_out=cp)
    elapsed = time.monotonic() - t0

    assert elapsed < 0.65
    assert peak_in_flight >= 3
    assert len(cp["completed_indices"]) == 12
    assert len(cp["raw_candidates"]) == 12
    assert len(set(seen_sys_prompts)) == 1
    assert all(1024 <= mt < 4096 for mt in seen_max_tokens if mt is not None)
    assert any(t["src"] == "노아" for t in glossary)


def test_true_300_async_concurrency_for_glossary_and_txt(monkeypatch):
    import asyncio
    import threading
    import time
    import app_state
    import glossary_extractor_llm as gel

    # 1. GlossaryExtractor true 300-way async concurrency + JSONLINE truncation recovery
    gl_in_flight = 0
    gl_peak = 0
    gl_pool_sizes = []

    class _FakeAsyncGlCompletions:
        async def create(self, **kwargs):
            nonlocal gl_in_flight, gl_peak
            gl_in_flight += 1
            if gl_in_flight > gl_peak:
                gl_peak = gl_in_flight
            try:
                await asyncio.sleep(0.08)
                # Intentionally truncate last line to verify JSONLINE rescues valid objects!
                body = (
                    '```jsonline\n'
                    '{"src":"노아","dst":"諾亞","info":"男性人名"}\n'
                    '{"src":"케이","dst":"凱伊","type":"男性人名"}\n'
                    '{"src":"잘린","dst":"截斷中'
                )
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=body))])
            finally:
                gl_in_flight -= 1

    class _FakeAsyncClient:
        def __init__(self, comp):
            self.chat = SimpleNamespace(completions=comp)
        async def close(self):
            return None

    class _FakeHttp:
        async def aclose(self):
            return None

    # 2. SmartTranslator TXT true 300-way async concurrency
    tx_in_flight = 0
    tx_peak = 0
    tx_pool_sizes = []

    class _FakeAsyncTxCompletions:
        async def create(self, **kwargs):
            nonlocal tx_in_flight, tx_peak
            tx_in_flight += 1
            if tx_in_flight > tx_peak:
                tx_peak = tx_in_flight
            try:
                await asyncio.sleep(0.08)
                user_msg = kwargs["messages"][-1]["content"]
                out = []
                for line in user_msg.splitlines():
                    s = line.strip()
                    if s.startswith("{"):
                        obj = json.loads(s)
                        k = next(iter(obj.keys()))
                        out.append(json.dumps({k: "這是完整流暢的中文譯文。"}, ensure_ascii=False, separators=(",", ":")))
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="\n".join(out)))],
                    usage=SimpleNamespace(total_tokens=10),
                )
            finally:
                tx_in_flight -= 1

    call_mode = {"which": "gl"}

    def _fake_async_builder(_k, _u, max_concurrency=10):
        if call_mode["which"] == "gl":
            gl_pool_sizes.append(max_concurrency)
            return _FakeAsyncClient(_FakeAsyncGlCompletions()), _FakeHttp()
        tx_pool_sizes.append(max_concurrency)
        return _FakeAsyncClient(_FakeAsyncTxCompletions()), _FakeHttp()

    monkeypatch.setattr(app_state, "_build_async_openai_client", _fake_async_builder)

    ext = gel.GlossaryExtractor("sk-test", "https://api.deepseek.com", "deepseek-chat", max_concurrency=300)
    ext._async_creds = ("sk-test", "https://api.deepseek.com")
    t0 = time.monotonic()
    gl_res = ext.extract_from_text_chunks(["노아와 케이가 웃었다." for _ in range(300)], concurrency=300)
    gl_elapsed = time.monotonic() - t0
    assert gl_pool_sizes == [300]
    assert gl_peak >= 200
    assert gl_elapsed < 1.5  # 300 * 0.08s sync = 24s; async finishes in ~0.1s!
    assert {g["src"] for g in gl_res} == {"노아", "케이"}

    call_mode["which"] = "tx"
    sync_preflight = _make_fake_client([])
    tr = SmartTranslator(
        client=sync_preflight,
        model="deepseek-chat",
        glossary_dict={},
        chunk_size=1,
        use_adaptive_chunking=False,
        max_workers=300,
        async_creds=("sk-test", "https://api.deepseek.com"),
    )
    paras = [{"index": i, "text": f"제{i}문장 노아가 웃었다."} for i in range(301)]
    t1 = time.monotonic()
    tx_res = tr.translate_paragraphs(paras)
    tx_elapsed = time.monotonic() - t1
    assert tx_pool_sizes == [300]
    assert tx_peak >= 200
    assert tx_elapsed < 2.0
    assert len(tx_res) == 301
    assert all(r["text"] == "這是完整流暢的中文譯文。" for r in tx_res[1:])


def test_recount_glossary_entries_indexed_and_stage03_async_and_epub_jsonline(monkeypatch):
    import asyncio
    import time
    import app_state
    from glossary_review_engine import GlossaryReviewEngine, recount_glossary_entries
    from translator import _translate_batch_async_with_status

    # 1. Single-pass 2-char bigram index accuracy across >=8 terms (Korean + ASCII case-insensitive)
    chunks = [
        "노아는 도서관에 갔다. Elena laughed softly.",
        "케이가 노아를 불렀다. elena waved back.",
        "아무 관련 없는 평범한 문장입니다.",
        "드래곤 길드가 북쪽 성에 도착했다.",
    ] * 10
    terms = [
        {"src": "노아", "dst": "諾亞"},
        {"src": "케이", "dst": "凱伊"},
        {"src": "Elena", "dst": "艾琳娜"},
        {"src": "드래곤 길드", "dst": "龍之公會"},
        {"src": "북쪽 성", "dst": "北境之城"},
        {"src": "없는단어", "dst": "無"},
        {"src": "도서관", "dst": "圖書館"},
        {"src": "성", "dst": "城"},
    ]
    res = recount_glossary_entries(terms, chunks, max_contexts=5, drop_zero=False)
    by_src = {r["src"]: r for r in res}
    assert by_src["노아"]["frequency"] == 20
    assert by_src["Elena"]["frequency"] == 10
    assert by_src["없는단어"]["frequency"] == 0 and by_src["없는단어"]["contexts"] == []
    assert by_src["드래곤 길드"]["frequency"] == 10 and len(by_src["드래곤 길드"]["contexts"]) >= 1
    assert by_src["성"]["frequency"] == 10

    # 2. Stage 03 GlossaryReviewEngine true 300-way async concurrency
    rv_in_flight = 0
    rv_peak = 0
    rv_pool_sizes = []

    class _FakeAsyncRvCompletions:
        async def create(self, **kwargs):
            nonlocal rv_in_flight, rv_peak
            rv_in_flight += 1
            if rv_in_flight > rv_peak:
                rv_peak = rv_in_flight
            try:
                await asyncio.sleep(0.06)
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="[]"))])
            finally:
                rv_in_flight -= 1

    class _FakeAsyncClient:
        def __init__(self, comp):
            self.chat = SimpleNamespace(completions=comp)
        async def close(self):
            return None

    class _FakeHttp:
        async def aclose(self):
            return None

    monkeypatch.setattr(
        app_state,
        "_build_async_openai_client",
        lambda _k, _u, max_concurrency=10: (
            rv_pool_sizes.append(max_concurrency)
            or (_FakeAsyncClient(_FakeAsyncRvCompletions()), _FakeHttp())
        ),
    )

    eng = GlossaryReviewEngine(SimpleNamespace(base_url="https://api.deepseek.com"), "deepseek-chat")
    eng._async_creds = ("sk-test", "https://api.deepseek.com")
    big_glossary = [{"src": f"용어{i}", "dst": f"詞{i}", "info": "專有名詞", "category": "專有名詞", "frequency": 2} for i in range(250)]
    t0 = time.monotonic()
    reviewed, mods = eng.first_round_review(big_glossary, "", batch_size=1, concurrency=250)
    elapsed = time.monotonic() - t0
    assert rv_pool_sizes == [250]
    assert rv_peak >= 150
    assert elapsed < 1.5
    assert len(reviewed) == 250 and mods == []

    # 3. EPUB compact JSONLINE keeps matched lines & only retries the single dropped line
    seen_calls = []

    class _FakeAsyncEpubCompletions:
        async def create(self, **kwargs):
            usr = kwargs["messages"][-1]["content"]
            seen_calls.append(usr)
            if len(seen_calls) == 1:
                # Drop line "1" out of 3
                body = '{"0":"第一句。"}\n{"2":"第三句。"}'
            else:
                # Second call must ONLY ask for the dropped sentence!
                assert "두 번째" in usr
                assert "첫 번째" not in usr
                assert "세 번째" not in usr
                body = '{"0":"第二句補譯。"}'
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=body))])

    out, err, _ret = asyncio.run(
        _translate_batch_async_with_status(
            _FakeAsyncClient(_FakeAsyncEpubCompletions()),
            "deepseek-chat",
            ["첫 번째 문장.", "두 번째 문장.", "세 번째 문장."],
            {},
            output_language="zh-HK",
        )
    )
    assert err is None
    assert len(seen_calls) == 2
    assert out == ["第一句。", "第二句補譯。", "第三句。"]
