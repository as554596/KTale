# -*- coding: utf-8 -*-
"""
SQLite persistence layer for KTale keyed by Firebase UID.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import uuid
from typing import Any, Dict, List, Optional, Set

import _paths


DEFAULT_DB_PATH = './data/ktale.db'
VALID_PROMPT_CATEGORIES = ('translation', 'glossary', 'quality')


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_db_path(db_path: Optional[str] = None) -> Path:
    """Resolve the SQLite database path against REPO_ROOT and ensure parent directories exist."""
    raw_path = db_path or os.environ.get('DB_PATH', DEFAULT_DB_PATH)
    path = _paths.resolve_repo_path(raw_path)
    if path.parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def get_connection(db_path: Optional[str] = None):
    """Context manager yielding a SQLite connection with foreign_keys and WAL mode enabled."""
    path = get_db_path(db_path)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    conn.execute('PRAGMA journal_mode = WAL')
    conn.execute('PRAGMA synchronous = NORMAL')
    conn.execute('PRAGMA busy_timeout = 10000')
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Optional[str] = None) -> Path:
    """Create Firebase-UID-scoped tables and indexes if they do not exist."""
    path = get_db_path(db_path)
    with get_connection(str(path)) as conn:
        # Reset legacy pre-Firebase schema (password/session-based) if present
        legacy_users = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone()
        if legacy_users:
            cols = {r['name'] for r in conn.execute('PRAGMA table_info(users)').fetchall()}
            if 'uid' not in cols:
                conn.executescript(
                    """
                    PRAGMA foreign_keys = OFF;
                    DROP TABLE IF EXISTS quality_issues;
                    DROP TABLE IF EXISTS chunks;
                    DROP TABLE IF EXISTS glossaries;
                    DROP TABLE IF EXISTS projects;
                    DROP TABLE IF EXISTS user_api_configs;
                    DROP TABLE IF EXISTS saved_prompts;
                    DROP TABLE IF EXISTS settings;
                    DROP TABLE IF EXISTS sessions;
                    DROP TABLE IF EXISTS users;
                    PRAGMA foreign_keys = ON;
                    """
                )

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                uid TEXT PRIMARY KEY,
                email TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL DEFAULT 'firebase',
                created_at TEXT NOT NULL,
                last_login_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_api_configs (
                id TEXT PRIMARY KEY,
                user_uid TEXT NOT NULL,
                label TEXT NOT NULL,
                provider TEXT NOT NULL DEFAULT 'deepseek',
                base_url TEXT NOT NULL DEFAULT 'https://api.deepseek.com',
                model_name TEXT NOT NULL DEFAULT 'deepseek-chat',
                api_key_encrypted TEXT NOT NULL DEFAULT '',
                key_last4 TEXT NOT NULL DEFAULT '',
                is_default INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(user_uid) REFERENCES users(uid) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_user_api_configs_uid
                ON user_api_configs(user_uid, is_default DESC, updated_at DESC);

            CREATE TABLE IF NOT EXISTS saved_prompts (
                id TEXT PRIMARY KEY,
                user_uid TEXT NOT NULL,
                name TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'translation',
                system_prompt TEXT NOT NULL DEFAULT '',
                user_prompt TEXT NOT NULL DEFAULT '',
                is_default INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(user_uid) REFERENCES users(uid) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_saved_prompts_uid
                ON saved_prompts(user_uid, category, is_default DESC, updated_at DESC);

            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                user_uid TEXT NOT NULL,
                filename TEXT NOT NULL,
                file_type TEXT NOT NULL,
                source_lang TEXT NOT NULL DEFAULT 'ko',
                target_lang TEXT NOT NULL DEFAULT 'zh',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(user_uid) REFERENCES users(uid) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_projects_uid
                ON projects(user_uid, updated_at DESC);

            CREATE TABLE IF NOT EXISTS chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                chapter_idx INTEGER NOT NULL DEFAULT 0,
                chunk_idx INTEGER NOT NULL,
                source_hash TEXT NOT NULL,
                source_text TEXT NOT NULL,
                translated_text TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                updated_at TEXT NOT NULL,
                UNIQUE(project_id, chapter_idx, chunk_idx),
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_chunks_project_hash
                ON chunks(project_id, source_hash);

            CREATE INDEX IF NOT EXISTS idx_chunks_project_status
                ON chunks(project_id, status);

            CREATE TABLE IF NOT EXISTS glossaries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_uid TEXT NOT NULL,
                project_id TEXT,
                source_term TEXT NOT NULL,
                target_term TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT '',
                frequency INTEGER NOT NULL DEFAULT 1,
                contexts TEXT NOT NULL DEFAULT '[]',
                review_action TEXT NOT NULL DEFAULT '',
                review_reason TEXT NOT NULL DEFAULT '',
                original_translation TEXT NOT NULL DEFAULT '',
                sibling_note TEXT NOT NULL DEFAULT '',
                approved INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY(user_uid) REFERENCES users(uid) ON DELETE CASCADE,
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_glossaries_uid_project
                ON glossaries(user_uid, project_id);

            CREATE TABLE IF NOT EXISTS quality_issues (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                chunk_id INTEGER,
                issue_type TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'medium',
                details TEXT NOT NULL DEFAULT '',
                resolved INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE,
                FOREIGN KEY(chunk_id) REFERENCES chunks(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS settings (
                user_uid TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (user_uid, key),
                FOREIGN KEY(user_uid) REFERENCES users(uid) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS assistant_sessions (
                id TEXT PRIMARY KEY,
                user_uid TEXT NOT NULL,
                scope_key TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                project_ids_json TEXT NOT NULL DEFAULT '[]',
                history_json TEXT NOT NULL DEFAULT '[]',
                relations_json TEXT NOT NULL DEFAULT '[]',
                evolution_json TEXT NOT NULL DEFAULT '[]',
                proposals_json TEXT NOT NULL DEFAULT '[]',
                hints_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(user_uid) REFERENCES users(uid) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_assistant_sessions_uid_scope
                ON assistant_sessions(user_uid, scope_key, updated_at DESC);

            CREATE TABLE IF NOT EXISTS assistant_review_jobs (
                id TEXT PRIMARY KEY,
                user_uid TEXT NOT NULL,
                scope_key TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                project_ids_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'running',
                config_json TEXT NOT NULL DEFAULT '{}',
                survey_json TEXT NOT NULL DEFAULT '{}',
                progress_json TEXT NOT NULL DEFAULT '{}',
                reviewed_keys_json TEXT NOT NULL DEFAULT '[]',
                suggestions_json TEXT NOT NULL DEFAULT '[]',
                conflicts_json TEXT NOT NULL DEFAULT '[]',
                errors_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(user_uid) REFERENCES users(uid) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_assistant_review_jobs_uid_scope
                ON assistant_review_jobs(user_uid, scope_key, updated_at DESC);
            """
        )

        # Safe additive migrations for existing databases
        existing_glossary_cols = {
            r['name'] for r in conn.execute('PRAGMA table_info(glossaries)').fetchall()
        }
        glossary_migrations = [
            ('category', "TEXT NOT NULL DEFAULT ''"),
            ('frequency', 'INTEGER NOT NULL DEFAULT 1'),
            ('contexts', "TEXT NOT NULL DEFAULT '[]'"),
            ('review_action', "TEXT NOT NULL DEFAULT ''"),
            ('review_reason', "TEXT NOT NULL DEFAULT ''"),
            ('original_translation', "TEXT NOT NULL DEFAULT ''"),
            ('sibling_note', "TEXT NOT NULL DEFAULT ''"),
        ]
        for col_name, col_def in glossary_migrations:
            if col_name not in existing_glossary_cols:
                conn.execute(f'ALTER TABLE glossaries ADD COLUMN {col_name} {col_def}')

        existing_rev_cols = {
            r['name'] for r in conn.execute('PRAGMA table_info(assistant_review_jobs)').fetchall()
        }
        if 'conflicts_json' not in existing_rev_cols:
            conn.execute("ALTER TABLE assistant_review_jobs ADD COLUMN conflicts_json TEXT NOT NULL DEFAULT '[]'")
    return path


def compute_source_hash(text: str) -> str:
    """Compute a deterministic SHA-256 hash for source text."""
    return hashlib.sha256((text or '').encode('utf-8')).hexdigest()


# ==================== Users (Firebase UID) ====================

def upsert_user(
    uid: str,
    email: str = '',
    display_name: str = '',
    provider: str = 'firebase',
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Create or update a Firebase user profile keyed by uid."""
    init_db(db_path)
    now = _utc_now()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO users (uid, email, display_name, provider, created_at, last_login_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(uid) DO UPDATE SET
                email = COALESCE(NULLIF(excluded.email, ''), users.email),
                display_name = COALESCE(NULLIF(excluded.display_name, ''), users.display_name),
                provider = COALESCE(NULLIF(excluded.provider, ''), users.provider),
                last_login_at = excluded.last_login_at
            """,
            (uid, email or '', display_name or '', provider or 'firebase', now, now),
        )
        row = conn.execute('SELECT * FROM users WHERE uid = ?', (uid,)).fetchone()
        return dict(row)


def get_user_by_uid(uid: str, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute('SELECT * FROM users WHERE uid = ?', (uid,)).fetchone()
        return dict(row) if row else None


# ==================== Projects ====================

def _meta_key(project_id: str) -> str:
    return f'__project_meta__:{project_id}'


def _get_project_meta(conn: sqlite3.Connection, user_uid: str, project_id: str) -> Dict[str, Any]:
    row = conn.execute(
        'SELECT value FROM settings WHERE user_uid = ? AND key = ?',
        (user_uid, _meta_key(project_id)),
    ).fetchone()
    if not row:
        return {}
    try:
        return json.loads(row['value'])
    except (ValueError, TypeError):
        return {}


def _set_project_meta(
    conn: sqlite3.Connection, user_uid: str, project_id: str, meta: Dict[str, Any]
) -> None:
    existing = _get_project_meta(conn, user_uid, project_id)
    existing.update(meta)
    conn.execute(
        """
        INSERT INTO settings (user_uid, key, value) VALUES (?, ?, ?)
        ON CONFLICT(user_uid, key) DO UPDATE SET value = excluded.value
        """,
        (user_uid, _meta_key(project_id), json.dumps(existing, ensure_ascii=False)),
    )


def _row_to_project(conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    proj = dict(row)
    counts = conn.execute(
        """
        SELECT
            COUNT(*) AS total_chunks,
            SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_chunks,
            SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_chunks
        FROM chunks
        WHERE project_id = ?
        """,
        (proj['id'],),
    ).fetchone()
    total = counts['total_chunks'] or 0
    completed = counts['completed_chunks'] or 0
    failed = counts['failed_chunks'] or 0
    proj['progress'] = {
        'total_chunks': total,
        'completed_chunks': completed,
        'failed_chunks': failed,
        'percent': int((completed / total) * 100) if total > 0 else (100 if proj['status'] == 'completed' else 0),
    }
    meta = _get_project_meta(conn, proj['user_uid'], proj['id'])
    if meta:
        proj['meta'] = meta
    return proj


def check_project_ownership(
    project_id: str, user_uid: str, db_path: Optional[str] = None
) -> str:
    """Return 'ok', 'forbidden', or 'not_found' for project ownership."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute('SELECT user_uid FROM projects WHERE id = ?', (project_id,)).fetchone()
        if not row:
            return 'not_found'
        if row['user_uid'] != user_uid:
            return 'forbidden'
        return 'ok'


def create_project(
    user_uid: str,
    filename: str,
    file_type: str,
    source_lang: str = 'ko',
    target_lang: str = 'zh',
    status: str = 'pending',
    project_id: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Insert or update a user's project record; raises PermissionError if owned by another user."""
    init_db(db_path)
    pid = project_id or f'proj_{uuid.uuid4().hex[:12]}'
    now = _utc_now()
    with get_connection(db_path) as conn:
        existing = conn.execute('SELECT id, user_uid FROM projects WHERE id = ?', (pid,)).fetchone()
        if existing:
            if existing['user_uid'] != user_uid:
                raise PermissionError('Forbidden: project belongs to another user')
            conn.execute(
                """
                UPDATE projects
                SET filename = ?, file_type = ?, source_lang = ?, target_lang = ?, status = ?, updated_at = ?
                WHERE id = ? AND user_uid = ?
                """,
                (filename, file_type, source_lang, target_lang, status, now, pid, user_uid),
            )
        else:
            conn.execute(
                """
                INSERT INTO projects (id, user_uid, filename, file_type, source_lang, target_lang, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (pid, user_uid, filename, file_type, source_lang, target_lang, status, now, now),
            )
        if meta:
            _set_project_meta(conn, user_uid, pid, meta)
        row = conn.execute(
            'SELECT * FROM projects WHERE id = ? AND user_uid = ?',
            (pid, user_uid),
        ).fetchone()
        return _row_to_project(conn, row)


def get_project(
    project_id: str, user_uid: str, db_path: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            'SELECT * FROM projects WHERE id = ? AND user_uid = ?',
            (project_id, user_uid),
        ).fetchone()
        if not row:
            return None
        return _row_to_project(conn, row)


def list_projects(user_uid: str, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            'SELECT * FROM projects WHERE user_uid = ? ORDER BY updated_at DESC',
            (user_uid,),
        ).fetchall()
        return [_row_to_project(conn, row) for row in rows]


def update_project(
    project_id: str,
    user_uid: str,
    status: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
    filename: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    init_db(db_path)
    now = _utc_now()
    with get_connection(db_path) as conn:
        row = conn.execute(
            'SELECT * FROM projects WHERE id = ? AND user_uid = ?',
            (project_id, user_uid),
        ).fetchone()
        if not row:
            return None
        new_status = status if status is not None else row['status']
        new_filename = filename if filename is not None else row['filename']
        conn.execute(
            'UPDATE projects SET filename = ?, status = ?, updated_at = ? WHERE id = ? AND user_uid = ?',
            (new_filename, new_status, now, project_id, user_uid),
        )
        if meta:
            _set_project_meta(conn, user_uid, project_id, meta)
        updated = conn.execute(
            'SELECT * FROM projects WHERE id = ? AND user_uid = ?',
            (project_id, user_uid),
        ).fetchone()
        return _row_to_project(conn, updated)


def delete_project(project_id: str, user_uid: str, db_path: Optional[str] = None) -> bool:
    init_db(db_path)
    with get_connection(db_path) as conn:
        existing = conn.execute(
            'SELECT id FROM projects WHERE id = ? AND user_uid = ?',
            (project_id, user_uid),
        ).fetchone()
        if not existing:
            return False
        conn.execute('DELETE FROM settings WHERE user_uid = ? AND key = ?', (user_uid, _meta_key(project_id)))
        conn.execute('DELETE FROM projects WHERE id = ? AND user_uid = ?', (project_id, user_uid))
        return True


# ==================== Chunks ====================

def _assert_project_owner(conn: sqlite3.Connection, project_id: str, user_uid: Optional[str]) -> None:
    if user_uid is None:
        return
    row = conn.execute('SELECT user_uid FROM projects WHERE id = ?', (project_id,)).fetchone()
    if not row or row['user_uid'] != user_uid:
        raise PermissionError('Forbidden: project does not belong to user')


def upsert_chunk(
    project_id: str,
    chapter_idx: int,
    chunk_idx: int,
    source_text: str,
    translated_text: str = '',
    status: str = 'pending',
    source_hash: Optional[str] = None,
    user_uid: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    init_db(db_path)
    shash = source_hash or compute_source_hash(source_text)
    now = _utc_now()
    with get_connection(db_path) as conn:
        _assert_project_owner(conn, project_id, user_uid)
        conn.execute(
            """
            INSERT INTO chunks (project_id, chapter_idx, chunk_idx, source_hash, source_text, translated_text, status, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_id, chapter_idx, chunk_idx) DO UPDATE SET
                source_hash = excluded.source_hash,
                source_text = excluded.source_text,
                translated_text = excluded.translated_text,
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (project_id, chapter_idx, chunk_idx, shash, source_text, translated_text, status, now),
        )
        row = conn.execute(
            'SELECT * FROM chunks WHERE project_id = ? AND chapter_idx = ? AND chunk_idx = ?',
            (project_id, chapter_idx, chunk_idx),
        ).fetchone()
        return dict(row)


def upsert_chunks_batch(
    project_id: str,
    items: List[Dict[str, Any]],
    user_uid: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[tuple, Dict[str, Any]]:
    """Atomically upsert many chunk rows in a single SQLite transaction."""
    if not items:
        return {}
    init_db(db_path)
    now = _utc_now()
    params = []
    keys = []
    for it in items:
        ch_idx = int(it.get('chapter_idx', 0))
        ck_idx = int(it['chunk_idx'])
        src_text = it.get('source_text', '')
        shash = it.get('source_hash') or compute_source_hash(src_text)
        params.append((
            project_id,
            ch_idx,
            ck_idx,
            shash,
            src_text,
            it.get('translated_text', ''),
            it.get('status', 'pending'),
            now,
        ))
        keys.append((ch_idx, ck_idx))

    with get_connection(db_path) as conn:
        _assert_project_owner(conn, project_id, user_uid)
        conn.executemany(
            """
            INSERT INTO chunks (project_id, chapter_idx, chunk_idx, source_hash, source_text, translated_text, status, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_id, chapter_idx, chunk_idx) DO UPDATE SET
                source_hash = excluded.source_hash,
                source_text = excluded.source_text,
                translated_text = excluded.translated_text,
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            params,
        )
        out: Dict[tuple, Dict[str, Any]] = {}
        for i in range(0, len(keys), 400):
            slice_keys = keys[i:i + 400]
            placeholders = ','.join(['(?, ?)'] * len(slice_keys))
            flat_keys = [v for k in slice_keys for v in k]
            rows = conn.execute(
                f"""
                SELECT * FROM chunks
                WHERE project_id = ? AND (chapter_idx, chunk_idx) IN ({placeholders})
                """,
                [project_id, *flat_keys],
            ).fetchall()
            for r in rows:
                out[(r['chapter_idx'], r['chunk_idx'])] = dict(r)
        return out


def flush_translation_batch(
    project_id: str,
    chunk_items: List[Dict[str, Any]],
    quality_issues: Optional[List[Dict[str, Any]]] = None,
    user_uid: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[tuple, Dict[str, Any]]:
    """Atomically batch-upsert completed chunks and any associated quality issues in one transaction."""
    if not chunk_items and not quality_issues:
        return {}
    init_db(db_path)
    now = _utc_now()
    params = []
    keys = []
    for it in chunk_items:
        ch_idx = int(it.get('chapter_idx', 0))
        ck_idx = int(it['chunk_idx'])
        src_text = it.get('source_text', '')
        shash = it.get('source_hash') or compute_source_hash(src_text)
        params.append((
            project_id,
            ch_idx,
            ck_idx,
            shash,
            src_text,
            it.get('translated_text', ''),
            it.get('status', 'pending'),
            now,
        ))
        keys.append((ch_idx, ck_idx))

    with get_connection(db_path) as conn:
        _assert_project_owner(conn, project_id, user_uid)
        out: Dict[tuple, Dict[str, Any]] = {}
        if params:
            conn.executemany(
                """
                INSERT INTO chunks (project_id, chapter_idx, chunk_idx, source_hash, source_text, translated_text, status, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, chapter_idx, chunk_idx) DO UPDATE SET
                    source_hash = excluded.source_hash,
                    source_text = excluded.source_text,
                    translated_text = excluded.translated_text,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                params,
            )
            for i in range(0, len(keys), 400):
                slice_keys = keys[i:i + 400]
                placeholders = ','.join(['(?, ?)'] * len(slice_keys))
                flat_keys = [v for k in slice_keys for v in k]
                rows = conn.execute(
                    f"""
                    SELECT * FROM chunks
                    WHERE project_id = ? AND (chapter_idx, chunk_idx) IN ({placeholders})
                    """,
                    [project_id, *flat_keys],
                ).fetchall()
                for r in rows:
                    out[(r['chapter_idx'], r['chunk_idx'])] = dict(r)
        if quality_issues:
            issue_rows = []
            for issue in quality_issues:
                chunk_id = issue.get('chunk_id')
                if chunk_id is None and 'chunk_idx' in issue:
                    row = out.get((int(issue.get('chapter_idx', 0)), int(issue['chunk_idx'])))
                    if row:
                        chunk_id = row['id']
                issue_rows.append((
                    project_id,
                    chunk_id,
                    issue.get('issue_type', 'low_confidence'),
                    issue.get('severity', 'medium'),
                    issue.get('details', ''),
                    1 if issue.get('resolved') else 0,
                ))
            conn.executemany(
                """
                INSERT INTO quality_issues (project_id, chunk_id, issue_type, severity, details, resolved)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                issue_rows,
            )
        return out


def get_chunks(
    project_id: str,
    user_uid: Optional[str] = None,
    status: Optional[str] = None,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        if user_uid is not None:
            _assert_project_owner(conn, project_id, user_uid)
        if status:
            rows = conn.execute(
                'SELECT * FROM chunks WHERE project_id = ? AND status = ? ORDER BY chapter_idx, chunk_idx',
                (project_id, status),
            ).fetchall()
        else:
            rows = conn.execute(
                'SELECT * FROM chunks WHERE project_id = ? ORDER BY chapter_idx, chunk_idx',
                (project_id,),
            ).fetchall()
        return [dict(r) for r in rows]


def get_completed_chunks_map(
    project_id: str, user_uid: Optional[str] = None, db_path: Optional[str] = None
) -> Dict[str, Any]:
    completed = get_chunks(project_id, user_uid=user_uid, status='completed', db_path=db_path)
    by_pos: Dict[tuple, Dict[str, Any]] = {}
    by_hash: Dict[str, Dict[str, Any]] = {}
    for chunk in completed:
        by_pos[(chunk['chapter_idx'], chunk['chunk_idx'])] = chunk
        if chunk.get('source_hash') and chunk.get('translated_text'):
            by_hash[chunk['source_hash']] = chunk
    return {'by_pos': by_pos, 'by_hash': by_hash}


def get_cached_translation_by_hash(
    project_id: str,
    source_hash: str,
    user_uid: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Optional[str]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        if user_uid is not None:
            _assert_project_owner(conn, project_id, user_uid)
        row = conn.execute(
            """
            SELECT translated_text FROM chunks
            WHERE project_id = ? AND source_hash = ? AND status = 'completed' AND translated_text != ''
            LIMIT 1
            """,
            (project_id, source_hash),
        ).fetchone()
        return row['translated_text'] if row else None


# ==================== Glossaries ====================

def _normalize_sibling_note(raw: Any) -> str:
    text = str(raw or '').strip()
    while len(text) >= 2 and (
        (text.startswith('(') and text.endswith(')'))
        or (text.startswith('（') and text.endswith('）'))
    ):
        text = text[1:-1].strip()
    return text


def _normalize_contexts_list(raw: Any, max_contexts: int = 10) -> List[str]:
    if isinstance(raw, list):
        items = [str(c).strip() for c in raw if str(c).strip()]
        return items[:max_contexts]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(c).strip() for c in parsed if str(c).strip()][:max_contexts]
        except (ValueError, TypeError):
            pass
        return [raw.strip()]
    return []


def save_glossary(
    user_uid: str,
    project_id: Optional[str],
    entries: List[Dict[str, Any]],
    replace: bool = True,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        if project_id is not None:
            _assert_project_owner(conn, project_id, user_uid)
        if replace:
            if project_id is None:
                conn.execute('DELETE FROM glossaries WHERE user_uid = ? AND project_id IS NULL', (user_uid,))
            else:
                conn.execute('DELETE FROM glossaries WHERE user_uid = ? AND project_id = ?', (user_uid, project_id))

        seen_terms = set()
        for entry in entries:
            source_term = (
                entry.get('source_term')
                or entry.get('src')
                or entry.get('source')
                or ''
            ).strip()
            if not source_term or source_term in seen_terms:
                continue
            seen_terms.add(source_term)
            target_term = (
                entry.get('target_term')
                or entry.get('dst')
                or entry.get('translation')
                or ''
            ).strip()
            category = (
                entry.get('category')
                or entry.get('info')
                or entry.get('notes')
                or ''
            ).strip()
            notes = (entry.get('notes') or entry.get('info') or category or '').strip()
            freq_raw = entry.get('frequency', 1)
            try:
                frequency = max(0, int(freq_raw)) if freq_raw is not None else 1
            except (ValueError, TypeError):
                frequency = 1
            contexts_list = _normalize_contexts_list(entry.get('contexts'), max_contexts=10)
            contexts_json = json.dumps(contexts_list, ensure_ascii=False)
            review_action = (entry.get('review_action') or entry.get('action') or '').strip()
            review_reason = (entry.get('review_reason') or entry.get('reason') or '').strip()
            original_translation = (entry.get('original_translation') or '').strip()
            sibling_note = _normalize_sibling_note(entry.get('sibling_note'))
            approved = 1 if entry.get('approved') else 0

            if project_id is None:
                existing = conn.execute(
                    'SELECT id FROM glossaries WHERE user_uid = ? AND project_id IS NULL AND source_term = ?',
                    (user_uid, source_term),
                ).fetchone()
            else:
                existing = conn.execute(
                    'SELECT id FROM glossaries WHERE user_uid = ? AND project_id = ? AND source_term = ?',
                    (user_uid, project_id, source_term),
                ).fetchone()

            if existing:
                conn.execute(
                    """
                    UPDATE glossaries
                    SET target_term = ?, notes = ?, category = ?, frequency = ?, contexts = ?,
                        review_action = ?, review_reason = ?, original_translation = ?, sibling_note = ?, approved = ?
                    WHERE id = ?
                    """,
                    (
                        target_term,
                        notes,
                        category,
                        frequency,
                        contexts_json,
                        review_action,
                        review_reason,
                        original_translation,
                        sibling_note,
                        approved,
                        existing['id'],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO glossaries (
                        user_uid, project_id, source_term, target_term, notes,
                        category, frequency, contexts, review_action, review_reason,
                        original_translation, sibling_note, approved
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_uid,
                        project_id,
                        source_term,
                        target_term,
                        notes,
                        category,
                        frequency,
                        contexts_json,
                        review_action,
                        review_reason,
                        original_translation,
                        sibling_note,
                        approved,
                    ),
                )

        if project_id is None:
            rows = conn.execute(
                'SELECT * FROM glossaries WHERE user_uid = ? AND project_id IS NULL ORDER BY id',
                (user_uid,),
            ).fetchall()
        else:
            rows = conn.execute(
                'SELECT * FROM glossaries WHERE user_uid = ? AND project_id = ? ORDER BY id',
                (user_uid, project_id),
            ).fetchall()
        return [dict(r) for r in rows]


def get_glossary(
    user_uid: str, project_id: Optional[str] = None, db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        if project_id is None:
            rows = conn.execute(
                'SELECT * FROM glossaries WHERE user_uid = ? AND project_id IS NULL ORDER BY id',
                (user_uid,),
            ).fetchall()
        else:
            _assert_project_owner(conn, project_id, user_uid)
            rows = conn.execute(
                'SELECT * FROM glossaries WHERE user_uid = ? AND project_id = ? ORDER BY id',
                (user_uid, project_id),
            ).fetchall()
        return [dict(r) for r in rows]


def to_translator_glossary(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for e in entries:
        cat = e.get('category') or e.get('notes') or e.get('info', '')
        freq_raw = e.get('frequency', 1)
        try:
            freq = max(0, int(freq_raw)) if freq_raw is not None else 1
        except (ValueError, TypeError):
            freq = 1
        out.append(
            {
                'src': e.get('source_term', e.get('src', '')),
                'dst': e.get('target_term', e.get('dst', '')),
                'info': cat,
                'category': cat,
                'frequency': freq,
                'contexts': _normalize_contexts_list(e.get('contexts'), max_contexts=10),
                'review_action': e.get('review_action') or '',
                'review_reason': e.get('review_reason') or '',
                'original_translation': e.get('original_translation') or '',
                'sibling_note': _normalize_sibling_note(e.get('sibling_note')),
                'approved': bool(e.get('approved', 0)),
            }
        )
    return out


# ==================== Quality Issues ====================

def save_quality_issues(
    project_id: str,
    issues: List[Dict[str, Any]],
    user_uid: Optional[str] = None,
    replace: bool = False,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        if user_uid is not None:
            _assert_project_owner(conn, project_id, user_uid)
        if replace:
            conn.execute('DELETE FROM quality_issues WHERE project_id = ?', (project_id,))
        for issue in issues:
            conn.execute(
                """
                INSERT INTO quality_issues (project_id, chunk_id, issue_type, severity, details, resolved)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    issue.get('chunk_id'),
                    issue.get('issue_type', 'low_confidence'),
                    issue.get('severity', 'medium'),
                    issue.get('details', ''),
                    1 if issue.get('resolved') else 0,
                ),
            )
        rows = conn.execute(
            'SELECT * FROM quality_issues WHERE project_id = ? ORDER BY id',
            (project_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_quality_issues(
    project_id: str,
    user_uid: Optional[str] = None,
    unresolved_only: bool = False,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        if user_uid is not None:
            _assert_project_owner(conn, project_id, user_uid)
        if unresolved_only:
            rows = conn.execute(
                'SELECT * FROM quality_issues WHERE project_id = ? AND resolved = 0 ORDER BY id',
                (project_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                'SELECT * FROM quality_issues WHERE project_id = ? ORDER BY id',
                (project_id,),
            ).fetchall()
        return [dict(r) for r in rows]


def resolve_quality_issue(
    issue_id: int,
    user_uid: str,
    resolved: bool = True,
    db_path: Optional[str] = None,
) -> bool:
    init_db(db_path)
    with get_connection(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE quality_issues SET resolved = ?
            WHERE id = ? AND project_id IN (SELECT id FROM projects WHERE user_uid = ?)
            """,
            (1 if resolved else 0, issue_id, user_uid),
        )
        return cur.rowcount > 0


# ==================== Settings ====================

def get_setting(
    user_uid: str, key: str, default: Any = None, db_path: Optional[str] = None
) -> Any:
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            'SELECT value FROM settings WHERE user_uid = ? AND key = ?',
            (user_uid, key),
        ).fetchone()
        if not row:
            return default
        try:
            return json.loads(row['value'])
        except (ValueError, TypeError):
            return row['value']


def set_setting(user_uid: str, key: str, value: Any, db_path: Optional[str] = None) -> None:
    if not key or key.startswith('__project_meta__:') or 'api_key' in key.lower():
        return
    init_db(db_path)
    serialized = json.dumps(value, ensure_ascii=False)
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO settings (user_uid, key, value) VALUES (?, ?, ?)
            ON CONFLICT(user_uid, key) DO UPDATE SET value = excluded.value
            """,
            (user_uid, key, serialized),
        )


def get_all_settings(user_uid: str, db_path: Optional[str] = None) -> Dict[str, Any]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute('SELECT key, value FROM settings WHERE user_uid = ?', (user_uid,)).fetchall()
    result: Dict[str, Any] = {}
    for row in rows:
        k = row['key']
        if k.startswith('__project_meta__:') or 'api_key' in k.lower():
            continue
        try:
            result[k] = json.loads(row['value'])
        except (ValueError, TypeError):
            result[k] = row['value']
    return result


def set_settings(
    user_uid: str, mapping: Dict[str, Any], db_path: Optional[str] = None
) -> Dict[str, Any]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        for k, v in mapping.items():
            if not k or k.startswith('__project_meta__:') or 'api_key' in k.lower():
                continue
            conn.execute(
                """
                INSERT INTO settings (user_uid, key, value) VALUES (?, ?, ?)
                ON CONFLICT(user_uid, key) DO UPDATE SET value = excluded.value
                """,
                (user_uid, k, json.dumps(v, ensure_ascii=False)),
            )
    return get_all_settings(user_uid, db_path=db_path)


# ==================== User API Configs (Encrypted Secrets) ====================

def _sanitize_api_config(row: sqlite3.Row, include_encrypted: bool = False) -> Dict[str, Any]:
    d = dict(row)
    last4 = d.get('key_last4') or ''
    encrypted = d.get('api_key_encrypted') or ''
    has_key = bool(encrypted and last4)
    out = {
        'id': d['id'],
        'user_uid': d['user_uid'],
        'label': d['label'],
        'provider': d['provider'],
        'base_url': d['base_url'],
        'model_name': d['model_name'],
        'key_last4': last4,
        'masked_key': f'****{last4}' if has_key else '',
        'has_api_key': has_key,
        'is_default': bool(d['is_default']),
        'created_at': d['created_at'],
        'updated_at': d['updated_at'],
    }
    if include_encrypted:
        out['api_key_encrypted'] = encrypted
    return out


def check_api_config_ownership(config_id: str, user_uid: str, db_path: Optional[str] = None) -> str:
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute('SELECT user_uid FROM user_api_configs WHERE id = ?', (config_id,)).fetchone()
        if not row:
            return 'not_found'
        return 'ok' if row['user_uid'] == user_uid else 'forbidden'


def create_api_config(
    user_uid: str,
    label: str,
    provider: str = 'deepseek',
    base_url: str = 'https://api.deepseek.com',
    model_name: str = 'deepseek-chat',
    api_key_encrypted: str = '',
    key_last4: str = '',
    is_default: bool = False,
    config_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    init_db(db_path)
    cid = config_id or f'api_{uuid.uuid4().hex[:12]}'
    now = _utc_now()
    with get_connection(db_path) as conn:
        if is_default:
            conn.execute('UPDATE user_api_configs SET is_default = 0 WHERE user_uid = ?', (user_uid,))
        conn.execute(
            """
            INSERT INTO user_api_configs (
                id, user_uid, label, provider, base_url, model_name,
                api_key_encrypted, key_last4, is_default, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cid, user_uid, label, provider, base_url, model_name,
                api_key_encrypted, key_last4, 1 if is_default else 0, now, now,
            ),
        )
        row = conn.execute(
            'SELECT * FROM user_api_configs WHERE id = ? AND user_uid = ?',
            (cid, user_uid),
        ).fetchone()
        return _sanitize_api_config(row, include_encrypted=False)


def list_api_configs(user_uid: str, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            'SELECT * FROM user_api_configs WHERE user_uid = ? ORDER BY is_default DESC, updated_at DESC',
            (user_uid,),
        ).fetchall()
        return [_sanitize_api_config(r, include_encrypted=False) for r in rows]


def get_api_config(
    config_id: str,
    user_uid: str,
    include_encrypted: bool = False,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            'SELECT * FROM user_api_configs WHERE id = ? AND user_uid = ?',
            (config_id, user_uid),
        ).fetchone()
        if not row:
            return None
        return _sanitize_api_config(row, include_encrypted=include_encrypted)


def get_default_api_config(
    user_uid: str,
    include_encrypted: bool = False,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            'SELECT * FROM user_api_configs WHERE user_uid = ? AND is_default = 1 ORDER BY updated_at DESC LIMIT 1',
            (user_uid,),
        ).fetchone()
        if not row:
            return None
        return _sanitize_api_config(row, include_encrypted=include_encrypted)


def update_api_config(
    config_id: str,
    user_uid: str,
    label: Optional[str] = None,
    provider: Optional[str] = None,
    base_url: Optional[str] = None,
    model_name: Optional[str] = None,
    api_key_encrypted: Optional[str] = None,
    key_last4: Optional[str] = None,
    is_default: Optional[bool] = None,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    init_db(db_path)
    now = _utc_now()
    with get_connection(db_path) as conn:
        row = conn.execute(
            'SELECT * FROM user_api_configs WHERE id = ? AND user_uid = ?',
            (config_id, user_uid),
        ).fetchone()
        if not row:
            return None
        if is_default:
            conn.execute('UPDATE user_api_configs SET is_default = 0 WHERE user_uid = ?', (user_uid,))
        conn.execute(
            """
            UPDATE user_api_configs
            SET label = ?, provider = ?, base_url = ?, model_name = ?,
                api_key_encrypted = ?, key_last4 = ?, is_default = ?, updated_at = ?
            WHERE id = ? AND user_uid = ?
            """,
            (
                label if label is not None else row['label'],
                provider if provider is not None else row['provider'],
                base_url if base_url is not None else row['base_url'],
                model_name if model_name is not None else row['model_name'],
                api_key_encrypted if api_key_encrypted is not None else row['api_key_encrypted'],
                key_last4 if key_last4 is not None else row['key_last4'],
                (1 if is_default else 0) if is_default is not None else row['is_default'],
                now,
                config_id,
                user_uid,
            ),
        )
        updated = conn.execute(
            'SELECT * FROM user_api_configs WHERE id = ? AND user_uid = ?',
            (config_id, user_uid),
        ).fetchone()
        return _sanitize_api_config(updated, include_encrypted=False)


def delete_api_config(config_id: str, user_uid: str, db_path: Optional[str] = None) -> bool:
    init_db(db_path)
    with get_connection(db_path) as conn:
        cur = conn.execute(
            'DELETE FROM user_api_configs WHERE id = ? AND user_uid = ?',
            (config_id, user_uid),
        )
        return cur.rowcount > 0


# ==================== Saved Prompts ====================

def _compute_prompt_content(system_prompt: Optional[str], user_prompt: Optional[str]) -> str:
    sys_val = system_prompt or ''
    user_val = user_prompt or ''
    if sys_val.strip() and user_val.strip():
        return f'{sys_val.strip()}\n\n{user_val.strip()}'
    if user_val.strip():
        return user_val
    if sys_val.strip():
        return sys_val
    return ''


def _row_to_prompt(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    d['is_default'] = bool(d['is_default'])
    d['content'] = _compute_prompt_content(d.get('system_prompt'), d.get('user_prompt'))
    return d


def check_prompt_ownership(prompt_id: str, user_uid: str, db_path: Optional[str] = None) -> str:
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute('SELECT user_uid FROM saved_prompts WHERE id = ?', (prompt_id,)).fetchone()
        if not row:
            return 'not_found'
        return 'ok' if row['user_uid'] == user_uid else 'forbidden'


def create_prompt(
    user_uid: str,
    name: str,
    category: str = 'translation',
    system_prompt: str = '',
    user_prompt: str = '',
    is_default: bool = False,
    prompt_id: Optional[str] = None,
    db_path: Optional[str] = None,
    content: Optional[str] = None,
) -> Dict[str, Any]:
    if category not in VALID_PROMPT_CATEGORIES:
        raise ValueError(f'Invalid category: {category}')
    if content is not None:
        system_prompt = ''
        user_prompt = content
    init_db(db_path)
    pid = prompt_id or f'prm_{uuid.uuid4().hex[:12]}'
    now = _utc_now()
    with get_connection(db_path) as conn:
        if is_default:
            conn.execute(
                'UPDATE saved_prompts SET is_default = 0 WHERE user_uid = ? AND category = ?',
                (user_uid, category),
            )
        conn.execute(
            """
            INSERT INTO saved_prompts (
                id, user_uid, name, category, system_prompt, user_prompt, is_default, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (pid, user_uid, name, category, system_prompt, user_prompt, 1 if is_default else 0, now, now),
        )
        row = conn.execute(
            'SELECT * FROM saved_prompts WHERE id = ? AND user_uid = ?',
            (pid, user_uid),
        ).fetchone()
        return _row_to_prompt(row)


def list_prompts(
    user_uid: str, category: Optional[str] = None, db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        if category:
            rows = conn.execute(
                'SELECT * FROM saved_prompts WHERE user_uid = ? AND category = ? ORDER BY is_default DESC, updated_at DESC',
                (user_uid, category),
            ).fetchall()
        else:
            rows = conn.execute(
                'SELECT * FROM saved_prompts WHERE user_uid = ? ORDER BY category, is_default DESC, updated_at DESC',
                (user_uid,),
            ).fetchall()
        return [_row_to_prompt(r) for r in rows]


def get_prompt(prompt_id: str, user_uid: str, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            'SELECT * FROM saved_prompts WHERE id = ? AND user_uid = ?',
            (prompt_id, user_uid),
        ).fetchone()
        return _row_to_prompt(row) if row else None


def get_default_prompt(
    user_uid: str, category: str, db_path: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            'SELECT * FROM saved_prompts WHERE user_uid = ? AND category = ? AND is_default = 1 ORDER BY updated_at DESC LIMIT 1',
            (user_uid, category),
        ).fetchone()
        return _row_to_prompt(row) if row else None


def update_prompt(
    prompt_id: str,
    user_uid: str,
    name: Optional[str] = None,
    category: Optional[str] = None,
    system_prompt: Optional[str] = None,
    user_prompt: Optional[str] = None,
    is_default: Optional[bool] = None,
    db_path: Optional[str] = None,
    content: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if category is not None and category not in VALID_PROMPT_CATEGORIES:
        raise ValueError(f'Invalid category: {category}')
    if content is not None:
        system_prompt = ''
        user_prompt = content
    init_db(db_path)
    now = _utc_now()
    with get_connection(db_path) as conn:
        row = conn.execute(
            'SELECT * FROM saved_prompts WHERE id = ? AND user_uid = ?',
            (prompt_id, user_uid),
        ).fetchone()
        if not row:
            return None
        new_cat = category if category is not None else row['category']
        if is_default:
            conn.execute(
                'UPDATE saved_prompts SET is_default = 0 WHERE user_uid = ? AND category = ?',
                (user_uid, new_cat),
            )
        conn.execute(
            """
            UPDATE saved_prompts
            SET name = ?, category = ?, system_prompt = ?, user_prompt = ?, is_default = ?, updated_at = ?
            WHERE id = ? AND user_uid = ?
            """,
            (
                name if name is not None else row['name'],
                new_cat,
                system_prompt if system_prompt is not None else row['system_prompt'],
                user_prompt if user_prompt is not None else row['user_prompt'],
                (1 if is_default else 0) if is_default is not None else row['is_default'],
                now,
                prompt_id,
                user_uid,
            ),
        )
        updated = conn.execute(
            'SELECT * FROM saved_prompts WHERE id = ? AND user_uid = ?',
            (prompt_id, user_uid),
        ).fetchone()
        return _row_to_prompt(updated)


def delete_prompt(prompt_id: str, user_uid: str, db_path: Optional[str] = None) -> bool:
    init_db(db_path)
    with get_connection(db_path) as conn:
        cur = conn.execute(
            'DELETE FROM saved_prompts WHERE id = ? AND user_uid = ?',
            (prompt_id, user_uid),
        )
        return cur.rowcount > 0


# ==================== AI Reading Assistant History ====================

def _assistant_scope_key(project_ids: Optional[List[str]]) -> str:
    clean = sorted({str(pid or '').strip() for pid in (project_ids or []) if str(pid or '').strip()})
    return ','.join(clean)


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if raw is None or raw == '':
        return default
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, type(default)) else default
    except Exception:
        return default


def _row_to_assistant_session(row: Any, include_body: bool = True) -> Dict[str, Any]:
    d = dict(row)
    project_ids = _safe_json_loads(d.get('project_ids_json'), [])
    history = _safe_json_loads(d.get('history_json'), [])
    item: Dict[str, Any] = {
        'id': d['id'],
        'user_uid': d['user_uid'],
        'scope_key': d.get('scope_key') or '',
        'title': d.get('title') or '',
        'project_ids': project_ids,
        'message_count': len(history),
        'created_at': d.get('created_at') or '',
        'updated_at': d.get('updated_at') or '',
    }
    if include_body:
        item.update({
            'history': history,
            'relations': _safe_json_loads(d.get('relations_json'), []),
            'title_evolution': _safe_json_loads(d.get('evolution_json'), []),
            'proposals': _safe_json_loads(d.get('proposals_json'), []),
            'consistency_hints': _safe_json_loads(d.get('hints_json'), []),
        })
    return item


def get_assistant_session(
    session_id: str,
    user_uid: str,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            'SELECT * FROM assistant_sessions WHERE id = ? AND user_uid = ?',
            (session_id, user_uid),
        ).fetchone()
        return _row_to_assistant_session(row, include_body=True) if row else None


def list_assistant_sessions(
    user_uid: str,
    project_ids: Optional[List[str]] = None,
    limit: int = 50,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    init_db(db_path)
    safe_limit = max(1, min(int(limit or 50), 200))
    scope = _assistant_scope_key(project_ids) if project_ids else ''
    with get_connection(db_path) as conn:
        if scope:
            rows = conn.execute(
                'SELECT * FROM assistant_sessions WHERE user_uid = ? AND scope_key = ? ORDER BY updated_at DESC LIMIT ?',
                (user_uid, scope, safe_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                'SELECT * FROM assistant_sessions WHERE user_uid = ? ORDER BY updated_at DESC LIMIT ?',
                (user_uid, safe_limit),
            ).fetchall()
        return [_row_to_assistant_session(r, include_body=False) for r in rows]


def save_assistant_session(
    user_uid: str,
    project_ids: List[str],
    title: str = '',
    history: Optional[List[Dict[str, Any]]] = None,
    relations: Optional[List[Dict[str, Any]]] = None,
    title_evolution: Optional[List[Dict[str, Any]]] = None,
    proposals: Optional[List[Dict[str, Any]]] = None,
    consistency_hints: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    init_db(db_path)
    clean_ids = [str(pid or '').strip() for pid in (project_ids or []) if str(pid or '').strip()]
    scope = _assistant_scope_key(clean_ids)
    now = _utc_now()
    sid = str(session_id or '').strip() or str(uuid.uuid4())

    with get_connection(db_path) as conn:
        existing = conn.execute(
            'SELECT * FROM assistant_sessions WHERE id = ? AND user_uid = ?',
            (sid, user_uid),
        ).fetchone()
        if existing:
            prev = _row_to_assistant_session(existing, include_body=True)
            final_title = str(title or '').strip() or prev.get('title') or 'AI 閱讀討論'
            final_history = history if history is not None else prev['history']
            final_relations = relations if relations is not None else prev['relations']
            final_evolution = title_evolution if title_evolution is not None else prev['title_evolution']
            final_proposals = proposals if proposals is not None else prev['proposals']
            final_hints = consistency_hints if consistency_hints is not None else prev['consistency_hints']
            conn.execute(
                """
                UPDATE assistant_sessions
                SET scope_key = ?, title = ?, project_ids_json = ?, history_json = ?,
                    relations_json = ?, evolution_json = ?, proposals_json = ?, hints_json = ?,
                    updated_at = ?
                WHERE id = ? AND user_uid = ?
                """,
                (
                    scope,
                    final_title,
                    json.dumps(clean_ids, ensure_ascii=False),
                    json.dumps(final_history, ensure_ascii=False),
                    json.dumps(final_relations, ensure_ascii=False),
                    json.dumps(final_evolution, ensure_ascii=False),
                    json.dumps(final_proposals, ensure_ascii=False),
                    json.dumps(final_hints, ensure_ascii=False),
                    now,
                    sid,
                    user_uid,
                ),
            )
        else:
            final_title = str(title or '').strip() or 'AI 閱讀討論'
            conn.execute(
                """
                INSERT INTO assistant_sessions (
                    id, user_uid, scope_key, title, project_ids_json, history_json,
                    relations_json, evolution_json, proposals_json, hints_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    user_uid,
                    scope,
                    final_title,
                    json.dumps(clean_ids, ensure_ascii=False),
                    json.dumps(history or [], ensure_ascii=False),
                    json.dumps(relations or [], ensure_ascii=False),
                    json.dumps(title_evolution or [], ensure_ascii=False),
                    json.dumps(proposals or [], ensure_ascii=False),
                    json.dumps(consistency_hints or [], ensure_ascii=False),
                    now,
                    now,
                ),
            )
        row = conn.execute(
            'SELECT * FROM assistant_sessions WHERE id = ? AND user_uid = ?',
            (sid, user_uid),
        ).fetchone()
        return _row_to_assistant_session(row, include_body=True)


def delete_assistant_session(
    session_id: str,
    user_uid: str,
    db_path: Optional[str] = None,
) -> bool:
    init_db(db_path)
    with get_connection(db_path) as conn:
        cur = conn.execute(
            'DELETE FROM assistant_sessions WHERE id = ? AND user_uid = ?',
            (session_id, user_uid),
        )
        return cur.rowcount > 0


# ==================== AI Full-Book Review Agent Jobs ====================

def _row_to_assistant_review_job(row: Any, include_body: bool = True) -> Dict[str, Any]:
    d = dict(row)
    project_ids = _safe_json_loads(d.get('project_ids_json'), [])
    progress = _safe_json_loads(d.get('progress_json'), {})
    suggestions = _safe_json_loads(d.get('suggestions_json'), [])
    item: Dict[str, Any] = {
        'id': d['id'],
        'user_uid': d['user_uid'],
        'scope_key': d.get('scope_key') or '',
        'title': d.get('title') or '',
        'project_ids': project_ids,
        'status': d.get('status') or 'running',
        'progress': progress,
        'suggestion_count': len(suggestions),
        'created_at': d.get('created_at') or '',
        'updated_at': d.get('updated_at') or '',
    }
    if include_body:
        item.update({
            'config': _safe_json_loads(d.get('config_json'), {}),
            'survey': _safe_json_loads(d.get('survey_json'), {}),
            'reviewed_keys': _safe_json_loads(d.get('reviewed_keys_json'), []),
            'suggestions': suggestions,
            'conflicts': _safe_json_loads(d.get('conflicts_json'), []),
            'errors': _safe_json_loads(d.get('errors_json'), []),
        })
    return item


def get_assistant_review_job(
    job_id: str,
    user_uid: str,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            'SELECT * FROM assistant_review_jobs WHERE id = ? AND user_uid = ?',
            (job_id, user_uid),
        ).fetchone()
        return _row_to_assistant_review_job(row, include_body=True) if row else None


def list_assistant_review_jobs(
    user_uid: str,
    project_ids: Optional[List[str]] = None,
    limit: int = 20,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    init_db(db_path)
    safe_limit = max(1, min(int(limit or 20), 100))
    scope = _assistant_scope_key(project_ids) if project_ids else ''
    with get_connection(db_path) as conn:
        if scope:
            rows = conn.execute(
                'SELECT * FROM assistant_review_jobs WHERE user_uid = ? AND scope_key = ? ORDER BY updated_at DESC LIMIT ?',
                (user_uid, scope, safe_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                'SELECT * FROM assistant_review_jobs WHERE user_uid = ? ORDER BY updated_at DESC LIMIT ?',
                (user_uid, safe_limit),
            ).fetchall()
        return [_row_to_assistant_review_job(r, include_body=False) for r in rows]


def save_assistant_review_job(
    user_uid: str,
    project_ids: List[str],
    title: str = '',
    status: str = 'running',
    config: Optional[Dict[str, Any]] = None,
    survey: Optional[Dict[str, Any]] = None,
    progress: Optional[Dict[str, Any]] = None,
    reviewed_keys: Optional[List[str]] = None,
    suggestions: Optional[List[Dict[str, Any]]] = None,
    conflicts: Optional[List[Dict[str, Any]]] = None,
    errors: Optional[List[str]] = None,
    job_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    init_db(db_path)
    clean_ids = [str(pid or '').strip() for pid in (project_ids or []) if str(pid or '').strip()]
    scope = _assistant_scope_key(clean_ids)
    now = _utc_now()
    jid = str(job_id or '').strip() or str(uuid.uuid4())

    with get_connection(db_path) as conn:
        existing = conn.execute(
            'SELECT * FROM assistant_review_jobs WHERE id = ? AND user_uid = ?',
            (jid, user_uid),
        ).fetchone()
        if existing:
            prev = _row_to_assistant_review_job(existing, include_body=True)
            conn.execute(
                """
                UPDATE assistant_review_jobs
                SET scope_key = ?, title = ?, project_ids_json = ?, status = ?,
                    config_json = ?, survey_json = ?, progress_json = ?,
                    reviewed_keys_json = ?, suggestions_json = ?, conflicts_json = ?,
                    errors_json = ?, updated_at = ?
                WHERE id = ? AND user_uid = ?
                """,
                (
                    scope,
                    str(title or '').strip() or prev.get('title') or '全書 AI 校對',
                    json.dumps(clean_ids, ensure_ascii=False),
                    status or prev.get('status') or 'running',
                    json.dumps(config if config is not None else prev['config'], ensure_ascii=False),
                    json.dumps(survey if survey is not None else prev['survey'], ensure_ascii=False),
                    json.dumps(progress if progress is not None else prev['progress'], ensure_ascii=False),
                    json.dumps(reviewed_keys if reviewed_keys is not None else prev['reviewed_keys'], ensure_ascii=False),
                    json.dumps(suggestions if suggestions is not None else prev['suggestions'], ensure_ascii=False),
                    json.dumps(conflicts if conflicts is not None else prev.get('conflicts', []), ensure_ascii=False),
                    json.dumps(errors if errors is not None else prev['errors'], ensure_ascii=False),
                    now,
                    jid,
                    user_uid,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO assistant_review_jobs (
                    id, user_uid, scope_key, title, project_ids_json, status,
                    config_json, survey_json, progress_json, reviewed_keys_json,
                    suggestions_json, conflicts_json, errors_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    jid,
                    user_uid,
                    scope,
                    str(title or '').strip() or '全書 AI 校對',
                    json.dumps(clean_ids, ensure_ascii=False),
                    status or 'running',
                    json.dumps(config or {}, ensure_ascii=False),
                    json.dumps(survey or {}, ensure_ascii=False),
                    json.dumps(progress or {}, ensure_ascii=False),
                    json.dumps(reviewed_keys or [], ensure_ascii=False),
                    json.dumps(suggestions or [], ensure_ascii=False),
                    json.dumps(conflicts or [], ensure_ascii=False),
                    json.dumps(errors or [], ensure_ascii=False),
                    now,
                    now,
                ),
            )
        row = conn.execute(
            'SELECT * FROM assistant_review_jobs WHERE id = ? AND user_uid = ?',
            (jid, user_uid),
        ).fetchone()
        return _row_to_assistant_review_job(row, include_body=True)


def get_dismissed_review_fingerprints(
    user_uid: str,
    project_ids: List[str],
    db_path: Optional[str] = None,
) -> Set[str]:
    """Collect fingerprints of previously dismissed suggestions for this scope so re-runs skip them."""
    init_db(db_path)
    scope = _assistant_scope_key(project_ids)
    if not scope:
        return set()
    fps: Set[str] = set()
    with get_connection(db_path) as conn:
        rows = conn.execute(
            'SELECT suggestions_json FROM assistant_review_jobs WHERE user_uid = ? AND scope_key = ? ORDER BY updated_at DESC LIMIT 10',
            (user_uid, scope),
        ).fetchall()
        for r in rows:
            for sg in _safe_json_loads(r['suggestions_json'], []):
                if isinstance(sg, dict) and sg.get('status') == 'dismissed':
                    sid = str(sg.get('segment_id') or '')
                    orig = str(sg.get('original_dst') or '')
                    sugg = str(sg.get('suggested_dst') or '')
                    if sid and orig:
                        fps.add(f'{sid}||{orig}||{sugg}')
    return fps


def delete_assistant_review_job(
    job_id: str,
    user_uid: str,
    db_path: Optional[str] = None,
) -> bool:
    init_db(db_path)
    with get_connection(db_path) as conn:
        cur = conn.execute(
            'DELETE FROM assistant_review_jobs WHERE id = ? AND user_uid = ?',
            (job_id, user_uid),
        )
        return cur.rowcount > 0
