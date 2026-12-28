"""
Glossary extraction engine.
Uses an LLM API to extract terms (not simple frequency counting).
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import random
import re
import threading
import time
from collections import Counter
from urllib.parse import urlparse

import openai

try:
    from traditional_converter import (
        get_language_prompt_guidance,
        get_output_language_label,
        normalize_output_language,
        s2t_glossary,
        unified_glossary,
    )
except ImportError:
    from language.traditional_converter import (
        get_language_prompt_guidance,
        get_output_language_label,
        normalize_output_language,
        s2t_glossary,
        unified_glossary,
    )


def _normalize_base_url(base_url):
    return (base_url or "https://api.deepseek.com").strip().rstrip("/")


def _is_openrouter_url(base_url):
    try:
        host = (urlparse(_normalize_base_url(base_url)).hostname or "").lower()
    except Exception:
        return False
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


_PERSON_CATEGORY_RE = re.compile(r'人名|男性|女性|性別|角色|人物|主角|配角|反派|인물|사람')
_NON_PERSON_CATEGORY_RE = re.compile(r'組織|團體|機構|公司|品牌|場所|地名|地點|地區|物品|技能|道具|事件|稱號|職稱|職業|조직|장소|지명')


def _is_person_category(info: str) -> bool:
    cat = str(info or '').strip()
    return bool(cat and _PERSON_CATEGORY_RE.search(cat) and not _NON_PERSON_CATEGORY_RE.search(cat))


def _split_slash_candidates(raw_dst: str):
    return [p.strip() for p in re.split(r'[|/／]', str(raw_dst or '')) if p.strip()]


class GlossaryExtractor:
    """
    Glossary extractor that uses an LLM to identify terms requiring translation.
    """

    def __init__(self, api_key, base_url="https://api.deepseek.com", model="deepseek-chat",
                 custom_prompt="", output_language="zh-HK"):
        normalized_url = _normalize_base_url(base_url)
        client = None
        try:
            from app_state import _build_openai_client
            client = _build_openai_client(api_key, normalized_url, max_concurrency=10)
        except Exception:
            kwargs = {"api_key": api_key, "base_url": normalized_url}
            if _is_openrouter_url(normalized_url):
                kwargs["default_headers"] = {
                    "HTTP-Referer": os.environ.get("OPENROUTER_REFERER", "http://localhost:5000"),
                    "X-Title": "KTale",
                }
            client = openai.OpenAI(**kwargs)
        self.client = client
        self.model = model
        self.custom_prompt = (custom_prompt or "").strip()
        self.output_language = normalize_output_language(output_language)
        self.stopped = False

    def extract_from_text_chunks(self, text_chunks, source_lang="韓文", target_lang=None,
                                 chunk_char_limit=3000, callback=None, should_stop=None,
                                 skip_indices=None, initial_candidates=None, checkpoint_out=None,
                                 custom_prompt=None, concurrency=1, output_language=None,
                                 existing_glossary=None, incremental=False):
        """
        Extract glossary terms from text chunks.

        Args:
            text_chunks: List of text chunks
            source_lang: Source language
            target_lang: Target language label or code
            chunk_char_limit: Character limit per chunk
            callback: Progress callback
            should_stop: Optional callable returning True to stop cleanly
            skip_indices: Optional set/iterable of completed chunk indices to skip on resume
            initial_candidates: Optional list of candidate dicts from an earlier stopped run
            checkpoint_out: Optional dict updated incrementally with completed_indices and raw_candidates
            custom_prompt: Optional Stage 1 style prompt override
            concurrency: Worker thread count (>= 1)
            output_language: Normalized output language code ('zh-HK', 'zh-TW', 'simplified', or 'traditional')
            existing_glossary: Optional list of locked/existing glossary terms to preserve & skip re-extracting
            incremental: If True, keep all existing_glossary terms untouched and only add new terms

        Returns:
            List[dict]: Extracted glossary list [{src, dst, info, frequency}]
        """
        norm_lang = normalize_output_language(
            output_language if output_language is not None else (target_lang or getattr(self, "output_language", "zh-HK"))
        )
        effective_target_label = target_lang if (target_lang and target_lang not in ("traditional", "zh", "zh-HK", "zh-TW", "simplified", "traditional_hk", "traditional_tw")) else get_output_language_label(norm_lang)

        known_terms = list(existing_glossary or []) if (incremental or existing_glossary) else []
        existing_by_src = {}
        for item in known_terms:
            src_k = str(item.get('src') or item.get('source') or '').strip()
            if src_k and src_k not in existing_by_src:
                existing_by_src[src_k] = dict(item)

        all_candidates = list(initial_candidates or [])
        completed_set = set(skip_indices or [])
        failed_errors: Dict[int, str] = {}
        if isinstance(checkpoint_out, dict):
            for k, v in (checkpoint_out.get('failed_errors') or {}).items():
                try:
                    idx_k = int(k)
                    if idx_k not in completed_set:
                        failed_errors[idx_k] = str(v)
                except (TypeError, ValueError):
                    pass
        total_chunks = len(text_chunks)
        self.stopped = False
        self.completed_chunk_indices = sorted(completed_set)
        self.raw_candidates = list(all_candidates)
        try:
            workers = max(1, int(concurrency or 1))
        except (TypeError, ValueError):
            workers = 1

        def _sync_checkpoint_failures():
            if checkpoint_out is not None:
                checkpoint_out['failed_indices'] = sorted(failed_errors.keys())
                checkpoint_out['failed_errors'] = {str(k): v for k, v in sorted(failed_errors.items())}

        def _snapshot_error_logs():
            return [
                {'index': idx, 'label': f'第 {idx + 1} 批文本', 'reason': str(failed_errors[idx])}
                for idx in sorted(failed_errors.keys())[:200]
            ]

        if checkpoint_out is not None:
            checkpoint_out['completed_indices'] = list(self.completed_chunk_indices)
            checkpoint_out['raw_candidates'] = list(all_candidates)
            checkpoint_out['total_chunks'] = total_chunks
            _sync_checkpoint_failures()

        state_lock = threading.Lock()

        def _emit_progress(done_count, found_count, pct_override=None):
            if callback:
                pct = pct_override if pct_override is not None else (int((done_count / total_chunks) * 100) if total_chunks else 0)
                with state_lock:
                    fail_cnt = len(failed_errors)
                    err_logs = _snapshot_error_logs() if fail_cnt else []
                callback({
                    'current': done_count,
                    'total': total_chunks,
                    'percent': pct,
                    'found': found_count,
                    'failed': fail_cnt,
                    'error_logs': err_logs,
                    'message': f'提取術語中... ({done_count}/{total_chunks})'
                })

        pending_indices = [i for i in range(total_chunks) if i not in completed_set]

        if workers == 1:
            for i in pending_indices:
                if should_stop and should_stop():
                    self.stopped = True
                    break

                _emit_progress(len(completed_set), len(all_candidates))

                try:
                    candidates = self._extract_chunk(
                        text_chunks[i],
                        source_lang,
                        effective_target_label,
                        custom_prompt=custom_prompt,
                        output_language=norm_lang,
                        known_terms=known_terms if incremental else None,
                    )
                    all_candidates.extend(candidates)
                    completed_set.add(i)
                    failed_errors.pop(i, None)
                    self.completed_chunk_indices = sorted(completed_set)
                    self.raw_candidates = list(all_candidates)
                    if checkpoint_out is not None:
                        checkpoint_out['completed_indices'] = list(self.completed_chunk_indices)
                        checkpoint_out['raw_candidates'] = list(all_candidates)
                        checkpoint_out['total_chunks'] = total_chunks
                        _sync_checkpoint_failures()
                except Exception as e:
                    print(f"Chunk {i} extraction failed: {e}")
                    failed_errors[i] = str(e)
                    _sync_checkpoint_failures()
                    _emit_progress(len(completed_set), len(all_candidates))
                    continue

                _emit_progress(
                    len(completed_set),
                    len(all_candidates),
                    pct_override=int((len(completed_set) / total_chunks) * 100) if total_chunks else 100,
                )
        else:
            def _run_one(idx):
                if should_stop and should_stop():
                    return idx, None
                cands = self._extract_chunk(
                    text_chunks[idx],
                    source_lang,
                    effective_target_label,
                    custom_prompt=custom_prompt,
                    output_language=norm_lang,
                    known_terms=known_terms if incremental else None,
                )
                return idx, cands

            for wave_start in range(0, len(pending_indices), workers):
                if should_stop and should_stop():
                    self.stopped = True
                    break
                wave = pending_indices[wave_start:wave_start + workers]
                with state_lock:
                    done_init = len(completed_set)
                    found_init = len(all_candidates)
                _emit_progress(done_init, found_init)
                with ThreadPoolExecutor(max_workers=min(workers, len(wave))) as pool:
                    futures = {pool.submit(_run_one, idx): idx for idx in wave}
                    for fut in as_completed(futures):
                        idx = futures[fut]
                        try:
                            _, candidates = fut.result()
                            if candidates is None:
                                continue
                            with state_lock:
                                all_candidates.extend(candidates)
                                completed_set.add(idx)
                                failed_errors.pop(idx, None)
                                self.completed_chunk_indices = sorted(completed_set)
                                self.raw_candidates = list(all_candidates)
                                if checkpoint_out is not None:
                                    checkpoint_out['completed_indices'] = list(self.completed_chunk_indices)
                                    checkpoint_out['raw_candidates'] = list(all_candidates)
                                    checkpoint_out['total_chunks'] = total_chunks
                                    _sync_checkpoint_failures()
                                done_now = len(completed_set)
                                found_now = len(all_candidates)
                            _emit_progress(
                                done_now,
                                found_now,
                                pct_override=int((done_now / total_chunks) * 100) if total_chunks else 100,
                            )
                        except Exception as e:
                            print(f"Chunk {idx} extraction failed: {e}")
                            with state_lock:
                                failed_errors[idx] = str(e)
                                _sync_checkpoint_failures()
                                done_now = len(completed_set)
                                found_now = len(all_candidates)
                            _emit_progress(done_now, found_now)
                if should_stop and stop_fn_check(should_stop) if False else (should_stop and should_stop()):
                    self.stopped = True
                    break

        # Merge and normalize
        normalized = self._normalize_candidates(all_candidates)
        if incremental and existing_by_src:
            normalized = [
                c for c in normalized
                if (c.get('src') or '').strip() not in existing_by_src
            ]

        # Count frequencies
        glossary = self._count_frequencies(normalized, text_chunks)
        if norm_lang == 'simplified':
            glossary = s2t_glossary(glossary, to_simplified=True)
        else:
            glossary = unified_glossary(glossary, target_lang=norm_lang)

        if incremental and existing_by_src:
            try:
                from glossary_review_engine import recount_glossary_entries
            except ImportError:
                from glossary.glossary_review_engine import recount_glossary_entries
            existing_recounted = recount_glossary_entries(
                list(existing_by_src.values()),
                text_chunks,
                max_contexts=10,
                max_chars=200,
                drop_zero=False,
            )
            merged_out = []
            for item in existing_recounted:
                src_k = str(item.get('src') or item.get('source') or '').strip()
                orig = existing_by_src.get(src_k, item)
                locked = dict(orig)
                locked['src'] = src_k
                locked['dst'] = orig.get('dst', '')
                cat = orig.get('category') or orig.get('info') or ''
                locked['category'] = cat
                locked['info'] = cat
                locked['frequency'] = item.get('frequency', orig.get('frequency', 0))
                if item.get('contexts'):
                    locked['contexts'] = list(item.get('contexts') or [])[:10]
                locked['approved'] = True
                locked['is_new'] = False
                merged_out.append(locked)
            for new_item in glossary:
                new_src = str(new_item.get('src') or '').strip()
                if not new_src or new_src in existing_by_src:
                    continue
                entry = dict(new_item)
                entry['approved'] = False
                entry['is_new'] = True
                merged_out.append(entry)
            return merged_out

        return glossary

    def build_extract_system_prompt(self, source_lang="韓文", target_lang="繁體中文",
                                    custom_prompt=None, output_language=None):
        """Build static per-job system prompt so repeated batches hit API Context Cache."""
        norm_lang = normalize_output_language(
            output_language if output_language is not None else getattr(self, "output_language", target_lang)
        )
        effective_target_label = target_lang if (target_lang and target_lang not in ("traditional", "zh", "zh-HK", "zh-TW", "simplified", "traditional_hk", "traditional_tw")) else get_output_language_label(norm_lang)
        guidance_section = get_language_prompt_guidance(norm_lang, scope="extract")

        effective_custom = (
            custom_prompt if custom_prompt is not None else getattr(self, "custom_prompt", "")
        )
        effective_custom = str(effective_custom or "").strip()

        if effective_custom:
            style_section = f"【術語提取風格與分類規則（完全依此執行，優先於系統預設）】\n{effective_custom}"
            protocol_section = f"""【強制輸出協議（不可覆蓋）】
請嚴格返回 JSON 陣列格式的術語列表，每個術語包含：
- src: 原文術語
- dst: {effective_target_label}翻譯（**所有分類一律只填寫唯一單一的譯名，嚴禁使用 `/` 列出多個候選譯名或近義詞**；例如不可寫成「海柱/海週/海宙」、「保鑣/警衛」或「老闆/社長」，只能依上下文選定最適切的一個。若遇無需鎖定譯法的通用多義普通詞，請略過不提取）
- info: 分類（**完全依照上方使用者自定義提示詞定義的分類名稱與規則填寫**，切勿擅自改成未指定的固定分類或強迫拆分性別）

格式範例（`info` 值請完全依上方提示詞決定）：
[
  {{"src": "노아", "dst": "諾亞", "info": "<依上方提示詞填寫分類>"}},
  {{"src": "드래곤 길드", "dst": "龍之公會", "info": "<依上方提示詞填寫分類>"}}
]

重要：
- 嚴格遵守上方自定義提示詞對提取範圍與 `info` 分類名稱的定義
- **所有分類（人名、組織、地名、稱號職稱、事件設定等）一律只允許單一統一譯名**，禁止在 `dst` 內使用 `/` 並存多個譯名
- 只返回合法的 JSON 陣列，不要 Markdown 表格或其他說明文字"""
        else:
            style_section = """提取規則：
1. **人名**：所有角色名字（請判斷性別：男性人名/女性人名/性別不明）
2. **地名**：所有地點名稱
3. **專有名詞**：組織、物品、技能、稱號等
4. **核心設定**：世界觀相關的重要詞彙
5. **高頻詞**：反復出現的關鍵詞

不需要提取：
- 普通名詞（書、桌子、房間等）
- 動詞（去、看、說等）
- 形容詞（大、小、美麗等）
- 代詞（我、你、他等）"""
            protocol_section = f"""【強制輸出協議（不可覆蓋）】
請嚴格返回 JSON 陣列格式的術語列表，每個術語包含：
- src: 原文術語
- dst: {effective_target_label}翻譯（**所有分類一律只填寫唯一單一的譯名，嚴禁使用 `/` 列出多個候選譯名或近義詞**；例如不可寫成「海柱/海週」或「保鑣/警衛」，只能依上下文選定最適切的一個。若遇隨語境改變含義的通用普通詞，請略過不提取）
- info: 分類（**對於人名，必須標註性別：男性人名/女性人名/性別不明**；其他為：地名/專有名詞等）

格式範例：
[
  {{"src": "노아", "dst": "諾亞", "info": "男性人名"}},
  {{"src": "소피아", "dst": "索菲亞", "info": "女性人名"}},
  {{"src": "갤러리", "dst": "畫廊", "info": "地名/場所"}},
  {{"src": "드래곤 길드", "dst": "龍之公會", "info": "組織"}}
]

重要：
- 人名必須判斷性別（根據文本中的代詞、描述、互動推斷）
- 如果完全無法判斷性別，標註為「性別不明」
- **所有分類一律只允許單一統一譯名**，禁止在 `dst` 內使用 `/` 並存多個譯名
- 只返回合法的 JSON 陣列，不要 Markdown 表格或其他說明文字"""

        return f"""請從使用者提供的{source_lang}文本中提取需要翻譯的術語，並提供{effective_target_label}翻譯。

{guidance_section}

{style_section}

{protocol_section}"""

    def build_extract_user_prompt(self, text_chunk, known_terms=None):
        """Build dynamic per-batch user prompt containing optional known terms + chunk text."""
        known_section = ""
        if known_terms:
            def _known_sort_key(t):
                if isinstance(t, str):
                    return (2, 0)
                cat = str(t.get('category') or t.get('info') or '')
                pri = 0 if ('人名' in cat or '組織' in cat or '地名' in cat) else 1
                try:
                    freq = int(t.get('frequency') or 0)
                except (TypeError, ValueError):
                    freq = 0
                return (pri, -freq)

            sorted_known = sorted(known_terms, key=_known_sort_key) if isinstance(known_terms, list) else list(known_terms)
            pairs = []
            char_budget = 0
            for t in sorted_known:
                if isinstance(t, str):
                    pair = t.strip()
                else:
                    s = str(t.get('src') or t.get('source') or '').strip()
                    d = str(t.get('dst') or t.get('translation') or '').strip()
                    pair = f"{s}→{d}" if (s and d) else s
                if not pair:
                    continue
                if len(pairs) >= 250 or char_budget + len(pair) > 2800:
                    break
                pairs.append(pair)
                char_budget += len(pair) + 1
            if pairs:
                known_section = (
                    "【已知並鎖定的既定術語（請勿重複提取，也勿改名；遇相關簡稱、單名、愛稱或職稱連稱，須嚴格沿用對應全名的相同中文字眼）】\n"
                    + "、".join(pairs)
                    + "\n請僅提取尚未收錄於上方列表的新出現專有名詞、新角色或上述人物的新簡稱／新稱謂。\n\n"
                )

        return f"{known_section}文本：\n{text_chunk}"

    def build_extract_prompt(self, text_chunk, source_lang="韓文", target_lang="繁體中文",
                             custom_prompt=None, output_language=None, known_terms=None):
        """Backward-compatible single-string extraction prompt helper."""
        sys_part = self.build_extract_system_prompt(
            source_lang=source_lang,
            target_lang=target_lang,
            custom_prompt=custom_prompt,
            output_language=output_language,
        )
        usr_part = self.build_extract_user_prompt(text_chunk, known_terms=known_terms)
        return f"{sys_part}\n\n{usr_part}"

    def _extract_chunk(self, text_chunk, source_lang, target_lang, custom_prompt=None, output_language=None, known_terms=None):
        """
        Use an LLM to extract and translate terms from a single text chunk,
        sending static rules in system prompt for Context Cache and dynamic chunk in user prompt.
        """
        sys_prompt = self.build_extract_system_prompt(
            source_lang=source_lang,
            target_lang=target_lang,
            custom_prompt=custom_prompt,
            output_language=output_language,
        )
        usr_prompt = self.build_extract_user_prompt(text_chunk, known_terms=known_terms)

        max_retries = 3
        last_err = None
        for attempt in range(max_retries + 1):
            try:
                response = self.client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": usr_prompt},
                    ],
                    temperature=0.3,
                    max_tokens=4096
                )

                content = response.choices[0].message.content.strip()

                # Parse JSON
                return self._parse_json_response(content)

            except Exception as e:
                last_err = e
                code = getattr(e, "status_code", None)
                if code is None:
                    resp = getattr(e, "response", None)
                    code = getattr(resp, "status_code", None)
                msg_l = str(e).lower()
                is_all_keys_dead = type(e).__name__ == "AllKeysFailedError"
                is_retryable = (not is_all_keys_dead) and (
                    (isinstance(code, int) and (code == 429 or 500 <= code < 600))
                    or any(tok in msg_l for tok in ("429", "rate limit", "too many requests", "timeout", "timed out", "connection", "502", "503", "504"))
                )
                if is_retryable and attempt < max_retries:
                    wait_s = min(30.0, (2 ** attempt) * 0.8 + random.uniform(0.1, 0.6))
                    time.sleep(wait_s)
                    continue
                print(f"API call failed: {e}")
                print(f"Error type: {type(e).__name__}")
                import traceback
                traceback.print_exc()
                raise Exception(f"術語提取失敗: {str(e)}")
        raise Exception(f"術語提取失敗: {str(last_err)}")

    def _parse_json_response(self, response_text):
        """Parse the JSON returned by the AI (three-layer fallback parsing)."""
        if not response_text:
            return []

        clean_text = re.sub(r'```json\s*|\s*```', '', response_text).strip()

        # Layer 1: direct parse
        try:
            data = json.loads(clean_text)
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            pass

        # Layer 2: extract JSON array
        match = re.search(r'\[.*\]', clean_text, re.DOTALL)
        if match:
            try:
                data = json.loads(match.group(0))
                return data if isinstance(data, list) else []
            except json.JSONDecodeError:
                pass

        # Layer 3: repair truncated array
        if clean_text.startswith('[') and not clean_text.rstrip().endswith(']'):
            try:
                data = json.loads(clean_text + ']')
                return data if isinstance(data, list) else []
            except json.JSONDecodeError:
                pass

        return []

    def _normalize_candidates(self, candidates):
        """
        Normalize candidate terms (deduplicate and converge EVERY category to a single unified translation
        via chunk voting and full-name/compound-stem alignment).
        """
        seen = {}
        term_votes = {}  # src -> Counter of candidate single translations
        order_counter = 0

        for item in candidates:
            src = str(item.get('src', '') or '').strip().strip('.,;:!?。，；：！？「」『』""')
            if not src:
                continue

            raw_dst = str(item.get('dst', '') or '').strip()
            info = str(item.get('info', '') or item.get('category', '') or '').strip()

            if src not in seen:
                order_counter += 1
                seen[src] = {
                    'src': src,
                    'dst': '',
                    'info': info,
                    '_order': order_counter,
                    '_is_person': _is_person_category(info),
                }
            else:
                if not seen[src]['info'] and info:
                    seen[src]['info'] = info
                if _is_person_category(info):
                    seen[src]['_is_person'] = True

            if not raw_dst:
                continue

            votes = term_votes.setdefault(src, Counter())
            parts = _split_slash_candidates(raw_dst)
            if len(parts) == 1:
                votes[parts[0]] += 2  # Single decisive translation weighs higher than slash lists
            else:
                for p in parts:
                    votes[p] += 1
            if not seen[src]['dst'] and parts:
                seen[src]['dst'] = parts[0]

        # Pick single highest-voted translation for EVERY term across all categories
        for src, entry in seen.items():
            votes = term_votes.get(src)
            if votes:
                best_dst = max(votes.items(), key=lambda kv: (kv[1], 1 if kv[0] == entry['dst'] else 0))[0]
                entry['dst'] = best_dst
            else:
                parts = _split_slash_candidates(entry['dst'])
                entry['dst'] = parts[0] if parts else ''

        # Cross-align Hangul full-name <-> given-name candidates (e.g. 한해주 + 해주)
        person_srcs = [s for s, e in seen.items() if e['_is_person'] and re.fullmatch(r'[가-힣]{2,4}', s)]
        for full_src in person_srcs:
            if len(full_src) < 3:
                continue
            given_src = full_src[1:]
            if given_src not in seen or not seen[given_src]['_is_person']:
                continue
            full_votes = term_votes.get(full_src) or Counter({seen[full_src]['dst']: 1})
            given_votes = term_votes.get(given_src) or Counter({seen[given_src]['dst']: 1})
            best_pair = None
            best_score = -1
            for f_cand, fv in full_votes.items():
                if not f_cand:
                    continue
                for g_cand, gv in given_votes.items():
                    if not g_cand:
                        continue
                    aligned = 1 if (g_cand in f_cand or (len(g_cand) >= 2 and f_cand.endswith(g_cand))) else 0
                    score = aligned * 100 + fv * 3 + gv * 2
                    if score > best_score:
                        best_score = score
                        best_pair = (f_cand, g_cand)
            if best_pair and best_score >= 100:
                seen[full_src]['dst'] = best_pair[0]
                seen[given_src]['dst'] = best_pair[1]

        # Also align non-person short <-> compound stems when multi-option votes exist (e.g. 한명 + 한명그룹)
        all_srcs = list(seen.keys())
        for short_src in all_srcs:
            if len(short_src) < 2 or seen[short_src]['_is_person']:
                continue
            short_votes = term_votes.get(short_src)
            if not short_votes or len(short_votes) <= 1:
                continue
            siblings = [
                seen[long_src]['dst']
                for long_src in all_srcs
                if long_src != short_src and len(long_src) > len(short_src) and short_src in long_src and seen[long_src]['dst']
            ]
            if siblings:
                best_cand = max(
                    short_votes.items(),
                    key=lambda kv: ((100 if any(kv[0] in sb for sb in siblings) else 0) + kv[1], 1 if kv[0] == seen[short_src]['dst'] else 0),
                )[0]
                seen[short_src]['dst'] = best_cand

        out = []
        for entry in sorted(seen.values(), key=lambda x: x['_order']):
            out.append({
                'src': entry['src'],
                'dst': entry['dst'],
                'info': entry['info'],
            })
        return out

    def _count_frequencies(self, normalized, text_chunks):
        """
        Count book-wide occurrences for each term and sample up to 10 diverse contexts.
        """
        try:
            from glossary_review_engine import recount_glossary_entries
        except ImportError:
            from glossary.glossary_review_engine import recount_glossary_entries

        enriched = recount_glossary_entries(
            normalized,
            text_chunks,
            max_contexts=10,
            max_chars=200,
            drop_zero=True,
        )
        glossary = []
        for item in enriched:
            cat = item.get('category') or item.get('info', '')
            glossary.append({
                'src': item['src'],
                'dst': item.get('dst', ''),
                'info': cat,
                'category': cat,
                'frequency': item.get('frequency', 1),
                'contexts': item.get('contexts', []),
            })
        glossary.sort(key=lambda x: x['frequency'], reverse=True)
        return glossary


def extract_glossary_with_llm(file_paths, api_key, base_url, model, callback=None, should_stop=None,
                              skip_indices=None, initial_candidates=None, checkpoint_out=None,
                              custom_prompt="", concurrency=1, batch_size=3000, output_language="zh-HK",
                              existing_glossary=None, incremental=False):
    """
    Extract a glossary from files using an LLM.

    Args:
        file_paths: List of file paths
        api_key: API key
        base_url: API endpoint
        model: Model name
        callback: Progress callback
        should_stop: Optional callable returning True to stop cleanly
        skip_indices: Optional set/iterable of completed chunk indices to skip on resume
        initial_candidates: Optional list of partial candidate dicts preserved from an earlier run
        checkpoint_out: Optional dict updated incrementally with checkpoint metadata
        custom_prompt: Optional custom prompt text
        concurrency: Worker concurrency (>= 1)
        batch_size: Max characters per extraction batch
        output_language: Target language ('zh-HK', 'zh-TW', 'simplified', or legacy 'traditional')

    Returns:
        List[dict]: List of glossary terms
    """
    print(f"=== Extract Glossary With LLM ===")
    print(f"File paths: {file_paths}")
    print(f"API key exists: {bool(api_key)}")

    if should_stop and should_stop():
        return []

    extractor = GlossaryExtractor(
        api_key,
        base_url,
        model,
        custom_prompt=custom_prompt,
        output_language=output_language,
    )

    # Collect all text
    all_text_chunks = []

    for filepath in file_paths:
        if should_stop and should_stop():
            return []
        print(f"\nProcessing file: {filepath}")

        if filepath.endswith('.epub'):
            try:
                from enhanced_epub_parser import EnhancedEPUBParser
                print(f"Using EnhancedEPUBParser for EPUB")
                parser = EnhancedEPUBParser()
                nodes = parser.extract_text_from_epub(filepath)
                print(f"Extracted {len(nodes)} nodes from EPUB")

                try:
                    from prefilter import is_translation_skippable
                except ImportError:
                    from quality.prefilter import is_translation_skippable
                chunks = [
                    node['text'] for node in nodes
                    if node['text'].strip() and not is_translation_skippable(node['text'])
                ]
                print(f"Got {len(chunks)} text chunks from nodes")

                total_chars = sum(len(c) for c in chunks)
                print(f"Total characters: {total_chars}")

                all_text_chunks.extend(chunks)
            except Exception as e:
                print(f"ERROR processing EPUB: {e}")
                import traceback
                traceback.print_exc()

        elif filepath.endswith('.txt'):
            try:
                from txt_translator import TxtTranslator
                print(f"Using TxtTranslator for TXT")
                translator = TxtTranslator()
                paragraphs = translator.extract_paragraphs(filepath)
                print(f"Extracted {len(paragraphs)} paragraphs from TXT")

                try:
                    from prefilter import is_translation_skippable
                except ImportError:
                    from quality.prefilter import is_translation_skippable
                chunks = [
                    p['text'] for p in paragraphs
                    if p['text'].strip() and not is_translation_skippable(p['text'])
                ]
                print(f"Got {len(chunks)} text chunks")

                all_text_chunks.extend(chunks)
            except Exception as e:
                print(f"ERROR processing TXT: {e}")
                import traceback
                traceback.print_exc()

    print(f"\n=== Total text chunks collected: {len(all_text_chunks)} ===")

    if not all_text_chunks:
        print("WARNING: No text chunks found!")
        return []

    # Extract in chunks (configurable char limit per batch, default 3000)
    try:
        chunk_limit = max(100, int(batch_size or 3000))
    except (TypeError, ValueError):
        chunk_limit = 3000
    batched_chunks = []
    current_batch = ""

    for chunk in all_text_chunks:
        if len(current_batch) + len(chunk) > chunk_limit:
            if current_batch:
                batched_chunks.append(current_batch)
            current_batch = chunk
        else:
            current_batch += "\n" + chunk

    if current_batch:
        batched_chunks.append(current_batch)

    print(f"Created {len(batched_chunks)} batches for extraction")

    # Extract terms
    glossary = extractor.extract_from_text_chunks(
        batched_chunks,
        chunk_char_limit=chunk_limit,
        callback=callback,
        should_stop=should_stop,
        skip_indices=skip_indices,
        initial_candidates=initial_candidates,
        checkpoint_out=checkpoint_out,
        custom_prompt=custom_prompt,
        concurrency=concurrency,
        output_language=output_language,
        existing_glossary=existing_glossary,
        incremental=incremental,
    )

    print(f"Extracted {len(glossary)} terms")
    return glossary


if __name__ == '__main__':
    # Test
    import sys
    import os

    if len(sys.argv) > 1:
        file_path = sys.argv[1]
        api_key = os.getenv('DEEPSEEK_API_KEY', '')

        if not api_key:
            print("請設置 DEEPSEEK_API_KEY 環境變量")
            sys.exit(1)

        def progress_callback(prog):
            print(f"{prog['message']} - {prog['percent']}%")

        print(f"開始提取術語: {file_path}")
        glossary = extract_glossary_with_llm(
            [file_path],
            api_key,
            "https://api.deepseek.com",
            "deepseek-chat",
            callback=progress_callback
        )
        print(f"\n提取到 {len(glossary)} 個術語")
        for i, term in enumerate(glossary[:10], 1):
            print(f"{i}. {term['src']} - {term['frequency']}次 - {term['info']}")
