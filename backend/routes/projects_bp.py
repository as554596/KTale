# -*- coding: utf-8 -*-
"""Health, upload, download, and saved project CRUD/resume routes."""
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import uuid
import zipfile
from typing import Any, Dict, List, Optional, Tuple

from flask import Blueprint, after_this_request, g, jsonify, request, send_file
from werkzeug.utils import secure_filename

import auth
import db
from app_state import (
    UPLOAD_FOLDER,
    _ApiLookupError,
    _build_openai_client,
    _get_server_api_key,
    _is_safe_download_path,
    _is_server_key_allowed_for_auth_users,
    _resolve_llm_config,
    _resolve_prompt,
    _user_owns_file_path,
    allowed_file,
    rate_limit,
    tasks,
)

projects_bp = Blueprint('projects_bp', __name__)


@projects_bp.route('/api/health', methods=['GET'])
def health():
    return jsonify({
        'status': 'ok',
        'version': '2.2',
        'auth_enabled': auth.is_auth_enabled(),
        'allow_server_key_for_auth_users': _is_server_key_allowed_for_auth_users() and bool(_get_server_api_key()),
    })


def _collect_series_glossary(user_uid: str, series_id: str) -> list:
    """Gather merged approved glossary entries across all volumes currently belonging to `series_id`."""
    if not user_uid or not series_id:
        return []
    projs = [
        p for p in db.list_projects(user_uid)
        if ((p.get('meta') or {}).get('series_id') or '') == series_id
    ]
    projs.sort(key=lambda p: (
        int((p.get('meta') or {}).get('volume_index') or 999999),
        str(p.get('filename') or ''),
    ))
    merged = {}
    for p in projs:
        for item in db.to_translator_glossary(db.get_glossary(user_uid, p['id'])):
            src = (item.get('src') or '').strip()
            if not src or (item.get('review_action') or '') == 'drop':
                continue
            entry = dict(item)
            entry['approved'] = True
            if src not in merged:
                merged[src] = entry
            else:
                ex = merged[src]
                if not (ex.get('dst') or '').strip() and (entry.get('dst') or '').strip():
                    ex['dst'] = entry['dst']
                if not (ex.get('category') or '').strip() and (entry.get('category') or '').strip():
                    ex['category'] = entry['category']
                    ex['info'] = entry['category']
                if not (ex.get('sibling_note') or '').strip() and (entry.get('sibling_note') or '').strip():
                    ex['sibling_note'] = entry['sibling_note']
                ex['frequency'] = max(int(ex.get('frequency') or 0), int(entry.get('frequency') or 0))
    return list(merged.values())


def _auto_translate_upload_names(
    orig_filename: str,
    series_title: str = '',
    *,
    user_uid=None,
    api_config_id: str = '',
    base_url: str = '',
    model: str = '',
    output_language: str = 'zh-TW',
    preset_zh_title: str = '',
):
    """Translate non-Chinese uploaded book filename (and optional series_title) cleanly.

    Uses 1 LLM call at most when an API key is configured; returns originals untouched
    without raising or blocking upload if no key is configured or the API call fails.
    """
    raw_name = Path(orig_filename or '').name or 'novel.txt'
    ext = Path(raw_name).suffix
    stem = raw_name[:-len(ext)] if ext else raw_name
    clean_stem = re.sub(r'^(?:\d{10,16}[_-]+)+', '', stem).strip() or stem

    # Skip generic single-word ASCII placeholders like "upload.epub" or "vol1.txt"
    has_ko_ja = bool(re.search(r'[\uac00-\ud7af\u3040-\u30ff]', clean_stem))
    has_han = bool(re.search(r'[\u4e00-\u9fff]', clean_stem))
    if not has_ko_ja and not has_han:
        ascii_words = re.findall(r'[A-Za-z]+', clean_stem)
        placeholder_words = {'upload', 'file', 'document', 'untitled', 'test', 'sample', 'book', 'novel', 'ebook', 'txt', 'epub', 'vol', 'ch', 'chapter', 'part'}
        if not ascii_words or (len(ascii_words) == 1 and ascii_words[0].lower() in placeholder_words):
            return raw_name, series_title, '', 'skipped_placeholder'

    if preset_zh_title:
        zh = str(preset_zh_title).strip()
    else:
        source_for_title = re.sub(
            r'\s*[\(（]\s*\d+\s*[～~\-]\s*\d+\s*[卷集冊話]?[\)）]\s*$',
            '',
            series_title.strip(),
        ).strip() if series_title.strip() else clean_stem
        # Strip trailing single-volume markers when deriving pure book title so AI translates book name cleanly
        if not series_title.strip():
            trimmed = re.sub(
                r'[\s_\-]*(?:(?:제\s*)?\d+(?:\s*[～~\-]\s*\d+)?\s*(?:권|화|회|장|부|편|卷|話|章|回|集|冊)(?:\s*(?:완결?|完))?|[\(（\[](?:\d+\s*[～~\-]\s*\d+|\d+\s*[권화회卷話]|완결?|外傳|番外)[\)）\]])$',
                '',
                source_for_title,
                flags=re.IGNORECASE,
            ).strip()
            if trimmed:
                source_for_title = trimmed
        _, zh, note = _translate_book_title_with_default_api(
            source_for_title,
            user_uid=user_uid,
            api_config_id=api_config_id,
            base_url=base_url,
            model=model,
            output_language=output_language,
        )
        if not zh:
            return raw_name, series_title, '', note

    new_filename = raw_name if zh in clean_stem else f"{zh} {clean_stem}{ext}"
    new_series_title = series_title
    if series_title.strip() and zh not in series_title:
        new_series_title = f"{zh} {series_title.strip()}"
    return new_filename, new_series_title, zh, ('reused' if preset_zh_title else 'translated')


@projects_bp.route('/api/upload', methods=['POST'])
def upload_file():
    """Upload a file (EPUB or TXT), with optional series grouping, cover attachment, title translation, and glossary inheritance."""
    from upload_handler import handle_upload

    if 'file' not in request.files:
        return jsonify({'status': 'error', 'error': '沒有文件'}), 400

    file = request.files['file']

    if file.filename == '':
        return jsonify({'status': 'error', 'error': '文件名為空'}), 400

    if not allowed_file(file.filename):
        return jsonify({'status': 'error', 'error': '不支持的文件格式（僅支持 .epub 和 .txt）'}), 400

    result = handle_upload(file, UPLOAD_FOLDER)

    if result['status'] == 'error':
        return jsonify(result), 500

    user_uid = g.current_user['uid'] if g.current_user else None
    series_id = (request.form.get('series_id') or '').strip()
    series_title = (request.form.get('series_title') or '').strip()
    orig_display_name = result.get('filename') or secure_filename(file.filename)

    translated_zh_title = ''
    title_note = 'disabled'
    if _parse_bool_flag(request.form.get('translate_title'), default=True):
        try:
            orig_display_name, series_title, translated_zh_title, title_note = _auto_translate_upload_names(
                orig_display_name,
                series_title,
                user_uid=user_uid,
                api_config_id=(request.form.get('api_config_id') or '').strip(),
                base_url=(request.form.get('base_url') or '').strip(),
                model=(request.form.get('model') or '').strip(),
                output_language=(request.form.get('output_language') or 'zh-HK').strip(),
                preset_zh_title=(request.form.get('translated_zh_title') or '').strip(),
            )
        except Exception:
            title_note = 'error'

    result['filename'] = orig_display_name
    result['translated_zh_title'] = translated_zh_title
    result['title_translation_note'] = title_note

    if g.current_user:
        meta = {'file_path': result.get('filepath', '')}
        raw_vol_idx = request.form.get('volume_index')
        inherited_terms = []
        if series_id:
            meta['series_id'] = series_id
            if series_title:
                meta['series_title'] = series_title
            if raw_vol_idx is not None and str(raw_vol_idx).strip().isdigit():
                meta['volume_index'] = int(str(raw_vol_idx).strip())
            inherited_terms = _collect_series_glossary(user_uid, series_id)

        cover_file = request.files.get('cover')
        cover_url = (request.form.get('cover_url') or '').strip()
        if cover_file and getattr(cover_file, 'filename', ''):
            cext = Path(cover_file.filename).suffix.lower()
            if cext in ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg'):
                cov_dest = Path(UPLOAD_FOLDER) / f"cover_{uuid.uuid4().hex[:12]}{cext}"
                cover_file.save(str(cov_dest))
                meta['cover_path'] = str(cov_dest)
        elif cover_url:
            meta['cover_url'] = cover_url

        project = db.create_project(
            user_uid=user_uid,
            filename=orig_display_name,
            file_type=result.get('file_type', 'txt'),
            source_lang=request.form.get('source_lang', 'ko'),
            target_lang=request.form.get('target_lang', 'zh'),
            status='uploaded',
            meta=meta,
        )
        if inherited_terms:
            db.save_glossary(user_uid, project['id'], inherited_terms, replace=True)
        result['project_id'] = project['id']
        result['series_id'] = series_id or None
        result['series_title'] = series_title or None
        result['inherited_glossary_count'] = len(inherited_terms)
    else:
        result['project_id'] = None
        result['series_title'] = series_title or None
        result['inherited_glossary_count'] = 0
    return jsonify(result)


def _build_zh_download_filename(source_name: str, disk_path: Path) -> str:
    """Build `<original_title_without_ext>.zh.<ext>` without timestamp prefixes, duplicate extensions, or `.zh` suffixes."""
    ext = (disk_path.suffix or Path(source_name or '').suffix or '.txt').lower()
    if ext not in ('.epub', '.txt'):
        ext = Path(source_name or '').suffix.lower() or '.txt'

    stem = Path(source_name).name if source_name else disk_path.name
    lower = stem.lower()
    for sfx in ('.epub', '.txt'):
        if lower.endswith(sfx):
            stem = stem[:-len(sfx)]
            lower = stem.lower()
            break
    for sfx in ('_smart_translated', '_translated'):
        if lower.endswith(sfx):
            stem = stem[:-len(sfx)]
            lower = stem.lower()
    while lower.endswith('.zh') or lower.endswith('.epub') or lower.endswith('.txt'):
        if lower.endswith('.zh'):
            stem = stem[:-3]
        elif lower.endswith('.epub'):
            stem = stem[:-5]
        elif lower.endswith('.txt'):
            stem = stem[:-4]
        lower = stem.lower()

    stem = re.sub(r'^(?:\d{10,16}[_-]+)+', '', stem).strip() or 'translated_novel'
    return f"{stem}.zh{ext}"


@projects_bp.route('/api/download/<path:filepath>', methods=['GET'])
def download_file(filepath):
    """Download the translated file (restricted to guest tasks or current user's files in upload/output folders)"""
    filepath = Path(filepath)
    user_uid = g.current_user['uid'] if g.current_user else None

    if not _is_safe_download_path(filepath):
        return jsonify({'status': 'error', 'error': '無權訪問該文件路徑'}), 403

    if not _user_owns_file_path(user_uid, filepath.resolve()):
        return jsonify({'status': 'error', 'error': '無權訪問該文件'}), 403

    if not filepath.exists():
        return jsonify({'status': 'error', 'error': '文件不存在'}), 404

    return send_file(
        str(filepath),
        as_attachment=True,
        download_name=_build_zh_download_filename(filepath.name, filepath),
    )


def _resolve_task_target_lang(task_id: str, user_uid=None, fallback: str = 'zh-HK') -> str:
    """Resolve output/target language recorded on a task or DB project."""
    if task_id in tasks:
        t = tasks[task_id]
        params = t.get('params') or {}
        lang = t.get('output_language') or t.get('target_lang') or params.get('output_language') or params.get('target_lang')
        if lang:
            return str(lang).strip()
    if user_uid and task_id:
        project = db.get_project(task_id, user_uid=user_uid)
        if project:
            meta = project.get('meta') or {}
            lang = meta.get('output_language') or project.get('target_lang') or meta.get('target_lang')
            if lang:
                return str(lang).strip()
    return fallback


def _prepare_normalized_download_copy(
    filepath: Path,
    target_lang: str,
    work_dir: Path = None,
    post_replace_config=None,
):
    """
    Create a temporary normalized copy for EPUB/TXT downloads using user's
    post-replace config (or default Traditional Chinese rules) without mutating originals.
    """
    from language.traditional_converter import normalize_output_language
    from quality.batch_replacement import normalize_file_default_traditional_rules

    if post_replace_config is None and normalize_output_language(target_lang) == 'simplified':
        return filepath, None
    ext = filepath.suffix.lower()
    if ext not in ('.epub', '.txt'):
        return filepath, None

    owned_dir = None
    target_dir = work_dir
    if target_dir is None:
        owned_dir = Path(tempfile.mkdtemp(prefix='ktale_dl_norm_'))
        target_dir = owned_dir

    tmp_copy = target_dir / f"norm_{len(list(target_dir.iterdir())):03d}{ext}"
    shutil.copy2(str(filepath), str(tmp_copy))
    try:
        changed = normalize_file_default_traditional_rules(
            str(tmp_copy),
            target_lang=target_lang,
            post_replace_config=post_replace_config,
        )
    except Exception:
        changed = False
    if changed:
        return tmp_copy, owned_dir
    try:
        tmp_copy.unlink(missing_ok=True)
    except OSError:
        pass
    if owned_dir is not None:
        shutil.rmtree(owned_dir, ignore_errors=True)
    return filepath, None


@projects_bp.route('/api/download-result/<task_id>', methods=['GET'])
def download_result(task_id):
    """Download the translated result file by task_id or project_id"""
    user_uid = g.current_user['uid'] if g.current_user else None
    result_file = None
    source_name = None
    if task_id in tasks:
        owner = tasks[task_id].get('user_uid')
        if owner is not None:
            if not user_uid:
                return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
            if owner != user_uid:
                return jsonify({'status': 'error', 'error': '無權訪問該任務'}), 403
        result_file = tasks[task_id].get('result_file')
        source_name = (
            tasks[task_id].get('original_filename')
            or tasks[task_id].get('title')
            or (Path(tasks[task_id]['file_path']).name if tasks[task_id].get('file_path') else None)
        )
    if user_uid:
        ownership = db.check_project_ownership(task_id, user_uid)
        if ownership == 'forbidden':
            return jsonify({'status': 'error', 'error': '無權訪問該專案'}), 403
        project = db.get_project(task_id, user_uid=user_uid)
        if project:
            meta = project.get('meta') or {}
            preferred_name = (
                project.get('original_filename')
                or project.get('title')
                or meta.get('original_filename')
                or meta.get('title')
                or project.get('filename')
            )
            if preferred_name:
                source_name = preferred_name
            if not result_file:
                result_file = meta.get('result_file')

    if not result_file:
        return jsonify({'status': 'error', 'error': '找不到翻譯文件'}), 404

    filepath = Path(result_file)
    if not _is_safe_download_path(filepath) or not filepath.exists():
        return jsonify({'status': 'error', 'error': '文件不存在'}), 404

    from language.traditional_converter import resolve_post_replace_config
    target_lang = _resolve_task_target_lang(task_id, user_uid=user_uid)
    pr_cfg = resolve_post_replace_config(user_uid=user_uid)
    send_path, owned_norm_dir = _prepare_normalized_download_copy(filepath, target_lang, post_replace_config=pr_cfg)
    resp = send_file(
        str(send_path),
        as_attachment=True,
        download_name=_build_zh_download_filename(source_name or filepath.name, filepath),
    )
    if owned_norm_dir is not None:
        @after_this_request
        def _cleanup_dl_norm(response):
            shutil.rmtree(owned_norm_dir, ignore_errors=True)
            return response
    return resp


def _locate_downloadable_result(task_id: str, user_uid):
    """Resolve (filepath, clean_zh_download_name, error_response_tuple_or_None) for one task/project."""
    result_file = None
    source_name = None
    if task_id in tasks:
        owner = tasks[task_id].get('user_uid')
        if owner is not None:
            if not user_uid:
                return None, None, (jsonify({'status': 'error', 'error': 'Unauthorized'}), 401)
            if owner != user_uid:
                return None, None, (jsonify({'status': 'error', 'error': '無權訪問該任務'}), 403)
        result_file = tasks[task_id].get('result_file')
        source_name = (
            tasks[task_id].get('original_filename')
            or tasks[task_id].get('title')
            or (Path(tasks[task_id]['file_path']).name if tasks[task_id].get('file_path') else None)
        )
    if user_uid:
        ownership = db.check_project_ownership(task_id, user_uid)
        if ownership == 'forbidden':
            return None, None, (jsonify({'status': 'error', 'error': '無權訪問該專案'}), 403)
        project = db.get_project(task_id, user_uid=user_uid)
        if project:
            meta = project.get('meta') or {}
            preferred_name = (
                project.get('original_filename')
                or project.get('title')
                or meta.get('original_filename')
                or meta.get('title')
                or project.get('filename')
            )
            if preferred_name:
                source_name = preferred_name
            if not result_file:
                result_file = meta.get('result_file')

    if not result_file:
        return None, None, (jsonify({'status': 'error', 'error': '找不到翻譯文件'}), 404)

    filepath = Path(result_file)
    if not _is_safe_download_path(filepath) or not filepath.exists():
        return None, None, (jsonify({'status': 'error', 'error': '文件不存在'}), 404)

    dl_name = _build_zh_download_filename(source_name or filepath.name, filepath)
    return filepath, dl_name, None


@projects_bp.route('/api/download-batch-zip', methods=['GET', 'POST'])
def download_batch_zip():
    """Package multiple translated volumes into a single ZIP with clean `<title>.zh.<ext>` names."""
    user_uid = g.current_user['uid'] if g.current_user else None
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        raw_ids = data.get('task_ids') or []
        archive_raw = data.get('archive_name') or ''
    else:
        raw_param = request.args.get('task_ids') or ''
        raw_ids = [s.strip() for s in raw_param.split(',') if s.strip()]
        archive_raw = request.args.get('archive_name') or ''

    task_ids = []
    seen_ids = set()
    for tid in raw_ids:
        t = str(tid or '').strip()
        if t and t not in seen_ids:
            seen_ids.add(t)
            task_ids.append(t)

    if not task_ids:
        return jsonify({'status': 'error', 'error': '缺少 task_ids 參數'}), 400

    resolved_items = []
    used_arc_names = {}
    resolved_series_title = ''
    for tid in task_ids:
        filepath, dl_name, err_resp = _locate_downloadable_result(tid, user_uid)
        if err_resp is not None:
            resp_obj, code = err_resp
            if code in (401, 403):
                return resp_obj, code
            continue
        if not resolved_series_title and user_uid:
            proj = db.get_project(tid, user_uid=user_uid)
            st = ((proj or {}).get('meta') or {}).get('series_title') or ''
            if str(st).strip():
                resolved_series_title = str(st).strip()
        arc_name = dl_name
        if arc_name in used_arc_names:
            used_arc_names[arc_name] += 1
            p_name = Path(arc_name)
            stem = p_name.stem[:-3] if p_name.stem.lower().endswith('.zh') else p_name.stem
            zh_tag = '.zh' if p_name.stem.lower().endswith('.zh') else ''
            arc_name = f"{stem} ({used_arc_names[dl_name]}){zh_tag}{p_name.suffix}"
        else:
            used_arc_names[arc_name] = 1
        resolved_items.append((tid, filepath, arc_name))

    if not resolved_items:
        return jsonify({'status': 'error', 'error': '找不到可下載的翻譯文件'}), 404

    from language.traditional_converter import resolve_post_replace_config
    zip_pr_cfg = resolve_post_replace_config(user_uid=user_uid)
    tmp_norm_dir = Path(tempfile.mkdtemp(prefix='ktale_zip_norm_'))
    fd, tmp_zip_path = tempfile.mkstemp(suffix='.zip')
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp_zip_path, 'w') as zf:
            for tid, filepath, arc_name in resolved_items:
                tlang = _resolve_task_target_lang(tid, user_uid=user_uid)
                norm_path, _ = _prepare_normalized_download_copy(
                    filepath, tlang, work_dir=tmp_norm_dir, post_replace_config=zip_pr_cfg
                )
                comp = zipfile.ZIP_STORED if str(arc_name).lower().endswith('.epub') else zipfile.ZIP_DEFLATED
                zf.write(str(norm_path), arcname=arc_name, compress_type=comp)
    except Exception as exc:
        shutil.rmtree(tmp_norm_dir, ignore_errors=True)
        if os.path.exists(tmp_zip_path):
            try:
                os.remove(tmp_zip_path)
            except OSError:
                pass
        return jsonify({'status': 'error', 'error': f'打包 ZIP 失敗: {exc}'}), 500

    @after_this_request
    def _cleanup_tmp_zip(response):
        shutil.rmtree(tmp_norm_dir, ignore_errors=True)
        try:
            if os.path.exists(tmp_zip_path):
                os.remove(tmp_zip_path)
        except OSError:
            pass
        return response

    raw_arch = str(archive_raw or '').strip()
    if not raw_arch or raw_arch == 'translated_volumes':
        cand_title = resolved_series_title
        if cand_title:
            cand_title = re.sub(r'\s*[\(（]\s*1\s*[～~\-]\s*\d+\s*卷\s*[\)）]$', '', cand_title).strip() or cand_title
        else:
            first_arc = resolved_items[0][2]
            stem = Path(first_arc).stem
            if stem.lower().endswith('.zh'):
                stem = stem[:-3]
            stripped = re.sub(
                r'[\s_.-]*(?:第?\s*\d+\s*[卷集冊話章]|vol(?:ume)?\.?\s*\d+|v\d+|\(\d+\)|\[\d+\])$',
                '',
                stem,
                flags=re.IGNORECASE,
            ).strip()
            cand_title = stripped or stem
        raw_arch = cand_title or 'translated_volumes'

    clean_archive = re.sub(r'[\\/:*?"<>|]+', '_', raw_arch).strip() or 'translated_volumes'
    while clean_archive.lower().endswith('.zip') or clean_archive.lower().endswith('.zh'):
        if clean_archive.lower().endswith('.zip'):
            clean_archive = clean_archive[:-4]
        elif clean_archive.lower().endswith('.zh'):
            clean_archive = clean_archive[:-3]
    clean_archive = clean_archive.strip() or 'translated_volumes'
    clean_archive = f"{clean_archive}.zh"

    return send_file(
        tmp_zip_path,
        mimetype='application/zip',
        as_attachment=True,
        download_name=f"{clean_archive}.zip",
    )


@projects_bp.route('/api/projects', methods=['GET'])
def api_list_projects():
    user_uid = g.current_user['uid']
    projects = db.list_projects(user_uid)
    counts_by_pid = {}
    try:
        with db.get_connection() as conn:
            rows = conn.execute(
                'SELECT project_id, COUNT(*) AS cnt FROM glossaries WHERE user_uid = ? AND project_id IS NOT NULL GROUP BY project_id',
                (user_uid,),
            ).fetchall()
            for r in rows:
                counts_by_pid[str(r['project_id'])] = int(r['cnt'] or 0)
    except Exception:
        counts_by_pid = {}
    for p in projects:
        p['glossary_count'] = counts_by_pid.get(str(p.get('id') or ''), 0)
    return jsonify({'status': 'success', 'projects': projects})


def _maybe_auto_recount_project_glossary(user_uid, project_id, project_row, glossary_rows):
    """Auto-recount frequencies and extract up to 10 diverse contexts when an older project lacks them."""
    if not glossary_rows or not project_row:
        return glossary_rows
    all_freq_one = all(int(r.get('frequency') if r.get('frequency') is not None else 1) <= 1 for r in glossary_rows)
    all_empty_ctx = all(not db._normalize_contexts_list(r.get('contexts')) for r in glossary_rows)
    if not (all_freq_one or all_empty_ctx):
        return glossary_rows

    file_path = (project_row.get('meta') or {}).get('file_path')
    if not file_path or not os.path.exists(file_path):
        return glossary_rows

    try:
        try:
            from glossary_review_engine import extract_text_chunks_from_file, recount_glossary_entries
        except ImportError:
            from glossary.glossary_review_engine import extract_text_chunks_from_file, recount_glossary_entries
        chunks = extract_text_chunks_from_file(file_path)
        if not chunks:
            return glossary_rows
        translator_entries = db.to_translator_glossary(glossary_rows)
        recounted = recount_glossary_entries(translator_entries, chunks, max_contexts=10, max_chars=200, drop_zero=False)
        if recounted:
            return db.save_glossary(user_uid, project_id, recounted, replace=True)
    except Exception as e:
        print(f"Auto-recount skipped for {project_id}: {e}")
    return glossary_rows


@projects_bp.route('/api/projects/<project_id>', methods=['GET'])
def api_get_project(project_id):
    user_uid = g.current_user['uid']
    ownership = db.check_project_ownership(project_id, user_uid)
    if ownership == 'not_found':
        return jsonify({'status': 'error', 'error': '專案不存在'}), 404
    if ownership == 'forbidden':
        return jsonify({'status': 'error', 'error': '無權訪問該專案'}), 403

    project = db.get_project(project_id, user_uid=user_uid)
    if project is not None:
        meta = project.get('meta') or {}
        project = {
            **project,
            'original_filename': project.get('filename', ''),
            'file_id': meta.get('file_path', ''),
        }
    glossary_rows = db.get_glossary(user_uid, project_id)
    glossary_rows = _maybe_auto_recount_project_glossary(user_uid, project_id, project, glossary_rows)
    issues = db.get_quality_issues(project_id, user_uid=user_uid)
    return jsonify({
        'status': 'success',
        'project': project,
        'glossary': db.to_translator_glossary(glossary_rows),
        'glossary_rows': glossary_rows,
        'quality_issues': issues,
    })


@projects_bp.route('/api/projects/<project_id>/resume', methods=['POST'])
@rate_limit
def api_resume_project(project_id):
    from routes.translate_bp import _start_translation_job

    user_uid = g.current_user['uid']
    ownership = db.check_project_ownership(project_id, user_uid)
    if ownership == 'not_found':
        return jsonify({'status': 'error', 'error': '專案不存在'}), 404
    if ownership == 'forbidden':
        return jsonify({'status': 'error', 'error': '無權訪問該專案'}), 403

    project = db.get_project(project_id, user_uid=user_uid)
    data = request.get_json(silent=True) or {}
    meta = project.get('meta', {})
    file_path = data.get('file') or meta.get('file_path')
    file_type = data.get('file_type') or project.get('file_type')

    if not file_path or not os.path.exists(file_path):
        return jsonify({'status': 'error', 'error': '源文件不存在，無法繼續翻譯'}), 400

    api_key, base_url, model = _resolve_llm_config(data, user_uid=user_uid, role='translate')
    if not api_key:
        return jsonify({'status': 'error', 'error': '需要 API Key（請設置環境變量、保存 API 配置或提供 X-User-API-Key）'}), 400

    glossary = data.get('glossary')
    if glossary is None:
        glossary = db.to_translator_glossary(db.get_glossary(user_uid, project_id))

    resolved_prompt = _resolve_prompt(data, user_uid=user_uid, category='translation') or meta.get('custom_prompt', '')

    _start_translation_job(
        task_id=project_id,
        project_id=project_id,
        user_uid=user_uid,
        file_path=file_path,
        file_type=file_type,
        glossary=glossary,
        api_key=api_key,
        base_url=base_url,
        model=model,
        custom_prompt=resolved_prompt,
        max_workers=data.get('max_workers', meta.get('max_workers', 10)),
        batch_size=data.get('batch_size', meta.get('batch_size', 20)),
        delay=data.get('delay', 0.3),
        use_smart_translator=data.get('use_smart_translator', meta.get('use_smart_translator', True)),
        source_lang=project.get('source_lang', 'ko'),
        target_lang=project.get('target_lang', 'zh'),
    )

    return jsonify({
        'status': 'success',
        'task_id': project_id,
        'project_id': project_id,
        'message': '已恢復翻譯任務',
    })


@projects_bp.route('/api/projects/<project_id>', methods=['DELETE'])
def api_delete_project(project_id):
    user_uid = g.current_user['uid']
    ownership = db.check_project_ownership(project_id, user_uid)
    if ownership == 'not_found':
        return jsonify({'status': 'error', 'error': '專案不存在'}), 404
    if ownership == 'forbidden':
        return jsonify({'status': 'error', 'error': '無權刪除該專案'}), 403

    db.delete_project(project_id, user_uid=user_uid)
    tasks.pop(project_id, None)
    return jsonify({'status': 'success'})


def _clean_rename_text(raw: Any, max_len: int = 240) -> str:
    text = re.sub(r'[\\/\x00\r\n]+', ' ', str(raw or ''))
    text = re.sub(r'\s+', ' ', text).strip()
    if len(text) > max_len:
        text = text[:max_len].strip()
    return text


@projects_bp.route('/api/projects/<project_id>/rename', methods=['PUT', 'POST'])
def api_rename_project(project_id):
    if not g.current_user:
        return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
    user_uid = g.current_user['uid']
    ownership = db.check_project_ownership(project_id, user_uid)
    if ownership == 'not_found':
        return jsonify({'status': 'error', 'error': '專案不存在'}), 404
    if ownership == 'forbidden':
        return jsonify({'status': 'error', 'error': '無權重新命名該專案'}), 403

    proj = db.get_project(project_id, user_uid=user_uid)
    if not proj:
        return jsonify({'status': 'error', 'error': '專案不存在'}), 404

    data = request.get_json(silent=True) or {}
    new_name = _clean_rename_text(data.get('name') or data.get('filename') or data.get('title'))
    if not new_name:
        return jsonify({'status': 'error', 'error': '請輸入新的專案名稱'}), 400

    orig_name = str(proj.get('filename') or '').strip()
    orig_ext = Path(orig_name).suffix.lower() if orig_name else ''
    if orig_ext not in ('.epub', '.txt'):
        ftype = str(proj.get('file_type') or '').strip().lower().lstrip('.')
        orig_ext = f'.{ftype}' if ftype in ('epub', 'txt') else ''
    if orig_ext and not new_name.lower().endswith(orig_ext):
        new_name = f'{new_name}{orig_ext}'

    updated = db.update_project(project_id, user_uid=user_uid, filename=new_name)
    if project_id in tasks and isinstance(tasks[project_id], dict):
        tasks[project_id]['filename'] = new_name
        tasks[project_id]['original_filename'] = new_name

    return jsonify({'status': 'success', 'project': updated, 'filename': new_name})


@projects_bp.route('/api/projects/<project_id>/glossary', methods=['GET', 'PUT'])
def api_project_glossary(project_id):
    user_uid = g.current_user['uid']
    ownership = db.check_project_ownership(project_id, user_uid)
    if ownership == 'not_found':
        return jsonify({'status': 'error', 'error': '專案不存在'}), 404
    if ownership == 'forbidden':
        return jsonify({'status': 'error', 'error': '無權訪問該專案'}), 403

    if request.method == 'GET':
        project = db.get_project(project_id, user_uid=user_uid)
        rows = db.get_glossary(user_uid, project_id)
        rows = _maybe_auto_recount_project_glossary(user_uid, project_id, project, rows)
        return jsonify({
            'status': 'success',
            'glossary': db.to_translator_glossary(rows),
            'rows': rows,
        })
    data = request.get_json(silent=True) or {}
    entries = data.get('glossary', [])
    saved = db.save_glossary(user_uid, project_id, entries, replace=True)
    extra_ids = [str(pid).strip() for pid in (data.get('project_ids') or []) if str(pid or '').strip() and str(pid).strip() != str(project_id)]
    synced_ids = [project_id]
    for extra_pid in extra_ids:
        if db.check_project_ownership(extra_pid, user_uid) == 'ok':
            db.save_glossary(user_uid, extra_pid, entries, replace=True)
            synced_ids.append(extra_pid)
    return jsonify({
        'status': 'success',
        'glossary': db.to_translator_glossary(saved),
        'count': len(saved),
        'synced_project_ids': synced_ids,
    })


@projects_bp.route('/api/projects/<project_id>/inherit-glossary', methods=['POST'])
def api_inherit_project_glossary(project_id):
    """Copy an existing/reviewed glossary from another project or series into target project(s), locking inherited translations."""
    if not g.current_user:
        return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
    user_uid = g.current_user['uid']
    ownership = db.check_project_ownership(project_id, user_uid)
    if ownership == 'not_found':
        return jsonify({'status': 'error', 'error': '專案不存在'}), 404
    if ownership == 'forbidden':
        return jsonify({'status': 'error', 'error': '無權訪問該專案'}), 403

    data = request.get_json(silent=True) or {}
    source_pid = str(data.get('source_project_id') or '').strip()
    source_sid = str(data.get('source_series_id') or '').strip()
    mode = str(data.get('mode') or 'merge').strip().lower()
    recount = bool(data.get('recount', True))

    if not source_pid and source_sid:
        all_projs = db.list_projects(user_uid)
        series_vols = [
            p for p in all_projs
            if ((p.get('meta') or {}).get('series_id') or '') == source_sid
        ]
        series_vols.sort(key=lambda p: int((p.get('meta') or {}).get('volume_index') or 999999))
        for vol in series_vols:
            if vol['id'] != project_id and db.get_glossary(user_uid, vol['id']):
                source_pid = vol['id']
                break
        if not source_pid and series_vols:
            source_pid = series_vols[0]['id']

    if not source_pid:
        return jsonify({'status': 'error', 'error': '請指定來源專案或合集'}), 400
    if source_pid == project_id:
        return jsonify({'status': 'error', 'error': '來源與目標不可為同一專案'}), 400
    src_own = db.check_project_ownership(source_pid, user_uid)
    if src_own == 'not_found':
        return jsonify({'status': 'error', 'error': '來源專案不存在'}), 404
    if src_own == 'forbidden':
        return jsonify({'status': 'error', 'error': '無權訪問來源專案'}), 403

    source_rows = db.get_glossary(user_uid, source_pid)
    source_entries = db.to_translator_glossary(source_rows)
    if not source_entries:
        return jsonify({'status': 'error', 'error': '來源專案尚未有術語表可供沿用'}), 400

    locked_source = []
    seen_src = set()
    for item in source_entries:
        src = str(item.get('src') or '').strip()
        if not src or src in seen_src:
            continue
        if (item.get('review_action') or '') == 'drop':
            continue
        seen_src.add(src)
        copied = dict(item)
        copied['approved'] = True
        locked_source.append(copied)

    if mode == 'replace':
        combined = locked_source
    else:
        existing_target = db.to_translator_glossary(db.get_glossary(user_uid, project_id))
        combined = list(locked_source)
        for item in existing_target:
            src = str(item.get('src') or '').strip()
            if src and src not in seen_src:
                seen_src.add(src)
                combined.append(item)

    target_ids = [project_id]
    for extra in (data.get('target_project_ids') or []):
        epid = str(extra or '').strip()
        if epid and epid not in target_ids and db.check_project_ownership(epid, user_uid) == 'ok':
            target_ids.append(epid)

    if recount and combined:
        try:
            from routes.glossary_bp import _enrich_glossary_contexts
            target_files = []
            for tid in target_ids:
                prow = db.get_project(tid, user_uid=user_uid)
                fp = (prow.get('meta') or {}).get('file_path') if prow else None
                if fp and os.path.exists(fp) and fp not in target_files:
                    target_files.append(fp)
            if target_files:
                combined = _enrich_glossary_contexts(combined, target_files)
        except Exception as e:
            print(f"Inherit glossary recount skipped: {e}")

    saved = db.save_glossary(user_uid, project_id, combined, replace=True)
    for extra_pid in target_ids[1:]:
        db.save_glossary(user_uid, extra_pid, combined, replace=True)

    result_glossary = db.to_translator_glossary(saved)
    return jsonify({
        'status': 'success',
        'glossary': result_glossary,
        'count': len(result_glossary),
        'inherited_count': len(locked_source),
        'synced_project_ids': target_ids,
    })


@projects_bp.route('/api/projects/group', methods=['POST'])
def api_group_projects():
    """Group multiple volume projects (or append new volumes to an existing series) and share their glossary."""
    if not g.current_user:
        return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
    user_uid = g.current_user['uid']
    data = request.get_json(silent=True) or {}
    append_series_id = str(data.get('append_to_series_id') or '').strip()

    raw_ids = data.get('project_ids') or []
    incoming_ids = []
    seen = set()
    for pid in raw_ids:
        p = str(pid or '').strip()
        if p and p not in seen:
            seen.add(p)
            incoming_ids.append(p)

    existing_series_vols = []
    if append_series_id:
        all_projs = db.list_projects(user_uid)
        existing_series_vols = [
            p for p in all_projs
            if ((p.get('meta') or {}).get('series_id') or '') == append_series_id
        ]
        existing_series_vols.sort(key=lambda p: (
            int((p.get('meta') or {}).get('volume_index') or 999999),
            str(p.get('filename') or ''),
        ))
        if not existing_series_vols:
            return jsonify({'status': 'error', 'error': '找不到要加入的目標合集'}), 404

    existing_id_set = {p['id'] for p in existing_series_vols}
    new_ids = [pid for pid in incoming_ids if pid not in existing_id_set]
    project_ids = [p['id'] for p in existing_series_vols] + new_ids

    if len(project_ids) < 2:
        return jsonify({'status': 'error', 'error': '請至少選擇 2 個專案合併為一個專案'}), 400
    if append_series_id and not new_ids:
        return jsonify({'status': 'error', 'error': '請至少選擇 1 個未分組專案加入此合集'}), 400

    proj_records = list(existing_series_vols)
    for pid in new_ids:
        ownership = db.check_project_ownership(pid, user_uid)
        if ownership == 'not_found':
            return jsonify({'status': 'error', 'error': f'找不到專案: {pid}'}), 404
        if ownership == 'forbidden':
            return jsonify({'status': 'error', 'error': f'無權訪問專案: {pid}'}), 403
        proj = db.get_project(pid, user_uid=user_uid)
        if proj:
            proj_records.append(proj)

    series_id = append_series_id or str(data.get('series_id') or '').strip() or f'series_{uuid.uuid4().hex[:12]}'
    existing_title = ''
    if existing_series_vols:
        existing_title = str((existing_series_vols[0].get('meta') or {}).get('series_title') or '').strip()
    series_title = str(data.get('series_title') or '').strip() or existing_title
    if not series_title and proj_records:
        first_name = Path(proj_records[0].get('filename') or '合集專案').stem
        series_title = re.sub(r'^(?:\d{10,16}[_-]+)+', '', first_name).strip() or '合集專案'

    for idx, pid in enumerate(project_ids, start=1):
        db.update_project(
            pid,
            user_uid=user_uid,
            meta={
                'series_id': series_id,
                'series_title': series_title,
                'volume_index': idx,
            },
        )

    merged_entries = []
    if data.get('sync_glossary', True):
        merged_by_src = {}
        for pid in project_ids:
            rows = db.get_glossary(user_uid, pid)
            is_existing_vol = pid in existing_id_set
            for item in db.to_translator_glossary(rows):
                src = (item.get('src') or '').strip()
                if not src:
                    continue
                if is_existing_vol and (item.get('review_action') or '') != 'drop':
                    item = dict(item)
                    item['approved'] = True
                if src not in merged_by_src:
                    merged_by_src[src] = dict(item)
                else:
                    existing = merged_by_src[src]
                    if not (existing.get('dst') or '').strip() and (item.get('dst') or '').strip():
                        existing['dst'] = item['dst']
                    if not (existing.get('category') or '').strip() and (item.get('category') or '').strip():
                        existing['category'] = item['category']
                        existing['info'] = item['category']
                    if not (existing.get('sibling_note') or '').strip() and (item.get('sibling_note') or '').strip():
                        existing['sibling_note'] = item['sibling_note']
                    existing['frequency'] = max(
                        int(existing.get('frequency') or 0),
                        int(item.get('frequency') or 0),
                    )
        merged_entries = list(merged_by_src.values())
        if merged_entries:
            sync_targets = new_ids if append_series_id else project_ids
            for pid in sync_targets:
                db.save_glossary(user_uid, pid, merged_entries, replace=True)

    return jsonify({
        'status': 'success',
        'series_id': series_id,
        'series_title': series_title,
        'project_ids': project_ids,
        'added_project_ids': new_ids,
        'synced_glossary_count': len(merged_entries),
    })


@projects_bp.route('/api/projects/ungroup', methods=['POST'])
def api_ungroup_projects():
    """Ungroup a series project back into individual standalone volume projects."""
    if not g.current_user:
        return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
    user_uid = g.current_user['uid']
    data = request.get_json(silent=True) or {}
    series_id = str(data.get('series_id') or '').strip()
    target_ids = [str(p or '').strip() for p in (data.get('project_ids') or []) if str(p or '').strip()]

    if series_id and not target_ids:
        all_projs = db.list_projects(user_uid)
        target_ids = [
            p['id'] for p in all_projs
            if ((p.get('meta') or {}).get('series_id') or '') == series_id
        ]

    if not target_ids:
        return jsonify({'status': 'error', 'error': '找不到對應的合集專案'}), 404

    updated_ids = []
    for pid in target_ids:
        if db.check_project_ownership(pid, user_uid) != 'ok':
            return jsonify({'status': 'error', 'error': '無權操作該專案'}), 403
        db.update_project(
            pid,
            user_uid=user_uid,
            meta={'series_id': '', 'series_title': '', 'volume_index': None},
        )
        updated_ids.append(pid)

    return jsonify({'status': 'success', 'ungrouped_ids': updated_ids})


@projects_bp.route('/api/projects/series/reorder', methods=['POST'])
def api_reorder_series_projects():
    """Persist a custom volume order (meta.volume_index = 1..N) for a saved series project."""
    if not g.current_user:
        return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
    user_uid = g.current_user['uid']
    data = request.get_json(silent=True) or {}
    series_id = str(data.get('series_id') or '').strip()
    ordered_ids = [str(p or '').strip() for p in (data.get('ordered_project_ids') or []) if str(p or '').strip()]
    if not series_id or not ordered_ids:
        return jsonify({'status': 'error', 'error': '缺少 series_id 或排序清單'}), 400

    for idx, pid in enumerate(ordered_ids, start=1):
        if db.check_project_ownership(pid, user_uid) != 'ok':
            return jsonify({'status': 'error', 'error': '無權修改該專案順序'}), 403
        proj = db.get_project(pid, user_uid=user_uid)
        if not proj or ((proj.get('meta') or {}).get('series_id') or '') != series_id:
            return jsonify({'status': 'error', 'error': f'專案 {pid} 不屬於該合集'}), 400
        db.update_project(pid, user_uid=user_uid, meta={'volume_index': idx})

    return jsonify({'status': 'success', 'series_id': series_id, 'ordered_project_ids': ordered_ids})


@projects_bp.route('/api/projects/series/<series_id>', methods=['DELETE'])
def api_delete_series(series_id):
    """Delete every volume project belonging to a series."""
    if not g.current_user:
        return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
    user_uid = g.current_user['uid']
    sid = str(series_id or '').strip()
    if not sid:
        return jsonify({'status': 'error', 'error': '缺少 series_id'}), 400

    all_projs = db.list_projects(user_uid)
    target_ids = [
        p['id'] for p in all_projs
        if ((p.get('meta') or {}).get('series_id') or '') == sid
    ]
    if not target_ids:
        return jsonify({'status': 'error', 'error': '找不到該合集專案'}), 404

    for pid in target_ids:
        db.delete_project(pid, user_uid=user_uid)
        tasks.pop(pid, None)

    return jsonify({'status': 'success', 'deleted_ids': target_ids})


@projects_bp.route('/api/projects/series/<series_id>/rename', methods=['PUT', 'POST'])
def api_rename_series(series_id):
    """Rename a grouped series collection across all its member volume projects."""
    if not g.current_user:
        return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
    user_uid = g.current_user['uid']
    sid = str(series_id or '').strip()
    if not sid:
        return jsonify({'status': 'error', 'error': '缺少 series_id'}), 400

    data = request.get_json(silent=True) or {}
    new_title = _clean_rename_text(data.get('series_title') or data.get('title') or data.get('name'))
    if not new_title:
        return jsonify({'status': 'error', 'error': '請輸入新的合集名稱'}), 400

    all_projs = db.list_projects(user_uid)
    target_ids = [
        p['id'] for p in all_projs
        if ((p.get('meta') or {}).get('series_id') or '') == sid
    ]
    if not target_ids:
        return jsonify({'status': 'error', 'error': '找不到該合集專案'}), 404

    for pid in target_ids:
        db.update_project(pid, user_uid=user_uid, meta={'series_title': new_title})

    return jsonify({
        'status': 'success',
        'series_id': sid,
        'series_title': new_title,
        'updated_ids': target_ids,
    })


def _parse_bool_flag(val, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ('1', 'true', 'yes', 'on'):
        return True
    if s in ('0', 'false', 'no', 'off', ''):
        return False
    return default


def _translate_book_title_with_default_api(
    orig_title: str,
    *,
    user_uid,
    api_config_id: str = '',
    base_url: str = '',
    model: str = '',
    output_language: str = 'zh-TW',
    glossary_rows=None,
):
    """Translate a non-Chinese book title using KTale's default translate LLM config.

    Returns (combined_title_for_output, translated_zh_title, status_note).
    Falls back safely to (orig_title, '', note) when no API key is available or translation fails.
    """
    clean_orig = re.sub(r'^(?:\d{10,16}[_-]+)+', '', str(orig_title or '')).strip()
    clean_orig = re.sub(r'\s*[\(（]\s*\d+\s*[～~\-]\s*\d+\s*[卷集冊話]?[\)）]\s*$', '', clean_orig).strip()
    if not clean_orig:
        return '', '', 'empty_title'

    # Already bilingual (contains both Hanzi and Hangul/Kana) -> do not double-translate
    has_han = bool(re.search(r'[\u4e00-\u9fff]', clean_orig))
    has_ko_ja = bool(re.search(r'[\uac00-\ud7af\u3040-\u30ff]', clean_orig))
    if has_han and has_ko_ja:
        return clean_orig, clean_orig, 'already_bilingual'

    has_non_zh = has_ko_ja or (not has_han and bool(re.search(r'[A-Za-z]', clean_orig)))
    if not has_non_zh:
        return clean_orig, clean_orig, 'already_chinese'

    has_inline_key = bool((request.headers.get('X-User-API-Key') or '').strip())
    effective_cfg_id = str(api_config_id or '').strip()
    if user_uid and not effective_cfg_id and not has_inline_key:
        try:
            user_settings = db.get_all_settings(user_uid) or {}
            effective_cfg_id = str(user_settings.get('translate_api_config_id') or '').strip()
        except Exception:
            pass

    resolve_payload = {'api_config_id': effective_cfg_id}
    if has_inline_key or not user_uid:
        resolve_payload['base_url'] = base_url
        resolve_payload['model'] = model
    else:
        # Let encrypted saved/default API config supply its own base_url & model_name unless none exists
        saved_default = (
            db.get_api_config(effective_cfg_id, user_uid, include_encrypted=False)
            if effective_cfg_id
            else db.get_default_api_config(user_uid, include_encrypted=False)
        )
        if not saved_default:
            resolve_payload['base_url'] = base_url
            resolve_payload['model'] = model

    try:
        api_key, resolved_url, resolved_model = _resolve_llm_config(
            resolve_payload,
            user_uid=user_uid,
            role='translate',
        )
    except _ApiLookupError as exc:
        return clean_orig, '', f'config_error:{exc.message}'
    if not api_key:
        return clean_orig, '', 'no_api_key'

    lang_lower = (output_language or 'zh-TW').lower()
    if 'cn' in lang_lower or 'hans' in lang_lower:
        target_label = '簡體中文'
    elif 'hk' in lang_lower:
        target_label = '香港繁體中文書面語'
    else:
        target_label = '繁體中文'

    glossary_hint = ''
    if glossary_rows:
        matched_pairs = []
        for g_row in glossary_rows:
            src = str(g_row.get('src') or '').strip()
            dst = str(g_row.get('dst') or '').strip()
            if src and dst and src in clean_orig:
                matched_pairs.append(f"{src} -> {dst}")
            if len(matched_pairs) >= 8:
                break
        if matched_pairs:
            glossary_hint = "\n參考術語表：\n" + "\n".join(matched_pairs)

    try:
        client = _build_openai_client(api_key, resolved_url, max_concurrency=1)
        resp = client.chat.completions.create(
            model=resolved_model,
            messages=[
                {
                    'role': 'system',
                    'content': (
                        f'你是專業小說編輯。請將以下小說書名精準翻譯成自然流暢的{target_label}，'
                        '只輸出翻譯後的書名本身，不要附加書名號、引號、原文或任何解釋。'
                    ),
                },
                {
                    'role': 'user',
                    'content': f'書名：{clean_orig}{glossary_hint}',
                },
            ],
            temperature=0.2,
            max_tokens=512,
        )
        raw_out = (resp.choices[0].message.content or '').strip()
        raw_out = re.sub(r'<think>.*?</think>', '', raw_out, flags=re.IGNORECASE | re.DOTALL).strip()
        first_line = next((ln.strip() for ln in raw_out.splitlines() if ln.strip()), '')
        zh_title = re.sub(r'^[《「『"\'\s]+|[》」』"\'\s]+$', '', first_line).strip()
        if zh_title and zh_title != clean_orig:
            return f"{zh_title} {clean_orig}", zh_title, 'translated'
        return clean_orig, '', 'empty_output'
    except Exception as exc:
        return clean_orig, '', f'llm_error:{type(exc).__name__}'


def _extract_pure_book_title_for_translation(raw_title: str) -> str:
    """Strip .epub/.txt ext, leading timestamps, [author] tags, and trailing volume/completion markers."""
    s = re.sub(r'\.(epub|txt)$', '', str(raw_title or '').strip(), flags=re.IGNORECASE).strip()
    s = re.sub(r'^(?:\d{10,16}[_-]+)+', '', s).strip()
    s = re.sub(r'^\s*[\[【(（][^\]】)）]{1,40}[\]】)）]\s*', '', s).strip()
    s = re.sub(r'\s*-\s*[^\s\-].{0,24}$', '', s).strip() if re.search(r'\s-\s', s) else s
    s = re.sub(r'\s*[\(（]\s*\d+\s*[～~\-]\s*\d+\s*[卷集冊話]?[\)）]\s*$', '', s).strip()
    s = re.sub(
        r'(?:[\s_\-]+(?:본외\s*완?|외전|번외|후기|완결?|완|\d+(?:\s*[～~\-]\s*\d+)?\s*(?:권|화|회|장|부|편|卷|話|章|回|集|冊)|\[\s*\d+[^\]]*\]))+\s*$',
        '',
        s,
        flags=re.IGNORECASE,
    ).strip()
    return s or str(raw_title or '').strip()


@projects_bp.route('/api/projects/translate-title', methods=['POST'])
def api_translate_project_title():
    """Translate a project or series title with the user's LLM API into '<中文書名> <原名>' format."""
    body = request.get_json(silent=True) or {}
    raw_title = str(body.get('title') or '').strip()
    clean_orig = re.sub(r'\.(epub|txt)$', '', raw_title, flags=re.IGNORECASE).strip()
    clean_orig = re.sub(r'^(?:\d{10,16}[_-]+)+', '', clean_orig).strip()
    if not clean_orig:
        return jsonify({'status': 'error', 'error': '請先輸入要翻譯的書名'}), 400

    user_uid = g.current_user['uid'] if g.current_user else None
    project_id = str(body.get('project_id') or '').strip()
    glossary_rows = None
    if user_uid and project_id and db.check_project_ownership(project_id, user_uid) == 'ok':
        try:
            glossary_rows = db.to_translator_glossary(db.get_glossary(user_uid, project_id))
        except Exception:
            glossary_rows = None

    pure_title = _extract_pure_book_title_for_translation(clean_orig)
    _, zh_title, note = _translate_book_title_with_default_api(
        pure_title,
        user_uid=user_uid,
        api_config_id=str(body.get('api_config_id') or '').strip(),
        base_url=str(body.get('base_url') or '').strip(),
        model=str(body.get('model') or '').strip(),
        output_language=str(body.get('output_language') or 'zh-HK').strip(),
        glossary_rows=glossary_rows,
    )

    if note in ('already_bilingual', 'already_chinese'):
        return jsonify({
            'status': 'success',
            'combined_title': clean_orig,
            'translated_zh_title': clean_orig,
            'original_title': clean_orig,
            'note': note,
        })

    if not zh_title:
        err_map = {
            'no_api_key': '尚未設定可用的翻譯 API Key，請先至「設定」填寫或選擇預設配置。',
            'empty_output': '模型未回傳有效的中文書名，請重試。',
        }
        err_msg = err_map.get(note, f'書名翻譯失敗（{note}）')
        return jsonify({'status': 'error', 'error': err_msg, 'note': note}), 400

    combined = clean_orig if zh_title in clean_orig else f'{zh_title} {clean_orig}'
    return jsonify({
        'status': 'success',
        'combined_title': combined,
        'translated_zh_title': zh_title,
        'original_title': clean_orig,
        'note': note,
    })


@projects_bp.route('/api/epub/merge', methods=['POST'])
def api_merge_epub():
    """Losslessly merge 2+ EPUBs (or TXT volumes auto-converted with TOC & cover) in user-chosen order."""
    from epub.epub_builder import (
        build_epub_from_txt_volumes,
        compile_chapter_regex,
        fetch_cover_from_url,
        generate_svg_cover,
    )
    from epub.epub_merger import (
        build_merged_download_filename,
        extract_first_epub_title,
        merge_epubs,
    )
    from utils.upload_handler import validate_epub_archive

    user_uid = g.current_user['uid'] if g.current_user else None
    tmp_dir = Path(tempfile.mkdtemp(prefix='ktale_epub_merge_'))

    def _cleanup():
        shutil.rmtree(tmp_dir, ignore_errors=True)

    try:
        if request.is_json:
            body = request.get_json(silent=True) or {}
            title = (body.get('title') or '').strip()
            author = (body.get('author') or '').strip()
            language = (body.get('language') or '').strip()
            raw_filename = (body.get('filename') or '').strip()
            raw_project_ids = body.get('project_ids') or []
            items_spec = body.get('items') or []
            strip_fonts = _parse_bool_flag(body.get('strip_fonts'), default=False)
            auto_translate_title = _parse_bool_flag(body.get('auto_translate_title'), default=False)
            api_config_id = str(body.get('api_config_id') or '').strip()
            llm_base_url = str(body.get('base_url') or '').strip()
            llm_model = str(body.get('model') or '').strip()
            output_language = str(body.get('output_language') or 'zh-TW').strip()
            cover_url = str(body.get('cover_url') or '').strip()
            cover_palette = str(body.get('cover_palette') or '').strip()
            chapter_regex = str(body.get('chapter_regex') or '').strip()
            uploaded_files = []
            cover_file = None
        else:
            title = (request.form.get('title') or '').strip()
            author = (request.form.get('author') or '').strip()
            language = (request.form.get('language') or '').strip()
            raw_filename = (request.form.get('filename') or '').strip()
            strip_fonts = _parse_bool_flag(request.form.get('strip_fonts'), default=False)
            auto_translate_title = _parse_bool_flag(request.form.get('auto_translate_title'), default=False)
            api_config_id = str(request.form.get('api_config_id') or '').strip()
            llm_base_url = str(request.form.get('base_url') or '').strip()
            llm_model = str(request.form.get('model') or '').strip()
            output_language = str(request.form.get('output_language') or 'zh-TW').strip()
            cover_url = str(request.form.get('cover_url') or '').strip()
            cover_palette = str(request.form.get('cover_palette') or '').strip()
            chapter_regex = str(request.form.get('chapter_regex') or '').strip()
            uploaded_files = [
                f for f in (request.files.getlist('files') or request.files.getlist('file'))
                if f and getattr(f, 'filename', '')
            ]
            cover_file = request.files.get('cover')
            items_spec = []
            raw_items = request.form.get('items')
            if raw_items:
                try:
                    items_spec = json.loads(raw_items)
                except ValueError:
                    _cleanup()
                    return jsonify({'status': 'error', 'error': 'items 排序格式無效'}), 400
            raw_project_ids = []
            for val in request.form.getlist('project_ids'):
                s = str(val or '').strip()
                if not s:
                    continue
                if s.startswith('['):
                    try:
                        parsed = json.loads(s)
                        if isinstance(parsed, list):
                            raw_project_ids.extend(parsed)
                            continue
                    except ValueError:
                        pass
                raw_project_ids.extend([p.strip() for p in s.split(',') if p.strip()])

        if not items_spec:
            items_spec = (
                [{'type': 'file', 'file_index': idx} for idx in range(len(uploaded_files))]
                + [{'type': 'project', 'id': str(pid).strip()} for pid in raw_project_ids if str(pid).strip()]
            )

        if not isinstance(items_spec, list) or len(items_spec) < 1:
            _cleanup()
            return jsonify({'status': 'error', 'error': '請至少選擇 2 本 EPUB 或 1 本 TXT 檔案'}), 400

        if chapter_regex:
            compile_chapter_regex(chapter_regex)

        cover_bytes = None
        cover_filename = None
        if cover_file and getattr(cover_file, 'filename', ''):
            cname = Path(cover_file.filename).name
            cext = Path(cname).suffix.lower()
            if cext not in ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg'):
                _cleanup()
                return jsonify({'status': 'error', 'error': '封面圖片僅支援 JPG、PNG、WEBP、GIF 或 SVG'}), 400
            cover_bytes = cover_file.read()
            if len(cover_bytes) > 10 * 1024 * 1024:
                _cleanup()
                return jsonify({'status': 'error', 'error': '封面圖片不可超過 10MB'}), 400
            cover_filename = cname
        elif cover_url:
            try:
                cover_bytes, cover_filename = fetch_cover_from_url(cover_url)
            except Exception as cov_exc:
                _cleanup()
                return jsonify({'status': 'error', 'error': f'抓取封面圖片失敗: {cov_exc}'}), 400

        resolved_sources = []
        raw_txt_sources = []
        has_epub_source = False
        first_label = ''
        saved_uploads = {}
        had_txt_source = False
        first_project_cover_path = ''
        first_project_cover_url = ''

        for idx_spec, spec in enumerate(items_spec):
            if not isinstance(spec, dict):
                continue
            kind = str(spec.get('type') or '').strip().lower()
            if kind == 'project':
                pid = str(spec.get('id') or '').strip()
                if not pid:
                    continue
                fpath, dl_name, err = _locate_downloadable_result(pid, user_uid)
                if err is not None:
                    _cleanup()
                    return err
                ext = fpath.suffix.lower()
                if ext not in ('.epub', '.txt'):
                    _cleanup()
                    return jsonify({'status': 'error', 'error': f'僅支援合併 EPUB 或 TXT 檔案（{dl_name} 為 {fpath.suffix}）'}), 400
                if user_uid and not first_project_cover_path and not first_project_cover_url:
                    proj_obj = db.get_project(pid, user_uid=user_uid) or {}
                    pmeta = proj_obj.get('meta') or {}
                    first_project_cover_path = str(pmeta.get('cover_path') or '')
                    first_project_cover_url = str(pmeta.get('cover_url') or '')

                label = re.sub(r'(\.zh)?\.(epub|txt)$', '', dl_name, flags=re.IGNORECASE).strip() or fpath.stem
                if ext == '.txt':
                    had_txt_source = True
                    raw_txt_sources.append((fpath, label))
                    conv_epub = tmp_dir / f'proj_txt_{idx_spec:03d}.epub'
                    build_epub_from_txt_volumes(
                        [(fpath, label)],
                        conv_epub,
                        title=label,
                        author=author or '',
                        language=language or 'zh-TW',
                        include_cover=(cover_bytes is None),
                        chapter_regex=chapter_regex or None,
                    )
                    resolved_sources.append((conv_epub, label))
                else:
                    has_epub_source = True
                    resolved_sources.append((fpath, label))
                if not first_label:
                    first_label = label
            elif kind == 'file':
                try:
                    fidx = int(spec.get('file_index', -1))
                except (TypeError, ValueError):
                    _cleanup()
                    return jsonify({'status': 'error', 'error': '上傳檔案索引無效'}), 400
                if fidx < 0 or fidx >= len(uploaded_files):
                    _cleanup()
                    return jsonify({'status': 'error', 'error': '找不到對應的上傳檔案'}), 400
                if fidx not in saved_uploads:
                    up = uploaded_files[fidx]
                    orig_name = Path(up.filename or f'book_{fidx}.epub').name
                    low_name = orig_name.lower()
                    if not (low_name.endswith('.epub') or low_name.endswith('.txt')):
                        _cleanup()
                        return jsonify({'status': 'error', 'error': f'不支援的檔案格式：{orig_name}，僅支援 .epub 或 .txt'}), 400
                    clean_stem = re.sub(r'^(?:\d{10,16}[_-]+)+', '', Path(orig_name).stem).strip() or f'Book {fidx + 1}'
                    if low_name.endswith('.txt'):
                        raw_txt_path = tmp_dir / f'src_{fidx:03d}.txt'
                        up.save(str(raw_txt_path))
                        dest_path = tmp_dir / f'src_{fidx:03d}.epub'
                        build_epub_from_txt_volumes(
                            [(raw_txt_path, clean_stem)],
                            dest_path,
                            title=clean_stem,
                            author=author or '',
                            language=language or 'zh-TW',
                            include_cover=(cover_bytes is None),
                            chapter_regex=chapter_regex or None,
                        )
                        saved_uploads[fidx] = ('txt', raw_txt_path, dest_path, clean_stem)
                    else:
                        dest_path = tmp_dir / f'src_{fidx:03d}.epub'
                        up.save(str(dest_path))
                        epub_err = validate_epub_archive(dest_path)
                        if epub_err:
                            _cleanup()
                            return jsonify({'status': 'error', 'error': f'{orig_name}: {epub_err}'}), 400
                        saved_uploads[fidx] = ('epub', None, dest_path, clean_stem)
                fkind, raw_txt_p, dest_p, clean_s = saved_uploads[fidx]
                if fkind == 'txt':
                    had_txt_source = True
                    raw_txt_sources.append((raw_txt_p, clean_s))
                else:
                    has_epub_source = True
                resolved_sources.append((dest_p, clean_s))
                if not first_label:
                    first_label = clean_s

        min_required = 1 if had_txt_source else 2
        if len(resolved_sources) < min_required:
            _cleanup()
            return jsonify({'status': 'error', 'error': '請至少提供 2 本有效的 EPUB 檔案（或 1 本 TXT 檔案）進行合併'}), 400

        if not cover_bytes:
            if first_project_cover_url:
                try:
                    cover_bytes, cover_filename = fetch_cover_from_url(first_project_cover_url)
                except Exception:
                    pass
            elif first_project_cover_path and os.path.exists(first_project_cover_path):
                cover_bytes = Path(first_project_cover_path).read_bytes()
                cover_filename = Path(first_project_cover_path).name

        effective_title = title
        title_note = 'disabled'
        if auto_translate_title:
            orig_base = title or extract_first_epub_title(resolved_sources[0][0]) or first_label
            proj_glossary = []
            if user_uid:
                first_proj_id = next(
                    (s.get('id') for s in items_spec if isinstance(s, dict) and s.get('type') == 'project' and s.get('id')),
                    None,
                )
                if first_proj_id:
                    proj_glossary = db.get_glossary(user_uid, str(first_proj_id)) or []
            combined_title, _zh, title_note = _translate_book_title_with_default_api(
                orig_base,
                user_uid=user_uid,
                api_config_id=api_config_id,
                base_url=llm_base_url,
                model=llm_model,
                output_language=output_language,
                glossary_rows=proj_glossary,
            )
            if combined_title:
                effective_title = combined_title

        if not cover_bytes and (had_txt_source or cover_palette):
            cover_bytes = generate_svg_cover(
                effective_title or first_label or '合集書籍',
                author=author,
                palette=cover_palette or 'pine',
            )
            cover_filename = 'cover.svg'

        merged_out = tmp_dir / 'merged.epub'
        if had_txt_source and not has_epub_source:
            build_epub_from_txt_volumes(
                raw_txt_sources,
                merged_out,
                title=effective_title or first_label or '文字合集',
                author=author or '',
                language=language or 'zh-TW',
                cover_bytes=cover_bytes or None,
                cover_filename=cover_filename,
                cover_palette=cover_palette or 'pine',
                chapter_regex=chapter_regex or None,
            )
            meta = {'title': effective_title or first_label or '文字合集', 'fonts_removed': 0}
        else:
            meta = merge_epubs(
                resolved_sources,
                merged_out,
                title=effective_title or None,
                author=author or None,
            language=language or None,
            cover_bytes=cover_bytes or None,
            cover_filename=cover_filename,
            strip_fonts=strip_fonts,
        )
        from language.traditional_converter import normalize_output_language, resolve_post_replace_config
        from quality.batch_replacement import normalize_file_default_traditional_rules

        merge_target_lang = output_language
        first_proj_id = next(
            (s.get('id') for s in items_spec if isinstance(s, dict) and s.get('type') == 'project' and s.get('id')),
            None,
        )
        if first_proj_id and not request.values.get('output_language') and not (request.is_json and (request.get_json(silent=True) or {}).get('output_language')):
            merge_target_lang = _resolve_task_target_lang(str(first_proj_id), user_uid=user_uid, fallback=merge_target_lang or 'zh-HK')
        merge_pr_cfg = resolve_post_replace_config(user_uid=user_uid)
        if merge_pr_cfg is not None or normalize_output_language(merge_target_lang or 'zh-HK') != 'simplified':
            normalize_file_default_traditional_rules(
                str(merged_out),
                target_lang=merge_target_lang or 'zh-HK',
                post_replace_config=merge_pr_cfg,
            )
        default_stem = f"{first_label}_合集" if first_label else "merged_book"
        dl_filename = build_merged_download_filename(
            raw_filename or effective_title or meta.get('title') or first_label,
            default_stem=default_stem,
            append_zh=False,
        )

        resp = send_file(
            str(merged_out),
            mimetype='application/epub+zip',
            as_attachment=True,
            download_name=dl_filename,
        )
        resp.headers['X-Epub-Title-Note'] = title_note
        resp.headers['X-Epub-Fonts-Removed'] = str(meta.get('fonts_removed', 0))
        resp.call_on_close(_cleanup)
        return resp
    except ValueError as exc:
        _cleanup()
        return jsonify({'status': 'error', 'error': str(exc)}), 400
    except Exception as exc:
        _cleanup()
        return jsonify({'status': 'error', 'error': f'EPUB 合併失敗: {exc}'}), 500


@projects_bp.route('/api/epub/cover-candidates', methods=['POST'])
def api_epub_cover_candidates():
    """Search candidate book covers by title/query plus always-available generated typographic SVG covers."""
    from epub.epub_builder import _build_default_image_query, _clean_cover_search_title, search_cover_candidates

    data = request.get_json(silent=True) or {}
    title = str(data.get('title') or '').strip()
    author = str(data.get('author') or '').strip()
    query = str(data.get('query') or '').strip()
    resolved_query = query or _build_default_image_query(_clean_cover_search_title(title), author=author)
    candidates = search_cover_candidates(title, author=author, query_override=query)
    return jsonify({'status': 'success', 'query': resolved_query, 'candidates': candidates})


_TXT_REGEX_CACHE_DIR = Path(tempfile.gettempdir()) / 'ktale_txt_regex_cache'
_TXT_REGEX_CACHE_TTL = 1800  # 30 minutes


def _purge_expired_txt_regex_cache():
    if not _TXT_REGEX_CACHE_DIR.exists():
        return
    now = time.time()
    for p in _TXT_REGEX_CACHE_DIR.glob('*.json'):
        try:
            if now - p.stat().st_mtime > _TXT_REGEX_CACHE_TTL:
                p.unlink()
        except OSError:
            pass


def _resolve_txt_volumes_for_regex_tools(user_uid: Optional[str]):
    """Resolve ordered (label, raw_txt) pairs from preview_token or uploaded/saved TXT items."""
    from epub.epub_builder import read_txt_content

    _purge_expired_txt_regex_cache()
    if request.is_json:
        body = request.get_json(silent=True) or {}
        preview_token = str(body.get('preview_token') or '').strip()
        items_spec = body.get('items') or []
        raw_project_ids = body.get('project_ids') or []
        uploaded_files = []
    else:
        body = request.form
        preview_token = str(request.form.get('preview_token') or '').strip()
        raw_items = request.form.get('items') or ''
        items_spec = []
        if raw_items:
            try:
                items_spec = json.loads(raw_items)
            except ValueError:
                items_spec = []
        raw_project_ids = []
        for val in request.form.getlist('project_ids'):
            s = str(val or '').strip()
            if s:
                raw_project_ids.extend([p.strip() for p in s.split(',') if p.strip()])
        uploaded_files = [
            f for f in (request.files.getlist('files') or request.files.getlist('file'))
            if f and getattr(f, 'filename', '')
        ]

    if preview_token and re.fullmatch(r'[A-Za-z0-9_-]{8,64}', preview_token):
        cache_path = _TXT_REGEX_CACHE_DIR / f'{preview_token}.json'
        if cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text(encoding='utf-8'))
                if (cached.get('user_uid') or None) == user_uid and isinstance(cached.get('volumes'), list):
                    vols = [(str(v.get('label') or ''), str(v.get('text') or '')) for v in cached['volumes']]
                    return vols, preview_token, body, None
            except Exception:
                pass

    if not items_spec:
        items_spec = (
            [{'type': 'file', 'file_index': idx} for idx in range(len(uploaded_files))]
            + [{'type': 'project', 'id': str(pid).strip()} for pid in raw_project_ids if str(pid).strip()]
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix='ktale_txt_scan_'))
    volumes = []
    saved_upload_texts = {}
    try:
        for idx_spec, spec in enumerate(items_spec):
            if not isinstance(spec, dict):
                continue
            kind = str(spec.get('type') or '').strip().lower()
            if kind == 'project':
                pid = str(spec.get('id') or '').strip()
                if not pid:
                    continue
                fpath, dl_name, err = _locate_downloadable_result(pid, user_uid)
                if err is not None and user_uid:
                    proj = db.get_project(pid, user_uid=user_uid)
                    if proj:
                        src_p = (proj.get('meta') or {}).get('file_path')
                        if src_p and Path(src_p).exists():
                            fpath = Path(src_p)
                            dl_name = proj.get('original_filename') or proj.get('filename') or fpath.name
                            err = None
                if err is not None or fpath is None:
                    continue
                if fpath.suffix.lower() != '.txt':
                    continue
                clean_lbl = re.sub(r'(\.zh)?\.txt$', '', dl_name or fpath.name, flags=re.IGNORECASE).strip() or fpath.stem
                clean_lbl = re.sub(r'^(?:\d{10,16}[_-]+)+', '', clean_lbl).strip() or f'第 {idx_spec + 1} 卷'
                volumes.append((clean_lbl, read_txt_content(fpath)))
            elif kind == 'file':
                try:
                    fidx = int(spec.get('file_index', -1))
                except (TypeError, ValueError):
                    continue
                if fidx < 0 or fidx >= len(uploaded_files):
                    continue
                up = uploaded_files[fidx]
                orig_name = Path(up.filename or f'book_{fidx}.txt').name
                if not orig_name.lower().endswith('.txt'):
                    continue
                if fidx not in saved_upload_texts:
                    tmp_p = tmp_dir / f'txt_{fidx:03d}.txt'
                    up.save(str(tmp_p))
                    clean_lbl = re.sub(r'^(?:\d{10,16}[_-]+)+', '', Path(orig_name).stem).strip() or f'第 {fidx + 1} 卷'
                    saved_upload_texts[fidx] = (clean_lbl, read_txt_content(tmp_p))
                volumes.append(saved_upload_texts[fidx])
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if not volumes:
        return [], '', body, (jsonify({'status': 'error', 'error': '請至少選擇 1 個 .txt 檔案進行章節識別'}), 400)

    new_token = uuid.uuid4().hex
    try:
        _TXT_REGEX_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file = _TXT_REGEX_CACHE_DIR / f'{new_token}.json'
        cache_file.write_text(
            json.dumps(
                {
                    'user_uid': user_uid,
                    'volumes': [{'label': lbl, 'text': txt} for lbl, txt in volumes],
                },
                ensure_ascii=False,
            ),
            encoding='utf-8',
        )
    except Exception:
        new_token = ''
    return volumes, new_token, body, None


@projects_bp.route('/api/epub/txt-regex-preview', methods=['POST'])
def api_txt_regex_preview():
    """Score all preset TXT chapter regexes and preview matches for custom regex."""
    from epub.epub_builder import evaluate_txt_regex_presets

    user_uid = g.current_user['uid'] if g.current_user else None
    volumes, preview_token, body, err_resp = _resolve_txt_volumes_for_regex_tools(user_uid)
    if err_resp is not None:
        return err_resp

    custom_regex = str(body.get('custom_regex') or body.get('chapter_regex') or '').strip()
    result = evaluate_txt_regex_presets(volumes, custom_regex=custom_regex or None)
    return jsonify({
        'status': 'success',
        'preview_token': preview_token,
        'volume_count': len(volumes),
        **result,
    })


@projects_bp.route('/api/epub/txt-regex-ai', methods=['POST'])
def api_txt_regex_ai():
    """Infer an optimal single-line chapter regex using compact candidate sampling (minimum tokens)."""
    from epub.epub_builder import evaluate_txt_regex_presets, generate_txt_chapter_regex_with_ai

    user_uid = g.current_user['uid'] if g.current_user else None
    volumes, preview_token, body, err_resp = _resolve_txt_volumes_for_regex_tools(user_uid)
    if err_resp is not None:
        return err_resp

    api_config_id = str(body.get('api_config_id') or '').strip()
    base_url = str(body.get('base_url') or '').strip()
    model = str(body.get('model') or '').strip()
    raw_max_tokens = body.get('max_tokens')
    try:
        max_tokens = max(256, min(32768, int(raw_max_tokens))) if str(raw_max_tokens or '').strip() else 10000
    except (TypeError, ValueError):
        max_tokens = 10000

    has_inline_key = bool((request.headers.get('X-User-API-Key') or '').strip())
    if user_uid and not api_config_id and not has_inline_key:
        try:
            user_settings = db.get_all_settings(user_uid) or {}
            api_config_id = str(user_settings.get('translate_api_config_id') or '').strip()
        except Exception:
            pass

    resolve_payload = {'api_config_id': api_config_id}
    if base_url:
        resolve_payload['base_url'] = base_url
    if model:
        resolve_payload['model'] = model

    try:
        api_key, resolved_url, resolved_model = _resolve_llm_config(resolve_payload, user_uid=user_uid, role='translate')
    except _ApiLookupError as exc:
        return jsonify({'status': 'error', 'error': exc.message}), exc.status_code
    if not api_key:
        return jsonify({'status': 'error', 'error': '尚未設定 AI API 金鑰，請先於設定中填寫或儲存金鑰'}), 400

    try:
        client = _build_openai_client(api_key, resolved_url, max_concurrency=1)
        ai_res = generate_txt_chapter_regex_with_ai(
            volumes,
            client=client,
            model=resolved_model,
            max_tokens=max_tokens,
        )
        eval_res = evaluate_txt_regex_presets(volumes, custom_regex=ai_res['regex'])
        return jsonify({
            'status': 'success',
            'preview_token': preview_token,
            'volume_count': len(volumes),
            'regex': ai_res['regex'],
            'reason': ai_res['reason'],
            'chapter1_line': ai_res.get('chapter1_line', ''),
            'usage': ai_res['usage'],
            'sample_count': ai_res['sample_count'],
            'max_tokens': ai_res.get('max_tokens', max_tokens),
            **eval_res,
        })
    except ValueError as exc:
        return jsonify({'status': 'error', 'error': str(exc)}), 400
    except Exception as exc:
        return jsonify({'status': 'error', 'error': f'AI 生成正則失敗: {exc}'}), 500


def _extract_clean_volume_label(filename: str, fallback_idx: int) -> str:
    """Extract a short display-only volume badge (e.g. '第1卷', '外傳') without raw author/title clutter."""
    s = str(filename or '').strip()
    m = re.search(r'(?:제\s*)?(\d+)\s*(?:권|卷|부|편|vol(?:ume)?\.?)', s, flags=re.IGNORECASE)
    if m:
        return f'第{int(m.group(1))}卷'
    if re.search(r'외전|번외|外傳|番外|side\s*story|extra', s, flags=re.IGNORECASE):
        return '外傳'
    return f'第{fallback_idx}卷'


@projects_bp.route('/api/epub/inspect-chapters', methods=['POST'])
def api_inspect_epub_chapters():
    """Inspect editable chapters/TOC from uploaded EPUB/TXT files or saved projects."""
    from epub.epub_builder import inspect_chapters_from_file
    from epub.toc_unifier import audit_toc_and_title

    user_uid = g.current_user['uid'] if g.current_user else None
    tmp_dir = Path(tempfile.mkdtemp(prefix='ktale_toc_inspect_'))
    try:
        if 'file' in request.files and request.files['file'] and request.files['file'].filename:
            up = request.files['file']
            orig_name = Path(up.filename).name
            ext = Path(orig_name).suffix.lower()
            if ext not in ('.epub', '.txt'):
                return jsonify({'status': 'error', 'error': '僅支援 .epub 與 .txt 檔案'}), 400
            tmp_file = tmp_dir / f'inspect{ext}'
            up.save(str(tmp_file))
            info = inspect_chapters_from_file(tmp_file, fallback_title=Path(orig_name).stem)
            info['toc_audit'] = audit_toc_and_title(info.get('title') or '', info.get('chapters') or [])
            return jsonify({'status': 'success', **info})

        data = request.get_json(silent=True) or {}
        raw_ids = data.get('project_ids') or ([data.get('project_id')] if data.get('project_id') else [])
        project_ids = [str(x).strip() for x in raw_ids if str(x or '').strip()]
        if not project_ids:
            return jsonify({'status': 'error', 'error': '請先選擇專案或上傳 EPUB/TXT 檔案'}), 400

        combined_chapters = []
        first_info = None
        first_proj_meta = {}
        for idx, pid in enumerate(project_ids):
            proj_obj = db.get_project(pid, user_uid=user_uid) if user_uid else None
            if idx == 0 and proj_obj:
                first_proj_meta = proj_obj.get('meta') or {}
            fpath, dl_name, err = _locate_downloadable_result(pid, user_uid)
            if err is not None:
                # Fallback to uploaded source file if untranslated yet
                if proj_obj:
                    src_p = (proj_obj.get('meta') or {}).get('file_path')
                    if src_p and Path(src_p).exists():
                        fpath = Path(src_p)
                        dl_name = proj_obj.get('original_filename') or proj_obj.get('filename') or fpath.name
                        err = None
            if err is not None:
                return err
            clean_stem = re.sub(r'(\.zh)?\.(epub|txt)$', '', dl_name or fpath.name, flags=re.IGNORECASE).strip() or f'第 {idx + 1} 卷'
            vol_label = _extract_clean_volume_label(dl_name or fpath.name, idx + 1) if len(project_ids) > 1 else ''
            info = inspect_chapters_from_file(fpath, fallback_title=clean_stem)
            if first_info is None:
                first_info = info
            for ch in info['chapters']:
                ch_copy = dict(ch)
                ch_copy['id'] = f"ch_{len(combined_chapters)}"
                ch_copy['source_project_id'] = pid
                if vol_label:
                    ch_copy['volume_label'] = vol_label
                combined_chapters.append(ch_copy)

        res_title = (first_proj_meta.get('series_title') if len(project_ids) > 1 else '') or first_proj_meta.get('book_title') or (first_info or {}).get('title') or '書籍合集'
        res_author = first_proj_meta.get('author') if first_proj_meta.get('author') is not None else ((first_info or {}).get('author') or '')
        has_saved_cov = bool(
            (first_info or {}).get('has_cover')
            or (first_proj_meta.get('cover_path') and os.path.exists(first_proj_meta.get('cover_path')))
            or first_proj_meta.get('cover_url')
        )
        return jsonify({
            'status': 'success',
            'title': res_title,
            'author': res_author or (first_info or {}).get('author') or '',
            'has_cover': has_saved_cov,
            'file_type': (first_info or {}).get('file_type') or 'epub',
            'chapters': combined_chapters,
            'toc_audit': audit_toc_and_title(res_title, combined_chapters),
        })
    except ValueError as exc:
        return jsonify({'status': 'error', 'error': str(exc)}), 400
    except Exception as exc:
        return jsonify({'status': 'error', 'error': f'解析章節目錄失敗: {exc}'}), 500
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@projects_bp.route('/api/epub/unify-toc-titles', methods=['POST'])
def api_unify_epub_toc_titles():
    """Detect and AI-unify untranslated or inconsistent book title and chapter TOC titles."""
    from epub.epub_builder import inspect_chapters_from_file
    from epub.toc_unifier import (
        rewrite_epub_toc_and_title_inplace,
        unify_toc_and_title_with_ai,
    )
    from routes.quality_bp import _authorize_and_locate_report, _rescan_task_report

    user_uid = g.current_user['uid'] if g.current_user else None
    data = request.get_json(silent=True) or {}

    book_title = str(data.get('title') or '').strip()
    chapters = data.get('chapters')
    project_id = str(data.get('project_id') or '').strip()
    task_id = str(data.get('task_id') or '').strip()
    apply_to_file = bool(data.get('apply_to_file', False))
    target_id = task_id or project_id

    target_ctx = None
    target_epub_path = ''
    if target_id:
        ctx, err_resp = _authorize_and_locate_report(target_id, user_uid=user_uid, flask_response=True)
        if err_resp is not None and apply_to_file:
            return err_resp
        if ctx:
            target_ctx = ctx
            target_epub_path = str(ctx.get('result_file') or '')

    if not isinstance(chapters, list) or not chapters:
        if not target_epub_path or not Path(target_epub_path).exists():
            return jsonify({'status': 'error', 'error': '缺少章節清單或目標 EPUB 檔案'}), 400
        inspected = inspect_chapters_from_file(target_epub_path, fallback_title=book_title or Path(target_epub_path).stem)
        if not book_title:
            book_title = inspected.get('title') or ''
        chapters = inspected.get('chapters') or []

    glossary_rows = []
    if user_uid and target_id:
        try:
            glossary_rows = db.get_glossary(user_uid, target_id) or []
        except Exception:
            glossary_rows = []

    output_lang = str(data.get('output_language') or '').strip()
    if not output_lang and target_ctx:
        proj = target_ctx.get('project') or {}
        output_lang = str(proj.get('output_language') or proj.get('target_lang') or 'zh-HK')
    output_lang = output_lang or 'zh-HK'

    client = None
    resolved_model = ''
    used_ai = False
    try:
        api_key, resolved_url, resolved_model = _resolve_llm_config(
            dict(data.get('api') or {}),
            user_uid=user_uid,
            role='translate',
        )
        if api_key and resolved_model:
            client = _build_openai_client(api_key, resolved_url, max_concurrency=1)
            used_ai = True
    except _ApiLookupError:
        client = None

    result = unify_toc_and_title_with_ai(
        book_title,
        chapters,
        client=client,
        model=resolved_model,
        glossary=glossary_rows,
        output_language=output_lang,
    )

    rewritten = 0
    if apply_to_file and target_epub_path and Path(target_epub_path).exists() and zipfile.is_zipfile(target_epub_path):
        by_href = {
            str(ch.get('source_href') or ''): str(ch.get('title') or '')
            for ch in result.get('chapters', [])
            if ch.get('source_href') and ch.get('title')
        }
        ordered = [str(ch.get('title') or '') for ch in result.get('chapters', [])]
        rewritten = rewrite_epub_toc_and_title_inplace(
            target_epub_path,
            new_book_title=result.get('book_title') or '',
            chapter_title_by_href=by_href,
            chapter_titles_ordered=ordered,
        )
        if target_ctx and target_id:
            _rescan_task_report(target_ctx, target_id)

    return jsonify({
        'status': 'success',
        'used_ai': used_ai,
        'rewritten_entries': rewritten,
        **result,
    })


def _persist_project_book_meta(
    target_project_ids: list,
    user_uid: str,
    *,
    title: Optional[str] = None,
    author: Optional[str] = None,
    cover_bytes: Optional[bytes] = None,
    cover_filename: Optional[str] = None,
    cover_url: str = '',
    cover_palette: str = '',
    has_explicit_cover: bool = False,
) -> Dict[str, Any]:
    """Persist edited book title, author, and cover metadata onto saved project records."""
    from app_state import OUTPUT_FOLDER

    meta_patch: Dict[str, Any] = {}
    clean_title = str(title or '').strip()
    if clean_title:
        meta_patch['book_title'] = clean_title
        if len(target_project_ids) > 1:
            meta_patch['series_title'] = clean_title
    if author is not None:
        meta_patch['author'] = str(author or '').strip()

    saved_cov_path = ''
    if cover_bytes and has_explicit_cover:
        os.makedirs(OUTPUT_FOLDER, exist_ok=True)
        cext = Path(cover_filename or 'cover.jpg').suffix.lower()
        if cext not in ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg'):
            cext = '.jpg'
        cov_key = target_project_ids[0] if target_project_ids else uuid.uuid4().hex[:10]
        cov_dest = Path(OUTPUT_FOLDER) / f"{cov_key}_cover{cext}"
        cov_dest.write_bytes(cover_bytes)
        saved_cov_path = str(cov_dest)
        meta_patch['cover_path'] = saved_cov_path
        meta_patch['cover_url'] = cover_url or ''
    elif cover_url:
        meta_patch['cover_url'] = cover_url
    elif cover_palette and has_explicit_cover:
        meta_patch['cover_palette'] = cover_palette
        meta_patch['cover_path'] = ''
        meta_patch['cover_url'] = ''

    if meta_patch:
        for pid in target_project_ids:
            if db.check_project_ownership(pid, user_uid) == 'ok':
                db.update_project(pid, user_uid=user_uid, meta=dict(meta_patch))
    return meta_patch


def _resolve_cover_payload(
    cover_file,
    cover_url: str,
    primary_project_id: str,
    user_uid: Optional[str],
):
    """Resolve explicit cover upload/URL or fall back to saved project cover metadata."""
    from epub.epub_builder import fetch_cover_from_url

    cover_bytes = None
    cover_filename = None
    explicit = False
    if cover_file and getattr(cover_file, 'filename', ''):
        cname = Path(cover_file.filename).name
        cext = Path(cname).suffix.lower()
        if cext not in ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg'):
            raise ValueError('封面圖片僅支援 JPG、PNG、WEBP、GIF 或 SVG')
        cover_bytes = cover_file.read()
        cover_filename = cname
        explicit = True
    elif cover_url:
        cover_bytes, cover_filename = fetch_cover_from_url(cover_url)
        explicit = True
    elif primary_project_id and user_uid:
        proj_obj = db.get_project(primary_project_id, user_uid=user_uid) or {}
        pmeta = proj_obj.get('meta') or {}
        if pmeta.get('cover_path') and os.path.exists(pmeta['cover_path']):
            cover_bytes = Path(pmeta['cover_path']).read_bytes()
            cover_filename = Path(pmeta['cover_path']).name
        elif pmeta.get('cover_url'):
            try:
                cover_bytes, cover_filename = fetch_cover_from_url(pmeta['cover_url'])
            except Exception:
                pass
    return cover_bytes, cover_filename, explicit


def _schedule_toc_quality_rescan(target_pids: list, user_uid: Optional[str]) -> None:
    """Rescan project quality reports in the background after EPUB TOC/meta edits (synchronous under TESTING)."""
    if not target_pids or not user_uid:
        return
    try:
        from flask import current_app
        from routes.quality_bp import _authorize_and_locate_report, _rescan_task_report
    except Exception:
        return

    def _run():
        for pid in target_pids:
            try:
                ctx, _ = _authorize_and_locate_report(pid, user_uid=user_uid, flask_response=False)
                if ctx:
                    _rescan_task_report(ctx, pid)
            except Exception:
                pass

    if current_app.config.get('TESTING'):
        _run()
    else:
        import threading
        threading.Thread(target=_run, daemon=True).start()


@projects_bp.route('/api/epub/save-project-meta', methods=['POST'])
def api_save_epub_project_meta():
    """Save edited book title, author, cover, and optional chapter TOC titles in-place (instant, zero full-book rebuild)."""
    from epub.toc_unifier import rewrite_epub_toc_and_title_inplace

    if not g.current_user:
        return jsonify({'status': 'error', 'error': '請先登入以儲存變更回原專案'}), 401
    user_uid = g.current_user['uid']
    try:
        chapters_titles = []
        if request.is_json:
            body = request.get_json(silent=True) or {}
            title = str(body.get('title') or '').strip()
            author = body.get('author')
            project_id = str(body.get('project_id') or '').strip()
            raw_project_ids = body.get('project_ids') or []
            cover_url = str(body.get('cover_url') or '').strip()
            cover_palette = str(body.get('cover_palette') or '').strip()
            chapters_titles = body.get('chapters_titles') or []
            cover_file = None
        else:
            title = str(request.form.get('title') or '').strip()
            author = request.form.get('author')
            project_id = str(request.form.get('project_id') or '').strip()
            raw_pids_str = request.form.get('project_ids') or ''
            raw_project_ids = []
            if raw_pids_str:
                try:
                    parsed_pids = json.loads(raw_pids_str)
                    if isinstance(parsed_pids, list):
                        raw_project_ids = parsed_pids
                except ValueError:
                    raw_project_ids = [s.strip() for s in raw_pids_str.split(',') if s.strip()]
            raw_ct = request.form.get('chapters_titles') or ''
            if raw_ct:
                try:
                    parsed_ct = json.loads(raw_ct)
                    if isinstance(parsed_ct, list):
                        chapters_titles = parsed_ct
                except ValueError:
                    chapters_titles = []
            cover_url = str(request.form.get('cover_url') or '').strip()
            cover_palette = str(request.form.get('cover_palette') or '').strip()
            cover_file = request.files.get('cover')

        target_project_ids = [str(x).strip() for x in raw_project_ids if str(x or '').strip()]
        if project_id and project_id not in target_project_ids:
            target_project_ids.insert(0, project_id)
        if not target_project_ids:
            return jsonify({'status': 'error', 'error': '請先選擇要儲存的專案或合集'}), 400

        for pid in target_project_ids:
            ownership = db.check_project_ownership(pid, user_uid)
            if ownership == 'not_found':
                return jsonify({'status': 'error', 'error': '專案不存在'}), 404
            if ownership == 'forbidden':
                return jsonify({'status': 'error', 'error': '無權修改該專案'}), 403

        primary_pid = target_project_ids[0]
        cover_bytes, cover_filename, explicit_cover = _resolve_cover_payload(
            cover_file, cover_url, primary_pid, user_uid
        )
        _persist_project_book_meta(
            target_project_ids,
            user_uid,
            title=title,
            author=author,
            cover_bytes=cover_bytes,
            cover_filename=cover_filename,
            cover_url=cover_url,
            cover_palette=cover_palette,
            has_explicit_cover=explicit_cover or bool(cover_palette),
        )

        # Group optional chapter title edits by target project_id
        by_pid_titles: Dict[str, List[Dict[str, Any]]] = {pid: [] for pid in target_project_ids}
        fallback_pid = target_project_ids[-1]
        if isinstance(chapters_titles, list):
            for entry in chapters_titles:
                if not isinstance(entry, dict):
                    continue
                spid = str(entry.get('source_project_id') or '').strip()
                dest_pid = spid if spid in by_pid_titles else fallback_pid
                by_pid_titles[dest_pid].append(entry)

        updated_epubs = 0
        rescan_pids = []
        for pid in target_project_ids:
            proj = db.get_project(pid, user_uid=user_uid) or {}
            pmeta = proj.get('meta') or {}
            res_path = pmeta.get('result_file') or ''
            if res_path and str(res_path).lower().endswith('.epub') and os.path.exists(res_path) and zipfile.is_zipfile(res_path):
                vol_entries = by_pid_titles.get(pid) or []
                href_map = {
                    str(ch.get('source_href') or '').lstrip('./'): str(ch.get('title') or '').strip()
                    for ch in vol_entries
                    if ch.get('source_href') and str(ch.get('title') or '').strip()
                }
                ordered_titles = [
                    str(ch.get('title') or '').strip()
                    for ch in vol_entries
                    if str(ch.get('title') or '').strip()
                ]
                rewrite_epub_toc_and_title_inplace(
                    res_path,
                    new_book_title=title or None,
                    new_author=(str(author).strip() if author is not None else None),
                    cover_bytes=(cover_bytes if explicit_cover else None),
                    cover_filename=(cover_filename if explicit_cover else None),
                    chapter_title_by_href=href_map or None,
                    chapter_titles_ordered=ordered_titles or None,
                )
                updated_epubs += 1
                rescan_pids.append(pid)

        if rescan_pids:
            _schedule_toc_quality_rescan(rescan_pids, user_uid)

        return jsonify({
            'status': 'success',
            'saved': True,
            'saved_count': len(target_project_ids),
            'updated_epubs': updated_epubs,
            'project_ids': target_project_ids,
            'title': title,
            'author': str(author or '').strip() if author is not None else '',
            'has_cover': bool(cover_bytes or cover_url),
        })
    except ValueError as exc:
        return jsonify({'status': 'error', 'error': str(exc)}), 400
    except Exception as exc:
        return jsonify({'status': 'error', 'error': f'儲存專案設定失敗: {exc}'}), 500


@projects_bp.route('/api/epub/rebuild-chapters', methods=['POST'])
def api_rebuild_epub_chapters():
    """Rebuild an EPUB with edited chapters/TOC (nav.xhtml + toc.ncx) and optional custom/URL/SVG cover."""
    from epub.epub_builder import fetch_cover_from_url, rebuild_epub_chapters
    from epub.epub_merger import build_merged_download_filename
    from language.traditional_converter import normalize_output_language, resolve_post_replace_config
    from quality.batch_replacement import normalize_file_default_traditional_rules

    user_uid = g.current_user['uid'] if g.current_user else None
    tmp_dir = Path(tempfile.mkdtemp(prefix='ktale_toc_build_'))

    def _cleanup():
        shutil.rmtree(tmp_dir, ignore_errors=True)

    try:
        if request.is_json:
            body = request.get_json(silent=True) or {}
            chapters = body.get('chapters') or []
            title = str(body.get('title') or '').strip()
            author = str(body.get('author') or '').strip()
            language = str(body.get('language') or 'zh-TW').strip()
            project_id = str(body.get('project_id') or '').strip()
            raw_project_ids = body.get('project_ids') or []
            cover_url = str(body.get('cover_url') or '').strip()
            cover_palette = str(body.get('cover_palette') or 'pine').strip()
            save_only = bool(body.get('save_only', False))
            save_to_project = bool(body.get('save_to_project', False)) or save_only
            src_file = None
            cover_file = None
        else:
            chapters_file = request.files.get('chapters_file')
            if chapters_file and getattr(chapters_file, 'filename', ''):
                raw_ch = chapters_file.read().decode('utf-8', errors='replace')
            else:
                raw_ch = request.form.get('chapters') or '[]'
            try:
                chapters = json.loads(raw_ch)
            except ValueError:
                _cleanup()
                return jsonify({'status': 'error', 'error': 'chapters 格式無效'}), 400
            title = str(request.form.get('title') or '').strip()
            author = str(request.form.get('author') or '').strip()
            language = str(request.form.get('language') or 'zh-TW').strip()
            project_id = str(request.form.get('project_id') or '').strip()
            raw_pids_str = request.form.get('project_ids') or ''
            raw_project_ids = []
            if raw_pids_str:
                try:
                    parsed_pids = json.loads(raw_pids_str)
                    if isinstance(parsed_pids, list):
                        raw_project_ids = parsed_pids
                except ValueError:
                    raw_project_ids = [s.strip() for s in raw_pids_str.split(',') if s.strip()]
            cover_url = str(request.form.get('cover_url') or '').strip()
            cover_palette = str(request.form.get('cover_palette') or 'pine').strip()
            save_only = _parse_bool_flag(request.form.get('save_only'), default=False)
            save_to_project = _parse_bool_flag(request.form.get('save_to_project'), default=False) or save_only
            src_file = request.files.get('file')
            cover_file = request.files.get('cover')

        if not isinstance(chapters, list) or not chapters:
            _cleanup()
            return jsonify({'status': 'error', 'error': '請至少保留 1 個章節'}), 400

        target_project_ids = [str(x).strip() for x in raw_project_ids if str(x or '').strip()]
        if project_id and project_id not in target_project_ids:
            target_project_ids.insert(0, project_id)
        primary_project_id = project_id or (target_project_ids[0] if target_project_ids else '')

        source_epub_path = None
        if src_file and getattr(src_file, 'filename', ''):
            ext = Path(src_file.filename).suffix.lower()
            if ext == '.epub':
                tmp_src = tmp_dir / 'src.epub'
                src_file.save(str(tmp_src))
                source_epub_path = tmp_src
        elif target_project_ids:
            for cand_pid in target_project_ids:
                fpath, _dl, err = _locate_downloadable_result(cand_pid, user_uid)
                if err is None and fpath.suffix.lower() == '.epub':
                    source_epub_path = fpath
                    break

        cover_bytes, cover_filename, explicit_cover = _resolve_cover_payload(
            cover_file, cover_url, primary_project_id, user_uid
        )

        pr_cfg = resolve_post_replace_config(user_uid=user_uid)
        t_lang = _resolve_task_target_lang(primary_project_id, user_uid=user_uid) if primary_project_id else 'zh-HK'

        out_epub = tmp_dir / 'rebuilt.epub'
        meta = {'title': title or 'edited_book'}
        if not save_only or len(target_project_ids) <= 1:
            meta = rebuild_epub_chapters(
                chapters,
                out_epub,
                source_epub_path=source_epub_path,
                title=title or None,
                author=author or None,
                language=language or 'zh-TW',
                cover_bytes=cover_bytes,
                cover_filename=cover_filename,
                cover_palette=cover_palette or 'pine',
            )
            if pr_cfg is not None or normalize_output_language(t_lang) != 'simplified':
                normalize_file_default_traditional_rules(str(out_epub), target_lang=t_lang, post_replace_config=pr_cfg)

        if save_only and (not target_project_ids or not user_uid):
            _cleanup()
            return jsonify({'status': 'error', 'error': '僅已登入且已保存的專案或合集可直接儲存回原專案'}), 400

        saved_count = 0
        if save_to_project and target_project_ids and user_uid:
            from app_state import OUTPUT_FOLDER
            try:
                from routes.quality_bp import _authorize_and_locate_report, _rescan_task_report
            except Exception:
                _authorize_and_locate_report = None
                _rescan_task_report = None

            _persist_project_book_meta(
                target_project_ids,
                user_uid,
                title=title,
                author=author,
                cover_bytes=cover_bytes,
                cover_filename=cover_filename,
                cover_url=cover_url,
                cover_palette=cover_palette,
                has_explicit_cover=explicit_cover,
            )

            if len(target_project_ids) == 1:
                pid_only = target_project_ids[0]
                if db.check_project_ownership(pid_only, user_uid) == 'ok':
                    proj = db.get_project(pid_only, user_uid=user_uid) or {}
                    pmeta = proj.get('meta') or {}
                    existing_res = pmeta.get('result_file') or ''
                    if existing_res and str(existing_res).lower().endswith('.epub') and os.path.exists(existing_res):
                        shutil.copy2(str(out_epub), existing_res)
                    else:
                        os.makedirs(OUTPUT_FOLDER, exist_ok=True)
                        dest_res = Path(OUTPUT_FOLDER) / f"{pid_only}_edited.epub"
                        shutil.copy2(str(out_epub), str(dest_res))
                        db.update_project(pid_only, user_uid=user_uid, meta={'result_file': str(dest_res)})
                    saved_count = 1
                    _schedule_toc_quality_rescan([pid_only], user_uid)
            else:
                chapters_by_pid = {pid: [] for pid in target_project_ids}
                fallback_pid = target_project_ids[-1]
                for ch in chapters:
                    src_pid = str(ch.get('source_project_id') or '').strip() if isinstance(ch, dict) else ''
                    if src_pid in chapters_by_pid:
                        chapters_by_pid[src_pid].append(ch)
                    else:
                        chapters_by_pid[fallback_pid].append(ch)

                rebuilt_pids = []
                for vol_idx, vol_pid in enumerate(target_project_ids, start=1):
                    vol_chs = chapters_by_pid.get(vol_pid) or []
                    if not vol_chs or db.check_project_ownership(vol_pid, user_uid) != 'ok':
                        continue
                    vol_proj = db.get_project(vol_pid, user_uid=user_uid) or {}
                    vol_meta = vol_proj.get('meta') or {}
                    vol_res = vol_meta.get('result_file') or ''
                    vol_src_epub = Path(vol_res) if (vol_res and str(vol_res).lower().endswith('.epub') and os.path.exists(vol_res)) else None
                    if vol_src_epub is None:
                        fpath, _dl, err = _locate_downloadable_result(vol_pid, user_uid)
                        if err is None and fpath.suffix.lower() == '.epub':
                            vol_src_epub = fpath
                    vol_out = tmp_dir / f'rebuilt_{vol_idx:03d}.epub'
                    rebuild_epub_chapters(
                        vol_chs,
                        vol_out,
                        source_epub_path=vol_src_epub,
                        title=title or None,
                        author=author or None,
                        language=language or 'zh-TW',
                        cover_bytes=cover_bytes,
                        cover_filename=cover_filename,
                        cover_palette=cover_palette or 'pine',
                    )
                    vol_lang = _resolve_task_target_lang(vol_pid, user_uid=user_uid)
                    if pr_cfg is not None or normalize_output_language(vol_lang) != 'simplified':
                        normalize_file_default_traditional_rules(str(vol_out), target_lang=vol_lang, post_replace_config=pr_cfg)
                    if vol_res and str(vol_res).lower().endswith('.epub') and os.path.exists(vol_res):
                        shutil.copy2(str(vol_out), vol_res)
                    else:
                        os.makedirs(OUTPUT_FOLDER, exist_ok=True)
                        dest_res = Path(OUTPUT_FOLDER) / f"{vol_pid}_edited.epub"
                        shutil.copy2(str(vol_out), str(dest_res))
                        db.update_project(vol_pid, user_uid=user_uid, meta={'result_file': str(dest_res)})
                    saved_count += 1
                    rebuilt_pids.append(vol_pid)
                if rebuilt_pids:
                    _schedule_toc_quality_rescan(rebuilt_pids, user_uid)

        if save_only:
            saved_title = title or meta.get('title') or 'edited_book'
            _cleanup()
            return jsonify({
                'status': 'success',
                'saved': True,
                'saved_count': saved_count,
                'project_id': primary_project_id,
                'project_ids': target_project_ids,
                'title': saved_title,
            })

        dl_name = build_merged_download_filename(title or meta.get('title') or 'edited_book', default_stem='edited_book')
        resp = send_file(
            str(out_epub),
            mimetype='application/epub+zip',
            as_attachment=True,
            download_name=dl_name,
        )
        resp.call_on_close(_cleanup)
        return resp
    except ValueError as exc:
        _cleanup()
        return jsonify({'status': 'error', 'error': str(exc)}), 400
    except Exception as exc:
        _cleanup()
        return jsonify({'status': 'error', 'error': f'重建 EPUB 失敗: {exc}'}), 500
