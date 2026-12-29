# -*- coding: utf-8 -*-
"""Shared backend runtime state, security helpers, LLM config resolution, and rate limiting."""
import _paths  # noqa: F401 - registers backend subfolders on sys.path
from collections import defaultdict, deque
from contextlib import contextmanager
from functools import wraps
import ipaddress
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from urllib.parse import urlparse

from flask import jsonify, request
import httpx

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / '.env')
except ImportError:
    pass

import auth
import crypto
import db


def _configure_sqlite_connection(conn):
    try:
        conn.execute('PRAGMA journal_mode=WAL;')
        conn.execute('PRAGMA synchronous=NORMAL;')
        conn.execute('PRAGMA busy_timeout=10000;')
    except Exception:
        pass
    return conn


if getattr(db.get_connection, '__name__', '') != '_ktale_pooled_connection':
    _orig_db_get_connection = db.get_connection

    @contextmanager
    def _ktale_pooled_connection(db_path=None):
        with _orig_db_get_connection(db_path) as conn:
            _configure_sqlite_connection(conn)
            yield conn

    db.get_connection = _ktale_pooled_connection

# Initialize Firebase Admin SDK (if configured) and validate DATA_ENCRYPTION_KEY when auth is enabled
auth.init_firebase_auth()
if auth.is_auth_enabled():
    crypto.validate_encryption_config()

# Initialize SQLite database
db.init_db()

# Upload & Output paths
UPLOAD_FOLDER = Path(tempfile.gettempdir()) / 'novel_translator_uploads'
UPLOAD_FOLDER.mkdir(exist_ok=True)
OUTPUT_FOLDER = Path(tempfile.gettempdir()) / 'novel_translator_outputs'
OUTPUT_FOLDER.mkdir(exist_ok=True)
ALLOWED_EXTENSIONS = {'epub', 'txt'}

# Global runtime state
tasks = {}
glossary_cache = {}
_rate_limit_lock = threading.Lock()
_rate_limit_buckets = defaultdict(deque)
_batch_rate_limit_buckets = defaultdict(deque)
_auth_rate_limit_buckets = defaultdict(deque)


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def _get_allowed_origins():
    raw = os.environ.get('ALLOWED_ORIGINS', 'http://localhost:5000,http://localhost:8000,http://localhost:3000')
    origins = [o.strip() for o in raw.split(',') if o.strip()]
    return origins or ['http://localhost:5000']


def _is_server_key_allowed_for_auth_users() -> bool:
    return os.environ.get('ALLOW_SERVER_KEY_FOR_AUTH_USERS', 'false').strip().lower() in ('1', 'true', 'yes', 'on')


def _get_server_api_key(role: str = 'translate') -> str:
    candidates = [
        os.environ.get(f'{role.upper()}_API_KEY', ''),
        os.environ.get('DEEPSEEK_API_KEY', ''),
        os.environ.get('OPENAI_API_KEY', ''),
    ]
    for candidate in candidates:
        val = (candidate or '').strip()
        if val and val not in ('your_api_key_here', 'your_key'):
            return val
    return ''


class _ApiLookupError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _is_api_request() -> bool:
    return request.path == '/api' or request.path.startswith('/api/')


def _normalize_base_url(base_url: str) -> str:
    """Strip whitespace and trailing slashes without altering provider path prefixes."""
    return (base_url or '').strip().rstrip('/')


def _is_openrouter_url(base_url: str) -> bool:
    try:
        host = (urlparse(_normalize_base_url(base_url)).hostname or '').lower()
    except Exception:
        return False
    return host == 'openrouter.ai' or host.endswith('.openrouter.ai')


def _openrouter_headers() -> dict:
    return {
        'HTTP-Referer': os.environ.get('OPENROUTER_REFERER', 'http://localhost:5000'),
        'X-Title': 'KTale',
    }


MAX_TRANSLATION_CONCURRENCY = 900
_http_pool_lock = threading.Lock()
_shared_sync_http_client = None
_shared_sync_pool_size = 0


def clamp_concurrency(val, default: int = 10, max_limit: int = MAX_TRANSLATION_CONCURRENCY) -> int:
    try:
        parsed = int(val if val is not None else default)
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(parsed, max_limit))


def _get_shared_http_client(max_concurrency: int = 10) -> httpx.Client:
    """Return a shared keep-alive httpx.Client sized for at least max_concurrency connections."""
    global _shared_sync_http_client, _shared_sync_pool_size
    workers = clamp_concurrency(max_concurrency)
    desired_connections = max(workers + 32, 128)
    with _http_pool_lock:
        if _shared_sync_http_client is None or desired_connections > _shared_sync_pool_size:
            limits = httpx.Limits(
                max_connections=desired_connections,
                max_keepalive_connections=max(workers, 64),
                keepalive_expiry=60.0,
            )
            _shared_sync_http_client = httpx.Client(
                limits=limits,
                timeout=httpx.Timeout(120.0, connect=15.0),
            )
            _shared_sync_pool_size = desired_connections
        return _shared_sync_http_client


def _build_async_http_client(max_concurrency: int = 10) -> httpx.AsyncClient:
    """Create a keep-alive httpx.AsyncClient bound to the caller's event loop."""
    workers = clamp_concurrency(max_concurrency)
    limits = httpx.Limits(
        max_connections=max(workers + 32, 128),
        max_keepalive_connections=max(workers, 64),
        keepalive_expiry=60.0,
    )
    return httpx.AsyncClient(
        limits=limits,
        timeout=httpx.Timeout(120.0, connect=15.0),
    )


def parse_api_keys(raw_key: str) -> list:
    """Parse one or more API keys separated by newlines, commas, semicolons, or whitespace (deduplicated)."""
    if not raw_key:
        return []
    keys = []
    for piece in re.split(r'[\r\n,;\s]+', str(raw_key)):
        k = piece.strip()
        if k and k not in keys:
            keys.append(k)
    return keys


class AllKeysFailedError(RuntimeError):
    """Raised when every API key in the rotating pool has failed permanently."""


def _is_permanent_dead_key_exc(exc: Exception) -> bool:
    """True when an API error indicates this key itself is invalid, revoked, or out of quota."""
    code = getattr(exc, 'status_code', None)
    if code is None:
        resp = getattr(exc, 'response', None)
        code = getattr(resp, 'status_code', None)
    if isinstance(code, int) and code in (401, 402, 403):
        return True
    msg = str(exc or '').lower()
    return any(tok in msg for tok in (
        'invalid api key', 'incorrect api key', 'invalid_api_key', 'unauthorized',
        'insufficient_quota', 'exceeded your current quota', 'account deactivated',
        'billing hard limit', 'credit balance is too low',
    ))


def _is_failover_key_exc(exc: Exception) -> bool:
    if _is_permanent_dead_key_exc(exc):
        return True
    code = getattr(exc, 'status_code', None)
    if code is None:
        resp = getattr(exc, 'response', None)
        code = getattr(resp, 'status_code', None)
    if isinstance(code, int) and code == 429:
        return True
    msg = str(exc or '').lower()
    return any(tok in msg for tok in (
        '429', 'rate limit', 'too many requests',
    ))


def _evict_dead_key_and_check(pool, cli_idx: int, exc: Exception) -> None:
    """Evict a permanently failed key from the task pool and raise AllKeysFailedError if none survive."""
    if _is_permanent_dead_key_exc(exc) and hasattr(pool, 'mark_dead'):
        alive_left = pool.mark_dead(cli_idx)
        if alive_left <= 0:
            raise AllKeysFailedError(
                f"所有 {pool.total_keys} 組 API Key 皆已失效（401/403/額度用盡），請更換金鑰後重試。"
            ) from exc


class _RotatingCompletionsProxy:
    def __init__(self, parent):
        self._parent = parent

    def create(self, **kwargs):
        candidates = self._parent._acquire_candidate_order(max_attempts=len(self._parent._clients))
        last_exc = None
        for pos, (cli_idx, cli) in enumerate(candidates):
            try:
                return cli.chat.completions.create(**kwargs)
            except Exception as exc:
                last_exc = exc
                _evict_dead_key_and_check(self._parent, cli_idx, exc)
                if pos < len(candidates) - 1 and _is_failover_key_exc(exc):
                    continue
                raise
        raise last_exc


class _RotatingChatProxy:
    def __init__(self, parent):
        self.completions = _RotatingCompletionsProxy(parent)


class _RotatingModelsProxy:
    def __init__(self, parent):
        self._parent = parent

    def list(self, **kwargs):
        candidates = self._parent._acquire_candidate_order(max_attempts=len(self._parent._clients))
        last_exc = None
        for pos, (cli_idx, cli) in enumerate(candidates):
            try:
                return cli.models.list(**kwargs)
            except Exception as exc:
                last_exc = exc
                _evict_dead_key_and_check(self._parent, cli_idx, exc)
                if pos < len(candidates) - 1 and _is_failover_key_exc(exc):
                    continue
                raise
        raise last_exc


class RotatingOpenAIClient:
    """Thread-safe round-robin OpenAI client pool with dead-key auto-eviction and failover."""

    def __init__(self, clients: list, base_url: str = ''):
        self._clients = list(clients)
        self.base_url = base_url
        self._lock = threading.Lock()
        self._idx = 0
        self._dead_indices = set()
        self.chat = _RotatingChatProxy(self)
        self.models = _RotatingModelsProxy(self)

    @property
    def total_keys(self) -> int:
        return len(self._clients)

    @property
    def alive_count(self) -> int:
        with self._lock:
            return len(self._clients) - len(self._dead_indices)

    @property
    def dead_count(self) -> int:
        with self._lock:
            return len(self._dead_indices)

    def mark_dead(self, client_idx: int) -> int:
        with self._lock:
            if 0 <= client_idx < len(self._clients):
                self._dead_indices.add(client_idx)
            return len(self._clients) - len(self._dead_indices)

    def _acquire_candidate_order(self, max_attempts: int = 4) -> list:
        with self._lock:
            alive = [(i, cli) for i, cli in enumerate(self._clients) if i not in self._dead_indices]
            if not alive:
                raise AllKeysFailedError(
                    f"所有 {len(self._clients)} 組 API Key 皆已失效（401/403/額度用盡），請更換金鑰後重試。"
                )
            start = self._idx % len(alive)
            self._idx = (self._idx + 1) % len(alive)
            limit = min(len(alive), max(1, max_attempts))
            return [alive[(start + off) % len(alive)] for off in range(limit)]

    def _next_index(self) -> int:
        with self._lock:
            cur = self._idx
            self._idx = (self._idx + 1) % len(self._clients)
            return cur


class _RotatingAsyncCompletionsProxy:
    def __init__(self, parent):
        self._parent = parent

    async def create(self, **kwargs):
        candidates = self._parent._acquire_candidate_order(max_attempts=len(self._parent._clients))
        last_exc = None
        for pos, (cli_idx, cli) in enumerate(candidates):
            try:
                return await cli.chat.completions.create(**kwargs)
            except Exception as exc:
                last_exc = exc
                _evict_dead_key_and_check(self._parent, cli_idx, exc)
                if pos < len(candidates) - 1 and _is_failover_key_exc(exc):
                    continue
                raise
        raise last_exc


class _RotatingAsyncChatProxy:
    def __init__(self, parent):
        self.completions = _RotatingAsyncCompletionsProxy(parent)


class RotatingAsyncOpenAIClient:
    """Async round-robin OpenAI client pool sharing one keep-alive httpx.AsyncClient with dead-key auto-eviction."""

    def __init__(self, clients: list, base_url: str = ''):
        self._clients = list(clients)
        self.base_url = base_url
        self._lock = threading.Lock()
        self._idx = 0
        self._dead_indices = set()
        self.chat = _RotatingAsyncChatProxy(self)

    @property
    def total_keys(self) -> int:
        return len(self._clients)

    @property
    def alive_count(self) -> int:
        with self._lock:
            return len(self._clients) - len(self._dead_indices)

    @property
    def dead_count(self) -> int:
        with self._lock:
            return len(self._dead_indices)

    def mark_dead(self, client_idx: int) -> int:
        with self._lock:
            if 0 <= client_idx < len(self._clients):
                self._dead_indices.add(client_idx)
            return len(self._clients) - len(self._dead_indices)

    def _acquire_candidate_order(self, max_attempts: int = 4) -> list:
        with self._lock:
            alive = [(i, cli) for i, cli in enumerate(self._clients) if i not in self._dead_indices]
            if not alive:
                raise AllKeysFailedError(
                    f"所有 {len(self._clients)} 組 API Key 皆已失效（401/403/額度用盡），請更換金鑰後重試。"
                )
            start = self._idx % len(alive)
            self._idx = (self._idx + 1) % len(alive)
            limit = min(len(alive), max(1, max_attempts))
            return [alive[(start + off) % len(alive)] for off in range(limit)]

    def _next_index(self) -> int:
        with self._lock:
            cur = self._idx
            self._idx = (self._idx + 1) % len(self._clients)
            return cur

    async def close(self):
        for cli in self._clients:
            try:
                await cli.close()
            except Exception:
                pass


def _build_single_sync_client(openai_mod, key: str, normalized_url: str, http_client, timeout: float = None):
    kwargs = {'api_key': key, 'base_url': normalized_url, 'http_client': http_client, 'max_retries': 0}
    if timeout is not None:
        kwargs['timeout'] = timeout
    if _is_openrouter_url(normalized_url):
        kwargs['default_headers'] = _openrouter_headers()
    try:
        return openai_mod.OpenAI(**kwargs)
    except TypeError:
        kwargs.pop('max_retries', None)
        try:
            return openai_mod.OpenAI(**kwargs)
        except TypeError:
            kwargs.pop('http_client', None)
            return openai_mod.OpenAI(**kwargs)


def _build_single_async_client(openai_mod, key: str, normalized_url: str, http_client):
    kwargs = {'api_key': key, 'base_url': normalized_url, 'http_client': http_client, 'max_retries': 0}
    if _is_openrouter_url(normalized_url):
        kwargs['default_headers'] = _openrouter_headers()
    try:
        return openai_mod.AsyncOpenAI(**kwargs)
    except TypeError:
        kwargs.pop('max_retries', None)
        try:
            return openai_mod.AsyncOpenAI(**kwargs)
        except TypeError:
            kwargs.pop('http_client', None)
            return openai_mod.AsyncOpenAI(**kwargs)


def _build_openai_client(api_key: str, base_url: str, max_concurrency: int = 10, timeout: float = None):
    import openai
    normalized = _normalize_base_url(base_url) or 'https://api.deepseek.com'
    http_client = _get_shared_http_client(max_concurrency)
    keys = parse_api_keys(api_key)
    if len(keys) <= 1:
        return _build_single_sync_client(openai, keys[0] if keys else api_key, normalized, http_client, timeout=timeout)
    clients = [_build_single_sync_client(openai, k, normalized, http_client, timeout=timeout) for k in keys]
    return RotatingOpenAIClient(clients, base_url=normalized)


def _build_async_openai_client(api_key: str, base_url: str, max_concurrency: int = 10):
    import openai
    normalized = _normalize_base_url(base_url) or 'https://api.deepseek.com'
    http_client = _build_async_http_client(max_concurrency)
    keys = parse_api_keys(api_key)
    if len(keys) <= 1:
        return _build_single_async_client(openai, keys[0] if keys else api_key, normalized, http_client), http_client
    clients = [_build_single_async_client(openai, k, normalized, http_client) for k in keys]
    return RotatingAsyncOpenAIClient(clients, base_url=normalized), http_client


def _validate_model_discovery_url(raw_url: str):
    """Validate http(s) URL and block link-local/cloud metadata endpoints."""
    normalized = _normalize_base_url(raw_url)
    if not normalized:
        return None, '請提供 API URL (base_url)'
    try:
        parsed = urlparse(normalized)
    except Exception:
        return None, 'API URL 格式無效'

    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return None, 'API URL 必須使用 http:// 或 https://'
    if parsed.username or parsed.password:
        return None, 'API URL 不允許包含認證資訊'

    host = parsed.hostname.strip().lower()
    if host in ('169.254.169.254', 'metadata.google.internal', 'metadata'):
        return None, '禁止訪問內網或中繼資料 IP'
    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified:
            return None, '禁止訪問受限位址'
    except ValueError:
        pass
    return normalized, None


def _is_localhost_url(base_url: str) -> bool:
    try:
        host = (urlparse(_normalize_base_url(base_url)).hostname or '').lower()
    except Exception:
        return False
    return host in ('localhost', '127.0.0.1', '::1')


def _is_unauthenticated_models_allowed(base_url: str) -> bool:
    return _is_openrouter_url(base_url) or _is_localhost_url(base_url)


def _resolve_llm_config(data=None, user_uid: str = None, role: str = 'translate'):
    """Resolve LLM API key, base_url, and model strictly on the backend."""
    data = data or {}
    api_config_id = str(data.get('api_config_id') or '').strip()
    user_header_key = (request.headers.get('X-User-API-Key') or '').strip()

    if not user_uid:
        if api_config_id:
            raise _ApiLookupError('Unauthorized', 401)
        if not user_header_key:
            raise _ApiLookupError('API key required in guest mode', 400)
        base_url = _normalize_base_url(data.get('base_url')) or 'https://api.deepseek.com'
        model = (data.get('model') or '').strip() or 'deepseek-chat'
        return user_header_key, base_url, model

    saved_cfg = None
    if api_config_id:
        ownership = db.check_api_config_ownership(api_config_id, user_uid)
        if ownership == 'not_found':
            raise _ApiLookupError('指定的 API 配置不存在', 404)
        if ownership == 'forbidden':
            raise _ApiLookupError('無權使用該 API 配置', 403)
        saved_cfg = db.get_api_config(api_config_id, user_uid, include_encrypted=True)

    api_key = ''
    if saved_cfg and saved_cfg.get('api_key_encrypted'):
        api_key = crypto.decrypt_secret(saved_cfg['api_key_encrypted'])
    elif user_header_key:
        api_key = user_header_key
    else:
        default_cfg = db.get_default_api_config(user_uid, include_encrypted=True)
        if default_cfg and default_cfg.get('api_key_encrypted'):
            saved_cfg = saved_cfg or default_cfg
            api_key = crypto.decrypt_secret(default_cfg['api_key_encrypted'])
        elif _is_server_key_allowed_for_auth_users():
            api_key = _get_server_api_key(role)

    base_url = _normalize_base_url(
        (data.get('base_url') or '').strip()
        or (saved_cfg.get('base_url') if saved_cfg else '')
        or os.environ.get('DEEPSEEK_BASE_URL', '').strip()
        or os.environ.get('OPENAI_BASE_URL', '').strip()
        or 'https://api.deepseek.com'
    )
    model = (
        (data.get('model') or '').strip()
        or (saved_cfg.get('model_name') if saved_cfg else '')
        or os.environ.get('DEEPSEEK_MODEL', '').strip()
        or os.environ.get('OPENAI_MODEL', '').strip()
        or 'deepseek-chat'
    )
    return api_key, base_url, model


def _resolve_prompt(data=None, user_uid: str = None, category: str = 'translation') -> str:
    """Resolve custom prompt from explicit prompt_id, request custom_prompt, or user's default saved prompt."""
    data = data or {}
    if data.get('use_system_default'):
        return ''

    prompt_id = (data.get('prompt_id') or '').strip()
    explicit = (data.get('custom_prompt') or '').strip()
    if prompt_id:
        if not user_uid:
            raise _ApiLookupError('Unauthorized', 401)
        ownership = db.check_prompt_ownership(prompt_id, user_uid)
        if ownership == 'not_found':
            raise _ApiLookupError('指定的提示詞不存在', 404)
        if ownership == 'forbidden':
            raise _ApiLookupError('無權使用該提示詞', 403)
        p = db.get_prompt(prompt_id, user_uid)
        if p:
            parts = [part.strip() for part in (p.get('system_prompt', ''), p.get('user_prompt', '')) if part and part.strip()]
            saved_text = '\n\n'.join(parts)
            if explicit and explicit != saved_text.strip():
                return explicit
            return saved_text

    if explicit:
        return explicit

    if user_uid:
        default_p = db.get_default_prompt(user_uid, category)
        if default_p:
            parts = [part.strip() for part in (default_p.get('system_prompt', ''), default_p.get('user_prompt', '')) if part and part.strip()]
            return '\n\n'.join(parts)

    return ''


def _get_client_ip() -> str:
    forwarded = request.headers.get('X-Forwarded-For', '')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request.remote_addr or '127.0.0.1'


def _check_bucket_rate_limit(buckets, env_var: str, default_rpm: int):
    try:
        max_rpm = int(os.environ.get(env_var, str(default_rpm)))
    except ValueError:
        max_rpm = default_rpm
    if max_rpm <= 0:
        return None
    now = time.time()
    cutoff = now - 60.0
    ip = _get_client_ip()
    with _rate_limit_lock:
        bucket = buckets[ip]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= max_rpm:
            retry_after = max(1, int(60.0 - (now - bucket[0])) + 1) if bucket else 15
            resp = jsonify({
                'status': 'error',
                'error': '請求過於頻繁，請稍後再試 (Rate limit exceeded)'
            })
            resp.status_code = 429
            resp.headers['Retry-After'] = str(retry_after)
            return resp
        bucket.append(now)
    return None


def rate_limit(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        limited = _check_bucket_rate_limit(_rate_limit_buckets, 'MAX_REQUESTS_PER_MINUTE', 0)
        if limited is not None:
            return limited
        return fn(*args, **kwargs)
    return wrapper


def batch_rate_limit(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        limited = _check_bucket_rate_limit(_batch_rate_limit_buckets, 'MAX_BATCH_REQUESTS_PER_MINUTE', 0)
        if limited is not None:
            return limited
        return fn(*args, **kwargs)
    return wrapper


def auth_rate_limit(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        limited = _check_bucket_rate_limit(_auth_rate_limit_buckets, 'AUTH_MAX_REQUESTS_PER_MINUTE', 10)
        if limited is not None:
            return limited
        return fn(*args, **kwargs)
    return wrapper


def _is_safe_download_path(filepath: Path) -> bool:
    try:
        resolved = filepath.resolve()
        for root in (UPLOAD_FOLDER.resolve(), OUTPUT_FOLDER.resolve()):
            if resolved == root or root in resolved.parents:
                return True
        return False
    except Exception:
        return False


def _user_owns_file_path(user_uid: str, resolved_path: Path) -> bool:
    for task in tasks.values():
        if task.get('user_uid') != user_uid:
            continue
        for key in ('result_file', 'file_path'):
            candidate = task.get(key)
            if candidate and Path(candidate).resolve() == resolved_path:
                return True
    if user_uid:
        for proj in db.list_projects(user_uid):
            meta = proj.get('meta', {})
            for key in ('result_file', 'file_path'):
                candidate = meta.get(key)
                if candidate and Path(candidate).resolve() == resolved_path:
                    return True
    return False


def _resolve_server_upload_path(raw_path: str) -> str:
    """Resolve stored file path across Windows/Linux path differences into REPO_ROOT/uploads if relocated."""
    raw = str(raw_path or '').strip()
    if not raw:
        return ''
    if os.path.exists(raw):
        return raw
    parts = [p for p in re.split(r'[\\/]+', raw) if p]
    if not parts:
        return raw
    basename = parts[-1]
    candidates = [
        Path(UPLOAD_FOLDER) / basename,
        Path(OUTPUT_FOLDER) / basename,
        _paths.REPO_ROOT / 'uploads' / basename,
        _paths.REPO_ROOT / 'data' / basename,
    ]
    if len(parts) >= 2 and parts[-2].lower() in ('uploads', 'data'):
        candidates.insert(0, _paths.REPO_ROOT / parts[-2].lower() / basename)
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return raw


def _quality_report_path(file_path: str) -> str:
    """Derive *_quality_report.json path safely for any extension (never returns the source .epub/.txt path)."""
    if not file_path:
        return ''
    p = Path(file_path)
    return f"{p.with_suffix('')}_quality_report.json"


def _resolve_existing_report_path(result_file: str = '', file_path: str = '') -> str:
    for candidate_src in (result_file, file_path):
        if not candidate_src:
            continue
        for resolved_src in (candidate_src, _resolve_server_upload_path(candidate_src)):
            rp = _quality_report_path(resolved_src)
            if rp and os.path.exists(rp):
                return rp
            if resolved_src != candidate_src:
                parts = [p for p in re.split(r'[\\/]+', str(candidate_src)) if p]
                if parts:
                    stem = Path(parts[-1]).stem
                    cand_rp = _paths.REPO_ROOT / 'uploads' / f"{stem}_quality_report.json"
                    if cand_rp.exists():
                        return str(cand_rp)
    return ''


def _maybe_generate_epub_report(source_path: str, output_path: str, glossary=None,
                                stats=None, source_lang: str = 'ko', target_lang: str = 'zh'):
    if not output_path or not os.path.exists(output_path):
        return None
    try:
        from smart_translator import generate_epub_quality_report
        return generate_epub_quality_report(
            source_epub_path=source_path,
            output_epub_path=output_path,
            glossary=glossary,
            stats=stats,
            report_path=_quality_report_path(output_path),
            source_lang=source_lang,
            target_lang=target_lang,
        )
    except Exception as exc:
        print(f"[QualityReport] EPUB report generation failed: {exc}")
        return None
