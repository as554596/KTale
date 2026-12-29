# -*- coding: utf-8 -*-
"""
Smart translator - combines missed-translation detection with automatic retries.
Optimizes token usage and translation quality.
v2.0: added adaptive chunking and a dynamic glossary.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import random
import re
import threading
import time
from pathlib import Path
from typing import Any, List, Dict, Tuple, Callable
from quality_checker import QualityChecker
from adaptive_chunker import AdaptiveChunker
try:
    from prefilter import is_translation_skippable
except ImportError:
    from quality.prefilter import is_translation_skippable
from epub_quality_report import (  # noqa: F401 - re-exported for backward compatibility
    _strip_for_measure,
    _normalize_glossary_entries,
    evaluate_translation_quality,
    build_quality_report_v2,
    _collect_xhtml_text_nodes,
    _iter_epub_chapter_hrefs,
    _extract_epub_nodes,
    generate_epub_quality_report,
    apply_epub_quality_edits,
)

try:
    from traditional_converter import (
        apply_default_traditional_rules,
        get_language_prompt_guidance,
        normalize_output_language,
    )
except ImportError:
    from language.traditional_converter import (
        apply_default_traditional_rules,
        get_language_prompt_guidance,
        normalize_output_language,
    )


STAGE3_SYSTEM_PROMPT = (
    "You are a professional literary translator specializing in fiction. "
    "Translate accurately into natural target prose while strictly preserving formatting, paragraph order, and provided glossary terms. "
    'Output strictly valid JSONLINE in the exact format {"<id>":"<translation>"} (one JSON object per line, matching every input id 1-to-1).'
)


def get_stage3_system_prompt(target_lang: str = "zh-HK") -> str:
    """Return a static per-job Stage 3 system prompt with zh-HK / zh-TW / simplified guidance."""
    norm = normalize_output_language(target_lang)
    guidance = get_language_prompt_guidance(norm, scope="translate")
    return f"{STAGE3_SYSTEM_PROMPT}\n\n{guidance}"


def _extract_http_status(exc: Exception) -> int:
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    resp = getattr(exc, "response", None)
    if resp is not None:
        resp_code = getattr(resp, "status_code", None)
        if isinstance(resp_code, int):
            return resp_code
    return 0


def _parse_retry_after(exc: Exception) -> float:
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) if resp is not None else None
    if not headers:
        return 0.0
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return 0.0
    try:
        return max(0.0, min(float(str(raw).strip()), 30.0))
    except (TypeError, ValueError):
        return 0.0


def _is_retryable_exc(exc: Exception, status_code: int) -> bool:
    if type(exc).__name__ == "AllKeysFailedError":
        return False
    if status_code == 429 or (500 <= status_code < 600):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in (
        "timeout", "timed out", "connection", "rate limit", "too many requests",
        "temporarily unavailable", "502", "503", "504", "429"
    ))


class _BatchChunkFlusher:
    """Decouples worker threads from SQLite by batching completed chunk writes onto one writer thread."""

    def __init__(
        self,
        db_mod,
        project_id: str,
        user_uid: str = None,
        db_path: str = None,
        flush_batch_size: int = 25,
        flush_interval: float = 1.5,
    ):
        self.db_mod = db_mod
        self.project_id = project_id
        self.user_uid = user_uid
        self.db_path = db_path
        self.flush_batch_size = max(1, int(flush_batch_size))
        self.flush_interval = max(0.1, float(flush_interval))
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = False
        self._chunks: List[Dict[str, Any]] = []
        self._issues: List[Dict[str, Any]] = []
        self._thread = threading.Thread(target=self._writer_loop, daemon=True)
        self._thread.start()

    def enqueue(self, chunk_rows: List[Dict[str, Any]], issue_rows: List[Dict[str, Any]] = None) -> None:
        if not chunk_rows and not issue_rows:
            return
        with self._lock:
            if chunk_rows:
                self._chunks.extend(chunk_rows)
            if issue_rows:
                self._issues.extend(issue_rows)
            should_wake = len(self._chunks) >= self.flush_batch_size
        if should_wake:
            self._wake.set()

    def flush_once(self) -> None:
        with self._lock:
            if not self._chunks and not self._issues:
                return
            chunks_to_write = self._chunks
            issues_to_write = self._issues
            self._chunks = []
            self._issues = []
        self.db_mod.flush_translation_batch(
            self.project_id,
            chunks_to_write,
            quality_issues=issues_to_write,
            user_uid=self.user_uid,
            db_path=self.db_path,
        )

    def _writer_loop(self) -> None:
        while not self._stop:
            self._wake.wait(timeout=self.flush_interval)
            self._wake.clear()
            try:
                self.flush_once()
            except Exception as e:
                print(f"  ⚠️ 批次寫入 SQLite 警告: {e}")

    def close(self) -> None:
        self._stop = True
        self._wake.set()
        self._thread.join(timeout=10.0)
        self.flush_once()


class SmartTranslator:
    """
    Smart translator - applies quality-focused translation best practices

    Features:
    1. Automatic missed-translation detection
    2. Smart retries (partial retries + micro-batch retries)
    3. Token optimization (JSONLINE format + context control)
    4. Adaptive chunking (new in v2.0)
    5. Dynamic glossary (new in v2.0)
    6. Incremental saving (mobile-friendly)
    """

    def __init__(self, client, model, glossary_dict,
                 chunk_size=15,
                 context_lines=3,
                 source_lang="ko", target_lang="zh",
                 custom_prompt="",
                 use_adaptive_chunking=True,
                 use_dynamic_glossary=True,
                 max_workers=10,
                 max_batch_chars=None,
                 glossary_notes=None,
                 sibling_notes=None,
                 glossary_entries=None,
                 output_language=None,
                 post_replace_config=None,
                 async_creds=None):
        """
        Initialize the translator

        Args:
            client: the OpenAI client
            model: the model name
            glossary_dict: the glossary {source: translation}
            chunk_size: base batch size (a reference value in adaptive mode)
            context_lines: number of context lines (default 3)
            source_lang: source language code
            target_lang: target language code
            custom_prompt: custom prompt text
            use_adaptive_chunking: whether to use adaptive chunking
            use_dynamic_glossary: whether to use dynamic glossary filtering
            max_workers: desired concurrency (clamped safely to >= 1)
            max_batch_chars: soft character ceiling per batch (default 1800)
            glossary_notes: optional {source: concise_note} mapping
            sibling_notes: optional {source: sibling_note} mapping
            glossary_entries: optional full glossary entry dicts containing src, dst, sibling_note
        """
        self.client = client
        self.model = model
        self.glossary_dict = dict(glossary_dict or {})
        self.glossary_notes = dict(glossary_notes or {})
        self.sibling_notes = {
            str(k): self._clean_sibling_note(v)
            for k, v in (sibling_notes or {}).items()
            if self._clean_sibling_note(v)
        }
        for entry in (glossary_entries or []):
            if not isinstance(entry, dict):
                continue
            src = (entry.get("src") or entry.get("source") or entry.get("source_term") or "").strip()
            dst = (entry.get("dst") or entry.get("translation") or entry.get("target_term") or "").strip()
            if src and dst and src not in self.glossary_dict:
                self.glossary_dict[src] = dst
            sib = self._clean_sibling_note(entry.get("sibling_note"))
            if src and sib:
                self.sibling_notes[src] = sib
        self.source_lang = source_lang
        self.target_lang = target_lang
        self._explicit_output_language = (
            output_language is not None
            or str(target_lang or "zh").strip().lower() not in ("", "zh")
        )
        self.output_language = normalize_output_language(output_language or target_lang)
        self.chunk_size = chunk_size
        self.context_lines = context_lines
        self.custom_prompt = custom_prompt
        self.use_adaptive_chunking = use_adaptive_chunking
        self.use_dynamic_glossary = use_dynamic_glossary
        try:
            self.max_workers = max(1, min(int(max_workers or 10), 900))
        except (TypeError, ValueError):
            self.max_workers = 10
        if max_batch_chars is None:
            self.max_batch_chars = min(4800, max(1800, int(chunk_size or 15) * 160))
        else:
            self.max_batch_chars = max(200, int(max_batch_chars))
        self.post_replace_config = post_replace_config
        self._async_creds = async_creds
        self._stats_lock = threading.Lock()
        self._compiled_glossary = []
        for src, dst in self.glossary_dict.items():
            if not src or not dst:
                continue
            has_latin = any(('A' <= ch <= 'Z') or ('a' <= ch <= 'z') for ch in src)
            note = " ".join(str(self.glossary_notes.get(src, "") or "").split())[:60]
            self._compiled_glossary.append((src.lower() if has_latin else src, has_latin, src, dst, note))

        # Quality checker
        qc_target = (
            "zh"
            if str(target_lang or "zh").lower().startswith("zh")
            or str(target_lang or "").lower() in ("traditional", "traditional_hk", "traditional_tw", "simplified")
            else target_lang
        )
        self.quality_checker = QualityChecker(source_lang, qc_target)

        # Adaptive chunker
        if use_adaptive_chunking:
            self.chunker = AdaptiveChunker(
                base_chunk_size=chunk_size,
                min_chunk_size=max(10, chunk_size - 10),
                max_chunk_size=min(50, chunk_size + 15),
                max_context_lines=context_lines,
                max_glossary_terms=30
            )
            print(f"✅ 使用自適應分塊（基礎大小: {chunk_size}）")
        else:
            self.chunker = None
            print(f"⚠️ 使用固定分塊（大小: {chunk_size}）")

        # Stats
        self.stats = {
            "total_paragraphs": 0,
            "translated": 0,
            "retried": 0,
            "failed": 0,
            "error_logs": [],
            "total_tokens": 0,
            "glossary_filtered_count": 0,  # New: number of glossary filter passes
            "resumed_from_cache": 0
        }
        self.stopped = False

    def translate_paragraphs(self, paragraphs: List[Dict],
                            callback: Callable = None,
                            project_id: str = None,
                            user_uid: str = None,
                            chapter_idx: int = 0,
                            db_path: str = None,
                            should_stop: Callable = None,
                            initial_results: List[Dict] = None,
                            checkpoint_out: Dict = None,
                            ignore_cache: bool = False) -> List[Dict]:
        """
        Translate a list of paragraphs (with quality checks, automatic retries, and checkpointing)

        Args:
            paragraphs: [{text, index}, ...]
            callback: progress callback
            project_id: optional SQLite project ID for checkpoint & resume
            user_uid: optional owner Firebase UID for strict ownership checks
            chapter_idx: chapter index for chunk checkpoint keys
            db_path: optional SQLite DB path override
            should_stop: optional callable returning True to stop cleanly
            initial_results: optional completed items for in-memory guest/batch resume
            checkpoint_out: optional dict updated incrementally with completed paragraphs

        Returns:
            List[Dict]: the translated paragraphs [{text, index, original, confidence}, ...]
        """
        self.stats["total_paragraphs"] = len(paragraphs)
        self.stopped = False
        results = []
        memory_cached = {
            item['index']: item
            for item in (initial_results or [])
            if isinstance(item, dict) and item.get('text') and item.get('confidence', 0) > 0
        }
        if checkpoint_out is not None:
            saved_map = checkpoint_out.setdefault('completed_paragraphs', {})
            for k, v in memory_cached.items():
                saved_map.setdefault(k, v)
            checkpoint_out['total_paragraphs'] = len(paragraphs)

        db_mod = None
        completed_by_pos = {}
        completed_by_hash = {}
        if project_id:
            try:
                import db as db_mod  # noqa: N812
            except ImportError:
                from backend import db as db_mod  # noqa: N812
            if not ignore_cache:
                cached_map = db_mod.get_completed_chunks_map(project_id, user_uid=user_uid, db_path=db_path)
                completed_by_pos = cached_map.get('by_pos', {})
                completed_by_hash = cached_map.get('by_hash', {})

        # Use adaptive chunking or fixed chunking
        if self.use_adaptive_chunking and self.chunker:
            chunks = self.chunker.create_chunks(paragraphs)
            print(f"📦 自適應分塊: {len(chunks)} 個批次")
        else:
            # Fixed chunking (original logic)
            chunks = []
            for i in range(0, len(paragraphs), self.chunk_size):
                chunk_paras = paragraphs[i:i + self.chunk_size]
                context_start = max(0, i - self.context_lines)
                context_paras = paragraphs[context_start:i] if i > 0 else []

                chunks.append({
                    'paragraphs': chunk_paras,
                    'context': context_paras,
                    'start': i,
                    'end': min(i + self.chunk_size, len(paragraphs))
                })

        chunks = self._apply_char_ceiling(chunks, paragraphs, max_chars=self.max_batch_chars)

        flusher = (
            _BatchChunkFlusher(db_mod, project_id, user_uid=user_uid, db_path=db_path)
            if (db_mod and project_id)
            else None
        )
        chunk_cached_maps: Dict[int, Dict[int, Dict]] = {}
        pending_jobs: List[Tuple[int, Dict, List[Dict], List[Dict]]] = []

        try:
            # 1. Resolve in-memory and DB cache hits upfront without per-chunk SQLite commits
            cache_backfill_rows = []
            for chunk_idx, chunk_info in enumerate(chunks):
                chunk = chunk_info['paragraphs']
                context = chunk_info['context']
                cached_results = {}
                pending_chunk = []

                for p in chunk:
                    if is_translation_skippable(p.get('text', '')):
                        cached_results[p['index']] = {
                            "index": p['index'],
                            "text": p['text'],
                            "original": p['text'],
                            "confidence": 1.0,
                            "prefiltered": True,
                        }
                        with self._stats_lock:
                            self.stats["prefiltered_count"] = self.stats.get("prefiltered_count", 0) + 1
                        continue

                    mem_item = memory_cached.get(p['index'])
                    if mem_item:
                        cached_results[p['index']] = {
                            "index": p['index'],
                            "text": mem_item['text'],
                            "original": p['text'],
                            "confidence": mem_item.get('confidence', 1.0),
                        }
                        continue

                    if db_mod and project_id:
                        shash = db_mod.compute_source_hash(p['text'])
                        cached = completed_by_pos.get((chapter_idx, p['index']))
                        if not (cached and cached.get('source_hash') == shash and cached.get('translated_text')):
                            cached = completed_by_hash.get(shash)
                        if cached and cached.get('translated_text'):
                            cached_results[p['index']] = {
                                "index": p['index'],
                                "text": cached['translated_text'],
                                "original": p['text'],
                                "confidence": 1.0,
                            }
                            if (chapter_idx, p['index']) not in completed_by_pos:
                                cache_backfill_rows.append({
                                    'chapter_idx': chapter_idx,
                                    'chunk_idx': p['index'],
                                    'source_text': p['text'],
                                    'translated_text': cached['translated_text'],
                                    'status': 'completed',
                                    'source_hash': shash,
                                })
                        else:
                            pending_chunk.append(p)
                    else:
                        pending_chunk.append(p)

                if cached_results:
                    with self._stats_lock:
                        self.stats["resumed_from_cache"] += len(cached_results)
                chunk_cached_maps[chunk_idx] = cached_results
                if pending_chunk:
                    pending_jobs.append((chunk_idx, chunk_info, pending_chunk, context))

            if flusher and cache_backfill_rows:
                flusher.enqueue(cache_backfill_rows)

            chunk_newly_maps: Dict[int, Dict[int, Dict]] = {}
            progress_lock = threading.Lock()
            completed_para_count = sum(len(m) for m in chunk_cached_maps.values())
            total_paras = len(paragraphs)
            last_cb_state = {"ts": 0.0}

            def _record_chunk_result(chunk_idx: int, chunk_info: Dict, pending_chunk: List[Dict], newly_translated: List[Dict]):
                nonlocal completed_para_count
                newly_map = {item['index']: item for item in newly_translated}
                chunk_newly_maps[chunk_idx] = newly_map

                if flusher and newly_translated:
                    src_by_idx = {p['index']: p['text'] for p in pending_chunk}
                    db_rows = []
                    db_issues = []
                    for item in newly_translated:
                        idx = item['index']
                        src_text = src_by_idx.get(idx, item.get('original', ''))
                        conf = item.get('confidence', 1.0)
                        status = 'failed' if conf == 0.0 else 'completed'
                        db_rows.append({
                            'chapter_idx': chapter_idx,
                            'chunk_idx': idx,
                            'source_text': src_text,
                            'translated_text': item.get('text', ''),
                            'status': status,
                        })
                        if conf < 0.7:
                            db_issues.append({
                                'chapter_idx': chapter_idx,
                                'chunk_idx': idx,
                                'issue_type': 'translation_failed' if conf == 0.0 else 'low_confidence',
                                'severity': 'high' if conf == 0.0 else 'medium',
                                'details': f'Paragraph #{idx + 1} confidence={conf:.2f}',
                            })
                    flusher.enqueue(db_rows, db_issues)

                emit_cb = False
                with progress_lock:
                    if checkpoint_out is not None:
                        saved_map = checkpoint_out.setdefault('completed_paragraphs', {})
                        for item in newly_translated:
                            if item.get('text') and item.get('confidence', 0) > 0:
                                saved_map[item['index']] = item
                        checkpoint_out['total_paragraphs'] = total_paras
                    completed_para_count += len(newly_translated)
                    done_now = min(total_paras, completed_para_count)
                    now_ts = time.monotonic()
                    if callback and ((now_ts - last_cb_state["ts"]) >= 0.25 or done_now >= total_paras):
                        last_cb_state["ts"] = now_ts
                        emit_cb = True

                if emit_cb and callback:
                    with self._stats_lock:
                        self.stats["translated"] = done_now
                        stats_snapshot = {
                            **self.stats,
                            "error_logs": list((self.stats.get("error_logs") or [])[-50:]),
                        }
                    callback({
                        "current": done_now,
                        "processed": done_now,
                        "total": total_paras,
                        "percent": int((done_now / total_paras) * 100) if total_paras else 100,
                        "message": f"翻譯中 {done_now}/{total_paras}",
                        "stats": stats_snapshot,
                    })
                else:
                    with self._stats_lock:
                        self.stats["translated"] = done_now

            def _run_job(job):
                c_idx, c_info, p_chunk, ctx = job
                if should_stop and should_stop():
                    self.stopped = True
                    return c_idx, c_info, p_chunk, []
                newly = self._translate_chunk_with_retry(
                    p_chunk, ctx, should_stop=should_stop
                )
                return c_idx, c_info, p_chunk, newly

            # 2. Execute pending chunks: run preflight first (warms HTTP pool & honors early stop), then fan out at full concurrency
            if self.max_workers > 1 and len(pending_jobs) > 1:
                first_job = pending_jobs[0]
                if should_stop and should_stop():
                    self.stopped = True
                else:
                    c_idx, c_info, p_chunk, newly = _run_job(first_job)
                    if newly:
                        _record_chunk_result(c_idx, c_info, p_chunk, newly)
                    if not (self.stopped or (should_stop and should_stop())):
                        remaining_jobs = pending_jobs[1:]
                        async_creds = getattr(self, "_async_creds", None)
                        ran_async = False
                        retry_jobs = []

                        # High-concurrency non-blocking asyncio.Queue path (true 300-900 concurrent TXT calls!)
                        if async_creds and remaining_jobs:
                            try:
                                from app_state import _build_async_openai_client
                                api_key_a, base_url_a = async_creds
                                sys_prompt = (
                                    get_stage3_system_prompt(getattr(self, "output_language", self.target_lang))
                                    if getattr(self, "_explicit_output_language", False)
                                    else STAGE3_SYSTEM_PROMPT
                                )
                                extra_headers = None
                                if "openrouter.ai" in str(base_url_a or "").lower():
                                    extra_headers = {
                                        "HTTP-Referer": os.environ.get("OPENROUTER_REFERER", "http://localhost:5000"),
                                        "X-Title": "KTale",
                                    }

                                async def _run_async_jobs():
                                    async_client, http_client = _build_async_openai_client(
                                        api_key_a, base_url_a, max_concurrency=self.max_workers
                                    )
                                    work_q = asyncio.Queue()
                                    for jb in remaining_jobs:
                                        work_q.put_nowait(jb)

                                    async def _worker():
                                        while True:
                                            if should_stop and should_stop():
                                                self.stopped = True
                                                return
                                            try:
                                                job = work_q.get_nowait()
                                            except asyncio.QueueEmpty:
                                                return
                                            c_idx, c_info, p_chunk, ctx = job
                                            prompt = self._build_prompt(p_chunk, ctx)
                                            req_max_tokens = min(
                                                8192,
                                                max(1536, sum(len(str(p.get("text") or "")) for p in p_chunk) * 4),
                                            )
                                            req_kwargs = {
                                                "model": self.model,
                                                "messages": [
                                                    {"role": "system", "content": sys_prompt},
                                                    {"role": "user", "content": prompt},
                                                ],
                                                "temperature": 0.3,
                                                "max_tokens": req_max_tokens,
                                            }
                                            if extra_headers:
                                                req_kwargs["extra_headers"] = extra_headers
                                            parsed = None
                                            for attempt in range(3):
                                                if should_stop and should_stop():
                                                    self.stopped = True
                                                    return
                                                try:
                                                    resp = await async_client.chat.completions.create(**req_kwargs)
                                                    usage = getattr(resp, "usage", None)
                                                    if usage and getattr(usage, "total_tokens", None) is not None:
                                                        with self._stats_lock:
                                                            self.stats["total_tokens"] += usage.total_tokens
                                                    output = resp.choices[0].message.content
                                                    parsed = self._parse_jsonline_output(output, p_chunk)
                                                    break
                                                except Exception as e:
                                                    sc = _extract_http_status(e)
                                                    if _is_retryable_exc(e, sc) and attempt < 2:
                                                        ra = _parse_retry_after(e)
                                                        wait_s = ra if ra > 0 else min(15.0, (2 ** attempt) * 0.4 + random.uniform(0.05, 0.35))
                                                        await asyncio.sleep(wait_s)
                                                        continue
                                                    parsed = None
                                                    break

                                            if parsed and len(parsed) == len(p_chunk):
                                                ordered_ids = [item.get("index") for item in parsed]
                                                if len(set(ordered_ids)) == len(p_chunk):
                                                    issues = self._check_quality(p_chunk, parsed)
                                                    if not issues:
                                                        _record_chunk_result(c_idx, c_info, p_chunk, parsed)
                                                        continue
                                            # Route only incomplete/problematic batches to sync halving/quality retry
                                            with progress_lock:
                                                retry_jobs.append(job)

                                    worker_cnt = min(self.max_workers, len(remaining_jobs))
                                    try:
                                        await asyncio.gather(*(_worker() for _ in range(worker_cnt)))
                                    finally:
                                        try:
                                            await async_client.close()
                                        except Exception:
                                            pass
                                        try:
                                            await http_client.aclose()
                                        except Exception:
                                            pass

                                asyncio.run(_run_async_jobs())
                                ran_async = True
                            except Exception as async_exc:
                                print(f"[SmartTranslator] async pool fallback to sync threads: {async_exc}")

                        if ran_async:
                            if retry_jobs and not (self.stopped or (should_stop and should_stop())):
                                retry_pool_size = min(self.max_workers, 32, len(retry_jobs))
                                with ThreadPoolExecutor(max_workers=retry_pool_size) as executor:
                                    futures = [executor.submit(_run_job, job) for job in retry_jobs]
                                    for fut in as_completed(futures):
                                        c_idx, c_info, p_chunk, newly = fut.result()
                                        if newly:
                                            _record_chunk_result(c_idx, c_info, p_chunk, newly)
                        else:
                            # Fallback sync OS thread pool (capped at 64 to prevent GIL contention)
                            pool_size = min(self.max_workers, 64, len(remaining_jobs))
                            with ThreadPoolExecutor(max_workers=pool_size) as executor:
                                futures = [executor.submit(_run_job, job) for job in remaining_jobs]
                                for fut in as_completed(futures):
                                    c_idx, c_info, p_chunk, newly = fut.result()
                                    if newly:
                                        _record_chunk_result(c_idx, c_info, p_chunk, newly)
                    elif should_stop and should_stop():
                        self.stopped = True
            else:
                for job in pending_jobs:
                    if should_stop and should_stop():
                        self.stopped = True
                        break
                    c_idx, c_info, p_chunk, newly = _run_job(job)
                    if self.stopped and not newly:
                        break
                    if newly:
                        _record_chunk_result(c_idx, c_info, p_chunk, newly)

            # 3. Reassemble results in exact paragraph order
            for chunk_idx, chunk_info in enumerate(chunks):
                chunk = chunk_info['paragraphs']
                cached_results = chunk_cached_maps.get(chunk_idx, {})
                newly_map = chunk_newly_maps.get(chunk_idx, {})
                if not cached_results and not newly_map and self.stopped:
                    break
                translated_chunk = [
                    cached_results.get(p['index']) or newly_map.get(p['index']) or {
                        "index": p['index'],
                        "text": p['text'],
                        "original": p['text'],
                        "confidence": 0.0,
                    }
                    for p in chunk
                ]
                results.extend(translated_chunk)
                if checkpoint_out is not None:
                    saved_map = checkpoint_out.setdefault('completed_paragraphs', {})
                    for item in translated_chunk:
                        if item.get('text') and item.get('confidence', 0) > 0:
                            saved_map[item['index']] = item
                    checkpoint_out['total_paragraphs'] = total_paras

            if not pending_jobs and callback:
                done_now = len(results)
                with self._stats_lock:
                    self.stats["translated"] = done_now
                    stats_snapshot = {
                        **self.stats,
                        "error_logs": list(self.stats.get("error_logs") or []),
                    }
                callback({
                    "current": done_now,
                    "processed": done_now,
                    "total": total_paras,
                    "percent": int((done_now / total_paras) * 100) if total_paras else 100,
                    "message": f"翻譯中 {done_now}/{total_paras}",
                    "stats": stats_snapshot,
                })
        finally:
            if flusher:
                flusher.close()

        return results

    def _translate_chunk_with_retry(self, chunk: List[Dict],
                                    context: List[Dict],
                                    max_retries=2,
                                    should_stop: Callable = None) -> List[Dict]:
        """
        Translate a chunk (with retries)

        Args:
            chunk: the paragraphs in the current chunk
            context: the preceding context
            max_retries: maximum number of retries
            should_stop: optional callable returning True to halt remaining calls

        Returns:
            the list of translated paragraphs
        """
        if should_stop and should_stop():
            self.stopped = True
            return []

        # First translation pass
        translated = self._translate_chunk(chunk, context, should_stop=should_stop)
        translated = self._fill_missing_indices(chunk, translated, context, should_stop=should_stop)

        # Quality check
        issues = self._check_quality(chunk, translated)

        # Retry if there are issues
        retry_count = 0
        while issues and retry_count < max_retries:
            if should_stop and should_stop():
                self.stopped = True
                break
            with self._stats_lock:
                self.stats["retried"] += len(issues)

            # Strategy 1: if over 50% have issues, retranslate the whole chunk
            if len(issues) >= len(chunk) * 0.5:
                print(f"  ⚠️ {len(issues)}/{len(chunk)} 段有問題，整體重譯")
                translated = self._translate_chunk(chunk, context,
                                                  retry_hint="SOURCE_RESIDUE",
                                                  should_stop=should_stop)
                translated = self._fill_missing_indices(chunk, translated, context, should_stop=should_stop)

            # Strategy 2: otherwise only retranslate the problem paragraphs (micro-batch)
            else:
                print(f"  🔄 重譯 {len(issues)} 個問題段")
                translated = self._retry_failed_items(
                    chunk, translated, issues, context, should_stop=should_stop
                )

            # Check again
            issues = self._check_quality(chunk, translated)
            retry_count += 1

        # If issues remain, flag them but stop retrying
        if issues:
            issue_set = set(issues)
            by_idx = {item.get("index"): item for item in translated if isinstance(item, dict)}
            with self._stats_lock:
                self.stats["failed"] += len(issues)
                logs = self.stats.setdefault("error_logs", [])
                for idx in sorted(issue_set):
                    if len(logs) >= 200:
                        break
                    it = by_idx.get(idx) or {}
                    logs.append({
                        "index": idx,
                        "label": f"段落 #{idx + 1}",
                        "reason": str(it.get("error") or "品質檢查未通過／殘留原文"),
                    })
            print(f"  ❌ {len(issues)} 段質量仍不理想")

        return translated

    def _retry_slice_halving(
        self,
        items: List[Dict],
        context: List[Dict],
        should_stop: Callable = None,
        depth: int = 0,
        max_depth: int = 2,
    ) -> Dict[int, Dict]:
        """Recursively split failed/misaligned subsets in half down to single-paragraph fallback."""
        resolved: Dict[int, Dict] = {}
        if not items:
            return resolved
        if should_stop and should_stop():
            self.stopped = True
            return resolved

        if len(items) == 1:
            p = items[0]
            for _ in range(2):
                if should_stop and should_stop():
                    self.stopped = True
                    break
                retried = self._translate_chunk([p], context, retry_hint="LOW_CONFIDENCE", should_stop=should_stop)
                for r in retried:
                    if r.get("index") == p["index"] and r.get("text") and r["text"].strip() and r["text"].strip() != p["text"].strip():
                        resolved[p["index"]] = r
                        return resolved
            return resolved

        retried = self._translate_chunk(items, context, retry_hint="LOW_CONFIDENCE", should_stop=should_stop)
        valid_by_idx = {}
        for r in (retried or []):
            ridx = r.get("index")
            if ridx in {p["index"] for p in items}:
                src_txt = next((p["text"] for p in items if p["index"] == ridx), "")
                if r.get("text") and r["text"].strip() and r["text"].strip() != src_txt.strip():
                    valid_by_idx[ridx] = r

        if len(valid_by_idx) == len(items):
            return valid_by_idx

        resolved.update(valid_by_idx)
        still_missing = [p for p in items if p["index"] not in resolved]
        if not still_missing:
            return resolved

        if depth >= max_depth and len(still_missing) > 1:
            for p in still_missing:
                resolved.update(self._retry_slice_halving([p], context, should_stop=should_stop, depth=depth + 1, max_depth=max_depth))
            return resolved

        mid = max(1, len(still_missing) // 2)
        left = still_missing[:mid]
        right = still_missing[mid:]
        resolved.update(self._retry_slice_halving(left, context, should_stop=should_stop, depth=depth + 1, max_depth=max_depth))
        if right and not (should_stop and should_stop()):
            resolved.update(self._retry_slice_halving(right, context, should_stop=should_stop, depth=depth + 1, max_depth=max_depth))
        return resolved

    def _fill_missing_indices(self, chunk: List[Dict], translated: List[Dict],
                              context: List[Dict], should_stop: Callable = None) -> List[Dict]:
        """Retry dropped, duplicate, or misaligned segments via halving split-and-retry."""
        chunk_indices = {p["index"] for p in chunk}
        by_idx: Dict[int, Dict] = {}

        for item in (translated or []):
            idx = item.get("index")
            if idx not in chunk_indices or idx in by_idx:
                continue
            by_idx[idx] = item

        missing = [p for p in chunk if p["index"] not in by_idx]

        if missing and not (should_stop and should_stop()):
            recovered = self._retry_slice_halving(missing, context, should_stop=should_stop)
            by_idx.update(recovered)

        ordered = []
        for p in chunk:
            idx = p["index"]
            if idx in by_idx:
                ordered.append(by_idx[idx])
            else:
                ordered.append({
                    "index": idx,
                    "text": p["text"],
                    "original": p["text"],
                    "confidence": 0.0,
                    "issue_types": ["untranslated"],
                    "issues": ["批次對齊失敗，已保留原文待重譯"],
                })
        return ordered

    def _apply_char_ceiling(self, raw_chunks: List[Dict], all_paragraphs: List[Dict],
                            max_chars: int = 1800) -> List[Dict]:
        """Split oversized batches under max_chars while preserving paragraph order and context."""
        if max_chars <= 0:
            return raw_chunks
        pos_by_index = {p["index"]: idx for idx, p in enumerate(all_paragraphs)}
        bounded = []
        for chunk_info in raw_chunks:
            paras = chunk_info.get("paragraphs") or []
            if not paras:
                continue
            if sum(len(p.get("text", "")) for p in paras) <= max_chars or len(paras) == 1:
                bounded.append(chunk_info)
                continue

            sub_paras = []
            sub_chars = 0
            for p in paras:
                p_len = len(p.get("text", ""))
                if sub_paras and (sub_chars + p_len > max_chars):
                    first_pos = pos_by_index.get(sub_paras[0]["index"], 0)
                    ctx_start = max(0, first_pos - self.context_lines)
                    bounded.append({
                        "paragraphs": sub_paras,
                        "context": all_paragraphs[ctx_start:first_pos] if first_pos > 0 else [],
                        "start": sub_paras[0]["index"],
                        "end": sub_paras[-1]["index"] + 1,
                    })
                    sub_paras = [p]
                    sub_chars = p_len
                else:
                    sub_paras.append(p)
                    sub_chars += p_len

            if sub_paras:
                first_pos = pos_by_index.get(sub_paras[0]["index"], 0)
                ctx_start = max(0, first_pos - self.context_lines)
                bounded.append({
                    "paragraphs": sub_paras,
                    "context": all_paragraphs[ctx_start:first_pos] if first_pos > 0 else [],
                    "start": sub_paras[0]["index"],
                    "end": sub_paras[-1]["index"] + 1,
                })
        return bounded

    def _filter_batch_glossary(self, chunk: List[Dict]) -> List[Tuple[str, str, str]]:
        """Return only glossary entries whose source term appears in this batch."""
        if not self.glossary_dict:
            return []
        batch_text = "\n".join(p.get("text", "") for p in chunk)
        if not batch_text:
            return []
        batch_lower = batch_text.lower()
        return [
            (src, dst, note)
            for key, has_latin, src, dst, note in self._compiled_glossary
            if (key in batch_lower if has_latin else key in batch_text)
        ]

    def _translate_chunk(self, chunk: List[Dict], context: List[Dict],
                        retry_hint: str = None, should_stop: Callable = None) -> List[Dict]:
        """
        Translate a chunk (single API call with 429/5xx backoff)

        Args:
            chunk: the paragraphs to translate
            context: the preceding context
            retry_hint: retry hint (SOURCE_RESIDUE, LOW_CONFIDENCE, etc.)
            should_stop: optional callable returning True to abort backoff early

        Returns:
            the translated paragraphs
        """
        # Build the user prompt (static system message for provider prefix caching)
        prompt = self._build_prompt(chunk, context, retry_hint)

        sys_prompt = (
            get_stage3_system_prompt(getattr(self, "output_language", self.target_lang))
            if getattr(self, "_explicit_output_language", False)
            else STAGE3_SYSTEM_PROMPT
        )
        create_kwargs = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": prompt}
            ],
            "temperature": 0.3,
        }
        if "openrouter.ai" in str(getattr(self.client, "base_url", "") or "").lower():
            create_kwargs["extra_headers"] = {
                "HTTP-Referer": os.environ.get("OPENROUTER_REFERER", "http://localhost:5000"),
                "X-Title": "KTale",
            }

        max_api_attempts = 3
        last_api_error = ""
        for attempt in range(max_api_attempts):
            if should_stop and should_stop():
                self.stopped = True
                break
            try:
                response = self.client.chat.completions.create(**create_kwargs)

                # Track token usage
                usage = getattr(response, 'usage', None)
                if usage and getattr(usage, 'total_tokens', None) is not None:
                    with self._stats_lock:
                        self.stats["total_tokens"] += usage.total_tokens

                # Parse the result
                output = response.choices[0].message.content
                return self._parse_jsonline_output(output, chunk)

            except Exception as e:
                last_api_error = str(e)
                status_code = _extract_http_status(e)
                is_retryable = _is_retryable_exc(e, status_code)
                if is_retryable and attempt < max_api_attempts - 1:
                    retry_after = _parse_retry_after(e)
                    wait_s = retry_after if retry_after > 0 else min(15.0, (2 ** attempt) * 0.4 + random.uniform(0.05, 0.35))
                    deadline = time.monotonic() + wait_s
                    while time.monotonic() < deadline:
                        if should_stop and should_stop():
                            self.stopped = True
                            return [{"text": p["text"], "index": p["index"],
                                     "original": p["text"], "confidence": 0.0,
                                     "error": "已手動停止"} for p in chunk]
                        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
                    continue

                print(f"  ❌ API 錯誤: {e}")
                break

        return [{"text": p["text"], "index": p["index"],
                 "original": p["text"], "confidence": 0.0,
                 **({"error": last_api_error} if last_api_error else {})} for p in chunk]

    @staticmethod
    def _clean_sibling_note(raw: Any) -> str:
        text = str(raw or "").strip()
        while len(text) >= 2 and (
            (text.startswith("(") and text.endswith(")"))
            or (text.startswith("（") and text.endswith("）"))
        ):
            text = text[1:-1].strip()
        return text

    def _format_glossary_line(self, src: str, dst: str, note: str = "") -> str:
        sib = self._clean_sibling_note(self.sibling_notes.get(src, ""))
        dst_with_sib = f"{dst}({sib})" if sib else dst
        return f"- {src} -> {dst_with_sib}（{note}）" if note else f"- {src} -> {dst_with_sib}"

    def _build_prompt(self, chunk: List[Dict], context: List[Dict],
                     retry_hint: str = None) -> str:
        """Build dynamic per-batch user prompt (omits glossary block if zero terms match)."""
        prompt_parts = []

        # 1. Per-batch glossary filtering (compact format; omitted entirely if no match)
        if self.glossary_dict:
            matched_terms = self._filter_batch_glossary(chunk)
            if matched_terms:
                lines = [
                    self._format_glossary_line(src, dst, note)
                    for src, dst, note in matched_terms
                ]
                has_multi_options = any(
                    "/" in str(dst or "") or "／" in str(dst or "")
                    for _, dst, _ in matched_terms
                )
                header = (
                    "[Glossary] (For entries separated by '/', pick the single option that best fits the surrounding context; NEVER output '/' or multiple options literally.)"
                    if has_multi_options
                    else "[Glossary]"
                )
                prompt_parts.append(header + "\n" + "\n".join(lines) + "\n")
                with self._stats_lock:
                    self.stats["glossary_filtered_count"] += 1

        # 2. Context (read-only, not translated)
        if context:
            context_text = "\n".join([f"{p['text']}" for p in context])
            prompt_parts.append(
                f"[Context - for reference only, do not translate]\n{context_text}\n"
            )

        # 3. Custom prompt text (strictly Style & Content layer; protocol block below always overrides format)
        if self.custom_prompt and str(self.custom_prompt).strip():
            prompt_parts.append(
                f"[Style & Content Instructions]\n{str(self.custom_prompt).strip()}\n"
            )

        # 4. Retry hint
        if retry_hint == "SOURCE_RESIDUE":
            prompt_parts.append(
                "⚠️ SOURCE-RESIDUE RETRY: Previous translation kept source language text. "
                "Please translate ALL text to target language.\n"
            )
        elif retry_hint == "LOW_CONFIDENCE":
            prompt_parts.append(
                "⚠️ QUALITY RETRY: Previous translation had quality issues. "
                "Please ensure complete and accurate translation.\n"
            )
        elif retry_hint == "INLINE_BOUNDARY":
            prompt_parts.append(
                "⚠️ INLINE-FORMAT RETRY: Previous output broke inline formatting or newline boundaries. "
                "Keep exact [[T...]] / {{...}} placeholders and the exact same newline (\\n) boundaries as the source.\n"
            )

        has_inline_markers = any(
            int(p.get("inline_slot_count", 0) or 0) > 1
            or "[[" in str(p.get("text") or "")
            or "{{" in str(p.get("text") or "")
            for p in chunk
        )
        inline_rule = (
            "Inline formatting boundaries: preserve all [[T...]]/{{...}} tokens and keep exact newline (\\n) count matching source.\n"
            if has_inline_markers
            else ""
        )

        # 5. Translation task (single-pass compact JSONLINE protocol: 1-to-1 short id alignment)
        jsonline_input = "\n".join([
            json.dumps({str(local_i): p["text"]}, ensure_ascii=False, separators=(",", ":"))
            for local_i, p in enumerate(chunk)
        ])

        prompt_parts.append(
            f"[Translate to Chinese — JSONLINE Output]\n"
            f"Do NOT merge, split, omit, or reorder lines. Return ONLY JSONLINE matching every id (0..{max(0, len(chunk) - 1)}):\n"
            f"{inline_rule}"
            f"```jsonline\n{jsonline_input}\n```"
        )

        return "\n".join(prompt_parts)

    def _parse_jsonline_output(self, output: str, chunk: List[Dict]) -> List[Dict]:
        """
        Parse LLM output strictly by explicit index (supports JSONLINE and [i] markers).
        Never aligns dropped lines by positional array order.
        """
        index_map = {p["index"]: p for p in chunk}
        local_to_global = {i: p["index"] for i, p in enumerate(chunk)}
        parsed_by_idx: Dict[int, Dict] = {}
        seen_raw_indices = set()
        duplicate_or_extra = False

        if not output or not str(output).strip():
            return []

        raw_text = str(output).strip()

        def _record_item(raw_idx, text_val, allow_local_map=False):
            nonlocal duplicate_or_extra
            try:
                idx_int = int(raw_idx)
            except (TypeError, ValueError):
                duplicate_or_extra = True
                return
            target_idx = idx_int
            if allow_local_map and idx_int not in index_map and idx_int in local_to_global:
                target_idx = local_to_global[idx_int]
            if target_idx not in index_map:
                duplicate_or_extra = True
                return
            if target_idx in seen_raw_indices:
                duplicate_or_extra = True
                return
            seen_raw_indices.add(target_idx)
            parsed_by_idx[target_idx] = {
                "index": target_idx,
                "text": str(text_val or ""),
                "original": index_map[target_idx].get("text", ""),
                "confidence": 1.0,
            }

        # 1. Try JSONLINE line by line (compact {"0":"譯文"} + legacy {"index":0,"text":"譯文"})
        compact_items = []
        legacy_items = []

        def _collect_obj(obj):
            if not isinstance(obj, dict):
                return
            if "index" in obj and "text" in obj:
                legacy_items.append((obj["index"], obj["text"]))
            elif len(obj) == 1:
                k, v = next(iter(obj.items()))
                if str(k).strip().isdigit() and not isinstance(v, (dict, list)):
                    compact_items.append((str(k).strip(), v))

        for line in raw_text.split('\n'):
            line = line.strip()
            if not line or not (line.startswith('{') or line.startswith('[')):
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    _collect_obj(obj)
                elif isinstance(obj, list):
                    for sub in obj:
                        _collect_obj(sub)
            except Exception:
                continue

        if compact_items and not legacy_items:
            parsed_compact_indices = [int(k) for k, _ in compact_items]
            # Compact protocol emits batch-local short ids 0..len(chunk)-1; map strictly via local_to_global
            if all(0 <= i < len(chunk) for i in parsed_compact_indices):
                for raw_idx, text_val in compact_items:
                    global_idx = local_to_global[int(raw_idx)]
                    _record_item(global_idx, text_val, allow_local_map=False)
            else:
                for raw_idx, text_val in compact_items:
                    _record_item(raw_idx, text_val, allow_local_map=False)
        elif legacy_items:
            parsed_json_indices = []
            for raw_idx, _ in legacy_items:
                try:
                    parsed_json_indices.append(int(raw_idx))
                except (TypeError, ValueError):
                    pass
            allow_json_local = (
                bool(parsed_json_indices)
                and all(0 <= i < len(chunk) for i in parsed_json_indices)
                and not set(parsed_json_indices).intersection(set(index_map.keys()))
            )
            for raw_idx, text_val in legacy_items:
                _record_item(raw_idx, text_val, allow_local_map=allow_json_local)

        # 2. Try [i] indexed line/block markers (e.g., "[0] 譯文") when JSONLINE matched nothing
        if not parsed_by_idx:
            marker_matches = list(re.finditer(r'(?m)^\[(\d+)\]\s*(.*?)(?=^\[\d+\]\s*|\Z)', raw_text, re.DOTALL))
            if marker_matches:
                parsed_local_indices = [int(m.group(1)) for m in marker_matches]
                use_local_mapping = (
                    all(0 <= i < len(chunk) for i in parsed_local_indices)
                    and (not set(parsed_local_indices).issubset(set(index_map.keys())) or set(index_map.keys()) == set(range(len(chunk))))
                )
                for m in marker_matches:
                    _record_item(m.group(1), m.group(2).strip(), allow_local_map=use_local_mapping)

        # 3. Try whole-block JSON array fallback (e.g., {"0":"a"}{"1":"b"} or legacy objects)
        if not parsed_by_idx:
            try:
                objs = json.loads("[" + raw_text.replace("}\n{", "},{") + "]")
                compact_fb = []
                legacy_fb = []
                for obj in objs:
                    if not isinstance(obj, dict):
                        continue
                    if "index" in obj and "text" in obj:
                        legacy_fb.append((obj["index"], obj["text"]))
                    elif len(obj) == 1:
                        k, v = next(iter(obj.items()))
                        if str(k).strip().isdigit() and not isinstance(v, (dict, list)):
                            compact_fb.append((str(k).strip(), v))
                if compact_fb and not legacy_fb:
                    use_local = all(0 <= int(k) < len(chunk) for k, _ in compact_fb)
                    for raw_idx, text_val in compact_fb:
                        _record_item(local_to_global[int(raw_idx)] if use_local else raw_idx, text_val, allow_local_map=False)
                else:
                    for raw_idx, text_val in legacy_fb:
                        _record_item(raw_idx, text_val, allow_local_map=False)
            except Exception:
                pass

        # Preserve chunk order for matched items ONLY; never positionally shift unmatched lines
        out_items = [parsed_by_idx[p["index"]] for p in chunk if p["index"] in parsed_by_idx]
        src_by_idx = {p["index"]: p.get("text", "") for p in chunk}
        if out_items:
            for item in out_items:
                item["text"] = apply_default_traditional_rules(
                    item.get("text", ""),
                    target_lang=self.output_language or self.target_lang,
                    post_replace_config=self.post_replace_config,
                    source_text=src_by_idx.get(item.get("index")),
                )
        return out_items

    def _check_quality(self, original_chunk: List[Dict],
                       translated_chunk: List[Dict]) -> List[int]:
        """Check translation quality using 6-layer rules and return indices needing retry."""
        issues = []
        original_map = {p["index"]: p["text"] for p in original_chunk}
        original_obj_map = {p["index"]: p for p in original_chunk}

        for trans in translated_chunk:
            index = trans["index"]
            src = original_map.get(index, "")
            src_obj = original_obj_map.get(index, {})
            dst = trans["text"]

            if "批次對齊失敗" in " ".join(trans.get("issues") or []):
                trans["confidence"] = 0.0
                issues.append(index)
                continue

            result = evaluate_translation_quality(
                src,
                dst,
                glossary=self.glossary_dict,
                source_lang=self.source_lang,
                target_lang=self.target_lang,
            )
            inline_slot_count = int(src_obj.get("inline_slot_count", 0) or 0)
            if (
                inline_slot_count > 1
                and dst != src
                and dst.count("\n") + 1 != inline_slot_count
            ):
                if "inline_boundary" not in result["issue_types"]:
                    result["issue_types"].append("inline_boundary")
                result["issues"].append(
                    f"行內格式邊界不符（預期 {inline_slot_count} 段，實際 {dst.count(chr(10)) + 1} 段）"
                )
                result["confidence"] = min(float(result["confidence"]), 0.55)

            trans["confidence"] = result["confidence"]
            trans["issue_types"] = result["issue_types"]
            trans["issues"] = result["issues"]

            # Trigger automatic retranslation only for severe defects (< 0.7), not minor glossary variances (0.85)
            if result["confidence"] < 0.7:
                issues.append(index)
                print(f"    ⚠️ 段落 {index} 質量問題: {', '.join(result['issues'])}")

        return issues

    def _retry_failed_items(self, original_chunk: List[Dict],
                           translated_chunk: List[Dict],
                           failed_indices: List[int],
                           context: List[Dict],
                           should_stop: Callable = None) -> List[Dict]:
        """
        Retranslate only the failed paragraphs (micro-batch strategy)

        Args:
            original_chunk: the source chunk
            translated_chunk: the current translated chunk
            failed_indices: the failed indices
            context: the context
            should_stop: optional callable returning True to stop cleanly

        Returns:
            the updated translated chunk
        """
        # Build the sub-chunk of failed items
        failed_items = [p for p in original_chunk if p["index"] in failed_indices]

        # Retranslate only failed items in size-bounded micro-batches (<= 5 items and <= 3000 chars)
        micro_batches: List[List[Dict]] = []
        cur_batch: List[Dict] = []
        cur_chars = 0
        for item in failed_items:
            item_len = len(str(item.get("text") or ""))
            if cur_batch and (len(cur_batch) >= 5 or cur_chars + item_len > 3000):
                micro_batches.append(cur_batch)
                cur_batch = []
                cur_chars = 0
            cur_batch.append(item)
            cur_chars += item_len
        if cur_batch:
            micro_batches.append(cur_batch)

        for micro_batch in micro_batches:
            if should_stop and should_stop():
                self.stopped = True
                break

            has_boundary_issue = any(
                int(it.get("inline_slot_count", 0) or 0) > 1
                or any(
                    t.get("index") == it["index"]
                    and "inline_boundary" in (t.get("issue_types") or [])
                    for t in translated_chunk
                )
                for it in micro_batch
            )
            retried = self._translate_chunk(
                micro_batch,
                context,
                retry_hint="INLINE_BOUNDARY" if has_boundary_issue else "LOW_CONFIDENCE",
                should_stop=should_stop,
            )

            # Replace only when retry is valid and does not regress an existing usable candidate
            for retry_item in retried:
                retry_failed = "批次對齊失敗" in " ".join(retry_item.get("issues") or [])
                retry_text = str(retry_item.get("text") or "").strip()
                for j, trans in enumerate(translated_chunk):
                    if trans["index"] != retry_item["index"]:
                        continue
                    old_failed = "批次對齊失敗" in " ".join(trans.get("issues") or [])
                    old_text = str(trans.get("text") or "").strip()
                    old_conf = float(trans.get("confidence", 0.0) or 0.0)
                    new_conf = float(retry_item.get("confidence", 0.0) or 0.0)
                    if (retry_failed or not retry_text) and old_text and not old_failed:
                        break
                    if not old_failed and old_text and old_conf > new_conf and new_conf == 0.0:
                        break
                    translated_chunk[j] = retry_item
                    break

        return translated_chunk

    def get_stats(self) -> Dict:
        """Get statistics"""
        return self.stats.copy()


# Convenience function
def translate_with_quality_check(paragraphs: List[Dict],
                                 client, model, glossary_dict,
                                 callback=None,
                                 chunk_size=20,
                                 custom_prompt="",
                                 sibling_notes=None,
                                 glossary_entries=None) -> Tuple[List[Dict], Dict]:
    """
    Translate paragraphs (with quality checks)

    Returns:
        (translated_paragraphs, stats)
    """
    translator = SmartTranslator(
        client=client,
        model=model,
        glossary_dict=glossary_dict,
        chunk_size=chunk_size,
        custom_prompt=custom_prompt,
        sibling_notes=sibling_notes,
        glossary_entries=glossary_entries,
    )

    results = translator.translate_paragraphs(paragraphs, callback)
    stats = translator.get_stats()

    return results, stats


if __name__ == "__main__":
    # Test
    print("✅ SmartTranslator 模塊已就緒")
    print("   - 自動漏翻檢測")
    print("   - 智能重試機制")
    print("   - Token 優化")
