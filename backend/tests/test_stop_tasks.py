"""Tests for cooperative task cancellation (`POST /api/tasks/<id>/stop`) across all stages."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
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
import auth  # noqa: E402
import db  # noqa: E402


FAKE_USERS = {
    "token-user-a": {
        "uid": "uid-stop-a",
        "email": "usera@example.com",
        "name": "User A",
        "firebase": {"sign_in_provider": "password"},
    },
    "token-user-b": {
        "uid": "uid-stop-b",
        "email": "userb@example.com",
        "name": "User B",
        "firebase": {"sign_in_provider": "google.com"},
    },
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    test_db = str(tmp_path / "test_stop.db")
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


def _auth_header(token_name: str) -> dict:
    return {"Authorization": f"Bearer {token_name}"}


def _wait_task_terminal(task_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = app_new.tasks.get(task_id)
        if task and task.get("status") in ("completed", "stopped", "error"):
            return task
        time.sleep(0.02)
    raise TimeoutError(f"Task {task_id} did not finish within {timeout}s: {app_new.tasks.get(task_id)}")


def _make_fake_openai_factory(handler):
    class _FakeCompletions:
        def create(self, **kwargs):
            content = handler(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
            )

    class _FakeClient:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=_FakeCompletions())

    return _FakeClient


def test_stop_stage1_extract_halts_remaining_calls_and_preserves_partial(client, tmp_path, monkeypatch):
    src_file = tmp_path / "extract_sample.txt"
    chunk_a = "강태풍은 서울에서 검사로 일했다.\n" * 120
    chunk_b = "윤서연은 부산에서 형사로 일했다.\n" * 120
    src_file.write_text(chunk_a + "\n" + chunk_b, encoding="utf-8")

    task_id = "extract_stop_test_1"
    call_count = 0
    first_started = threading.Event()
    release_first = threading.Event()

    def handle_llm(_kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            first_started.set()
            assert release_first.wait(timeout=3.0)
            return json.dumps([
                {"src": "강태풍", "dst": "姜泰風", "info": "人名"}
            ], ensure_ascii=False)
        return json.dumps([
            {"src": "윤서연", "dst": "尹書妍", "info": "人名"}
        ], ensure_ascii=False)

    monkeypatch.setattr("openai.OpenAI", _make_fake_openai_factory(handle_llm))

    res = client.post(
        "/api/extract_glossary",
        headers={**_auth_header("token-user-a"), "X-User-API-Key": "sk-test-key"},
        json={
            "task_id": task_id,
            "files": [str(src_file)],
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-chat",
            "batch_size": 3000,
        },
    )
    assert res.status_code == 200

    assert first_started.wait(timeout=3.0)
    stop_res = client.post(f"/api/tasks/{task_id}/stop", headers=_auth_header("token-user-a"))
    assert stop_res.status_code == 200
    assert stop_res.get_json()["status"] == "stopping"
    release_first.set()

    task = _wait_task_terminal(task_id)
    assert task["status"] == "stopped"
    assert call_count == 1
    assert isinstance(task["result"], list)
    assert any(item["src"] == "강태풍" for item in task["result"])
    assert "已手動停止" in task["progress"]["message"]

    # Ownership check on resume
    assert client.post(
        f"/api/tasks/{task_id}/resume",
        headers={**_auth_header("token-user-b"), "X-User-API-Key": "sk-test-key"},
        json={"base_url": "https://api.deepseek.com", "model": "deepseek-chat"},
    ).status_code == 403

    # Resume skips chunk 0 and runs only chunk 1
    resume_res = client.post(
        f"/api/tasks/{task_id}/resume",
        headers={**_auth_header("token-user-a"), "X-User-API-Key": "sk-test-key"},
        json={"base_url": "https://api.deepseek.com", "model": "deepseek-chat"},
    )
    assert resume_res.status_code == 200
    assert resume_res.get_json()["status"] == "running"

    resumed_task = _wait_task_terminal(task_id)
    assert resumed_task["status"] == "completed"
    assert call_count == 2
    srcs = {item["src"] for item in resumed_task["result"]}
    assert {"강태풍", "윤서연"}.issubset(srcs)


def test_stop_stage2_review_halts_remaining_batches_and_preserves_partial(client, monkeypatch):
    glossary = [
        {"src": f"용어{i}", "dst": f"譯詞{i}", "info": "專有名詞", "frequency": 2}
        for i in range(15)
    ]
    task_id = "review_stop_test_1"
    call_count = 0
    first_started = threading.Event()
    release_first = threading.Event()

    def handle_llm(_kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            first_started.set()
            assert release_first.wait(timeout=3.0)
            reviewed = [
                {
                    "korean_term": f"용어{i}",
                    "recommended_translation": f"審譯{i}",
                    "recommended_info": "人名",
                    "justification": "ok",
                }
                for i in range(10)
            ]
            return json.dumps(reviewed, ensure_ascii=False)
        reviewed_rest = [
            {
                "korean_term": f"용어{i}",
                "recommended_translation": f"審譯{i}",
                "recommended_info": "人名",
                "justification": "ok",
            }
            for i in range(10, 15)
        ]
        return json.dumps(reviewed_rest, ensure_ascii=False)

    monkeypatch.setattr("openai.OpenAI", _make_fake_openai_factory(handle_llm))

    res = client.post(
        "/api/review_glossary",
        headers={**_auth_header("token-user-a"), "X-User-API-Key": "sk-test-key"},
        json={
            "task_id": task_id,
            "glossary": glossary,
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-chat",
            "auto_unify": False,
        },
    )
    assert res.status_code == 200

    assert first_started.wait(timeout=3.0)
    stop_res = client.post(f"/api/tasks/{task_id}/stop", headers=_auth_header("token-user-a"))
    assert stop_res.status_code == 200
    assert stop_res.get_json()["status"] == "stopping"
    release_first.set()

    task = _wait_task_terminal(task_id)
    assert task["status"] == "stopped"
    assert call_count == 1
    assert isinstance(task["result"], dict)
    reviewed_terms = task["result"]["glossary"]
    assert len(reviewed_terms) == 10
    assert any(item["src"] == "용어0" and item["dst"] == "審譯0" for item in reviewed_terms)
    assert "已手動停止" in task["progress"]["message"]

    # Resume reviews only remaining 5 terms without duplicating batch 0
    resume_res = client.post(
        f"/api/tasks/{task_id}/resume",
        headers={**_auth_header("token-user-a"), "X-User-API-Key": "sk-test-key"},
        json={"base_url": "https://api.deepseek.com", "model": "deepseek-chat"},
    )
    assert resume_res.status_code == 200
    assert resume_res.get_json()["status"] == "running"

    resumed_task = _wait_task_terminal(task_id)
    assert resumed_task["status"] == "completed"
    assert call_count == 2
    final_terms = resumed_task["result"]["glossary"]
    assert len(final_terms) == 15
    assert {item["src"] for item in final_terms} == {f"용어{i}" for i in range(15)}


def _format_chinese_batch_response(user_msg: str) -> str:
    import re as _re
    lines = []
    for raw in user_msg.splitlines():
        raw = raw.strip()
        if raw.startswith("{"):
            try:
                obj = json.loads(raw)
                if "index" in obj:
                    lines.append(
                        json.dumps(
                            {"index": obj["index"], "text": f"這是第 {obj['index']} 段的繁體中文譯文。"},
                            ensure_ascii=False,
                        )
                    )
                elif len(obj) == 1:
                    k, src_txt = next(iter(obj.items()))
                    m = _re.search(r"제(\d+)문단", str(src_txt))
                    g_idx = str(int(m.group(1)) - 1) if m else k
                    lines.append(
                        json.dumps(
                            {k: f"這是第 {g_idx} 段的繁體中文譯文。"},
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                    )
            except Exception:
                pass
    return "\n".join(lines) if lines else '{"0":"這是繁體中文譯文。"}'


def test_stop_stage3_translation_preserves_sqlite_chunks_and_resumes(client, tmp_path, monkeypatch):
    novel_file = tmp_path / "novel_stop.txt"
    paragraphs = [f"제{i + 1}문단입니다. 강태풍은 조용히 걸었다." for i in range(25)]
    novel_file.write_text("\n\n".join(paragraphs), encoding="utf-8")

    task_id = "proj_stop_resume_1"
    phase_calls = {"first": 0, "resume": 0}
    mode = {"current": "first"}
    first_started = threading.Event()
    release_first = threading.Event()

    def handle_llm(kwargs):
        user_msg = kwargs["messages"][-1]["content"]
        if mode["current"] == "first":
            phase_calls["first"] += 1
            if phase_calls["first"] == 1:
                first_started.set()
                assert release_first.wait(timeout=3.0)
            return _format_chinese_batch_response(user_msg)
        phase_calls["resume"] += 1
        return _format_chinese_batch_response(user_msg)

    monkeypatch.setattr("openai.OpenAI", _make_fake_openai_factory(handle_llm))

    res = client.post(
        "/api/translate",
        headers={**_auth_header("token-user-a"), "X-User-API-Key": "sk-test-key"},
        json={
            "task_id": task_id,
            "project_id": task_id,
            "file": str(novel_file),
            "file_type": "txt",
            "glossary": [],
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-chat",
            "batch_size": 5,
            "use_smart_translator": True,
        },
    )
    assert res.status_code == 200

    assert first_started.wait(timeout=3.0)
    stop_res = client.post(f"/api/tasks/{task_id}/stop", headers=_auth_header("token-user-a"))
    assert stop_res.status_code == 200
    assert stop_res.get_json()["status"] == "stopping"
    release_first.set()

    task = _wait_task_terminal(task_id)
    assert task["status"] == "stopped"
    assert phase_calls["first"] == 1
    assert "已手動停止" in task["progress"]["message"]

    # Idempotent stop call after already stopped
    again = client.post(
        f"/api/tasks/{task_id}/stop",
        headers=_auth_header("token-user-a"),
    )
    assert again.status_code == 200
    assert again.get_json()["status"] == "stopped"

    # Completed chunk(s) must be persisted and project marked stopped
    project = db.get_project(task_id, user_uid="uid-stop-a")
    assert project is not None
    assert project["status"] == "stopped"
    completed = db.get_completed_chunks_map(task_id, user_uid="uid-stop-a")["by_pos"]
    assert len(completed) == 20

    # Resuming must skip completed chunks and only translate remaining 5 paragraphs
    mode["current"] = "resume"
    resume_res = client.post(
        f"/api/projects/{task_id}/resume",
        headers={**_auth_header("token-user-a"), "X-User-API-Key": "sk-test-key"},
        json={"batch_size": 5, "use_smart_translator": True},
    )
    assert resume_res.status_code == 200

    resumed_task = _wait_task_terminal(task_id)
    assert resumed_task["status"] == "completed"
    assert phase_calls["resume"] == 1

    completed_after = db.get_completed_chunks_map(task_id, user_uid="uid-stop-a")["by_pos"]
    assert len(completed_after) == 25


def test_stop_task_enforces_user_uid_ownership_and_404(client):
    assert client.post("/api/tasks/nonexistent_task/stop").status_code == 404

    gate = threading.Event()
    app_new.tasks["owned_task_a"] = {
        "user_uid": "uid-stop-a",
        "project_id": "owned_task_a",
        "status": "processing",
        "cancel_event": gate,
        "progress": {"current": 0, "total": 2, "percent": 0, "message": "執行中..."},
    }

    # Guest cannot stop signed-in user's task
    guest_res = client.post("/api/tasks/owned_task_a/stop")
    assert guest_res.status_code == 403
    assert not gate.is_set()

    # User B cannot stop User A's task (via both /api/tasks and /api/jobs alias)
    other_res = client.post(
        "/api/jobs/owned_task_a/stop",
        headers=_auth_header("token-user-b"),
    )
    assert other_res.status_code == 403
    assert not gate.is_set()

    # User A succeeds
    owner_res = client.post(
        "/api/jobs/owned_task_a/stop",
        headers=_auth_header("token-user-a"),
    )
    assert owner_res.status_code == 200
    body = owner_res.get_json()
    assert body["ok"] is True
    assert body["status"] == "stopping"
    assert gate.is_set()

    # Ownership & 404 checks for /api/tasks/<id>/resume
    assert client.post("/api/tasks/nonexistent_task/resume").status_code == 404
    assert client.post("/api/tasks/owned_task_a/resume").status_code == 403
    assert client.post(
        "/api/tasks/owned_task_a/resume",
        headers=_auth_header("token-user-b"),
    ).status_code == 403


def test_guest_mode_stage3_stop_and_resume_skips_completed_chunks(client, tmp_path, monkeypatch):
    novel_file = tmp_path / "guest_novel.txt"
    paragraphs = [f"제{i + 1}문단입니다. 윤서연은 창밖을 바라보았다." for i in range(25)]
    novel_file.write_text("\n\n".join(paragraphs), encoding="utf-8")

    task_id = "guest_translate_resume_1"
    call_count = 0
    first_started = threading.Event()
    release_first = threading.Event()

    def handle_llm(kwargs):
        nonlocal call_count
        call_count += 1
        user_msg = kwargs["messages"][-1]["content"]
        if call_count == 1:
            first_started.set()
            assert release_first.wait(timeout=3.0)
        return _format_chinese_batch_response(user_msg)

    monkeypatch.setattr("openai.OpenAI", _make_fake_openai_factory(handle_llm))

    res = client.post(
        "/api/translate",
        headers={"X-User-API-Key": "sk-guest-key"},
        json={
            "task_id": task_id,
            "file": str(novel_file),
            "file_type": "txt",
            "glossary": [],
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-chat",
            "batch_size": 5,
            "use_smart_translator": True,
        },
    )
    assert res.status_code == 200

    assert first_started.wait(timeout=3.0)
    assert client.post(f"/api/tasks/{task_id}/stop").status_code == 200
    release_first.set()

    stopped_task = _wait_task_terminal(task_id)
    assert stopped_task["status"] == "stopped"
    assert call_count == 1

    # Missing guest API key on resume rejected cleanly
    no_key_res = client.post(f"/api/tasks/{task_id}/resume", json={})
    assert no_key_res.status_code == 400

    # Resume with guest API key translates only remaining 5 paragraphs (total LLM calls == 2)
    resume_res = client.post(
        f"/api/tasks/{task_id}/resume",
        headers={"X-User-API-Key": "sk-guest-key"},
        json={"base_url": "https://api.deepseek.com", "model": "deepseek-chat"},
    )
    assert resume_res.status_code == 200
    assert resume_res.get_json()["status"] == "running"

    done_task = _wait_task_terminal(task_id)
    assert done_task["status"] == "completed"
    assert call_count == 2
    assert done_task["progress"]["current"] == 25
    assert done_task["progress"]["total"] == 25
    out_text = Path(done_task["result_file"]).read_text(encoding="utf-8")
    assert "第 0 段" in out_text
    assert "第 24 段" in out_text


def test_clean_restart_after_stop_clears_progress_and_retranslates_all(client, tmp_path, monkeypatch):
    novel_file = tmp_path / "restart_novel.txt"
    paragraphs = [f"제{i + 1}문단입니다. 김도현은 문을 열었다." for i in range(10)]
    novel_file.write_text("\n\n".join(paragraphs), encoding="utf-8")

    task_id = "proj_restart_clean_1"
    run_phase = {"current": "first"}
    first_started = threading.Event()
    release_first = threading.Event()
    restart_requested_indices = []

    def handle_llm(kwargs):
        user_msg = kwargs["messages"][-1]["content"]
        if run_phase["current"] == "first":
            first_started.set()
            assert release_first.wait(timeout=3.0)
            return _format_chinese_batch_response(user_msg)
        import re as _re
        lines = []
        for line in user_msg.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if "index" in obj:
                    idx = obj["index"]
                    restart_requested_indices.append(idx)
                    lines.append(json.dumps({"index": idx, "text": f"全新重譯第 {idx} 段。"}, ensure_ascii=False))
                elif len(obj) == 1:
                    k, src_txt = next(iter(obj.items()))
                    m = _re.search(r"제(\d+)문단", str(src_txt))
                    global_idx = int(m.group(1)) - 1 if m else int(k)
                    restart_requested_indices.append(global_idx)
                    lines.append(json.dumps({k: f"全新重譯第 {global_idx} 段。"}, ensure_ascii=False, separators=(",", ":")))
        return "\n".join(lines)

    monkeypatch.setattr("openai.OpenAI", _make_fake_openai_factory(handle_llm))

    res1 = client.post(
        "/api/translate",
        headers={**_auth_header("token-user-a"), "X-User-API-Key": "sk-test-key"},
        json={
            "task_id": task_id,
            "project_id": task_id,
            "file": str(novel_file),
            "file_type": "txt",
            "glossary": [],
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-chat",
            "batch_size": 5,
            "use_smart_translator": True,
        },
    )
    assert res1.status_code == 200
    assert first_started.wait(timeout=3.0)
    assert client.post(f"/api/tasks/{task_id}/stop", headers=_auth_header("token-user-a")).status_code == 200
    release_first.set()

    stopped_task = _wait_task_terminal(task_id)
    assert stopped_task["status"] == "stopped"
    assert len(db.get_completed_chunks_map(task_id, user_uid="uid-stop-a")["by_pos"]) > 0

    # Clean restart must clear old SQLite chunks and translate ALL 10 paragraphs fresh
    run_phase["current"] = "restart"
    res2 = client.post(
        "/api/translate",
        headers={**_auth_header("token-user-a"), "X-User-API-Key": "sk-test-key"},
        json={
            "task_id": task_id,
            "project_id": task_id,
            "file": str(novel_file),
            "file_type": "txt",
            "glossary": [],
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-chat",
            "batch_size": 5,
            "use_smart_translator": True,
            "restart": True,
        },
    )
    assert res2.status_code == 200
    restarted_task = _wait_task_terminal(task_id)
    assert restarted_task["status"] == "completed"
    assert set(range(10)).issubset(set(restart_requested_indices))
    out_text = Path(restarted_task["result_file"]).read_text(encoding="utf-8")
    assert "全新重譯第 0 段" in out_text
    assert "全新重譯第 9 段" in out_text
