"""API blueprint for AI Reading, Character Relation Graph & Rename Discussion Assistant."""
import json
import os
import zipfile

from flask import Blueprint, g, jsonify, request

import db
from app_state import (
    _build_openai_client,
    _resolve_existing_report_path,
    _resolve_llm_config,
    _resolve_server_upload_path,
    rate_limit,
)
from language.traditional_converter import normalize_output_language
from quality.batch_replacement import ReplacementRule, apply_rules as apply_text_rules, replace_file, summarize_results
from quality.reading_assistant import gather_series_context, run_reading_assistant, validate_proposal_replacement_text

assistant_bp = Blueprint('assistant_bp', __name__)


def _check_owned_projects(project_ids, user_uid):
    """Return owned, readable project IDs plus any unauthorized/missing error tuple."""
    clean_ids = []
    seen = set()
    for raw in (project_ids or []):
        pid = str(raw or '').strip()
        if pid and pid not in seen:
            seen.add(pid)
            clean_ids.append(pid)

    if not clean_ids:
        return None, (jsonify({'status': 'error', 'error': '請先選擇至少一個專案或書卷'}), 400)

    if user_uid:
        for pid in clean_ids:
            ownership = db.check_project_ownership(pid, user_uid)
            if ownership == 'not_found':
                return None, (jsonify({'status': 'error', 'error': f'找不到專案: {pid}'}), 404)
            if ownership != 'ok':
                return None, (jsonify({'status': 'error', 'error': '無權存取此專案'}), 403)
    return clean_ids, None


@assistant_bp.route('/api/assistant/chat', methods=['POST'])
@rate_limit
def assistant_chat():
    """Discuss series plot/characters, build relation graphs, track title evolution, and emit rename cards."""
    data = request.get_json(silent=True) or {}
    user_uid = g.current_user['uid'] if g.current_user else None

    project_ids = data.get('project_ids')
    if not project_ids and data.get('project_id'):
        project_ids = [data.get('project_id')]
    clean_ids, err_resp = _check_owned_projects(project_ids, user_uid)
    if err_resp is not None:
        return err_resp

    mode = str(data.get('mode') or 'chat').strip().lower()
    if mode not in ('chat', 'relations', 'evolution', 'rename_audit'):
        mode = 'chat'

    default_questions = {
        'relations': '請依所選書卷與術語表，整理主要角色關係圖並摘要核心人物關係。',
        'evolution': '請檢查主要角色在各卷或不同情境中的稱謂／譯名演變，並標註是否有突然不一致的稱謂。',
        'rename_audit': '請掃描目前術語表與節選，找出值得統一或優化的譯名，產出改名建議卡。',
    }
    message = str(data.get('message') or '').strip() or default_questions.get(mode, '')
    if not message:
        return jsonify({'status': 'error', 'error': '請輸入想詢問或討論的內容'}), 400

    api_key, base_url, model = _resolve_llm_config(data, user_uid=user_uid, role='review')
    if not api_key:
        msg = 'API key required in guest mode' if not user_uid else '缺少 API Key 或設定'
        return jsonify({'status': 'error', 'error': msg}), 400

    output_language = normalize_output_language(data.get('output_language') or 'zh-HK')
    focus_terms = data.get('focus_terms') if isinstance(data.get('focus_terms'), list) else None
    extra_glossary = data.get('glossary') if isinstance(data.get('glossary'), list) else None
    history = data.get('history') if isinstance(data.get('history'), list) else []

    series_ctx = gather_series_context(
        user_uid=user_uid,
        project_ids=clean_ids,
        query=message,
        focus_terms=focus_terms,
        extra_glossary=extra_glossary,
    )
    if not series_ctx.get('volumes') and user_uid:
        return jsonify({'status': 'error', 'error': '找不到可用書卷資料'}), 404

    client = _build_openai_client(api_key, base_url, timeout=90.0)
    try:
        result = run_reading_assistant(
            client=client,
            model=model,
            user_message=message,
            series_ctx=series_ctx,
            history=history,
            output_language=output_language,
            mode=mode,
        )
    except Exception as exc:
        return jsonify({'status': 'error', 'error': f'AI 助手呼叫失敗: {exc}'}), 502

    return jsonify({
        'status': 'success',
        'mode': mode,
        'volumes': series_ctx.get('volumes', []),
        'consistency_hints': series_ctx.get('consistency_hints', []),
        'reply_markdown': result.get('reply_markdown', ''),
        'relations': result.get('relations', []),
        'title_evolution': result.get('title_evolution', []),
        'proposals': result.get('proposals', []),
        'usage': result.get('usage', {}),
        **_persist_assistant_chat_turn(
            user_uid=user_uid,
            session_id=data.get('session_id'),
            save_history=bool(data.get('save_history', True)),
            project_ids=clean_ids,
            series_ctx=series_ctx,
            mode=mode,
            user_message=message,
            reply_markdown=result.get('reply_markdown', ''),
            relations=result.get('relations', []),
            title_evolution=result.get('title_evolution', []),
            proposals=result.get('proposals', []),
            consistency_hints=series_ctx.get('consistency_hints', []),
            client_history=history,
        ),
    })


def _build_session_title(series_ctx, user_message, mode):
    vols = series_ctx.get('volumes') or []
    first_title = ''
    if vols:
        v0 = vols[0] or {}
        first_title = str(v0.get('series_name') or v0.get('title') or '').strip()
    if len(vols) > 1 and first_title:
        scope_label = f'{first_title}（{len(vols)}卷）'
    elif first_title:
        scope_label = first_title
    else:
        scope_label = f'書卷（{len(vols)}）' if vols else 'AI 閱讀討論'
    mode_labels = {
        'relations': '角色關係圖',
        'evolution': '跨卷稱謂演變',
        'rename_audit': '改名一致檢查',
    }
    snippet = mode_labels.get(mode) or str(user_message or '').strip().replace('\n', ' ')[:24]
    return f'{scope_label} · {snippet}' if snippet else scope_label


def _persist_assistant_chat_turn(
    user_uid,
    session_id,
    save_history,
    project_ids,
    series_ctx,
    mode,
    user_message,
    reply_markdown,
    relations,
    title_evolution,
    proposals,
    consistency_hints,
    client_history,
):
    if not user_uid or not save_history:
        return {}
    sid = str(session_id or '').strip() or None
    existing = db.get_assistant_session(sid, user_uid) if sid else None

    base_history = list(existing.get('history') or []) if existing else [
        {'role': str(t.get('role') or 'user'), 'content': str(t.get('content') or '')}
        for t in (client_history or [])
        if isinstance(t, dict) and str(t.get('content') or '').strip()
    ]
    base_history.append({'role': 'user', 'content': user_message, 'mode': mode})
    base_history.append({
        'role': 'assistant',
        'content': reply_markdown or '已完成分析，請查看角色關係圖、稱謂演變與改名建議卡。',
        'mode': mode,
    })

    merged_relations = relations if relations else (existing.get('relations') if existing else [])
    merged_evolution = title_evolution if title_evolution else (existing.get('title_evolution') if existing else [])
    merged_proposals = proposals if proposals else (existing.get('proposals') if existing else [])
    merged_hints = consistency_hints if consistency_hints is not None else (existing.get('consistency_hints') if existing else [])

    title = (existing.get('title') if existing else '') or _build_session_title(series_ctx, user_message, mode)
    saved = db.save_assistant_session(
        user_uid=user_uid,
        project_ids=project_ids,
        title=title,
        history=base_history,
        relations=merged_relations,
        title_evolution=merged_evolution,
        proposals=merged_proposals,
        consistency_hints=merged_hints,
        session_id=existing['id'] if existing else sid,
    )
    return {
        'session_id': saved['id'],
        'session_title': saved['title'],
        'session_updated_at': saved['updated_at'],
    }


@assistant_bp.route('/api/assistant/history', methods=['GET', 'POST'])
def assistant_history_collection():
    """List or save AI reading assistant sessions for the authenticated user."""
    user_uid = g.current_user['uid'] if g.current_user else None
    if not user_uid:
        if request.method == 'GET':
            return jsonify({'status': 'success', 'sessions': [], 'guest_only': True})
        return jsonify({'status': 'success', 'session': None, 'guest_only': True})

    if request.method == 'GET':
        raw_pids = str(request.args.get('project_ids') or '').strip()
        project_ids = [p.strip() for p in raw_pids.split(',') if p.strip()] if raw_pids else None
        limit = request.args.get('limit', 50, type=int)
        sessions = db.list_assistant_sessions(user_uid, project_ids=project_ids, limit=limit)
        latest = None
        if str(request.args.get('include_latest') or '').strip() in ('1', 'true', 'yes') and sessions:
            latest = db.get_assistant_session(sessions[0]['id'], user_uid)
        return jsonify({
            'status': 'success',
            'sessions': sessions,
            'latest_session': latest,
        })

    data = request.get_json(silent=True) or {}
    project_ids = data.get('project_ids') or []
    clean_ids, err_resp = _check_owned_projects(project_ids, user_uid)
    if err_resp is not None:
        return err_resp

    saved = db.save_assistant_session(
        user_uid=user_uid,
        project_ids=clean_ids,
        title=str(data.get('title') or '').strip(),
        history=data.get('history') if isinstance(data.get('history'), list) else None,
        relations=data.get('relations') if isinstance(data.get('relations'), list) else None,
        title_evolution=data.get('title_evolution') if isinstance(data.get('title_evolution'), list) else None,
        proposals=data.get('proposals') if isinstance(data.get('proposals'), list) else None,
        consistency_hints=data.get('consistency_hints') if isinstance(data.get('consistency_hints'), list) else None,
        session_id=data.get('session_id'),
    )
    return jsonify({'status': 'success', 'session': saved})


@assistant_bp.route('/api/assistant/history/<session_id>', methods=['GET', 'DELETE'])
def assistant_history_item(session_id):
    """Fetch or delete a specific saved AI reading assistant session."""
    user_uid = g.current_user['uid'] if g.current_user else None
    if not user_uid:
        return jsonify({'status': 'error', 'error': '訪客模式僅儲存在本機瀏覽器'}), 401

    if request.method == 'GET':
        session = db.get_assistant_session(session_id, user_uid)
        if not session:
            return jsonify({'status': 'error', 'error': '找不到該討論紀錄'}), 404
        return jsonify({'status': 'success', 'session': session})

    deleted = db.delete_assistant_session(session_id, user_uid)
    if not deleted:
        return jsonify({'status': 'error', 'error': '找不到該討論紀錄或無權刪除'}), 404
    return jsonify({'status': 'success', 'deleted_id': session_id})


@assistant_bp.route('/api/assistant/apply-proposal', methods=['POST'])
def assistant_apply_proposal():
    """Apply a rename proposal card to SQLite glossary and/or 0-Token batch file replacement."""
    from routes.quality_bp import (
        _authorize_and_locate_report,
        _get_report_persist_lock,
        _rescan_task_report,
        _atomic_write_json,
    )

    data = request.get_json(silent=True) or {}
    user_uid = g.current_user['uid'] if g.current_user else None

    project_ids = data.get('project_ids')
    if not project_ids and data.get('project_id'):
        project_ids = [data.get('project_id')]
    clean_ids, err_resp = _check_owned_projects(project_ids, user_uid)
    if err_resp is not None:
        return err_resp

    source_term = str(data.get('source') or '').strip()
    old_dst = str(data.get('old_dst') or '').strip()
    new_dst = str(data.get('new_dst') or '').strip()
    category = str(data.get('category') or '人名').strip()
    apply_glossary = bool(data.get('apply_glossary', True))
    apply_replacement = bool(data.get('apply_replacement', False))
    dry_run = bool(data.get('dry_run', False))

    if not new_dst:
        return jsonify({'status': 'error', 'error': '缺少建議新譯名 (new_dst)'}), 400
    if not apply_glossary and not apply_replacement:
        return jsonify({'status': 'error', 'error': '請至少選擇套用至術語表或全文替換'}), 400
    if apply_replacement:
        unsafe_msg = validate_proposal_replacement_text(new_dst, old_dst=old_dst)
        if unsafe_msg:
            return jsonify({'status': 'error', 'error': unsafe_msg}), 400

    glossary_updated = []
    if apply_glossary and not dry_run and user_uid:
        for pid in clean_ids:
            rows = db.get_glossary(user_uid, pid)
            entries = db.to_translator_glossary(rows)
            changed = False
            for entry in entries:
                src_match = source_term and str(entry.get('src') or '').strip() == source_term
                dst_match = old_dst and str(entry.get('dst') or '').strip() == old_dst
                if src_match or (not source_term and dst_match):
                    if entry.get('dst') != new_dst:
                        entry['original_translation'] = entry.get('dst') or ''
                        entry['dst'] = new_dst
                        entry['approved'] = True
                        changed = True
            if not changed and source_term:
                entries.append({
                    'src': source_term,
                    'dst': new_dst,
                    'category': category,
                    'info': category,
                    'frequency': 1,
                    'approved': True,
                    'review_action': 'edited',
                    'review_reason': 'AI 閱讀助手改名建議套用',
                })
                changed = True
            if changed:
                db.save_glossary(user_uid, pid, entries, replace=True)
                glossary_updated.append(pid)

    replacement_summary = {
        'total_files': 0,
        'changed_files': 0,
        'total_replacements': 0,
        'files': [],
        'rescanned_task_ids': [],
    }
    if apply_replacement:
        if not old_dst or old_dst == new_dst:
            return jsonify({'status': 'error', 'error': '全文替換需要有效的舊譯名 (old_dst) 且不可與新譯名相同'}), 400

        rules = [ReplacementRule(src=old_dst, dst=new_dst, regex=False, case_sensitive=True)]
        file_results = []
        rescanned_ids = []
        for pid in clean_ids:
            ctx, _ = _authorize_and_locate_report(pid, user_uid=user_uid, flask_response=False)
            if not ctx:
                continue
            target_path = ctx.get('result_file') or ctx.get('output_path')
            if not target_path or not os.path.exists(target_path):
                proj = ctx.get('project') or {}
                meta = proj.get('meta') or {}
                target_path = _resolve_server_upload_path(
                    proj.get('result_file') or proj.get('output_path') or meta.get('result_file') or meta.get('output_path') or meta.get('translated_file_path')
                )
            if not target_path or not os.path.exists(target_path):
                continue

            proj = ctx.get('project') or {}
            display_name = str(proj.get('title') or proj.get('original_filename') or os.path.basename(target_path))
            res = replace_file(
                target_path,
                rules,
                dry_run=dry_run,
                capture_occurrences=True,
                display_name=display_name,
            )
            file_results.append(res)

            if not dry_run and res.changed:
                rpath = ctx.get('report_path') or _resolve_existing_report_path(pid)
                can_reparse_epub = (
                    (ctx.get('file_type') or '').lower() == 'epub'
                    and ctx.get('file_path')
                    and os.path.exists(ctx['file_path'])
                    and zipfile.is_zipfile(ctx['file_path'])
                    and zipfile.is_zipfile(target_path)
                )
                if rpath and os.path.exists(rpath) and not can_reparse_epub:
                    with _get_report_persist_lock(pid):
                        with open(rpath, 'r', encoding='utf-8-sig') as rf:
                            prev_rep = json.load(rf)
                        for p in (prev_rep.get('all_paragraphs') or prev_rep.get('items') or []):
                            old_t = str(p.get('text') if p.get('text') is not None else (p.get('translated_text') or ''))
                            if old_t:
                                applied_t = apply_text_rules(old_t, rules, capture_occurrences=False)
                                if applied_t.replacement_count > 0:
                                    p['text'] = applied_t.text
                                    if 'translated_text' in p:
                                        p['translated_text'] = applied_t.text
                                    p['edited'] = True
                        _atomic_write_json(rpath, prev_rep)

                _, rescan_err = _rescan_task_report(ctx, pid)
                if not rescan_err:
                    rescanned_ids.append(pid)

        summary = summarize_results(file_results, rules)
        replacement_summary = {
            **summary,
            'rescanned_task_ids': rescanned_ids,
        }

    if not dry_run and user_uid and data.get('session_id'):
        sess = db.get_assistant_session(str(data.get('session_id')), user_uid)
        if sess and isinstance(sess.get('proposals'), list):
            p_idx = data.get('proposal_idx')
            updated_props = []
            applied_note = (
                f"已套用：更新 {len(glossary_updated)} 卷術語表、替換 {replacement_summary.get('changed_files', 0)} 本譯文共 {replacement_summary.get('total_replacements', 0)} 處"
                if apply_replacement
                else f"已更新 {len(glossary_updated)} 卷術語表為「{new_dst}」"
            )
            for idx_i, prop in enumerate(sess['proposals']):
                if isinstance(prop, dict) and (
                    (p_idx is not None and idx_i == int(p_idx))
                    or (p_idx is None and str(prop.get('source') or '').strip() == source_term and str(prop.get('new_dst') or '').strip() == new_dst)
                ):
                    prop = {**prop, '_applied_msg': applied_note}
                updated_props.append(prop)
            db.save_assistant_session(
                user_uid=user_uid,
                project_ids=sess.get('project_ids') or clean_ids,
                title=sess.get('title') or '',
                proposals=updated_props,
                session_id=sess['id'],
            )

    return jsonify({
        'status': 'success',
        'dry_run': dry_run,
        'glossary_updated_projects': glossary_updated,
        'replacement': replacement_summary,
    })
