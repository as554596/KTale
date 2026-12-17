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

    tasks[task_id] = {
        'stage': 'translate',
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
                    'callback': streaming_callback,
                    'base_url': base_url,
                    'model': model,
                    'max_workers': max_workers,
                    'batch_size': batch_size,
                    'delay': delay,
                    'custom_prompt': custom_prompt,
                }
                if 'should_stop' in epub_sig:
                    kwargs['should_stop'] = cancel_event.is_set
                if 'target_lang' in epub_sig:
                    kwargs['target_lang'] = effective_lang
                if 'output_language' in epub_sig:
                    kwargs['output_language'] = effective_lang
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
                return

            if user_uid:
                db.update_project(
                    project_id,
                    user_uid=user_uid,
                    status='completed',
                    meta={
                        'result_file': output_path,
                        'stats': tasks[task_id].get('stats', {}),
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
        return jsonify({
            'status': task['status'],
            'project_id': task.get('project_id'),
            'progress': task.get('progress', {}),
            'result_file': task.get('result_file'),
            'result': task.get('result'),
            'stats': task.get('stats'),
            'error': task.get('error'),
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
            resolved_prompt = _resolve_prompt(data, user_uid=caller_uid, category='glossary') or params.get('custom_prompt', '')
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
