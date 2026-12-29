# -*- coding: utf-8 -*-
"""Glossary extraction, review, manual edit, unification, and global glossary routes."""
import inspect
import os
import re
import threading
import time

from flask import Blueprint, g, jsonify, request

import db
from app_state import (
    _build_openai_client,
    _resolve_llm_config,
    _resolve_prompt,
    rate_limit,
    tasks,
)
from language.traditional_converter import normalize_output_language

glossary_bp = Blueprint('glossary_bp', __name__)


def _parse_pos_int(val, default, min_val=1):
    try:
        parsed = int(val)
        return max(min_val, parsed)
    except (TypeError, ValueError):
        return default


def _sync_glossary_to_projects(user_uid, primary_project_id, project_ids, entries):
    """Persist shared glossary to the primary project and all additional authorized projects in a batch."""
    if not user_uid or not entries:
        return []
    targets = []
    seen = set()
    for pid in [primary_project_id, *(project_ids or [])]:
        p = str(pid or '').strip()
        if p and p not in seen:
            seen.add(p)
            targets.append(p)
    synced = []
    for pid in targets:
        if db.check_project_ownership(pid, user_uid) == 'ok':
            db.save_glossary(user_uid, pid, entries, replace=True)
            synced.append(pid)
    return synced


def _start_extract_task(
    task_id,
    files,
    api_key,
    base_url,
    model,
    custom_prompt='',
    output_language='zh-HK',
    concurrency=1,
    batch_size=5000,
    user_uid=None,
    project_id=None,
    project_ids=None,
    resume=False,
    existing_glossary=None,
    incremental=False,
):
    """Launch or resume a glossary extraction task preserving chunk checkpoints."""
    existing = tasks.get(task_id) if resume else None
    checkpoint = (existing.get('checkpoint') or {}) if existing else {}
    checkpoint.setdefault('completed_indices', [])
    checkpoint.setdefault('raw_candidates', [])
    checkpoint.setdefault('total_chunks', 0)

    concurrency = _parse_pos_int(concurrency, 1)
    batch_size = _parse_pos_int(batch_size, 5000, min_val=100)
    norm_lang = normalize_output_language(output_language)

    cancel_event = (existing.get('cancel_event') if existing else None) or threading.Event()
    cancel_event.clear()

    prev_done = len(checkpoint.get('completed_indices', []))
    prev_total = checkpoint.get('total_chunks') or (100 if not resume else prev_done)
    init_progress = {
        'current': prev_done,
        'total': prev_total,
        'percent': int((prev_done / prev_total) * 100) if prev_total else 0,
        'found': len(checkpoint.get('raw_candidates', [])),
        'message': f'恢復提取術語 ({prev_done}/{prev_total})...' if resume else '準備中...',
    }

    tasks[task_id] = {
        'stage': 'extract',
        'user_uid': user_uid,
        'project_id': project_id,
        'status': 'running' if resume else 'processing',
        'cancel_event': cancel_event,
        'progress': init_progress,
        'result': existing.get('result') if existing else None,
        'error': None,
        'params': {
            'files': list(files),
            'project_id': project_id,
            'project_ids': list(project_ids or []),
            'custom_prompt': custom_prompt,
            'output_language': norm_lang,
            'concurrency': concurrency,
            'batch_size': batch_size,
            'existing_glossary': list(existing_glossary or []),
            'incremental': bool(incremental),
        },
        'checkpoint': checkpoint,
    }

    def extract_task():
        try:
            from glossary_extractor_llm import extract_glossary_with_llm

            def progress_callback(prog):
                tasks[task_id]['progress'] = prog

            sig_params = inspect.signature(extract_glossary_with_llm).parameters
            kwargs = {'callback': progress_callback}
            if 'should_stop' in sig_params:
                kwargs['should_stop'] = cancel_event.is_set
            if 'skip_indices' in sig_params:
                kwargs['skip_indices'] = list(checkpoint.get('completed_indices', []))
            if 'initial_candidates' in sig_params:
                kwargs['initial_candidates'] = list(checkpoint.get('raw_candidates', []))
            if 'checkpoint_out' in sig_params:
                kwargs['checkpoint_out'] = checkpoint
            if 'custom_prompt' in sig_params:
                kwargs['custom_prompt'] = custom_prompt
            if 'concurrency' in sig_params:
                kwargs['concurrency'] = concurrency
            if 'batch_size' in sig_params:
                kwargs['batch_size'] = batch_size
            if 'output_language' in sig_params:
                kwargs['output_language'] = norm_lang
            if 'existing_glossary' in sig_params and existing_glossary:
                kwargs['existing_glossary'] = list(existing_glossary)
            if 'incremental' in sig_params and incremental:
                kwargs['incremental'] = True

            glossary = extract_glossary_with_llm(
                files,
                api_key,
                base_url,
                model,
                **kwargs,
            )

            if user_uid and glossary:
                _sync_glossary_to_projects(user_uid, project_id, project_ids, glossary)

            failed_errors = checkpoint.get('failed_errors') or {}
            error_logs = [
                {'index': int(k), 'label': f'第 {int(k) + 1} 批文本', 'reason': str(v)}
                for k, v in sorted(failed_errors.items(), key=lambda kv: int(kv[0]))
            ][:200]
            failed_count = len(failed_errors)

            if cancel_event.is_set():
                prev_prog = tasks[task_id].get('progress') or {}
                done = len(checkpoint.get('completed_indices', [])) or prev_prog.get('current', 0)
                total = checkpoint.get('total_chunks') or prev_prog.get('total', done)
                tasks[task_id]['status'] = 'stopped'
                tasks[task_id]['result'] = glossary
                tasks[task_id]['stats'] = {
                    'total_batches': total,
                    'completed_batches': done,
                    'failed': failed_count,
                    'error_logs': error_logs,
                }
                tasks[task_id]['progress'] = {
                    'current': done,
                    'total': total,
                    'percent': int((done / total) * 100) if total else 0,
                    'found': len(glossary),
                    'failed': failed_count,
                    'error_logs': error_logs,
                    'message': f'已手動停止（已完成 {done}/{total}，已保留目前進度）',
                }
                return

            print(f"Extraction completed. Found {len(glossary)} terms (failed batches: {failed_count})")

            tasks[task_id]['status'] = 'completed'
            tasks[task_id]['result'] = glossary
            total_chunks = checkpoint.get('total_chunks') or len(glossary)
            done_chunks = len(checkpoint.get('completed_indices', [])) if checkpoint.get('total_chunks') else total_chunks
            tasks[task_id]['stats'] = {
                'total_batches': total_chunks,
                'completed_batches': done_chunks,
                'failed': failed_count,
                'error_logs': error_logs,
            }
            tasks[task_id]['progress'] = {
                'current': done_chunks,
                'total': total_chunks,
                'percent': 100 if failed_count == 0 else (int((done_chunks / total_chunks) * 100) if total_chunks else 100),
                'found': len(glossary),
                'failed': failed_count,
                'error_logs': error_logs,
                'message': f'提取完成，共 {len(glossary)} 個術語' + (f'（{failed_count} 批失敗）' if failed_count else ''),
            }

        except Exception as e:
            print(f"Error during extraction: {str(e)}")
            import traceback
            traceback.print_exc()
            tasks[task_id]['status'] = 'error'
            tasks[task_id]['error'] = str(e)

    thread = threading.Thread(target=extract_task)
    thread.daemon = True
    thread.start()


@glossary_bp.route('/api/extract_glossary', methods=['POST'])
@rate_limit
def extract_glossary():
    """Start a glossary extraction task (async, with real per-batch progress callbacks)"""
    from routes.translate_bp import _resume_in_memory_or_project_task

    print("=== Extract Glossary API Called ===")

    data = request.get_json(silent=True) or {}
    resume_id = (data.get('resume_task_id') or '').strip()
    if resume_id:
        return _resume_in_memory_or_project_task(resume_id, data)

    task_id = data.get('task_id') or f'extract_{int(time.time() * 1000)}'
    project_id = data.get('project_id')
    user_uid = g.current_user['uid'] if g.current_user else None

    project_row = None
    if project_id:
        if not user_uid:
            return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
        ownership = db.check_project_ownership(project_id, user_uid)
        if ownership == 'forbidden':
            return jsonify({'status': 'error', 'error': '無權訪問該專案'}), 403
        if ownership == 'not_found':
            if not data.get('files'):
                return jsonify({'status': 'error', 'error': '專案不存在'}), 404
            project_id = None
        else:
            project_row = db.get_project(project_id, user_uid=user_uid)

    files = [f for f in (data.get('files') or []) if f]
    if not files and project_row:
        saved_path = (project_row.get('meta') or {}).get('file_path')
        if saved_path:
            files = [saved_path]
    api_key, base_url, model = _resolve_llm_config(data, user_uid=user_uid, role='extract')
    custom_prompt = _resolve_prompt(data, user_uid=user_uid, category='glossary')
    output_language = normalize_output_language(data.get('output_language', 'zh-HK'))
    concurrency = _parse_pos_int(data.get('concurrency', data.get('max_workers')), 1)
    batch_size = _parse_pos_int(data.get('batch_size', data.get('chunk_size')), 5000, min_val=100)

    if not files:
        return jsonify({'status': 'error', 'error': '沒有文件'}), 400

    if not api_key:
        err = 'API key required in guest mode' if not user_uid else '需要 API Key'
        return jsonify({'status': 'error', 'error': err}), 400

    if not base_url.startswith('http'):
        return jsonify({'status': 'error', 'error': 'API URL 格式錯誤（應以 http 開頭）'}), 400

    for filepath in files:
        if not os.path.exists(filepath):
            return jsonify({'status': 'error', 'error': f'文件不存在: {os.path.basename(filepath)}'}), 400

        if os.path.getsize(filepath) == 0:
            return jsonify({'status': 'error', 'error': f'文件為空: {os.path.basename(filepath)}'}), 400

    incremental = bool(data.get('incremental', False))
    existing_glossary = data.get('existing_glossary')
    if not isinstance(existing_glossary, list):
        existing_glossary = None
    if incremental and existing_glossary is None and user_uid and project_id:
        existing_glossary = db.to_translator_glossary(db.get_glossary(user_uid, project_id))

    _start_extract_task(
        task_id=task_id,
        files=files,
        api_key=api_key,
        base_url=base_url,
        model=model,
        custom_prompt=custom_prompt,
        output_language=output_language,
        concurrency=concurrency,
        batch_size=batch_size,
        user_uid=user_uid,
        project_id=project_id,
        project_ids=data.get('project_ids') or [],
        resume=False,
        existing_glossary=existing_glossary,
        incremental=incremental,
    )

    return jsonify({'status': 'success', 'task_id': task_id})


def _preserve_glossary_metadata(converted_glossary, source_glossary):
    """Preserve frequency, category, contexts, and structured review fields after Traditional/Simplified conversion."""
    by_src = {}
    for t in source_glossary or []:
        src = (t.get('src') or t.get('source') or '').strip()
        if src and src not in by_src:
            by_src[src] = t

    out = []
    for item in converted_glossary or []:
        src = (item.get('src') or item.get('source') or '').strip()
        orig = by_src.get(src, {})
        merged = dict(orig)
        merged.update(item)
        cat = item.get('info') or orig.get('category') or orig.get('info') or ''
        merged['info'] = cat
        merged['category'] = cat
        if 'frequency' in orig:
            merged['frequency'] = orig['frequency']
        if 'contexts' in orig:
            merged['contexts'] = list(orig.get('contexts') or [])[:10]
        for field in ('review_action', 'review_reason', 'original_translation', 'sibling_note', 'approved', 'is_new'):
            if field in orig and field not in item:
                merged[field] = orig[field]
        out.append(merged)
    return out


def _enrich_glossary_contexts(glossary, file_paths=None):
    """Enrich glossary entries with book-wide frequency and up to 10 diverse source contexts without dropping terms."""
    valid_paths = [fp for fp in (file_paths or []) if fp and os.path.exists(fp)]
    if not valid_paths or not glossary:
        return glossary
    try:
        from glossary_review_engine import extract_text_chunks_from_file, recount_glossary_entries
    except ImportError:
        from glossary.glossary_review_engine import extract_text_chunks_from_file, recount_glossary_entries

    chunks = []
    for fp in valid_paths:
        chunks.extend(extract_text_chunks_from_file(fp))
    if not chunks:
        return glossary
    return recount_glossary_entries(glossary, chunks, max_contexts=10, max_chars=200, drop_zero=False)


def _build_locked_reference_context(glossary, locked_set, max_general_refs=120):
    """Build targeted reference text pairing new terms with similar locked terms (e.g. full name vs given name)."""
    if not glossary or not locked_set:
        return ''
    new_indices = [i for i in range(len(glossary)) if i not in locked_set]
    similar_links = []
    seen_pairs = set()

    if new_indices:
        try:
            try:
                from name_unifier import find_related_name_clusters
            except ImportError:
                from glossary.name_unifier import find_related_name_clusters

            clusters = find_related_name_clusters(glossary)
            for cluster in clusters:
                c_entries = cluster.get('entries') or []
                c_locked = []
                c_new = []
                for ce in c_entries:
                    c_src = str(ce.get('src') or '').strip()
                    if not c_src:
                        continue
                    match_idx = next((i for i, g in enumerate(glossary) if str(g.get('src') or '').strip() == c_src), None)
                    if match_idx is None:
                        continue
                    if match_idx in locked_set:
                        c_locked.append((c_src, str(glossary[match_idx].get('dst') or '').strip()))
                    else:
                        c_new.append(c_src)
                if c_locked and c_new:
                    reasons_str = '／'.join(cluster.get('reasons') or ['相似關聯'])
                    locked_desc = '、'.join(f'{ls}→{ld}' for ls, ld in c_locked if ls and ld)
                    new_desc = '、'.join(c_new)
                    pair_key = (new_desc, locked_desc)
                    if locked_desc and pair_key not in seen_pairs:
                        seen_pairs.add(pair_key)
                        similar_links.append(f'新詞「{new_desc}」({reasons_str}) ↔ 已鎖定「{locked_desc}」')
        except Exception as e:
            print(f'Cluster anchor lookup skipped: {e}')

        # Substring + shared non-generic token fallback across all categories (names, orgs, locations, items, skills)
        try:
            try:
                from name_unifier import _GENERIC_TERM_SET as _NU_GENERIC
            except ImportError:
                from glossary.name_unifier import _GENERIC_TERM_SET as _NU_GENERIC
        except Exception:
            _NU_GENERIC = set()

        def _meaningful_tokens(text):
            toks = re.findall(r'[A-Za-z0-9]{2,}|[가-힣]{2,}', str(text or ''))
            return {t.lower() for t in toks if t not in _NU_GENERIC}

        locked_info = []
        for li in sorted(locked_set):
            lsrc = str(glossary[li].get('src') or '').strip()
            ldst = str(glossary[li].get('dst') or '').strip()
            lcompact = ''.join(lsrc.split())
            if ldst and len(lcompact) >= 2:
                locked_info.append((li, lsrc, ldst, lcompact, _meaningful_tokens(lsrc)))

        for ni in new_indices:
            nsrc = str(glossary[ni].get('src') or '').strip()
            ncompact = ''.join(nsrc.split())
            if len(ncompact) < 2:
                continue
            ntoks = _meaningful_tokens(nsrc)
            for _, lsrc, ldst, lcompact, ltoks in locked_info:
                if lsrc == nsrc:
                    continue
                pair_key = (nsrc, f'{lsrc}→{ldst}')
                if pair_key in seen_pairs:
                    continue
                if ncompact in lcompact or lcompact in ncompact:
                    seen_pairs.add(pair_key)
                    similar_links.append(f'新詞「{nsrc}」與已鎖定「{lsrc}→{ldst}」字根重疊')
                    continue
                shared = ntoks & ltoks
                if shared:
                    tok = sorted(shared, key=len, reverse=True)[0]
                    seen_pairs.add(pair_key)
                    similar_links.append(f'新詞「{nsrc}」與已鎖定「{lsrc}→{ldst}」共用詞元「{tok}」')

    general_refs = []
    for li in sorted(locked_set):
        if 0 <= li < len(glossary):
            lt = glossary[li]
            ls = str(lt.get('src') or '').strip()
            ld = str(lt.get('dst') or '').strip()
            if ls and ld:
                general_refs.append(f'{ls}→{ld}')
            if len(general_refs) >= max_general_refs:
                break

    parts = []
    if similar_links:
        parts.append(
            '【與本批新詞高度相似的已鎖定前卷詞條（無論人名全稱／簡稱、組織、地名、道具、技能或稱謂，只要為同一概念，請強制沿用已鎖定漢字修改新詞譯名）】\n'
            + '\n'.join(f'- {line}' for line in similar_links[:80])
        )
    if general_refs:
        parts.append('【既定沿用譯名參考（已鎖定，請讓新術語延續相同命名風格）】' + '、'.join(general_refs))
    return '\n\n'.join(parts)


def _start_review_task(
    task_id,
    glossary,
    api_key,
    base_url,
    model,
    novel_background='',
    custom_prompt='',
    output_language='zh-HK',
    concurrency=1,
    batch_size=10,
    user_uid=None,
    project_id=None,
    project_ids=None,
    resume=False,
    source_files=None,
    only_new=False,
    locked_indices=None,
    auto_unify=True,
    unify_mode=None,
):
    """Launch or resume a glossary review task preserving batch checkpoints."""
    existing = tasks.get(task_id) if resume else None
    checkpoint = (existing.get('checkpoint') or {}) if existing else {}
    initial_locked = sorted(set(locked_indices or [])) if not resume else sorted(set(checkpoint.get('locked_indices') or []))
    if only_new and not resume and not initial_locked:
        initial_locked = [
            i for i, t in enumerate(glossary)
            if bool(t.get('approved')) and not bool(t.get('is_new'))
        ]
    checkpoint['locked_indices'] = initial_locked
    checkpoint.setdefault('reviewed_indices', list(initial_locked))
    checkpoint.setdefault('reviewed_terms', [
        dict(glossary[i]) for i in initial_locked if 0 <= i < len(glossary)
    ])
    checkpoint.setdefault('modifications', [])
    checkpoint.setdefault('total', len(glossary))

    norm_lang = normalize_output_language(output_language)
    concurrency = _parse_pos_int(concurrency, 1)
    batch_size = _parse_pos_int(batch_size, 10)

    cancel_event = (existing.get('cancel_event') if existing else None) or threading.Event()
    cancel_event.clear()

    prev_done = len(checkpoint.get('reviewed_indices', []))
    prev_total = checkpoint.get('total') or len(glossary)

    norm_unify_mode = str(unify_mode or '').strip().lower()
    if norm_unify_mode not in ('auto', 'review', 'off'):
        norm_unify_mode = 'auto' if auto_unify else 'off'

    tasks[task_id] = {
        'stage': 'review',
        'user_uid': user_uid,
        'project_id': project_id,
        'status': 'running' if resume else 'processing',
        'cancel_event': cancel_event,
        'progress': {
            'current': prev_done,
            'total': prev_total,
            'percent': int((prev_done / prev_total) * 100) if prev_total else 0,
            'message': f'恢復校對術語 ({prev_done}/{prev_total})...' if resume else '準備中...',
        },
        'result': existing.get('result') if existing else None,
        'error': None,
        'params': {
            'glossary': list(glossary),
            'novel_background': novel_background,
            'custom_prompt': custom_prompt,
            'output_language': norm_lang,
            'concurrency': concurrency,
            'batch_size': batch_size,
            'project_id': project_id,
            'project_ids': list(project_ids or []),
            'source_files': list(source_files or []),
            'only_new': bool(only_new),
            'locked_indices': initial_locked,
            'auto_unify': norm_unify_mode != 'off',
            'unify_mode': norm_unify_mode,
        },
        'checkpoint': checkpoint,
    }

    def review_task():
        try:
            from glossary_review_engine import GlossaryReviewEngine
            from traditional_converter import s2t_glossary, unified_glossary

            def progress_callback(prog):
                tasks[task_id]['progress'] = prog

            enriched_glossary = list(glossary)
            files_for_ctx = list(source_files or [])
            if not files_for_ctx and user_uid and project_id:
                proj = db.get_project(project_id, user_uid=user_uid)
                fp = (proj.get('meta') or {}).get('file_path') if proj else None
                if fp:
                    files_for_ctx = [fp]

            needs_enrich = any(
                len(t.get('contexts') or []) == 0 or int(t.get('frequency') or 1) <= 1
                for t in enriched_glossary
            )
            if files_for_ctx and needs_enrich and not resume:
                tasks[task_id]['progress'] = {
                    'current': 0,
                    'total': len(enriched_glossary),
                    'percent': 0,
                    'message': '正在掃描原文語境與詞頻...',
                }
                enriched_glossary = _enrich_glossary_contexts(enriched_glossary, files_for_ctx)

            try:
                client = _build_openai_client(api_key, base_url, max_concurrency=max(10, min(concurrency, 64)))
            except TypeError:
                client = _build_openai_client(api_key, base_url)
            engine_kwargs = {
                'should_stop': cancel_event.is_set,
                'custom_prompt': custom_prompt,
            }
            if 'output_language' in inspect.signature(GlossaryReviewEngine.__init__).parameters:
                engine_kwargs['output_language'] = norm_lang
            engine = GlossaryReviewEngine(client, model, **engine_kwargs)
            import openai as _openai_mod
            if concurrency > 1 and str(getattr(_openai_mod.OpenAI, '__module__', '') or '').startswith('openai'):
                engine._async_creds = (api_key, base_url)

            sig_params = inspect.signature(engine.first_round_review).parameters
            kwargs = {
                'callback': progress_callback,
                'should_stop': cancel_event.is_set,
            }
            if 'skip_indices' in sig_params:
                kwargs['skip_indices'] = list(checkpoint.get('reviewed_indices', []))
            if 'initial_reviewed' in sig_params:
                kwargs['initial_reviewed'] = list(checkpoint.get('reviewed_terms', []))
            if 'initial_modifications' in sig_params:
                kwargs['initial_modifications'] = list(checkpoint.get('modifications', []))
            if 'checkpoint_out' in sig_params:
                kwargs['checkpoint_out'] = checkpoint
            if 'output_language' in sig_params:
                kwargs['output_language'] = norm_lang
            if 'batch_size' in sig_params:
                kwargs['batch_size'] = batch_size
            if 'concurrency' in sig_params:
                kwargs['concurrency'] = concurrency

            effective_background = novel_background or ''
            locked_set = set(checkpoint.get('locked_indices') or [])
            if locked_set:
                ref_block = _build_locked_reference_context(enriched_glossary, locked_set)
                if ref_block:
                    effective_background = f"{effective_background}\n\n{ref_block}".strip()

            reviewed_glossary, _ = engine.first_round_review(
                enriched_glossary,
                effective_background,
                **kwargs,
            )

            # Never silently delete "drop" items: preserve all items with review_action & review_reason
            if norm_lang == 'simplified':
                converted = s2t_glossary(reviewed_glossary, to_simplified=True)
            else:
                converted = unified_glossary(reviewed_glossary, target_lang=norm_lang)
            final_glossary = _preserve_glossary_metadata(converted, reviewed_glossary)

            # Keep locked/inherited entries strictly identical to caller's locked values
            if locked_set and len(final_glossary) == len(glossary):
                for li in locked_set:
                    if 0 <= li < len(glossary):
                        orig_locked = dict(glossary[li])
                        orig_locked['approved'] = True
                        if 'frequency' in final_glossary[li]:
                            orig_locked['frequency'] = final_glossary[li]['frequency']
                        if final_glossary[li].get('contexts'):
                            orig_locked['contexts'] = final_glossary[li]['contexts']
                        final_glossary[li] = orig_locked

            unify_proposals = []
            unify_cluster_count = 0
            # Run related-term unification (auto-apply OR return proposals for user review) unless cancelled or disabled
            if norm_unify_mode != 'off' and not cancel_event.is_set() and len(final_glossary) >= 2:
                try:
                    try:
                        from name_unifier import unify_related_names
                    except ImportError:
                        from glossary.name_unifier import unify_related_names

                    def _unify_prog_cb(uprog):
                        u_pct = int(uprog.get('percent') or 0)
                        overall_pct = min(99, 88 + int(round(u_pct * 0.11)))
                        tasks[task_id]['progress'] = {
                            'current': len(enriched_glossary),
                            'total': len(enriched_glossary),
                            'percent': overall_pct,
                            'message': uprog.get('message') or '正在分析關聯譯名（人名／稱謂／組織／地名）...',
                        }

                    tasks[task_id]['progress'] = {
                        'current': len(enriched_glossary),
                        'total': len(enriched_glossary),
                        'percent': 88,
                        'message': '正在分析關聯譯名（人名／稱謂／組織／地名）...',
                    }
                    unify_sig = inspect.signature(unify_related_names).parameters
                    unify_kw = {
                        'model': model,
                        'output_language': norm_lang,
                        'concurrency': concurrency,
                        'batch_size': max(20, batch_size),
                    }
                    if 'progress_callback' in unify_sig:
                        unify_kw['progress_callback'] = _unify_prog_cb
                    if 'should_stop' in unify_sig:
                        unify_kw['should_stop'] = cancel_event.is_set

                    unify_res = unify_related_names(final_glossary, client, **unify_kw)
                    unify_cluster_count = int(unify_res.get('cluster_count') or 0)
                    raw_props = list(unify_res.get('proposals') or [])
                    if norm_unify_mode == 'review':
                        unify_proposals = raw_props
                    elif norm_unify_mode == 'auto' and raw_props:
                        proposals_by_src = {
                            str(p.get('source') or '').strip(): p
                            for p in raw_props
                            if str(p.get('source') or '').strip() and str(p.get('suggested_translation') or '').strip()
                        }
                        for entry in final_glossary:
                            if bool(entry.get('approved')) and not bool(entry.get('is_new')):
                                continue
                            if entry.get('review_action') == 'drop':
                                continue
                            esrc = str(entry.get('src') or '').strip()
                            prop = proposals_by_src.get(esrc)
                            if not prop:
                                continue
                            new_dst = str(prop.get('suggested_translation') or '').strip()
                            old_dst = str(entry.get('dst') or '')
                            if new_dst and new_dst != old_dst:
                                if not entry.get('original_translation'):
                                    entry['original_translation'] = old_dst
                                entry['dst'] = new_dst
                                entry['review_action'] = 'modify'
                                p_reason = str(prop.get('reason') or '統一關聯譯名').strip()
                                cur_reason = str(entry.get('review_reason') or '').strip()
                                entry['review_reason'] = (
                                    f"{cur_reason}；{p_reason}"
                                    if cur_reason and p_reason not in cur_reason
                                    else (cur_reason or p_reason)
                                )
                except Exception as unify_err:
                    print(f"Auto unify_related_names skipped: {unify_err}")

            kept_count = sum(1 for t in final_glossary if (t.get('review_action') or 'keep') == 'keep')
            modified_count = sum(1 for t in final_glossary if t.get('review_action') == 'modify')
            drop_suggested_count = sum(1 for t in final_glossary if t.get('review_action') == 'drop')

            if user_uid and final_glossary:
                _sync_glossary_to_projects(user_uid, project_id, project_ids, final_glossary)

            failed_errors = checkpoint.get('failed_errors') or {}
            error_logs = [
                {
                    'index': int(k),
                    'label': (v.get('src') if isinstance(v, dict) else '') or f'術語 #{int(k) + 1}',
                    'reason': (v.get('reason') if isinstance(v, dict) else str(v)) or '校對批次失敗',
                }
                for k, v in sorted(failed_errors.items(), key=lambda kv: int(kv[0]))
            ][:200]
            failed_count = len(failed_errors)

            if cancel_event.is_set():
                prev_prog = tasks[task_id].get('progress') or {}
                done = len(checkpoint.get('reviewed_indices', [])) or prev_prog.get('current', len(reviewed_glossary))
                total = len(enriched_glossary)
                tasks[task_id]['status'] = 'stopped'
                tasks[task_id]['stats'] = {
                    'total': total,
                    'done': done,
                    'failed': failed_count,
                    'error_logs': error_logs,
                }
                tasks[task_id]['result'] = {
                    'glossary': final_glossary,
                    'original_count': len(enriched_glossary),
                    'reviewed_count': len(final_glossary),
                    'deleted_count': 0,
                    'kept_count': kept_count,
                    'modified_count': modified_count,
                    'drop_suggested_count': drop_suggested_count,
                    'failed_count': failed_count,
                    'error_logs': error_logs,
                }
                tasks[task_id]['progress'] = {
                    'current': done,
                    'total': total,
                    'percent': int((done / total) * 100) if total else 0,
                    'failed': failed_count,
                    'error_logs': error_logs,
                    'message': f'已手動停止（已完成 {done}/{total}，已保留目前進度）',
                }
                return

            done_terms = len(checkpoint.get('reviewed_indices', [])) or len(enriched_glossary)
            tasks[task_id]['status'] = 'completed'
            tasks[task_id]['stats'] = {
                'total': len(enriched_glossary),
                'done': done_terms,
                'failed': failed_count,
                'error_logs': error_logs,
            }
            tasks[task_id]['result'] = {
                'glossary': final_glossary,
                'original_count': len(enriched_glossary),
                'reviewed_count': len(final_glossary),
                'deleted_count': 0,
                'kept_count': kept_count,
                'modified_count': modified_count,
                'drop_suggested_count': drop_suggested_count,
                'unify_cluster_count': unify_cluster_count,
                'unify_proposals': unify_proposals,
                'unify_mode': norm_unify_mode,
                'failed_count': failed_count,
                'error_logs': error_logs,
            }
            tasks[task_id]['progress'] = {
                'current': done_terms,
                'total': len(enriched_glossary),
                'percent': 100 if failed_count == 0 else (int((done_terms / len(enriched_glossary)) * 100) if enriched_glossary else 100),
                'fixed': modified_count + drop_suggested_count,
                'failed': failed_count,
                'error_logs': error_logs,
                'message': '校對完成！' + (f'（{failed_count} 個術語失敗）' if failed_count else ''),
            }

        except Exception as e:
            print(f"Error during review: {str(e)}")
            import traceback
            traceback.print_exc()
            tasks[task_id]['status'] = 'error'
            tasks[task_id]['error'] = str(e)

    thread = threading.Thread(target=review_task)
    thread.daemon = True
    thread.start()


@glossary_bp.route('/api/review_glossary', methods=['POST'])
@rate_limit
def review_glossary():
    """Start a glossary review task (async, with real per-batch progress callbacks)"""
    from routes.translate_bp import _resume_in_memory_or_project_task

    data = request.get_json(silent=True) or {}
    resume_id = (data.get('resume_task_id') or '').strip()
    if resume_id:
        return _resume_in_memory_or_project_task(resume_id, data)

    task_id = data.get('task_id') or f'review_{int(time.time() * 1000)}'
    project_id = data.get('project_id')
    user_uid = g.current_user['uid'] if g.current_user else None

    project_row = None
    if project_id:
        if not user_uid:
            return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
        ownership = db.check_project_ownership(project_id, user_uid)
        if ownership == 'forbidden':
            return jsonify({'status': 'error', 'error': '無權訪問該專案'}), 403
        if ownership == 'not_found':
            project_id = None
        else:
            project_row = db.get_project(project_id, user_uid=user_uid)

    glossary = data.get('glossary', [])
    source_files = [f for f in (data.get('files') or []) if f]
    if not source_files and project_row:
        saved_path = (project_row.get('meta') or {}).get('file_path')
        if saved_path:
            source_files = [saved_path]

    api_key, base_url, model = _resolve_llm_config(data, user_uid=user_uid, role='review')
    custom_prompt = (
        _resolve_prompt(data, user_uid=user_uid, category='quality')
        or _resolve_prompt(data, user_uid=user_uid, category='glossary')
    )
    novel_background = data.get('novel_background', '')
    output_language = normalize_output_language(data.get('output_language', 'zh-HK'))
    concurrency = _parse_pos_int(data.get('concurrency', data.get('max_workers')), 1)
    batch_size = _parse_pos_int(data.get('batch_size'), 10)

    if not api_key:
        err = 'API key required in guest mode' if not user_uid else '需要 API Key'
        return jsonify({'status': 'error', 'error': err}), 400

    if not glossary:
        return jsonify({'status': 'error', 'error': '術語表為空'}), 400

    _start_review_task(
        task_id=task_id,
        glossary=glossary,
        api_key=api_key,
        base_url=base_url,
        model=model,
        novel_background=novel_background,
        custom_prompt=custom_prompt,
        output_language=output_language,
        concurrency=concurrency,
        batch_size=batch_size,
        user_uid=user_uid,
        project_id=project_id,
        project_ids=data.get('project_ids') or [],
        resume=False,
        source_files=source_files,
        only_new=bool(data.get('only_new', False)),
        locked_indices=data.get('locked_indices') or None,
        auto_unify=bool(data.get('auto_unify', True)),
        unify_mode=data.get('unify_mode'),
    )

    return jsonify({'status': 'success', 'task_id': task_id})


@glossary_bp.route('/api/glossary/recount', methods=['POST'])
def recount_glossary_route():
    """Recount book-wide frequencies and extract up to 10 diverse contexts for an existing glossary."""
    data = request.get_json(silent=True) or {}
    user_uid = g.current_user['uid'] if g.current_user else None
    project_id = data.get('project_id')
    project_row = None

    if project_id:
        if not user_uid:
            return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
        ownership = db.check_project_ownership(project_id, user_uid)
        if ownership == 'not_found':
            return jsonify({'status': 'error', 'error': '專案不存在'}), 404
        if ownership == 'forbidden':
            return jsonify({'status': 'error', 'error': '無權訪問該專案'}), 403
        project_row = db.get_project(project_id, user_uid=user_uid)

    glossary = data.get('glossary')
    if glossary is None and user_uid and project_id:
        glossary = db.to_translator_glossary(db.get_glossary(user_uid, project_id))

    if not glossary:
        return jsonify({'status': 'success', 'glossary': [], 'count': 0})

    file_paths = [f for f in (data.get('files') or []) if f]
    if not file_paths and project_row:
        saved_path = (project_row.get('meta') or {}).get('file_path')
        if saved_path:
            file_paths = [saved_path]

    recounted = _enrich_glossary_contexts(glossary, file_paths)
    if user_uid and recounted:
        _sync_glossary_to_projects(user_uid, project_id, data.get('project_ids') or [], recounted)

    return jsonify({
        'status': 'success',
        'glossary': recounted,
        'count': len(recounted),
    })


@glossary_bp.route('/api/glossary-review-round1', methods=['POST'])
@rate_limit
def glossary_review_round1():
    """Round 1 review: basic check"""
    data = request.get_json(silent=True) or {}
    glossary = data.get('glossary', [])
    novel_background = data.get('novel_background', '')
    user_uid = g.current_user['uid'] if g.current_user else None
    api_key, base_url, model = _resolve_llm_config(data, user_uid=user_uid, role='review')
    output_language = normalize_output_language(data.get('output_language', 'zh-HK'))
    concurrency = _parse_pos_int(data.get('concurrency', data.get('max_workers')), 1)
    batch_size = _parse_pos_int(data.get('batch_size'), 10)

    if not glossary or not api_key:
        err = 'API key required in guest mode' if not user_uid and not api_key else '缺少必要參數或 API Key'
        return jsonify({'status': 'error', 'error': err}), 400

    try:
        from glossary_review_engine import GlossaryReviewEngine
        from traditional_converter import s2t_glossary, unified_glossary

        client = _build_openai_client(api_key, base_url)
        engine_kwargs = {}
        if 'output_language' in inspect.signature(GlossaryReviewEngine.__init__).parameters:
            engine_kwargs['output_language'] = output_language
        engine = GlossaryReviewEngine(client, model, **engine_kwargs)

        def progress_callback(prog):
            pass

        r1_params = inspect.signature(engine.first_round_review).parameters
        r1_kwargs = {'callback': progress_callback}
        if 'batch_size' in r1_params:
            r1_kwargs['batch_size'] = batch_size
        if 'concurrency' in r1_params:
            r1_kwargs['concurrency'] = concurrency
        reviewed_glossary, modifications = engine.first_round_review(
            glossary, novel_background, **r1_kwargs
        )

        if output_language == 'simplified':
            converted = s2t_glossary(reviewed_glossary, to_simplified=True)
        else:
            converted = unified_glossary(reviewed_glossary, target_lang=output_language)
        final_glossary = _preserve_glossary_metadata(converted, reviewed_glossary)

        kept_count = sum(1 for t in final_glossary if (t.get('review_action') or 'keep') == 'keep')
        modified_count = sum(1 for t in final_glossary if t.get('review_action') == 'modify')
        drop_suggested_count = sum(1 for t in final_glossary if t.get('review_action') == 'drop')

        return jsonify({
            'status': 'success',
            'reviewed_glossary': final_glossary,
            'modifications': modifications,
            'kept_count': kept_count,
            'modified_count': modified_count,
            'drop_suggested_count': drop_suggested_count,
        })

    except Exception as e:
        return jsonify({'status': 'error', 'error': str(e)}), 500


@glossary_bp.route('/api/glossary-review-round2', methods=['POST'])
@rate_limit
def glossary_review_round2():
    """Round 2 review: consistency check"""
    data = request.get_json(silent=True) or {}
    glossary = data.get('glossary', [])
    novel_background = data.get('novel_background', '')
    user_uid = g.current_user['uid'] if g.current_user else None
    api_key, base_url, model = _resolve_llm_config(data, user_uid=user_uid, role='review')
    output_language = data.get('output_language', 'traditional')

    if not glossary or not api_key:
        err = 'API key required in guest mode' if not user_uid and not api_key else '缺少必要參數或 API Key'
        return jsonify({'status': 'error', 'error': err}), 400

    try:
        from glossary_review_engine import GlossaryReviewEngine
        from traditional_converter import s2t_glossary, unified_glossary

        client = _build_openai_client(api_key, base_url)
        engine = GlossaryReviewEngine(client, model)

        def progress_callback(prog):
            pass

        final_glossary, modifications = engine.second_round_review(
            glossary, novel_background, callback=progress_callback
        )

        if output_language == 'traditional':
            final_glossary = unified_glossary(final_glossary)
        elif output_language == 'simplified':
            final_glossary = s2t_glossary(final_glossary, to_simplified=True)

        return jsonify({
            'status': 'success',
            'final_glossary': final_glossary,
            'modifications': modifications,
        })

    except Exception as e:
        return jsonify({'status': 'error', 'error': str(e)}), 500


@glossary_bp.route('/api/glossary-apply-manual-edits', methods=['POST'])
def glossary_apply_manual_edits():
    """Apply manual edits"""
    data = request.json
    glossary = data.get('glossary', [])
    edits = data.get('edits', [])

    if not glossary or not edits:
        return jsonify({'status': 'error', 'error': '缺少必要參數'}), 400

    try:
        from glossary_review_engine import GlossaryReviewEngine

        engine = GlossaryReviewEngine(None, None)
        updated_glossary, manual_modifications = engine.apply_manual_edits(
            glossary, edits
        )

        return jsonify({
            'status': 'success',
            'updated_glossary': updated_glossary,
            'manual_modifications': manual_modifications,
        })

    except Exception as e:
        return jsonify({'status': 'error', 'error': str(e)}), 500


@glossary_bp.route('/api/glossary/unify-names', methods=['POST'])
@rate_limit
def unify_glossary_names_route():
    """Standalone related-name clustering + one-shot AI unification proposals."""
    data = request.get_json(silent=True) or {}
    glossary = data.get('glossary', [])
    project_id = data.get('project_id')
    output_language = normalize_output_language(data.get('output_language', 'zh-HK'))
    batch_size = _parse_pos_int(data.get('batch_size', data.get('chunk_size')), 30)
    concurrency = _parse_pos_int(data.get('concurrency', data.get('max_workers')), 1)
    user_uid = g.current_user['uid'] if g.current_user else None

    if not isinstance(glossary, list) or not glossary:
        return jsonify({'success': False, 'status': 'error', 'error': '缺少術語表'}), 400

    if project_id:
        if not user_uid:
            return jsonify({'success': False, 'status': 'error', 'error': 'Unauthorized'}), 401
        ownership = db.check_project_ownership(project_id, user_uid)
        if ownership == 'not_found':
            return jsonify({'success': False, 'status': 'error', 'error': '專案不存在'}), 404
        if ownership == 'forbidden':
            return jsonify({'success': False, 'status': 'error', 'error': '無權訪問該專案'}), 403

    api_key, base_url, model = _resolve_llm_config(data, user_uid=user_uid, role='review')
    if not api_key:
        err = 'API key required in guest mode' if not user_uid else '缺少必要參數或 API Key'
        return jsonify({'success': False, 'status': 'error', 'error': err}), 400

    async_mode = bool(data.get('async', False))

    def _prepare_and_run(progress_cb=None, should_stop=None):
        try:
            from name_unifier import find_related_name_clusters, unify_related_names
        except ImportError:
            from glossary.name_unifier import find_related_name_clusters, unify_related_names

        clusters_preview = find_related_name_clusters(glossary)
        if not clusters_preview:
            return {
                'success': True,
                'cluster_count': 0,
                'proposals': [],
                'message': '未偵測到需要檢查的關聯詞群或撞名衝突',
            }

        enriched_glossary = list(glossary)
        clustered_sources = {
            e['src']
            for c in clusters_preview
            for e in c.get('entries', [])
        }
        needs_ctx = [
            t for t in enriched_glossary
            if (t.get('src') or t.get('source') or '').strip() in clustered_sources
            and len(t.get('contexts') or []) == 0
        ]
        if needs_ctx:
            file_paths = [fp for fp in (data.get('files') or []) if isinstance(fp, str) and fp and os.path.exists(fp)]
            if not file_paths and user_uid and project_id:
                proj = db.get_project(project_id, user_uid=user_uid)
                fp = (proj.get('meta') or {}).get('file_path') if proj else None
                if fp and os.path.exists(fp):
                    file_paths = [fp]
            if file_paths:
                if progress_cb:
                    progress_cb({
                        'current_clusters': 0,
                        'total_clusters': len(clusters_preview),
                        'percent': 5,
                        'message': f'已偵測 {len(clusters_preview)} 組關聯詞群，正在補充原文語境...',
                    })
                ctx_enriched = _enrich_glossary_contexts(needs_ctx, file_paths)
                by_src = {(t.get('src') or t.get('source') or '').strip(): t for t in ctx_enriched}
                merged_list = []
                for t in enriched_glossary:
                    s = (t.get('src') or t.get('source') or '').strip()
                    if s in by_src and len(t.get('contexts') or []) == 0:
                        copy_t = dict(t)
                        copy_t['contexts'] = list(by_src[s].get('contexts') or [])[:5]
                        merged_list.append(copy_t)
                    else:
                        merged_list.append(t)
                enriched_glossary = merged_list

        client = (
            _build_openai_client(api_key, base_url, max_concurrency=concurrency)
            if concurrency > 1
            else _build_openai_client(api_key, base_url)
        )
        unify_params = inspect.signature(unify_related_names).parameters
        unify_kwargs = {
            'client': client,
            'model': model,
            'output_language': output_language,
            'chunk_size': batch_size,
        }
        if 'concurrency' in unify_params:
            unify_kwargs['concurrency'] = concurrency
        if 'progress_callback' in unify_params and progress_cb is not None:
            unify_kwargs['progress_callback'] = progress_cb
        if 'should_stop' in unify_params and should_stop is not None:
            unify_kwargs['should_stop'] = should_stop
        result = unify_related_names(enriched_glossary, **unify_kwargs)
        return {
            'success': True,
            'cluster_count': result['cluster_count'],
            'proposals': result['proposals'],
            'message': result['message'],
        }

    if async_mode:
        unify_task_id = data.get('task_id') or f'unify_{int(time.time() * 1000)}'
        cancel_event = threading.Event()
        tasks[unify_task_id] = {
            'stage': 'unify',
            'user_uid': user_uid,
            'project_id': project_id,
            'status': 'processing',
            'cancel_event': cancel_event,
            'progress': {
                'current': 0,
                'total': 0,
                'percent': 0,
                'message': '正在分群並準備分析關聯譯名...',
            },
            'result': None,
            'error': None,
        }

        def _bg_unify():
            try:
                def _cb(prog):
                    tasks[unify_task_id]['progress'] = {
                        'current': int(prog.get('current_clusters') or 0),
                        'total': int(prog.get('total_clusters') or 0),
                        'current_batches': int(prog.get('current_batches') or 0),
                        'total_batches': int(prog.get('total_batches') or 0),
                        'percent': int(prog.get('percent') or 0),
                        'message': prog.get('message') or '正在分析關聯譯名...',
                    }

                res = _prepare_and_run(progress_cb=_cb, should_stop=cancel_event.is_set)
                if cancel_event.is_set():
                    tasks[unify_task_id]['status'] = 'stopped'
                    tasks[unify_task_id]['result'] = res
                    return
                tasks[unify_task_id]['status'] = 'completed'
                tasks[unify_task_id]['result'] = res
                tasks[unify_task_id]['progress'] = {
                    'current': int(res.get('cluster_count') or 0),
                    'total': int(res.get('cluster_count') or 0),
                    'percent': 100,
                    'message': res.get('message') or '關聯譯名分析完成',
                }
            except Exception as exc:
                tasks[unify_task_id]['status'] = 'error'
                tasks[unify_task_id]['error'] = str(exc)

        t = threading.Thread(target=_bg_unify, daemon=True)
        t.start()
        return jsonify({'success': True, 'status': 'processing', 'task_id': unify_task_id})

    try:
        return jsonify(_prepare_and_run())
    except Exception as e:
        return jsonify({'success': False, 'status': 'error', 'error': str(e)}), 500


@glossary_bp.route('/api/glossary-unify-traditional', methods=['POST'])
def glossary_unify_traditional():
    """Unify the glossary to Traditional Chinese"""
    data = request.json
    glossary = data.get('glossary', [])

    if not glossary:
        return jsonify({'status': 'error', 'error': '缺少術語表'}), 400

    try:
        from traditional_converter import check_mixed_chars, unified_glossary

        unified = unified_glossary(glossary)

        fixed_terms = []
        for orig, unif in zip(glossary, unified):
            if orig.get('dst') != unif.get('dst') or orig.get('info') != unif.get('info'):
                mixed_info = check_mixed_chars(orig.get('dst', ''))
                fixed_terms.append({
                    'src': orig['src'],
                    'original_dst': orig.get('dst', ''),
                    'unified_dst': unif.get('dst', ''),
                    'simplified_chars': mixed_info.get('simplified_chars', []),
                })

        return jsonify({
            'status': 'success',
            'unified_glossary': unified,
            'fixed_count': len(fixed_terms),
            'fixed_terms': fixed_terms,
        })

    except Exception as e:
        return jsonify({'status': 'error', 'error': str(e)}), 500


@glossary_bp.route('/api/glossary', methods=['GET', 'PUT'])
def api_global_glossary():
    user_uid = g.current_user['uid']
    if request.method == 'GET':
        rows = db.get_glossary(user_uid, None)
        return jsonify({
            'status': 'success',
            'glossary': db.to_translator_glossary(rows),
        })
    data = request.get_json(silent=True) or {}
    entries = data.get('glossary', [])
    saved = db.save_glossary(user_uid, None, entries, replace=True)
    return jsonify({
        'status': 'success',
        'glossary': db.to_translator_glossary(saved),
        'count': len(saved),
    })
