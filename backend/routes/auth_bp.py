# -*- coding: utf-8 -*-
"""Auth config, user settings, saved API configs, saved prompts, and model discovery/test routes."""
import json
import time
import urllib.error
import urllib.request

from flask import Blueprint, g, jsonify, request

import auth
import crypto
import db
from app_state import (
    _get_server_api_key,
    _is_localhost_url,
    _is_openrouter_url,
    _is_server_key_allowed_for_auth_users,
    _is_unauthenticated_models_allowed,
    _normalize_base_url,
    _openrouter_headers,
    _validate_model_discovery_url,
    rate_limit,
)

auth_bp = Blueprint('auth_bp', __name__)


@auth_bp.route('/api/auth/config', methods=['GET'])
def auth_config():
    return jsonify(auth.get_firebase_web_config())


@auth_bp.route('/api/auth/me', methods=['GET'])
def auth_me():
    uid = g.current_user['uid']
    configs = db.list_api_configs(uid)
    return jsonify({
        'status': 'success',
        'user': g.current_user,
        'server_key_configured': _is_server_key_allowed_for_auth_users() and bool(_get_server_api_key()),
        'has_saved_api_config': any(c.get('has_api_key') for c in configs),
        'byok_supported': True,
    })


@auth_bp.route('/api/settings', methods=['GET', 'PUT'])
def api_settings():
    user_uid = g.current_user['uid']
    if request.method == 'GET':
        return jsonify({'status': 'success', 'settings': db.get_all_settings(user_uid)})
    data = request.get_json(silent=True) or {}
    incoming = data.get('settings', data)
    cleaned = {}
    if isinstance(incoming, dict):
        cleaned = {str(k): ('' if v is None else v) for k, v in incoming.items()}
    saved = db.set_settings(user_uid, cleaned)
    return jsonify({'status': 'success', 'settings': saved})


@auth_bp.route('/api/api-configs', methods=['GET', 'POST'])
def api_configs_collection():
    user_uid = g.current_user['uid']
    if request.method == 'GET':
        return jsonify({'status': 'success', 'configs': db.list_api_configs(user_uid)})

    data = request.get_json(silent=True) or {}
    source_config_id = (data.get('source_config_id') or '').strip()
    src_cfg = None
    if source_config_id:
        ownership = db.check_api_config_ownership(source_config_id, user_uid)
        if ownership == 'not_found':
            return jsonify({'status': 'error', 'error': '來源配置不存在'}), 404
        if ownership == 'forbidden':
            return jsonify({'status': 'error', 'error': '無權存取來源 API 配置'}), 403
        src_cfg = db.get_api_config(source_config_id, user_uid, include_encrypted=True)
        if not src_cfg:
            return jsonify({'status': 'error', 'error': '來源配置不存在'}), 404

    label = (data.get('label') or '').strip()
    provider = (data.get('provider') or (src_cfg.get('provider') if src_cfg else None) or 'deepseek').strip()
    raw_base_url = (data.get('base_url') or (src_cfg.get('base_url') if src_cfg else None) or 'https://api.deepseek.com')
    base_url = _normalize_base_url(raw_base_url)
    model_name = (data.get('model_name') or data.get('model') or 'deepseek-chat').strip()
    raw_key = (data.get('api_key') or '').strip()
    is_default = bool(data.get('is_default', False))

    if not label:
        return jsonify({'status': 'error', 'error': '請輸入 API 配置名稱'}), 400
    if not raw_key and not src_cfg:
        return jsonify({'status': 'error', 'error': '請輸入 API Key'}), 400
    if not (base_url.startswith('http://') or base_url.startswith('https://')):
        return jsonify({'status': 'error', 'error': 'API URL 必須以 http:// 或 https:// 開頭'}), 400

    if raw_key:
        from app_state import parse_api_keys
        keys = parse_api_keys(raw_key)
        norm_raw = '\n'.join(keys) if keys else raw_key
        encrypted = crypto.encrypt_secret(norm_raw)
        first_k = keys[0] if keys else raw_key
        tail = first_k[-4:] if len(first_k) >= 4 else first_k
        last4 = f"{tail} (+{len(keys) - 1}輪詢)" if len(keys) > 1 else tail
    else:
        encrypted = src_cfg.get('api_key_encrypted') or ''
        last4 = src_cfg.get('key_last4') or ''
        if not encrypted:
            return jsonify({'status': 'error', 'error': '來源配置未包含已保存金鑰，請輸入 API Key'}), 400

    created = db.create_api_config(
        user_uid=user_uid,
        label=label,
        provider=provider,
        base_url=base_url,
        model_name=model_name,
        api_key_encrypted=encrypted,
        key_last4=last4,
        is_default=is_default,
    )
    return jsonify({'status': 'success', 'config': created}), 201


@auth_bp.route('/api/api-configs/<config_id>', methods=['GET', 'PUT', 'DELETE'])
def api_config_item(config_id):
    user_uid = g.current_user['uid']
    ownership = db.check_api_config_ownership(config_id, user_uid)
    if ownership == 'not_found':
        return jsonify({'status': 'error', 'error': 'API 配置不存在'}), 404
    if ownership == 'forbidden':
        return jsonify({'status': 'error', 'error': '無權訪問該 API 配置'}), 403

    if request.method == 'GET':
        cfg = db.get_api_config(config_id, user_uid, include_encrypted=False)
        return jsonify({'status': 'success', 'config': cfg})

    if request.method == 'DELETE':
        db.delete_api_config(config_id, user_uid)
        return jsonify({'status': 'success'})

    data = request.get_json(silent=True) or {}
    label = data.get('label')
    if label is not None:
        label = label.strip()
        if not label:
            return jsonify({'status': 'error', 'error': 'API 配置名稱不能為空'}), 400
    base_url = data.get('base_url')
    if base_url is not None:
        base_url = _normalize_base_url(base_url)
        if not (base_url.startswith('http://') or base_url.startswith('https://')):
            return jsonify({'status': 'error', 'error': 'API URL 必須以 http:// 或 https:// 開頭'}), 400

    raw_key = (data.get('api_key') or '').strip() if 'api_key' in data else ''
    from app_state import parse_api_keys
    keys = parse_api_keys(raw_key) if raw_key else []
    norm_raw = '\n'.join(keys) if keys else raw_key
    encrypted = crypto.encrypt_secret(norm_raw) if norm_raw else None
    if keys:
        tail = keys[0][-4:] if len(keys[0]) >= 4 else keys[0]
        last4 = f"{tail} (+{len(keys) - 1}輪詢)" if len(keys) > 1 else tail
    else:
        last4 = (raw_key[-4:] if len(raw_key) >= 4 else raw_key) if raw_key else None
    model_name = data.get('model_name', data.get('model'))

    updated = db.update_api_config(
        config_id=config_id,
        user_uid=user_uid,
        label=label,
        provider=data.get('provider'),
        base_url=base_url,
        model_name=model_name.strip() if isinstance(model_name, str) else None,
        api_key_encrypted=encrypted,
        key_last4=last4,
        is_default=data.get('is_default'),
    )
    return jsonify({'status': 'success', 'config': updated})


def _parse_models_payload(payload) -> list:
    raw_items = payload.get('data') if isinstance(payload, dict) else payload
    if not isinstance(raw_items, list):
        return []
    seen = set()
    models = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get('id') or '').strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        name = str(item.get('name') or model_id).strip() or model_id
        ctx = item.get('context_length')
        if ctx is None:
            ctx = item.get('max_model_len')
        if ctx is None and isinstance(item.get('top_provider'), dict):
            ctx = item['top_provider'].get('context_length')
        try:
            ctx_val = int(ctx) if ctx is not None else None
        except (TypeError, ValueError):
            ctx_val = None
        models.append({'id': model_id, 'name': name, 'context_length': ctx_val})
    models.sort(key=lambda m: m['id'].lower())
    return models


def _resolve_proxy_credentials(data, user_uid: str):
    """Resolve api_key and saved_cfg for model list/test endpoints without exposing secrets."""
    raw_cfg_id = data.get('api_config_id')
    api_config_id = str(raw_cfg_id).strip() if raw_cfg_id is not None and str(raw_cfg_id).strip() else ''

    if api_config_id:
        if not user_uid:
            return '', None, ({'ok': False, 'status': 'error', 'status_code': 401, 'error': 'Unauthorized'}, 401)
        ownership = db.check_api_config_ownership(api_config_id, user_uid)
        if ownership == 'not_found':
            return '', None, ({'ok': False, 'status': 'error', 'status_code': 404, 'error': '指定的 API 配置不存在'}, 404)
        if ownership == 'forbidden':
            return '', None, ({'ok': False, 'status': 'error', 'status_code': 403, 'error': '無權使用該 API 配置'}, 403)
        saved_cfg = db.get_api_config(api_config_id, user_uid, include_encrypted=True)
        api_key = ''
        if saved_cfg and saved_cfg.get('api_key_encrypted'):
            api_key = crypto.decrypt_secret(saved_cfg['api_key_encrypted'])
        return api_key, saved_cfg, None

    api_key = (request.headers.get('X-User-API-Key') or '').strip()
    return api_key, None, None


@auth_bp.route('/api/models/list', methods=['POST'])
@rate_limit
def list_upstream_models():
    """Proxy OpenAI-compatible GET {base_url}/models without exposing keys to the browser."""
    data = request.get_json(silent=True) or {}
    user_uid = g.current_user['uid'] if g.current_user else None

    api_key, saved_cfg, err_resp = _resolve_proxy_credentials(data, user_uid)
    if err_resp:
        body, code = err_resp
        return jsonify(body), code

    cfg_base_url = (saved_cfg.get('base_url') or '') if saved_cfg else ''
    raw_base_url = (data.get('base_url') or '').strip() or cfg_base_url
    normalized_base, url_err = _validate_model_discovery_url(raw_base_url)
    if url_err:
        return jsonify({'status': 'error', 'error': url_err}), 400

    if not api_key and not _is_unauthenticated_models_allowed(normalized_base):
        return jsonify({'status': 'error', 'error': '需要提供 API Key（或使用 OpenRouter / 本地端點）'}), 400

    headers = {
        'Accept': 'application/json',
        'User-Agent': 'KTale/1.0',
    }
    if api_key:
        from app_state import parse_api_keys
        keys = parse_api_keys(api_key)
        headers['Authorization'] = f'Bearer {keys[0] if keys else api_key}'
    if _is_openrouter_url(normalized_base):
        headers.update(_openrouter_headers())

    models_url = f'{normalized_base}/models'
    req = urllib.request.Request(models_url, headers=headers, method='GET')
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw_body = resp.read().decode('utf-8', errors='replace')
        payload = json.loads(raw_body)
        models = _parse_models_payload(payload)
        return jsonify({
            'status': 'success',
            'base_url': normalized_base,
            'models': models,
        })
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return jsonify({'status': 'error', 'error': f'API Key 無效或權限不足 ({exc.code})'}), 401
        return jsonify({'status': 'error', 'error': f'上游端點回應錯誤 (HTTP {exc.code})'}), 502
    except urllib.error.URLError as exc:
        return jsonify({'status': 'error', 'error': f'無法連線至上游端點: {exc.reason}'}), 502
    except Exception as exc:
        return jsonify({'status': 'error', 'error': f'解析模型列表失敗: {str(exc)}'}), 502


_UPSTREAM_TEST_ERROR_MAP = {
    400: ('請求參數或模型格式錯誤', 400),
    401: ('金鑰無效', 401),
    402: ('餘額不足', 402),
    403: ('金鑰無權限存取此模型', 401),
    404: ('模型不存在或端點不支援', 404),
    429: ('請求過於頻繁或額度已滿', 429),
    504: ('連線逾時', 504),
}


@auth_bp.route('/api/models/test', methods=['POST'])
@rate_limit
def test_upstream_model():
    """Verify end-to-end chat completion connectivity using a minimal 1-token ping."""
    data = request.get_json(silent=True) or {}
    user_uid = g.current_user['uid'] if g.current_user else None

    api_key, saved_cfg, err_resp = _resolve_proxy_credentials(data, user_uid)
    if err_resp:
        body, code = err_resp
        return jsonify(body), code

    cfg_base_url = (saved_cfg.get('base_url') or '') if saved_cfg else ''
    cfg_model = (saved_cfg.get('model_name') or '') if saved_cfg else ''
    raw_base_url = (data.get('base_url') or '').strip() or cfg_base_url
    normalized_base, url_err = _validate_model_discovery_url(raw_base_url)
    if url_err:
        return jsonify({'ok': False, 'status_code': 400, 'error': url_err}), 400

    if not api_key and not _is_localhost_url(normalized_base):
        err_msg = 'API key required in guest mode' if not user_uid else '請提供 API 金鑰'
        return jsonify({'ok': False, 'status_code': 400, 'error': err_msg}), 400

    model = (data.get('model') or '').strip() or cfg_model
    if not model:
        return jsonify({'ok': False, 'status_code': 400, 'error': '請輸入要測試的模型名稱'}), 400

    from app_state import parse_api_keys
    key_list = parse_api_keys(api_key) if api_key else ['']
    ping_url = f'{normalized_base}/chat/completions'
    payload_bytes = json.dumps({
        'model': model,
        'messages': [{'role': 'user', 'content': 'ping'}],
        'max_tokens': 1,
        'temperature': 0,
    }).encode('utf-8')

    latencies = []
    for k_idx, single_key in enumerate(key_list[:20], start=1):
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': 'KTale/1.0',
        }
        if single_key:
            headers['Authorization'] = f'Bearer {single_key}'
        if _is_openrouter_url(normalized_base):
            headers.update(_openrouter_headers())

        req = urllib.request.Request(ping_url, data=payload_bytes, headers=headers, method='POST')
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw_body = resp.read().decode('utf-8', errors='replace')
            latencies.append(max(1, int(round((time.perf_counter() - started) * 1000))))
            if raw_body:
                json.loads(raw_body)
        except urllib.error.HTTPError as exc:
            label, out_code = _UPSTREAM_TEST_ERROR_MAP.get(exc.code, (f'上游服務回應錯誤 ({exc.code})', 502))
            prefix = f'第 {k_idx} 把金鑰：{label}' if len(key_list) > 1 else label
            return jsonify({'ok': False, 'status_code': out_code, 'error': prefix}), out_code
        except TimeoutError:
            return jsonify({'ok': False, 'status_code': 504, 'error': '連線逾時'}), 504
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, TimeoutError) or 'timed out' in str(reason).lower():
                return jsonify({'ok': False, 'status_code': 504, 'error': '連線逾時'}), 504
            return jsonify({'ok': False, 'status_code': 502, 'error': '無法連線至上游端點'}), 502
        except Exception:
            return jsonify({'ok': False, 'status_code': 502, 'error': '測試連線時發生上游回應異常'}), 502

    avg_ms = max(1, int(round(sum(latencies) / max(len(latencies), 1))))
    msg = f'連線成功（共 {len(latencies)} 把金鑰輪詢）' if len(latencies) > 1 else '連線成功'
    return jsonify({
        'ok': True,
        'model': model,
        'key_count': len(latencies),
        'latency_ms': avg_ms,
        'message': msg,
    })


@auth_bp.route('/api/prompts', methods=['GET', 'POST'])
def api_prompts_collection():
    user_uid = g.current_user['uid']
    if request.method == 'GET':
        category = request.args.get('category')
        if category and category not in db.VALID_PROMPT_CATEGORIES:
            return jsonify({'status': 'error', 'error': '無效的提示詞分類'}), 400
        return jsonify({'status': 'success', 'prompts': db.list_prompts(user_uid, category=category)})

    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    category = (data.get('category') or 'translation').strip()
    has_content = 'content' in data and data.get('content') is not None
    content = str(data.get('content')) if has_content else None
    system_prompt = data.get('system_prompt', '')
    user_prompt = data.get('user_prompt', '')
    is_default = bool(data.get('is_default', False))

    if not name:
        return jsonify({'status': 'error', 'error': '請輸入提示詞名稱'}), 400
    if category not in db.VALID_PROMPT_CATEGORIES:
        return jsonify({'status': 'error', 'error': '分類必須為 translation、glossary 或 quality'}), 400

    created = db.create_prompt(
        user_uid=user_uid,
        name=name,
        category=category,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        is_default=is_default,
        content=content,
    )
    return jsonify({'status': 'success', 'prompt': created}), 201


@auth_bp.route('/api/prompts/<prompt_id>', methods=['GET', 'PUT', 'DELETE'])
def api_prompt_item(prompt_id):
    user_uid = g.current_user['uid']
    ownership = db.check_prompt_ownership(prompt_id, user_uid)
    if ownership == 'not_found':
        return jsonify({'status': 'error', 'error': '提示詞不存在'}), 404
    if ownership == 'forbidden':
        return jsonify({'status': 'error', 'error': '無權訪問該提示詞'}), 403

    if request.method == 'GET':
        return jsonify({'status': 'success', 'prompt': db.get_prompt(prompt_id, user_uid)})

    if request.method == 'DELETE':
        db.delete_prompt(prompt_id, user_uid)
        return jsonify({'status': 'success'})

    data = request.get_json(silent=True) or {}
    category = data.get('category')
    if category is not None and category not in db.VALID_PROMPT_CATEGORIES:
        return jsonify({'status': 'error', 'error': '分類必須為 translation、glossary 或 quality'}), 400

    has_content = 'content' in data and data.get('content') is not None
    content = str(data.get('content')) if has_content else None

    updated = db.update_prompt(
        prompt_id=prompt_id,
        user_uid=user_uid,
        name=data.get('name').strip() if isinstance(data.get('name'), str) else None,
        category=category,
        system_prompt=data.get('system_prompt'),
        user_prompt=data.get('user_prompt'),
        is_default=data.get('is_default'),
        content=content,
    )
    return jsonify({'status': 'success', 'prompt': updated})
