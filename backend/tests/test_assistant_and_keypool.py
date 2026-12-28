import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app_new
import app_state
import db
from app_state import AllKeysFailedError, RotatingAsyncOpenAIClient, RotatingOpenAIClient
from quality.prefilter import is_fixed_identifier_line, is_translation_skippable


def test_prefilter_skips_non_letter_and_identifiers():
    assert is_translation_skippable('') is True
    assert is_translation_skippable('   \n  ') is True
    assert is_translation_skippable('1234') is True
    assert is_translation_skippable('——— *** ———') is True
    assert is_translation_skippable('...') is True
    assert is_translation_skippable('https://example.com/novel/123') is True
    assert is_translation_skippable('@author_handle') is True
    assert is_fixed_identifier_line('ISBN: 978-89-12345-67-8') is True
    assert is_translation_skippable('978-89-12345-67-8') is True
    assert is_translation_skippable('010-****-5678') is True

    # Real novel text must NOT be skipped
    assert is_translation_skippable('한서준이 고개를 끄덕였다.') is False
    assert is_translation_skippable('Chapter 1: Awakening') is False
    assert is_translation_skippable('「你好。」') is False


def test_rotating_client_evicts_dead_keys_and_fails_over():
    clients_by_key = {}

    class _FakeResp:
        def __init__(self, text):
            self.choices = [SimpleNamespace(message=SimpleNamespace(content=text))]
            self.usage = SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2)

    class _FakeClient:
        def __init__(self, key):
            self.key = key
            self.calls = 0
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            self.calls += 1
            if self.key == 'dead-key':
                raise Exception('Error code: 401 - Incorrect API key provided')
            return _FakeResp('ok-from-' + self.key)

    dead_cli = _FakeClient('dead-key')
    good_cli = _FakeClient('good-key')
    clients_by_key['dead-key'] = dead_cli
    clients_by_key['good-key'] = good_cli

    pool = RotatingOpenAIClient([dead_cli, good_cli])
    assert pool.total_keys == 2
    assert pool.alive_count == 2

    res1 = pool.chat.completions.create(model='m', messages=[])
    assert res1.choices[0].message.content == 'ok-from-good-key'
    assert pool.dead_count == 1
    assert pool.alive_count == 1

    # Next call should NOT hit dead-key again
    calls_before = dead_cli.calls
    res2 = pool.chat.completions.create(model='m', messages=[])
    assert res2.choices[0].message.content == 'ok-from-good-key'
    assert dead_cli.calls == calls_before

    # When the remaining key also dies permanently, raise AllKeysFailedError
    def _die_too(**kwargs):
        raise Exception('Error code: 403 - insufficient_quota')

    good_cli.chat.completions.create = _die_too
    with pytest.raises(AllKeysFailedError):
        pool.chat.completions.create(model='m', messages=[])
    assert pool.alive_count == 0


def test_rotating_async_client_evicts_dead_keys():
    class _FakeAsyncClient:
        def __init__(self, key):
            self.key = key
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **kwargs):
            if self.key == 'k1':
                raise Exception('401 unauthorized invalid_api_key')
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='async-ok'))])

    pool = RotatingAsyncOpenAIClient([_FakeAsyncClient('k1'), _FakeAsyncClient('k2')])

    async def _run():
        resp = await pool.chat.completions.create(model='m', messages=[])
        assert resp.choices[0].message.content == 'async-ok'
        assert pool.alive_count == 1

    asyncio.run(_run())


def test_get_quality_report_server_500_regressions(tmp_path, monkeypatch):
    """Ensure meta=None, Windows file paths, string confidence, and read-only files do not cause HTTP 500."""
    test_db = str(tmp_path / 'ktale_test.db')
    db.init_db(test_db)
    monkeypatch.setattr(db, 'DEFAULT_DB_PATH', test_db)
    monkeypatch.setenv('DB_PATH', test_db)

    uploads_dir = tmp_path / 'uploads'
    outputs_dir = tmp_path / 'outputs'
    uploads_dir.mkdir()
    outputs_dir.mkdir()
    monkeypatch.setattr(app_state, 'UPLOAD_FOLDER', str(uploads_dir))
    monkeypatch.setattr(app_state, 'OUTPUT_FOLDER', str(outputs_dir))

    task_id = 'proj-500-repro'
    uid = 'user-500'
    db.upsert_user(uid, email='demo500@example.com')
    out_file = outputs_dir / f'{task_id}.zh.txt'
    out_file.write_text('第一句譯文\n第二句譯文\n', encoding='utf-8')
    report_file = outputs_dir / f'{task_id}.zh_quality_report.json'
    report_file.write_text(
        json.dumps(
            {
                'report_version': '1',
                'all_paragraphs': [
                    {
                        'index': 0,
                        'original': '첫 번째 문장',
                        'text': '첫 번째 문장',
                        'confidence': '0.25',
                    },
                    {
                        'index': 1,
                        'original': '두 번째 문장',
                        'text': '第二句譯文',
                        'confidence': 1,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )

    # Project with meta=None and Windows-style output path mapped into Linux outputs_dir
    db.create_project(uid, 'demo.txt', 'txt', status='completed', project_id=task_id, meta=None)
    app_state.tasks[task_id] = {
        'id': task_id,
        'user_uid': uid,
        'status': 'completed',
        'file_type': 'txt',
        'file_path': f'C:\\fake\\uploads\\{task_id}_demo.txt',
        'result_file': f'C:\\fake\\outputs\\{task_id}.zh.txt',
    }

    monkeypatch.setattr(app_new.auth, 'is_auth_enabled', lambda: True)
    monkeypatch.setattr(app_new.auth, 'verify_request_token', lambda req, **kwargs: {'uid': uid, 'email': 'demo500@example.com'})

    import routes.quality_bp as qbp

    def _readonly_write(*args, **kwargs):
        raise PermissionError('read-only fs')

    monkeypatch.setattr(qbp, '_atomic_write_json', _readonly_write)

    client = app_new.app.test_client()
    resp = client.get(f'/api/quality-report/{task_id}')
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body['status'] == 'success'
    assert len(body['report']['all_paragraphs']) == 2
    assert any(p.get('issues') or float(p.get('confidence', 1)) < 0.8 for p in body['report']['all_paragraphs'])

    app_state.tasks.pop(task_id, None)


def test_smart_translator_prefilter_skips_llm_on_non_text():
    from quality.smart_translator import SmartTranslator

    called_inputs = []

    class _FakeClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            content = kwargs['messages'][-1]['content']
            called_inputs.append(content)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({'index': 2, 'text': '這是正文譯文'}, ensure_ascii=False)))],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )

    tr = SmartTranslator(_FakeClient(), 'deepseek-chat', {}, use_adaptive_chunking=False, chunk_size=1)
    out = tr.translate_paragraphs(
        [
            {'index': 0, 'text': '123'},
            {'index': 1, 'text': '———'},
            {'index': 2, 'text': '한서준이 웃었다.'},
            {'index': 3, 'text': 'https://example.com'},
        ]
    )
    by_idx = {item['index']: item['text'] for item in out}
    assert by_idx[0] == '123'
    assert by_idx[1] == '———'
    assert by_idx[2] == '這是正文譯文'
    assert by_idx[3] == 'https://example.com'
    assert len(called_inputs) == 1
    assert '한서준이 웃었다.' in called_inputs[0]


def test_assistant_chat_and_apply_proposal(tmp_path, monkeypatch):
    test_db = str(tmp_path / 'ktale_assist.db')
    db.init_db(test_db)
    monkeypatch.setattr(db, 'DEFAULT_DB_PATH', test_db)
    monkeypatch.setenv('DB_PATH', test_db)

    outputs_dir = tmp_path / 'outputs'
    outputs_dir.mkdir()
    monkeypatch.setattr(app_state, 'OUTPUT_FOLDER', str(outputs_dir))

    uid = 'user-assist-1'
    pid1 = 'vol-1'
    pid2 = 'vol-2'
    db.upsert_user(uid, email='demo@example.com')

    out1 = outputs_dir / 'vol1.zh.txt'
    out1.write_text('卡伊走進了房間。\n卡伊看向窗外。\n', encoding='utf-8')
    out2 = outputs_dir / 'vol2.zh.txt'
    out2.write_text('凱伊在宮殿等待。\n', encoding='utf-8')

    db.create_project(
        uid,
        'vol1.txt',
        'txt',
        project_id=pid1,
        meta={'original_filename': 'vol1.txt', 'series_id': 'ser-1', 'series_name': 'TestSeries', 'volume_number': 1, 'result_file': str(out1)},
    )
    db.create_project(
        uid,
        'vol2.txt',
        'txt',
        project_id=pid2,
        meta={'original_filename': 'vol2.txt', 'series_id': 'ser-1', 'series_name': 'TestSeries', 'volume_number': 2, 'result_file': str(out2)},
    )
    db.upsert_chunk(pid1, 0, 0, '카이가 방에 들어왔다.', '卡伊走進了房間。', status='completed', user_uid=uid)
    db.upsert_chunk(pid2, 0, 0, '카이가 궁전에서 기다렸다.', '凱伊在宮殿等待。', status='completed', user_uid=uid)
    db.save_glossary(uid, pid1, [{'src': '카이', 'dst': '卡伊', 'category': '人名', 'frequency': 10}], replace=True)
    db.save_glossary(uid, pid2, [{'src': '카이', 'dst': '凱伊', 'category': '人名', 'frequency': 8}], replace=True)

    monkeypatch.setattr(app_new.auth, 'is_auth_enabled', lambda: True)
    monkeypatch.setattr(app_new.auth, 'verify_request_token', lambda req, **kwargs: {'uid': uid, 'email': 'demo@example.com'})

    class _FakeAssistClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            payload = {
                'reply_markdown': '發現第1卷與第2卷對「카이」分別譯作「卡伊」與「凱伊」，建議統一為「凱伊」。',
                'relations': [{'from': '凱伊', 'to': '皇女', 'relation': '護衛', 'evidence': '第1卷'}],
                'title_evolution': [{'character': '凱伊', 'volumes': [{'volume': '第1卷', 'names': ['卡伊'], 'note': '初登場'}]}],
                'proposals': [{'source': '카이', 'old_dst': '卡伊', 'new_dst': '凱伊', 'category': '人名', 'reason': '跨卷統一', 'apply_scope': 'both'}],
            }
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))],
                usage=SimpleNamespace(prompt_tokens=20, completion_tokens=30, total_tokens=50),
            )

    import routes.assistant_bp as abp
    monkeypatch.setattr(abp, '_build_openai_client', lambda *a, **kw: _FakeAssistClient())

    client = app_new.app.test_client()
    chat_resp = client.post(
        '/api/assistant/chat',
        headers={'X-User-API-Key': 'sk-test'},
        json={
            'project_ids': [pid1, pid2],
            'mode': 'rename_audit',
            'model': 'deepseek-chat',
        },
    )
    assert chat_resp.status_code == 200
    cdata = chat_resp.get_json()
    assert cdata['status'] == 'success'
    assert len(cdata['consistency_hints']) >= 1
    assert cdata['relations'][0]['from'] == '凱伊'
    assert cdata['proposals'][0]['new_dst'] == '凱伊'

    # Apply proposal to both glossary and files
    apply_resp = client.post(
        '/api/assistant/apply-proposal',
        json={
            'project_ids': [pid1, pid2],
            'source': '카이',
            'old_dst': '卡伊',
            'new_dst': '凱伊',
            'apply_glossary': True,
            'apply_replacement': True,
            'dry_run': False,
        },
    )
    assert apply_resp.status_code == 200
    adata = apply_resp.get_json()
    assert adata['status'] == 'success'
    assert pid1 in adata['glossary_updated_projects']
    assert '凱伊走進了房間。' in out1.read_text(encoding='utf-8')
    g1 = db.get_glossary(uid, pid1)
    assert g1[0]['target_term'] == '凱伊'


def test_quality_ai_assist_endpoint_and_gate(tmp_path, monkeypatch):
    test_db = str(tmp_path / 'ktale_qc_assist.db')
    db.init_db(test_db)
    monkeypatch.setattr(db, 'DEFAULT_DB_PATH', test_db)
    monkeypatch.setenv('DB_PATH', test_db)
    monkeypatch.setenv('KTALE_AUTH_REQUIRED', 'false')

    outputs_dir = tmp_path / 'outputs'
    outputs_dir.mkdir()
    monkeypatch.setattr(app_state, 'OUTPUT_FOLDER', str(outputs_dir))

    task_id = 'qc-assist-1'
    out_file = outputs_dir / f'{task_id}.zh.txt'
    out_file.write_text('他走進了殿堂。\n', encoding='utf-8')
    report_file = outputs_dir / f'{task_id}.zh_quality_report.json'
    report_file.write_text(
        json.dumps(
            {
                'report_version': '2',
                'all_paragraphs': [
                    {
                        'index': 0,
                        'original': '그는 전당으로 들어섰다.',
                        'text': '他走進了殿堂。',
                        'translated_text': '他走進了殿堂。',
                        'issues': ['詞氣略平淡'],
                        'confidence': 0.72,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )
    app_state.tasks[task_id] = {
        'id': task_id,
        'status': 'completed',
        'file_type': 'txt',
        'result_file': str(out_file),
    }

    class _FakeQcClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            payload = {
                'reply': '可將「殿堂」微調為「大殿」，更符合宮廷氛圍。',
                'proposals': [
                    {
                        'segment_id': '0',
                        'old': '殿堂',
                        'new': '大殿',
                        'issue': 'style',
                        'reason': '貼合宮廷語境',
                    }
                ],
            }
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))],
                usage=SimpleNamespace(prompt_tokens=15, completion_tokens=20, total_tokens=35),
            )

    import routes.quality_bp as qbp
    monkeypatch.setattr(qbp, '_build_openai_client', lambda *a, **kw: _FakeQcClient())

    client = app_new.app.test_client()
    resp = client.post(
        f'/api/quality-report/{task_id}/ai-assist',
        headers={'X-User-API-Key': 'sk-test'},
        json={'mode': 'discuss', 'indices': [0], 'model': 'deepseek-chat'},
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = resp.get_json()
    assert data['status'] == 'success'
    assert '大殿' in data['reply']
    assert len(data['suggestions']) == 1
    assert data['suggestions'][0]['suggested_dst'] == '他走進了大殿。'

    saved_rep = json.loads(report_file.read_text(encoding='utf-8'))
    assert '0' in saved_rep['ai_suggestions']
    app_state.tasks.pop(task_id, None)


def test_build_openai_client_accepts_optional_timeout():
    cli = app_state._build_openai_client('sk-single-test', 'https://api.deepseek.com', timeout=90.0)
    assert cli is not None
    pool = app_state._build_openai_client('sk-a\nsk-b', 'https://api.deepseek.com', max_concurrency=1, timeout=75.0)
    assert isinstance(pool, RotatingOpenAIClient)
    assert pool.total_keys == 2


def test_assistant_history_persistence_lifecycle(tmp_path, monkeypatch):
    test_db = str(tmp_path / 'ktale_assist_hist.db')
    db.init_db(test_db)
    monkeypatch.setattr(db, 'DEFAULT_DB_PATH', test_db)
    monkeypatch.setenv('DB_PATH', test_db)

    uid = 'user-hist-1'
    pid1 = 'hist-vol-1'
    db.upsert_user(uid, email='hist@example.com')
    db.create_project(
        uid,
        'hist1.txt',
        'txt',
        project_id=pid1,
        meta={'original_filename': 'HistoryBook.txt'},
    )
    db.upsert_chunk(pid1, 0, 0, '앨런이 검을 들었다.', '艾倫舉起了劍。', status='completed', user_uid=uid)
    db.save_glossary(uid, pid1, [{'src': '앨런', 'dst': '艾倫', 'category': '人名', 'frequency': 5}], replace=True)

    monkeypatch.setattr(app_new.auth, 'is_auth_enabled', lambda: True)
    monkeypatch.setattr(app_new.auth, 'verify_request_token', lambda req, **kwargs: {'uid': uid, 'email': 'hist@example.com'})

    call_idx = {'n': 0}

    class _FakeHistClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            call_idx['n'] += 1
            if call_idx['n'] == 1:
                payload = {
                    'reply_markdown': '第1輪：已整理主角艾倫的關係網。',
                    'relations': [{'from': '艾倫', 'to': '騎士團', 'relation': '團長', 'evidence': '第1章'}],
                    'title_evolution': [],
                    'proposals': [{'source': '앨런', 'old_dst': '艾倫', 'new_dst': '亞倫', 'category': '人名', 'reason': '音譯更自然'}],
                }
            else:
                payload = {
                    'reply_markdown': '第2輪：已記錄後續稱謂討論。',
                    'relations': [],
                    'title_evolution': [{'character': '亞倫', 'volumes': [{'volume': '第1卷', 'names': ['艾倫', '團長'], 'note': '初期'}]}],
                    'proposals': [],
                }
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=12, total_tokens=22),
            )

    import routes.assistant_bp as abp
    monkeypatch.setattr(abp, '_build_openai_client', lambda *a, **kw: _FakeHistClient())

    client = app_new.app.test_client()

    # Turn 1 creates a persistent session
    r1 = client.post(
        '/api/assistant/chat',
        headers={'X-User-API-Key': 'sk-test'},
        json={'project_ids': [pid1], 'mode': 'relations', 'model': 'deepseek-chat'},
    )
    assert r1.status_code == 200
    d1 = r1.get_json()
    sid = d1.get('session_id')
    assert sid

    # Turn 2 appends to the same session and preserves Turn 1's relations/proposals
    r2 = client.post(
        '/api/assistant/chat',
        headers={'X-User-API-Key': 'sk-test'},
        json={'project_ids': [pid1], 'session_id': sid, 'mode': 'chat', 'message': '他的稱謂呢？', 'model': 'deepseek-chat'},
    )
    assert r2.status_code == 200
    assert r2.get_json().get('session_id') == sid

    # List & fetch saved history
    hl = client.get(f'/api/assistant/history?project_ids={pid1}&include_latest=1')
    assert hl.status_code == 200
    hldata = hl.get_json()
    assert len(hldata['sessions']) == 1
    assert hldata['sessions'][0]['message_count'] == 4
    latest = hldata['latest_session']
    assert len(latest['history']) == 4
    assert latest['relations'][0]['from'] == '艾倫'
    assert latest['title_evolution'][0]['character'] == '亞倫'
    assert latest['proposals'][0]['new_dst'] == '亞倫'

    # Apply proposal marks _applied_msg inside the saved session
    ap = client.post(
        '/api/assistant/apply-proposal',
        json={
            'project_ids': [pid1],
            'session_id': sid,
            'proposal_idx': 0,
            'source': '앨런',
            'old_dst': '艾倫',
            'new_dst': '亞倫',
            'apply_glossary': True,
            'apply_replacement': False,
        },
    )
    assert ap.status_code == 200

    hd = client.get(f'/api/assistant/history/{sid}')
    assert hd.status_code == 200
    assert hd.get_json()['session']['proposals'][0].get('_applied_msg')

    # Delete session
    dl = client.delete(f'/api/assistant/history/{sid}')
    assert dl.status_code == 200
    assert client.get(f'/api/assistant/history/{sid}').status_code == 404


def test_reading_assistant_empty_retry_and_truncated_json_recovery():
    from quality.reading_assistant import _parse_assistant_json, _sanitize_assistant_payload, run_reading_assistant

    # 1. Truncated JSON array recovery
    truncated = (
        '{"reply_markdown": "已整理部分關係", '
        '"relations": [{"from": "艾倫", "to": "凱伊", "relation": "同盟", "evidence": "第1卷"}, '
        '{"from": "斷裂'
    )
    parsed = _parse_assistant_json(truncated)
    cleaned = _sanitize_assistant_payload(parsed, 'zh-HK')
    assert cleaned['reply_markdown'] == '已整理部分關係'
    assert len(cleaned['relations']) == 1
    assert cleaned['relations'][0]['from'] == '艾倫'

    # 2. Retry when first call with response_format returns empty content (e.g. thinking model)
    class _EmptyThenOkClient:
        def __init__(self):
            self.calls = []
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                assert kwargs.get('response_format') == {'type': 'json_object'}
                return SimpleNamespace(
                    choices=[SimpleNamespace(finish_reason='length', message=SimpleNamespace(content=''))],
                    usage=SimpleNamespace(prompt_tokens=10, completion_tokens=100, total_tokens=110),
                )
            assert 'response_format' not in kwargs
            payload = {
                'character_relations': [{'source': '艾倫', 'target': '騎士團', 'label': '團長'}],
                'suggestions': [{'src': '앨런', 'old': '艾倫', 'new': '亞倫', 'reason': '統一譯名'}],
            }
            return SimpleNamespace(
                choices=[SimpleNamespace(finish_reason='stop', message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20, total_tokens=30),
            )

    res = run_reading_assistant(
        _EmptyThenOkClient(),
        model='deepseek-flash',
        user_message='整理關係',
        series_ctx={'volumes': [], 'glossary': [], 'consistency_hints': [], 'excerpts': []},
        output_language='zh-HK',
        mode='relations',
    )
    assert len(res['relations']) == 1
    assert res['relations'][0]['relation'] == '團長'
    assert len(res['proposals']) == 1
    assert '已整理 1 條角色關係' in res['reply_markdown']

    # 3. Persistent empty response raises error instead of faking success
    class _AlwaysEmptyClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: SimpleNamespace(
                choices=[SimpleNamespace(finish_reason='length', message=SimpleNamespace(content=''))],
                usage=None,
            )))

    try:
        run_reading_assistant(
            _AlwaysEmptyClient(),
            model='deepseek-flash',
            user_message='整理關係',
            series_ctx={'volumes': [], 'glossary': [], 'consistency_hints': [], 'excerpts': []},
        )
        assert False, 'Expected RuntimeError on empty LLM output'
    except RuntimeError as exc:
        assert '回傳內容為空' in str(exc)


def test_assistant_blocks_commentary_and_slash_proposals_from_file_replacement(tmp_path, monkeypatch):
    from quality.reading_assistant import _sanitize_assistant_payload

    sanitized = _sanitize_assistant_payload(
        {
            'reply_markdown': '測試',
            'proposals': [
                {
                    'source': '선생 / 선생님',
                    'old_dst': '老師',
                    'new_dst': '선생→老師；선생님→老師（敬稱，宜加註或語氣標記）',
                    'category': '稱謂',
                    'reason': '不應注入內文',
                },
                {
                    'source': '선생님',
                    'old_dst': '老師',
                    'new_dst': '老師/先生',
                    'category': '稱謂',
                    'apply_scope': 'both',
                },
                {
                    'source': '앨런',
                    'old_dst': '艾倫',
                    'new_dst': '亞倫',
                    'category': '人名',
                    'apply_scope': 'both',
                },
            ],
        },
        'zh-HK',
    )
    assert len(sanitized['proposals']) == 2
    assert sanitized['proposals'][0]['new_dst'] == '老師/先生'
    assert sanitized['proposals'][0]['apply_scope'] == 'glossary'
    assert sanitized['proposals'][1]['new_dst'] == '亞倫'
    assert sanitized['proposals'][1]['apply_scope'] == 'both'

    test_db = str(tmp_path / 'ktale_guard.db')
    db.init_db(test_db)
    monkeypatch.setenv('DB_PATH', test_db)
    uid = 'user-guard-1'
    pid = 'proj-guard-1'
    db.upsert_user(uid, email='guard@example.com')
    db.create_project(uid, 'g.txt', 'txt', project_id=pid)
    monkeypatch.setattr(app_new.auth, 'is_auth_enabled', lambda: True)
    monkeypatch.setattr(app_new.auth, 'verify_request_token', lambda req, **kwargs: {'uid': uid})

    client = app_new.app.test_client()
    for bad_dst in ['선생→老師；선생님→老師（敬稱，宜加註或語氣標記）', '老師/先生']:
        resp = client.post(
            '/api/assistant/apply-proposal',
            json={
                'project_ids': [pid],
                'source': '선생님',
                'old_dst': '老師',
                'new_dst': bad_dst,
                'apply_glossary': True,
                'apply_replacement': True,
            },
        )
        assert resp.status_code == 400
        assert '已攔截全文替換' in resp.get_json()['error']


def test_assistant_full_book_review_agent_survey_resolve_and_undo(tmp_path, monkeypatch):
    import time

    test_db = str(tmp_path / 'ktale_fullrev.db')
    db.init_db(test_db)
    monkeypatch.setenv('DB_PATH', test_db)

    outputs_dir = tmp_path / 'outputs'
    outputs_dir.mkdir()
    monkeypatch.setattr(app_state, 'OUTPUT_FOLDER', str(outputs_dir))

    uid = 'user-fullrev-1'
    pid = 'fullrev-vol-1'
    db.upsert_user(uid, email='fullrev@example.com')

    out_file = outputs_dir / 'fullrev1.zh.txt'
    out_file.write_text('卡伊走進大廳。\n他說著拔出了劍。\n', encoding='utf-8')
    report_file = outputs_dir / 'fullrev1.zh_quality_report.json'
    report_file.write_text(
        json.dumps(
            {
                'report_version': '2',
                'file_type': 'txt',
                'output_file': str(out_file),
                'all_paragraphs': [
                    {'index': 0, 'original': '카이가 홀에 들어섰다.', 'text': '卡伊走進大廳。', 'translated_text': '卡伊走進大廳。'},
                    {'index': 1, 'original': '그녀가 말하며 검을 뽑았다.', 'text': '他說著拔出了劍。', 'translated_text': '他說著拔出了劍。'},
                ],
            },
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )

    db.create_project(
        uid,
        'fullrev1.txt',
        'txt',
        project_id=pid,
        meta={'original_filename': 'FullRevBook.txt', 'result_file': str(out_file)},
    )
    db.upsert_chunk(pid, 0, 0, '카이가 홀에 들어섰다.', '卡伊走進大廳。', status='completed', user_uid=uid)
    db.upsert_chunk(pid, 0, 1, '그녀가 말하며 검을 뽑았다.', '他說著拔出了劍。', status='completed', user_uid=uid)
    db.save_glossary(uid, pid, [{'src': '카이', 'dst': '卡伊', 'category': '人名', 'frequency': 10}], replace=True)

    monkeypatch.setattr(app_new.auth, 'is_auth_enabled', lambda: True)
    monkeypatch.setattr(app_new.auth, 'verify_request_token', lambda req, **kwargs: {'uid': uid, 'email': 'fullrev@example.com'})

    class _FakeFullRevClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            # Return JSONL line format expected by quality_checker.parse_review_reply (compact batch-local id)
            line = json.dumps({
                'id': '1',
                'old': '他說著',
                'new': '她說著',
                'issue': 'gender',
                'reason': '原文為 그녀가（她）',
            }, ensure_ascii=False)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=line))],
                usage=SimpleNamespace(prompt_tokens=20, completion_tokens=15, total_tokens=35),
            )

    import quality.full_book_reviewer as fbr
    monkeypatch.setattr(fbr, '_build_openai_client', lambda *a, **kw: _FakeFullRevClient())

    client = app_new.app.test_client()
    start_resp = client.post(
        '/api/assistant/full-review/start',
        headers={'X-User-API-Key': 'sk-test'},
        json={'project_ids': [pid], 'model': 'deepseek-chat', 'concurrency': 2, 'batch_size': 10},
    )
    assert start_resp.status_code == 200
    job_id = start_resp.get_json()['job_id']

    # Poll until completed
    final_job = None
    for _ in range(30):
        poll = client.get(f'/api/assistant/full-review/{job_id}')
        assert poll.status_code == 200
        final_job = poll.get_json()['job']
        if final_job['status'] in ('completed', 'error'):
            break
        time.sleep(0.05)

    assert final_job is not None
    assert final_job['status'] == 'completed'
    assert final_job['progress']['reviewed_paragraphs'] == 2
    assert len(final_job['suggestions']) == 1
    sg = final_job['suggestions'][0]
    assert sg['issue'] == 'gender'
    assert sg['suggested_dst'] == '她說著拔出了劍。'

    # Accept suggestion and verify write-back to file + chunks
    acc = client.post(
        f'/api/assistant/full-review/{job_id}/resolve',
        json={'action': 'accept', 'suggestion_ids': [sg['id']]},
    )
    assert acc.status_code == 200
    assert acc.get_json()['resolved_count'] == 1
    assert '她說著拔出了劍。' in out_file.read_text(encoding='utf-8')

    # Undo suggestion and verify restoration
    undo = client.post(
        f'/api/assistant/full-review/{job_id}/resolve',
        json={'action': 'undo', 'suggestion_ids': [sg['id']]},
    )
    assert undo.status_code == 200
    assert '他說著拔出了劍。' in out_file.read_text(encoding='utf-8')

    # List & Delete
    lst = client.get(f'/api/assistant/full-review/list?project_ids={pid}')
    assert lst.status_code == 200
    assert len(lst.get_json()['jobs']) == 1
    assert client.delete(f'/api/assistant/full-review/{job_id}').status_code == 200


def test_full_review_two_stage_survey_relay_dismiss_memory_and_conflict_recheck(tmp_path, monkeypatch):
    import quality.full_book_reviewer as fbr

    test_db = str(tmp_path / 'ktale_fullrev_adv.db')
    db.init_db(test_db)
    monkeypatch.setenv('DB_PATH', test_db)

    outputs_dir = tmp_path / 'outputs'
    outputs_dir.mkdir()
    monkeypatch.setattr(app_state, 'OUTPUT_FOLDER', str(outputs_dir))

    uid = 'user-adv-1'
    pid = 'adv-vol-1'
    db.upsert_user(uid, email='adv@example.com')

    out_file = outputs_dir / 'adv1.zh.txt'
    db.create_project(uid, 'adv1.txt', 'txt', project_id=pid, meta={'original_filename': 'Adv.txt', 'result_file': str(out_file)})

    # Build 22 segments so two-stage survey (>= 10) and conflict/relay tests run cleanly
    paras = []
    lines_txt = []
    for i in range(22):
        if i == 3:
            src, dst = '그녀 리안은 검을 쥐었다.', '他李安握住了劍。'
        elif i == 10:
            src, dst = '리안이 대답했다.', '里安回答了。'
        else:
            src, dst = f'리안이 걸었다 {i}.', f'里昂走了 {i}。'
        paras.append({'index': i, 'original': src, 'text': dst, 'translated_text': dst})
        lines_txt.append(dst)
        db.upsert_chunk(pid, 0, i, src, dst, status='completed', user_uid=uid)

    out_file.write_text('\n'.join(lines_txt) + '\n', encoding='utf-8')
    report_file = outputs_dir / 'adv1.zh_quality_report.json'
    report_file.write_text(
        json.dumps({'report_version': '2', 'file_type': 'txt', 'output_file': str(out_file), 'all_paragraphs': paras}, ensure_ascii=False),
        encoding='utf-8',
    )
    db.save_glossary(uid, pid, [{'src': '리안', 'dst': '里昂', 'category': '人名', 'frequency': 20}], replace=True)

    # 1. Test two-stage survey_book_cast directly
    class _SurveyClient:
        def __init__(self):
            self.stage = 0
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            self.stage += 1
            sys_txt = kwargs['messages'][0]['content']
            if '第一階段' in sys_txt:
                payload = {
                    'narration': '第三人稱視角',
                    'addresses': ['老師'],
                    'clues': ['그녀'],
                    'people': [{'name': '里昂', 'src': '리안', 'gender': '未知', 'aliases': []}],
                }
            else:
                payload = {
                    'verified': [
                        {'name': '里昂', 'gender': '女', 'note': '女性主角', 'quote': '그녀 리안은 검을 쥐었다.', 'seg_id': f'{pid}:3'}
                    ]
                }
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))],
                usage=SimpleNamespace(total_tokens=25),
            )

    segs_loaded = [
        {'key': f'{pid}:{p["index"]}', 'volume_label': '本書', 'src': p['original'], 'dst': p['text']}
        for p in paras
    ]
    survey_res, _ = fbr.survey_book_cast(_SurveyClient(), 'deepseek-chat', segs_loaded, {pid: []})
    assert survey_res['addresses'] == ['老師']
    assert survey_res['people'][0]['gender'] == '女'
    assert survey_res['people'][0]['quotes'] == ['그녀 리안은 검을 쥐었다.']

    # 2. Test auto-relay recovery + conflict hold detection + dismissed memory + recheck endpoint
    monkeypatch.setattr(app_new.auth, 'is_auth_enabled', lambda: True)
    monkeypatch.setattr(app_new.auth, 'verify_request_token', lambda req, **kwargs: {'uid': uid})

    # Pre-seed a dismissed fingerprint so run_full_book_review_agent skips it
    db.save_assistant_review_job(
        user_uid=uid,
        project_ids=[pid],
        status='completed',
        suggestions=[{'id': 'old1', 'segment_id': f'{pid}:5', 'original_dst': '里昂走了 5。', 'suggested_dst': '里昂步行了 5。', 'status': 'dismissed'}],
    )

    fail_once = {'done': False}

    class _RelayAndConflictClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            usr = kwargs['messages'][1]['content']
            sys_t = kwargs['messages'][0]['content']
            if '統一譯為「里昂」' in sys_t or '譯名定案' in sys_t:
                for raw_ln in usr.splitlines():
                    if raw_ln.startswith('{') and '리안이 대답했다.' in raw_ln:
                        it = json.loads(raw_ln)
                        line = json.dumps({'id': it['id'], 'old': '里安', 'new': '里昂', 'issue': 'name', 'term': '리안', 'term_to': '里昂', 'reason': '依定案統一'})
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=line))], usage=SimpleNamespace(total_tokens=10))
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='OK'))], usage=SimpleNamespace(total_tokens=5))
            if not fail_once['done']:
                fail_once['done'] = True
                raise RuntimeError('transient batch failure for relay test')
            lines = []
            for raw_ln in usr.splitlines():
                if not raw_ln.startswith('{'):
                    continue
                it = json.loads(raw_ln)
                if not it.get('id'):
                    continue
                if '그녀 리안은 검을 쥐었다.' in it.get('src', ''):
                    lines.append(json.dumps({'id': it['id'], 'old': '李安', 'new': '萊昂', 'issue': 'name', 'term': '리안', 'term_to': '萊昂', 'reason': '測試建議1'}))
                elif it.get('src', '') == '리안이 걸었다 5.':
                    lines.append(json.dumps({'id': it['id'], 'old': '走了', 'new': '步行了', 'issue': 'style', 'reason': '應被略過'}))
                elif it.get('src', '') == '리안이 대답했다.':
                    lines.append(json.dumps({'id': it['id'], 'old': '里安', 'new': '里昂', 'issue': 'name', 'term': '리안', 'term_to': '里昂', 'reason': '測試衝突'}))
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='\n'.join(lines) or 'OK'))],
                usage=SimpleNamespace(total_tokens=30),
            )

    monkeypatch.setattr(fbr, '_build_openai_client', lambda *a, **kw: _RelayAndConflictClient())

    snap = fbr.run_full_book_review_agent(
        job_id='job-adv-1',
        user_uid=uid,
        project_ids=[pid],
        api_key='sk-test',
        base_url='https://api.deepseek.com',
        model='deepseek-chat',
        batch_size=12,
        concurrency=1,
    )
    assert snap['status'] == 'completed'
    assert snap['progress']['reviewed_paragraphs'] == 22
    assert snap['progress']['uncovered_count'] == 0
    assert snap['progress']['relayed_batches'] >= 1
    assert snap['progress']['skipped_dismissed'] >= 1
    assert len(snap['conflicts']) == 1
    assert snap['conflicts'][0]['term'] == '리안'

    client = app_new.app.test_client()
    rc = client.post(
        '/api/assistant/full-review/job-adv-1/recheck',
        headers={'X-User-API-Key': 'sk-test'},
        json={'term': '리안', 'chosen_name': '里昂', 'model': 'deepseek-chat'},
    )
    assert rc.status_code == 200
    rc_job = rc.get_json()['job']
    assert rc_job['progress']['conflict_count'] == 0
    assert rc_job['conflicts'] == []
    name_suggs = [s for s in rc_job['suggestions'] if s['issue'] == 'name']
    assert len(name_suggs) >= 1
    assert all(s['term_to'] == '里昂' for s in name_suggs)


def test_parse_api_keys_whitespace_and_full_review_auth_abort_resume(tmp_path, monkeypatch):
    import quality.full_book_reviewer as fbr

    assert app_state.parse_api_keys('ark-111 ark-222\nark-333,ark-111') == ['ark-111', 'ark-222', 'ark-333']

    test_db = str(tmp_path / 'ktale_abort_resume.db')
    db.init_db(test_db)
    monkeypatch.setenv('DB_PATH', test_db)

    uid = 'user-abort-1'
    pid = 'abort-vol-1'
    db.upsert_user(uid, email='abort@example.com')
    db.create_project(uid, 'abort.txt', 'txt', project_id=pid)
    for i in range(6):
        db.upsert_chunk(pid, 0, i, f'한국어 {i}', f'中文 {i}', status='completed', user_uid=uid)

    class _AuthFailClient:
        def __init__(self):
            self.calls = 0
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            self.calls += 1
            err = RuntimeError('Error code: 401 - The API key format is incorrect')
            err.status_code = 401
            raise err

    fail_cli = _AuthFailClient()
    monkeypatch.setattr(fbr, '_build_openai_client', lambda *a, **kw: fail_cli)

    snap1 = fbr.run_full_book_review_agent(
        job_id='job-abort-1',
        user_uid=uid,
        project_ids=[pid],
        api_key='bad-key',
        base_url='https://ark.cn-beijing.volces.com/api/coding/v3',
        model='deepseek-v4-1-flash-261214',
        batch_size=2,
        concurrency=1,
    )
    assert snap1['status'] == 'stopped'
    assert fail_cli.calls == 1
    assert len(snap1['errors']) == 1

    class _GoodClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='OK'))],
                usage=SimpleNamespace(total_tokens=10),
            )))

    monkeypatch.setattr(fbr, '_build_openai_client', lambda *a, **kw: _GoodClient())
    snap2 = fbr.run_full_book_review_agent(
        job_id='job-abort-1',
        user_uid=uid,
        project_ids=[pid],
        api_key='good-key',
        base_url='https://ark.cn-beijing.volces.com/api/coding/v3',
        model='deepseek-v4-1-flash-261214',
        batch_size=2,
        concurrency=1,
        existing_job=snap1,
    )
    assert snap2['status'] == 'completed'
    assert snap2['errors'] == []
    assert snap2['progress']['reviewed_paragraphs'] == 6


def test_build_review_prompts_filters_glossary_and_compacts_context():
    from quality.quality_checker import ReviewItem, build_review_prompts

    _, usr = build_review_prompts(
        [ReviewItem('0', '리안이 웃었다.', '里昂笑了。')],
        context_items=[ReviewItem('ctx0', '그가 들어왔다.', '他進來了。')],
        glossary=[
            {'src': '리안', 'dst': '里昂', 'category': '人名'},
            {'src': '카이사르', 'dst': '凱撒', 'category': '人名'},
        ],
    )
    assert '리안->里昂' in usr
    assert '카이사르' not in usr
    assert '"id": "ctx0"' not in usr


def test_full_review_resolve_applies_post_replace_config(tmp_path, monkeypatch):
    import auth
    test_db = str(tmp_path / 'ktale_fr_post_replace.db')
    monkeypatch.setenv('DB_PATH', test_db)
    db.init_db(test_db)
    out_dir = tmp_path / 'outputs'
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv('OUTPUT_FOLDER', str(out_dir))
    out_txt = out_dir / 'fr_out.txt'
    out_txt.write_text('“舊名説得很對。”\n沒關係。\n', encoding='utf-8')
    src_txt = tmp_path / 'fr_src.txt'
    src_txt.write_text('“구명이 맞아.”\n"괜찮아."\n', encoding='utf-8')

    uid = 'user-fr-pr'
    pid = 'proj-fr-pr'
    db.upsert_user(uid, email='frpr@example.com')
    monkeypatch.setattr(auth, 'is_auth_enabled', lambda: True)
    monkeypatch.setattr(auth.firebase_auth, 'verify_id_token', lambda tok: {'uid': uid, 'email': 'frpr@example.com'})

    db.create_project(
        uid,
        'fr.txt',
        'txt',
        target_lang='zh-HK',
        status='completed',
        project_id=pid,
        meta={'file_path': str(src_txt), 'result_file': str(out_txt)},
    )
    db.upsert_chunk(pid, 0, 0, '“구명이 맞아.”', '“舊名説得很對。”', status='completed', user_uid=uid)
    db.upsert_chunk(pid, 0, 1, '"괜찮아."', '沒關係。', status='completed', user_uid=uid)

    db.set_settings(uid, {
        'post_replace_config': {
            'auto_apply_on_translate': True,
            'auto_punctuation_fix': True,
            'auto_restore_quotes': True,
            'rules': [
                {'id': 'c1', 'src': '舊名', 'dst': '新名', 'regex': False, 'case_sensitive': True, 'enabled': True, 'builtin': False},
                {'id': 'b1', 'src': '“([^“”「」\n]*?)”', 'dst': r'「\1」', 'regex': True, 'case_sensitive': True, 'enabled': True, 'builtin': True},
            ],
        }
    })

    job_id = 'job-fr-pr-1'
    db.save_assistant_review_job(
        user_uid=uid,
        project_ids=[pid],
        title='FR Post Replace',
        status='completed',
        suggestions=[
            {
                'id': 's1',
                'project_id': pid,
                'index': 0,
                'src': '“구명이 맞아.”',
                'original_dst': '“舊名説得很對。”',
                'suggested_dst': '“舊名 走 過來了。”',
                'issue': 'style',
                'reason': '測試',
                'status': 'pending',
            },
            {
                'id': 's2',
                'project_id': pid,
                'index': 1,
                'src': '"괜찮아."',
                'original_dst': '沒關係。',
                'suggested_dst': '完全沒關係。',
                'issue': 'mistranslation',
                'reason': '補全語意',
                'status': 'pending',
            },
        ],
        job_id=job_id,
    )

    client = app_new.app.test_client()
    resp = client.post(
        f'/api/assistant/full-review/{job_id}/resolve',
        headers={'Authorization': 'Bearer tok-fr-pr'},
        json={'action': 'accept', 'suggestion_ids': ['s1', 's2']},
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    suggs = {s['id']: s['suggested_dst'] for s in body['suggestions']}
    # Custom rule (舊名->新名), Traditional quote normalization (“”->「」), and punctuation fixer (走 過來->走過來) ran
    assert suggs['s1'] == '「新名走過來了。」' or ('「' in suggs['s1'] and '新名' in suggs['s1'] and '走過來了' in suggs['s1'])
    # Quote restorer restored 「...」 because source '"괜찮아."' had dialogue quotes
    assert suggs['s2'] == '「完全沒關係。」'
    disk_txt = out_txt.read_text(encoding='utf-8')
    assert '「完全沒關係。」' in disk_txt


def test_full_review_default_batch30_and_configurable_max_tokens(tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace
    import app_new
    import app_state
    import auth
    import db
    import quality.full_book_reviewer as fbr

    test_db = str(tmp_path / 'ktale_fr_tokens.db')
    monkeypatch.setenv('DB_PATH', test_db)
    db.init_db(test_db)
    monkeypatch.setattr(auth, 'is_auth_enabled', lambda: True)
    uid = 'uid-fr-tokens'
    db.upsert_user(uid, email='frtokens@example.com')
    monkeypatch.setattr(app_new.auth, 'verify_request_token', lambda req, **kwargs: {'uid': uid, 'email': 'frtokens@example.com'})

    outputs_dir = tmp_path / 'outputs'
    outputs_dir.mkdir()
    monkeypatch.setattr(app_state, 'OUTPUT_FOLDER', str(outputs_dir))
    app_new.tasks.clear()
    app_new.app.config['TESTING'] = True

    assert fbr.DEFAULT_BATCH_SIZE == 30
    assert fbr.DEFAULT_MAX_TOKENS == 4096

    src_txt = outputs_dir / 'tok_src.txt'
    out_txt = outputs_dir / 'tok_out.txt'
    src_txt.write_text('첫 번째 문장입니다.\n두 번째 문장입니다.', encoding='utf-8')
    out_txt.write_text('第一句話。\n第二句話。', encoding='utf-8')

    proj = db.create_project(
        user_uid=uid,
        filename='tok.txt',
        file_type='txt',
        target_lang='zh-HK',
        status='completed',
        meta={'file_path': str(src_txt), 'result_file': str(out_txt)},
    )
    db.upsert_chunk(proj['id'], 0, 0, '첫 번째 문장입니다.', '第一句話。', status='completed', user_uid=uid)
    db.upsert_chunk(proj['id'], 0, 1, '두 번째 문장입니다.', '第二句話。', status='completed', user_uid=uid)

    seen_max_tokens = []

    class _FakeTokensCompletions:
        def create(self, **kwargs):
            seen_max_tokens.append(kwargs.get('max_tokens'))
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='OK'))],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )

    monkeypatch.setattr(
        fbr,
        '_build_openai_client',
        lambda *a, **kw: SimpleNamespace(chat=SimpleNamespace(completions=_FakeTokensCompletions())),
    )

    client = app_new.app.test_client()

    # 1. Defaults: batch_size=30, max_tokens=4096
    r1 = client.post(
        '/api/assistant/full-review/start',
        headers={'X-User-API-Key': 'sk-test'},
        json={'project_ids': [proj['id']], 'model': 'deepseek-chat'},
    )
    assert r1.status_code == 200
    jid1 = r1.get_json()['job_id']
    j1 = None
    for _ in range(30):
        j1 = client.get(f'/api/assistant/full-review/{jid1}').get_json()['job']
        if j1['status'] in ('completed', 'error'):
            break
        time.sleep(0.05)
    assert j1['status'] == 'completed'
    assert j1['config']['batch_size'] == 30
    assert j1['config']['max_tokens'] == 4096
    assert 4096 in seen_max_tokens

    # 2. Custom batch_size=45 and max_tokens=8192
    seen_max_tokens.clear()
    r2 = client.post(
        '/api/assistant/full-review/start',
        headers={'X-User-API-Key': 'sk-test'},
        json={'project_ids': [proj['id']], 'model': 'deepseek-chat', 'batch_size': 45, 'max_tokens': 8192},
    )
    assert r2.status_code == 200
    jid2 = r2.get_json()['job_id']
    j2 = None
    for _ in range(30):
        j2 = client.get(f'/api/assistant/full-review/{jid2}').get_json()['job']
        if j2['status'] in ('completed', 'error'):
            break
        time.sleep(0.05)
    assert j2['status'] == 'completed'
    assert j2['config']['batch_size'] == 45
    assert j2['config']['max_tokens'] == 8192
    assert 8192 in seen_max_tokens


def test_full_review_includes_narration_pronoun_drift_check_and_accepts_pronoun_fix(tmp_path, monkeypatch):
    import quality.full_book_reviewer as fbr

    test_db = str(tmp_path / 'ktale_pov_check.db')
    db.init_db(test_db)
    monkeypatch.setenv('DB_PATH', test_db)

    uid = 'user-pov-1'
    pid = 'pov-vol-1'
    db.upsert_user(uid, email='pov@example.com')
    db.create_project(uid, 'pov.txt', 'txt', project_id=pid)
    db.upsert_chunk(
        pid, 0, 0,
        '이든은 자신에게 무릎을 꿇은 하위 신관들을 무시한 채 검사실을 나왔다.',
        '伊登無視那些向我跪下的下級神官，徑自走出了檢查室。',
        status='completed', user_uid=uid,
    )
    db.upsert_chunk(
        pid, 0, 1,
        '이어 그는 사제복 사이에 숨겨 두었던 목걸이를 꺼냈다.',
        '接著，他取出了一條原本藏在祭司服之間的項鍊。',
        status='completed', user_uid=uid,
    )

    seen_prompts = []

    class _PovCompletions:
        def create(self, **kwargs):
            seen_prompts.append(kwargs.get('messages') or [])
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=(
                    '{"id": "0", "old": "向我跪下的下級神官", "new": "向他跪下的下級神官", '
                    '"issue": "pronoun", "reason": "第三人稱敘事中 자신 應譯為「他」或「自己」，非「我」"}'
                )))],
                usage=SimpleNamespace(total_tokens=45),
            )

    monkeypatch.setattr(
        fbr,
        '_build_openai_client',
        lambda *a, **kw: SimpleNamespace(chat=SimpleNamespace(completions=_PovCompletions())),
    )

    snap = fbr.run_full_book_review_agent(
        job_id='job-pov-1',
        user_uid=uid,
        project_ids=[pid],
        api_key='sk-test',
        base_url='https://api.deepseek.com',
        model='deepseek-chat',
        batch_size=30,
        concurrency=1,
    )
    assert snap['status'] == 'completed'
    assert len(seen_prompts) >= 1
    sys_msg = seen_prompts[0][0]['content']
    assert '자신' in sys_msg
    assert '旁白人稱' in sys_msg
    assert len(snap['suggestions']) == 1
    sg = snap['suggestions'][0]
    assert sg['issue'] == 'pronoun'
    assert '向他跪下的下級神官' in sg['suggested_dst']


def test_full_review_6plus3_context_compact_json_and_grouped_name_ids(tmp_path, monkeypatch):
    import quality.full_book_reviewer as fbr
    import quality.quality_checker as qc

    assert fbr.CONTEXT_BEFORE == 6
    assert fbr.CONTEXT_AFTER == 3

    # Verify compact JSON serialization in build_review_prompts (no ": " or ", " separators)
    ctx_items = [
        qc.ReviewItem(segment_id=f'ctx-b{i}', src=f'앞문장{i}', dst=f'前文{i}')
        for i in range(6)
    ] + [
        qc.ReviewItem(segment_id=f'ctx-a{i}', src=f'뒷문장{i}', dst=f'後文{i}')
        for i in range(3)
    ]
    rev_items = [
        qc.ReviewItem(segment_id='0', src='이현이 걸어갔다.', dst='李賢走了過去。'),
        qc.ReviewItem(segment_id='1', src='수진이 대답했다.', dst='秀真回答了。'),
        qc.ReviewItem(segment_id='2', src='이현은 웃었다.', dst='李賢笑了。'),
    ]
    sys_prompt, user_prompt = qc.build_review_prompts(
        rev_items,
        context_items=ctx_items,
        source_lang='Korean',
        target_lang='zh-TW',
    )
    assert '"ids"' in sys_prompt
    assert '{"src":"앞문장0","dst":"前文0"}' in user_prompt
    assert '{"id":"0","src":"이현이 걸어갔다.","dst":"李賢走了過去。"}' in user_prompt
    assert '{"src": ' not in user_prompt
    assert '{"id": ' not in user_prompt

    # Verify grouped "ids" expansion + end-to-end full_book_reviewer flow
    test_db = str(tmp_path / 'ktale_grouped_ids.db')
    db.init_db(test_db)
    monkeypatch.setenv('DB_PATH', test_db)

    uid = 'user-grp-1'
    pid = 'grp-vol-1'
    db.upsert_user(uid, email='grp@example.com')
    db.create_project(uid, 'grp.txt', 'txt', project_id=pid)
    db.upsert_chunk(pid, 0, 0, '이현이 문을 열었다.', '李賢打開了門。', status='completed', user_uid=uid)
    db.upsert_chunk(pid, 0, 1, '아무 일도 없었다.', '什麼事都沒發生。', status='completed', user_uid=uid)
    db.upsert_chunk(pid, 0, 2, '이현은 고개를 저었다.', '李賢搖了搖頭。', status='completed', user_uid=uid)

    seen_prompts = []

    class _GroupedCompletions:
        def create(self, **kwargs):
            seen_prompts.append(kwargs.get('messages') or [])
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=(
                    '{"ids":["0","2"],"old":"李賢","new":"李憲","issue":"name",'
                    '"term":"이현","term_to":"李憲","reason":"統一譯名為李憲"}'
                )))],
                usage=SimpleNamespace(total_tokens=40),
            )

    monkeypatch.setattr(
        fbr,
        '_build_openai_client',
        lambda *a, **kw: SimpleNamespace(chat=SimpleNamespace(completions=_GroupedCompletions())),
    )

    snap = fbr.run_full_book_review_agent(
        job_id='job-grp-1',
        user_uid=uid,
        project_ids=[pid],
        api_key='sk-test',
        base_url='https://api.deepseek.com',
        model='deepseek-chat',
        batch_size=30,
        concurrency=1,
    )
    assert snap['status'] == 'completed'
    assert len(seen_prompts) == 1
    user_msg = seen_prompts[0][1]['content']
    assert '{"id":"0","src":"이현이 문을 열었다.","dst":"李賢打開了門。"}' in user_msg
    by_seg = {s['segment_id']: s for s in snap['suggestions']}
    assert set(by_seg.keys()) == {f'{pid}:0', f'{pid}:2'}
    assert by_seg[f'{pid}:0']['suggested_dst'] == '李憲打開了門。'
    assert by_seg[f'{pid}:2']['suggested_dst'] == '李憲搖了搖頭。'
    assert by_seg[f'{pid}:0']['term_to'] == '李憲'



