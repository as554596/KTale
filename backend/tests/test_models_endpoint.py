# -*- coding: utf-8 -*-
"""Offline tests for POST /api/models/list and multi-provider normalization across LLM pipelines."""

import io
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import urllib.error
import urllib.request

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
from glossary_extractor_llm import GlossaryExtractor  # noqa: E402
from glossary_review_engine import GlossaryReviewEngine  # noqa: E402
from smart_translator import SmartTranslator  # noqa: E402
from smart_translator_txt import translate_txt_smart  # noqa: E402


TOKEN_MAP = {
    'token-alice': {
        'uid': 'uid_alice_models',
        'email': 'alice@example.com',
        'name': 'Alice',
        'firebase': {'sign_in_provider': 'google.com'},
    },
    'token-bob': {
        'uid': 'uid_bob_models',
        'email': 'bob@example.com',
        'name': 'Bob',
        'firebase': {'sign_in_provider': 'password'},
    },
}


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    db_file = tmp_path / 'models_test.db'
    monkeypatch.setenv('DB_PATH', str(db_file))
    monkeypatch.setenv('DATA_ENCRYPTION_KEY', TEST_FERNET_KEY)
    db.init_db(str(db_file))
    return str(db_file)


@pytest.fixture()
def mock_firebase(monkeypatch):
    monkeypatch.setattr(auth, 'is_auth_enabled', lambda: True)

    def _fake_verify(token):
        if token in TOKEN_MAP:
            return dict(TOKEN_MAP[token])
        raise ValueError('Invalid token')

    monkeypatch.setattr(auth.firebase_auth, 'verify_id_token', _fake_verify)


@pytest.fixture()
def client(temp_db, mock_firebase, monkeypatch):
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'sk-server-env-never-leak')
    monkeypatch.setenv('ALLOW_SERVER_KEY_FOR_AUTH_USERS', 'false')
    monkeypatch.setenv('MAX_REQUESTS_PER_MINUTE', '60')
    with app_new._rate_limit_lock:
        app_new._rate_limit_buckets.clear()
    app_new.app.config['TESTING'] = True
    with app_new.app.test_client() as c:
        yield c


class _FakeHttpResponse:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode('utf-8')

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_models_list_normalizes_providers_and_parses_response(client, monkeypatch):
    captured_requests = []

    def _fake_urlopen(req, timeout=15):
        captured_requests.append((req.full_url, {k.lower(): v for k, v in req.header_items()}))
        if 'openrouter.ai' in req.full_url:
            return _FakeHttpResponse({
                'data': [
                    {'id': 'openai/gpt-4o', 'name': 'OpenAI: GPT-4o', 'context_length': 128000},
                    {'id': 'anthropic/claude-3.5-sonnet', 'name': 'Claude 3.5 Sonnet', 'top_provider': {'context_length': 200000}},
                ]
            })
        if 'deepinfra.com' in req.full_url:
            return _FakeHttpResponse({
                'data': [
                    {'id': 'Qwen/Qwen2.5-72B-Instruct', 'max_model_len': 32768},
                ]
            })
        return _FakeHttpResponse({
            'data': [
                {'id': 'deepseek-reasoner'},
                {'id': 'deepseek-chat'},
            ]
        })

    monkeypatch.setattr(urllib.request, 'urlopen', _fake_urlopen)

    # DeepSeek trailing slash normalized without force-appending /v1
    r_ds = client.post(
        '/api/models/list',
        headers={'X-User-API-Key': 'sk-ds-key'},
        json={'base_url': 'https://api.deepseek.com///'},
    )
    assert r_ds.status_code == 200
    assert r_ds.get_json()['models'] == [
        {'id': 'deepseek-chat', 'name': 'deepseek-chat', 'context_length': None},
        {'id': 'deepseek-reasoner', 'name': 'deepseek-reasoner', 'context_length': None},
    ]
    assert captured_requests[-1][0] == 'https://api.deepseek.com/models'
    assert captured_requests[-1][1]['authorization'] == 'Bearer sk-ds-key'

    # OpenRouter unauthenticated public lookup allowed + attaches HTTP-Referer & X-Title
    r_or = client.post(
        '/api/models/list',
        json={'base_url': 'https://openrouter.ai/api/v1/'},
    )
    assert r_or.status_code == 200
    or_models = r_or.get_json()['models']
    assert [m['id'] for m in or_models] == ['anthropic/claude-3.5-sonnet', 'openai/gpt-4o']
    assert or_models[0]['context_length'] == 200000
    assert or_models[1]['context_length'] == 128000
    assert captured_requests[-1][0] == 'https://openrouter.ai/api/v1/models'
    assert captured_requests[-1][1]['x-title'] == 'KTale'
    assert 'http-referer' in captured_requests[-1][1]

    # DeepInfra keeps /v1/openai prefix intact
    r_di = client.post(
        '/api/models/list',
        headers={'X-User-API-Key': 'sk-di-key'},
        json={'base_url': 'https://api.deepinfra.com/v1/openai/'},
    )
    assert r_di.status_code == 200
    assert captured_requests[-1][0] == 'https://api.deepinfra.com/v1/openai/models'
    assert r_di.get_json()['models'][0]['context_length'] == 32768

    # Localhost OpenAI-compatible server allowed without key
    r_local = client.post(
        '/api/models/list',
        json={'base_url': 'http://localhost:11434/v1/'},
    )
    assert r_local.status_code == 200
    assert captured_requests[-1][0] == 'http://localhost:11434/v1/models'


def test_models_list_security_guest_rules_and_login_isolation(client, temp_db, monkeypatch):
    # Invalid URLs and cloud metadata IP blocked with 400
    for bad_url in (
        '',
        'ftp://api.deepseek.com',
        'file:///etc/passwd',
        'http://169.254.169.254/latest/meta-data',
        'https://169.254.169.254/v1',
        'http://169.254.10.20/v1',
        'http://user:pass@example.com/v1',
    ):
        resp = client.post('/api/models/list', headers={'X-User-API-Key': 'sk-any'}, json={'base_url': bad_url})
        assert resp.status_code == 400, f'{bad_url!r} returned {resp.status_code}'

    # Guest requires X-User-API-Key for DeepSeek / DeepInfra / custom remote URLs (never falls back to env key)
    no_key_ds = client.post('/api/models/list', json={'base_url': 'https://api.deepseek.com'})
    assert no_key_ds.status_code == 400
    no_key_di = client.post('/api/models/list', json={'base_url': 'https://api.deepinfra.com/v1/openai'})
    assert no_key_di.status_code == 400

    # Guest cannot supply api_config_id
    guest_cfg = client.post('/api/models/list', json={'base_url': 'https://api.deepseek.com', 'api_config_id': 'api_x'})
    assert guest_cfg.status_code == 401

    # Logged-in users A and B
    headers_a = {'Authorization': 'Bearer token-alice'}
    headers_b = {'Authorization': 'Bearer token-bob'}
    assert client.get('/api/auth/me', headers=headers_a).status_code == 200
    assert client.get('/api/auth/me', headers=headers_b).status_code == 200

    secret_key = 'sk-alice-encrypted-secret-9999'
    created = client.post(
        '/api/api-configs',
        headers=headers_a,
        json={
            'label': 'Alice OpenRouter',
            'provider': 'openrouter',
            'base_url': 'https://openrouter.ai/api/v1/',
            'model_name': 'openai/gpt-4o',
            'api_key': secret_key,
            'is_default': True,
        },
    )
    assert created.status_code == 201
    cfg_id = created.get_json()['config']['id']

    seen = {}

    def _fake_urlopen(req, timeout=15):
        seen['url'] = req.full_url
        seen['headers'] = {k.lower(): v for k, v in req.header_items()}
        return _FakeHttpResponse({'data': [{'id': 'openai/gpt-4o', 'name': 'GPT-4o'}]})

    monkeypatch.setattr(urllib.request, 'urlopen', _fake_urlopen)

    # Alice resolves decrypted api_config_id cleanly and key is never returned
    ok_a = client.post('/api/models/list', headers=headers_a, json={'api_config_id': cfg_id})
    assert ok_a.status_code == 200
    assert secret_key not in ok_a.get_data(as_text=True)
    assert seen['url'] == 'https://openrouter.ai/api/v1/models'
    assert seen['headers']['authorization'] == f'Bearer {secret_key}'
    assert seen['headers']['x-title'] == 'KTale'

    # Bob cannot use Alice's api_config_id
    deny_b = client.post('/api/models/list', headers=headers_b, json={'api_config_id': cfg_id})
    assert deny_b.status_code == 403

    # Upstream 401 error propagates cleanly without leaking key
    def _fake_401(req, timeout=15):
        raise urllib.error.HTTPError(req.full_url, 401, 'Unauthorized', hdrs=None, fp=io.BytesIO(b'bad key'))

    monkeypatch.setattr(urllib.request, 'urlopen', _fake_401)
    err_401 = client.post('/api/models/list', headers=headers_a, json={'api_config_id': cfg_id})
    assert err_401.status_code == 401
    assert secret_key not in err_401.get_data(as_text=True)


def test_openrouter_headers_and_url_normalization_across_pipelines(tmp_path, monkeypatch):
    client_calls = []

    class _FakeCompletions:
        def create(self, **kwargs):
            client_calls.append(('create', kwargs))
            return SimpleNamespace(
                usage=SimpleNamespace(total_tokens=5),
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"index": 0, "text": "中文譯文"}'))],
            )

    def _fake_openai_ctor(**kwargs):
        client_calls.append(('ctor', kwargs))
        return SimpleNamespace(
            base_url=kwargs.get('base_url'),
            chat=SimpleNamespace(completions=_FakeCompletions()),
        )

    import openai
    monkeypatch.setattr(openai, 'OpenAI', _fake_openai_ctor)

    # 1. GlossaryExtractor
    ext = GlossaryExtractor('sk-or', base_url='https://openrouter.ai/api/v1/', model='openai/gpt-4o')
    assert ext.client.base_url == 'https://openrouter.ai/api/v1'
    ctor_kwargs = client_calls[-1][1]
    assert ctor_kwargs['default_headers']['X-Title'] == 'KTale'
    assert 'HTTP-Referer' in ctor_kwargs['default_headers']

    # 2. translate_txt_smart + SmartTranslator
    sample = tmp_path / 'or_test.txt'
    sample.write_text('안녕하세요.', encoding='utf-8')
    out_path, _ = translate_txt_smart(
        str(sample),
        [],
        'sk-or',
        base_url='https://openrouter.ai/api/v1/',
        model='anthropic/claude-3.5-sonnet',
    )
    assert os.path.exists(out_path)
    txt_ctors = [c[1] for c in client_calls if c[0] == 'ctor']
    assert txt_ctors[-1]['base_url'] == 'https://openrouter.ai/api/v1'
    assert txt_ctors[-1]['default_headers']['X-Title'] == 'KTale'
    create_calls = [c[1] for c in client_calls if c[0] == 'create']
    assert create_calls[-1]['extra_headers']['X-Title'] == 'KTale'

    # 3. GlossaryReviewEngine extra_headers on OpenRouter client
    or_client = _fake_openai_ctor(api_key='sk-or', base_url='https://openrouter.ai/api/v1')
    rev = GlossaryReviewEngine(or_client, 'openai/gpt-4o')
    rev._review_batch([{'src': '노아', 'dst': '諾亞', 'info': '男性人名'}], novel_background='')
    assert client_calls[-1][0] == 'create'
    assert client_calls[-1][1]['extra_headers']['X-Title'] == 'KTale'


def test_models_test_providers_errors_and_ownership(client, temp_db, monkeypatch):
    seen_calls = []

    def _fake_urlopen(req, timeout=15):
        seen_calls.append({
            'url': req.full_url,
            'headers': {k.lower(): v for k, v in req.header_items()},
            'body': json.loads(req.data.decode('utf-8')),
            'timeout': timeout,
        })
        return _FakeHttpResponse({'id': 'chatcmpl-1', 'choices': [{'message': {'content': 'pong'}}]})

    monkeypatch.setattr(urllib.request, 'urlopen', _fake_urlopen)

    # 1. Guest mode succeeds with X-User-API-Key for DeepSeek, OpenRouter (with headers), and DeepInfra
    for base_url, model, key in [
        ('https://api.deepseek.com/', 'deepseek-chat', 'sk-ds-test'),
        ('https://openrouter.ai/api/v1/', 'openai/gpt-4o', 'sk-or-test'),
        ('https://api.deepinfra.com/v1/openai/', 'Qwen/Qwen2.5-72B-Instruct', 'sk-di-test'),
    ]:
        r = client.post(
            '/api/models/test',
            headers={'X-User-API-Key': key},
            json={'base_url': base_url, 'model': model},
        )
        assert r.status_code == 200
        body = r.get_json()
        assert body['ok'] is True
        assert body['model'] == model
        assert isinstance(body['latency_ms'], int) and body['latency_ms'] >= 1
        assert body['message'] == '連線成功'
        assert key not in r.get_data(as_text=True)

    assert seen_calls[0]['url'] == 'https://api.deepseek.com/chat/completions'
    assert seen_calls[1]['url'] == 'https://openrouter.ai/api/v1/chat/completions'
    assert seen_calls[1]['headers']['x-title'] == 'KTale'
    assert 'http-referer' in seen_calls[1]['headers']
    assert seen_calls[2]['url'] == 'https://api.deepinfra.com/v1/openai/chat/completions'
    assert seen_calls[1]['body']['max_tokens'] == 1
    assert seen_calls[1]['body']['messages'] == [{'role': 'user', 'content': 'ping'}]

    # 2. Guest mode requires X-User-API-Key (except localhost) and blocks metadata IPs
    no_key = client.post('/api/models/test', json={'base_url': 'https://api.deepseek.com', 'model': 'deepseek-chat'})
    assert no_key.status_code == 400
    assert no_key.get_json()['ok'] is False
    assert no_key.get_json()['error'] == 'API key required in guest mode'

    no_key_or = client.post('/api/models/test', json={'base_url': 'https://openrouter.ai/api/v1', 'model': 'openai/gpt-4o'})
    assert no_key_or.status_code == 400

    local_ok = client.post('/api/models/test', json={'base_url': 'http://127.0.0.1:11434/v1', 'model': 'qwen2.5'})
    assert local_ok.status_code == 200

    bad_ip = client.post(
        '/api/models/test',
        headers={'X-User-API-Key': 'sk-any'},
        json={'base_url': 'http://169.254.169.254/latest/meta-data', 'model': 'x'},
    )
    assert bad_ip.status_code == 400
    assert bad_ip.get_json()['ok'] is False

    # 3. Upstream 401, 404, and timeout map cleanly to Traditional Chinese error payloads
    def _raise_401(req, timeout=15):
        raise urllib.error.HTTPError(req.full_url, 401, 'Unauthorized', hdrs=None, fp=io.BytesIO(b''))

    monkeypatch.setattr(urllib.request, 'urlopen', _raise_401)
    r401 = client.post(
        '/api/models/test',
        headers={'X-User-API-Key': 'sk-bad'},
        json={'base_url': 'https://api.deepseek.com', 'model': 'deepseek-chat'},
    )
    assert r401.status_code == 401
    assert r401.get_json()['ok'] is False
    assert '金鑰無效' in r401.get_json()['error']

    def _raise_404(req, timeout=15):
        raise urllib.error.HTTPError(req.full_url, 404, 'Not Found', hdrs=None, fp=io.BytesIO(b''))

    monkeypatch.setattr(urllib.request, 'urlopen', _raise_404)
    r404 = client.post(
        '/api/models/test',
        headers={'X-User-API-Key': 'sk-ok'},
        json={'base_url': 'https://api.deepseek.com', 'model': 'nonexistent-model'},
    )
    assert r404.status_code == 404
    assert r404.get_json()['ok'] is False
    assert '模型不存在' in r404.get_json()['error']

    def _raise_timeout(req, timeout=15):
        raise TimeoutError('timed out')

    monkeypatch.setattr(urllib.request, 'urlopen', _raise_timeout)
    r504 = client.post(
        '/api/models/test',
        headers={'X-User-API-Key': 'sk-ok'},
        json={'base_url': 'https://api.deepseek.com', 'model': 'deepseek-chat'},
    )
    assert r504.status_code == 504
    assert r504.get_json()['ok'] is False
    assert '逾時' in r504.get_json()['error']

    # 4. Login Mode enforces user_uid ownership on api_config_id
    monkeypatch.setattr(urllib.request, 'urlopen', _fake_urlopen)
    headers_a = {'Authorization': 'Bearer token-alice'}
    headers_b = {'Authorization': 'Bearer token-bob'}
    assert client.get('/api/auth/me', headers=headers_a).status_code == 200
    assert client.get('/api/auth/me', headers=headers_b).status_code == 200

    secret_key = 'sk-alice-test-secret-7777'
    cfg_resp = client.post(
        '/api/api-configs',
        headers=headers_a,
        json={
            'label': 'Alice Config',
            'provider': 'openrouter',
            'base_url': 'https://openrouter.ai/api/v1',
            'model_name': 'openai/gpt-4o',
            'api_key': secret_key,
            'is_default': True,
        },
    )
    cfg_id = cfg_resp.get_json()['config']['id']

    # Guest rejected with 401
    assert client.post('/api/models/test', json={'api_config_id': cfg_id}).status_code == 401
    # Bob rejected with 403
    assert client.post('/api/models/test', headers=headers_b, json={'api_config_id': cfg_id}).status_code == 403
    # Alice succeeds with decrypted key and no secret returned
    ok_a = client.post('/api/models/test', headers=headers_a, json={'api_config_id': cfg_id})
    assert ok_a.status_code == 200
    assert ok_a.get_json()['ok'] is True
    assert secret_key not in ok_a.get_data(as_text=True)
    assert seen_calls[-1]['headers']['authorization'] == f'Bearer {secret_key}'
