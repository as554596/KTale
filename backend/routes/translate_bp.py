# -*- coding: utf-8 -*-
"""Translation execution, progress polling, and cooperative stop/resume routes."""
import inspect
import os
from pathlib import Path
import sqlite3
import threading
import time

from flask import Blueprint, g, jsonify, request

import db
from app_state import (
    _maybe_generate_epub_report,
    _resolve_existing_report_path,
    _resolve_llm_config,
    _resolve_prompt,
    clamp_concurrency,
    rate_limit,
    tasks,
)
from language.traditional_converter import normalize_output_language

translate_bp = Blueprint('translate_bp', __name__)


def _start_translation_job(
    task_id,
    project_id,
    user_uid,
    file_path,
    file_type,
    glossary,
    api_key,
    base_url,
    model,
    custom_prompt='',
    max_workers=10,
    batch_size=15,
    delay=0.3,
    use_smart_translator=True,
    source_lang='ko',
    target_lang='zh-HK',
    output_language=None,
    resume=False,
    restart=False,
    post_replace_config=None,
):
    """Create/update SQLite project and launch background translation thread."""
    max_workers = clamp_concurrency(max_workers, default=10)
    try:
        batch_size = max(1, int(batch_size or 15))
    except (TypeError, ValueError):
        batch_size = 15

    effective_lang = normalize_output_language(output_language or target_lang)

    if restart and not resume:
        old_task = tasks.pop(task_id, None)
        old_result = old_task.get('result_file') if old_task else None
        if user_uid and project_id:
            old_proj = db.get_project(project_id, user_uid=user_uid)
            old_result = old_result or ((old_proj or {}).get('meta') or {}).get('result_file')
            db.save_quality_issues(project_id, [], user_uid=user_uid, replace=True)
            try:
                with sqlite3.connect(str(db.get_db_path())) as conn:
                    conn.execute("DELETE FROM chunks WHERE project_id = ?", (project_id,))
                    conn.commit()
            except Exception as e:
                print(f"[restart] Warning clearing SQLite chunks: {e}")
        stale_report = _resolve_existing_report_path(old_result or '', file_path)
        if stale_report and os.path.exists(stale_report):
            try:
                os.remove(stale_report)
            except OSError:
                pass

    existing = tasks.get(task_id) if (resume and not restart) else None
    checkpoint = (existing.get('checkpoint') or {}) if existing else {}
    checkpoint.setdefault('completed_paragraphs', {})
    checkpoint.setdefault('total_paragraphs', 0)

    if user_uid:
        db.create_project(
            user_uid=user_uid,
            filename=os.path.basename(file_path),
            file_type=file_type,
            source_lang=source_lang,
            target_lang=effective_lang,
            status='running' if resume else 'processing',
            project_id=project_id,
            meta={
                'file_path': file_path,
                'task_id': task_id,
                'max_workers': max_workers,
                'batch_size': batch_size,
                'custom_prompt': custom_prompt,
                'use_smart_translator': use_smart_translator,
                'output_language': effective_lang,
                **({'result_file': None, 'stats': {}} if restart and not resume else {}),
            },
        )
        if glossary:
            db.save_glossary(user_uid, project_id, glossary, replace=True)
        else:
            saved_glossary = db.get_glossary(user_uid, project_id)
            if saved_glossary:
                glossary = db.to_translator_glossary(saved_glossary)

    cancel_event = (existing.get('cancel_event') if existing else None) or threading.Event()
    cancel_event.clear()

    prev_done = len(checkpoint.get('completed_paragraphs', {}))
    prev_total = checkpoint.get('total_paragraphs') or (100 if not resume else prev_done)
    if user_uid and resume and prev_done == 0:
        proj = db.get_project(project_id, user_uid=user_uid)
        if proj:
            prog = proj.get('progress') or {}
            prev_done = prog.get('completed_chunks', 0)
            prev_total = prog.get('total_chunks', 0) or prev_total

    now_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    tasks[task_id] = {
        'stage': 'translate',
        'step': 'translate',
        'step_label': '正文翻譯中',
        'last_activity_at': now_iso,
        'user_uid': user_uid,
        'status': 'running' if resume else 'processing',
        'cancel_event': cancel_event,
        'project_id': project_id if user_uid else None,
        'progress': {
            'current': prev_done,
            'processed': prev_done,
            'total': prev_total,
            'percent': int((prev_done / prev_total) * 100) if prev_total else 0,
            'message': f'恢復翻譯中 ({prev_done}/{prev_total})...' if resume else '準備中...',
        },
        'file_path': file_path,
        'file_type': file_type,
        'result_file': existing.get('result_file') if existing else None,
        'error': None,
        'stats': (existing.get('stats') or {}) if existing else {},
        'params': {
            'file_path': file_path,
            'file_type': file_type,
            'glossary': list(glossary or []),
            'custom_prompt': custom_prompt,
            'max_workers': max_workers,
            'batch_size': batch_size,
            'delay': delay,
            'use_smart_translator': use_smart_translator,
            'source_lang': source_lang,
            'target_lang': effective_lang,
            'output_language': effective_lang,
        },
        'checkpoint': checkpoint,
    }

    class _TaskCancelledError(Exception):
        pass

    def translate_task():
        output_path = None
        try:
            def progress_callback(prog):
                tasks[task_id]['progress'] = prog
                tasks[task_id]['last_activity_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                msg_low = str((prog or {}).get('message') or '')
                if '質量' in msg_low or '校對' in msg_low or '檢查' in msg_low:
                    tasks[task_id]['step'] = 'quality_check'
                    tasks[task_id]['step_label'] = '漏翻與質量檢查'
                elif '術語' in msg_low:
                    tasks[task_id]['step'] = 'extract'
                    tasks[task_id]['step_label'] = '術語提取'
                else:
                    tasks[task_id]['step'] = 'translate'
                    tasks[task_id]['step_label'] = '正文翻譯中'
                if 'stats' in prog:
                    tasks[task_id]['stats'] = prog['stats']

            def streaming_callback(prog):
                progress_callback(prog)
                if cancel_event.is_set():
                    raise _TaskCancelledError()

            if use_smart_translator and file_type == 'txt':
                from smart_translator_txt import translate_txt_smart

                kwargs = {
                    'callback': progress_callback,
                    'base_url': base_url,
                    'model': model,
                    'batch_size': batch_size,
                    'custom_prompt': custom_prompt,
                    'project_id': project_id if user_uid else None,
                    'user_uid': user_uid,
                }
                sig_params = inspect.signature(translate_txt_smart).parameters
                if 'should_stop' in sig_params:
                    kwargs['should_stop'] = cancel_event.is_set
                if 'initial_results' in sig_params:
                    kwargs['initial_results'] = list((checkpoint.get('completed_paragraphs') or {}).values())
                if 'checkpoint_out' in sig_params:
                    kwargs['checkpoint_out'] = checkpoint
                if 'max_workers' in sig_params:
                    kwargs['max_workers'] = max_workers
                if 'target_lang' in sig_params:
                    kwargs['target_lang'] = effective_lang
                if 'output_language' in sig_params:
                    kwargs['output_language'] = effective_lang
                if 'ignore_cache' in sig_params:
                    kwargs['ignore_cache'] = bool(restart and not resume)
                if 'post_replace_config' in sig_params and post_replace_config is not None:
                    kwargs['post_replace_config'] = post_replace_config

                output_path, stats = translate_txt_smart(
                    file_path,
                    glossary,
                    api_key,
                    **kwargs,
                )
                tasks[task_id]['stats'] = stats

            elif file_type == 'epub':
                from translator import translate_epub_streaming

                epub_sig = inspect.signature(translate_epub_streaming).parameters
                kwargs = {
                    'callback': progress_callback if 'should_stop' in epub_sig else streaming_callback,
                    'base_url': base_url,
                    'model': model,
                    'max_workers': max_workers,
                    'batch_size': batch_size,
                    'delay': delay,
                    'custom_prompt': custom_prompt,
                }
                if 'should_stop' in epub_sig:
                    kwargs['should_stop'] = cancel_event.is_set
                if 'checkpoint_out' in epub_sig:
                    kwargs['checkpoint_out'] = checkpoint
                if 'project_id' in epub_sig:
                    kwargs['project_id'] = project_id if user_uid else None
                if 'user_uid' in epub_sig:
                    kwargs['user_uid'] = user_uid
                if 'ignore_cache' in epub_sig:
                    kwargs['ignore_cache'] = bool(restart and not resume)
                if 'target_lang' in epub_sig:
                    kwargs['target_lang'] = effective_lang
                if 'output_language' in epub_sig:
                    kwargs['output_language'] = effective_lang
                if 'post_replace_config' in epub_sig and post_replace_config is not None:
                    kwargs['post_replace_config'] = post_replace_config
                output_path = translate_epub_streaming(file_path, glossary, api_key, **kwargs)
                _maybe_generate_epub_report(
                    file_path, output_path, glossary=glossary, stats=tasks[task_id].get('stats'),
                    source_lang=source_lang, target_lang=effective_lang,
                )

            elif file_type == 'txt':
                from txt_translator import translate_txt_streaming

                kwargs = {
                    'callback': streaming_callback,
                    'base_url': base_url,
                    'model': model,
                    'batch_size': batch_size,
                    'custom_prompt': custom_prompt,
                }
                txt_sig = inspect.signature(translate_txt_streaming).parameters
                if 'should_stop' in txt_sig:
                    kwargs['should_stop'] = cancel_event.is_set
                if 'max_workers' in txt_sig:
                    kwargs['max_workers'] = max_workers
                output_path = translate_txt_streaming(file_path, glossary, api_key, **kwargs)

            else:
                raise Exception(f"不支持的文件類型: {file_type}")

            was_stopped = cancel_event.is_set() or bool(tasks[task_id].get('stats', {}).get('stopped'))
            if was_stopped:
                prog = tasks[task_id].get('progress') or {}
                done = prog.get('processed', prog.get('current', 0))
                total = prog.get('total', done)
                prog['message'] = f'已手動停止（已完成 {done}/{total}，已保留目前進度）'
                if user_uid:
                    db.update_project(
                        project_id,
                        user_uid=user_uid,
                        status='stopped',
                        meta={
                            'result_file': output_path,
                            'stats': tasks[task_id].get('stats', {}),
                        },
                    )
                tasks[task_id]['result_file'] = output_path
                tasks[task_id]['progress'] = prog
                tasks[task_id]['status'] = 'stopped'
                tasks[task_id]['step'] = 'stopped'
                tasks[task_id]['step_label'] = '已手動停止'
                tasks[task_id]['last_activity_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                return

            if user_uid:
                stats_for_db = dict(tasks[task_id].get('stats') or {})
                if isinstance(stats_for_db.get('failed_nodes'), list) and len(stats_for_db['failed_nodes']) > 500:
                    stats_for_db['failed_nodes'] = stats_for_db['failed_nodes'][:500]
                if isinstance(stats_for_db.get('error_logs'), list) and len(stats_for_db['error_logs']) > 200:
                    stats_for_db['error_logs'] = stats_for_db['error_logs'][:200]
                db.update_project(
                    project_id,
                    user_uid=user_uid,
                    status='completed',
                    meta={
                        'result_file': output_path,
                        'stats': stats_for_db,
                    },
                )
            tasks[task_id]['result_file'] = output_path
            tasks[task_id]['status'] = 'completed'

        except _TaskCancelledError:
            if file_type == 'epub' and file_path:
                candidate = output_path or f"{Path(file_path).with_suffix('')}_translated.epub"
                if os.path.exists(candidate):
                    output_path = candidate
                    _maybe_generate_epub_report(
                        file_path, output_path, glossary=glossary, stats=tasks[task_id].get('stats'),
                        source_lang=source_lang, target_lang=effective_lang,
                    )
            prog = tasks[task_id].get('progress') or {}
            done = prog.get('processed', prog.get('current', 0))
            total = prog.get('total', done)
            prog['message'] = f'已手動停止（已完成 {done}/{total}，已保留目前進度）'
            if user_uid:
                db.update_project(
                    project_id,
                    user_uid=user_uid,
                    status='stopped',
                    meta={'stats': tasks[task_id].get('stats', {})},
                )
            tasks[task_id]['result_file'] = output_path
            tasks[task_id]['progress'] = prog
            tasks[task_id]['status'] = 'stopped'
        except Exception as e:
            if user_uid:
                db.update_project(
                    project_id,
                    user_uid=user_uid,
                    status='error',
                    meta={'error': str(e)},
                )
            tasks[task_id]['error'] = str(e)
            tasks[task_id]['status'] = 'error'

    thread = threading.Thread(target=translate_task)
    thread.daemon = True
    thread.start()


@translate_bp.route('/api/translate', methods=['POST'])
@rate_limit
def translate():
    """Start a translation task (EPUB or TXT) - supports both Guest Mode and Login Mode"""
    data = request.get_json(silent=True) or {}
    resume_id = (data.get('resume_task_id') or '').strip()
    if resume_id:
        return _resume_in_memory_or_project_task(resume_id, data)

    user_uid = g.current_user['uid'] if g.current_user else None
    task_id = data.get('task_id') or f'task_{int(time.time() * 1000)}'
    project_id = data.get('project_id') or task_id
    file_path = data.get('file')
    file_type = data.get('file_type')
    glossary = data.get('glossary', [])
    api_key, base_url, model = _resolve_llm_config(data, user_uid=user_uid, role='translate')
    custom_prompt = _resolve_prompt(data, user_uid=user_uid, category='translation')
    max_workers = data.get('max_workers', 10)
    batch_size = data.get('batch_size', 15)
    delay = data.get('delay', 0.3)
    use_smart_translator = data.get('use_smart_translator', True)
    source_lang = data.get('source_lang', 'ko')
    output_language = normalize_output_language(
        data.get('output_language') or data.get('target_lang') or 'zh-HK'
    )
    target_lang = output_language
    restart = bool(data.get('restart') or data.get('reset'))
    raw_post_replace = data.get('post_replace_config')
    post_replace_cfg = None
    if isinstance(raw_post_replace, dict):
        from language.traditional_converter import sanitize_post_replace_config
        post_replace_cfg = sanitize_post_replace_config(raw_post_replace)

    if user_uid and db.check_project_ownership(project_id, user_uid) == 'forbidden':
        return jsonify({'status': 'error', 'error': '無權訪問該專案'}), 403

    if not api_key:
        err = 'API key required in guest mode' if not user_uid else '需要 API Key'
        return jsonify({'status': 'error', 'error': err}), 400

    if not file_path:
        return jsonify({'status': 'error', 'error': '沒有文件'}), 400

    _start_translation_job(
        task_id=task_id,
        project_id=project_id,
        user_uid=user_uid,
        file_path=file_path,
        file_type=file_type,
        glossary=glossary,
        api_key=api_key,
        base_url=base_url,
        model=model,
        custom_prompt=custom_prompt,
        max_workers=max_workers,
        batch_size=batch_size,
        delay=delay,
        use_smart_translator=use_smart_translator,
        source_lang=source_lang,
        target_lang=target_lang,
        output_language=output_language,
        restart=restart,
        post_replace_config=post_replace_cfg,
    )

    return jsonify({
        'status': 'success',
        'task_id': task_id,
        'project_id': project_id if user_uid else None,
        'message': '翻譯任務已啟動（智能模式）' if use_smart_translator else '翻譯任務已啟動',
    })


@translate_bp.route('/api/progress/<task_id>', methods=['GET'])
def get_progress(task_id):
    """Query task progress (from memory or SQLite project record)"""
    user_uid = g.current_user['uid'] if g.current_user else None
    if task_id in tasks:
        task = tasks[task_id]
        owner = task.get('user_uid')
        if owner is not None:
            if not user_uid:
                return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
            if owner != user_uid:
                return jsonify({'status': 'error', 'error': '無權訪問該任務'}), 403
        raw_stats = task.get('stats')
        if task.get('status') in ('processing', 'running', 'stopping') and isinstance(raw_stats, dict):
            live_stats = {
                'total_paragraphs': raw_stats.get('total_paragraphs', 0),
                'translated': raw_stats.get('translated', 0),
                'retried': raw_stats.get('retried', 0),
                'failed': raw_stats.get('failed', 0),
                'error_logs': list((raw_stats.get('error_logs') or [])[-50:]),
            }
        else:
            live_stats = raw_stats
        return jsonify({
            'status': task['status'],
            'project_id': task.get('project_id'),
            'progress': task.get('progress', {}),
            'result_file': task.get('result_file'),
            'result': task.get('result'),
            'stats': live_stats,
            'error': task.get('error'),
            'step': task.get('step') or ('completed' if task.get('status') == 'completed' else 'translate'),
            'step_label': task.get('step_label') or ('已完成' if task.get('status') == 'completed' else '正文翻譯中'),
            'last_activity_at': task.get('last_activity_at'),
        })

    if not user_uid:
        if db.check_project_ownership(task_id, '') != 'not_found':
            return jsonify({'status': 'error', 'error': 'Unauthorized'}), 401
        return jsonify({'status': 'error', 'error': '任務不存在'}), 404

    ownership = db.check_project_ownership(task_id, user_uid)
    if ownership == 'forbidden':
        return jsonify({'status': 'error', 'error': '無權訪問該專案'}), 403

    project = db.get_project(task_id, user_uid=user_uid)
    if project:
        meta = project.get('meta', {})
        prog = project.get('progress', {})
        return jsonify({
            'status': project['status'],
            'project_id': project['id'],
            'progress': {
                'current': prog.get('completed_chunks', 0),
                'processed': prog.get('completed_chunks', 0),
                'total': prog.get('total_chunks', 0),
                'percent': prog.get('percent', 0),
                'message': f"狀態: {project['status']}",
            },
            'result_file': meta.get('result_file'),
            'stats': meta.get('stats'),
            'error': meta.get('error'),
            'step': 'completed' if project['status'] == 'completed' else project['status'],
            'step_label': '已完成' if project['status'] == 'completed' else project['status'],
            'last_activity_at': project.get('updated_at'),
        })

    return jsonify({'status': 'error', 'error': '任務不存在'}), 404


@translate_bp.route('/api/tasks/<task_id>/stop', methods=['POST'])
@translate_bp.route('/api/jobs/<task_id>/stop', methods=['POST'])
def stop_task(task_id):
    """Cooperatively cancel an in-flight task across any stage (enforcing user_uid ownership)."""
    caller_uid = g.current_user['uid'] if g.current_user else None

    if task_id in tasks:
        task = tasks[task_id]
        owner = task.get('user_uid')
        if owner is not None and owner != caller_uid:
            return jsonify({'ok': False, 'status': 'error', 'error': '無權停止該任務'}), 403

        if task['status'] in ('completed', 'error', 'stopped'):
            return jsonify({'ok': True, 'task_id': task_id, 'status': task['status']})

        cancel_event = task.get('cancel_event')
        if cancel_event:
            cancel_event.set()
        task['status'] = 'stopping'
        if isinstance(task.get('progress'), dict):
            task['progress']['message'] = '正在停止...'

        proj_id = task.get('project_id')
        if owner and proj_id:
            db.update_project(proj_id, user_uid=owner, status='stopping')

        return jsonify({'ok': True, 'task_id': task_id, 'status': 'stopping'})

    ownership = db.check_project_ownership(task_id, caller_uid or '')
    if ownership == 'not_found':
        return jsonify({'ok': False, 'status': 'error', 'error': '任務不存在'}), 404
    if ownership == 'forbidden':
        return jsonify({'ok': False, 'status': 'error', 'error': '無權停止該任務'}), 403

    project = db.get_project(task_id, user_uid=caller_uid)
    current_status = (project or {}).get('status', 'stopped')
    if current_status in ('processing', 'running'):
        db.update_project(task_id, user_uid=caller_uid, status='stopped')
        current_status = 'stopped'
    return jsonify({'ok': True, 'task_id': task_id, 'status': current_status})


def _resume_in_memory_or_project_task(task_id, data=None):
    """Resume a stopped task (Stages 1/2/3/Quality Check) or persisted SQLite project."""
    from routes.glossary_bp import _start_extract_task, _start_review_task
    from routes.quality_bp import _execute_quality_batch_retry

    data = data or {}
    caller_uid = g.current_user['uid'] if g.current_user else None
    task = tasks.get(task_id)

    if task:
        owner = task.get('user_uid')
        if owner is not None and owner != caller_uid:
            return jsonify({'ok': False, 'status': 'error', 'error': '無權恢復該任務'}), 403

        if task.get('status') == 'completed':
            return jsonify({'ok': True, 'task_id': task_id, 'status': 'completed'})
        if task.get('status') in ('processing', 'running'):
            return jsonify({'ok': True, 'task_id': task_id, 'status': task['status']})

        stage = task.get('stage') or 'translate'
        params = task.get('params') or {}
        role = 'extract' if stage == 'extract' else ('review' if stage == 'review' else 'translate')
        api_key, base_url, model = _resolve_llm_config(data, user_uid=caller_uid, role=role)
        if not api_key:
            err = 'API key required in guest mode' if not caller_uid else '需要 API Key'
            return jsonify({'ok': False, 'status': 'error', 'error': err}), 400

        if stage == 'extract':
            files = params.get('files') or []
            if not files:
                return jsonify({'ok': False, 'status': 'error', 'error': '沒有可恢復的文件'}), 400
            resolved_prompt = _resolve_prompt(data, user_uid=caller_uid, category='glossary') or params.get('custom_prompt', '')
            _start_extract_task(
                task_id=task_id,
                files=files,
                api_key=api_key,
                base_url=base_url,
                model=model,
                custom_prompt=resolved_prompt,
                output_language=data.get('output_language', params.get('output_language', 'zh-HK')),
                concurrency=data.get('concurrency', params.get('concurrency', 1)),
                batch_size=data.get('batch_size', params.get('batch_size', 3000)),
                user_uid=caller_uid,
                project_id=params.get('project_id'),
                project_ids=params.get('project_ids'),
                resume=True,
                existing_glossary=params.get('existing_glossary'),
                incremental=bool(params.get('incremental', False)),
            )
            return jsonify({
                'ok': True,
                'status': 'running',
                'task_id': task_id,
                'progress': tasks[task_id].get('progress', {}),
            })

        if stage == 'review':
            glossary = params.get('glossary') or []
            if not glossary:
                return jsonify({'ok': False, 'status': 'error', 'error': '術語表為空'}), 400
            resolved_prompt = (
                _resolve_prompt(data, user_uid=caller_uid, category='quality')
                or _resolve_prompt(data, user_uid=caller_uid, category='glossary')
                or params.get('custom_prompt', '')
            )
            _start_review_task(
                task_id=task_id,
                glossary=glossary,
                api_key=api_key,
                base_url=base_url,
                model=model,
                novel_background=data.get('novel_background', params.get('novel_background', '')),
                custom_prompt=resolved_prompt,
                output_language=data.get('output_language', params.get('output_language', 'zh-HK')),
                concurrency=data.get('concurrency', params.get('concurrency', 1)),
                batch_size=data.get('batch_size', params.get('batch_size', 10)),
                user_uid=caller_uid,
                project_id=params.get('project_id'),
                project_ids=params.get('project_ids'),
                resume=True,
                source_files=params.get('source_files'),
                only_new=bool(params.get('only_new', False)),
                locked_indices=params.get('locked_indices'),
                auto_unify=bool(data.get('auto_unify', params.get('auto_unify', True))),
            )
            return jsonify({
                'ok': True,
                'status': 'running',
                'task_id': task_id,
                'progress': tasks[task_id].get('progress', {}),
            })

        if stage == 'quality_batch':
            paragraphs = data.get('paragraphs') or params.get('paragraphs') or []
            glossary = data.get('glossary') if data.get('glossary') is not None else (params.get('glossary') or [])
            custom_prompt = _resolve_prompt(data, user_uid=caller_uid, category='quality') or params.get('custom_prompt', '')
            return _execute_quality_batch_retry(
                batch_task_id=task_id,
                paragraphs=paragraphs,
                glossary=glossary,
                api_key=api_key,
                base_url=base_url,
                model=model,
                custom_prompt=custom_prompt,
                output_language=data.get('output_language', params.get('output_language', 'zh-HK')),
                batch_size=data.get('batch_size', params.get('batch_size', 5)),
                concurrency=data.get('concurrency', data.get('max_workers', params.get('concurrency', 1))),
                user_uid=caller_uid,
                resume=True,
            )

        file_path = params.get('file_path') or task.get('file_path')
        file_type = params.get('file_type') or task.get('file_type')
        if not file_path or not os.path.exists(file_path):
            return jsonify({'ok': False, 'status': 'error', 'error': '源文件不存在，無法繼續'}), 400
        resolved_prompt = _resolve_prompt(data, user_uid=caller_uid, category='translation') or params.get('custom_prompt', '')
        res_lang = normalize_output_language(
            data.get('output_language') or params.get('output_language') or params.get('target_lang') or 'zh-HK'
        )
        _start_translation_job(
            task_id=task_id,
            project_id=task.get('project_id') or task_id,
            user_uid=caller_uid,
            file_path=file_path,
            file_type=file_type,
            glossary=params.get('glossary') or [],
            api_key=api_key,
            base_url=base_url,
            model=model,
            custom_prompt=resolved_prompt,
            max_workers=params.get('max_workers', 10),
            batch_size=params.get('batch_size', 20),
            delay=params.get('delay', 0.3),
            use_smart_translator=params.get('use_smart_translator', True),
            source_lang=params.get('source_lang', 'ko'),
            target_lang=res_lang,
            output_language=res_lang,
            resume=True,
        )
        return jsonify({
            'ok': True,
            'status': 'running',
            'task_id': task_id,
            'project_id': task.get('project_id'),
            'progress': tasks[task_id].get('progress', {}),
        })

    ownership = db.check_project_ownership(task_id, caller_uid or '')
    if ownership == 'not_found':
        return jsonify({'ok': False, 'status': 'error', 'error': '任務不存在'}), 404
    if ownership == 'forbidden':
        return jsonify({'ok': False, 'status': 'error', 'error': '無權恢復該任務'}), 403

    project = db.get_project(task_id, user_uid=caller_uid)
    meta = (project or {}).get('meta', {})
    file_path = data.get('file') or meta.get('file_path')
    file_type = data.get('file_type') or (project or {}).get('file_type')
    if not file_path or not os.path.exists(file_path):
        return jsonify({'ok': False, 'status': 'error', 'error': '源文件不存在，無法繼續'}), 400

    api_key, base_url, model = _resolve_llm_config(data, user_uid=caller_uid, role='translate')
    if not api_key:
        return jsonify({'ok': False, 'status': 'error', 'error': '需要 API Key'}), 400

    glossary = data.get('glossary')
    if glossary is None:
        glossary = db.to_translator_glossary(db.get_glossary(caller_uid, task_id))
    resolved_prompt = _resolve_prompt(data, user_uid=caller_uid, category='translation') or meta.get('custom_prompt', '')
    res_lang = normalize_output_language(
        data.get('output_language') or meta.get('output_language') or project.get('target_lang', 'zh-HK')
    )
    _start_translation_job(
        task_id=task_id,
        project_id=task_id,
        user_uid=caller_uid,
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
        target_lang=res_lang,
        output_language=res_lang,
        resume=True,
    )
    return jsonify({
        'ok': True,
        'status': 'running',
        'task_id': task_id,
        'project_id': task_id,
        'progress': tasks[task_id].get('progress', {}),
    })


@translate_bp.route('/api/tasks/<task_id>/resume', methods=['POST'])
@translate_bp.route('/api/jobs/<task_id>/resume', methods=['POST'])
@rate_limit
def resume_task(task_id):
    """Resume a stopped task from its saved checkpoint across any stage."""
    data = request.get_json(silent=True) or {}
    return _resume_in_memory_or_project_task(task_id, data)


@translate_bp.route('/api/tasks/<task_id>/retry-failed', methods=['POST'])
@rate_limit
def retry_failed_task(task_id):
    """Retry ONLY failed batches/paragraphs for extract, review, or translate tasks."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import json
    from app_state import _build_openai_client

    data = request.get_json(silent=True) or {}
    caller_uid = g.current_user['uid'] if g.current_user else None

    task = tasks.get(task_id)
    if task is not None:
        owner = task.get('user_uid')
        if owner is not None:
            if not caller_uid:
                return jsonify({'ok': False, 'status': 'error', 'error': 'Unauthorized'}), 401
            if owner != caller_uid:
                return jsonify({'ok': False, 'status': 'error', 'error': '無權重試該任務'}), 403

        stage = task.get('stage') or 'translate'
        if stage in ('extract', 'review'):
            return _resume_in_memory_or_project_task(task_id, data)

        params = task.get('params') or {}
        file_type = params.get('file_type') or task.get('file_type') or 'txt'
        use_smart = params.get('use_smart_translator', True)
        if file_type != 'epub' and use_smart:
            return _resume_in_memory_or_project_task(task_id, data)

        file_path = params.get('file_path') or task.get('file_path')
        output_path = task.get('result_file')
        project_id = task.get('project_id')
        glossary = params.get('glossary') or []
        prev_stats = dict(task.get('stats') or {})
        custom_prompt = _resolve_prompt(data, user_uid=caller_uid, category='translation') or params.get('custom_prompt', '')
        max_workers = clamp_concurrency(data.get('max_workers', params.get('max_workers', 10)), default=10)
        batch_size = max(1, int(data.get('batch_size', params.get('batch_size', 15)) or 15))
        eff_lang = normalize_output_language(
            data.get('output_language') or params.get('output_language') or params.get('target_lang') or 'zh-HK'
        )
        source_lang = params.get('source_lang', 'ko')
    else:
        ownership = db.check_project_ownership(task_id, caller_uid or '')
        if ownership == 'not_found':
            return jsonify({'ok': False, 'status': 'error', 'error': '任務不存在'}), 404
        if ownership == 'forbidden':
            return jsonify({'ok': False, 'status': 'error', 'error': '無權重試該任務'}), 403
        project = db.get_project(task_id, user_uid=caller_uid)
        meta = (project or {}).get('meta') or {}
        file_type = (project or {}).get('file_type') or 'txt'
        use_smart = meta.get('use_smart_translator', True)
        if file_type != 'epub' and use_smart:
            return _resume_in_memory_or_project_task(task_id, data)
        file_path = meta.get('file_path')
        output_path = meta.get('result_file')
        project_id = task_id
        glossary = db.to_translator_glossary(db.get_glossary(caller_uid, task_id))
        prev_stats = dict(meta.get('stats') or {})
        custom_prompt = _resolve_prompt(data, user_uid=caller_uid, category='translation') or meta.get('custom_prompt', '')
        max_workers = clamp_concurrency(data.get('max_workers', meta.get('max_workers', 10)), default=10)
        batch_size = max(1, int(data.get('batch_size', meta.get('batch_size', 15)) or 15))
        eff_lang = normalize_output_language(
            data.get('output_language') or meta.get('output_language') or (project or {}).get('target_lang', 'zh-HK')
        )
        source_lang = (project or {}).get('source_lang', 'ko')

    api_key, base_url, model = _resolve_llm_config(data, user_uid=caller_uid, role='translate')
    if not api_key:
        err = 'API key required in guest mode' if not caller_uid else '需要 API Key'
        return jsonify({'ok': False, 'status': 'error', 'error': err}), 400

    # EPUB selective retry: gather failed nodes from stats or quality report
    retry_items = []
    seen_node_keys = set()
    for fn in (prev_stats.get('failed_nodes') or []):
        if not isinstance(fn, dict) or not fn.get('original'):
            continue
        key = (fn.get('file') or '', int(fn.get('index', 0)))
        if key not in seen_node_keys:
            seen_node_keys.add(key)
            retry_items.append({
                'index': int(fn.get('index', 0)),
                'node_index': int(fn.get('node_index', fn.get('index', 0))),
                'file': fn.get('file') or '',
                'type': fn.get('type') or 'p',
                'original': fn.get('original', ''),
            })

    if not retry_items and output_path:
        report_path = _resolve_existing_report_path(output_path, file_path or '')
        if report_path and os.path.exists(report_path):
            try:
                with open(report_path, 'r', encoding='utf-8') as rf:
                    rep = json.load(rf)
                for p in (rep.get('all_paragraphs') or rep.get('low_quality_paragraphs') or []):
                    types = p.get('issue_types') or []
                    if any(t in ('untranslated', 'hangul_leak', 'empty', 'anomaly') for t in types):
                        orig = p.get('original') or p.get('source_text') or ''
                        if orig:
                            nidx = int(p.get('node_index', p.get('index', 0)))
                            key = (p.get('chapter_href') or '', nidx)
                            if key not in seen_node_keys:
                                seen_node_keys.add(key)
                                retry_items.append({
                                    'index': int(p.get('index', 0)),
                                    'node_index': nidx,
                                    'file': p.get('chapter_href') or '',
                                    'type': 'p',
                                    'original': orig,
                                })
            except Exception:
                pass

    if not retry_items or not output_path or not os.path.exists(output_path):
        return jsonify({'ok': False, 'status': 'error', 'error': '沒有可重試的失敗項目（或找不到輸出 EPUB）'}), 400

    cancel_event = threading.Event()
    tasks[task_id] = {
        **(task or {}),
        'stage': 'translate',
        'user_uid': caller_uid,
        'status': 'running',
        'cancel_event': cancel_event,
        'project_id': project_id if caller_uid else None,
        'file_path': file_path,
        'file_type': file_type,
        'result_file': output_path,
        'error': None,
        'progress': {
            'current': 0,
            'processed': 0,
            'total': len(retry_items),
            'percent': 0,
            'message': f'重試失敗項目 (0/{len(retry_items)})...',
        },
        'stats': prev_stats,
    }

    def _run_epub_retry_failed():
        try:
            from translator import _translate_batch_with_status
            from smart_translator import apply_epub_quality_edits

            client = _build_openai_client(api_key, base_url, max_concurrency=max_workers)
            glossary_dict = {t['src']: t['dst'] for t in glossary if t.get('src') and t.get('dst')}
            glossary_notes = {
                t['src']: (t.get('info') or t.get('category') or '')
                for t in glossary if t.get('src') and (t.get('info') or t.get('category'))
            }
            sibling_notes = {
                t['src']: t.get('sibling_note')
                for t in glossary if t.get('src') and t.get('sibling_note')
            }
            batches = [
                retry_items[i:i + batch_size]
                for i in range(0, len(retry_items), batch_size)
            ]
            edits = []
            still_failed_nodes = []
            still_failed_logs = []
            retried_extra = 0
            done_cnt = 0
            state_lock = threading.Lock()

            def _do_batch(batch):
                if cancel_event.is_set():
                    return batch, [it['original'] for it in batch], '已手動停止', 0
                texts = [it['original'] for it in batch]
                trans_texts, err_msg, r_cnt = _translate_batch_with_status(
                    client,
                    model,
                    texts,
                    glossary_dict,
                    custom_prompt,
                    should_stop=cancel_event.is_set,
                    output_language=eff_lang,
                    glossary_notes=glossary_notes,
                    sibling_notes=sibling_notes,
                )
                return batch, trans_texts, err_msg, r_cnt

            pool_size = min(max_workers, max(1, len(batches)))
            with ThreadPoolExecutor(max_workers=pool_size) as ex:
                futures = [ex.submit(_do_batch, b) for b in batches]
                for fut in as_completed(futures):
                    batch, trans_texts, err_msg, r_cnt = fut.result()
                    with state_lock:
                        done_cnt += len(batch)
                        retried_extra += r_cnt
                        if err_msg:
                            first_i = batch[0]['index']
                            last_i = batch[-1]['index']
                            lbl = f"節點 #{first_i + 1}" if len(batch) == 1 else f"節點 #{first_i + 1}–#{last_i + 1} ({len(batch)} 段)"
                            if len(still_failed_logs) < 200:
                                still_failed_logs.append({'index': first_i, 'label': lbl, 'reason': err_msg})
                            for it in batch:
                                if len(still_failed_nodes) < 500:
                                    still_failed_nodes.append({**it, 'reason': err_msg})
                        else:
                            for it, t_text in zip(batch, trans_texts):
                                edits.append({
                                    'index': it['index'],
                                    'node_index': it.get('node_index', it['index']),
                                    'chapter_href': it.get('file') or '',
                                    'translated_text': t_text,
                                    'text': t_text,
                                })
                        tasks[task_id]['progress'] = {
                            'current': done_cnt,
                            'processed': done_cnt,
                            'total': len(retry_items),
                            'percent': int((done_cnt / len(retry_items)) * 100) if retry_items else 100,
                            'message': f'重試失敗項目 ({done_cnt}/{len(retry_items)})...',
                        }

            if edits:
                apply_epub_quality_edits(output_path, edits)
            if file_path and os.path.exists(file_path):
                _maybe_generate_epub_report(
                    file_path, output_path, glossary=glossary, stats=prev_stats,
                    source_lang=source_lang, target_lang=eff_lang,
                )

            new_stats = {
                'total_paragraphs': prev_stats.get('total_paragraphs') or len(retry_items),
                'translated': (prev_stats.get('translated') or 0) + len(edits),
                'retried': (prev_stats.get('retried') or 0) + len(edits) + retried_extra,
                'failed': len(still_failed_nodes),
                'error_logs': still_failed_logs,
                'failed_nodes': still_failed_nodes,
            }
            tasks[task_id]['stats'] = new_stats
            tasks[task_id]['status'] = 'stopped' if cancel_event.is_set() else 'completed'
            tasks[task_id]['progress'] = {
                'current': len(retry_items),
                'processed': len(retry_items),
                'total': len(retry_items),
                'percent': 100,
                'message': f'失敗項目重試完成（成功 {len(edits)}，仍失敗 {len(still_failed_nodes)}）',
            }
            if caller_uid and project_id:
                db.update_project(
                    project_id,
                    user_uid=caller_uid,
                    status=tasks[task_id]['status'],
                    meta={'result_file': output_path, 'stats': new_stats},
                )
        except Exception as exc:
            tasks[task_id]['status'] = 'error'
            tasks[task_id]['error'] = str(exc)

    t = threading.Thread(target=_run_epub_retry_failed, daemon=True)
    t.start()
    return jsonify({
        'ok': True,
        'status': 'running',
        'task_id': task_id,
        'project_id': project_id,
        'retry_count': len(retry_items),
        'progress': tasks[task_id].get('progress', {}),
    })
