"""
Flask backend API - supports EPUB and TXT translation.
Routes are modularized across Blueprints under backend/routes/.
"""
import _paths  # noqa: F401 - registers backend subfolders on sys.path
import os
from pathlib import Path
from flask import Flask, g, jsonify, make_response, request, send_from_directory
from flask_cors import CORS
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

import auth
import crypto  # noqa: F401
import db  # noqa: F401
import app_state
from app_state import (  # noqa: F401 - re-exported for backward compatibility and tests
    ALLOWED_EXTENSIONS,
    OUTPUT_FOLDER,
    UPLOAD_FOLDER,
    _ApiLookupError,
    _auth_rate_limit_buckets,
    _build_openai_client,
    _check_bucket_rate_limit,
    _get_allowed_origins,
    _get_client_ip,
    _get_server_api_key,
    _is_api_request,
    _is_localhost_url,
    _is_openrouter_url,
    _is_safe_download_path,
    _is_server_key_allowed_for_auth_users,
    _is_unauthenticated_models_allowed,
    _maybe_generate_epub_report,
    _normalize_base_url,
    _openrouter_headers,
    _quality_report_path,
    _rate_limit_buckets,
    _rate_limit_lock,
    _resolve_existing_report_path,
    _resolve_llm_config,
    _resolve_prompt,
    _user_owns_file_path,
    _validate_model_discovery_url,
    allowed_file,
    auth_rate_limit,
    glossary_cache,
    rate_limit,
    tasks,
)
from routes.assistant_bp import assistant_bp
from routes.auth_bp import auth_bp
from routes.glossary_bp import glossary_bp
from routes.projects_bp import projects_bp
from routes.quality_bp import quality_bp
from routes.translate_bp import translate_bp

FRONTEND_DIR = str(_paths.REPO_ROOT / 'frontend')

app = Flask(__name__)

CORS(
    app,
    resources={r"/api/*": {"origins": _get_allowed_origins()}},
    allow_headers=['Content-Type', 'Authorization', 'X-User-API-Key'],
    supports_credentials=True,
)

MAX_FILE_SIZE_MB = min(int(os.environ.get('MAX_FILE_SIZE', '25')), 25)
app.config['MAX_CONTENT_LENGTH'] = MAX_FILE_SIZE_MB * 1024 * 1024
app.config['MAX_FORM_MEMORY_SIZE'] = MAX_FILE_SIZE_MB * 1024 * 1024


# ==================== Global API Error Handlers ====================

@app.errorhandler(_ApiLookupError)
def _handle_api_lookup_error(exc):
    return jsonify({'status': 'error', 'error': exc.message}), exc.status_code


@app.errorhandler(404)
def _handle_api_not_found(exc):
    if _is_api_request():
        return jsonify({'error': '找不到對應的 API 端點或資料', 'status': 404}), 404
    return exc


@app.errorhandler(405)
def _handle_api_method_not_allowed(exc):
    if _is_api_request():
        return jsonify({'error': '不支援的 HTTP 方法', 'status': 405}), 405
    return exc


@app.errorhandler(413)
@app.errorhandler(RequestEntityTooLarge)
def _handle_api_payload_too_large(exc):
    if _is_api_request():
        return jsonify({'status': 'error', 'error': '檔案超過 25MB 上限', 'status_code': 413}), 413
    return exc


@app.errorhandler(500)
def _handle_api_internal_error(exc):
    import traceback
    orig = getattr(exc, 'original_exception', None) or exc
    traceback.print_exception(type(orig), orig, getattr(orig, '__traceback__', None))
    if _is_api_request():
        return jsonify({
            'error': '伺服器內部錯誤',
            'detail': f'{type(orig).__name__}: {orig}',
            'status': 500,
        }), 500
    return make_response('Internal Server Error', 500)


@app.errorhandler(HTTPException)
def _handle_api_http_exception(exc):
    if _is_api_request():
        code = exc.code or 500
        if code == 413:
            return jsonify({'status': 'error', 'error': '檔案超過 25MB 上限', 'status_code': 413}), 413
        return jsonify({'error': exc.description or exc.name or '請求錯誤', 'status': code}), code
    return exc


# ==================== Auth & Security Hooks ====================

@app.before_request
def attach_user_and_enforce_auth():
    if request.method == 'OPTIONS':
        return None
    if not request.path.startswith('/api/'):
        return None

    requires_auth = (
        request.path == '/api/auth/me'
        or request.path == '/api/glossary'
        or any(
            request.path == prefix or request.path.startswith(prefix + '/')
            for prefix in ('/api/projects', '/api/api-configs', '/api/prompts', '/api/settings')
        )
    )

    if requires_auth:
        if not auth.is_auth_enabled():
            return jsonify({
                'status': 'error',
                'error': 'Firebase Authentication is not configured on the server',
            }), 503
        try:
            user = auth.verify_request_token(request)
        except ValueError:
            return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
        except RuntimeError as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 503
        if not user:
            return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
        g.current_user = user
        return None

    g.current_user = auth.optional_auth(request)
    return None


@app.after_request
def add_security_headers(response):
    if request.path == '/api/upload' and response.status_code == 500 and response.is_json:
        payload = response.get_json(silent=True)
        if isinstance(payload, dict) and payload.get('status_code') in (400, 413):
            response.status_code = int(payload['status_code'])
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    return response


# ==================== Register Blueprints ====================

app.register_blueprint(auth_bp)
app.register_blueprint(projects_bp)
app.register_blueprint(glossary_bp)
app.register_blueprint(translate_bp)
app.register_blueprint(quality_bp)
app.register_blueprint(assistant_bp)


# ==================== Frontend Static Files ====================

@app.route('/')
def index():
    """Serve the frontend homepage"""
    return send_from_directory(FRONTEND_DIR, 'index_final.html', max_age=0)


@app.route('/css/<path:filename>')
def serve_css_asset(filename):
    return send_from_directory(os.path.join(FRONTEND_DIR, 'css'), filename, max_age=0)


@app.route('/js/<path:filename>')
def serve_js_asset(filename):
    return send_from_directory(os.path.join(FRONTEND_DIR, 'js'), filename, max_age=0)


@app.route('/default_prompts.js')
def serve_default_prompts():
    return send_from_directory(FRONTEND_DIR, 'default_prompts.js', max_age=0)


@app.route('/default_prompts.local.js')
def serve_local_prompts():
    """Serve the uncommitted local prompt override, if present (git-ignored)"""
    local_path = os.path.join(FRONTEND_DIR, 'default_prompts.local.js')
    if os.path.exists(local_path):
        return send_from_directory(FRONTEND_DIR, 'default_prompts.local.js', max_age=0)
    return '', 204


@app.route('/quality_checker.html')
def serve_quality_checker():
    return send_from_directory(FRONTEND_DIR, 'quality_checker.html', max_age=0)


@app.route('/quality_checker.js')
def serve_quality_checker_js():
    return send_from_directory(FRONTEND_DIR, 'quality_checker.js', max_age=0)


@app.after_request
def _disable_stale_client_cache(response):
    path = request.path or ''
    if path == '/' or path.startswith('/api/') or path.endswith(('.html', '.js', '.css')):
        if 'Cache-Control' not in response.headers:
            response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@app.route('/favicon.ico')
def serve_favicon():
    return send_from_directory(FRONTEND_DIR, 'favicon.ico')


@app.route('/favicon.svg')
def serve_favicon_svg():
    return send_from_directory(FRONTEND_DIR, 'favicon.svg', mimetype='image/svg+xml')


@app.route('/apple-touch-icon.png')
def serve_apple_touch_icon():
    return send_from_directory(os.path.join(FRONTEND_DIR, 'icons'), 'apple-touch-icon.png', mimetype='image/png')


@app.route('/manifest.webmanifest')
def serve_manifest():
    return send_from_directory(FRONTEND_DIR, 'manifest.webmanifest', mimetype='application/manifest+json')


@app.route('/icons/<path:filename>')
def serve_icon_asset(filename):
    return send_from_directory(os.path.join(FRONTEND_DIR, 'icons'), filename)


if __name__ == '__main__':
    import socket

    try:
        local_ip = socket.gethostbyname(socket.gethostname())
    except Exception:
        local_ip = '<run ipconfig / ifconfig to find your LAN IP>'

    print("=" * 60)
    print("KTale - Backend Server")
    print("=" * 60)
    print(f"Upload folder: {UPLOAD_FOLDER}")
    print(f"Output folder: {OUTPUT_FOLDER}")
    print("=" * 60)
    print("Server starting...")
    print("Access at: http://localhost:5000")
    print(f"Mobile access (same WiFi): http://{local_ip}:5000")
    print("=" * 60)

    is_debug = os.environ.get('FLASK_ENV', 'production').lower() == 'development'
    port = int(os.environ.get('FLASK_PORT', '5000'))
    host = os.environ.get('FLASK_HOST', '0.0.0.0')
    app.run(host=host, port=port, debug=is_debug, threaded=True)
