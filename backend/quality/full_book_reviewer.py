"""Whole-book AI proofreading agent: whole-book cast survey + concurrent batch review + resume ledger."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import db
from app_state import _build_openai_client, _is_permanent_dead_key_exc, AllKeysFailedError
from language.traditional_converter import normalize_output_language
from quality.prefilter import is_translation_skippable
from quality.quality_checker import ReviewItem, run_ai_review_batch
from quality.reading_assistant import _display_project_title, _load_volume_paragraphs

logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE = 30
DEFAULT_CONCURRENCY = 4
DEFAULT_MAX_TOKENS = 4096
MAX_CONCURRENCY = 900
CONTEXT_BEFORE = 6
CONTEXT_AFTER = 3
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


def _chat_json_safe(client: Any, model: str, sys_prompt: str, user_prompt: str, max_tokens: int = 2048) -> Tuple[str, int]:
    """Call chat.completions with JSON mode fallback if provider rejects response_format."""
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[{'role': 'system', 'content': sys_prompt}, {'role': 'user', 'content': user_prompt}],
            temperature=0.1,
            max_tokens=max_tokens,
            response_format={'type': 'json_object'},
        )
    except Exception as exc:
        if any(k in str(exc).lower() for k in ('response_format', 'json_object', '400')):
            resp = client.chat.completions.create(
                model=model,
                messages=[{'role': 'system', 'content': sys_prompt}, {'role': 'user', 'content': user_prompt}],
                temperature=0.1,
                max_tokens=max_tokens,
            )
        else:
            raise
    raw = str(resp.choices[0].message.content or '') if getattr(resp, 'choices', None) else ''
    usage = getattr(resp, 'usage', None)
    tokens = int(getattr(usage, 'total_tokens', 0) or 0) if usage else 0
    return raw, tokens


def _find_character_passages(
    person_names: Sequence[str],
    clues: Sequence[str],
    segments: Sequence[Dict[str, Any]],
    limit: int = 8,
) -> List[Dict[str, Any]]:
    """Locate spread passages mentioning a character, prioritizing segments near gender/kinship clues."""
    hits: List[Tuple[int, int, Dict[str, Any]]] = []
    clean_names = [n for n in person_names if n]
    clean_clues = [c for c in clues if c]
    if not clean_names:
        return []
    for pos, seg in enumerate(segments):
        combined = f"{seg.get('src', '')}\n{seg.get('dst', '')}"
        if not any(nm in combined for nm in clean_names):
            continue
        best_dist = 9999
        for nm in clean_names:
            idx_n = combined.find(nm)
            if idx_n == -1:
                continue
            for cl in clean_clues:
                idx_c = combined.find(cl)
                if idx_c != -1:
                    best_dist = min(best_dist, abs(idx_n - idx_c))
        hits.append((best_dist, pos, seg))

    if not hits:
        return []
    if len(hits) <= limit:
        return [h[2] for h in hits]

    # Combine uniform book spread + clue-closest hits
    chosen_pos: Set[int] = set()
    step = max(1, len(hits) // max(1, limit // 2))
    for i in range(0, len(hits), step):
        chosen_pos.add(hits[i][1])
    for _, pos, _ in sorted(hits, key=lambda t: (t[0], t[1])):
        if len(chosen_pos) >= limit:
            break
        chosen_pos.add(pos)
    pos_map = {pos: seg for _, pos, seg in hits}
    return [pos_map[p] for p in sorted(chosen_pos)[:limit]]


def survey_book_cast(
    client: Any,
    model: str,
    segments: Sequence[Dict[str, Any]],
    glossary_by_pid: Mapping[str, List[Dict[str, Any]]],
    target_lang: str = 'zh-HK',
    concurrency: int = 2,
) -> Tuple[Dict[str, Any], int]:
    """Two-stage cast survey: discover cast & addresses, then concurrently read quote-grounded facts."""
    if len(segments) < 10:
        return {'people': [], 'narration': '', 'brief': '', 'addresses': []}, 0

    spots = min(SURVEY_SAMPLE_SPOTS, max(8, len(segments) // 8))
    picked_indices: Set[int] = set()
    for s in range(spots):
        start = (len(segments) * s) // spots
        for offset in range(2):
            idx = start + offset
            if 0 <= idx < len(segments):
                picked_indices.add(idx)

    samples = [
        {
            'id': segments[idx]['key'],
            'vol': segments[idx]['volume_label'],
            'src': segments[idx]['src'][:200],
            'dst': segments[idx]['dst'][:220],
        }
        for idx in sorted(picked_indices)[:45]
    ]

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

    # Stage 1: Cast, contextual addresses (kept separate from names!), clues, and narration POV
    sys_prompt_1 = (
        '你是小說全書校對的前置人物普查員（第一階段）。請根據均勻抽樣段落與高頻術語：\n'
        '1. 列出主要人物與常見配角（name 譯名、src 原文名、aliases 固定別名）。\n'
        '2. 將換個場景或說話人可能指不同人的臨場稱呼（如老師、閣下、兄長、先生、大人）單獨放進 addresses，勿當成固定姓名。\n'
        '3. 整理全書敘事人稱與視角（narration，明確標註為第一人稱「我」或第三人稱「他／她」），供後續校對抓出旁白人稱突變（如第三人稱誤譯為「我」）。\n'
        '4. 列出最多 20 個原文/譯文中能直接判斷人物性別或親屬關係的檢索線索詞（clues，如 그녀/그/小姐/皇子/姊姊）。\n'
        '只輸出合法 JSON：\n'
        '{\n'
        '  "narration": "敘事視角簡述",\n'
        '  "addresses": ["老師", "閣下"],\n'
        '  "clues": ["그녀", "兄", "姊"],\n'
        '  "people": [{"name": "譯名", "src": "原文名", "gender": "男/女/未知", "aliases": ["別名"], "note": "簡述"}]\n'
        '}'
    )
    user_prompt_1 = (
        '## 高頻術語參考\n' + ('\n'.join(gloss_lines) or '（無）')
        + '\n\n## 全書抽樣段落\n' + json.dumps(samples, ensure_ascii=False, separators=(',', ':'))
    )

    total_tokens = 0
    try:
        raw1, tok1 = _chat_json_safe(client, model, sys_prompt_1, user_prompt_1, max_tokens=2048)
        total_tokens += tok1
        parsed1 = _parse_survey_json(raw1)
    except Exception as exc:
        logger.warning('Full-book cast survey stage 1 skipped: %s', exc)
        return {'people': [], 'narration': '', 'brief': '', 'addresses': []}, total_tokens

    addresses_set = {str(a).strip() for a in (parsed1.get('addresses') or []) if str(a).strip()}
    clues = [str(c).strip() for c in (parsed1.get('clues') or []) if str(c).strip()][:20]
    narration = str(parsed1.get('narration') or '').strip()

    candidates: List[Dict[str, Any]] = []
    seen_names: Set[str] = set()
    for p in (parsed1.get('people') or []):
        if not isinstance(p, dict):
            continue
        name = str(p.get('name') or '').strip()
        if not name or name in addresses_set or name in seen_names:
            continue
        seen_names.add(name)
        src = str(p.get('src') or '').strip()
        aliases = [str(a).strip() for a in (p.get('aliases') or []) if str(a).strip() and str(a).strip() not in addresses_set]
        candidates.append({
            'name': name,
            'src': src,
            'gender': str(p.get('gender') or '未知').strip(),
            'aliases': aliases[:6],
            'note': str(p.get('note') or '').strip(),
            'quotes': [],
        })

    # Stage 2: Concurrent quote-grounded deep reading over key passages per character
    top_chars = candidates[:12]
    if top_chars and len(segments) >= 20:
        char_passages: Dict[str, List[Dict[str, Any]]] = {}
        all_stage2_segs: Dict[str, Dict[str, Any]] = {}
        for ch in top_chars:
            terms = [ch['src'], ch['name'], *ch['aliases']]
            hits = _find_character_passages(terms, clues, segments, limit=6)
            if hits:
                char_passages[ch['name']] = hits
                for s in hits:
                    all_stage2_segs[s['key']] = s

        active_chars = [ch for ch in top_chars if ch['name'] in char_passages]
        if active_chars:
            grp_size = max(2, min(4, len(active_chars)))
            groups = [active_chars[i:i + grp_size] for i in range(0, len(active_chars), grp_size)]
            sys_prompt_2 = (
                '你是小說人物核實員（第二階段）。請根據提供的具體段落逐條核對指定角色的性別、固定別名與關係。\n'
                '嚴格規則：\n'
                '- 必須從提供的段落原文或譯文中「逐字節錄」直接佐證這一點的短句放進 quote（不可改字或編造）。\n'
                '- 原文未明示性別的寫「未知」，勿僅靠外貌、稱呼或職業猜測。\n'
                '只輸出合法 JSON：\n'
                '{"verified": [{"name": "角色譯名", "gender": "男/女/未知", "note": "核實後身分/關係", "quote": "逐字短引", "seg_id": "段落id"}]}'
            )

            def _verify_group(grp: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
                grp_seg_map: Dict[str, Dict[str, Any]] = {}
                for c in grp:
                    for seg in char_passages.get(c['name'], []):
                        grp_seg_map[seg['key']] = seg
                passages_payload = [
                    {'id': seg['key'], 'src': seg['src'][:220], 'dst': seg['dst'][:240]}
                    for seg in grp_seg_map.values()
                ][:24]
                usr_2 = json.dumps({
                    'subjects': [{'name': c['name'], 'src': c['src'], 'aliases': c['aliases']} for c in grp],
                    'passages': passages_payload,
                }, ensure_ascii=False, separators=(',', ':'))
                raw2, tok2 = _chat_json_safe(client, model, sys_prompt_2, usr_2, max_tokens=1800)
                parsed2 = _parse_survey_json(raw2)
                return list(parsed2.get('verified') or []), tok2

            with ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(groups)))) as pool:
                futs = [pool.submit(_verify_group, g) for g in groups]
                by_name = {c['name']: c for c in candidates}
                for fut in futs:
                    try:
                        verified_list, tok2 = fut.result()
                        total_tokens += tok2
                        for item in verified_list:
                            if not isinstance(item, dict):
                                continue
                            cname = str(item.get('name') or '').strip()
                            target = by_name.get(cname)
                            if not target:
                                continue
                            quote = str(item.get('quote') or '').strip()
                            seg_id = str(item.get('seg_id') or '').strip()
                            seg_obj = all_stage2_segs.get(seg_id)
                            quote_grounded = bool(
                                quote and seg_obj and (quote in seg_obj.get('src', '') or quote in seg_obj.get('dst', ''))
                            )
                            if quote and not quote_grounded:
                                # Also check across collected passages in case seg_id drifted
                                quote_grounded = any(
                                    quote in s.get('src', '') or quote in s.get('dst', '')
                                    for s in char_passages.get(cname, [])
                                )
                            if quote_grounded:
                                g_val = str(item.get('gender') or '').strip()
                                if g_val in ('男', '女', '未知'):
                                    target['gender'] = g_val
                                n_val = str(item.get('note') or '').strip()
                                if n_val:
                                    target['note'] = n_val
                                if quote not in target['quotes']:
                                    target['quotes'].append(quote[:100])
                    except Exception as exc:
                        logger.warning('Stage 2 cast verification group failed: %s', exc)

    brief_lines: List[str] = []
    if narration:
        brief_lines.append(f'【全書敘事視角】{narration}')
    if addresses_set:
        brief_lines.append(f'【注意：以下為情境稱呼而非固定姓名，請按說話場景判斷】{"、".join(sorted(addresses_set)[:20])}')
    if candidates:
        brief_lines.append('【全書主要人物基準帳本（附核實依據，請以此校對性別與姓名一致）】')
        for p in candidates[:24]:
            alias_str = f"（別名:{'/'.join(p['aliases'])}）" if p['aliases'] else ''
            src_str = f"[{p['src']}]" if p['src'] else ''
            note_str = f"：{p['note']}" if p['note'] else ''
            q_str = f" [依據: {p['quotes'][0]}]" if p.get('quotes') else ''
            brief_lines.append(f"- {p['name']}{src_str}（{p['gender']}）{alias_str}{note_str}{q_str}")

    return {
        'people': candidates,
        'addresses': sorted(addresses_set),
        'narration': narration,
        'brief': '\n'.join(brief_lines),
    }, total_tokens


def detect_name_conflicts(
    suggestions: Sequence[Dict[str, Any]],
    existing_conflicts: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Detect contradictory name rename suggestions across the book for user arbitration (Hold cards)."""
    resolved_map = {
        str(c.get('term') or '').strip(): str(c.get('resolved_name') or '').strip()
        for c in (existing_conflicts or [])
        if isinstance(c, dict) and str(c.get('resolved_name') or '').strip()
    }
    by_term: Dict[str, List[Dict[str, Any]]] = {}
    for sg in suggestions:
        if not isinstance(sg, dict) or (sg.get('status') or 'pending') != 'pending':
            continue
        if (sg.get('issue') or '') != 'name':
            continue
        term = str(sg.get('term') or '').strip()
        target = str(sg.get('term_to') or '').strip()
        if not term or not target:
            continue
        by_term.setdefault(term, []).append(sg)

    conflicts: List[Dict[str, Any]] = []
    for term, items in by_term.items():
        counts: Dict[str, int] = {}
        for it in items:
            tname = str(it.get('term_to') or '').strip()
            counts[tname] = counts.get(tname, 0) + 1
        if len(counts) > 1:
            options = [{'name': nm, 'count': cnt} for nm, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
            conflicts.append({
                'id': f'conflict_{abs(hash(term)) % 10000000}',
                'term': term,
                'options': options,
                'suggestion_ids': [str(it.get('id') or '') for it in items],
                'resolved_name': resolved_map.get(term, ''),
            })
    return conflicts


def run_name_recheck(
    *,
    user_uid: Optional[str],
    project_ids: Sequence[str],
    api_key: str,
    base_url: str,
    model: str,
    term: str,
    chosen_name: str,
    existing_suggestions: Sequence[Dict[str, Any]],
    output_language: str = 'zh-HK',
    concurrency: int = DEFAULT_CONCURRENCY,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> Tuple[List[Dict[str, Any]], int]:
    """Recheck all segments mentioning a confirmed character term against chosen_name."""
    norm_lang = normalize_output_language(output_language or 'zh-HK')
    safe_conc = max(1, min(int(concurrency or DEFAULT_CONCURRENCY), MAX_CONCURRENCY))
    safe_max_tokens = max(512, min(int(max_tokens or DEFAULT_MAX_TOKENS), 32768))
    volumes, segments, glossary_by_pid = load_book_review_segments(user_uid, project_ids)

    # Gather conflicting variants to locate every relevant segment
    variants = {chosen_name}
    for sg in existing_suggestions:
        if str(sg.get('term') or '').strip() == term:
            if sg.get('term_to'):
                variants.add(str(sg['term_to']).strip())
            if sg.get('original_dst'):
                variants.add(str(sg['original_dst']).strip())

    # Remove old pending name suggestions for this term
    kept = [
        sg for sg in existing_suggestions
        if not (
            (sg.get('status') or 'pending') == 'pending'
            and (sg.get('issue') or '') == 'name'
            and str(sg.get('term') or '').strip() == term
        )
    ]

    by_vol: Dict[str, List[Dict[str, Any]]] = {}
    for seg in segments:
        by_vol.setdefault(seg['project_id'], []).append(seg)

    batches = []
    for pid, vol_segs in by_vol.items():
        hit_positions = [
            i for i, seg in enumerate(vol_segs)
            if term in seg.get('src', '') or any(v and len(v) >= 2 and v in seg.get('dst', '') for v in variants)
        ][:160]
        for start in range(0, len(hit_positions), 15):
            pos_slice = hit_positions[start:start + 15]
            target_set = set(pos_slice)
            ctx_pos = set()
            for p in pos_slice:
                for nb in range(max(0, p - 4), min(len(vol_segs), p + 2)):
                    if nb not in target_set:
                        ctx_pos.add(nb)
            targets = [ReviewItem(vol_segs[p]['key'], vol_segs[p]['src'], vol_segs[p]['dst']) for p in pos_slice]
            ctx_items = [ReviewItem(vol_segs[p]['key'], vol_segs[p]['src'], vol_segs[p]['dst']) for p in sorted(ctx_pos)]
            seg_lookup = {vol_segs[p]['key']: vol_segs[p] for p in pos_slice}
            batches.append((pid, targets, ctx_items, seg_lookup))

    if not batches:
        return kept, 0

    client = _build_openai_client(api_key, base_url, max_concurrency=safe_conc, timeout=90.0)
    brief = (
        f"使用者已確認譯名定案：原文「{term}」應統一譯為「{chosen_name}」。\n"
        f"請僅核對這些段落中該人名是否譯錯或不一致，並以 issue=\"name\"、term=\"{term}\"、term_to=\"{chosen_name}\" 提出修訂；"
        "同名異人、情境稱呼或合理省略保持原樣。"
    )
    tokens = 0
    existing_ids = {s.get('segment_id') for s in kept}

    def _run_one(bt):
        pid, targets, ctx_items, seg_lookup = bt
        res = run_ai_review_batch(
            client,
            model,
            targets,
            context_items=ctx_items,
            glossary=glossary_by_pid.get(pid) or [],
            source_lang='ko',
            target_lang=norm_lang,
            custom_brief=brief,
            max_retries=2,
            max_tokens=safe_max_tokens,
        )
        return pid, res, seg_lookup

    with ThreadPoolExecutor(max_workers=min(safe_conc, len(batches))) as pool:
        for pid, res, seg_lookup in pool.map(_run_one, batches):
            tokens += int((res.get('usage') or {}).get('total_tokens') or 0)
            for sg in (res.get('suggestions') or []):
                if (sg.get('issue') or '') != 'name':
                    continue
                sid = str(sg.get('segment_id') or '')
                if sid in existing_ids:
                    continue
                meta_seg = seg_lookup.get(sid) or {}
                existing_ids.add(sid)
                kept.append({
                    'id': str(uuid.uuid4())[:12],
                    'segment_id': sid,
                    'project_id': meta_seg.get('project_id') or pid,
                    'volume_label': meta_seg.get('volume_label') or '本書',
                    'index': int(meta_seg.get('index', 0)),
                    'src': meta_seg.get('src') or '',
                    'original_dst': sg.get('original_dst') or meta_seg.get('dst') or '',
                    'suggested_dst': sg.get('suggested_dst') or '',
                    'issue': 'name',
                    'reason': sg.get('reason') or '',
                    'term': sg.get('term') or term,
                    'term_to': sg.get('term_to') or chosen_name,
                    'quotes': sg.get('quotes') or [],
                    'status': 'pending',
                })

    return kept, tokens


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
    max_tokens: int = DEFAULT_MAX_TOKENS,
    stop_event: Optional[threading.Event] = None,
    on_update: Optional[Callable[[Dict[str, Any]], None]] = None,
    existing_job: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute 2-stage cast survey + concurrent batch AI review + auto-relay + conflict holds."""
    norm_lang = normalize_output_language(output_language or 'zh-HK')
    safe_batch_size = max(5, min(int(batch_size or DEFAULT_BATCH_SIZE), 60))
    safe_conc = max(1, min(int(concurrency or DEFAULT_CONCURRENCY), MAX_CONCURRENCY))
    safe_max_tokens = max(512, min(int(max_tokens or DEFAULT_MAX_TOKENS), 32768))
    allowed_issues = {str(x).strip().lower() for x in (issues_filter or []) if str(x).strip()}

    volumes, segments, glossary_by_pid = load_book_review_segments(user_uid, project_ids)
    total_paragraphs = len(segments)

    reviewed_keys: Set[str] = set(existing_job.get('reviewed_keys') or []) if existing_job else set()
    suggestions: List[Dict[str, Any]] = list(existing_job.get('suggestions') or []) if existing_job else []
    conflicts: List[Dict[str, Any]] = list(existing_job.get('conflicts') or []) if existing_job else []
    errors: List[str] = []
    survey_data: Dict[str, Any] = dict(existing_job.get('survey') or {}) if existing_job else {}

    dismissed_fps: Set[str] = (
        db.get_dismissed_review_fingerprints(user_uid, list(project_ids))
        if user_uid else set()
    )

    prev_prog = (existing_job.get('progress') or {}) if existing_job else {}
    total_tokens = int(prev_prog.get('total_tokens') or 0)
    rejected_count = int(prev_prog.get('rejected_count') or 0)
    skipped_dismissed = int(prev_prog.get('skipped_dismissed') or 0)
    relayed_batches = int(prev_prog.get('relayed_batches') or 0)

    title = (existing_job.get('title') if existing_job else '') or (
        f"{volumes[0]['title']}（共 {len(volumes)} 卷）" if len(volumes) > 1
        else (volumes[0]['title'] if volumes else '全書 AI 校對')
    )

    def _emit(status: str, phase: str, completed_b: int, total_b: int, failed_b: int):
        nonlocal conflicts
        conflicts = detect_name_conflicts(suggestions, conflicts)
        prog = {
            'phase': phase,
            'total_paragraphs': total_paragraphs,
            'reviewed_paragraphs': len(reviewed_keys),
            'uncovered_count': max(0, total_paragraphs - len(reviewed_keys)),
            'total_batches': total_b,
            'completed_batches': completed_b,
            'failed_batches': failed_b,
            'relayed_batches': relayed_batches,
            'suggested_count': len(suggestions),
            'rejected_count': rejected_count,
            'skipped_dismissed': skipped_dismissed,
            'conflict_count': len([c for c in conflicts if not c.get('resolved_name')]),
            'total_tokens': total_tokens,
        }
        job_cfg = {
            'model': model,
            'output_language': norm_lang,
            'focus': focus,
            'issues': sorted(allowed_issues),
            'batch_size': safe_batch_size,
            'concurrency': safe_conc,
            'max_tokens': safe_max_tokens,
        }
        snapshot = {
            'id': job_id,
            'title': title,
            'project_ids': list(project_ids),
            'status': status,
            'config': job_cfg,
            'survey': survey_data,
            'progress': prog,
            'reviewed_keys': sorted(reviewed_keys),
            'suggestions': suggestions,
            'conflicts': conflicts,
            'errors': errors[-30:],
            'volumes': volumes,
        }
        if user_uid:
            db.save_assistant_review_job(
                user_uid=user_uid,
                project_ids=list(project_ids),
                title=title,
                status=status,
                config=job_cfg,
                survey=survey_data,
                progress=prog,
                reviewed_keys=sorted(reviewed_keys),
                suggestions=suggestions,
                conflicts=conflicts,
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

    # Step 1: Two-stage cast survey (only once per job when enough paragraphs exist)
    if not survey_data.get('brief') and not survey_data.get('done') and total_paragraphs >= SURVEY_MIN_PARAGRAPHS:
        _emit('running', 'surveying', 0, 1, 0)
        if stop_event and stop_event.is_set():
            return _emit('stopped', 'stopped', 0, 0, 0)
        survey_res, survey_tok = survey_book_cast(
            client, model, segments, glossary_by_pid, target_lang=norm_lang, concurrency=min(4, safe_conc)
        )
        total_tokens += survey_tok
        survey_data = {**survey_res, 'done': True}

    custom_parts: List[str] = []
    if survey_data.get('brief'):
        custom_parts.append(survey_data['brief'])
    if str(focus or '').strip():
        custom_parts.append(f'【使用者本次校對重點要求】\n{str(focus).strip()}')
    if allowed_issues:
        custom_parts.append(f'【本次只報告這些問題類型】{", ".join(sorted(allowed_issues))}')
    if not allowed_issues or 'pronoun' in allowed_issues:
        custom_parts.append(
            '【旁白人稱與指代必查項目】請結合前後文敘事視角檢查：非對話引號內的旁白是否出現人稱突變'
            '（例如第三人稱敘事把韓文 자신／자기／제／저 誤譯成「我」，或書面「당신」誤譯成「你」），'
            '若有請以 issue="pronoun" 提出修正為「他／她／自己」。'
        )
    custom_brief = '\n\n'.join(custom_parts)

    existing_seg_keys = {s.get('segment_id') for s in suggestions if s.get('segment_id')}
    lock = threading.Lock()
    total_batches_all = 0
    completed_batches_all = 0
    failed_batches_all = 0
    auth_aborted = False

    def _run_batch_list(batch_list: List[Tuple[str, List[ReviewItem], List[ReviewItem], Dict[str, Dict[str, Any]]]], phase_name: str):
        nonlocal completed_batches_all, failed_batches_all, total_tokens, rejected_count, skipped_dismissed, auth_aborted
        if not batch_list or auth_aborted:
            return
        _emit('running', phase_name, completed_batches_all, total_batches_all, failed_batches_all)

        def _run_one(batch_tuple):
            pid, target_items, ctx_items, seg_lookup = batch_tuple
            if auth_aborted or (stop_event and stop_event.is_set()):
                return None
            # Map long proj_id:idx IDs to compact local IDs ("0", "1", ...) to slash prompt/output token overhead
            short_to_full: Dict[str, str] = {}
            compact_targets: List[ReviewItem] = []
            for idx_s, it in enumerate(target_items):
                short_id = str(idx_s)
                short_to_full[short_id] = it.segment_id
                compact_targets.append(ReviewItem(segment_id=short_id, src=it.src, dst=it.dst))
            compact_ctx = [ReviewItem(segment_id="", src=c.src, dst=c.dst) for c in ctx_items]

            res = run_ai_review_batch(
                client,
                model,
                compact_targets,
                context_items=compact_ctx,
                glossary=glossary_by_pid.get(pid) or [],
                source_lang='ko',
                target_lang=norm_lang,
                custom_brief=custom_brief,
                max_retries=5,
                max_tokens=safe_max_tokens,
            )
            remapped_suggs = []
            for sg in (res.get('suggestions') or []):
                full_sid = short_to_full.get(str(sg.get('segment_id') or ''), str(sg.get('segment_id') or ''))
                remapped_suggs.append({**sg, 'segment_id': full_sid})
            res['suggestions'] = remapped_suggs
            res['reviewed_ids'] = [short_to_full.get(str(r), str(r)) for r in (res.get('reviewed_ids') or [])]
            return res, seg_lookup

        with ThreadPoolExecutor(max_workers=safe_conc) as pool:
            batch_iter = iter(batch_list)
            in_flight = {}

            def _submit_next():
                if auth_aborted or (stop_event and stop_event.is_set()):
                    return False
                try:
                    bt = next(batch_iter)
                except StopIteration:
                    return False
                fut = pool.submit(_run_one, bt)
                in_flight[fut] = bt
                return True

            for _ in range(min(safe_conc, len(batch_list))):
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
                                completed_batches_all += 1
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
                                    orig_d = sg.get('original_dst') or (seg_lookup.get(sid) or {}).get('dst') or ''
                                    sugg_d = sg.get('suggested_dst') or ''
                                    if f'{sid}||{orig_d}||{sugg_d}' in dismissed_fps:
                                        skipped_dismissed += 1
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
                                        'original_dst': orig_d,
                                        'suggested_dst': sugg_d,
                                        'issue': issue,
                                        'reason': sg.get('reason') or '',
                                        'term': sg.get('term') or '',
                                        'term_to': sg.get('term_to') or '',
                                        'quotes': sg.get('quotes') or [],
                                        'status': 'pending',
                                    })
                    except Exception as exc:
                        with lock:
                            completed_batches_all += 1
                            failed_batches_all += 1
                            first_idx = target_items[0].segment_id if target_items else pid
                            errors.append(f'{first_idx}: {exc}')
                            if isinstance(exc, AllKeysFailedError) or _is_permanent_dead_key_exc(exc) or 'api key' in str(exc).lower():
                                auth_aborted = True
                                if stop_event is not None:
                                    stop_event.set()

                    if not auth_aborted and not (stop_event and stop_event.is_set()):
                        _submit_next()

                if completed_batches_all % 2 == 0 or not in_flight:
                    stopped_now = auth_aborted or bool(stop_event and stop_event.is_set())
                    _emit(
                        'stopped' if stopped_now else 'running',
                        'stopped' if stopped_now else phase_name,
                        completed_batches_all,
                        total_batches_all,
                        failed_batches_all,
                    )

    # Step 2: Main full-book scan
    main_batches = _build_review_batches(segments, reviewed_keys, safe_batch_size)
    total_batches_all = len(main_batches)
    if main_batches:
        _run_batch_list(main_batches, 'reviewing')

    # Step 3: Auto-relay uncovered segments (up to 2 rounds in half-size batches)
    for _relay_round in range(2):
        if auth_aborted or (stop_event and stop_event.is_set()):
            break
        if len(reviewed_keys) >= total_paragraphs:
            break
        relay_batches = _build_review_batches(segments, reviewed_keys, max(5, safe_batch_size // 2))
        if not relay_batches:
            break
        # Brief cooldown before relaying if earlier batches hit rate limits
        if failed_batches_all > 0:
            time.sleep(1.5)
        relayed_batches += len(relay_batches)
        total_batches_all += len(relay_batches)
        _run_batch_list(relay_batches, 'relaying')

    has_partial_or_stopped = (
        auth_aborted
        or bool(stop_event and stop_event.is_set())
        or (len(reviewed_keys) > 0 and len(reviewed_keys) < total_paragraphs)
    )
    if len(reviewed_keys) >= total_paragraphs:
        final_status = 'completed'
    elif has_partial_or_stopped:
        final_status = 'stopped'
    else:
        final_status = 'error'
    return _emit(final_status, final_status, completed_batches_all, total_batches_all, failed_batches_all)
