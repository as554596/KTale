"""Whole-book AI proofreading agent: whole-book cast survey + concurrent batch review + resume ledger."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import db
from app_state import _build_openai_client
from language.traditional_converter import normalize_output_language
from quality.prefilter import is_translation_skippable
from quality.quality_checker import ReviewItem, run_ai_review_batch
from quality.reading_assistant import _display_project_title, _load_volume_paragraphs

logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE = 20
DEFAULT_CONCURRENCY = 4
MAX_CONCURRENCY = 20
CONTEXT_BEFORE = 6
CONTEXT_AFTER = 2
SURVEY_MIN_PARAGRAPHS = 40
SURVEY_SAMPLE_SPOTS = 30


def _segment_key(project_id: str, index: int) -> str:
    return f'{project_id}:{index}'


def _parse_survey_json(raw: str) -> Dict[str, Any]:
    text = str(raw or '').strip()
    if text.startswith('```'):
        text = re.sub(r'^```(?:json|JSON)?\s*\n?', '', text)
        text = re.sub(r'\n?```\s*$', '', text).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    start, end = text.find('{'), text.rfind('}')
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start:end + 1])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {'people': [], 'narration': ''}


def load_book_review_segments(
    user_uid: Optional[str],
    project_ids: Sequence[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    """Load ordered paragraphs across selected volumes aligned with quality-report indices."""
    from routes.quality_bp import _authorize_and_locate_report, _rescan_task_report

    volumes: List[Dict[str, Any]] = []
    segments: List[Dict[str, Any]] = []
    glossary_by_pid: Dict[str, List[Dict[str, Any]]] = {}

    clean_ids = [str(pid).strip() for pid in (project_ids or []) if str(pid).strip()]
    for order_idx, pid in enumerate(clean_ids):
        if user_uid and db.check_project_ownership(pid, user_uid) != 'ok':
            continue
        proj = db.get_project(pid, user_uid=user_uid)
        if not proj:
            continue

        meta = proj.get('meta') if isinstance(proj.get('meta'), dict) else {}
        vol_num = proj.get('volume_number') or meta.get('volume_number') or (order_idx + 1)
        has_series = bool(proj.get('series_id') or meta.get('series_id'))
        vol_label = f'第{vol_num}卷' if len(clean_ids) > 1 or has_series else '本書'
        title = _display_project_title(proj)

        g_rows: List[Dict[str, Any]] = []
        if user_uid:
            try:
                g_rows = db.to_translator_glossary(db.get_glossary(user_uid, pid))
            except Exception:
                g_rows = []
        glossary_by_pid[pid] = g_rows

        paras: List[Dict[str, Any]] = []
        ctx, _ = _authorize_and_locate_report(pid, user_uid=user_uid, flask_response=False)
        if ctx:
            rpath = ctx.get('report_path')
            if (not rpath or not os.path.exists(rpath)) and (ctx.get('result_file') or user_uid):
                try:
                    fresh, _ = _rescan_task_report(ctx, pid)
                    if fresh:
                        for idx, p in enumerate(fresh.get('all_paragraphs') or fresh.get('items') or []):
                            src = str(p.get('original') or p.get('source_text') or p.get('source') or '').strip()
                            dst = str(p.get('text') if p.get('text') is not None else (p.get('translated_text') or '')).strip()
                            if src or dst:
                                paras.append({'index': int(p.get('index', idx)), 'source': src, 'translated': dst})
                except Exception as exc:
                    logger.warning('Failed to auto-build report for %s: %s', pid, exc)
            elif rpath and os.path.exists(rpath):
                try:
                    with open(rpath, 'r', encoding='utf-8-sig') as rf:
                        rep = json.load(rf)
                    for idx, p in enumerate(rep.get('all_paragraphs') or rep.get('items') or []):
                        src = str(p.get('original') or p.get('source_text') or p.get('source') or '').strip()
                        dst = str(p.get('text') if p.get('text') is not None else (p.get('translated_text') or '')).strip()
                        if src or dst:
                            paras.append({'index': int(p.get('index', idx)), 'source': src, 'translated': dst})
                except Exception as exc:
                    logger.warning('Failed to read report %s: %s', rpath, exc)

        if not paras:
            paras = _load_volume_paragraphs(proj, user_uid)

        vol_seg_count = 0
        for pos, p in enumerate(paras):
            src = str(p.get('source') or '').strip()
            dst = str(p.get('translated') or '').strip()
            if not dst and not src:
                continue
            if is_translation_skippable(src or dst):
                continue
            p_idx = int(p.get('index', pos))
            segments.append({
                'key': _segment_key(pid, p_idx),
                'project_id': pid,
                'volume_label': vol_label,
                'index': p_idx,
                'src': src,
                'dst': dst,
                'vol_pos': vol_seg_count,
            })
            vol_seg_count += 1

        volumes.append({
            'project_id': pid,
            'volume_label': vol_label,
            'title': title,
            'paragraph_count': vol_seg_count,
        })

    return volumes, segments, glossary_by_pid


def survey_book_cast(
    client: Any,
    model: str,
    segments: Sequence[Dict[str, Any]],
    glossary_by_pid: Mapping[str, List[Dict[str, Any]]],
    target_lang: str = 'zh-HK',
) -> Tuple[Dict[str, Any], int]:
    """Sample spread passages across the book(s) to extract cast gender, fixed names, and narration POV."""
    if len(segments) < 10:
        return {'people': [], 'narration': '', 'brief': ''}, 0

    spots = min(SURVEY_SAMPLE_SPOTS, max(8, len(segments) // 8))
    picked_indices: Set[int] = set()
    for s in range(spots):
        start = (len(segments) * s) // spots
        for offset in range(2):
            idx = start + offset
            if 0 <= idx < len(segments):
                picked_indices.add(idx)

    samples = []
    for idx in sorted(picked_indices)[:45]:
        seg = segments[idx]
        samples.append({
            'id': seg['key'],
            'vol': seg['volume_label'],
            'src': seg['src'][:200],
            'dst': seg['dst'][:220],
        })

    # Include top frequent glossary terms as reference
    merged_gloss: Dict[str, Tuple[str, int]] = {}
    for rows in glossary_by_pid.values():
        for g in rows or ():
            src = str(g.get('src') or '').strip()
            dst = str(g.get('dst') or '').strip()
            freq = int(g.get('frequency') or 1)
            if src and dst:
                prev_dst, prev_f = merged_gloss.get(src, (dst, 0))
                merged_gloss[src] = (prev_dst, prev_f + freq)
    top_gloss = sorted(merged_gloss.items(), key=lambda kv: -kv[1][1])[:40]
    gloss_lines = [f'{src} => {dst}' for src, (dst, _) in top_gloss]

    sys_prompt = (
        '你是小說全書校對的前置人物普查員。請根據全書均勻抽樣段落與高頻術語，整理本書「人物基準帳本」，供後續逐段校對保持人稱、性別與姓名一致。\n'
        '注意：區分「固定姓名/別名」與「臨場稱呼（如老師、閣下、先生）」；不要猜測原文未寫明的性別。\n'
        '只輸出合法 JSON：\n'
        '{\n'
        '  "narration": "全書敘事視角簡述（例：第三人稱限知視角，偶爾切換主角內心）",\n'
        '  "people": [\n'
        '    {"name": "譯名", "src": "原文名(可空)", "gender": "男/女/未知", "aliases": ["別名1"], "note": "身分或關鍵關係"}\n'
        '  ]\n'
        '}'
    )
    user_prompt = (
        '## 高頻術語參考\n' + ('\n'.join(gloss_lines) or '（無）')
        + '\n\n## 全書抽樣段落\n' + json.dumps(samples, ensure_ascii=False)
    )

    tokens = 0
    try:
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[{'role': 'system', 'content': sys_prompt}, {'role': 'user', 'content': user_prompt}],
                temperature=0.1,
                max_tokens=2048,
                response_format={'type': 'json_object'},
            )
        except Exception as exc:
            if any(k in str(exc).lower() for k in ('response_format', 'json_object', '400')):
                resp = client.chat.completions.create(
                    model=model,
                    messages=[{'role': 'system', 'content': sys_prompt}, {'role': 'user', 'content': user_prompt}],
                    temperature=0.1,
                    max_tokens=2048,
                )
            else:
                raise
        raw = str(resp.choices[0].message.content or '') if getattr(resp, 'choices', None) else ''
        usage = getattr(resp, 'usage', None)
        tokens = int(getattr(usage, 'total_tokens', 0) or 0) if usage else 0
        parsed = _parse_survey_json(raw)
    except Exception as exc:
        logger.warning('Full-book cast survey skipped due to error: %s', exc)
        return {'people': [], 'narration': '', 'brief': ''}, tokens

    people_out: List[Dict[str, Any]] = []
    for p in (parsed.get('people') or []):
        if not isinstance(p, dict):
            continue
        name = str(p.get('name') or '').strip()
        if not name:
            continue
        aliases = [str(a).strip() for a in (p.get('aliases') or []) if str(a).strip()]
        people_out.append({
            'name': name,
            'src': str(p.get('src') or '').strip(),
            'gender': str(p.get('gender') or '未知').strip(),
            'aliases': aliases[:6],
            'note': str(p.get('note') or '').strip(),
        })
    narration = str(parsed.get('narration') or '').strip()

    brief_lines: List[str] = []
    if narration:
        brief_lines.append(f'【全書敘事視角】{narration}')
    if people_out:
        brief_lines.append('【全書主要人物基準帳本（請以此校對性別與姓名一致）】')
        for p in people_out[:24]:
            alias_str = f"（別名:{'/'.join(p['aliases'])}）" if p['aliases'] else ''
            src_str = f"[{p['src']}]" if p['src'] else ''
            note_str = f"：{p['note']}" if p['note'] else ''
            brief_lines.append(f"- {p['name']}{src_str}（{p['gender']}）{alias_str}{note_str}")

    return {
        'people': people_out,
        'narration': narration,
        'brief': '\n'.join(brief_lines),
    }, tokens


def _build_review_batches(
    segments: Sequence[Dict[str, Any]],
    reviewed_keys: Set[str],
    batch_size: int,
) -> List[Tuple[str, List[ReviewItem], List[ReviewItem], Dict[str, Dict[str, Any]]]]:
    """Build per-volume batches skipping already-reviewed keys while keeping neighbor context."""
    by_vol: Dict[str, List[Dict[str, Any]]] = {}
    for seg in segments:
        by_vol.setdefault(seg['project_id'], []).append(seg)

    batches: List[Tuple[str, List[ReviewItem], List[ReviewItem], Dict[str, Dict[str, Any]]]] = []
    for pid, vol_segs in by_vol.items():
        pending_positions = [i for i, seg in enumerate(vol_segs) if seg['key'] not in reviewed_keys]
        for start in range(0, len(pending_positions), batch_size):
            pos_slice = pending_positions[start:start + batch_size]
            target_set = set(pos_slice)
            ctx_positions: Set[int] = set()
            for pos in pos_slice:
                for nb in range(max(0, pos - CONTEXT_BEFORE), min(len(vol_segs), pos + CONTEXT_AFTER + 1)):
                    if nb not in target_set:
                        ctx_positions.add(nb)

            target_items = [
                ReviewItem(
                    segment_id=vol_segs[pos]['key'],
                    src=vol_segs[pos]['src'],
                    dst=vol_segs[pos]['dst'],
                )
                for pos in pos_slice
            ]
            ctx_items = [
                ReviewItem(
                    segment_id=vol_segs[pos]['key'],
                    src=vol_segs[pos]['src'],
                    dst=vol_segs[pos]['dst'],
                )
                for pos in sorted(ctx_positions)
            ]
            seg_lookup = {vol_segs[pos]['key']: vol_segs[pos] for pos in pos_slice}
            batches.append((pid, target_items, ctx_items, seg_lookup))
    return batches


def run_full_book_review_agent(
    *,
    job_id: str,
    user_uid: Optional[str],
    project_ids: Sequence[str],
    api_key: str,
    base_url: str,
    model: str,
    output_language: str = 'zh-HK',
    focus: str = '',
    issues_filter: Optional[Sequence[str]] = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    concurrency: int = DEFAULT_CONCURRENCY,
    stop_event: Optional[threading.Event] = None,
    on_update: Optional[Callable[[Dict[str, Any]], None]] = None,
    existing_job: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute whole-book cast survey + concurrent batch AI review with checkpoint persistence."""
    norm_lang = normalize_output_language(output_language or 'zh-HK')
    safe_batch_size = max(5, min(int(batch_size or DEFAULT_BATCH_SIZE), 40))
    safe_conc = max(1, min(int(concurrency or DEFAULT_CONCURRENCY), MAX_CONCURRENCY))
    allowed_issues = {str(x).strip().lower() for x in (issues_filter or []) if str(x).strip()}

    volumes, segments, glossary_by_pid = load_book_review_segments(user_uid, project_ids)
    total_paragraphs = len(segments)

    reviewed_keys: Set[str] = set(existing_job.get('reviewed_keys') or []) if existing_job else set()
    suggestions: List[Dict[str, Any]] = list(existing_job.get('suggestions') or []) if existing_job else []
    errors: List[str] = list(existing_job.get('errors') or []) if existing_job else []
    survey_data: Dict[str, Any] = dict(existing_job.get('survey') or {}) if existing_job else {}

    prev_prog = (existing_job.get('progress') or {}) if existing_job else {}
    total_tokens = int(prev_prog.get('total_tokens') or 0)
    rejected_count = int(prev_prog.get('rejected_count') or 0)

    title = (existing_job.get('title') if existing_job else '') or (
        f"{volumes[0]['title']}（共 {len(volumes)} 卷）" if len(volumes) > 1
        else (volumes[0]['title'] if volumes else '全書 AI 校對')
    )

    def _emit(status: str, phase: str, completed_b: int, total_b: int, failed_b: int):
        prog = {
            'phase': phase,
            'total_paragraphs': total_paragraphs,
            'reviewed_paragraphs': len(reviewed_keys),
            'total_batches': total_b,
            'completed_batches': completed_b,
            'failed_batches': failed_b,
            'suggested_count': len(suggestions),
            'rejected_count': rejected_count,
            'total_tokens': total_tokens,
        }
        snapshot = {
            'id': job_id,
            'title': title,
            'project_ids': list(project_ids),
            'status': status,
            'survey': survey_data,
            'progress': prog,
            'reviewed_keys': sorted(reviewed_keys),
            'suggestions': suggestions,
            'errors': errors[-30:],
            'volumes': volumes,
        }
        if user_uid:
            db.save_assistant_review_job(
                user_uid=user_uid,
                project_ids=list(project_ids),
                title=title,
                status=status,
                config={
                    'model': model,
                    'output_language': norm_lang,
                    'focus': focus,
                    'issues': sorted(allowed_issues),
                    'batch_size': safe_batch_size,
                    'concurrency': safe_conc,
                },
                survey=survey_data,
                progress=prog,
                reviewed_keys=sorted(reviewed_keys),
                suggestions=suggestions,
                errors=errors[-30:],
                job_id=job_id,
            )
        if on_update:
            on_update(snapshot)
        return snapshot

    if total_paragraphs == 0:
        errors.append('所選書卷中找不到可校對的段落內容')
        return _emit('error', 'error', 0, 0, 0)

    client = _build_openai_client(api_key, base_url, max_concurrency=safe_conc, timeout=90.0)

    # Step 1: Whole-book cast survey (only once per job when enough paragraphs exist)
    if not survey_data.get('brief') and not survey_data.get('done') and total_paragraphs >= SURVEY_MIN_PARAGRAPHS:
        _emit('running', 'surveying', 0, 1, 0)
        if stop_event and stop_event.is_set():
            return _emit('stopped', 'stopped', 0, 0, 0)
        survey_res, survey_tok = survey_book_cast(client, model, segments, glossary_by_pid, target_lang=norm_lang)
        total_tokens += survey_tok
        survey_data = {**survey_res, 'done': True}

    custom_parts: List[str] = []
    if survey_data.get('brief'):
        custom_parts.append(survey_data['brief'])
    if str(focus or '').strip():
        custom_parts.append(f'【使用者本次校對重點要求】\n{str(focus).strip()}')
    if allowed_issues:
        custom_parts.append(f'【本次只報告這些問題類型】{", ".join(sorted(allowed_issues))}')
    custom_brief = '\n\n'.join(custom_parts)

    batches = _build_review_batches(segments, reviewed_keys, safe_batch_size)
    total_batches = len(batches)
    if total_batches == 0:
        return _emit('completed', 'completed', 0, 0, 0)

    _emit('running', 'reviewing', 0, total_batches, 0)

    existing_seg_keys = {s.get('segment_id') for s in suggestions if s.get('segment_id')}
    completed_batches = 0
    failed_batches = 0
    lock = threading.Lock()

    def _run_one(batch_tuple):
        pid, target_items, ctx_items, seg_lookup = batch_tuple
        if stop_event and stop_event.is_set():
            return None
        res = run_ai_review_batch(
            client,
            model,
            target_items,
            context_items=ctx_items,
            glossary=glossary_by_pid.get(pid) or [],
            source_lang='ko',
            target_lang=norm_lang,
            custom_brief=custom_brief,
            max_retries=2,
        )
        return res, seg_lookup

    with ThreadPoolExecutor(max_workers=safe_conc) as pool:
        batch_iter = iter(batches)
        in_flight = {}

        def _submit_next():
            if stop_event and stop_event.is_set():
                return False
            try:
                bt = next(batch_iter)
            except StopIteration:
                return False
            fut = pool.submit(_run_one, bt)
            in_flight[fut] = bt
            return True

        for _ in range(min(safe_conc, total_batches)):
            if not _submit_next():
                break

        while in_flight:
            done_set, _ = wait(list(in_flight.keys()), return_when=FIRST_COMPLETED)
            for fut in done_set:
                bt = in_flight.pop(fut)
                pid, target_items, _, seg_lookup = bt
                try:
                    out = fut.result()
                    if out is not None:
                        res, _ = out
                        with lock:
                            completed_batches += 1
                            total_tokens += int((res.get('usage') or {}).get('total_tokens') or 0)
                            rejected_count += len(res.get('rejected') or [])
                            for rid in (res.get('reviewed_ids') or []):
                                reviewed_keys.add(rid)
                            for sg in (res.get('suggestions') or []):
                                sid = str(sg.get('segment_id') or '')
                                issue = str(sg.get('issue') or 'other').lower()
                                if allowed_issues and issue not in allowed_issues:
                                    continue
                                if sid in existing_seg_keys:
                                    continue
                                meta_seg = seg_lookup.get(sid) or {}
                                existing_seg_keys.add(sid)
                                suggestions.append({
                                    'id': str(uuid.uuid4())[:12],
                                    'segment_id': sid,
                                    'project_id': meta_seg.get('project_id') or pid,
                                    'volume_label': meta_seg.get('volume_label') or '本書',
                                    'index': int(meta_seg.get('index', 0)),
                                    'src': meta_seg.get('src') or '',
                                    'original_dst': sg.get('original_dst') or meta_seg.get('dst') or '',
                                    'suggested_dst': sg.get('suggested_dst') or '',
                                    'issue': issue,
                                    'reason': sg.get('reason') or '',
                                    'term': sg.get('term') or '',
                                    'term_to': sg.get('term_to') or '',
                                    'quotes': sg.get('quotes') or [],
                                    'status': 'pending',
                                })
                except Exception as exc:
                    with lock:
                        completed_batches += 1
                        failed_batches += 1
                        first_idx = target_items[0].segment_id if target_items else pid
                        errors.append(f'{first_idx}: {exc}')

                if not (stop_event and stop_event.is_set()):
                    _submit_next()

            if completed_batches % 2 == 0 or not in_flight:
                stopped_now = bool(stop_event and stop_event.is_set())
                _emit(
                    'stopped' if stopped_now else 'running',
                    'stopped' if stopped_now else 'reviewing',
                    completed_batches,
                    total_batches,
                    failed_batches,
                )

    was_stopped = bool(stop_event and stop_event.is_set()) and len(reviewed_keys) < total_paragraphs
    final_status = 'stopped' if was_stopped else ('error' if failed_batches == total_batches and not suggestions else 'completed')
    return _emit(final_status, final_status, completed_batches, total_batches, failed_batches)
