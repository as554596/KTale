# -*- coding: utf-8 -*-
"""Quality report loading/upgrading, single/batch paragraph retry, and translation writeback routes."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
import uuid
import zipfile

from flask import Blueprint, after_this_request, g, jsonify, request, send_file

import db
from app_state import (
    _build_openai_client,
    _maybe_generate_epub_report,
    _resolve_existing_report_path,
    _resolve_llm_config,
    _resolve_prompt,
    _resolve_server_upload_path,
    batch_rate_limit,
    rate_limit,
    tasks,
)
from language.traditional_converter import normalize_output_language

quality_bp = Blueprint('quality_bp', __name__)


def _atomic_write_json(target_path, payload: dict):
    """Write JSON report atomically so concurrent readers never see truncated files."""
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(suffix='.json.tmp', dir=str(target.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as wf:
            json.dump(payload, wf, ensure_ascii=False, indent=2)
        os.replace(tmp_path, str(target))
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


_UNSET = object()


def _err_tuple(payload: dict, status: int, flask_response: bool):
    return (jsonify(payload), status) if flask_response else (payload, status)


def _authorize_and_locate_report(task_id: str, user_uid=_UNSET, flask_response: bool = True):
    """Validate ownership/auth for task_id and resolve task, project, file paths, and report path."""
    if user_uid is _UNSET:
        user_uid = g.current_user['uid'] if g.current_user else None
    task = tasks.get(task_id)
    if task and task.get('user_uid') is not None:
        if not user_uid:
            return None, _err_tuple({'status': 'error', 'error': 'Unauthorized'}, 401, flask_response)
        if task['user_uid'] != user_uid:
            return None, _err_tuple({'status': 'error', 'error': '無權訪問該任務'}, 403, flask_response)

    project = None
    if user_uid:
        ownership = db.check_project_ownership(task_id, user_uid)
        if ownership == 'forbidden':
            return None, _err_tuple({'status': 'error', 'error': '無權訪問該專案'}, 403, flask_response)
        project = db.get_project(task_id, user_uid=user_uid)
    elif not task and db.check_project_ownership(task_id, '') != 'not_found':
        return None, _err_tuple({'status': 'error', 'error': 'Unauthorized'}, 401, flask_response)

    if not task and not project:
        return None, _err_tuple({'status': 'error', 'error': '任務不存在'}, 404, flask_response)

    status = task['status'] if task else project['status']
    proj_meta = (project.get('meta') or {}) if project else {}
    file_path = _resolve_server_upload_path((task.get('file_path') if task else None) or proj_meta.get('file_path') or '')
    result_file = _resolve_server_upload_path((task.get('result_file') if task else None) or proj_meta.get('result_file') or '')
    file_type = ((task.get('file_type') if task else None) or (project.get('file_type') if project else '') or '').lower()
    if not file_type and (result_file or file_path).lower().endswith('.epub'):
        file_type = 'epub'
    elif not file_type:
        file_type = 'txt'

    report_path = _resolve_existing_report_path(result_file, file_path)
    return {
        'user_uid': user_uid,
        'task': task,
        'project': project,
        'status': status,
        'file_path': file_path,
        'result_file': result_file,
        'file_type': file_type,
        'report_path': report_path,
    }, None


def _format_quality_report_response(report: dict):
    """Apply optional mode=problems or mode=all&offset=&limit= slicing without breaking default full responses."""
    from quality.epub_quality_report import compute_report_summary_and_chapters

    file_type = report.get('file_type', 'txt')
    all_items = [p for p in (report.get('all_paragraphs') or report.get('items') or []) if isinstance(p, dict)]
    summary, _, chapters = compute_report_summary_and_chapters(all_items)
    report['summary'] = summary
    report['chapters'] = chapters

    mode = (request.args.get('mode') or '').strip().lower()
    problems_only = (request.args.get('problems_only') or '').strip().lower() in ('1', 'true', 'yes')
    has_limit = 'limit' in request.args

    if not mode and not problems_only and not has_limit:
        return jsonify({'status': 'success', 'file_type': file_type, 'chapters': chapters, 'report': report})

    total_items = len(all_items)

    def _norm_conf(p):
        raw = p.get('confidence', 1.0)
        try:
            val = float(raw if raw not in (None, '') else 1.0)
        except (TypeError, ValueError):
            val = 1.0
        return val / 100.0 if val > 1.0 else val

    def _is_suspected_only(p):
        itypes = p.get('issue_types') or []
        return 'false_positive_suspect' in itypes and all(t == 'false_positive_suspect' for t in itypes)

    if mode == 'problems' or problems_only:
        problem_items = [
            p for p in all_items
            if not p.get('dismissed', False) and not _is_suspected_only(p) and ((p.get('issues') or []) or _norm_conf(p) < 0.80)
        ]
        suspected_items = [
            p for p in all_items
            if not p.get('dismissed', False) and _is_suspected_only(p)
        ]
        problem_items.sort(key=_norm_conf)
        sliced_report = {
            'report_version': report.get('report_version', 4),
            'file_type': file_type,
            'output_file': report.get('output_file', ''),
            'stats': report.get('stats', {}),
            'chapters': chapters,
            'summary': summary,
            'low_quality_paragraphs': problem_items,
            'suspected_false_positives': suspected_items,
            'all_paragraphs': problem_items,
            'ai_suggestions': report.get('ai_suggestions', {}),
            'total_items': total_items,
            'has_all_items': False,
        }
        return jsonify({
            'status': 'success',
            'file_type': file_type,
            'report_version': sliced_report['report_version'],
            'chapters': chapters,
            'total_items': total_items,
            'has_all_items': False,
            'report': sliced_report,
        })

    # mode == 'all' or explicit limit pagination
    try:
        offset = max(0, int(request.args.get('offset', '0')))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = max(1, min(int(request.args.get('limit', '50')), 200))
    except (TypeError, ValueError):
        limit = 50

    page_items = all_items[offset: offset + limit]
    has_more = (offset + limit) < total_items
    paged_report = {
        'report_version': report.get('report_version', 4),
        'file_type': file_type,
        'output_file': report.get('output_file', ''),
        'stats': report.get('stats', {}),
        'chapters': chapters,
        'summary': summary,
        'all_paragraphs': page_items,
        'ai_suggestions': report.get('ai_suggestions', {}),
        'offset': offset,
        'limit': limit,
        'total_items': total_items,
        'has_more': has_more,
    }
    return jsonify({
        'status': 'success',
        'file_type': file_type,
        'report_version': paged_report['report_version'],
        'chapters': chapters,
        'offset': offset,
        'limit': limit,
        'total_items': total_items,
        'has_more': has_more,
        'report': paged_report,
    })


@quality_bp.route('/api/quality-report/<task_id>', methods=['GET'])
def get_quality_report(task_id):
    """Get the translation quality report"""
    ctx, err_resp = _authorize_and_locate_report(task_id)
    if err_resp:
        return err_resp

    user_uid = ctx['user_uid']
    task = ctx['task']
    project = ctx['project']
    status = ctx['status']
    file_path = ctx['file_path']
    result_file = ctx['result_file']
    file_type = ctx['file_type']
    report_path = ctx['report_path']

    if status not in ('completed', 'stopped'):
        return jsonify({'status': 'error', 'error': '任務尚未完成'}), 400

    if not file_path and not result_file:
        return jsonify({'status': 'error', 'error': '找不到源文件'}), 404

    if report_path:
        report = None
        try:
            with open(report_path, 'r', encoding='utf-8-sig') as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                report = loaded
        except Exception as load_err:
            print(f"[QualityReport] Failed reading {report_path}: {load_err}")
            report = None

    if report_path and isinstance(report, dict):
        resolved_type = report.get('file_type') or file_type
        report['file_type'] = resolved_type

        try:
            ver = int(report.get('report_version') or 1)
        except (TypeError, ValueError):
            ver = 1
        if ver < 3:
            old_dismissed = {
                p.get('index'): bool(p.get('dismissed', False))
                for p in (report.get('all_paragraphs') or report.get('items') or [])
                if isinstance(p, dict) and p.get('index') is not None
            }
            proj_glossary = []
            if user_uid and project:
                proj_glossary = db.to_translator_glossary(db.get_glossary(user_uid, task_id))
            elif task:
                proj_glossary = (task.get('params') or {}).get('glossary') or []
            src_lang = (project or {}).get('source_lang', 'ko')
            tgt_lang = (project or {}).get('target_lang', 'zh')
            candidate_out = result_file or (f"{Path(file_path).with_suffix('')}_translated.epub" if file_path else '')
            upgraded = None
            if (
                resolved_type == 'epub'
                and file_path
                and candidate_out
                and os.path.exists(file_path)
                and os.path.exists(candidate_out)
                and zipfile.is_zipfile(file_path)
                and zipfile.is_zipfile(candidate_out)
            ):
                upgraded = _maybe_generate_epub_report(
                    source_path=file_path,
                    output_path=candidate_out,
                    glossary=proj_glossary,
                    stats=report.get('stats'),
                    source_lang=src_lang,
                    target_lang=tgt_lang,
                )
            if upgraded is None:
                from quality.epub_quality_report import build_quality_report_v2
                items = report.get('all_paragraphs') or report.get('items') or []
                upgraded = build_quality_report_v2(
                    items,
                    file_type=resolved_type,
                    output_file=result_file or '',
                    stats=report.get('stats'),
                    glossary=proj_glossary,
                    source_lang=src_lang,
                    target_lang=tgt_lang,
                    rescore=True,
                )
            if any(old_dismissed.values()):
                for p in upgraded.get('all_paragraphs', []):
                    if old_dismissed.get(p.get('index')):
                        p['dismissed'] = True
                from quality.epub_quality_report import compute_report_summary_and_chapters
                s, probs, chs = compute_report_summary_and_chapters(upgraded.get('all_paragraphs', []))
                upgraded['summary'] = s
                upgraded['low_quality_paragraphs'] = probs
                upgraded['chapters'] = chs
            try:
                _atomic_write_json(report_path, upgraded)
            except OSError as write_err:
                print(f"[QualityReport] Non-fatal cache writeback skipped ({report_path}): {write_err}")
            report = upgraded
        elif ver == 3 or (ver >= 4 and not report.get('english_leak_checked')):
            from quality.epub_quality_report import (
                apply_unexpected_english_check,
                compute_report_summary_and_chapters,
            )
            all_items = report.get('all_paragraphs') or report.get('items') or []
            if not report.get('english_leak_checked'):
                proj_glossary = []
                if user_uid and project:
                    proj_glossary = db.to_translator_glossary(db.get_glossary(user_uid, task_id))
                elif task:
                    proj_glossary = (task.get('params') or {}).get('glossary') or []
                src_lang = (project or {}).get('source_lang', 'ko')
                tgt_lang = (project or {}).get('target_lang', 'zh')
                apply_unexpected_english_check(
                    all_items, glossary=proj_glossary, source_lang=src_lang, target_lang=tgt_lang
                )
            s, probs, chs = compute_report_summary_and_chapters(all_items)
            report['report_version'] = 4
            report['english_leak_checked'] = True
            report['summary'] = s
            report['low_quality_paragraphs'] = probs
            report['chapters'] = chs
            try:
                _atomic_write_json(report_path, report)
            except OSError as write_err:
                print(f"[QualityReport] Non-fatal cache writeback skipped ({report_path}): {write_err}")

        return _format_quality_report_response(report)

    if file_type == 'epub':
        candidate_out = result_file or (f"{Path(file_path).with_suffix('')}_translated.epub" if file_path else '')
        if (
            file_path
            and candidate_out
            and os.path.exists(file_path)
            and os.path.exists(candidate_out)
            and zipfile.is_zipfile(file_path)
            and zipfile.is_zipfile(candidate_out)
        ):
            proj_glossary = []
            if user_uid and project:
                proj_glossary = db.to_translator_glossary(db.get_glossary(user_uid, task_id))
            elif task:
                proj_glossary = (task.get('params') or {}).get('glossary') or []
            proj_stats = (task.get('stats') if task else None) or ((project.get('meta') or {}).get('stats') if project else {})
            report = _maybe_generate_epub_report(
                source_path=file_path,
                output_path=candidate_out,
                glossary=proj_glossary,
                stats=proj_stats,
                source_lang=(project or {}).get('source_lang', 'ko'),
                target_lang=(project or {}).get('target_lang', 'zh'),
            )
            if report is not None:
                report['file_type'] = 'epub'
                return _format_quality_report_response(report)

    if status == 'stopped':
        return jsonify({'status': 'error', 'error': '任務尚未完成'}), 400

    if user_uid:
        chunks = db.get_chunks(task_id, user_uid=user_uid)
        if chunks:
            from quality.epub_quality_report import build_quality_report_v2
            proj_glossary = db.to_translator_glossary(db.get_glossary(user_uid, task_id)) if project else []
            raw_items = [
                {
                    'index': c['chunk_idx'],
                    'source_text': c['source_text'],
                    'translated_text': c['translated_text'],
                }
                for c in chunks
            ]
            report = build_quality_report_v2(
                raw_items,
                file_type=file_type,
                output_file=result_file or '',
                stats=((project.get('meta') or {}).get('stats', {}) if project else {}),
                glossary=proj_glossary,
                source_lang=(project or {}).get('source_lang', 'ko'),
                target_lang=(project or {}).get('target_lang', 'zh'),
                rescore=True,
            )
            return _format_quality_report_response(report)

    if file_type == 'epub':
        return jsonify({'status': 'error', 'error': 'EPUB 翻譯暫無逐段質量報告，請直接下載譯本 EPUB（TXT 智慧翻譯支援逐段校對）'}), 404

    return jsonify({'status': 'error', 'error': '質量報告不存在'}), 404


def _rescan_task_report(ctx, task_id):
    """Rebuild or rescore a task's quality report using latest rules while keeping dismissed/edited flags."""
    user_uid = ctx['user_uid']
    task = ctx['task']
    project = ctx['project']
    file_path = ctx['file_path']
    result_file = ctx['result_file']
    file_type = ctx['file_type']
    report_path = ctx['report_path']

    prev_report = {}
    if report_path and os.path.exists(report_path):
        try:
            with open(report_path, 'r', encoding='utf-8') as f:
                prev_report = json.load(f) or {}
        except Exception:
            prev_report = {}

    old_dismissed = {
        p.get('index'): bool(p.get('dismissed', False))
        for p in (prev_report.get('all_paragraphs') or prev_report.get('items') or [])
        if p.get('index') is not None
    }
    old_edited = {
        p.get('index'): bool(p.get('edited', False))
        for p in (prev_report.get('all_paragraphs') or prev_report.get('items') or [])
        if p.get('index') is not None
    }
    old_ai_suggestions = prev_report.get('ai_suggestions') or {}

    proj_glossary = []
    if user_uid and project:
        proj_glossary = db.to_translator_glossary(db.get_glossary(user_uid, task_id))
    elif task:
        proj_glossary = (task.get('params') or {}).get('glossary') or []

    src_lang = (project or {}).get('source_lang', 'ko')
    tgt_lang = (project or {}).get('target_lang', 'zh')
    resolved_type = (prev_report.get('file_type') or file_type or 'txt').lower()
    candidate_out = result_file or (f"{Path(file_path).with_suffix('')}_translated.epub" if (file_path and resolved_type == 'epub') else '')

    fresh = None
    target_report_path = report_path or (
        f"{Path(candidate_out or result_file).with_suffix('')}_quality_report.json"
        if (candidate_out or result_file)
        else ''
    )
    if (
        resolved_type == 'epub'
        and file_path
        and candidate_out
        and os.path.exists(file_path)
        and os.path.exists(candidate_out)
        and zipfile.is_zipfile(file_path)
        and zipfile.is_zipfile(candidate_out)
    ):
        target_report_path = report_path or (
        f"{Path(candidate_out or result_file).with_suffix('')}_quality_report.json"
        if (candidate_out or result_file)
        else ''
    ) or f"{Path(candidate_out).with_suffix('')}_quality_report.json"
        fresh = _maybe_generate_epub_report(
            source_path=file_path,
            output_path=candidate_out,
            glossary=proj_glossary,
            stats=prev_report.get('stats') or ((task or {}).get('stats') if task else None) or ((project or {}).get('meta', {}).get('stats') if project else {}),
            source_lang=src_lang,
            target_lang=tgt_lang,
        )

    if fresh is None:
        from quality.epub_quality_report import build_quality_report_v2
        items = prev_report.get('all_paragraphs') or prev_report.get('items') or []
        if not items and user_uid:
            chunks = db.get_chunks(task_id, user_uid=user_uid)
            items = [
                {'index': c['chunk_idx'], 'source_text': c['source_text'], 'translated_text': c['translated_text']}
                for c in chunks
            ]
        if not items:
            return None, '找不到可重新掃描的段落資料'
        fresh = build_quality_report_v2(
            items,
            file_type=resolved_type,
            output_file=result_file or prev_report.get('output_file') or '',
            stats=prev_report.get('stats') or ((project or {}).get('meta', {}).get('stats') if project else {}),
            glossary=proj_glossary,
            source_lang=src_lang,
            target_lang=tgt_lang,
            rescore=True,
        )

    if old_dismissed or old_edited:
        for p in fresh.get('all_paragraphs', []):
            ix = p.get('index')
            if old_dismissed.get(ix):
                p['dismissed'] = True
            if old_edited.get(ix):
                p['edited'] = True
        from quality.epub_quality_report import compute_report_summary_and_chapters
        s, probs, chs = compute_report_summary_and_chapters(fresh.get('all_paragraphs', []))
        fresh['summary'] = s
        fresh['low_quality_paragraphs'] = probs
        fresh['chapters'] = chs

    if old_ai_suggestions:
        fresh['ai_suggestions'] = old_ai_suggestions

    if target_report_path:
        _atomic_write_json(target_report_path, fresh)
        ctx['report_path'] = target_report_path
        if project and user_uid and not (project.get('meta') or {}).get('report_file'):
            try:
                db.update_project(task_id, user_uid=user_uid, meta={'report_file': target_report_path})
            except Exception:
                pass

    return fresh, None


@quality_bp.route('/api/quality-report/<task_id>/rescan', methods=['POST'])
def rescan_quality_report(task_id):
    """Re-run quality scoring rules (including adjacent duplicate/alignment checks) without calling any LLM."""
    ctx, err_resp = _authorize_and_locate_report(task_id)
    if err_resp:
        return err_resp
    if ctx['status'] not in ('completed', 'stopped'):
        return jsonify({'status': 'error', 'error': '任務尚未完成'}), 400

    fresh, err = _rescan_task_report(ctx, task_id)
    if err or fresh is None:
        return jsonify({'status': 'error', 'error': err or '重新掃描失敗'}), 400
    return jsonify({
        'status': 'success',
        'summary': fresh.get('summary', {}),
        'total_items': len(fresh.get('all_paragraphs') or []),
    })


@quality_bp.route('/api/quality-report/<task_id>/repair-epub', methods=['POST'])
def repair_translated_epub(task_id):
    """Zero-token EPUB repair: rebuild clean EPUB from original source using cached DB/report translations."""
    ctx, err_resp = _authorize_and_locate_report(task_id)
    if err_resp:
        return err_resp

    user_uid = ctx['user_uid']
    project = ctx['project']
    task = ctx['task']
    file_path = ctx['file_path']
    result_file = ctx['result_file']
    file_type = (ctx['file_type'] or '').lower()
    report_path = ctx['report_path']

    if file_type != 'epub':
        return jsonify({'status': 'error', 'error': '僅 EPUB 專案支援檔案修復'}), 400
    if not file_path or not os.path.exists(file_path) or not zipfile.is_zipfile(file_path):
        return jsonify({'status': 'error', 'error': '找不到原始韓文 EPUB 檔案，無法重建乾淨檔頭'}), 404

    trans_by_hash = {}
    if user_uid:
        try:
            for row in db.get_chunks(task_id, user_uid=user_uid):
                src = str(row.get('source_text') or '').strip()
                dst = str(row.get('translated_text') or '').strip()
                if src and dst and row.get('status') == 'completed':
                    if src.startswith('<?xml') or src.startswith('<!DOCTYPE') or src.startswith('html PUBLIC'):
                        continue
                    trans_by_hash[db.compute_source_hash(src)] = dst
        except Exception as e:
            print(f"[Repair EPUB] DB lookup skipped: {e}")

    if report_path and os.path.exists(report_path):
        try:
            with open(report_path, 'r', encoding='utf-8') as f:
                rep_data = json.load(f) or {}
            for p in (rep_data.get('all_paragraphs') or []):
                src = str(p.get('source_text') or p.get('original') or '').strip()
                dst = str(p.get('translated_text') or p.get('text') or '').strip()
                if src and dst and dst != src:
                    trans_by_hash[db.compute_source_hash(src)] = dst
        except Exception:
            pass

    if result_file and os.path.exists(result_file) and zipfile.is_zipfile(result_file):
        try:
            from quality.epub_quality_report import _extract_epub_nodes
            src_body = _extract_epub_nodes(file_path)
            dst_body = _extract_epub_nodes(result_file)
            dst_map = {(n['chapter_href'], n['node_index']): n['text'] for n in dst_body}
            for snode in src_body:
                stext = str(snode.get('text') or '').strip()
                dtext = str(dst_map.get((snode['chapter_href'], snode['node_index'])) or '').strip()
                if stext and dtext and dtext != stext:
                    h = db.compute_source_hash(stext)
                    if h not in trans_by_hash:
                        trans_by_hash[h] = dtext
        except Exception as e:
            print(f"[Repair EPUB] Fallback node scan skipped: {e}")

    from enhanced_epub_parser import EnhancedEPUBParser
    parser = EnhancedEPUBParser()
    clean_nodes = parser.extract_text_from_epub(file_path)
    if not clean_nodes:
        return jsonify({'status': 'error', 'error': '原始 EPUB 無可處理的文本節點'}), 400

    translated_nodes = {}
    matched_count = 0
    for node in clean_nodes:
        orig_text = str(node.get('text') or '')
        cached_dst = trans_by_hash.get(db.compute_source_hash(orig_text))
        if cached_dst:
            matched_count += 1
        translated_nodes.setdefault(node['file'], []).append({
            'index': node['index'],
            'original': orig_text,
            'text': cached_dst or orig_text,
            'file': node['file'],
            'type': node['type'],
        })

    target_out = result_file or f"{Path(file_path).with_suffix('')}_translated.epub"
    out_dir = str(Path(target_out).resolve().parent)
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp_epub = tempfile.mkstemp(suffix='.epub.repair.tmp', dir=out_dir)
    os.close(fd)
    try:
        parser.translate_epub(file_path, translated_nodes, tmp_epub)
        os.replace(tmp_epub, target_out)
    except Exception as e:
        if os.path.exists(tmp_epub):
            try:
                os.remove(tmp_epub)
            except OSError:
                pass
        return jsonify({'status': 'error', 'error': f'EPUB 重建失敗: {e}'}), 500

    if user_uid and project:
        db.update_project(task_id, user_uid=user_uid, meta={'result_file': target_out})
    if task and isinstance(task, dict):
        task['result_file'] = target_out
    ctx['result_file'] = target_out
    if not ctx.get('report_path'):
        ctx['report_path'] = f"{Path(target_out).with_suffix('')}_quality_report.json"

    fresh, err = _rescan_task_report(ctx, task_id)
    summary = (fresh or {}).get('summary', {})
    return jsonify({
        'status': 'success',
        'repaired_nodes': len(clean_nodes),
        'matched_translations': matched_count,
        'summary': summary,
        'problem_count': summary.get('problem_count', 0),
    })


@quality_bp.route('/api/quality-report/<task_id>/dismiss', methods=['POST'])
def dismiss_quality_item(task_id):
    """Persist dismissed=true|false on one or more quality report paragraphs and recalculate summary."""
    ctx, err_resp = _authorize_and_locate_report(task_id)
    if err_resp:
        return err_resp

    report_path = ctx['report_path']
    if not report_path or not os.path.exists(report_path):
        return jsonify({'status': 'error', 'error': '質量報告不存在'}), 404

    data = request.get_json(silent=True) or {}
    raw_indices = data.get('indices')
    if raw_indices is None and 'index' in data:
        raw_indices = [data.get('index')]

    if not raw_indices:
        return jsonify({'status': 'error', 'error': '缺少段落索引'}), 400

    try:
        target_indices = {int(i) for i in raw_indices}
    except (TypeError, ValueError):
        return jsonify({'status': 'error', 'error': '無效的段落索引'}), 400

    dismissed_flag = bool(data.get('dismissed', True))

    with open(report_path, 'r', encoding='utf-8') as f:
        report = json.load(f)

    all_items = report.get('all_paragraphs') or report.get('items') or []
    updated_indices = []
    for item in all_items:
        if item.get('index') in target_indices:
            item['dismissed'] = dismissed_flag
            updated_indices.append(item.get('index'))

    if not updated_indices:
        return jsonify({'status': 'error', 'error': '找不到對應段落索引'}), 404

    from quality.epub_quality_report import compute_report_summary_and_chapters
    summary, problems, chapters = compute_report_summary_and_chapters(all_items)
    report['report_version'] = max(int(report.get('report_version') or 4), 4)
    report['summary'] = summary
    report['low_quality_paragraphs'] = problems
    report['chapters'] = chapters

    _atomic_write_json(report_path, report)

    return jsonify({
        'status': 'success',
        'dismissed': dismissed_flag,
        'updated_indices': updated_indices,
        'summary': summary,
        'chapters': chapters,
    })


@quality_bp.route('/api/quality-report/<task_id>/context', methods=['GET'])
def get_quality_context(task_id):
    """Return a lightweight ±radius neighbor slice around a paragraph index."""
    ctx, err_resp = _authorize_and_locate_report(task_id)
    if err_resp:
        return err_resp

    raw_idx = request.args.get('index')
    try:
        center_index = int(raw_idx)
    except (TypeError, ValueError):
        return jsonify({'status': 'error', 'error': '缺少或無效的 index 參數'}), 400

    try:
        radius = int(request.args.get('radius', '2'))
    except (TypeError, ValueError):
        radius = 2
    radius = max(0, min(radius, 5))

    report_path = ctx['report_path']
    all_items = []
    if report_path and os.path.exists(report_path):
        with open(report_path, 'r', encoding='utf-8') as f:
            report = json.load(f)
        all_items = report.get('all_paragraphs') or report.get('items') or []
    elif ctx['user_uid']:
        chunks = db.get_chunks(task_id, user_uid=ctx['user_uid'])
        all_items = [
            {
                'index': c['chunk_idx'],
                'source_text': c['source_text'],
                'translated_text': c['translated_text'],
                'confidence': 1.0,
                'issues': [],
                'issue_types': [],
            }
            for c in chunks
        ]

    if not all_items:
        return jsonify({'status': 'error', 'error': '質量報告不存在'}), 404

    pos = next((i for i, item in enumerate(all_items) if item.get('index') == center_index), None)
    if pos is None:
        if 0 <= center_index < len(all_items):
            pos = center_index
        else:
            return jsonify({'status': 'error', 'error': '找不到對應段落索引'}), 404

    start = max(0, pos - radius)
    end = min(len(all_items), pos + radius + 1)
    slice_items = []
    for item in all_items[start:end]:
        slice_items.append({
            'index': item.get('index'),
            'chapter_href': item.get('chapter_href'),
            'source_text': item.get('source_text') if item.get('source_text') is not None else item.get('original', ''),
            'translated_text': item.get('translated_text') if item.get('translated_text') is not None else item.get('text', ''),
            'confidence': item.get('confidence', 1.0),
            'issues': list(item.get('issues') or []),
            'issue_types': list(item.get('issue_types') or []),
            'dismissed': bool(item.get('dismissed', False)),
        })

    return jsonify({
        'status': 'success',
        'center_index': center_index,
        'radius': radius,
        'total_items': len(all_items),
        'items': slice_items,
    })


def _resolve_quality_prompt(data, user_uid: str = None) -> str:
    """Resolve prompt for Quality Checker: explicit prompt_id/custom_prompt, else quality default, else active translation prompt."""
    data = data or {}
    prompt_id = (data.get('prompt_id') or '').strip()
    if prompt_id:
        return _resolve_prompt(data, user_uid=user_uid, category='quality')

    explicit = (data.get('custom_prompt') or '').strip()
    if explicit:
        return explicit

    if data.get('use_system_default'):
        return ''

    quality_default = _resolve_prompt({}, user_uid=user_uid, category='quality')
    if quality_default:
        return quality_default

    if user_uid:
        user_settings = db.get_all_settings(user_uid) or {}
        translate_prompt_id = str(user_settings.get('translate_prompt_id') or '').strip()
        if translate_prompt_id and db.check_prompt_ownership(translate_prompt_id, user_uid) == 'ok':
            p = db.get_prompt(translate_prompt_id, user_uid)
            if p:
                parts = [
                    part.strip()
                    for part in (p.get('system_prompt', ''), p.get('user_prompt', ''))
                    if part and part.strip()
                ]
                if parts:
                    return '\n\n'.join(parts)

        saved_translate_prompt = str(user_settings.get('translate_prompt') or '').strip()
        if saved_translate_prompt:
            return saved_translate_prompt

    return _resolve_prompt({}, user_uid=user_uid, category='translation')


def _translate_single_paragraph_item(
    translator,
    original_text: str,
    context_paras: list,
    glossary_dict: dict,
    output_language: str,
    para_index: int = 0,
    retry_hint: str = None,
    should_stop=None,
):
    """Shared single-paragraph translation + quality evaluation helper used by both single and batch retry."""
    from smart_translator import evaluate_translation_quality

    if not str(original_text or '').strip():
        return None, '段落原文為空'

    para = {'text': original_text, 'index': para_index}
    result = translator._translate_chunk(
        [para],
        context_paras,
        retry_hint=retry_hint,
        should_stop=should_stop,
    )
    if not result:
        return None, '模型未回傳有效譯文'

    item = result[0]
    translated_text = str(item.get('text') or '')
    if not translated_text.strip() or (item.get('confidence') == 0.0 and translated_text == original_text):
        return None, str(item.get('error') or '模型未回傳有效譯文')

    ev = evaluate_translation_quality(
        original_text,
        translated_text,
        glossary=glossary_dict,
        target_lang=output_language,
    )
    return {
        'index': para_index,
        'text': translated_text,
        'confidence': ev['confidence'],
        'issue_types': ev['issue_types'],
        'issues': ev['issues'],
        'glossary_person': bool(ev.get('glossary_person')),
    }, ''


@quality_bp.route('/api/retry-paragraph', methods=['POST'])
@batch_rate_limit
def retry_paragraph():
    """Retranslate a single paragraph"""
    data = request.get_json(silent=True) or {}
    original_text = data.get('original')
    context = data.get('context', [])
    glossary = data.get('glossary', [])
    user_uid = g.current_user['uid'] if g.current_user else None
    report_task_id = (data.get('report_task_id') or data.get('project_id') or '').strip() or None
    if not glossary and user_uid and report_task_id and db.check_project_ownership(report_task_id, user_uid) == 'ok':
        glossary = db.to_translator_glossary(db.get_glossary(user_uid, report_task_id))
    api_key, base_url, model = _resolve_llm_config(data, user_uid=user_uid, role='translate')
    custom_prompt = _resolve_quality_prompt(data, user_uid=user_uid)
    output_language = normalize_output_language(data.get('output_language') or data.get('target_lang') or 'zh-HK')

    if not api_key or not original_text:
        err = 'API key required in guest mode' if not user_uid and not api_key else '缺少必要參數或 API Key'
        return jsonify({'status': 'error', 'error': err}), 400

    try:
        from smart_translator import SmartTranslator

        client = _build_openai_client(api_key, base_url)
        glossary_dict = {term['src']: term['dst'] for term in glossary if term.get('src') and term.get('dst')}
        glossary_notes = {
            term['src']: (term.get('info') or term.get('category') or '')
            for term in glossary
            if term.get('src') and (term.get('info') or term.get('category'))
        }

        from language.traditional_converter import resolve_post_replace_config

        translator = SmartTranslator(
            client=client,
            model=model,
            glossary_dict=glossary_dict,
            glossary_notes=glossary_notes,
            glossary_entries=glossary,
            chunk_size=1,
            context_lines=len(context),
            custom_prompt=custom_prompt,
            target_lang=output_language,
            output_language=output_language,
            post_replace_config=resolve_post_replace_config(user_uid=user_uid),
        )

        context_paras = [{'text': c, 'index': -i - 1} for i, c in enumerate(context)]
        translated_item, err_msg = _translate_single_paragraph_item(
            translator=translator,
            original_text=original_text,
            context_paras=context_paras,
            glossary_dict=glossary or glossary_dict,
            output_language=output_language,
            para_index=0,
        )

        if translated_item is not None:
            return jsonify({
                'status': 'success',
                'translation': translated_item['text'],
                'confidence': translated_item['confidence'],
                'issue_types': translated_item['issue_types'],
                'issues': translated_item['issues'],
                'glossary_person': bool(translated_item.get('glossary_person')),
            })
        from quality.quality_checker import classify_failure_type
        f_type, f_label = classify_failure_type('', err_msg or '翻譯失敗')
        return jsonify({
            'status': 'error',
            'error': err_msg or '翻譯失敗',
            'failure_type': f_type,
            'failure_label': f_label,
        }), 500

    except Exception as e:
        from quality.quality_checker import classify_failure_type
        f_type, f_label = classify_failure_type('', str(e))
        return jsonify({
            'status': 'error',
            'error': str(e),
            'failure_type': f_type,
            'failure_label': f_label,
        }), 500


_REPORT_PERSIST_LOCKS_GUARD = threading.Lock()
_REPORT_PERSIST_LOCKS = {}


def _get_report_persist_lock(report_task_id: str) -> threading.Lock:
    key = str(report_task_id or '').strip() or '__default__'
    with _REPORT_PERSIST_LOCKS_GUARD:
        lock = _REPORT_PERSIST_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REPORT_PERSIST_LOCKS[key] = lock
        return lock


def _persist_quality_edits(report_task_id: str, updated_paragraphs: list, user_uid=_UNSET, flask_response: bool = True):
    """Apply edited/retried paragraphs atomically to report JSON, SQLite chunks, and output EPUB/TXT."""
    with _get_report_persist_lock(report_task_id):
        return _persist_quality_edits_locked(
            report_task_id, updated_paragraphs, user_uid=user_uid, flask_response=flask_response
        )


def _persist_quality_edits_locked(report_task_id: str, updated_paragraphs: list, user_uid=_UNSET, flask_response: bool = True):
    ctx, err_resp = _authorize_and_locate_report(report_task_id, user_uid=user_uid, flask_response=flask_response)
    if err_resp:
        return None, err_resp

    user_uid = ctx['user_uid']
    task = ctx['task']
    project = ctx['project']
    result_file = ctx['result_file']
    file_path = ctx['file_path']
    is_epub = ctx['file_type'] == 'epub'

    if not result_file or not os.path.exists(result_file):
        return None, _err_tuple({'status': 'error', 'error': '找不到翻譯文件'}, 404, flask_response)

    report_path = ctx['report_path']
    if not report_path:
        return None, _err_tuple({'status': 'error', 'error': '質量報告不存在'}, 404, flask_response)

    with open(report_path, 'r', encoding='utf-8') as f:
        report = json.load(f)

    from smart_translator import build_quality_report_v2, evaluate_translation_quality

    proj_glossary = []
    if user_uid and project:
        proj_glossary = db.to_translator_glossary(db.get_glossary(user_uid, report_task_id))
    elif task:
        proj_glossary = (task.get('params') or {}).get('glossary') or []
    src_lang = (project or {}).get('source_lang', 'ko')
    tgt_lang = (project or {}).get('target_lang', 'zh')

    all_paras = report.get('all_paragraphs') or report.get('items') or []
    update_map = {p['index']: p['text'] for p in updated_paragraphs if 'index' in p and 'text' in p}
    edited_items = []

    for para in all_paras:
        if para['index'] in update_map:
            new_text = update_map[para['index']]
            src_text = para.get('original') or para.get('source_text', '')
            para['text'] = new_text
            para['translated_text'] = new_text
            para['edited'] = True
            ev = evaluate_translation_quality(
                src_text, new_text, glossary=proj_glossary, source_lang=src_lang, target_lang=tgt_lang
            )
            para['confidence'] = ev['confidence']
            para['issue_types'] = ev['issue_types']
            para['issues'] = ev['issues']
            para['glossary_person'] = bool(ev.get('glossary_person'))
            edited_items.append(para)
            if project:
                db.upsert_chunk(
                    project_id=report_task_id,
                    chapter_idx=0,
                    chunk_idx=para['index'],
                    source_text=src_text,
                    translated_text=para['text'],
                    status='completed',
                    user_uid=user_uid,
                )

    report = build_quality_report_v2(
        all_paras,
        file_type='epub' if is_epub else 'txt',
        output_file=result_file,
        stats=report.get('stats'),
        glossary=proj_glossary,
        source_lang=src_lang,
        target_lang=tgt_lang,
        rescore=False,
    )

    if is_epub:
        from smart_translator import apply_epub_quality_edits
        apply_epub_quality_edits(result_file, edited_items)
    else:
        from txt_translator import TxtTranslator
        translator = TxtTranslator()
        translator.write_translated(all_paras, result_file)

    _atomic_write_json(report_path, report)
    return report, None


def _execute_quality_batch_retry(
    batch_task_id,
    paragraphs,
    glossary,
    api_key,
    base_url,
    model,
    custom_prompt='',
    output_language='zh-HK',
    batch_size=5,
    concurrency=1,
    report_task_id=None,
    persist=False,
    user_uid=None,
    resume=False,
):
    """Execute batch paragraph retry in resilient small sub-batches with per-item isolation and optional concurrency."""
    try:
        from smart_translator import SmartTranslator, evaluate_translation_quality

        norm_lang = normalize_output_language(output_language)
        try:
            sub_batch_size = max(1, min(int(batch_size or 10), 30))
        except (TypeError, ValueError):
            sub_batch_size = 10
        try:
            workers = max(1, int(concurrency or 1))
        except (TypeError, ValueError):
            workers = 1

        existing = tasks.get(batch_task_id) if resume else None
        checkpoint = (existing.get('checkpoint') or {}) if existing else {}
        checkpoint.setdefault('completed_paragraphs', {})

        if not glossary and user_uid and report_task_id and db.check_project_ownership(report_task_id, user_uid) == 'ok':
            glossary = db.to_translator_glossary(db.get_glossary(user_uid, report_task_id))

        client = _build_openai_client(api_key, base_url, max_concurrency=max(workers, 10))
        glossary_dict = {term['src']: term['dst'] for term in glossary if term.get('src') and term.get('dst')}
        glossary_notes = {
            term['src']: (term.get('info') or term.get('category') or '')
            for term in glossary
            if term.get('src') and (term.get('info') or term.get('category'))
        }

        from language.traditional_converter import resolve_post_replace_config

        translator = SmartTranslator(
            client=client,
            model=model,
            glossary_dict=glossary_dict,
            glossary_notes=glossary_notes,
            glossary_entries=glossary,
            chunk_size=sub_batch_size,
            context_lines=0,
            custom_prompt=custom_prompt,
            max_workers=workers,
            target_lang=norm_lang,
            output_language=norm_lang,
            post_replace_config=resolve_post_replace_config(user_uid=user_uid),
        )

        paras = [{'text': p['original'], 'index': p['index']} for p in paragraphs]
        context_map = {
            p['index']: [{'text': c, 'index': -i - 1} for i, c in enumerate(p.get('context') or [])]
            for p in paragraphs
            if p.get('context')
        }
        cancel_event = (existing.get('cancel_event') if existing else None) or threading.Event()
        cancel_event.clear()

        completed_map = checkpoint.get('completed_paragraphs', {})
        prev_done = len(completed_map)
        tasks[batch_task_id] = {
            'stage': 'quality_batch',
            'user_uid': user_uid,
            'status': 'running' if resume else 'processing',
            'cancel_event': cancel_event,
            'progress': {
                'current': prev_done,
                'total': len(paras),
                'percent': int((prev_done / len(paras)) * 100) if paras else 0,
                'message': f'恢復重譯 ({prev_done}/{len(paras)})...' if resume else '重譯中...',
            },
            'params': {
                'paragraphs': list(paragraphs),
                'glossary': list(glossary),
                'custom_prompt': custom_prompt,
                'output_language': norm_lang,
                'batch_size': sub_batch_size,
                'concurrency': workers,
            },
            'checkpoint': checkpoint,
        }

        results_by_idx = dict(completed_map)
        failed_indices = []
        errors_by_idx = {}
        persisted_state = {'any': False}
        state_lock = threading.Lock()

        def _translate_single_isolated(para_item):
            single_ctx = context_map.get(para_item['index'], [])
            last_err = ''
            retry_delays = (0.4, 1.0)
            for attempt in range(3):
                if cancel_event.is_set():
                    return None, '已手動停止'
                try:
                    hint = None if attempt == 0 else 'SOURCE_RESIDUE'
                    iso_res, iso_err = _translate_single_paragraph_item(
                        translator=translator,
                        original_text=para_item['text'],
                        context_paras=single_ctx,
                        glossary_dict=glossary or glossary_dict,
                        output_language=norm_lang,
                        para_index=para_item['index'],
                        retry_hint=hint,
                        should_stop=cancel_event.is_set,
                    )
                    if iso_res is not None:
                        return iso_res, ''
                    last_err = iso_err or '模型未回傳有效譯文'
                except Exception as exc:
                    last_err = str(exc)
                if attempt < len(retry_delays) and not cancel_event.is_set():
                    time.sleep(retry_delays[attempt])
            return None, (last_err or '翻譯失敗')

        def _run_sub_batch(sub):
            if cancel_event.is_set():
                translator.stopped = True
                return
            batch_map = {}
            sub_err = ''
            if len(sub) > 1:
                try:
                    sub_res = translator._translate_chunk(
                        sub,
                        [],
                        retry_hint='LOW_CONFIDENCE',
                        should_stop=cancel_event.is_set,
                    )
                    for item in (sub_res or []):
                        if isinstance(item, dict) and 'index' in item:
                            batch_map[item['index']] = item
                            if item.get('error') and not sub_err:
                                sub_err = str(item['error'])
                except Exception as exc:
                    sub_err = str(exc)

            local_updates = []
            for p_item in sub:
                if cancel_event.is_set():
                    translator.stopped = True
                    break
                idx = p_item['index']
                cand = batch_map.get(idx) if len(sub) > 1 else None
                pre_ev = None
                if cand is not None and cand.get('confidence', 1.0) > 0.0 and str(cand.get('text') or '').strip():
                    pre_ev = (
                        cand
                        if ('issue_types' in cand and 'issues' in cand)
                        else evaluate_translation_quality(
                            p_item['text'],
                            cand['text'],
                            glossary=glossary or glossary_dict,
                            target_lang=norm_lang,
                        )
                    )
                needs_isolated = (
                    cand is None
                    or cand.get('confidence', 1.0) == 0.0
                    or not str(cand.get('text') or '').strip()
                    or (
                        pre_ev is not None
                        and any(t in ('untranslated', 'hangul_leak', 'empty', 'anomaly') for t in (pre_ev.get('issue_types') or []))
                    )
                )
                err_msg = (cand.get('error') if isinstance(cand, dict) else '') or sub_err
                if needs_isolated:
                    iso_item, iso_err = _translate_single_isolated(p_item)
                    if iso_item is not None:
                        cand = iso_item
                        pre_ev = None
                        err_msg = ''
                    else:
                        err_msg = iso_err or err_msg or '重譯失敗'

                if cand is not None and cand.get('confidence', 1.0) > 0.0 and str(cand.get('text') or '').strip():
                    if pre_ev is not None:
                        ev = pre_ev
                    elif 'issue_types' in cand and 'issues' in cand:
                        ev = cand
                    else:
                        ev = evaluate_translation_quality(
                            p_item['text'],
                            cand['text'],
                            glossary=glossary or glossary_dict,
                            target_lang=norm_lang,
                        )
                    entry = {
                        'index': idx,
                        'text': cand['text'],
                        'original': p_item['text'],
                        'ok': True,
                        'error': '',
                        'confidence': ev['confidence'],
                        'issue_types': ev['issue_types'],
                        'issues': ev['issues'],
                        'glossary_person': bool(ev.get('glossary_person')),
                    }
                    with state_lock:
                        results_by_idx[idx] = entry
                        completed_map[idx] = entry
                    local_updates.append({'index': idx, 'text': cand['text']})
                else:
                    from quality.quality_checker import classify_failure_type
                    fail_reason = err_msg or '重譯失敗'
                    f_type, f_label = classify_failure_type('', fail_reason)
                    fail_entry = {
                        'index': idx,
                        'text': p_item['text'],
                        'original': p_item['text'],
                        'ok': False,
                        'error': fail_reason,
                        'failure_type': f_type,
                        'failure_label': f_label,
                        'confidence': 0.0,
                        'issue_types': ['untranslated'],
                        'issues': [f'重譯失敗（{f_label}）：{fail_reason}'],
                    }
                    with state_lock:
                        failed_indices.append(idx)
                        errors_by_idx[str(idx)] = fail_reason
                        results_by_idx[idx] = fail_entry

            with state_lock:
                done_now = sum(1 for r in results_by_idx.values() if r.get('ok', True))
                cur_len = len(results_by_idx)
                fail_len = len(failed_indices)
                tasks[batch_task_id]['progress'] = {
                    'current': cur_len,
                    'total': len(paras),
                    'percent': int((cur_len / len(paras)) * 100) if paras else 100,
                    'succeeded': done_now,
                    'failed': fail_len,
                    'message': f'重譯進度 {cur_len}/{len(paras)}（成功 {done_now}，失敗 {fail_len}）',
                }

            if persist and report_task_id and local_updates:
                _, p_err = _persist_quality_edits(
                    report_task_id, local_updates, user_uid=user_uid, flask_response=False
                )
                if p_err is None:
                    with state_lock:
                        persisted_state['any'] = True

        pending_paras = [p for p in paras if p['index'] not in results_by_idx]
        sub_batches = [
            pending_paras[start:start + sub_batch_size]
            for start in range(0, len(pending_paras), sub_batch_size)
        ]

        if workers > 1 and len(sub_batches) > 1:
            pool_size = min(workers, len(sub_batches))
            with ThreadPoolExecutor(max_workers=pool_size) as executor:
                for start in range(0, len(sub_batches), pool_size):
                    if cancel_event.is_set():
                        translator.stopped = True
                        break
                    wave = sub_batches[start:start + pool_size]
                    futures = [executor.submit(_run_sub_batch, sb) for sb in wave]
                    for fut in futures:
                        fut.result()
        else:
            for sub in sub_batches:
                if cancel_event.is_set():
                    translator.stopped = True
                    break
                _run_sub_batch(sub)

        persisted_any = persisted_state['any']

        ordered_results = [results_by_idx[p['index']] for p in paras if p['index'] in results_by_idx]
        succeeded_count = sum(1 for r in ordered_results if r.get('ok', True))
        failed_count = len(failed_indices)

        is_stopped = bool(cancel_event.is_set() or translator.stopped)
        tasks[batch_task_id]['status'] = 'stopped' if is_stopped else 'completed'

        return jsonify({
            'ok': True,
            'status': 'success',
            'task_id': batch_task_id,
            'stopped': is_stopped,
            'total_count': len(paras),
            'succeeded_count': succeeded_count,
            'failed_count': failed_count,
            'failed_indices': failed_indices,
            'errors': errors_by_idx,
            'persisted': persisted_any,
            'translations': [
                {
                    'index': r['index'],
                    'translation': r['text'],
                    'ok': r.get('ok', True),
                    'error': r.get('error', ''),
                    'confidence': r.get('confidence', 1.0),
                    'issue_types': r.get('issue_types', []),
                    'issues': r.get('issues', []),
                    'glossary_person': bool(r.get('glossary_person')),
                }
                for r in ordered_results
            ],
        })

    except Exception as e:
        return jsonify({'status': 'error', 'error': str(e)}), 500


@quality_bp.route('/api/batch-retry', methods=['POST'])
@batch_rate_limit
def batch_retry():
    """Batch-retranslate multiple paragraphs (supports sub-batching, per-item isolation, incremental persist & resume)"""
    from routes.translate_bp import _resume_in_memory_or_project_task

    data = request.get_json(silent=True) or {}
    resume_id = (data.get('resume_task_id') or '').strip()
    if resume_id:
        return _resume_in_memory_or_project_task(resume_id, data)

    paragraphs = data.get('paragraphs', [])
    glossary = data.get('glossary', [])
    user_uid = g.current_user['uid'] if g.current_user else None
    api_key, base_url, model = _resolve_llm_config(data, user_uid=user_uid, role='translate')
    custom_prompt = _resolve_quality_prompt(data, user_uid=user_uid)
    output_language = normalize_output_language(data.get('output_language') or data.get('target_lang') or 'zh-HK')
    batch_size = data.get('batch_size', 5)
    concurrency = data.get('concurrency') if data.get('concurrency') is not None else data.get('max_workers', 1)
    report_task_id = (data.get('report_task_id') or data.get('project_id') or '').strip() or None
    if not glossary and user_uid and report_task_id and db.check_project_ownership(report_task_id, user_uid) == 'ok':
        glossary = db.to_translator_glossary(db.get_glossary(user_uid, report_task_id))
    persist = bool(data.get('persist', False))

    if not api_key or not paragraphs:
        err = 'API key required in guest mode' if not user_uid and not api_key else '缺少必要參數或 API Key'
        return jsonify({'status': 'error', 'error': err}), 400

    batch_task_id = str(data.get('task_id') or '').strip() or f'batch_{int(time.time() * 1000)}'
    return _execute_quality_batch_retry(
        batch_task_id=batch_task_id,
        paragraphs=paragraphs,
        glossary=glossary,
        api_key=api_key,
        base_url=base_url,
        model=model,
        custom_prompt=custom_prompt,
        output_language=output_language,
        batch_size=batch_size,
        concurrency=concurrency,
        report_task_id=report_task_id,
        persist=persist,
        user_uid=user_uid,
        resume=False,
    )


@quality_bp.route('/api/update-translation', methods=['POST'])
def update_translation():
    """Update the translation result (after a manual edit)"""
    data = request.get_json(silent=True) or {}
    task_id = data.get('task_id')
    updated_paragraphs = data.get('paragraphs', [])

    try:
        _, err_resp = _persist_quality_edits(task_id, updated_paragraphs)
        if err_resp:
            return err_resp
        return jsonify({'status': 'success', 'message': '更新成功'})
    except Exception as e:
        return jsonify({'status': 'error', 'error': str(e)}), 500


@quality_bp.route('/api/quality-report/<task_id>/ai-review', methods=['POST'])
@batch_rate_limit
def ai_review_quality_report(task_id):
    """Run Transoria-style post-translation AI review on selected/problem paragraphs without auto-overwriting."""
    from quality.quality_checker import ReviewItem, classify_failure_type, run_ai_review_batch

    data = request.get_json(silent=True) or {}
    user_uid = g.current_user['uid'] if g.current_user else None

    ctx, err = _authorize_and_locate_report(task_id, user_uid=user_uid, flask_response=True)
    if err is not None:
        return err

    report_path = ctx['report_path']
    if not report_path or not os.path.exists(report_path):
        return jsonify({'status': 'error', 'error': '尚未生成質量報告'}), 404

    api_key, base_url, model = _resolve_llm_config(data, user_uid=user_uid, role='translate')
    if not api_key:
        msg = 'API key required in guest mode' if not user_uid else '缺少必要參數或 API Key'
        return jsonify({'status': 'error', 'error': msg}), 400

    output_language = normalize_output_language(data.get('output_language') or data.get('target_lang') or 'zh-HK')
    custom_brief = str(data.get('custom_prompt') or '').strip()

    glossary = data.get('glossary')
    if glossary is None and user_uid and db.check_project_ownership(task_id, user_uid) == 'ok':
        glossary = db.to_translator_glossary(db.get_glossary(user_uid, task_id))
    glossary = list(glossary or [])

    with _get_report_persist_lock(task_id):
        with open(report_path, 'r', encoding='utf-8') as f:
            report = json.load(f)
        all_items = [p for p in (report.get('all_paragraphs') or report.get('items') or []) if isinstance(p, dict)]
        by_idx = {p.get('index'): p for p in all_items if p.get('index') is not None}

    raw_indices = data.get('indices')
    overrides = data.get('overrides') or {}
    if isinstance(raw_indices, list) and raw_indices:
        target_indices = []
        seen = set()
        for raw_i in raw_indices:
            try:
                idx = int(raw_i)
            except (TypeError, ValueError):
                continue
            if idx in by_idx and idx not in seen:
                seen.add(idx)
                target_indices.append(idx)
    else:
        target_indices = [
            p['index'] for p in all_items
            if p.get('index') is not None and not p.get('dismissed') and (p.get('issues') or float(p.get('confidence', 1.0)) < 0.8)
        ][:20]

    if not target_indices:
        return jsonify({'status': 'success', 'suggestions': [], 'rejected': [], 'reviewed_count': 0, 'usage': {'total_tokens': 0}})

    review_items = []
    ctx_indices = set()
    pos_by_idx = {p.get('index'): pos for pos, p in enumerate(all_items) if p.get('index') is not None}
    for idx in target_indices:
        p = by_idx[idx]
        src = str(p.get('original') or p.get('source_text') or '')
        dst = str(overrides.get(str(idx)) if str(idx) in overrides else (p.get('translated_text') or p.get('text') or ''))
        if not dst.strip():
            continue
        review_items.append(ReviewItem(segment_id=str(idx), src=src, dst=dst))
        pos = pos_by_idx.get(idx)
        if pos is not None:
            for n_pos in range(max(0, pos - 2), min(len(all_items), pos + 3)):
                n_idx = all_items[n_pos].get('index')
                if n_idx is not None and n_idx not in target_indices:
                    ctx_indices.add(n_idx)

    context_items = []
    for n_idx in sorted(ctx_indices):
        np = by_idx.get(n_idx)
        if np:
            context_items.append(ReviewItem(
                segment_id=str(n_idx),
                src=str(np.get('original') or np.get('source_text') or ''),
                dst=str(np.get('translated_text') or np.get('text') or ''),
            ))

    if not review_items:
        return jsonify({'status': 'success', 'suggestions': [], 'rejected': [], 'reviewed_count': 0, 'usage': {'total_tokens': 0}})

    source_lang = (ctx.get('project') or {}).get('source_lang', 'ko')
    try:
        client = _build_openai_client(api_key, base_url, max_concurrency=1)
        outcome = run_ai_review_batch(
            client=client,
            model=model,
            items=review_items,
            context_items=context_items,
            glossary=glossary,
            source_lang=source_lang,
            target_lang=output_language,
            custom_brief=custom_brief,
        )
    except Exception as exc:
        f_type, f_label = classify_failure_type('', str(exc))
        return jsonify({
            'status': 'error',
            'error': str(exc),
            'failure_type': f_type,
            'failure_label': f_label,
        }), 500

    with _get_report_persist_lock(task_id):
        with open(report_path, 'r', encoding='utf-8') as f:
            report = json.load(f)
        ai_map = dict(report.get('ai_suggestions') or {})
        for s in outcome['suggestions']:
            s['index'] = int(s['segment_id'])
            ai_map[str(s['segment_id'])] = s
        report['ai_suggestions'] = ai_map
        _atomic_write_json(report_path, report)

    return jsonify({
        'status': 'success',
        'suggestions': outcome['suggestions'],
        'rejected': outcome['rejected'],
        'reviewed_count': len(review_items),
        'usage': outcome['usage'],
    })


@quality_bp.route('/api/quality-report/<task_id>/ai-review/apply', methods=['POST'])
def apply_ai_review_suggestions(task_id):
    """Accept or dismiss gated AI review suggestions cleanly without corrupting other items."""
    data = request.get_json(silent=True) or {}
    action = str(data.get('action') or 'accept').strip().lower()
    if action not in ('accept', 'dismiss'):
        return jsonify({'status': 'error', 'error': '不支援的操作類型'}), 400

    raw_indices = data.get('indices') or []
    indices = []
    for raw_i in raw_indices:
        try:
            indices.append(int(raw_i))
        except (TypeError, ValueError):
            continue
    if not indices:
        return jsonify({'status': 'error', 'error': '缺少目標段落索引'}), 400

    user_uid = g.current_user['uid'] if g.current_user else None
    ctx, err = _authorize_and_locate_report(task_id, user_uid=user_uid, flask_response=True)
    if err is not None:
        return err

    report_path = ctx['report_path']
    if not report_path or not os.path.exists(report_path):
        return jsonify({'status': 'error', 'error': '尚未生成質量報告'}), 404

    edits = []
    applied_items = []
    with _get_report_persist_lock(task_id):
        with open(report_path, 'r', encoding='utf-8') as f:
            report = json.load(f)
        ai_map = dict(report.get('ai_suggestions') or {})
        for idx in indices:
            key = str(idx)
            sugg = ai_map.get(key)
            if not sugg:
                continue
            if action == 'dismiss':
                sugg['status'] = 'dismissed'
                ai_map[key] = sugg
            elif action == 'accept':
                new_text = str(sugg.get('suggested_dst') or '')
                if new_text:
                    edits.append({'index': idx, 'text': new_text})
                    sugg['status'] = 'accepted'
                    ai_map[key] = sugg
        report['ai_suggestions'] = ai_map
        _atomic_write_json(report_path, report)

    if action == 'accept' and edits:
        _, err_resp = _persist_quality_edits(task_id, edits, user_uid=user_uid, flask_response=True)
        if err_resp is not None:
            return err_resp
        with open(report_path, 'r', encoding='utf-8') as f:
            updated_report = json.load(f)
        by_idx = {p.get('index'): p for p in (updated_report.get('all_paragraphs') or []) if p.get('index') is not None}
        for ed in edits:
            if ed['index'] in by_idx:
                applied_items.append(by_idx[ed['index']])

    return jsonify({
        'status': 'success',
        'action': action,
        'applied_count': len(edits) if action == 'accept' else len(indices),
        'updated_paragraphs': applied_items,
    })


@quality_bp.route('/api/quality-report/<task_id>/ai-assist', methods=['POST'])
@rate_limit
def ai_assist_quality_report(task_id):
    """Interactive AI proofreading assistant over selected/problem paragraphs with gated edit proposals."""
    from quality.quality_checker import (
        ReviewItem,
        ReviewProposal,
        _strip_code_fences,
        apply_fragment,
        classify_failure_type,
        gate_proposal,
    )

    data = request.get_json(silent=True) or {}
    user_uid = g.current_user['uid'] if g.current_user else None

    ctx, err = _authorize_and_locate_report(task_id, user_uid=user_uid, flask_response=True)
    if err is not None:
        return err

    report_path = ctx['report_path']
    if not report_path or not os.path.exists(report_path):
        return jsonify({'status': 'error', 'error': '尚未生成質量報告'}), 404

    api_key, base_url, model = _resolve_llm_config(data, user_uid=user_uid, role='translate')
    if not api_key:
        msg = 'API key required in guest mode' if not user_uid else '缺少必要參數或 API Key'
        return jsonify({'status': 'error', 'error': msg}), 400

    mode = str(data.get('mode') or 'chat').strip().lower()
    if mode not in ('chat', 'diagnose', 'discuss', 'unify'):
        mode = 'chat'

    default_questions = {
        'diagnose': '請診斷目前列出或選中段落的翻譯與質量異常原因，並指出該優先重譯、修辭還是微調術語。',
        'discuss': '請針對目前選中的段落檢查語氣、信達雅與稱謂準確性，若可微調請提供精準修訂建議。',
        'unify': '請檢查目前段落中的人名、稱謂、人稱代詞與專有名詞是否一致，並給出統一修訂建議。',
    }
    question = str(data.get('question') or data.get('message') or '').strip() or default_questions.get(mode, '')
    if not question:
        return jsonify({'status': 'error', 'error': '請輸入想詢問 AI 校對助手的內容'}), 400

    output_language = normalize_output_language(data.get('output_language') or data.get('target_lang') or 'zh-HK')
    glossary = data.get('glossary')
    if glossary is None and user_uid and db.check_project_ownership(task_id, user_uid) == 'ok':
        glossary = db.to_translator_glossary(db.get_glossary(user_uid, task_id))
    glossary = list(glossary or [])

    with _get_report_persist_lock(task_id):
        with open(report_path, 'r', encoding='utf-8-sig') as f:
            report = json.load(f)
        all_items = [p for p in (report.get('all_paragraphs') or report.get('items') or []) if isinstance(p, dict)]
        by_idx = {p.get('index'): p for p in all_items if p.get('index') is not None}

    overrides = data.get('overrides') or {}
    raw_indices = data.get('indices')
    target_indices = []
    if isinstance(raw_indices, list) and raw_indices:
        seen = set()
        for raw_i in raw_indices:
            try:
                idx = int(raw_i)
            except (TypeError, ValueError):
                continue
            if idx in by_idx and idx not in seen:
                seen.add(idx)
                target_indices.append(idx)
    if not target_indices:
        target_indices = [
            p['index'] for p in all_items
            if p.get('index') is not None and not p.get('dismissed') and (p.get('issues') or float(p.get('confidence', 1.0)) < 0.8)
        ][:15]
    if not target_indices:
        target_indices = [p['index'] for p in all_items[:12] if p.get('index') is not None]

    target_indices = target_indices[:24]
    pos_by_idx = {p.get('index'): pos for pos, p in enumerate(all_items) if p.get('index') is not None}

    seg_lines = []
    item_map = {}
    for idx in target_indices:
        p = by_idx.get(idx)
        if not p:
            continue
        src = str(p.get('original') or p.get('source_text') or '')
        dst = str(overrides.get(str(idx)) if str(idx) in overrides else (p.get('translated_text') or p.get('text') or ''))
        item_map[idx] = ReviewItem(segment_id=str(idx), src=src, dst=dst)
        issues = ', '.join(str(x) for x in (p.get('issues') or [])) or '無標記異常'
        pos = pos_by_idx.get(idx)
        prev_hint = ''
        if pos is not None and pos > 0:
            prev_p = all_items[pos - 1]
            prev_hint = str(prev_p.get('translated_text') or prev_p.get('text') or '')[:120]
        seg_lines.append(
            f"[段落 #{idx}] 問題標記: {issues}\n"
            + (f"上文譯文: {prev_hint}\n" if prev_hint else '')
            + f"原文: {src}\n"
            + f"目前譯文: {dst}"
        )

    glossary_lines = [
        f"- {g.get('src') or g.get('source_term')} => {g.get('dst') or g.get('target_term')} ({g.get('category') or g.get('info') or ''})"
        for g in glossary[:60]
        if (g.get('src') or g.get('source_term')) and (g.get('dst') or g.get('target_term'))
    ]

    lang_label = {
        'zh-HK': '繁體中文（香港書面語風格）',
        'zh-TW': '繁體中文（台灣繁體風格）',
        'zh-CN': '簡體中文',
    }.get(output_language, '繁體中文（香港書面語風格）')

    system_prompt = (
        f'你是專業小說翻譯校對助手，請以{lang_label}協助譯者分析與修訂問題段落。\n'
        '請僅輸出合法 JSON 物件，格式如下：\n'
        '{\n'
        '  "reply": "簡明精準的分析或回答（繁體中文）",\n'
        '  "proposals": [\n'
        '    {\n'
        '      "segment_id": "段落數字ID",\n'
        '      "old": "必須從目前譯文一字不差擷取的待修改片段；若整句重寫請填完整目前譯文或留空",\n'
        '      "new": "修改後的譯文片段或整句",\n'
        '      "issue": "style|glossary|name|omission|grammar|punct",\n'
        '      "reason": "簡短修改理由"\n'
        '    }\n'
        '  ]\n'
        '}\n'
        '若僅需說明不需改字，proposals 請回傳 []；切勿捏造未提供的段落 ID。'
    )
    user_prompt = (
        f"## 相關術語表\n" + ('\n'.join(glossary_lines) or '（無）') + "\n\n"
        f"## 校對段落\n" + ('\n\n'.join(seg_lines) or '（無選定段落）') + "\n\n"
        f"## 譯者提問\n{question}"
    )

    messages = [{'role': 'system', 'content': system_prompt}]
    for turn in (data.get('history') or [])[-6:]:
        if not isinstance(turn, dict):
            continue
        r = str(turn.get('role') or '').strip().lower()
        c = str(turn.get('content') or '').strip()
        if r in ('user', 'assistant') and c:
            messages.append({'role': r, 'content': c[:1500]})
    messages.append({'role': 'user', 'content': user_prompt})

    try:
        client = _build_openai_client(api_key, base_url, max_concurrency=1, timeout=75.0)
        resp = client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=0.25,
            max_tokens=2000,
        )
        raw_content = str(resp.choices[0].message.content or '') if getattr(resp, 'choices', None) else ''
        usage_obj = getattr(resp, 'usage', None)
        usage = {
            'prompt_tokens': int(getattr(usage_obj, 'prompt_tokens', 0) or 0) if usage_obj else 0,
            'completion_tokens': int(getattr(usage_obj, 'completion_tokens', 0) or 0) if usage_obj else 0,
            'total_tokens': int(getattr(usage_obj, 'total_tokens', 0) or 0) if usage_obj else 0,
        }
    except Exception as exc:
        f_type, f_label = classify_failure_type('', str(exc))
        return jsonify({
            'status': 'error',
            'error': str(exc),
            'failure_type': f_type,
            'failure_label': f_label,
        }), 500

    cleaned = _strip_code_fences(raw_content)
    parsed = None
    try:
        parsed = json.loads(cleaned)
    except Exception:
        s_pos = cleaned.find('{')
        e_pos = cleaned.rfind('}')
        if s_pos != -1 and e_pos > s_pos:
            try:
                parsed = json.loads(cleaned[s_pos:e_pos + 1])
            except Exception:
                parsed = None

    if not isinstance(parsed, dict):
        return jsonify({
            'status': 'success',
            'reply': raw_content.strip(),
            'suggestions': [],
            'rejected': [],
            'usage': usage,
        })

    reply_text = str(parsed.get('reply') or parsed.get('reply_markdown') or '').strip()
    source_lang = (ctx.get('project') or {}).get('source_lang', 'ko')

    suggestions = []
    rejected = []
    for raw_p in (parsed.get('proposals') or []):
        if not isinstance(raw_p, dict):
            continue
        try:
            seg_idx = int(str(raw_p.get('segment_id') if raw_p.get('segment_id') is not None else raw_p.get('index')))
        except (TypeError, ValueError):
            continue
        item = item_map.get(seg_idx)
        if not item:
            continue
        old_frag = str(raw_p.get('old') or '')
        new_frag = str(raw_p.get('new') or '')
        if not new_frag.strip():
            continue
        if not old_frag or old_frag == item.dst:
            sugg_dst = new_frag
        elif old_frag in item.dst:
            sugg_dst = apply_fragment(item.dst, old_frag, new_frag)
        else:
            rejected.append({
                'index': seg_idx,
                'segment_id': str(seg_idx),
                'original_dst': item.dst,
                'suggested_dst': new_frag,
                'reason': str(raw_p.get('reason') or ''),
                'accepted': False,
                'failed': ['fragment_not_found'],
            })
            continue

        proposal = ReviewProposal(
            segment_id=str(seg_idx),
            dst=sugg_dst,
            issue=str(raw_p.get('issue') or 'style'),
            reason=str(raw_p.get('reason') or 'AI 校對助手修訂建議'),
        )
        gated = gate_proposal(
            proposal,
            item,
            glossary=glossary,
            source_lang=source_lang,
            target_lang=output_language,
        )
        if gated is None:
            continue
        gated['index'] = seg_idx
        if gated.get('accepted'):
            suggestions.append(gated)
        else:
            rejected.append(gated)

    if suggestions:
        with _get_report_persist_lock(task_id):
            with open(report_path, 'r', encoding='utf-8-sig') as f:
                report = json.load(f)
            ai_map = dict(report.get('ai_suggestions') or {})
            for s in suggestions:
                ai_map[str(s['index'])] = s
            report['ai_suggestions'] = ai_map
            _atomic_write_json(report_path, report)

    return jsonify({
        'status': 'success',
        'reply': reply_text,
        'suggestions': suggestions,
        'rejected': rejected,
        'usage': usage,
    })


# ==================== 批量替換 (Batch Replacement) ====================

_REPLACEMENT_JOBS = {}
_REPLACEMENT_JOBS_LOCK = threading.Lock()
_REPLACEMENT_JOB_TTL_SEC = 1800


def _purge_expired_replacement_jobs(now_ts: float = None):
    now = now_ts if now_ts is not None else time.time()
    expired_dirs = []
    with _REPLACEMENT_JOBS_LOCK:
        for jid in list(_REPLACEMENT_JOBS.keys()):
            job = _REPLACEMENT_JOBS[jid]
            if now - job.get('created_at', 0) > _REPLACEMENT_JOB_TTL_SEC:
                _REPLACEMENT_JOBS.pop(jid, None)
                if job.get('dir_path'):
                    expired_dirs.append(job['dir_path'])
    for d in expired_dirs:
        shutil.rmtree(d, ignore_errors=True)


def _clean_replacement_filename(raw_name: str, fallback: str = 'book.epub') -> str:
    base = Path(str(raw_name or fallback)).name
    cleaned = re.sub(r'^(?:\d{10,16}[_-]+)+', '', base).strip()
    return cleaned or fallback


@quality_bp.route('/api/replacement/parse-rules', methods=['POST'])
def parse_replacement_rules_route():
    """Parse pasted rules text or uploaded .txt / .json / .red rule files."""
    from quality.batch_replacement import parse_rule_file_bytes, parse_rule_text

    if 'file' in request.files and request.files['file'] and request.files['file'].filename:
        up = request.files['file']
        raw = up.read()
        try:
            rules, warnings = parse_rule_file_bytes(up.filename, raw)
        except ValueError as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 400
        return jsonify({
            'status': 'success',
            'rules': [r.to_dict() for r in rules],
            'warnings': warnings,
        })

    data = request.get_json(silent=True) or {}
    rules_text = data.get('rules_text')
    if rules_text is None:
        rules_text = request.form.get('rules_text', '')
    rules, warnings = parse_rule_text(str(rules_text or ''))
    return jsonify({
        'status': 'success',
        'rules': [r.to_dict() for r in rules],
        'warnings': warnings,
    })


@quality_bp.route('/api/replacement/projects', methods=['POST'])
def batch_replace_projects():
    """Preview (dry_run) or apply multi-rule batch replacements on existing translated projects."""
    from language.traditional_converter import is_rule_active_for_target_lang
    from quality.batch_replacement import coerce_rules, replace_file, summarize_results

    data = request.get_json(silent=True) or {}
    raw_ids = data.get('task_ids')
    if not isinstance(raw_ids, list) or not raw_ids:
        single_id = data.get('task_id')
        raw_ids = [single_id] if single_id else []
    task_ids = [str(tid).strip() for tid in raw_ids if str(tid or '').strip()]
    if not task_ids:
        return jsonify({'status': 'error', 'error': '缺少目標專案 ID'}), 400

    raw_rules = data.get('rules') or []
    rules = coerce_rules(raw_rules)
    if not rules:
        return jsonify({'status': 'error', 'error': '請至少新增一條有效替換規則'}), 400

    dry_run = bool(data.get('dry_run', True))
    user_uid = g.current_user['uid'] if g.current_user else None

    resolved_targets = []
    for tid in task_ids:
        ctx, err_resp = _authorize_and_locate_report(tid, user_uid=user_uid, flask_response=True)
        if err_resp is not None:
            return err_resp
        target_path = ctx.get('result_file')
        if not target_path or not os.path.exists(target_path):
            return jsonify({'status': 'error', 'error': f'找不到專案 {tid} 的已翻譯輸出檔案'}), 404
        proj = ctx.get('project') or {}
        meta = proj.get('meta') or {}
        task = ctx.get('task') or {}
        raw_display = (
            proj.get('original_filename')
            or proj.get('title')
            or meta.get('original_filename')
            or task.get('original_filename')
            or Path(target_path).name
        )
        display_name = _clean_replacement_filename(raw_display, Path(target_path).name)
        t_lang = proj.get('output_language') or proj.get('target_lang') or meta.get('output_language') or task.get('output_language') or 'zh-HK'
        resolved_targets.append((tid, ctx, target_path, display_name, t_lang))

    results = []
    rescanned_ids = []
    for tid, ctx, target_path, display_name, t_lang in resolved_targets:
        filtered_raw = [r for r in raw_rules if is_rule_active_for_target_lang(r, target_lang=t_lang)] if isinstance(raw_rules, list) else raw_rules
        proj_rules = coerce_rules(filtered_raw)
        res = replace_file(
            target_path,
            proj_rules,
            dry_run=dry_run,
            capture_occurrences=True,
            display_name=display_name,
        )
        results.append(res)
        if not dry_run and res.changed:
            # For TXT or missing original EPUB, update existing report paragraphs so rescan reflects the new text.
            rpath = ctx.get('report_path')
            can_reparse_epub = (
                (ctx.get('file_type') or '').lower() == 'epub'
                and ctx.get('file_path')
                and os.path.exists(ctx['file_path'])
                and zipfile.is_zipfile(ctx['file_path'])
                and zipfile.is_zipfile(target_path)
            )
            if rpath and os.path.exists(rpath) and not can_reparse_epub:
                from quality.batch_replacement import apply_rules as _apply_text_rules
                with _get_report_persist_lock(tid):
                    with open(rpath, 'r', encoding='utf-8') as rf:
                        prev_rep = json.load(rf)
                    for p in (prev_rep.get('all_paragraphs') or prev_rep.get('items') or []):
                        old_t = str(p.get('text') if p.get('text') is not None else (p.get('translated_text') or ''))
                        if old_t:
                            applied_t = _apply_text_rules(old_t, proj_rules, capture_occurrences=False)
                            if applied_t.replacement_count > 0:
                                p['text'] = applied_t.text
                                if 'translated_text' in p:
                                    p['translated_text'] = applied_t.text
                                p['edited'] = True
                    _atomic_write_json(rpath, prev_rep)

            _, rescan_err = _rescan_task_report(ctx, tid)
            if not rescan_err:
                rescanned_ids.append(tid)

    summary = summarize_results(results, rules)
    return jsonify({
        'status': 'success',
        'dry_run': dry_run,
        'rescanned_task_ids': rescanned_ids,
        **summary,
    })


@quality_bp.route('/api/replacement/files', methods=['POST'])
def batch_replace_uploaded_files():
    """Preview or apply batch replacements to uploaded EPUB/TXT files inside an isolated temp dir."""
    from quality.batch_replacement import coerce_rules, replace_file, summarize_results

    _purge_expired_replacement_jobs()
    uploaded = request.files.getlist('files') or request.files.getlist('files[]')
    if not uploaded:
        single = request.files.get('file')
        if single and single.filename:
            uploaded = [single]
    uploaded = [f for f in uploaded if f and f.filename]
    if not uploaded:
        return jsonify({'status': 'error', 'error': '請先選擇至少一個 EPUB 或 TXT 檔案'}), 400

    rules_raw = request.form.get('rules') or '[]'
    try:
        parsed_rules_json = json.loads(rules_raw)
    except Exception:
        return jsonify({'status': 'error', 'error': '替換規則格式錯誤'}), 400
    rules = coerce_rules(parsed_rules_json if isinstance(parsed_rules_json, list) else [])
    if not rules:
        return jsonify({'status': 'error', 'error': '請至少新增一條有效替換規則'}), 400

    dry_run = str(request.form.get('dry_run', 'true')).strip().lower() in ('1', 'true', 'yes')
    user_uid = g.current_user['uid'] if g.current_user else None

    tmp_dir = tempfile.mkdtemp(prefix='ktale_repl_')
    keep_tmp = False
    try:
        saved_items = []
        used_names = set()
        for idx, up in enumerate(uploaded):
            clean_name = _clean_replacement_filename(up.filename, f'book_{idx + 1}.epub')
            ext = Path(clean_name).suffix.lower()
            if ext not in ('.epub', '.txt'):
                return jsonify({'status': 'error', 'error': f'僅支援 .epub 與 .txt 檔案：{clean_name}'}), 400
            unique_name = clean_name
            if unique_name in used_names:
                stem = Path(clean_name).stem
                unique_name = f'{stem}_{idx + 1}{ext}'
            used_names.add(unique_name)
            dest = os.path.join(tmp_dir, unique_name)
            up.save(dest)
            saved_items.append((dest, unique_name))

        results = [
            replace_file(dest, rules, dry_run=dry_run, capture_occurrences=True, display_name=uname)
            for dest, uname in saved_items
        ]
        summary = summarize_results(results, rules)
        payload = {
            'status': 'success',
            'dry_run': dry_run,
            **summary,
        }

        if not dry_run:
            if len(saved_items) == 1:
                download_path, download_name = saved_items[0]
            else:
                download_name = 'replaced_books.zip'
                download_path = os.path.join(tmp_dir, download_name)
                with zipfile.ZipFile(download_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
                    for dest, uname in saved_items:
                        zf.write(dest, arcname=uname)

            job_id = uuid.uuid4().hex
            with _REPLACEMENT_JOBS_LOCK:
                _REPLACEMENT_JOBS[job_id] = {
                    'dir_path': tmp_dir,
                    'download_path': download_path,
                    'download_name': download_name,
                    'user_uid': user_uid,
                    'created_at': time.time(),
                }
            keep_tmp = True
            payload['job_id'] = job_id
            payload['download_name'] = download_name
            payload['download_url'] = f'/api/replacement/download/{job_id}'

        return jsonify(payload)
    finally:
        if not keep_tmp:
            shutil.rmtree(tmp_dir, ignore_errors=True)


@quality_bp.route('/api/replacement/download/<job_id>', methods=['GET'])
def download_replacement_job(job_id):
    """Download the processed output of a file replacement job and clean up its temp workspace."""
    _purge_expired_replacement_jobs()
    user_uid = g.current_user['uid'] if g.current_user else None

    with _REPLACEMENT_JOBS_LOCK:
        job = _REPLACEMENT_JOBS.get(job_id)
        if not job:
            return jsonify({'status': 'error', 'error': '下載工作已過期或不存在，請重新套用'}), 404
        owner = job.get('user_uid')
        if owner is not None:
            if not user_uid:
                return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
            if owner != user_uid:
                return jsonify({'status': 'error', 'error': '無權訪問該下載檔案'}), 403
        _REPLACEMENT_JOBS.pop(job_id, None)

    download_path = job['download_path']
    download_name = job['download_name']
    dir_path = job['dir_path']
    if not os.path.exists(download_path):
        shutil.rmtree(dir_path, ignore_errors=True)
        return jsonify({'status': 'error', 'error': '輸出檔案不存在'}), 404

    @after_this_request
    def _cleanup_job_dir(response):
        shutil.rmtree(dir_path, ignore_errors=True)
        return response

    return send_file(download_path, as_attachment=True, download_name=download_name)


# ==================== 譯後替換設定與中文補標點修復 ====================


@quality_bp.route('/api/post-replace/config', methods=['GET', 'PUT'])
def post_replace_config_route():
    """Get or persist user-editable post-translation replacement rules & defaults."""
    from language.traditional_converter import (
        get_default_simplified_rule_specs,
        get_default_traditional_rule_specs,
        resolve_post_replace_config,
        sanitize_post_replace_config,
    )
    from quality.punctuation_fixer import get_punctuation_rule_specs

    user_uid = g.current_user['uid'] if g.current_user else None

    if request.method == 'GET':
        default_rules = get_default_traditional_rule_specs()
        simplified_default_rules = get_default_simplified_rule_specs()
        cfg = resolve_post_replace_config(user_uid=user_uid)
        if cfg.get('rules') is None:
            cfg = {**cfg, 'rules': default_rules}
        return jsonify({
            'status': 'success',
            'authenticated': bool(user_uid),
            'default_rules': default_rules,
            'simplified_default_rules': simplified_default_rules,
            'punctuation_rules': get_punctuation_rule_specs(),
            'config': cfg,
        })

    if not user_uid:
        return jsonify({'status': 'error', 'error': '請先登入以保存永久譯後替換設定'}), 401

    data = request.get_json(silent=True) or {}
    cfg = sanitize_post_replace_config(data.get('config', data))
    db.set_settings(user_uid, {'post_replace_config': cfg})
    return jsonify({'status': 'success', 'config': cfg})


@quality_bp.route('/api/post-replace/punctuation-fix', methods=['POST'])
def post_replace_punctuation_fix_route():
    """Preview or apply Chinese spacing & missing-punctuation fixer on projects or uploaded files."""
    from quality.punctuation_fixer import fix_file_punctuation, summarize_punctuation_results

    user_uid = g.current_user['uid'] if g.current_user else None

    if request.is_json:
        data = request.get_json(silent=True) or {}
        raw_ids = data.get('task_ids')
        if not isinstance(raw_ids, list) or not raw_ids:
            single_id = data.get('task_id')
            raw_ids = [single_id] if single_id else []
        task_ids = [str(tid).strip() for tid in raw_ids if str(tid or '').strip()]
        if not task_ids:
            return jsonify({'status': 'error', 'error': '缺少目標專案 ID'}), 400
        dry_run = bool(data.get('dry_run', True))
        enabled_ids = data.get('enabled_rule_ids')
        if isinstance(enabled_ids, list):
            enabled_ids = [str(x).strip() for x in enabled_ids if str(x or '').strip()]
        else:
            enabled_ids = None

        resolved_targets = []
        for tid in task_ids:
            ctx, err_resp = _authorize_and_locate_report(tid, user_uid=user_uid, flask_response=True)
            if err_resp is not None:
                return err_resp
            target_path = ctx.get('result_file')
            if not target_path or not os.path.exists(target_path):
                return jsonify({'status': 'error', 'error': f'找不到專案 {tid} 的已翻譯輸出檔案'}), 404
            proj = ctx.get('project') or {}
            meta = proj.get('meta') or {}
            task = ctx.get('task') or {}
            raw_display = (
                proj.get('original_filename')
                or proj.get('title')
                or meta.get('original_filename')
                or task.get('original_filename')
                or Path(target_path).name
            )
            display_name = _clean_replacement_filename(raw_display, Path(target_path).name)
            resolved_targets.append((tid, ctx, target_path, display_name))

        results = []
        rescanned_ids = []
        for tid, ctx, target_path, display_name in resolved_targets:
            res = fix_file_punctuation(
                target_path,
                dry_run=dry_run,
                capture_occurrences=True,
                display_name=display_name,
                enabled_rule_ids=enabled_ids,
            )
            results.append(res)
            if not dry_run and res.changed:
                rpath = ctx.get('report_path')
                can_reparse_epub = (
                    (ctx.get('file_type') or '').lower() == 'epub'
                    and ctx.get('file_path')
                    and os.path.exists(ctx['file_path'])
                    and zipfile.is_zipfile(ctx['file_path'])
                    and zipfile.is_zipfile(target_path)
                )
                if rpath and os.path.exists(rpath) and not can_reparse_epub:
                    from quality.punctuation_fixer import fix_chinese_spacing_and_punctuation
                    with _get_report_persist_lock(tid):
                        with open(rpath, 'r', encoding='utf-8') as rf:
                            prev_rep = json.load(rf)
                        for p in (prev_rep.get('all_paragraphs') or prev_rep.get('items') or []):
                            old_t = str(p.get('text') if p.get('text') is not None else (p.get('translated_text') or ''))
                            if old_t:
                                new_t, atomic = fix_chinese_spacing_and_punctuation(old_t, enabled_rule_ids=enabled_ids)
                                if atomic and new_t != old_t:
                                    p['text'] = new_t
                                    if 'translated_text' in p:
                                        p['translated_text'] = new_t
                                    p['edited'] = True
                        _atomic_write_json(rpath, prev_rep)
                _, rescan_err = _rescan_task_report(ctx, tid)
                if not rescan_err:
                    rescanned_ids.append(tid)

        summary = summarize_punctuation_results(results)
        return jsonify({
            'status': 'success',
            'dry_run': dry_run,
            'rescanned_task_ids': rescanned_ids,
            **summary,
        })

    _purge_expired_replacement_jobs()
    uploaded = request.files.getlist('files') or request.files.getlist('files[]')
    if not uploaded:
        single = request.files.get('file')
        if single and single.filename:
            uploaded = [single]
    uploaded = [f for f in uploaded if f and f.filename]
    if not uploaded:
        return jsonify({'status': 'error', 'error': '請先選擇至少一個 EPUB 或 TXT 檔案'}), 400

    enabled_ids_raw = request.form.get('enabled_rule_ids')
    enabled_ids = None
    if enabled_ids_raw:
        try:
            parsed = json.loads(enabled_ids_raw)
            if isinstance(parsed, list):
                enabled_ids = [str(x).strip() for x in parsed if str(x or '').strip()]
        except Exception:
            enabled_ids = None
    dry_run = str(request.form.get('dry_run', 'true')).strip().lower() in ('1', 'true', 'yes')

    tmp_dir = tempfile.mkdtemp(prefix='ktale_punc_')
    keep_tmp = False
    try:
        saved_items = []
        used_names = set()
        for idx, up in enumerate(uploaded):
            clean_name = _clean_replacement_filename(up.filename, f'book_{idx + 1}.epub')
            ext = Path(clean_name).suffix.lower()
            if ext not in ('.epub', '.txt'):
                return jsonify({'status': 'error', 'error': f'僅支援 .epub 與 .txt 檔案：{clean_name}'}), 400
            unique_name = clean_name
            if unique_name in used_names:
                stem = Path(clean_name).stem
                unique_name = f'{stem}_{idx + 1}{ext}'
            used_names.add(unique_name)
            dest = os.path.join(tmp_dir, unique_name)
            up.save(dest)
            saved_items.append((dest, unique_name))

        results = [
            fix_file_punctuation(
                dest,
                dry_run=dry_run,
                capture_occurrences=True,
                display_name=uname,
                enabled_rule_ids=enabled_ids,
            )
            for dest, uname in saved_items
        ]
        summary = summarize_punctuation_results(results)
        payload = {'status': 'success', 'dry_run': dry_run, **summary}

        if not dry_run:
            if len(saved_items) == 1:
                download_path, download_name = saved_items[0]
            else:
                download_name = 'punctuation_fixed_books.zip'
                download_path = os.path.join(tmp_dir, download_name)
                with zipfile.ZipFile(download_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
                    for dest, uname in saved_items:
                        zf.write(dest, arcname=uname)
            job_id = uuid.uuid4().hex
            with _REPLACEMENT_JOBS_LOCK:
                _REPLACEMENT_JOBS[job_id] = {
                    'dir_path': tmp_dir,
                    'download_path': download_path,
                    'download_name': download_name,
                    'user_uid': user_uid,
                    'created_at': time.time(),
                }
            keep_tmp = True
            payload['job_id'] = job_id
            payload['download_name'] = download_name
            payload['download_url'] = f'/api/replacement/download/{job_id}'

        return jsonify(payload)
    finally:
        if not keep_tmp:
            shutil.rmtree(tmp_dir, ignore_errors=True)


@quality_bp.route('/api/post-replace/punctuation-report', methods=['POST'])
def post_replace_punctuation_report_route():
    """Render and download a self-contained HTML before/after diff report from punctuation fix results."""
    from flask import Response
    from quality.punctuation_fixer import generate_punctuation_html_report

    data = request.get_json(silent=True) or {}
    summary = data.get('summary') if isinstance(data.get('summary'), dict) else data
    title = str(data.get('title') or 'KTale 中文空格與標點修復對比報告').strip()
    html_text = generate_punctuation_html_report(summary, title=title)
    return Response(
        html_text,
        mimetype='text/html; charset=utf-8',
        headers={'Content-Disposition': 'attachment; filename="punctuation_fix_report.html"'},
    )


@quality_bp.route('/api/post-replace/restore-quotes', methods=['POST'])
def post_replace_restore_quotes_route():
    """Compare Korean original EPUB/TXT against Chinese translation to restore dropped dialogue quotes."""
    from language.traditional_converter import normalize_output_language
    from quality.quote_restorer import (
        restore_pair_dialogue_quote,
        restore_quotes_between_files,
        summarize_quote_results,
    )

    user_uid = g.current_user['uid'] if g.current_user else None

    if request.is_json:
        data = request.get_json(silent=True) or {}
        raw_ids = data.get('task_ids')
        if not isinstance(raw_ids, list) or not raw_ids:
            single_id = data.get('task_id')
            raw_ids = [single_id] if single_id else []
        task_ids = [str(tid).strip() for tid in raw_ids if str(tid or '').strip()]
        if not task_ids:
            return jsonify({'status': 'error', 'error': '缺少目標專案 ID'}), 400
        dry_run = bool(data.get('dry_run', True))
        req_style = str(data.get('quote_style') or 'auto').strip().lower()

        resolved_targets = []
        for tid in task_ids:
            ctx, err_resp = _authorize_and_locate_report(tid, user_uid=user_uid, flask_response=True)
            if err_resp is not None:
                return err_resp
            ko_path = ctx.get('file_path')
            zh_path = ctx.get('result_file')
            if not zh_path or not os.path.exists(zh_path):
                return jsonify({'status': 'error', 'error': f'找不到專案 {tid} 的已翻譯輸出檔案'}), 404
            proj = ctx.get('project') or {}
            meta = proj.get('meta') or {}
            task = ctx.get('task') or {}
            raw_display = (
                proj.get('original_filename')
                or proj.get('title')
                or meta.get('original_filename')
                or task.get('original_filename')
                or Path(zh_path).name
            )
            display_name = _clean_replacement_filename(raw_display, Path(zh_path).name)
            if not ko_path or not os.path.exists(ko_path):
                return jsonify({
                    'status': 'error',
                    'error': f'找不到「{display_name}」的原始韓文來源檔，請改用本機上傳「韓文原檔 + 中文譯檔」配對處理',
                }), 400
            if req_style in ('traditional', 'simplified'):
                resolved_style = req_style
            else:
                out_lang = proj.get('output_language') or task.get('output_language') or meta.get('output_language') or 'zh-HK'
                resolved_style = 'simplified' if normalize_output_language(out_lang) == 'simplified' else 'traditional'
            resolved_targets.append((tid, ctx, ko_path, zh_path, display_name, resolved_style))

        results = []
        rescanned_ids = []
        bg_rescan_targets = []
        for tid, ctx, ko_path, zh_path, display_name, resolved_style in resolved_targets:
            res = restore_quotes_between_files(
                ko_path,
                zh_path,
                dry_run=dry_run,
                quote_style=resolved_style,
                display_name=display_name,
            )
            results.append(res)
            if not dry_run and res.changed:
                rpath = ctx.get('report_path')
                can_reparse_epub = (
                    (ctx.get('file_type') or '').lower() == 'epub'
                    and zipfile.is_zipfile(ko_path)
                    and zipfile.is_zipfile(zh_path)
                )
                if rpath and os.path.exists(rpath) and not can_reparse_epub:
                    with _get_report_persist_lock(tid):
                        with open(rpath, 'r', encoding='utf-8') as rf:
                            prev_rep = json.load(rf)
                        for p in (prev_rep.get('all_paragraphs') or prev_rep.get('items') or []):
                            old_t = str(p.get('text') if p.get('text') is not None else (p.get('translated_text') or ''))
                            src_t = str(p.get('original') or p.get('source') or p.get('src') or p.get('ko_text') or '')
                            if old_t and src_t:
                                new_t, matched_q = restore_pair_dialogue_quote(src_t, old_t, quote_style=resolved_style)
                                if matched_q and new_t != old_t:
                                    p['text'] = new_t
                                    if 'translated_text' in p:
                                        p['translated_text'] = new_t
                                    p['edited'] = True
                        _atomic_write_json(rpath, prev_rep)
                bg_rescan_targets.append((ctx, tid))

        if bg_rescan_targets:
            from flask import current_app
            if current_app.config.get('TESTING'):
                for ctx, tid in bg_rescan_targets:
                    _, rescan_err = _rescan_task_report(ctx, tid)
                    if not rescan_err:
                        rescanned_ids.append(tid)
            else:
                def _bg_rescan_all(items_list):
                    for r_ctx, r_tid in items_list:
                        try:
                            _rescan_task_report(r_ctx, r_tid)
                        except Exception:
                            pass

                threading.Thread(target=_bg_rescan_all, args=(list(bg_rescan_targets),), daemon=True).start()
                rescanned_ids = [r_tid for _, r_tid in bg_rescan_targets]

        summary = summarize_quote_results(results)
        return jsonify({
            'status': 'success',
            'dry_run': dry_run,
            'rescanned_task_ids': rescanned_ids,
            **summary,
        })

    _purge_expired_replacement_jobs()
    ko_uploaded = request.files.getlist('ko_files') or request.files.getlist('ko_files[]')
    if not ko_uploaded:
        single_ko = request.files.get('ko_file')
        if single_ko and single_ko.filename:
            ko_uploaded = [single_ko]
    zh_uploaded = request.files.getlist('zh_files') or request.files.getlist('zh_files[]')
    if not zh_uploaded:
        single_zh = request.files.get('zh_file')
        if single_zh and single_zh.filename:
            zh_uploaded = [single_zh]
    ko_uploaded = [f for f in ko_uploaded if f and f.filename]
    zh_uploaded = [f for f in zh_uploaded if f and f.filename]

    if not ko_uploaded or not zh_uploaded:
        return jsonify({'status': 'error', 'error': '請同時上傳韓文原檔（EPUB/TXT）與對應的中文譯檔（EPUB/TXT）'}), 400
    if len(ko_uploaded) != len(zh_uploaded):
        return jsonify({
            'status': 'error',
            'error': f'韓文原檔（{len(ko_uploaded)} 個）與中文譯檔（{len(zh_uploaded)} 個）數量必須一致並按順序配對',
        }), 400

    dry_run = str(request.form.get('dry_run', 'true')).strip().lower() in ('1', 'true', 'yes')
    req_style = str(request.form.get('quote_style') or 'traditional').strip().lower()
    quote_style = 'simplified' if req_style == 'simplified' else 'traditional'

    tmp_dir = tempfile.mkdtemp(prefix='ktale_qrest_')
    ko_dir = os.path.join(tmp_dir, 'ko')
    zh_dir = os.path.join(tmp_dir, 'zh')
    os.makedirs(ko_dir, exist_ok=True)
    os.makedirs(zh_dir, exist_ok=True)
    keep_tmp = False
    try:
        pairs = []
        used_zh_names = set()
        for idx, (ko_up, zh_up) in enumerate(zip(ko_uploaded, zh_uploaded)):
            ko_name = _clean_replacement_filename(ko_up.filename, f'ko_{idx + 1}.epub')
            zh_name = _clean_replacement_filename(zh_up.filename, f'zh_{idx + 1}.epub')
            ko_ext = Path(ko_name).suffix.lower()
            zh_ext = Path(zh_name).suffix.lower()
            if ko_ext not in ('.epub', '.txt') or zh_ext not in ('.epub', '.txt'):
                return jsonify({'status': 'error', 'error': f'僅支援 .epub 與 .txt 檔案：{ko_name} / {zh_name}'}), 400
            unique_zh = zh_name
            if unique_zh in used_zh_names:
                unique_zh = f'{Path(zh_name).stem}_{idx + 1}{zh_ext}'
            used_zh_names.add(unique_zh)
            ko_dest = os.path.join(ko_dir, f'{idx + 1}_{ko_name}')
            zh_dest = os.path.join(zh_dir, unique_zh)
            ko_up.save(ko_dest)
            zh_up.save(zh_dest)
            pairs.append((ko_dest, zh_dest, unique_zh))

        results = [
            restore_quotes_between_files(
                ko_dest,
                zh_dest,
                dry_run=dry_run,
                quote_style=quote_style,
                display_name=zh_uname,
            )
            for ko_dest, zh_dest, zh_uname in pairs
        ]
        summary = summarize_quote_results(results)
        payload = {'status': 'success', 'dry_run': dry_run, **summary}

        if not dry_run:
            if len(pairs) == 1:
                download_path = pairs[0][1]
                download_name = pairs[0][2]
            else:
                download_name = 'quotes_restored_books.zip'
                download_path = os.path.join(tmp_dir, download_name)
                with zipfile.ZipFile(download_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
                    for _, zh_dest, zh_uname in pairs:
                        zf.write(zh_dest, arcname=zh_uname)
            job_id = uuid.uuid4().hex
            with _REPLACEMENT_JOBS_LOCK:
                _REPLACEMENT_JOBS[job_id] = {
                    'dir_path': tmp_dir,
                    'download_path': download_path,
                    'download_name': download_name,
                    'user_uid': user_uid,
                    'created_at': time.time(),
                }
            keep_tmp = True
            payload['job_id'] = job_id
            payload['download_name'] = download_name
            payload['download_url'] = f'/api/replacement/download/{job_id}'

        return jsonify(payload)
    finally:
        if not keep_tmp:
            shutil.rmtree(tmp_dir, ignore_errors=True)
