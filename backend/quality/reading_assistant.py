"""AI Reading, Character Relation Graph, Cross-Volume Title Evolution & Rename Assistant."""
from __future__ import annotations

import json
import logging
import os
import re
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

import db
from app_state import _resolve_existing_report_path, _resolve_server_upload_path
from language.traditional_converter import (
    normalize_output_language,
    unified_to_simplified,
    unified_to_traditional,
)


_EXCERPT_LIMIT_DEFAULT = 12


def _strip_json_fences(raw_text: str) -> str:
    text = str(raw_text or '').strip()
    if text.startswith('```'):
        text = re.sub(r'^```(?:json|JSON)?\s*\n?', '', text)
        text = re.sub(r'\n?```\s*$', '', text)
    return text.strip()


def _recover_array_objects(text: str, key: str) -> List[Dict[str, Any]]:
    """Recover complete JSON object items from a possibly truncated JSON array field."""
    m = re.search(rf'"{re.escape(key)}"\s*:\s*\[', text)
    if not m:
        return []
    pos = m.end()
    items: List[Dict[str, Any]] = []
    n = len(text)
    in_str = False
    esc = False
    depth = 0
    obj_start = -1

    while pos < n:
        ch = text[pos]
        if in_str:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == '{':
                if depth == 0:
                    obj_start = pos
                depth += 1
            elif ch == '}':
                if depth > 0:
                    depth -= 1
                    if depth == 0 and obj_start != -1:
                        snippet = text[obj_start:pos + 1]
                        try:
                            obj = json.loads(snippet)
                            if isinstance(obj, dict):
                                items.append(obj)
                        except Exception:
                            pass
                        obj_start = -1
            elif ch == ']' and depth == 0:
                break
        pos += 1
    return items


def _recover_string_field(text: str, key: str) -> str:
    """Extract a JSON string value for key even if the enclosing object is truncated."""
    m = re.search(rf'"{re.escape(key)}"\s*:\s*"', text)
    if not m:
        return ''
    pos = m.end()
    out: List[str] = []
    esc = False
    n = len(text)
    while pos < n:
        ch = text[pos]
        if esc:
            mapping = {'n': '\n', 'r': '\r', 't': '\t', '"': '"', '\\': '\\', '/': '/'}
            out.append(mapping.get(ch, ch))
            esc = False
        elif ch == '\\':
            esc = True
        elif ch == '"':
            break
        else:
            out.append(ch)
        pos += 1
    return ''.join(out).strip()


def _parse_assistant_json(raw_text: str) -> Dict[str, Any]:
    """Parse structured JSON response with fenced/truncated recovery fallback."""
    cleaned = _strip_json_fences(raw_text)
    if not cleaned:
        return {'reply_markdown': '', 'relations': [], 'title_evolution': [], 'proposals': []}

    # Also extract inner fenced JSON block if model put prose before ```json
    fence_match = re.search(r'```(?:json|JSON)?\s*\n(\{[\s\S]*?\})\s*\n?```', str(raw_text or ''))
    candidates = [cleaned]
    if fence_match:
        candidates.append(fence_match.group(1).strip())

    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

        start = cand.find('{')
        end = cand.rfind('}')
        if start != -1 and end > start:
            body = cand[start:end + 1]
            for attempt in (body, re.sub(r',\s*([}\]])', r'\1', body)):
                try:
                    parsed = json.loads(attempt)
                    if isinstance(parsed, dict):
                        return parsed
                except Exception:
                    pass

    # Truncated JSON recovery (e.g. hit max_tokens before closing brace)
    if '{' in cleaned:
        recovered_reply = _recover_string_field(cleaned, 'reply_markdown') or _recover_string_field(cleaned, 'reply')
        recovered_rels = _recover_array_objects(cleaned, 'relations')
        recovered_evo = _recover_array_objects(cleaned, 'title_evolution')
        recovered_props = _recover_array_objects(cleaned, 'proposals')
        if recovered_reply or recovered_rels or recovered_evo or recovered_props:
            return {
                'reply_markdown': recovered_reply,
                'relations': recovered_rels,
                'title_evolution': recovered_evo,
                'proposals': recovered_props,
            }

    return {
        'reply_markdown': str(raw_text or '').strip(),
        'relations': [],
        'title_evolution': [],
        'proposals': [],
    }


def _display_project_title(project: Dict[str, Any]) -> str:
    meta = project.get('meta') if isinstance(project.get('meta'), dict) else {}
    raw = (
        project.get('title')
        or project.get('original_filename')
        or meta.get('original_filename')
        or project.get('filename')
        or project.get('id')
        or '未命名書籍'
    )
    name = str(raw)
    name = re.sub(r'^\d{10,16}[_-]+', '', name)
    return name


def _load_volume_paragraphs(project: Dict[str, Any], user_uid: Optional[str]) -> List[Dict[str, Any]]:
    """Load bilingual paragraph items for a project from DB chunks, quality report, or translated file."""
    pid = str(project.get('id') or '')
    meta = project.get('meta') if isinstance(project.get('meta'), dict) else {}
    items: List[Dict[str, Any]] = []

    try:
        chunks = db.get_chunks(pid, user_uid=user_uid)
    except Exception:
        chunks = []

    if chunks:
        for idx, ch in enumerate(chunks):
            src = str(ch.get('source_text') or '').strip()
            dst = str(ch.get('translated_text') or '').strip()
            if src or dst:
                items.append({
                    'index': int(ch.get('chunk_idx', idx)),
                    'source': src,
                    'translated': dst,
                })
        if items:
            return items

    rpath = _resolve_existing_report_path(
        project.get('result_file') or meta.get('result_file') or project.get('output_path') or meta.get('output_path'),
        project.get('file_path') or meta.get('file_path'),
    )
    if rpath and os.path.exists(rpath):
        try:
            with open(rpath, 'r', encoding='utf-8-sig') as rf:
                rep = json.load(rf)
            for idx, p in enumerate(rep.get('all_paragraphs') or rep.get('items') or []):
                src = str(p.get('source') or p.get('source_text') or '').strip()
                dst = str(p.get('text') if p.get('text') is not None else (p.get('translated_text') or '')).strip()
                if src or dst:
                    items.append({
                        'index': int(p.get('index', idx)),
                        'source': src,
                        'translated': dst,
                    })
            if items:
                return items
        except Exception:
            pass

    out_path = _resolve_server_upload_path(
        project.get('result_file') or meta.get('result_file') or project.get('output_path') or meta.get('output_path') or meta.get('translated_file_path')
    )
    ftype = str(project.get('file_type') or 'epub').lower()
    if out_path and os.path.exists(out_path):
        try:
            if ftype == 'txt':
                with open(out_path, 'r', encoding='utf-8', errors='replace') as tf:
                    lines = [ln.strip() for ln in tf.read().splitlines() if ln.strip()]
                return [{'index': i, 'source': '', 'translated': ln} for i, ln in enumerate(lines)]
            if ftype == 'epub':
                from quality.epub_quality_report import _extract_epub_nodes
                nodes = _extract_epub_nodes(out_path)
                return [
                    {'index': int(n.get('index', i)), 'source': '', 'translated': str(n.get('text') or '').strip()}
                    for i, n in enumerate(nodes)
                    if str(n.get('text') or '').strip()
                ]
        except Exception:
            pass
    return []


def _extract_query_keywords(query: str, focus_terms: Optional[Sequence[str]] = None) -> List[str]:
    terms: List[str] = []
    if focus_terms:
        for t in focus_terms:
            s = str(t or '').strip()
            if s and s not in terms:
                terms.append(s)
    raw = str(query or '').strip()
    if raw:
        for tok in re.findall(r'[\uAC00-\uD7A3\u4E00-\u9FFF A-Za-z0-9]{2,20}', raw):
            for sub in tok.split():
                sub = sub.strip()
                if len(sub) >= 2 and sub not in terms:
                    terms.append(sub)
    return terms[:12]


def _score_paragraph_relevance(item: Dict[str, Any], keywords: List[str], glossary_terms: List[str]) -> int:
    src = item.get('source') or ''
    dst = item.get('translated') or ''
    combined = f'{src}\n{dst}'
    score = 0
    for kw in keywords:
        if kw and kw in combined:
            score += 6
    for gt in glossary_terms[:25]:
        if gt and gt in combined:
            score += 1
    return score


def gather_series_context(
    user_uid: Optional[str],
    project_ids: Sequence[str],
    query: str = '',
    focus_terms: Optional[Sequence[str]] = None,
    extra_glossary: Optional[List[Dict[str, Any]]] = None,
    max_excerpts_per_vol: int = _EXCERPT_LIMIT_DEFAULT,
) -> Dict[str, Any]:
    """Gather project metadata, unified glossary, consistency hints, and relevant bilingual excerpts."""
    clean_ids = [str(pid).strip() for pid in (project_ids or []) if str(pid).strip()]
    volumes: List[Dict[str, Any]] = []
    glossary_by_src: Dict[str, Dict[str, Any]] = {}
    consistency_hints: List[Dict[str, Any]] = []
    dst_to_sources: Dict[str, set] = defaultdict(set)
    src_variants_across_vols: Dict[str, Dict[str, set]] = defaultdict(lambda: defaultdict(set))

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
        for entry in g_rows:
            src = str(entry.get('src') or '').strip()
            dst = str(entry.get('dst') or '').strip()
            if not src:
                continue
            src_variants_across_vols[src][dst].add(vol_label)
            if dst:
                dst_to_sources[dst].add(src)
            existing = glossary_by_src.get(src)
            if not existing:
                glossary_by_src[src] = {
                    'src': src,
                    'dst': dst,
                    'category': str(entry.get('category') or entry.get('info') or ''),
                    'frequency': int(entry.get('frequency') or 1),
                    'sibling_note': str(entry.get('sibling_note') or ''),
                    'volumes': [vol_label],
                }
            else:
                existing['frequency'] = existing.get('frequency', 0) + int(entry.get('frequency') or 1)
                if vol_label not in existing['volumes']:
                    existing['volumes'].append(vol_label)
                if not existing['dst'] and dst:
                    existing['dst'] = dst

        volumes.append({
            'project_id': pid,
            'volume_number': vol_num,
            'volume_label': vol_label,
            'title': title,
            'file_type': proj.get('file_type') or 'epub',
            'status': proj.get('status') or '',
            '_project_raw': proj,
        })

    if extra_glossary:
        for entry in extra_glossary:
            src = str(entry.get('src') or entry.get('source_term') or '').strip()
            dst = str(entry.get('dst') or entry.get('target_term') or '').strip()
            if src and src not in glossary_by_src:
                glossary_by_src[src] = {
                    'src': src,
                    'dst': dst,
                    'category': str(entry.get('category') or entry.get('info') or ''),
                    'frequency': int(entry.get('frequency') or 1),
                    'sibling_note': str(entry.get('sibling_note') or ''),
                    'volumes': ['目前工作區'],
                }

    # Deterministic cross-volume glossary consistency checks
    for src, dst_map in src_variants_across_vols.items():
        non_empty = {d: sorted(vs) for d, vs in dst_map.items() if d}
        if len(non_empty) > 1:
            consistency_hints.append({
                'type': 'cross_volume_split',
                'source': src,
                'variants': non_empty,
                'detail': f'原文「{src}」在不同卷譯名不一致：{", ".join(f"{d}({"/".join(vs)})" for d, vs in non_empty.items())}',
            })
    for dst, srcs in dst_to_sources.items():
        if len(srcs) > 1 and len(dst) >= 2:
            consistency_hints.append({
                'type': 'duplicate_dst',
                'dst': dst,
                'sources': sorted(srcs),
                'detail': f'譯名「{dst}」同時對應多個原文：{", ".join(sorted(srcs))}',
            })

    sorted_glossary = sorted(
        glossary_by_src.values(),
        key=lambda g: int(g.get('frequency') or 0),
        reverse=True,
    )
    glossary_tokens = [g['dst'] for g in sorted_glossary if g.get('dst')] + [g['src'] for g in sorted_glossary if g.get('src')]
    keywords = _extract_query_keywords(query, focus_terms=focus_terms)

    excerpts: List[Dict[str, Any]] = []
    for vol in volumes:
        paras = _load_volume_paragraphs(vol['_project_raw'], user_uid)
        vol['paragraph_count'] = len(paras)
        if not paras:
            continue

        scored: List[Tuple[int, int, Dict[str, Any]]] = []
        for pos, p in enumerate(paras):
            sc = _score_paragraph_relevance(p, keywords, glossary_tokens)
            # Boost early introductions slightly when no query keywords match
            if not keywords and pos < 6:
                sc += 2
            scored.append((sc, pos, p))

        scored.sort(key=lambda t: (-t[0], t[1]))
        chosen: List[Dict[str, Any]] = []
        seen_idx = set()
        for sc, _, p in scored:
            if len(chosen) >= max_excerpts_per_vol:
                break
            if keywords and sc <= 0 and len(chosen) >= max(3, max_excerpts_per_vol // 3):
                continue
            p_idx = int(p.get('index', 0))
            if p_idx in seen_idx:
                continue
            seen_idx.add(p_idx)
            chosen.append({
                'volume': vol['volume_label'],
                'project_id': vol['project_id'],
                'index': p_idx,
                'source': (p.get('source') or '')[:260],
                'translated': (p.get('translated') or '')[:300],
            })
        chosen.sort(key=lambda x: x['index'])
        excerpts.extend(chosen)
        vol.pop('_project_raw', None)

    for vol in volumes:
        vol.pop('_project_raw', None)

    return {
        'volumes': volumes,
        'glossary': sorted_glossary[:120],
        'consistency_hints': consistency_hints[:30],
        'excerpts': excerpts,
    }


def _build_assistant_prompts(
    user_message: str,
    series_ctx: Dict[str, Any],
    mode: str,
    output_language: str,
) -> Tuple[str, str]:
    lang_label = {
        'zh-HK': '繁體中文（香港書面語風格）',
        'zh-TW': '繁體中文（台灣繁體風格）',
        'zh-CN': '簡體中文',
    }.get(normalize_output_language(output_language), '繁體中文（香港書面語風格）')

    system_prompt = (
        f'你是專業韓中/日中輕小說譯者編輯室的「AI 閱讀・角色關係與改名討論助手」。請使用{lang_label}回覆。\n'
        '你的任務是依據使用者提供的多卷/單卷術語表、一致性提示與雙語段落節選：\n'
        '1. 解答劇情與角色稱謂疑問（嚴格基於節選與術語表，禁止捏造未見情節）。\n'
        '2. 整理主要角色關係圖（relations）。\n'
        '3. 整理角色跨卷或不同場合的稱謂變化（title_evolution）。\n'
        '4. 若發現譯名不統一、語氣不符或使用者討論改名，提出結構化「改名建議卡」（proposals）。\n'
        '請僅輸出合法 JSON 物件，欄位如下：\n'
        '{\n'
        '  "reply_markdown": "清楚有條理的繁體中文說明",\n'
        '  "relations": [{"from": "角色A", "to": "角色B", "relation": "師徒/兄妹/敵對等", "evidence": "簡短依據"}],\n'
        '  "title_evolution": [{"character": "角色名", "volumes": [{"volume": "第1卷", "names": ["稱謂1"], "note": "變化說明"}]}],\n'
        '  "proposals": [{"source": "單一原文詞條(可空)", "old_dst": "目前譯名", "new_dst": "純粹的新譯名", "category": "人名/稱謂/地名/組織/道具", "reason": "修改原因與語氣說明", "apply_scope": "both"}]\n'
        '}\n'
        'proposals 嚴格規定：\n'
        '- source 只能填單一原文詞彙，禁止用 / 合併兩個原文。\n'
        '- new_dst 必須是「可直接替換寫入小說內文」的純目標語言詞彙（如「師父」），嚴禁放入韓文/日文原文、箭頭（→、->）、分號（；）、括號註記（如「（敬稱，宜加註）」）或說明文字；所有說明請寫在 reason。\n'
        '- 若建議使用多譯名（以 / 分隔）或僅為翻譯提醒而無可替換的新詞，apply_scope 必須為 "glossary"，不可設為 "both" 或 "file"。\n'
        '若某欄位無內容請回傳空陣列 []。'
    )

    mode_directive = {
        'relations': '【快捷任務】請重點整理主要角色關係圖（relations）與人物定位，並用 reply_markdown 總結核心人物網。',
        'evolution': '【快捷任務】請重點追蹤角色在各卷或不同對象間的稱謂與敬語演變（title_evolution），指出可疑的稱謂跳變或改名建議。',
        'rename_audit': '【快捷任務】請檢查術語表與節選中是否存在一詞多譯、同音異字、同人稱謂不一致或可優化的譯名，給出精準可執行的改名建議卡（proposals）。',
        'chat': '【對話任務】請直接回答使用者問題，並視需要附上相關關係、稱謂變化或改名建議卡。',
    }.get(mode, '請協助分析並回答。')

    vol_lines = [
        f"- {v['volume_label']}《{v['title']}》({v['file_type']}, 段落數:{v.get('paragraph_count', 0)})"
        for v in series_ctx.get('volumes', [])
    ]
    glossary_lines = [
        f"- {g['src']} => {g['dst']} [{g.get('category') or '未分類'}] (頻次:{g.get('frequency', 1)}, 出處:{'/'.join(g.get('volumes', []))})"
        for g in series_ctx.get('glossary', [])[:80]
    ]
    hint_lines = [f"- {h['detail']}" for h in series_ctx.get('consistency_hints', [])[:20]]
    excerpt_lines = []
    for ex in series_ctx.get('excerpts', [])[:36]:
        src_part = f"原文:{ex['source']} | " if ex.get('source') else ''
        excerpt_lines.append(f"[{ex['volume']} #{ex['index']}] {src_part}譯文:{ex.get('translated', '')}")

    user_prompt = (
        f"{mode_directive}\n\n"
        f"## 所選書卷\n" + ('\n'.join(vol_lines) or '（無）') + "\n\n"
        f"## 術語表（依頻次排序）\n" + ('\n'.join(glossary_lines) or '（目前無術語表）') + "\n\n"
        f"## 系統偵測之潛在譯名提示\n" + ('\n'.join(hint_lines) or '（無明顯衝突）') + "\n\n"
        f"## 相關雙語段落節選\n" + ('\n'.join(excerpt_lines) or '（暫無段落內容）') + "\n\n"
        f"## 使用者問題／指令\n{user_message.strip()}"
    )
    return system_prompt, user_prompt


_PROPOSAL_COMMENTARY_RE = re.compile(
    r'(?:→|=>|->|；|\n|宜加註|建議改為|語氣標記|敬稱標記|備註：)'
)
_SOURCE_SCRIPT_RE = re.compile(r'[\uAC00-\uD7A3\u3040-\u30FF]')


def is_proposal_commentary(new_dst: str, old_dst: str = '') -> bool:
    """Return True when new_dst looks like editorial commentary/rules rather than a clean translation term."""
    val = str(new_dst or '').strip()
    old = str(old_dst or '').strip()
    if not val:
        return True
    if _PROPOSAL_COMMENTARY_RE.search(val):
        return True
    if _SOURCE_SCRIPT_RE.search(val) and not _SOURCE_SCRIPT_RE.search(old):
        return True
    if ('（' in val or '(' in val) and len(val) > 14:
        return True
    return False


def validate_proposal_replacement_text(new_dst: str, old_dst: str = '') -> Optional[str]:
    """Validate that a proposal's new_dst is safe for literal prose replacement."""
    val = str(new_dst or '').strip()
    if is_proposal_commentary(val, old_dst=old_dst):
        return (
            f'已攔截全文替換：建議新譯名「{val}」包含說明註記、箭頭或原文字符，'
            '不可直接寫入小說內文。請改用「僅套用至術語表」或在批量替換中手動輸入純譯名。'
        )
    if '/' in val:
        return (
            f'已攔截全文替換：建議新譯名「{val}」為多譯名格式（含 /），'
            '僅適用於術語表，不可直接寫入小說內文。'
        )
    if len(val) > 30:
        return f'已攔截全文替換：建議新譯名長度過長（{len(val)} 字），請確認非說明句後使用批量替換。'
    return None


def _sanitize_assistant_payload(
    parsed: Dict[str, Any],
    output_language: str,
) -> Dict[str, Any]:
    out_lang = normalize_output_language(output_language)

    def _conv(val: Any) -> str:
        s = str(val or '').strip()
        if not s:
            return ''
        return unified_to_simplified(s) if out_lang == 'zh-CN' else unified_to_traditional(s, target_lang=out_lang)

    raw_relations = (
        parsed.get('relations')
        or parsed.get('character_relations')
        or parsed.get('relationships')
        or parsed.get('edges')
        or []
    )
    relations = []
    for r in (raw_relations if isinstance(raw_relations, list) else []):
        if not isinstance(r, dict):
            continue
        frm = _conv(r.get('from') or r.get('source') or r.get('char_a') or r.get('character_a'))
        to = _conv(r.get('to') or r.get('target') or r.get('char_b') or r.get('character_b'))
        rel = _conv(r.get('relation') or r.get('relationship') or r.get('label') or r.get('type'))
        if frm and to and rel:
            relations.append({
                'from': frm,
                'to': to,
                'relation': rel,
                'evidence': _conv(r.get('evidence') or r.get('note') or r.get('reason')),
            })

    raw_evo = (
        parsed.get('title_evolution')
        or parsed.get('evolution')
        or parsed.get('title_changes')
        or []
    )
    title_evolution = []
    for te in (raw_evo if isinstance(raw_evo, list) else []):
        if not isinstance(te, dict):
            continue
        char_name = _conv(te.get('character') or te.get('name'))
        vols_out = []
        for v in (te.get('volumes') or te.get('steps') or []):
            if not isinstance(v, dict):
                continue
            raw_names = v.get('names')
            if isinstance(raw_names, str):
                raw_names = [raw_names]
            names = [_conv(n) for n in (raw_names or []) if _conv(n)]
            if names or v.get('note'):
                vols_out.append({
                    'volume': str(v.get('volume') or '').strip() or '未知卷',
                    'names': names,
                    'note': _conv(v.get('note')),
                })
        if char_name and vols_out:
            title_evolution.append({'character': char_name, 'volumes': vols_out})

    raw_proposals = (
        parsed.get('proposals')
        or parsed.get('rename_proposals')
        or parsed.get('suggestions')
        or parsed.get('rename_cards')
        or []
    )
    proposals = []
    for p in (raw_proposals if isinstance(raw_proposals, list) else []):
        if not isinstance(p, dict):
            continue
        source_val = str(p.get('source') or p.get('src') or p.get('term') or '').strip()
        old_dst = str(p.get('old_dst') or p.get('old') or p.get('current') or p.get('before') or '').strip()
        new_dst = _conv(p.get('new_dst') or p.get('new') or p.get('suggested') or p.get('after') or p.get('dst'))
        if not new_dst or old_dst == new_dst:
            continue
        # Drop corrupted commentary cards containing Hangul/arrows/instructions so prose is never polluted
        if is_proposal_commentary(new_dst, old_dst=old_dst):
            continue
        scope = str(p.get('apply_scope') or 'both').strip().lower()
        if scope not in ('both', 'glossary', 'file'):
            scope = 'both'
        if '/' in new_dst or '/' in source_val:
            scope = 'glossary'
        proposals.append({
            'source': source_val,
            'old_dst': old_dst,
            'new_dst': new_dst,
            'category': _conv(p.get('category')) or '人名',
            'reason': _conv(p.get('reason') or p.get('note')),
            'apply_scope': scope,
        })

    reply_text = _conv(
        parsed.get('reply_markdown')
        or parsed.get('reply')
        or parsed.get('summary')
        or parsed.get('answer')
        or parsed.get('analysis')
        or parsed.get('markdown')
        or parsed.get('content')
    )
    if not reply_text and (relations or title_evolution or proposals):
        parts = []
        if relations:
            parts.append(f'已整理 {len(relations)} 條角色關係（請見下方關係圖與列表）')
        if title_evolution:
            parts.append(f'已梳理 {len(title_evolution)} 位角色的跨卷稱謂變化')
        if proposals:
            parts.append(f'已產生 {len(proposals)} 張改名建議卡（可於右側一鍵套用）')
        reply_text = _conv('；'.join(parts) + '。')

    return {
        'reply_markdown': reply_text,
        'relations': relations,
        'title_evolution': title_evolution,
        'proposals': proposals,
    }


def _extract_message_text(msg: Any) -> str:
    """Extract text content from an OpenAI-compatible message object safely."""
    if msg is None:
        return ''
    content = getattr(msg, 'content', None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, dict):
                txt = part.get('text') or part.get('content') or ''
                if isinstance(txt, dict):
                    txt = txt.get('value') or ''
                if txt:
                    chunks.append(str(txt))
            else:
                txt = getattr(part, 'text', None)
                if txt:
                    chunks.append(str(txt))
        return ''.join(chunks)
    return str(content or '')


def run_reading_assistant(
    client: Any,
    model: str,
    user_message: str,
    series_ctx: Dict[str, Any],
    history: Optional[List[Dict[str, str]]] = None,
    output_language: str = 'zh-HK',
    mode: str = 'chat',
) -> Dict[str, Any]:
    """Run the AI Reading & Rename Assistant and return structured graph, evolution, and proposals."""
    sys_prompt, user_prompt = _build_assistant_prompts(user_message, series_ctx, mode, output_language)
    messages: List[Dict[str, str]] = [{'role': 'system', 'content': sys_prompt}]

    for turn in (history or [])[-8:]:
        if not isinstance(turn, dict):
            continue
        role = str(turn.get('role') or '').strip().lower()
        content = str(turn.get('content') or '').strip()
        if role in ('user', 'assistant') and content:
            messages.append({'role': role, 'content': content[:2000]})

    messages.append({'role': 'user', 'content': user_prompt})

    def _call_model(max_tok: int, use_json_mode: bool):
        kwargs: Dict[str, Any] = {
            'model': model,
            'messages': messages,
            'temperature': 0.3,
            'max_tokens': max_tok,
        }
        if use_json_mode:
            kwargs['response_format'] = {'type': 'json_object'}
        return client.chat.completions.create(**kwargs)

    resp = None
    try:
        resp = _call_model(8192, True)
    except Exception as first_err:
        err_l = str(first_err).lower()
        # Only fall back if parameter/response_format/max_tokens was rejected (400/unsupported)
        if any(tok in err_l for tok in ('response_format', 'json_object', 'max_tokens', 'unsupported', 'invalid_request', '400')):
            try:
                resp = _call_model(4096, False)
            except Exception:
                resp = _call_model(2400, False)
        else:
            raise

    raw_content = ''
    finish_reason = ''
    reasoning_content = ''
    if getattr(resp, 'choices', None):
        choice0 = resp.choices[0]
        finish_reason = str(getattr(choice0, 'finish_reason', '') or '')
        msg0 = getattr(choice0, 'message', None)
        raw_content = _extract_message_text(msg0)
        reasoning_content = str(getattr(msg0, 'reasoning_content', '') or '')

    # Retry once without response_format if a thinking/proxy model returned empty content
    if not raw_content.strip():
        logger.warning(
            'Reading assistant returned empty content on first try (model=%s, finish_reason=%s, reasoning_len=%d); retrying without response_format.',
            model, finish_reason, len(reasoning_content),
        )
        try:
            resp2 = _call_model(8192, False)
            if getattr(resp2, 'choices', None):
                c2 = resp2.choices[0]
                finish_reason = str(getattr(c2, 'finish_reason', '') or finish_reason)
                m2 = getattr(c2, 'message', None)
                raw_content = _extract_message_text(m2)
                if not reasoning_content:
                    reasoning_content = str(getattr(m2, 'reasoning_content', '') or '')
                resp = resp2
        except Exception as retry_err:
            logger.warning('Reading assistant retry without response_format failed: %s', retry_err)

    usage_obj = getattr(resp, 'usage', None)
    usage = {
        'prompt_tokens': int(getattr(usage_obj, 'prompt_tokens', 0) or 0) if usage_obj else 0,
        'completion_tokens': int(getattr(usage_obj, 'completion_tokens', 0) or 0) if usage_obj else 0,
        'total_tokens': int(getattr(usage_obj, 'total_tokens', 0) or 0) if usage_obj else 0,
    }

    parsed_source = raw_content.strip() or (reasoning_content if '{' in reasoning_content else '')
    if not parsed_source:
        raise RuntimeError(
            f'AI 模型 ({model}) 回傳內容為空（finish_reason={finish_reason or "unknown"}，可能因思考 Token 耗盡上限或端點異常），請重試或切換非思考模型。'
        )

    parsed = _parse_assistant_json(parsed_source)
    cleaned = _sanitize_assistant_payload(parsed, output_language)
    if (
        not cleaned['reply_markdown']
        and not cleaned['relations']
        and not cleaned['title_evolution']
        and not cleaned['proposals']
    ):
        raise RuntimeError(
            f'AI 模型 ({model}) 回傳了空分析結果，請重試或換用對話提問。'
        )
    cleaned['usage'] = usage
    return cleaned
