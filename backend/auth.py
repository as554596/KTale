# -*- coding: utf-8 -*-
"""
Firebase Authentication token verification and dual-mode auth helpers for KTale.
"""

from functools import wraps
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

from flask import g, jsonify, request
import firebase_admin
from firebase_admin import auth as firebase_auth
from firebase_admin import credentials

import db

logger = logging.getLogger(__name__)

_firebase_initialized = False
_firebase_init_attempted = False


def _resolve_service_account_path(raw_path: str) -> Optional[Path]:
    if not raw_path:
        return None
    p = Path(raw_path)
    if p.is_absolute():
        return p if p.is_file() else None
    backend_dir = Path(__file__).resolve().parent
    repo_root = backend_dir.parent
    for base in (repo_root, Path.cwd(), backend_dir):
        candidate = (base / p).resolve()
        if candidate.is_file():
            return candidate
    return None


def init_firebase_auth(force: bool = False) -> bool:
    """
    Initialize firebase_admin from FIREBASE_SERVICE_ACCOUNT_JSON or FIREBASE_SERVICE_ACCOUNT_PATH.
    If neither is configured/available, logs a warning and leaves auth disabled (Guest Mode still works).
    """
    global _firebase_initialized, _firebase_init_attempted
    if _firebase_init_attempted and not force:
        return _firebase_initialized

    _firebase_init_attempted = True
    if firebase_admin._apps:
        _firebase_initialized = True
        return True

    raw_json = os.environ.get('FIREBASE_SERVICE_ACCOUNT_JSON', '').strip()
    raw_path = os.environ.get('FIREBASE_SERVICE_ACCOUNT_PATH', '').strip()

    try:
        if raw_json:
            cert_data = json.loads(raw_json)
            cred = credentials.Certificate(cert_data)
            firebase_admin.initialize_app(cred)
            _firebase_initialized = True
            return True

        if raw_path:
            resolved = _resolve_service_account_path(raw_path)
            if resolved is not None:
                cred = credentials.Certificate(str(resolved))
                firebase_admin.initialize_app(cred)
                _firebase_initialized = True
                return True
            logger.warning(
                'FIREBASE_SERVICE_ACCOUNT_PATH (%s) not found; Firebase Auth disabled (Guest Mode only).',
                raw_path,
            )
            _firebase_initialized = False
            return False

        logger.warning(
            'Neither FIREBASE_SERVICE_ACCOUNT_PATH nor FIREBASE_SERVICE_ACCOUNT_JSON is set; '
            'Firebase Auth disabled (Guest Mode only).'
        )
        _firebase_initialized = False
        return False
    except Exception as exc:
        logger.warning('Failed to initialize Firebase Admin SDK: %s', exc)
        _firebase_initialized = False
        return False


def is_auth_enabled() -> bool:
    """Return True if Firebase Admin SDK is initialized and ready to verify tokens."""
    if firebase_admin._apps:
        return True
    if not _firebase_init_attempted:
        return init_firebase_auth()
    return _firebase_initialized


def get_firebase_web_config() -> Dict[str, Any]:
    """Return public Firebase Web SDK configuration from environment variables."""
    api_key = os.environ.get('FIREBASE_WEB_API_KEY', '').strip()
    auth_domain = os.environ.get('FIREBASE_WEB_AUTH_DOMAIN', '').strip()
    project_id = os.environ.get('FIREBASE_WEB_PROJECT_ID', '').strip()
    app_id = os.environ.get('FIREBASE_WEB_APP_ID', '').strip()

    def _is_real(val: str) -> bool:
        return bool(val and not val.startswith('<') and not val.startswith('your_'))

    web_configured = all(_is_real(v) for v in (api_key, auth_domain, project_id, app_id))
    return {
        'apiKey': api_key if _is_real(api_key) else '',
        'authDomain': auth_domain if _is_real(auth_domain) else '',
        'projectId': project_id if _is_real(project_id) else '',
        'appId': app_id if _is_real(app_id) else '',
        'authEnabled': bool(is_auth_enabled() and web_configured),
    }


def _extract_bearer_token(req) -> Optional[str]:
    header = (req.headers.get('Authorization') or '').strip()
    if not header:
        return None
    parts = header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != 'bearer':
        return None
    token = parts[1].strip()
    return token or None


def verify_request_token(req, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Verify Firebase ID token from Authorization: Bearer <token>.
    Auto-upserts verified user in SQLite users table.
    Raises ValueError on invalid/expired token, RuntimeError if Firebase Auth is not configured.
    Returns None if no Authorization header is present.
    """
    token = _extract_bearer_token(req)
    if not token:
        return None

    if not is_auth_enabled():
        raise RuntimeError('Firebase Authentication is not configured on the server')

    try:
        decoded = firebase_auth.verify_id_token(token)
    except Exception as exc:
        raise ValueError('Invalid or expired authentication token') from exc

    uid = (decoded.get('uid') or decoded.get('sub') or '').strip()
    if not uid:
        raise ValueError('Token missing uid')

    email = (decoded.get('email') or '').strip().lower()
    display_name = (decoded.get('name') or '').strip() or (email.split('@', 1)[0] if email else uid)
    fb_meta = decoded.get('firebase') or {}
    provider = fb_meta.get('sign_in_provider') or 'firebase'

    return db.upsert_user(
        uid=uid,
        email=email,
        display_name=display_name,
        provider=provider,
        db_path=db_path,
    )


def optional_auth(req=None, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Resolve authenticated Firebase user if a valid Bearer token is present, else None (Guest Mode).
    If a Bearer token is explicitly provided and invalid/expired, returns None for guest fallback
    unless strict checking is requested.
    """
    target_req = req or request
    try:
        return verify_request_token(target_req, db_path=db_path)
    except (ValueError, RuntimeError):
        return None


def require_auth(fn):
    """Decorator enforcing verified Firebase Bearer token; returns 503 if auth disabled or 401 if invalid/missing."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not is_auth_enabled():
            return jsonify({
                'status': 'error',
                'error': 'Firebase Authentication is not configured on the server'
            }), 503
        try:
            user = verify_request_token(request)
        except ValueError:
            return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
        except RuntimeError as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 503
        if not user:
            return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
        g.current_user = user
        return fn(*args, **kwargs)
    return wrapper
