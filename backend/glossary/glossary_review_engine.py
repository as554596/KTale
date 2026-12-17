# -*- coding: utf-8 -*-
"""
Glossary review engine v2.0.
Supports two review passes, manual edits, incremental display of changes,
and traditional/simplified Chinese unification.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import random
import re
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple
from traditional_converter import (
    advanced_to_traditional,
    check_mixed_chars,
    normalize_output_language,
    unified_glossary,
)


_COMMON_KO_TITLES = (
    '팀장', '실장', '본부장', '센터장', '지점장', '소장', '국장', '처장',
    '부회장', '부장', '차장', '과장', '대리', '사원', '주임', '계장',
    '상무', '전무', '이사', '사장', '회장', '대표', '원장',
    '선생', '교수', '박사', '의사', '간호사', '변호사', '검사', '판사',
    '작가', '감독', '피디', '기자', '비서', '매니저', '코치',
    '선배', '후배', '오빠', '언니', '형', '누나', '아저씨', '아주머니',
    '팀',
)


def extract_text_chunks_from_file(filepath: str) -> List[str]:
    """Extract paragraph/node text chunks from an EPUB or TXT file on disk."""
    if not filepath or not os.path.exists(filepath):
        return []
    lower = filepath.lower()
    if lower.endswith('.epub'):
        try:
            from enhanced_epub_parser import EnhancedEPUBParser
        except ImportError:
            from epub.enhanced_epub_parser import EnhancedEPUBParser
        parser = EnhancedEPUBParser()
        nodes = parser.extract_text_from_epub(filepath)
        return [node['text'] for node in nodes if (node.get('text') or '').strip()]
    if lower.endswith('.txt'):
        try:
            try:
                from txt_translator import TxtTranslator
            except ImportError:
                from txt.txt_translator import TxtTranslator
            translator = TxtTranslator()
            paragraphs = translator.extract_paragraphs(filepath)
            return [p['text'] for p in paragraphs if (p.get('text') or '').strip()]
        except Exception:
            with open(filepath, 'r', encoding='utf-8', errors='replace') as f:
                return [line.strip() for line in f if line.strip()]
    return []


def split_text_sentences(full_text: str) -> List[str]:
    """Split full book text into cleaned sentences across Korean/Chinese/English punctuation."""
    if not full_text:
        return []
    raw = re.split(r'(?<=[.!?。！？…])\s+|\r?\n+', full_text)
    out = []
    for s in raw:
        cleaned = re.sub(r'\s+', ' ', s).strip()
        if cleaned:
            out.append(cleaned)
    return out


def _trim_context_around_term(sentence: str, term: str, max_chars: int = 200) -> str:
    if len(sentence) <= max_chars:
        return sentence
    pos = sentence.find(term)
    if pos == -1:
        pos = sentence.lower().find(term.lower())
    if pos == -1:
        pos = 0
    half = max_chars // 2
    start = max(0, pos - half)
    end = min(len(sentence), start + max_chars)
    if end - start < max_chars:
        start = max(0, end - max_chars)
    snippet = sentence[start:end].strip()
    if start > 0:
        snippet = '...' + snippet
    if end < len(sentence):
        snippet = snippet + '...'
    return snippet


def extract_diverse_contexts(
    full_text: str,
    term: str,
    max_contexts: int = 10,
    max_chars: int = 200,
    sentences: Optional[List[str]] = None,
) -> List[str]:
    """
    Extract up to `max_contexts` distinct source sentences containing `term`.
    When more than `max_contexts` matches exist, sample evenly across the entire text.
    """
    src = (term or '').strip()
    if not src or max_contexts <= 0:
        return []
    if sentences is None:
        sentences = split_text_sentences(full_text)

    is_ascii_term = src.isascii()
    src_lower = src.lower()
    seen = set()
    matches: List[str] = []

    for sent in sentences:
        found = (src_lower in sent.lower()) if is_ascii_term else (src in sent)
        if not found:
            continue
        trimmed = _trim_context_around_term(sent, src, max_chars=max_chars)
        if trimmed and trimmed not in seen:
            seen.add(trimmed)
            matches.append(trimmed)

    total = len(matches)
    if total <= max_contexts:
        return matches
    if max_contexts == 1:
        return [matches[0]]

    indices = [round(i * (total - 1) / (max_contexts - 1)) for i in range(max_contexts)]
    sampled: List[str] = []
    used = set()
    for idx in indices:
        while idx in used and idx + 1 < total:
            idx += 1
        if idx not in used:
            used.add(idx)
            sampled.append(matches[idx])
    return sampled


def recount_glossary_entries(
    glossary: List[Dict],
    text_chunks: List[str],
    max_contexts: int = 10,
    max_chars: int = 200,
    drop_zero: bool = False,
) -> List[Dict]:
    """
    Compute book-wide occurrence counts and evenly sampled context snippets for all terms.
    When `drop_zero` is False (default for review/recount), every input term is preserved.
    """
    if not glossary:
        return []
    full_text = '\n'.join(c for c in (text_chunks or []) if c)
    sentences = split_text_sentences(full_text)

    recounted: List[Dict] = []
    for entry in glossary:
        src = (entry.get('src') or entry.get('source_term') or entry.get('source') or '').strip()
        if not src:
            continue
        if full_text:
            freq = full_text.count(src)
            if freq == 0 and src.isascii():
                freq = len(re.findall(re.escape(src), full_text, flags=re.IGNORECASE))
            contexts = extract_diverse_contexts(
                full_text, src, max_contexts=max_contexts, max_chars=max_chars, sentences=sentences
            )
        else:
            freq = entry.get('frequency', 1)
            contexts = list(entry.get('contexts') or [])[:max_contexts]

        if drop_zero and freq <= 0:
            continue

        item = dict(entry)
        item['src'] = src
        if 'dst' not in item:
            item['dst'] = (entry.get('target_term') or entry.get('translation') or '').strip()
        item['frequency'] = int(freq)
        if contexts:
            item['contexts'] = contexts
        else:
            item['contexts'] = list(entry.get('contexts') or [])[:max_contexts]
        recounted.append(item)
    return recounted


def _clean_sibling_note(raw) -> str:
    """Normalize optional blood/family sibling note without outer parentheses."""
    text = str(raw or '').strip()
    while len(text) >= 2 and (
        (text.startswith('(') and text.endswith(')'))
        or (text.startswith('（') and text.endswith('）'))
    ):
        text = text[1:-1].strip()
    return text


def _is_hangul_word(token: str) -> bool:
    return bool(token) and all('가' <= ch <= '힣' for ch in token)


def _match_title_suffix(token: str) -> Optional[str]:
    base = token[:-1] if token.endswith('님') and len(token) > 2 else token
    for title in _COMMON_KO_TITLES:
        if base == title or base.endswith(title):
            return title
    return None


def _extract_term_cluster_keys(src: str, info: str, multi_prefixes: set) -> Tuple[List[str], str]:
    """Return all clustering keys for Union-Find plus a single primary sub-key for deterministic splitting."""
    tokens = re.findall(r'[A-Za-z0-9]+|[가-힣]+', src)
    keys: List[str] = []
    primary = ''

    # 1. Organization / brand leading token prefix (handles "WS 기업" & "WS기업" & "WS")
    ascii_lead = re.match(r'^([A-Za-z]{2,})', src)
    if ascii_lead:
        p = ascii_lead.group(1).lower()
        keys.append(f'prefix:{p}')
        primary = primary or f'prefix:{p}'
    elif tokens:
        lead = tokens[0].lower()
        if len(tokens) >= 2 and len(tokens[0]) >= 2:
            keys.append(f'prefix:{lead}')
            primary = primary or f'prefix:{lead}'
        elif lead in multi_prefixes:
            keys.append(f'prefix:{lead}')
            primary = primary or f'prefix:{lead}'

    # 2. Shared Korean title / role suffixes
    for tok in tokens:
        matched_title = _match_title_suffix(tok)
        if matched_title:
            tkey = f'title:{matched_title}'
            if tkey not in keys:
                keys.append(tkey)
            if not primary:
                primary = tkey

    # 3. Shared character surnames / aliases (e.g., "우상희" <-> "우 이사", "강현" <-> "강윤")
    is_non_person = any(tag in (info or '') for tag in ('組織', '地名', '場所', '조직', '장소'))
    if len(tokens) >= 2 and len(tokens[0]) == 1 and _is_hangul_word(tokens[0]) and _match_title_suffix(tokens[1]):
        skey = f'surname:{tokens[0]}'
        keys.append(skey)
        if not primary:
            primary = skey
    elif len(tokens) == 1 and _is_hangul_word(tokens[0]) and 2 <= len(tokens[0]) <= 4:
        if ('人名' in (info or '') or '인물' in (info or '') or (not is_non_person and not _match_title_suffix(tokens[0]))):
            skey = f'surname:{tokens[0][0]}'
            keys.append(skey)
            if not primary:
                primary = skey

    return keys, (primary or f'singleton:{src}')


def cluster_glossary_terms(glossary: List[Dict], batch_size: int = 10) -> List[List[Tuple[int, Dict]]]:
    """
    Cluster related terms (shared titles, surnames/aliases, org/brand prefixes) so they land
    in the same LLM review batch, packing clusters cleanly without exceeding `batch_size`.
    """
    n = len(glossary)
    if n == 0:
        return []
    batch_size = max(1, int(batch_size or 10))

    # Pre-scan multi-token leading tokens so single tokens like "WS" link to "WS 기업"
    multi_prefixes = set()
    for term in glossary:
        src = (term.get('src') or term.get('source') or '').strip()
        toks = re.findall(r'[A-Za-z0-9]+|[가-힣]+', src)
        if len(toks) >= 2 and (toks[0].isascii() or len(toks[0]) >= 2):
            multi_prefixes.add(toks[0].lower())
        ascii_lead = re.match(r'^([A-Za-z]{2,})', src)
        if ascii_lead and len(src) > len(ascii_lead.group(1)):
            multi_prefixes.add(ascii_lead.group(1).lower())

    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    key_to_indices: Dict[str, List[int]] = {}
    primary_keys: List[str] = []
    for idx, term in enumerate(glossary):
        src = (term.get('src') or term.get('source') or '').strip()
        info = (term.get('category') or term.get('info') or '').strip()
        keys, primary = _extract_term_cluster_keys(src, info, multi_prefixes)
        primary_keys.append(primary)
        for k in keys:
            key_to_indices.setdefault(k, []).append(idx)

    for indices in key_to_indices.values():
        if len(indices) > 1:
            base = indices[0]
            for other in indices[1:]:
                union(base, other)

    components: Dict[int, List[Tuple[int, Dict]]] = {}
    for idx, term in enumerate(glossary):
        components.setdefault(find(idx), []).append((idx, term))

    # Split any oversized component by tight primary sub-groups so pairs stay side-by-side
    atomic_groups: List[List[Tuple[int, Dict]]] = []
    for comp in components.values():
        if len(comp) <= batch_size:
            atomic_groups.append(comp)
        else:
            subgroups: Dict[str, List[Tuple[int, Dict]]] = {}
            for idx, term in comp:
                subgroups.setdefault(primary_keys[idx], []).append((idx, term))
            ordered_subs = sorted(subgroups.values(), key=lambda g: g[0][0])
            for sg in ordered_subs:
                if len(sg) <= batch_size:
                    atomic_groups.append(sg)
                else:
                    for start in range(0, len(sg), batch_size):
                        atomic_groups.append(sg[start:start + batch_size])

    # Sort multi-term clusters first for best bin packing while preserving rough order
    atomic_groups.sort(key=lambda g: (0 if len(g) > 1 else 1, g[0][0]))

    batches: List[List[Tuple[int, Dict]]] = []
    for grp in atomic_groups:
        placed = False
        for batch in batches:
            if len(batch) + len(grp) <= batch_size:
                batch.extend(grp)
                placed = True
                break
        if not placed:
            batches.append(list(grp))

    return batches


class GlossaryReviewEngine:
    """
    Glossary review engine.

    Features:
    1. Two review passes (basic review + consistency review)
    2. Supports editing dst (translation) and info (gender/category)
    3. Only shows terms that were changed
    4. Download includes everything (for use in translation)
    """

    def __init__(self, client, model, api_key=None, base_url=None, should_stop=None, custom_prompt="", output_language="zh-HK"):
        if client is None and api_key:
            try:
                from app_state import _build_openai_client
                client = _build_openai_client(api_key, base_url, max_concurrency=10)
            except Exception:
                import openai
                normalized_url = (base_url or 'https://api.deepseek.com').strip().rstrip('/')
                kwargs = {'api_key': api_key, 'base_url': normalized_url}
                if 'openrouter.ai' in normalized_url.lower():
                    kwargs['default_headers'] = {
                        'HTTP-Referer': os.environ.get('OPENROUTER_REFERER', 'http://localhost:5000'),
                        'X-Title': 'KTale',
                    }
                client = openai.OpenAI(**kwargs)
        self.client = client
        self.model = model
        self.should_stop = should_stop
        self.stopped = False
        self.custom_prompt = custom_prompt or ""
        self.output_language = normalize_output_language(output_language)
        self.modification_history = []  # Records all modifications

    def _build_system_prompt(self, output_language: Optional[str] = None) -> str:
        lang = normalize_output_language(output_language or self.output_language)
        if lang == 'simplified':
            return (
                "你是专业的韩文翻译术语审查员。"
                "请结合上下文语境准确审校术语译名，保持称号、人名和专有名词前后完全一致；"
                "若非人名术语在不同语境确有超过一个合理译名，可用半形斜线 / 分隔（如：公司内部/男子），让正文翻译 AI 依上下文自选；"
                "仅当语境明确提及血缘/家庭兄弟姐妹关系时，在 sibling_note 简明标注手足关系并严格返回 JSON 数组。"
            )
        if lang == 'zh-TW':
            return (
                "你是專業的韓文翻譯術語審查員。\n"
                "【繁體中文（台灣）書面語與台灣讀者本地化規範（務必嚴格遵守）】\n"
                "1. 目標文體：自然、典雅的「繁體中文書面語」，符合台灣讀者的閱讀與文化習慣。\n"
                "2. 嚴禁廣東話口語字（佢、係、啲、唔、嘅、喺、咗、咁、冇、乜、嘢、嚟），並避免中國內地專用詞與生硬直譯（例如：韓國「수능」依語境譯為「學測」「大考」或「大學入學試」而非「高考」；「원룸」譯為「套房」而非「單間套房」；「網路」「軟體」「資訊」採用台灣慣用寫法）。\n"
                "3. 繁體字與英文縮寫規範：確保全部輸出皆為純正繁體中文（零簡體字殘留）；英文縮寫與中文之間（如 WS 系列詞條）在同組詞條中必須保持完全統一的空格與命名規則。\n"
                "4. 不可擅自刪除詞條：即使判斷某詞條為普通詞彙建議移除，也必須在回傳 JSON 中保留該項目並設定 action 為 \"drop\"，讓譯者審核決定。\n"
                "5. 兄弟姊妹偵測原則：僅當語境明確出現血緣／家庭兄弟姊妹線索時才填寫 sibling_note，禁止臆測或標記情侶／職場敬稱。\n"
                "6. 多義詞斜線規範：若非人名詞條依書中不同語境確有多於一個合理譯名，可用半形斜線 / 分隔保留多個候選譯名（例：公司內部/男子），讓正文翻譯 AI 依前後文擇一使用；無錯誤時應保留有效斜線譯名。"
            )
        return (
            "你是專業的韓文翻譯術語審查員。\n"
            "【繁體中文書面語與香港讀者本地化規範（務必嚴格遵守）】\n"
            "1. 目標文體：自然、典雅的「繁體中文書面語」，符合香港讀者的閱讀與文化習慣。\n"
            "2. 嚴禁廣東話口語字：絕對不可使用「佢、係、啲、唔、嘅、喺、咗、咁、冇、乜、嘢、嚟」等粵語口語或方言用字。\n"
            "3. 避免中國內地專用詞與生硬直譯：優先採用自然繁體書面語（例如：韓國「수능」避免譯作「高考」，應譯為「公開試」「大考」或「大學入學試」；「원룸」避免譯作「單間套房」，應譯為「開放式單位」或「套房」）。\n"
            "4. 繁體字與英文縮寫規範：確保全部輸出皆為純正繁體中文（零簡體字殘留）；英文縮寫與中文之間（如 WS 系列詞條）在同組詞條中必須保持完全統一的空格與命名規則。\n"
            "5. 不可擅自刪除詞條：即使判斷某詞條為普通詞彙建議移除，也必須在回傳 JSON 中保留該項目並設定 action 為 \"drop\"，讓譯者審核決定。\n"
            "6. 兄弟姊妹偵測原則：僅當語境明確出現血緣／家庭兄弟姊妹線索時才填寫 sibling_note，禁止臆測或標記情侶／職場敬稱。\n"
            "7. 多義詞斜線規範：若非人名詞條依書中不同語境確有多於一個合理譯名，可用半形斜線 / 分隔保留多個候選譯名（例：公司內部/男子），讓正文翻譯 AI 依前後文擇一使用；無錯誤時應保留有效斜線譯名。"
        )

    def first_round_review(self, glossary: List[Dict], novel_background: str,
                          callback=None, should_stop=None,
                          skip_indices=None, initial_reviewed=None,
                          initial_modifications=None, checkpoint_out=None,
                          output_language: Optional[str] = None,
                          batch_size: int = 10,
                          concurrency: int = 1) -> Tuple[List[Dict], List[Dict]]:
        """
        First review pass: clustered, context-grounded review with cooperative stop, concurrency, and checkpoint/resume.
        """
        print("\n=== 第一輪校對：基礎審查 ===")

        lang = normalize_output_language(output_language or self.output_language)
        stop_fn = should_stop or self.should_stop
        self.stopped = False
        completed_set = set(skip_indices or [])
        modifications = list(initial_modifications or [])
        reviewed_by_idx: Dict[int, Dict] = {}
        try:
            workers = max(1, int(concurrency or 1))
        except (TypeError, ValueError):
            workers = 1

        prior_by_src = {
            (t.get('src') or t.get('source') or ''): t
            for t in (initial_reviewed or [])
            if (t.get('src') or t.get('source'))
        }
        for idx, orig in enumerate(glossary):
            if idx in completed_set:
                src_key = (orig.get('src') or orig.get('source') or '')
                reviewed_by_idx[idx] = prior_by_src.get(src_key, dict(orig))

        total = len(glossary)
        batches = cluster_glossary_terms(glossary, batch_size=batch_size)

        if checkpoint_out is not None:
            checkpoint_out['reviewed_indices'] = sorted(completed_set)
            checkpoint_out['reviewed_terms'] = [reviewed_by_idx[i] for i in range(total) if i in reviewed_by_idx]
            checkpoint_out['modifications'] = list(modifications)
            checkpoint_out['total'] = total

        pending_batches = [
            [(idx, term) for idx, term in batch_pairs if idx not in completed_set]
            for batch_pairs in batches
        ]
        pending_batches = [b for b in pending_batches if b]

        state_lock = threading.Lock()
        failed_errors: Dict[int, Dict[str, str]] = {}
        if isinstance(checkpoint_out, dict):
            for k, v in (checkpoint_out.get('failed_errors') or {}).items():
                try:
                    idx_k = int(k)
                    if idx_k not in completed_set and isinstance(v, dict):
                        failed_errors[idx_k] = v
                except (TypeError, ValueError):
                    pass

        def _commit_batch(pending_pairs, batch_results):
            by_source: Dict[str, Dict] = {}
            for res in (batch_results or []):
                if not isinstance(res, dict):
                    continue
                k = (res.get('source') or res.get('korean_term') or res.get('src') or '').strip()
                if k and k not in by_source:
                    by_source[k] = res

            with state_lock:
                for pos, (idx, original_term) in enumerate(pending_pairs):
                    src_key = (original_term.get('src') or original_term.get('source') or '').strip()
                    ai_result = by_source.get(src_key)
                    if ai_result is None and pos < len(batch_results) and isinstance(batch_results[pos], dict):
                        ai_result = batch_results[pos]
                    if ai_result is None:
                        ai_result = {
                            'source': src_key,
                            'original_translation': original_term.get('dst', ''),
                            'translation': original_term.get('dst', ''),
                            'action': 'keep',
                            'reason': '',
                        }

                    reviewed_term = self._merge_ai_result(original_term, ai_result, output_language=lang)
                    reviewed_by_idx[idx] = reviewed_term

                    if ai_result.get('review_failed'):
                        failed_errors[idx] = {
                            'src': src_key,
                            'reason': str(ai_result.get('error') or '校對批次失敗'),
                        }
                    else:
                        failed_errors.pop(idx, None)
                        completed_set.add(idx)
                        if self._has_modification(original_term, reviewed_term):
                            modifications.append({
                                'src': original_term.get('src', ''),
                                'original_dst': original_term.get('dst', ''),
                                'reviewed_dst': reviewed_term.get('dst', ''),
                                'original_info': original_term.get('info', ''),
                                'reviewed_info': reviewed_term.get('info', ''),
                                'action': reviewed_term.get('review_action', 'modify'),
                                'reason': reviewed_term.get('review_reason', '') or ai_result.get('reason') or ai_result.get('justification', ''),
                                'should_delete': reviewed_term.get('review_action') == 'drop',
                                'round': 1
                            })

                ordered_so_far = [reviewed_by_idx[i] for i in range(total) if i in reviewed_by_idx]
                err_logs = [
                    {
                        'index': i,
                        'label': failed_errors[i].get('src') or f'術語 #{i + 1}',
                        'reason': failed_errors[i].get('reason') or '校對批次失敗',
                    }
                    for i in sorted(failed_errors.keys())[:200]
                ]
                if checkpoint_out is not None:
                    checkpoint_out['reviewed_indices'] = sorted(completed_set)
                    checkpoint_out['reviewed_terms'] = ordered_so_far
                    checkpoint_out['modifications'] = list(modifications)
                    checkpoint_out['total'] = total
                    checkpoint_out['failed_indices'] = sorted(failed_errors.keys())
                    checkpoint_out['failed_errors'] = {str(k): v for k, v in sorted(failed_errors.items())}
                done_now = len(completed_set)
                fixed_now = len(modifications)
                fail_now = len(failed_errors)

            if callback:
                callback({
                    'current': done_now,
                    'total': total,
                    'percent': int((done_now / total) * 100) if total else 100,
                    'fixed': fixed_now,
                    'failed': fail_now,
                    'error_logs': err_logs,
                    'message': f'第一輪校對 {done_now}/{total}'
                })

        if workers == 1:
            for pending_pairs in pending_batches:
                if stop_fn and stop_fn():
                    self.stopped = True
                    break

                if callback:
                    done = len(completed_set)
                    callback({
                        'current': done,
                        'total': total,
                        'percent': int((done / total) * 100) if total else 0,
                        'message': f'第一輪校對 {done}/{total}'
                    })

                pending_terms = [term for _, term in pending_pairs]
                batch_results = self._review_batch(
                    pending_terms, novel_background, round_num=1, output_language=lang
                )
                _commit_batch(pending_pairs, batch_results)
        else:
            def _run_batch(pending_pairs):
                if stop_fn and stop_fn():
                    return pending_pairs, None
                pending_terms = [term for _, term in pending_pairs]
                return pending_pairs, self._review_batch(
                    pending_terms, novel_background, round_num=1, output_language=lang
                )

            for wave_start in range(0, len(pending_batches), workers):
                if stop_fn and stop_fn():
                    self.stopped = True
                    break
                wave = pending_batches[wave_start:wave_start + workers]
                if callback:
                    with state_lock:
                        done = len(completed_set)
                    callback({
                        'current': done,
                        'total': total,
                        'percent': int((done / total) * 100) if total else 0,
                        'message': f'第一輪校對 {done}/{total}'
                    })
                with ThreadPoolExecutor(max_workers=min(workers, len(wave))) as pool:
                    futures = [pool.submit(_run_batch, bp) for bp in wave]
                    for fut in as_completed(futures):
                        pending_pairs, batch_results = fut.result()
                        if batch_results is not None:
                            _commit_batch(pending_pairs, batch_results)
                if stop_fn and stop_fn():
                    self.stopped = True
                    break

        reviewed_glossary = [reviewed_by_idx[i] for i in range(total) if i in reviewed_by_idx]
        print(f"✅ 第一輪完成：{len(modifications)} 個術語有修改或建議移除")
        return reviewed_glossary, modifications

    def second_round_review(self, glossary: List[Dict], novel_background: str,
                           callback=None, should_stop=None,
                           checkpoint_out=None,
                           output_language: Optional[str] = None,
                           batch_size: int = 20,
                           concurrency: int = 1) -> Tuple[List[Dict], List[Dict]]:
        """
        Second review pass: concurrent, resumable consistency review across all named entities.
        """
        print("\n=== 第二輪校對：一致性審查 ===")

        lang = normalize_output_language(output_language or self.output_language)
        stop_fn = should_stop or self.should_stop
        self.stopped = False

        named_entity_re = re.compile(
            r'人名|男性|女性|性別|角色|人物|組織|團體|機構|公司|品牌|場所|地名|地點|地區|稱號|職稱|職業|專有名詞|神祇|傳說|인물|조직|장소|지명'
        )

        entities = []
        other_terms = []
        for t in glossary:
            cat = str(t.get('category') or t.get('info') or '').strip()
            if t.get('review_action') != 'drop' and named_entity_re.search(cat):
                entities.append(t)
            else:
                other_terms.append(t)

        print(f"   命名實體: {len(entities)} 個")
        print(f"   其他: {len(other_terms)} 個")

        modifications: List[Dict] = []
        reviewed_by_idx: Dict[int, Dict] = {}
        total_entities = len(entities)

        if entities:
            step = max(1, int(batch_size or 20))
            try:
                workers = max(1, int(concurrency or 1))
            except (TypeError, ValueError):
                workers = 1

            completed_set = set((checkpoint_out or {}).get('reviewed_indices') or [])
            prior_by_src = {
                (t.get('src') or t.get('source') or ''): t
                for t in ((checkpoint_out or {}).get('reviewed_terms') or [])
                if (t.get('src') or t.get('source'))
            }
            for idx, orig in enumerate(entities):
                if idx in completed_set:
                    src_key = (orig.get('src') or orig.get('source') or '')
                    reviewed_by_idx[idx] = prior_by_src.get(src_key, dict(orig))
            if checkpoint_out is not None and checkpoint_out.get('modifications'):
                modifications.extend(checkpoint_out['modifications'])

            pending_batches = [
                [(idx, entities[idx]) for idx in range(start, min(start + step, total_entities)) if idx not in completed_set]
                for start in range(0, total_entities, step)
            ]
            pending_batches = [b for b in pending_batches if b]
            state_lock = threading.Lock()

            def _commit_round2_batch(pending_pairs, batch_results):
                by_source: Dict[str, Dict] = {}
                for res in (batch_results or []):
                    if not isinstance(res, dict):
                        continue
                    k = (res.get('source') or res.get('korean_term') or res.get('src') or '').strip()
                    if k and k not in by_source:
                        by_source[k] = res

                with state_lock:
                    for pos, (idx, original_term) in enumerate(pending_pairs):
                        src_key = (original_term.get('src') or original_term.get('source') or '').strip()
                        ai_result = by_source.get(src_key)
                        if ai_result is None and pos < len(batch_results) and isinstance(batch_results[pos], dict):
                            ai_result = batch_results[pos]
                        if ai_result is None:
                            ai_result = {
                                'source': src_key,
                                'original_translation': original_term.get('dst', ''),
                                'translation': original_term.get('dst', ''),
                                'action': 'keep',
                                'reason': '',
                            }
                        reviewed_term = self._merge_ai_result(original_term, ai_result, output_language=lang)
                        reviewed_by_idx[idx] = reviewed_term

                        if self._has_modification(original_term, reviewed_term):
                            modifications.append({
                                'src': original_term.get('src', ''),
                                'original_dst': original_term.get('dst', ''),
                                'reviewed_dst': reviewed_term.get('dst', ''),
                                'original_info': original_term.get('info', ''),
                                'reviewed_info': reviewed_term.get('info', ''),
                                'reason': reviewed_term.get('review_reason', '') or ai_result.get('justification', ''),
                                'round': 2
                            })
                        completed_set.add(idx)

                    if checkpoint_out is not None:
                        checkpoint_out['reviewed_indices'] = sorted(completed_set)
                        checkpoint_out['reviewed_terms'] = [
                            reviewed_by_idx[i] for i in range(total_entities) if i in reviewed_by_idx
                        ]
                        checkpoint_out['modifications'] = list(modifications)
                        checkpoint_out['total'] = total_entities
                    done_now = len(completed_set)

                if callback:
                    callback({
                        'current': done_now,
                        'total': total_entities,
                        'percent': int((done_now / total_entities) * 100) if total_entities else 100,
                        'message': f'第二輪校對（一致性） {done_now}/{total_entities}'
                    })

            if workers == 1:
                for pending_pairs in pending_batches:
                    if stop_fn and stop_fn():
                        self.stopped = True
                        break
                    pending_terms = [term for _, term in pending_pairs]
                    batch_results = self._review_batch(
                        pending_terms, novel_background, round_num=2, output_language=lang
                    )
                    _commit_round2_batch(pending_pairs, batch_results)
            else:
                def _run_r2_batch(pending_pairs):
                    if stop_fn and stop_fn():
                        return pending_pairs, None
                    pending_terms = [term for _, term in pending_pairs]
                    return pending_pairs, self._review_batch(
                        pending_terms, novel_background, round_num=2, output_language=lang
                    )

                for wave_start in range(0, len(pending_batches), workers):
                    if stop_fn and stop_fn():
                        self.stopped = True
                        break
                    wave = pending_batches[wave_start:wave_start + workers]
                    with ThreadPoolExecutor(max_workers=min(workers, len(wave))) as pool:
                        futures = [pool.submit(_run_r2_batch, bp) for bp in wave]
                        for fut in as_completed(futures):
                            pending_pairs, batch_results = fut.result()
                            if batch_results is not None:
                                _commit_round2_batch(pending_pairs, batch_results)
                    if stop_fn and stop_fn():
                        self.stopped = True
                        break

        final_glossary = [reviewed_by_idx[i] for i in range(total_entities) if i in reviewed_by_idx]
        final_glossary.extend(other_terms)

        print(f"✅ 第二輪完成：{len(modifications)} 個術語被修改")
        return final_glossary, modifications

    @staticmethod
    def _is_retryable_review_exc(exc: Exception) -> bool:
        code = getattr(exc, 'status_code', None)
        if code is None:
            resp = getattr(exc, 'response', None)
            code = getattr(resp, 'status_code', None)
        if isinstance(code, int) and (code == 429 or 500 <= code < 600):
            return True
        msg = str(exc).lower()
        return any(tok in msg for tok in (
            '429', 'rate limit', 'too many requests', 'timeout', 'timed out',
            'connection', 'temporarily unavailable', '502', '503', '504',
        ))

    def _review_batch(self, batch: List[Dict], novel_background: str,
                     round_num: int = 1, output_language: Optional[str] = None) -> List[Dict]:
        """
        Call the AI to review a batch of terms with exponential backoff + jitter on transient failures.
        """
        lang = output_language or self.output_language or 'traditional'
        prompt = self._build_review_prompt(batch, novel_background, round_num, output_language=lang)
        system_prompt = self._build_system_prompt(lang)

        create_kwargs = {
            'model': self.model,
            'messages': [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt}
            ],
            'temperature': 0.3,
        }
        if 'openrouter.ai' in str(getattr(self.client, 'base_url', '') or '').lower():
            create_kwargs['extra_headers'] = {
                'HTTP-Referer': os.environ.get('OPENROUTER_REFERER', 'http://localhost:5000'),
                'X-Title': 'KTale',
            }

        max_retries = 4
        last_err: Optional[Exception] = None
        for attempt in range(max_retries + 1):
            if self.should_stop and self.should_stop():
                self.stopped = True
                break
            try:
                response = self.client.chat.completions.create(**create_kwargs)
                output = response.choices[0].message.content
                if output and str(output).strip():
                    parsed = self._parse_ai_response(output)
                    if parsed:
                        return parsed
                raise ValueError("Empty or unparseable review response")
            except Exception as e:
                last_err = e
                is_retryable = self._is_retryable_review_exc(e) or isinstance(e, ValueError)
                if is_retryable and attempt < max_retries:
                    wait_s = min(30.0, (2 ** attempt) * 0.5 + random.uniform(0.05, 0.5))
                    deadline = time.monotonic() + wait_s
                    while time.monotonic() < deadline:
                        if self.should_stop and self.should_stop():
                            self.stopped = True
                            break
                        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
                    if self.stopped:
                        break
                    continue
                break

        sample_srcs = [t.get('src', '') for t in batch[:3]]
        err_msg = str(last_err or '校對批次失敗')
        print(f"  ❌ 術語校對批次失敗 (round={round_num}, size={len(batch)}, sample={sample_srcs}): {err_msg}")
        return [{
            'source': t.get('src', ''),
            'original_translation': t.get('dst', ''),
            'translation': t.get('dst', ''),
            'action': 'keep',
            'reason': '',
            'review_failed': True,
            'error': err_msg,
        } for t in batch]

    def _build_review_prompt(self, batch: List[Dict], novel_background: str,
                            round_num: int, output_language: Optional[str] = None) -> str:
        """Build the context-grounded review prompt."""
        lang = normalize_output_language(output_language or self.output_language)

        def _term_contexts(t: Dict) -> List[str]:
            ctxs = t.get('contexts')
            if isinstance(ctxs, list) and ctxs:
                return [str(c) for c in ctxs[:10] if str(c).strip()]
            ref = (t.get('reference') or '').strip()
            return [ref] if ref else []

        custom_section = ""
        if self.custom_prompt and str(self.custom_prompt).strip():
            custom_section = f"\n額外校對指示（風格與內容層）：\n{str(self.custom_prompt).strip()}\n"

        if round_num == 1:
            localization_block = ""
            if lang == 'zh-TW':
                localization_block = """
本地化規範（台灣讀者適用·繁體中文書面語）：
- 所有譯名與理由一律使用自然流暢的「繁體中文書面語」，符合台灣讀者習慣（如「網路」「軟體」「資訊」），嚴禁廣東話口語字（如：佢、係、啲、唔、嘅、喺、咗、咁、冇）。
- 避免中國內地專用詞（如韓國「수능」譯為「學測／大學入學試」而非「高考」；「원룸」譯為「套房」而非「單間套房」）。
- 嚴禁簡體字殘留；同一組詞條（如 WS 系列、同職稱詞條）須統一空格與稱謂（例：統一譯為「課長」或「科長」）。
"""
            elif lang != 'simplified':
                localization_block = """
本地化規範（香港讀者適用·繁體中文書面語）：
- 所有譯名與理由一律使用自然流暢的「繁體中文書面語」，嚴禁廣東話口語字（如：佢、係、啲、唔、嘅、喺、咗、咁、冇）。
- 避免中國內地專用詞（如韓國「수능」譯為「公開試／大學入學試」而非「高考」；「원룸」譯為「開放式單位／套房」而非「單間套房」）。
- 嚴禁簡體字殘留；同一組詞條（如 WS 系列、同職稱詞條）須統一空格與稱謂（例：統一譯為「課長」或「科長」）。
"""
            def _term_tier(t: Dict) -> str:
                src_str = (t.get('src') or '').strip()
                try:
                    freq_val = int(t.get('frequency') if t.get('frequency') is not None else 1)
                except (TypeError, ValueError):
                    freq_val = 1
                if src_str and novel_background and src_str in novel_background:
                    return 'S'
                return 'A' if freq_val >= 5 else 'C'

            payload = [{
                'source': t.get('src', ''),
                'translation': t.get('dst', ''),
                'category': t.get('category') or t.get('info', ''),
                'frequency': t.get('frequency', 1),
                'tier': _term_tier(t),
                'contexts': _term_contexts(t),
            } for t in batch]

            prompt = f"""請結合各術語在書中的實際語境句，審查以下韓文術語的中文翻譯。

小說背景：
{novel_background}

待審查術語（含出現次數與書中語境）：
{json.dumps(payload, ensure_ascii=False, indent=2)}

審查規則：
1. **結合語境判斷**：務必閱讀 `contexts` 判斷是否為慣用語／俗語（如「사오정」依語境判斷為「沙悟淨」而非人名）、角色性別與上下級關係。
2. **稱謂與品牌一致**：同批次已將相關職稱、姓氏、組織前綴聚類，請確保同組術語的職稱譯名及英文縮寫空格格式 100% 統一。
3. **人名與分類**：確認音譯自然、性別標註正確（男性人名／女性人名／性別不明）；其餘分類如 組織、職稱、場所、其他。
4. **血緣手足偵測與性別糾正（僅限兄弟姊妹）**：請檢查各角色最多 10 句的 `contexts`，僅當出現明確家庭／血緣手足線索（如 `여동생`、`남동생`、`동생`、`친형`、`친오빠`、`친누나`、`친언니`、`쌍둥이`，或語境明確指家人兄妹／姊弟之 `형`／`오빠`／`누나`／`언니`）時，於 `sibling_note` 填入精簡繁體中文書面語且**不含外層括號**（例如：`有妹妹：姜潤`、`有妹妹`、`姜賢的妹妹`、`有哥哥：姜賢`）。嚴禁標記職場或戀愛敬稱（`오빠`/`형`/`누나`/`언니`）或其他一般人際關係；無明確證據時 `sibling_note` 必須回傳空字串 `""`，不得臆測。若語境證明原本性別分類有誤（例如 `강윤` 被誤標為 `男性人名` 但語境明確提及 `여동생`），須將 `category` 改為 `女性人名`、`action` 設為 `"modify"`，並在 `reason` 說明（例：`修正性別與手足關係：原文提及為姜賢的妹妹`）。
5. **普通詞／雜訊**：若明顯屬於純普通名詞或非專有名詞，請將 `action` 設為 `"drop"` 並說明原因，但**不可省略該筆項目**。
6. **權重等級（tier）**：`S`（出現於背景設定）與 `A`（高頻詞 ≥5）屬於核心設定，請優先保留並嚴格統一譯名；`C`（低頻詞 <5）僅在明顯誤譯或確屬普通詞彙時謹慎修訂或建議移除。
7. **多義詞（`/` 分隔）**：若非人名術語於 `contexts` 中依語境有 >1 種合理譯法（例如不同情境有不同含義或稱謂），可用半形斜線 `/` 分隔保留多個候選譯名（例：`公司內部/男子`、`魔法師/術士`），讓後續正文翻譯 AI 依上下文自行擇一選用；既有合理的 `/` 多義詞條請勿擅自刪減。
{localization_block}{custom_section}
【強制輸出協議（不可覆蓋）】
請嚴格返回 JSON 陣列（每筆輸入術語都必須回傳一筆對應結果）：
[
  {{
    "source": "原文韓文術語",
    "original_translation": "審查前原譯文",
    "translation": "最終建議譯文（如 keep 或 drop 則維持原譯文；非人名多義詞可用 / 分隔多個候選譯名）",
    "category": "建議分類（除非語境證明性別誤判否則維持原分類）",
    "sibling_note": "簡潔手足備註（無外層括號，無明確血緣兄弟姊妹證據時填空字串 \"\"）",
    "action": "keep | modify | drop",
    "reason": "簡潔一行繁體中文說明（keep 時填空字串 \"\"；modify 與 drop 必填，如：統一職稱：科長 → 課長、修正性別與手足關係：原文提及為姜賢的妹妹、建議移除：一般名詞／非專有名詞）"
  }}
]
只返回合法 JSON 陣列，不可省略任何項目。"""

        else:
            # Second pass: consistency review
            prompt = f"""請審查以下人名術語的**性別和翻譯一致性**。

小說背景：
{novel_background}

人名列表：
{json.dumps([{
    'source': t.get('src', ''),
    'translation': t.get('dst', ''),
    'category': t.get('category') or t.get('info', ''),
    'contexts': _term_contexts(t),
} for t in batch], ensure_ascii=False, indent=2)}

一致性規則：
1. **性別判斷**：根據上下文、代詞、稱謂判斷性別（必須是：男性人名/女性人名）
2. **音譯一致性**：相似發音的人名應使用相似的中文字
3. **關係一致性**：家族成員、兄弟姐妹的翻譯風格應一致
4. **血緣手足標註**：僅當 `contexts` 明確提及兄弟姊妹血緣線索時填寫 `sibling_note`（不含括號），無證據時填 `""`。
{custom_section}
【強制輸出協議（不可覆蓋）】
請嚴格返回 JSON 陣列（每筆輸入術語都必須回傳一筆對應結果）：
[
  {{
    "source": "原文",
    "original_translation": "原譯文",
    "translation": "建議譯文（如無需修改則與原譯文相同）",
    "category": "建議分類（必須包含性別）",
    "sibling_note": "簡潔手足備註（無外層括號，無明確證據填空字串 \"\"）",
    "action": "keep | modify | drop",
    "reason": "一致性審查理由（keep 時填空字串 \"\"）"
  }}
]
只返回合法 JSON 陣列，不可省略任何項目。"""

        return prompt

    def _consistency_check_batch(self, batch: List[Dict],
                                 novel_background: str) -> List[Dict]:
        """Consistency check (used only in the second review pass)."""
        return self._review_batch(batch, novel_background, round_num=2)

    def _parse_ai_response(self, response_text: str) -> List[Dict]:
        """Parse JSON array from AI reply with 3 layers including truncated-array repair."""
        if not response_text:
            return []

        clean_text = re.sub(r'```json\s*|\s*```', '', str(response_text)).strip()

        # Layer 1: direct parse
        try:
            parsed = json.loads(clean_text)
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            pass

        # Layer 2: extract complete JSON array substring
        match = re.search(r'\[.*\]', clean_text, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError:
                pass

        # Layer 3: repair truncated JSON array (common when output hits max_tokens)
        first_bracket = clean_text.find('[')
        if first_bracket != -1:
            last_brace = clean_text.rfind('}', first_bracket)
            if last_brace != -1:
                try:
                    repaired = json.loads(clean_text[first_bracket:last_brace + 1] + ']')
                    if isinstance(repaired, list):
                        return repaired
                except json.JSONDecodeError:
                    pass

        print("  ⚠️ JSON 解析失敗")
        return []

    def _merge_ai_result(self, original: Dict, ai_result: Dict, output_language: Optional[str] = None) -> Dict:
        """Merge structured or legacy AI review output into the original term without deleting drop items."""
        merged = original.copy()
        lang = normalize_output_language(output_language or self.output_language)
        to_trad = lang != 'simplified'

        orig_dst = str(original.get('dst', '') or '')
        orig_cat = str(original.get('category') or original.get('info') or '')

        new_dst_raw = ai_result.get('translation')
        if new_dst_raw is None:
            new_dst_raw = ai_result.get('recommended_translation', orig_dst)
        new_dst = advanced_to_traditional(str(new_dst_raw), target_lang=lang) if to_trad else str(new_dst_raw)

        new_cat_raw = ai_result.get('category')
        if new_cat_raw is None:
            new_cat_raw = ai_result.get('recommended_info')
        if new_cat_raw is not None and str(new_cat_raw).strip():
            cat_val = advanced_to_traditional(str(new_cat_raw).strip(), target_lang=lang) if to_trad else str(new_cat_raw).strip()
            merged['info'] = cat_val
            merged['category'] = cat_val
        elif orig_cat:
            merged['info'] = orig_cat
            merged['category'] = orig_cat

        action = str(ai_result.get('action') or '').strip().lower()
        if action not in ('keep', 'modify', 'drop'):
            if ai_result.get('should_delete', False):
                action = 'drop'
            elif new_dst != orig_dst or merged.get('info', '') != orig_cat:
                action = 'modify'
            else:
                action = 'keep'

        raw_reason = str(
            ai_result.get('reason')
            or ai_result.get('deletion_reason')
            or ai_result.get('justification')
            or ''
        ).strip()
        if to_trad and raw_reason:
            raw_reason = advanced_to_traditional(raw_reason, target_lang=lang)

        if 'sibling_note' in ai_result:
            sib_val = _clean_sibling_note(ai_result.get('sibling_note'))
            if to_trad and sib_val:
                sib_val = advanced_to_traditional(sib_val, target_lang=lang)
            merged['sibling_note'] = sib_val
        else:
            merged['sibling_note'] = _clean_sibling_note(original.get('sibling_note'))

        orig_trans_val = str(ai_result.get('original_translation') or orig_dst)
        if to_trad and orig_trans_val:
            orig_trans_val = advanced_to_traditional(orig_trans_val, target_lang=lang)

        if action == 'drop':
            merged['dst'] = orig_dst if not new_dst else new_dst
            merged['review_action'] = 'drop'
            merged['review_reason'] = raw_reason or '建議移除：一般名詞／非專有名詞'
            merged['original_translation'] = orig_trans_val
        elif action == 'modify' or new_dst != orig_dst or merged.get('info', '') != orig_cat:
            merged['dst'] = new_dst
            merged['review_action'] = 'modify'
            merged['review_reason'] = raw_reason
            merged['original_translation'] = orig_trans_val
        else:
            merged['dst'] = new_dst
            merged['review_action'] = 'keep'
            merged['review_reason'] = ''
            merged['original_translation'] = orig_trans_val

        return merged

    def _has_modification(self, original: Dict, reviewed: Dict) -> bool:
        """Check whether anything changed or was flagged."""
        dst_changed = original.get('dst', '') != reviewed.get('dst', '')
        info_changed = original.get('info', '') != reviewed.get('info', '')
        action = reviewed.get('review_action', 'keep')
        return dst_changed or info_changed or action in ('modify', 'drop') or reviewed.get('_should_delete', False)

    def apply_manual_edits(self, glossary: List[Dict],
                          edits: List[Dict]) -> Tuple[List[Dict], List[Dict]]:
        """
        Apply manual edits.

        Args:
            glossary: The current glossary
            edits: List of manual edits [{src, dst, info}, ...]

        Returns:
            (updated_glossary, manual_modifications)
        """
        print("\n=== 應用手動編輯 ===")

        edit_map = {e['src']: e for e in edits}
        manual_modifications = []
        updated_glossary = []

        for term in glossary:
            src = term['src']

            if src in edit_map:
                edit = edit_map[src]
                original_dst = term['dst']
                original_info = term.get('info', '')

                # Apply the edit
                term['dst'] = edit.get('dst', original_dst)
                term['info'] = edit.get('info', original_info)

                # Record the modification
                if original_dst != term['dst'] or original_info != term['info']:
                    manual_modifications.append({
                        'src': src,
                        'original_dst': original_dst,
                        'reviewed_dst': term['dst'],
                        'original_info': original_info,
                        'reviewed_info': term['info'],
                        'reason': '手動編輯',
                        'round': 'manual'
                    })

            updated_glossary.append(term)

        print(f"✅ 手動編輯完成：{len(manual_modifications)} 個術語被修改")
        return updated_glossary, manual_modifications

    def export_results(self, glossary: List[Dict], modifications: List[Dict],
                      output_dir: str) -> Dict:
        """
        Export the results (unifying to traditional/simplified Chinese).

        Generates two files:
        1. modified.json - only the changed terms (for the user to review)
        2. glossary_reviewed.json - the full glossary (for use in translation)

        Args:
            glossary: The final glossary
            modifications: All modification records
            output_dir: Output directory

        Returns:
            Dict of output file paths
        """
        os.makedirs(output_dir, exist_ok=True)

        # Unify traditional/simplified Chinese
        print("\n=== 統一繁簡體 ===")
        unified_glossary_list = unified_glossary(glossary)

        # Check for and report mixed traditional/simplified usage
        mixed_count = 0
        for term in unified_glossary_list:
            mixed_info = check_mixed_chars(term.get('dst', ''))
            if mixed_info['has_mixed']:
                mixed_count += 1
                print(f"  修正: {term['src']} - {mixed_info['simplified_chars']}")

        if mixed_count > 0:
            print(f"✅ 已修正 {mixed_count} 個繁簡混雜的術語")
        else:
            print("✅ 未發現繁簡混雜")

        # 1. Export only the changed terms
        modified_path = os.path.join(output_dir, 'modified.json')
        with open(modified_path, 'w', encoding='utf-8') as f:
            json.dump(modifications, f, ensure_ascii=False, indent=2)

        print(f"\n✅ 修改記錄: {modified_path}")
        print(f"   共 {len(modifications)} 個修改")

        # 2. Export the full glossary (for translation use, already unified to traditional/simplified)
        reviewed_path = os.path.join(output_dir, 'glossary_reviewed.json')

        # Filter out terms marked for deletion
        final_glossary = [
            {'src': t['src'], 'dst': t['dst'], 'info': t.get('info', ''),
             'contexts': t.get('contexts', [])}  # Keep the full context
            for t in unified_glossary_list
            if not t.get('_should_delete', False)
        ]

        with open(reviewed_path, 'w', encoding='utf-8') as f:
            json.dump(final_glossary, f, ensure_ascii=False, indent=2)

        print(f"✅ 完整術語表: {reviewed_path}")
        print(f"   共 {len(final_glossary)} 個術語（已刪除 {len(glossary) - len(final_glossary)} 個）")
        print(f"   ✅ 已統一爲繁體中文")

        return {
            'modified': modified_path,
            'reviewed': reviewed_path,
            'stats': {
                'total': len(glossary),
                'modified': len(modifications),
                'deleted': len(glossary) - len(final_glossary),
                'final': len(final_glossary),
                'mixed_fixed': mixed_count
            }
        }


if __name__ == "__main__":
    print("✅ GlossaryReviewEngine v2.0 已就緒")
    print("   - 兩輪校對（基礎 + 一致性）")
    print("   - 支持編輯 dst 和 info")
    print("   - 只顯示修改內容")
    print("   - 完整導出用於翻譯")
