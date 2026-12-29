# -*- coding: utf-8 -*-
"""Offline tests for Firebase Auth mocking, Dual Mode (Guest + Login), Fernet API key encryption, saved prompts, per-UID isolation, and chunk resume."""

import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

from cryptography.fernet import Fernet
import pytest

TEST_FERNET_KEY = Fernet.generate_key().decode('utf-8')
os.environ.setdefault('DATA_ENCRYPTION_KEY', TEST_FERNET_KEY)

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import _paths  # noqa: F401,E402
import app_new  # noqa: E402
import auth  # noqa: E402
import crypto  # noqa: E402
import db  # noqa: E402
from smart_translator import SmartTranslator  # noqa: E402


TOKEN_MAP = {
    'token-user-a': {
        'uid': 'uid_alice_001',
        'email': 'Alice@Example.com',
        'name': 'Alice Author',
        'firebase': {'sign_in_provider': 'google.com'},
    },
    'token-user-b': {
        'uid': 'uid_bob_002',
        'email': 'bob@example.com',
        'name': 'Bob Reader',
        'firebase': {'sign_in_provider': 'password'},
    },
}


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    db_file = tmp_path / 'nested' / 'ktale_test.db'
    monkeypatch.setenv('DB_PATH', str(db_file))
    monkeypatch.setenv('DATA_ENCRYPTION_KEY', TEST_FERNET_KEY)
    db.init_db(str(db_file))
    return str(db_file)


@pytest.fixture()
def mock_firebase(monkeypatch):
    """Enable Firebase token verification offline using TOKEN_MAP."""
    monkeypatch.setattr(auth, 'is_auth_enabled', lambda: True)

    def _fake_verify(token):
        if token in TOKEN_MAP:
            return dict(TOKEN_MAP[token])
        raise ValueError('Invalid or expired Firebase ID token')

    monkeypatch.setattr(auth.firebase_auth, 'verify_id_token', _fake_verify)
    monkeypatch.setenv('FIREBASE_WEB_API_KEY', 'fake-web-api-key')
    monkeypatch.setenv('FIREBASE_WEB_AUTH_DOMAIN', 'ktale-343ea.firebaseapp.com')
    monkeypatch.setenv('FIREBASE_WEB_PROJECT_ID', 'ktale-343ea')
    monkeypatch.setenv('FIREBASE_WEB_APP_ID', '1:123456:web:abcdef')


@pytest.fixture()
def client(temp_db, monkeypatch):
    monkeypatch.setenv('ALLOW_SERVER_KEY_FOR_AUTH_USERS', 'false')
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'sk-server-secret-value')
    monkeypatch.setenv('MAX_REQUESTS_PER_MINUTE', '30')
    with app_new._rate_limit_lock:
        app_new._rate_limit_buckets.clear()
    app_new.tasks.clear()
    app_new.app.config['TESTING'] = True
    with app_new.app.test_client() as c:
        yield c


class _FakeCompletions:
    def __init__(self):
        self.calls = []

    def create(self, model, messages, temperature=0.3):
        user_msg = messages[-1]['content']
        self.calls.append(user_msg)
        lines = []
        for raw_line in user_msg.splitlines():
            raw_line = raw_line.strip()
            if raw_line.startswith('{'):
                obj = json.loads(raw_line)
                if 'index' in obj:
                    lines.append(
                        json.dumps(
                            {'index': obj['index'], 'text': f"這是第{obj['index']}段的完整中文翻譯。"},
                            ensure_ascii=False,
                        )
                    )
                elif len(obj) == 1:
                    k = next(iter(obj.keys()))
                    lines.append(
                        json.dumps(
                            {k: '這是第1段的完整中文翻譯。'},
                            ensure_ascii=False,
                            separators=(',', ':'),
                        )
                    )
        return SimpleNamespace(
            usage=SimpleNamespace(total_tokens=10),
            choices=[SimpleNamespace(message=SimpleNamespace(content='\n'.join(lines)))],
        )


def test_crypto_fail_fast_and_roundtrip(monkeypatch):
    monkeypatch.delenv('DATA_ENCRYPTION_KEY', raising=False)
    with pytest.raises(RuntimeError, match='DATA_ENCRYPTION_KEY'):
        crypto.validate_encryption_config()

    monkeypatch.setenv('DATA_ENCRYPTION_KEY', 'not-a-valid-fernet-key')
    with pytest.raises(RuntimeError, match='DATA_ENCRYPTION_KEY'):
        crypto.validate_encryption_config()

    monkeypatch.setenv('DATA_ENCRYPTION_KEY', TEST_FERNET_KEY)
    cipher = crypto.encrypt_secret('sk-live-secret-9876')
    assert 'sk-live-secret-9876' not in cipher
    assert crypto.decrypt_secret(cipher) == 'sk-live-secret-9876'
    assert crypto.mask_secret('sk-live-secret-9876') == '****9876'


def test_unconfigured_firebase_returns_503_and_allows_guest_mode(client, monkeypatch):
    monkeypatch.setattr(auth, 'is_auth_enabled', lambda: False)
    cfg = client.get('/api/auth/config')
    assert cfg.status_code == 200
    assert cfg.get_json()['authEnabled'] is False
    assert 'sk-server-secret-value' not in cfg.get_data(as_text=True)

    for path in ('/api/auth/me', '/api/projects', '/api/api-configs', '/api/prompts', '/api/settings', '/api/glossary'):
        assert client.get(path).status_code == 503

    # Guest mode still rejects missing key with 400 and works with X-User-API-Key
    no_key = client.post('/api/translate', json={'file': 'x.txt', 'file_type': 'txt'})
    assert no_key.status_code == 400
    assert no_key.get_json()['error'] == 'API key required in guest mode'

    fake_openai = SimpleNamespace(OpenAI=lambda api_key, base_url=None: SimpleNamespace(
        chat=SimpleNamespace(completions=_FakeCompletions())
    ))
    monkeypatch.setitem(sys.modules, 'openai', fake_openai)
    guest_ok = client.post(
        '/api/retry-paragraph',
        headers={'X-User-API-Key': 'sk-guest-0001'},
        json={'original': '안녕하세요.', 'glossary': []},
    )
    assert guest_ok.status_code == 200
    assert guest_ok.get_json()['status'] == 'success'


def test_guest_mode_strict_byok_and_auth_required_routes(client, mock_firebase, temp_db, tmp_path, monkeypatch):
    for method, path, payload in [
        ('GET', '/api/auth/me', None),
        ('GET', '/api/projects', None),
        ('GET', '/api/api-configs', None),
        ('GET', '/api/prompts', None),
        ('GET', '/api/settings', None),
        ('GET', '/api/glossary', None),
    ]:
        resp = client.open(path, method=method, json=payload)
        assert resp.status_code == 401, f'{method} {path} returned {resp.status_code}'

    # Guest cannot omit API key even when server env var exists
    guest_no_key = client.post('/api/translate', json={'file': 'x.txt', 'file_type': 'txt'})
    assert guest_no_key.status_code == 400
    assert guest_no_key.get_json()['error'] == 'API key required in guest mode'

    guest_extract_no_key = client.post('/api/extract_glossary', json={'files': ['x.txt']})
    assert guest_extract_no_key.status_code == 400
    assert guest_extract_no_key.get_json()['error'] == 'API key required in guest mode'

    # Guest cannot request saved DB config
    assert client.post('/api/translate', json={
        'file': 'x.txt', 'file_type': 'txt', 'api_config_id': 'api_123'
    }).status_code == 401

    sample_txt = tmp_path / 'guest_novel.txt'
    sample_txt.write_text('안녕하세요. 반갑습니다.', encoding='utf-8')

    fake_openai = SimpleNamespace(OpenAI=lambda api_key, base_url=None: SimpleNamespace(
        chat=SimpleNamespace(completions=_FakeCompletions())
    ))
    monkeypatch.setitem(sys.modules, 'openai', fake_openai)

    guest_translate = client.post(
        '/api/translate',
        headers={'X-User-API-Key': 'sk-guest-temp-1111'},
        json={
            'task_id': 'guest_task_1',
            'file': str(sample_txt),
            'file_type': 'txt',
            'use_smart_translator': False,
        },
    )
    assert guest_translate.status_code == 200
    assert guest_translate.get_json()['project_id'] is None

    for _ in range(40):
        prog = client.get('/api/progress/guest_task_1')
        assert prog.status_code == 200
        if prog.get_json()['status'] in ('completed', 'error'):
            break
        time.sleep(0.05)

    with db.get_connection(temp_db) as conn:
        assert conn.execute('SELECT COUNT(*) FROM projects').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM user_api_configs').fetchone()[0] == 0


def test_firebase_auth_token_upsert_config_and_server_key_toggle(client, mock_firebase, temp_db, monkeypatch):
    cfg = client.get('/api/auth/config')
    assert cfg.status_code == 200
    cfg_json = cfg.get_json()
    assert cfg_json == {
        'apiKey': 'fake-web-api-key',
        'authDomain': 'ktale-343ea.firebaseapp.com',
        'projectId': 'ktale-343ea',
        'appId': '1:123456:web:abcdef',
        'authEnabled': True,
    }

    health = client.get('/api/health')
    assert health.status_code == 200
    assert health.headers.get('X-Content-Type-Options') == 'nosniff'
    assert health.headers.get('X-Frame-Options') == 'DENY'
    assert health.get_json()['allow_server_key_for_auth_users'] is False

    # Invalid / expired bearer token rejected with 401
    bad_me = client.get('/api/auth/me', headers={'Authorization': 'Bearer expired-invalid-token'})
    assert bad_me.status_code == 401

    # Valid Firebase bearer token auto-upserts SQLite users row
    me = client.get('/api/auth/me', headers={'Authorization': 'Bearer token-user-a'})
    assert me.status_code == 200
    me_json = me.get_json()
    assert me_json['user']['uid'] == 'uid_alice_001'
    assert me_json['user']['email'] == 'alice@example.com'
    assert me_json['user']['display_name'] == 'Alice Author'
    assert me_json['user']['provider'] == 'google.com'

    stored_user = db.get_user_by_uid('uid_alice_001', db_path=temp_db)
    assert stored_user is not None
    assert stored_user['email'] == 'alice@example.com'

    # Signed-in user cannot fall back to server env key when ALLOW_SERVER_KEY_FOR_AUTH_USERS=false
    no_key = client.post(
        '/api/translate',
        headers={'Authorization': 'Bearer token-user-a'},
        json={'file': 'x.txt', 'file_type': 'txt'},
    )
    assert no_key.status_code == 400

    # When ALLOW_SERVER_KEY_FOR_AUTH_USERS=true, signed-in user resolves server key
    monkeypatch.setenv('ALLOW_SERVER_KEY_FOR_AUTH_USERS', 'true')
    with app_new.app.test_request_context('/api/translate', json={}):
        k, _, _ = app_new._resolve_llm_config({}, user_uid='uid_alice_001')
        assert k == 'sk-server-secret-value'


def test_encrypted_api_configs_and_saved_prompts_with_isolation(client, mock_firebase, temp_db, monkeypatch):
    monkeypatch.setenv('ALLOW_SERVER_KEY_FOR_AUTH_USERS', 'false')
    monkeypatch.setenv('DEEPSEEK_API_KEY', '')

    headers_a = {'Authorization': 'Bearer token-user-a'}
    headers_b = {'Authorization': 'Bearer token-user-b'}

    # Auto-upsert both users via /api/auth/me
    assert client.get('/api/auth/me', headers=headers_a).status_code == 200
    assert client.get('/api/auth/me', headers=headers_b).status_code == 200

    secret_key = 'sk-usera-top-secret-4321'
    create_cfg = client.post(
        '/api/api-configs',
        headers=headers_a,
        json={
            'label': 'Main DeepSeek',
            'provider': 'deepseek',
            'base_url': 'https://api.deepseek.com',
            'model_name': 'deepseek-chat',
            'api_key': secret_key,
            'is_default': True,
        },
    )
    assert create_cfg.status_code == 201
    create_body = create_cfg.get_data(as_text=True)
    assert secret_key not in create_body
    assert 'api_key_encrypted' not in create_body
    cfg_json = create_cfg.get_json()['config']
    assert cfg_json['masked_key'] == '****4321'
    assert cfg_json['has_api_key'] is True
    cfg_id = cfg_json['id']

    with db.get_connection(temp_db) as conn:
        raw_row = conn.execute('SELECT api_key_encrypted FROM user_api_configs WHERE id = ?', (cfg_id,)).fetchone()
        assert raw_row['api_key_encrypted'] != secret_key
        assert secret_key not in raw_row['api_key_encrypted']
        assert crypto.decrypt_secret(raw_row['api_key_encrypted']) == secret_key

    list_cfg = client.get('/api/api-configs', headers=headers_a)
    assert list_cfg.status_code == 200
    assert secret_key not in list_cfg.get_data(as_text=True)
    assert 'api_key_encrypted' not in list_cfg.get_data(as_text=True)

    upd_cfg = client.put(f'/api/api-configs/{cfg_id}', headers=headers_a, json={'label': 'Updated DeepSeek'})
    assert upd_cfg.status_code == 200
    assert upd_cfg.get_json()['config']['label'] == 'Updated DeepSeek'
    assert upd_cfg.get_json()['config']['masked_key'] == '****4321'

    # Clone existing config with a different model without re-sending raw api_key
    clone_cfg = client.post(
        '/api/api-configs',
        headers=headers_a,
        json={
            'label': 'DeepSeek Reasoner Clone',
            'source_config_id': cfg_id,
            'model_name': 'deepseek-reasoner',
            'is_default': False,
        },
    )
    assert clone_cfg.status_code == 201
    clone_data = clone_cfg.get_json()['config']
    clone_id = clone_data['id']
    assert clone_data['model_name'] == 'deepseek-reasoner'
    assert clone_data['base_url'] == 'https://api.deepseek.com'
    assert clone_data['masked_key'] == '****4321'
    with app_new.app.test_request_context('/api/translate', json={'api_config_id': clone_id}):
        c_key, c_url, c_model = app_new._resolve_llm_config({'api_config_id': clone_id}, user_uid='uid_alice_001')
        assert c_key == secret_key
        assert c_url == 'https://api.deepseek.com'
        assert c_model == 'deepseek-reasoner'
    # Cross-user clone must be forbidden
    assert client.post(
        '/api/api-configs',
        headers=headers_b,
        json={'label': 'Steal Key', 'source_config_id': cfg_id, 'model_name': 'gpt-4o'},
    ).status_code == 403
    assert client.delete(f'/api/api-configs/{clone_id}', headers=headers_a).status_code == 200

    create_prm = client.post(
        '/api/prompts',
        headers=headers_a,
        json={
            'name': 'Wuxia Traditional',
            'category': 'translation',
            'system_prompt': 'Use literary Traditional Chinese.',
            'user_prompt': 'Preserve honorifics.',
            'is_default': True,
        },
    )
    assert create_prm.status_code == 201
    prm_id = create_prm.get_json()['prompt']['id']
    assert len(client.get('/api/prompts?category=translation', headers=headers_a).get_json()['prompts']) == 1
    assert client.put(f'/api/prompts/{prm_id}', headers=headers_a, json={'name': 'Wuxia v2'}).status_code == 200

    with app_new.app.test_request_context('/api/translate', json={'api_config_id': cfg_id, 'prompt_id': prm_id}):
        resolved_key, resolved_url, resolved_model = app_new._resolve_llm_config(
            {'api_config_id': cfg_id}, user_uid='uid_alice_001'
        )
        resolved_prompt = app_new._resolve_prompt({'prompt_id': prm_id}, user_uid='uid_alice_001')
        assert resolved_key == secret_key
        assert resolved_url == 'https://api.deepseek.com'
        assert resolved_model == 'deepseek-chat'
        assert 'Use literary Traditional Chinese.' in resolved_prompt
        assert 'Preserve honorifics.' in resolved_prompt

    proj_a = db.create_project('uid_alice_001', 'a.txt', 'txt', db_path=temp_db)
    pid_a = proj_a['id']

    # Strict cross-UID isolation
    assert client.get('/api/api-configs', headers=headers_b).get_json()['configs'] == []
    assert client.get('/api/prompts', headers=headers_b).get_json()['prompts'] == []
    assert client.get('/api/projects', headers=headers_b).get_json()['projects'] == []

    assert client.get(f'/api/api-configs/{cfg_id}', headers=headers_b).status_code == 403
    assert client.put(f'/api/api-configs/{cfg_id}', headers=headers_b, json={'label': 'hijack'}).status_code == 403
    assert client.delete(f'/api/api-configs/{cfg_id}', headers=headers_b).status_code == 403

    assert client.get(f'/api/prompts/{prm_id}', headers=headers_b).status_code == 403
    assert client.put(f'/api/prompts/{prm_id}', headers=headers_b, json={'name': 'hijack'}).status_code == 403
    assert client.delete(f'/api/prompts/{prm_id}', headers=headers_b).status_code == 403

    assert client.get(f'/api/projects/{pid_a}', headers=headers_b).status_code == 403
    assert client.delete(f'/api/projects/{pid_a}', headers=headers_b).status_code == 403
    assert client.post('/api/translate', headers=headers_b, json={
        'file': 'x.txt', 'file_type': 'txt', 'api_config_id': cfg_id
    }).status_code == 403
    assert client.post('/api/retry-paragraph', headers=headers_b, json={
        'original': '안녕', 'prompt_id': prm_id
    }).status_code == 403

    assert client.delete(f'/api/prompts/{prm_id}', headers=headers_a).status_code == 200
    assert client.delete(f'/api/api-configs/{cfg_id}', headers=headers_a).status_code == 200
    assert client.delete(f'/api/projects/{pid_a}', headers=headers_a).status_code == 200


def test_chunk_checkpoint_and_hash_reuse_on_resume(temp_db):
    user = db.upsert_user(
        uid='uid_translator_01',
        email='translator@example.com',
        display_name='Translator',
        provider='password',
        db_path=temp_db,
    )
    proj = db.create_project(
        user_uid=user['uid'],
        filename='resume.txt',
        file_type='txt',
        status='processing',
        db_path=temp_db,
    )
    pid = proj['id']

    db.upsert_chunk(pid, 0, 0, '첫 번째 문단입니다.', '這是第一段。', status='completed', user_uid=user['uid'], db_path=temp_db)
    db.upsert_chunk(pid, 0, 99, '세 번째 문단입니다.', '這是快取第三段。', status='completed', user_uid=user['uid'], db_path=temp_db)

    paragraphs = [
        {'index': 0, 'text': '첫 번째 문단입니다.'},
        {'index': 1, 'text': '두 번째 문단입니다.'},
        {'index': 2, 'text': '세 번째 문단입니다.'},
    ]

    fake_completions = _FakeCompletions()
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=fake_completions))

    translator = SmartTranslator(
        client=fake_client,
        model='deepseek-chat',
        glossary_dict={},
        chunk_size=10,
        use_adaptive_chunking=False,
    )

    results = translator.translate_paragraphs(
        paragraphs,
        project_id=pid,
        user_uid=user['uid'],
        db_path=temp_db,
    )

    assert [r['text'] for r in results] == ['這是第一段。', '這是第1段的完整中文翻譯。', '這是快取第三段。']
    assert len(fake_completions.calls) == 1
    assert '"0":"두 번째 문단입니다."' in fake_completions.calls[0]
    assert '첫 번째 문단입니다.' not in fake_completions.calls[0]
    assert '세 번째 문단입니다.' not in fake_completions.calls[0]
    assert translator.stats['resumed_from_cache'] == 2

    stored = {c['chunk_idx']: c for c in db.get_chunks(pid, user_uid=user['uid'], db_path=temp_db)}
    assert stored[1]['translated_text'] == '這是第1段的完整中文翻譯。'
    assert stored[1]['status'] == 'completed'


def test_per_stage_dropdown_settings_persistence_and_isolation(client, mock_firebase):
    headers_a = {'Authorization': 'Bearer token-user-a'}
    headers_b = {'Authorization': 'Bearer token-user-b'}
    assert client.get('/api/auth/me', headers=headers_a).status_code == 200
    assert client.get('/api/auth/me', headers=headers_b).status_code == 200

    stage_settings = {
        'extract_api_config_id': 'api_ext_1',
        'review_api_config_id': 'api_rev_2',
        'translate_api_config_id': 'api_trn_3',
        'extract_prompt_id': 'prm_ext_1',
        'review_prompt_id': 'prm_rev_2',
        'translate_prompt_id': 'prm_trn_3',
    }
    put_a = client.put('/api/settings', headers=headers_a, json={'settings': stage_settings})
    assert put_a.status_code == 200
    for k, v in stage_settings.items():
        assert put_a.get_json()['settings'][k] == v

    # User A retrieves all 6 keys; User B cannot see them
    get_a = client.get('/api/settings', headers=headers_a).get_json()['settings']
    assert all(get_a[k] == v for k, v in stage_settings.items())
    get_b = client.get('/api/settings', headers=headers_b).get_json()['settings']
    assert get_b == {}

    # Clearing back to manual/none ("") or null overwrites previous saved IDs cleanly
    clear_a = client.put(
        '/api/settings',
        headers=headers_a,
        json={'settings': {'extract_api_config_id': '', 'translate_prompt_id': None}},
    )
    assert clear_a.status_code == 200
    after_a = client.get('/api/settings', headers=headers_a).get_json()['settings']
    assert after_a['extract_api_config_id'] == ''
    assert after_a['translate_prompt_id'] == ''
    assert after_a['translate_api_config_id'] == 'api_trn_3'
