"""
EPUB translation engine - streaming version (uses the enhanced parser)
Uses full DOM node traversal to avoid missing any text during translation.
"""
import asyncio
import json
import os
import random
import threading
import time
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import openai
from enhanced_epub_parser import EnhancedEPUBParser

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


def _clamp_workers(val, default=3):
    try:
        n = int(val if val is not None else default)
    except (TypeError, ValueError):
        n = default
    return max(1, min(n, 900))


try:
    from prefilter import is_translation_skippable
except ImportError:
    from quality.prefilter import is_translation_skippable


def _is_retryable_exc(exc):
    if type(exc).__name__ == 'AllKeysFailedError':
        return False
    code = getattr(exc, 'status_code', None)
    if code is None:
        resp = getattr(exc, 'response', None)
        code = getattr(resp, 'status_code', None)
    if code is not None and (code == 429 or 500 <= int(code) < 600):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ('429', 'rate limit', 'timeout', 'timed out', 'connection', '502', '503', '504'))


def translate_epub_streaming(epub_path, glossary, api_key, callback=None,
                             base_url="https://api.deepseek.com",
                             model="deepseek-chat",
                             max_workers=3,
                             batch_size=10,
                             delay=0.0,
                             custom_prompt="",
                             should_stop=None,
                             checkpoint_out=None,
                             project_id=None,
                             user_uid=None,
                             db_path=None,
                             ignore_cache=False,
                             target_lang="zh-HK",
                             output_language=None,
                             context_lines=2,
                             max_batch_chars=None,
                             post_replace_config=None):
    """
    Translate an EPUB file in a streaming fashion using high-concurrency async pooled HTTP I/O,
    with fixed system / dynamic user messages for Context Caching, adaptive char batching,
    read-only context, and incremental SQLite/in-memory checkpointing.
    """
    workers = _clamp_workers(max_workers, default=3)
    output_path = epub_path.replace('.epub', '_translated.epub')

    parser = EnhancedEPUBParser()

    try:
        if callback:
            callback({
                'current': 0,
                'total': 100,
                'percent': 5,
                'message': '正在解析 EPUB...'
            })

        text_nodes = parser.extract_text_from_epub(epub_path)
        total_nodes = len(text_nodes)

        if total_nodes == 0:
            raise Exception("EPUB 中沒有找到可翻譯的文本")

        norm_lang = normalize_output_language(output_language or target_lang or "zh-HK")
        if post_replace_config is None and user_uid:
            from language.traditional_converter import resolve_post_replace_config
            post_replace_config = resolve_post_replace_config(user_uid=user_uid)
        glossary_dict = {}
        glossary_notes = {}
        sibling_notes = {}
        for term in (glossary or []):
            if not isinstance(term, dict):
                continue
            src = str(term.get('src') or term.get('source') or term.get('source_term') or '').strip()
            dst = str(term.get('dst') or term.get('translation') or term.get('target_term') or '').strip()
            if src and dst:
                glossary_dict[src] = dst
                note = str(term.get('info') or term.get('category') or '').strip()
                if note:
                    glossary_notes[src] = note
                sib = _clean_epub_sibling_note(term.get('sibling_note'))
                if sib:
                    sibling_notes[src] = sib

        db_mod = None
        if user_uid and project_id:
            try:
                import db as _db_mod
                db_mod = _db_mod
            except ImportError:
                db_mod = None

        mem_completed = {}
        if not ignore_cache and isinstance(checkpoint_out, dict):
            raw_mem = checkpoint_out.get('completed_paragraphs') or {}
            if isinstance(raw_mem, dict):
                mem_completed = raw_mem

        db_completed_by_idx = {}
        db_completed_by_hash = {}
        if not ignore_cache and db_mod and project_id and user_uid:
            try:
                for row in db_mod.get_chunks(project_id, user_uid=user_uid, db_path=db_path):
                    if row.get('status') == 'completed' and row.get('translated_text'):
                        db_completed_by_idx[(row['chapter_idx'], row['chunk_idx'])] = row
                        db_completed_by_hash[row['source_hash']] = row
            except Exception as e:
                print(f"[EPUB Resume] Cache lookup warning: {e}")

        completed_by_seq = {}
        pending_nodes_by_file = defaultdict(list)
        cache_backfill_rows = []
        file_groups = defaultdict(list)
        cached_count = 0

        for seq_idx, node in enumerate(text_nodes):
            file_pos = len(file_groups[node['file']])
            node_with_seq = {**node, '_seq_idx': seq_idx, '_file_pos': file_pos}
            file_groups[node['file']].append(node_with_seq)
            nkey = f"{node['file']}::{node['index']}"

            cached_text = None
            mem_entry = mem_completed.get(nkey)
            if isinstance(mem_entry, dict) and mem_entry.get('text') and mem_entry.get('original') == node['text']:
                cached_text = mem_entry['text']
            elif db_mod and not ignore_cache:
                shash = db_mod.compute_source_hash(node['text'])
                db_row = db_completed_by_idx.get((0, seq_idx))
                if not (db_row and db_row.get('source_hash') == shash and db_row.get('translated_text')):
                    db_row = db_completed_by_hash.get(shash)
                if db_row and db_row.get('translated_text'):
                    cached_text = db_row['translated_text']
                    if (0, seq_idx) not in db_completed_by_idx:
                        cache_backfill_rows.append({
                            'chapter_idx': 0,
                            'chunk_idx': seq_idx,
                            'source_text': node['text'],
                            'translated_text': cached_text,
                            'status': 'completed',
                            'source_hash': shash,
                        })

            if cached_text is not None:
                cached_count += 1
                completed_by_seq[seq_idx] = {
                    'index': node['index'],
                    'text': cached_text,
                    'original': node['text'],
                    'file': node['file'],
                    'type': node['type'],
                }
                if isinstance(checkpoint_out, dict):
                    checkpoint_out.setdefault('completed_paragraphs', {})[nkey] = {
                        'text': cached_text,
                        'original': node['text'],
                    }
            elif is_translation_skippable(node['text']):
                completed_by_seq[seq_idx] = {
                    'index': node['index'],
                    'text': node['text'],
                    'original': node['text'],
                    'file': node['file'],
                    'type': node['type'],
                    'prefiltered': True,
                }
            else:
                pending_nodes_by_file[node['file']].append(node_with_seq)

        if isinstance(checkpoint_out, dict):
            checkpoint_out['total_paragraphs'] = total_nodes

        if callback:
            init_msg = (
                f'恢復翻譯進度：已跳過 {cached_count}/{total_nodes} 段...'
                if cached_count > 0
                else f'開始翻譯 {total_nodes} 個文本節點...'
            )
            callback({
                'current': cached_count,
                'total': total_nodes,
                'percent': int((cached_count / total_nodes) * 90) if cached_count else 10,
                'message': init_msg,
                'stats': {
                    'total_paragraphs': total_nodes,
                    'translated': cached_count,
                    'retried': 0,
                    'failed': 0,
                    'error_logs': [],
                    'failed_nodes': [],
                },
            })

        flusher = None
        if db_mod and project_id and user_uid:
            try:
                from smart_translator import _BatchChunkFlusher
                flusher = _BatchChunkFlusher(
                    db_mod=db_mod,
                    project_id=project_id,
                    user_uid=user_uid,
                    db_path=db_path,
                    flush_batch_size=50,
                    flush_interval=1.5,
                )
                if cache_backfill_rows:
                    flusher.enqueue(cache_backfill_rows)
            except Exception as e:
                print(f"[EPUB Flusher] init skipped: {e}")
                flusher = None

        # Flatten pending batches across chapters using adaptive count + char ceiling
        step_size = max(1, int(batch_size or 10))
        if max_batch_chars is None:
            soft_char_cap = min(4800, max(1800, step_size * 160))
        else:
            soft_char_cap = max(200, int(max_batch_chars))
        ctx_limit = max(0, int(context_lines if context_lines is not None else 2))
        compiled_glossary = _compile_epub_glossary(glossary_dict, glossary_notes, sibling_notes)
        static_sys_prompt = _build_batch_system_prompt(custom_prompt=custom_prompt, output_language=norm_lang)
        work_batches = []
        for filename, p_nodes in pending_nodes_by_file.items():
            chap_nodes = file_groups[filename]
            cur_batch = []
            cur_chars = 0
            b_idx = 0
            for p_node in p_nodes:
                p_len = len(str(p_node.get('text') or ''))
                if cur_batch and (len(cur_batch) >= step_size or (cur_chars + p_len) > soft_char_cap):
                    first_pos = cur_batch[0]['_file_pos']
                    ctx_slice = chap_nodes[max(0, first_pos - ctx_limit):first_pos] if ctx_limit > 0 else []
                    ctx_texts = [n['text'] for n in ctx_slice if str(n.get('text') or '').strip()]
                    work_batches.append((filename, b_idx, cur_batch, ctx_texts))
                    b_idx += 1
                    cur_batch = []
                    cur_chars = 0
                cur_batch.append(p_node)
                cur_chars += p_len
            if cur_batch:
                first_pos = cur_batch[0]['_file_pos']
                ctx_slice = chap_nodes[max(0, first_pos - ctx_limit):first_pos] if ctx_limit > 0 else []
                ctx_texts = [n['text'] for n in ctx_slice if str(n.get('text') or '').strip()]
                work_batches.append((filename, b_idx, cur_batch, ctx_texts))

        processed_count = cached_count
        failed_batches_list = []
        stats_state = {
            'total_paragraphs': total_nodes,
            'translated': cached_count,
            'retried': 0,
            'failed': 0,
            'error_logs': [],
            'failed_nodes': [],
        }
        last_cb_ts = 0.0

        async def _run_async_batches():
            nonlocal processed_count, last_cb_ts
            try:
                from app_state import _build_async_openai_client
                async_client, http_client = _build_async_openai_client(api_key, base_url, max_concurrency=workers)
            except Exception:
                import httpx
                http_client = httpx.AsyncClient(
                    limits=httpx.Limits(max_connections=max(workers + 32, 128), max_keepalive_connections=max(workers, 64)),
                    timeout=httpx.Timeout(120.0, connect=15.0),
                )
                async_client = openai.AsyncOpenAI(api_key=api_key, base_url=base_url, http_client=http_client, max_retries=0)

            work_q = asyncio.Queue()
            for wb in work_batches:
                work_q.put_nowait(wb)

            async def _worker_loop():
                nonlocal processed_count, last_cb_ts
                while True:
                    if should_stop and should_stop():
                        return
                    try:
                        filename, batch_idx, batch, ctx_texts = work_q.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    try:
                        if should_stop and should_stop():
                            return
                        texts = [node['text'] for node in batch]
                        translated_texts, batch_err, retried_cnt = await _translate_batch_async_with_status(
                            async_client,
                            model,
                            texts,
                            glossary_dict,
                            custom_prompt,
                            should_stop=should_stop,
                            output_language=norm_lang,
                            context_texts=ctx_texts,
                            glossary_notes=glossary_notes,
                            sibling_notes=sibling_notes,
                            post_replace_config=post_replace_config,
                            precompiled_glossary=compiled_glossary,
                            system_prompt_override=static_sys_prompt,
                        )
                        if should_stop and should_stop() and batch_err == '已手動停止':
                            return
                        stats_state['retried'] += retried_cnt
                        db_rows = []
                        if batch_err:
                            stats_state['failed'] += len(batch)
                            short_file = os.path.basename(filename)
                            first_idx = batch[0]['index']
                            last_idx = batch[-1]['index']
                            label = f"{short_file} #{first_idx + 1}" if len(batch) == 1 else f"{short_file} #{first_idx + 1}–#{last_idx + 1} ({len(batch)} 段)"
                            if len(stats_state['error_logs']) < 200:
                                stats_state['error_logs'].append({
                                    'index': first_idx,
                                    'label': label,
                                    'reason': batch_err,
                                })
                            for node in batch:
                                if len(stats_state['failed_nodes']) < 1000:
                                    stats_state['failed_nodes'].append({
                                        'index': node['index'],
                                        'file': node['file'],
                                        'type': node['type'],
                                        'original': node['text'],
                                        'reason': batch_err,
                                    })
                            failed_batches_list.append((filename, batch_idx, batch_err))
                        else:
                            stats_state['translated'] += len(batch)

                        for node, translated in zip(batch, translated_texts):
                            seq_idx = node['_seq_idx']
                            item = {
                                'index': node['index'],
                                'text': translated,
                                'original': node['text'],
                                'file': node['file'],
                                'type': node['type'],
                            }
                            completed_by_seq[seq_idx] = item
                            if not batch_err:
                                if isinstance(checkpoint_out, dict):
                                    nkey = f"{node['file']}::{node['index']}"
                                    checkpoint_out.setdefault('completed_paragraphs', {})[nkey] = {
                                        'text': translated,
                                        'original': node['text'],
                                    }
                                if flusher and db_mod:
                                    db_rows.append({
                                        'chapter_idx': 0,
                                        'chunk_idx': seq_idx,
                                        'source_text': node['text'],
                                        'translated_text': translated,
                                        'status': 'completed',
                                        'source_hash': db_mod.compute_source_hash(node['text']),
                                    })
                        if flusher and db_rows:
                            flusher.enqueue(db_rows)
                        processed_count += len(batch)
                        if callback:
                            now_ts = time.monotonic()
                            if (now_ts - last_cb_ts) >= 0.25 or processed_count >= total_nodes or bool(batch_err):
                                last_cb_ts = now_ts
                                callback({
                                    'current': processed_count,
                                    'total': total_nodes,
                                    'percent': 10 + int((processed_count / total_nodes) * 80) if total_nodes else 10,
                                    'message': f'翻譯中... ({processed_count}/{total_nodes})',
                                    'stats': {
                                        'total_paragraphs': total_nodes,
                                        'translated': stats_state['translated'],
                                        'retried': stats_state['retried'],
                                        'failed': stats_state['failed'],
                                        'error_logs': list(stats_state['error_logs'][-50:]),
                                    },
                                })
                        if delay and delay > 0 and workers <= 5:
                            await asyncio.sleep(delay)
                    finally:
                        work_q.task_done()

            try:
                if work_batches:
                    worker_cnt = min(workers, len(work_batches))
                    await asyncio.gather(*(_worker_loop() for _ in range(worker_cnt)))
            finally:
                try:
                    await async_client.close()
                except Exception:
                    pass
                try:
                    await http_client.aclose()
                except Exception:
                    pass

        try:
            asyncio.run(_run_async_batches())
        finally:
            if flusher:
                flusher.close()

        translated_nodes = {}
        for filename, nodes in file_groups.items():
            ordered = []
            for node in nodes:
                seq_idx = node['_seq_idx']
                ordered.append(completed_by_seq.get(seq_idx) or {
                    'index': node['index'],
                    'text': node['text'],
                    'original': node['text'],
                    'file': node['file'],
                    'type': node['type'],
                })
            translated_nodes[filename] = ordered

        was_stopped = bool(should_stop and should_stop())
        if callback and not was_stopped:
            callback({
                'current': total_nodes,
                'total': total_nodes,
                'percent': 95,
                'message': '正在生成翻譯後的 EPUB...'
            })

        parser.translate_epub(epub_path, translated_nodes, output_path)

        # Unify & translate any missed TOC chapter headings (toc.ncx / nav.xhtml) and <dc:title>
        if not was_stopped and output_path and os.path.exists(output_path):
            try:
                from epub.epub_builder import inspect_chapters_from_file
                from epub.toc_unifier import (
                    audit_toc_and_title,
                    rewrite_epub_toc_and_title_inplace,
                    unify_toc_and_title_with_ai,
                )

                epub_info = inspect_chapters_from_file(output_path)
                pre_audit = audit_toc_and_title(epub_info.get("title") or "", epub_info.get("chapters") or [])
                if pre_audit.get("has_issues"):
                    if callback:
                        callback({
                            'current': total_nodes,
                            'total': total_nodes,
                            'percent': 97,
                            'message': '正在偵測並統一 EPUB 書名與章節目錄...'
                        })
                    toc_client = None
                    if api_key:
                        try:
                            from app_state import _build_openai_client
                            toc_client = _build_openai_client(api_key, base_url, max_concurrency=1)
                        except Exception:
                            toc_client = openai.OpenAI(api_key=api_key, base_url=base_url)
                    unified = unify_toc_and_title_with_ai(
                        epub_info.get("title") or "",
                        epub_info.get("chapters") or [],
                        client=toc_client,
                        model=model,
                        glossary=glossary if isinstance(glossary, list) else None,
                        output_language=output_language or target_lang or "zh-HK",
                    )
                    by_href = {
                        str(ch.get("source_href") or ""): str(ch.get("title") or "")
                        for ch in unified.get("chapters", [])
                        if ch.get("source_href") and ch.get("title")
                    }
                    ordered = [str(ch.get("title") or "") for ch in unified.get("chapters", [])]
                    rewrite_epub_toc_and_title_inplace(
                        output_path,
                        new_book_title=unified.get("book_title") or "",
                        chapter_title_by_href=by_href,
                        chapter_titles_ordered=ordered,
                    )
            except Exception as toc_exc:
                print(f"[EPUB TOC Unify] warning: {toc_exc}")

        if callback:
            callback({
                'current': processed_count if was_stopped else total_nodes,
                'total': total_nodes,
                'percent': int((processed_count / total_nodes) * 100) if (was_stopped and total_nodes) else 100,
                'message': (
                    f'已手動停止（已完成 {processed_count}/{total_nodes}，已保留目前進度）'
                    if was_stopped
                    else ('翻譯完成！' + (f'（{stats_state["failed"]} 段失敗）' if stats_state['failed'] else ''))
                ),
                'stats': {
                    'total_paragraphs': total_nodes,
                    'translated': stats_state['translated'],
                    'retried': stats_state['retried'],
                    'failed': stats_state['failed'],
                    'error_logs': list(stats_state['error_logs']),
                    'failed_nodes': list(stats_state['failed_nodes']),
                    'stopped': was_stopped,
                },
            })

        return output_path

    except Exception as e:
        print(f"Translation failed: {e}")
        raise


def translate_file_nodes(nodes, client, model, glossary_dict, batch_size=10, custom_prompt="", on_batch_done=None):
    """
    Translate all text nodes of a single file

    Args:
        nodes: List of text nodes [{text, file, index, type}]
        client: OpenAI client
        model: Model name
        glossary_dict: Glossary dict
        batch_size: Batch size
        custom_prompt: Custom prompt
        on_batch_done: Called once per completed batch as on_batch_done(batch_len), used for real-time progress reporting

    Returns:
        List[dict]: List of translated nodes (includes an 'original' field for verification)
    """
    translated_nodes = []

    # Process in batches
    for i in range(0, len(nodes), batch_size):
        batch = nodes[i:i + batch_size]
        texts = [node['text'] for node in batch]

        # Translate this batch
        translated_texts = translate_batch(client, model, texts, glossary_dict, custom_prompt)

        # Build the translation result (keep the original text for verification)
        for node, translated in zip(batch, translated_texts):
            translated_nodes.append({
                'index': node['index'],
                'text': translated,  # Translated text
                'original': node['text'],  # Original text (used to verify before replacing)
                'file': node['file'],
                'type': node['type']
            })

        if on_batch_done:
            on_batch_done(len(batch))

    return translated_nodes


def _clean_epub_sibling_note(raw) -> str:
    text = str(raw or "").strip()
    while len(text) >= 2 and (
        (text.startswith("(") and text.endswith(")"))
        or (text.startswith("（") and text.endswith("）"))
    ):
        text = text[1:-1].strip()
    return text


def _build_batch_system_prompt(custom_prompt="", output_language="zh-HK") -> str:
    """Build static per-job system prompt so repeated batches maximize API Context Cache hits."""
    norm_lang = normalize_output_language(output_language or "zh-HK")
    guidance = get_language_prompt_guidance(norm_lang, scope="translate")
    parts = [
        "You are a professional literary translator specializing in fiction. "
        "Translate Korean paragraphs accurately into natural target prose while strictly preserving tone, formatting, paragraph count, and provided glossary terms.",
        guidance,
        'Output strictly valid JSONLINE in the exact format {"<id>":"<translation>"} (one JSON object per line, matching every input id 1-to-1).',
    ]
    style = str(custom_prompt or "").strip()
    if style:
        parts.append(f"[Style & Content Instructions]\n{style}")
    return "\n\n".join(p for p in parts if p)


def _compile_epub_glossary(glossary_dict, glossary_notes=None, sibling_notes=None):
    """Precompile glossary lookup table once per job to avoid per-batch regex compilation."""
    if not glossary_dict:
        return []
    notes_map = glossary_notes or {}
    sib_map = sibling_notes or {}
    compiled = []
    for k, v in glossary_dict.items():
        if not k or not v:
            continue
        k_str = str(k)
        is_latin = any(('A' <= ch <= 'Z') or ('a' <= ch <= 'z') for ch in k_str)
        sib = _clean_epub_sibling_note(sib_map.get(k))
        dst_with_sib = f"{v}({sib})" if sib else str(v)
        note = " ".join(str(notes_map.get(k, "") or "").split())[:60]
        line = f"- {k_str} -> {dst_with_sib}（{note}）" if note else f"- {k_str} -> {dst_with_sib}"
        compiled.append((k_str.lower() if is_latin else k_str, is_latin, line))
    return compiled


def _build_batch_user_prompt(
    texts,
    glossary_dict,
    context_texts=None,
    glossary_notes=None,
    sibling_notes=None,
    precompiled_glossary=None,
) -> str:
    """Build dynamic per-batch user prompt containing matched glossary, read-only context, and source texts."""
    sections = []

    compiled = precompiled_glossary if precompiled_glossary is not None else _compile_epub_glossary(
        glossary_dict, glossary_notes=glossary_notes, sibling_notes=sibling_notes
    )
    if compiled:
        batch_text = "\n".join(str(t or "") for t in (texts or []))
        batch_lower = batch_text.lower()
        matched_items = [
            line for key, is_latin, line in compiled
            if (key in batch_lower if is_latin else key in batch_text)
        ]
        if matched_items:
            sections.append("[Glossary]\n" + "\n".join(matched_items[:50]))

    has_ctx = bool(context_texts and any(str(c or "").strip() for c in context_texts))
    if has_ctx:
        ctx_lines = [str(c).strip() for c in context_texts if str(c or "").strip()]
        sections.append("[Context - for reference only, do not translate]\n" + "\n".join(ctx_lines))

    jsonline_input = "\n".join(
        json.dumps({str(i): str(t or "")}, ensure_ascii=False, separators=(",", ":"))
        for i, t in enumerate(texts)
    )
    ctx_rule = "do NOT translate [Context], and " if has_ctx else ""
    sections.append(
        "[Translate Paragraphs]\n"
        f"Return ONLY compact JSONLINE matching every id 0..{max(0, len(texts) - 1)} "
        f"({ctx_rule}do NOT merge, split, or omit lines):\n"
        f"```jsonline\n{jsonline_input}\n```"
    )
    return "\n\n".join(sections)


def _build_batch_messages(
    texts,
    glossary_dict,
    custom_prompt="",
    output_language="zh-HK",
    context_texts=None,
    glossary_notes=None,
    sibling_notes=None,
    precompiled_glossary=None,
    system_prompt_override=None,
):
    sys_msg = system_prompt_override if system_prompt_override is not None else _build_batch_system_prompt(
        custom_prompt=custom_prompt, output_language=output_language
    )
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": _build_batch_user_prompt(
            texts,
            glossary_dict,
            context_texts=context_texts,
            glossary_notes=glossary_notes,
            sibling_notes=sibling_notes,
            precompiled_glossary=precompiled_glossary,
        )},
    ]


def _build_batch_prompt(texts, glossary_dict, custom_prompt=""):
    """Backward-compatible single-string batch prompt helper."""
    usr = _build_batch_user_prompt(texts, glossary_dict)
    style = str(custom_prompt or "").strip()
    return f"{style}\n\n{usr}" if style else usr


def _are_adjacent_duplicates_suspicious(texts, translated):
    """Detect adjacent near-identical translations when their source texts clearly differ."""
    if not texts or len(texts) < 2 or len(translated) != len(texts):
        return False
    from difflib import SequenceMatcher
    for i in range(1, len(texts)):
        s_prev = str(texts[i - 1] or '').strip()
        s_cur = str(texts[i] or '').strip()
        t_prev = str(translated[i - 1] or '').strip()
        t_cur = str(translated[i] or '').strip()
        lp, lc = len(t_prev), len(t_cur)
        if lp < 12 or lc < 12 or len(s_prev) < 8 or len(s_cur) < 8:
            continue
        if min(lp, lc) / max(lp, lc) < 0.75:
            continue
        if t_prev[:4] != t_cur[:4] and t_prev[-4:] != t_cur[-4:]:
            continue
        t_sim = SequenceMatcher(None, t_prev, t_cur).ratio()
        if t_sim >= 0.88:
            s_sim = SequenceMatcher(None, s_prev, s_cur).ratio()
            if s_sim < 0.45:
                return True
    return False


def _parse_batch_response_partial(content, texts):
    """
    Parse compact JSONLINE `{"0":"譯文"}` (returning partial matched dict for targeted missing-line retry),
    with full backward compatibility for JSON arrays `["譯文1","譯文2"]` and `[{"index":i,"text":...}]`.
    Returns: (matched_by_idx: dict[int, str], parse_error: str | None)
    """
    raw = (content or "").strip()
    if not raw:
        return {}, '模型回傳空白內容'

    # Strip optional code fences
    cleaned = raw
    if cleaned.startswith('```'):
        parts = cleaned.split('```')
        cleaned = parts[1] if len(parts) >= 2 else cleaned
        first_nl = cleaned.find('\n')
        if first_nl != -1 and cleaned[:first_nl].strip().lower() in ('jsonline', 'jsonl', 'json'):
            cleaned = cleaned[first_nl + 1:]
        elif cleaned.lstrip().lower().startswith('json'):
            cleaned = cleaned.lstrip()[4:]
    cleaned = cleaned.strip()

    n = len(texts)
    by_idx = {}

    # 1. Compact JSONLINE line-by-line (recovers all valid lines even if 1 line is dropped or truncated)
    if not cleaned.startswith('['):
        for line in cleaned.splitlines():
            s = line.strip().rstrip(',')
            if not (s.startswith('{') and s.endswith('}')):
                continue
            try:
                obj = json.loads(s)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            if 'index' in obj:
                try:
                    ix = int(obj['index'])
                    val = obj.get('text') if obj.get('text') is not None else obj.get('translation')
                    if 0 <= ix < n and val is not None and ix not in by_idx:
                        by_idx[ix] = str(val)
                except (TypeError, ValueError):
                    pass
            elif len(obj) == 1:
                k, v = next(iter(obj.items()))
                if str(k).strip().isdigit() and not isinstance(v, (dict, list)):
                    ix = int(str(k).strip())
                    if 0 <= ix < n and ix not in by_idx:
                        by_idx[ix] = str(v if v is not None else '')
        if by_idx:
            if len(by_idx) == n:
                ordered = [by_idx[i] for i in range(n)]
                if _are_adjacent_duplicates_suspicious(texts, ordered):
                    return {}, '偵測到相鄰段落譯文高度重複且原文不同，自動拆批重譯'
                return by_idx, None
            return by_idx, f'段落數量不對齊 ({len(by_idx)} != {n})'

    # 2. Backward-compatible JSON array parse
    arr_raw = cleaned
    if not arr_raw.startswith('['):
        import re as _re
        m = _re.search(r'\[[\s\S]*\]', arr_raw)
        if m:
            arr_raw = m.group(0)

    translated = json.loads(arr_raw)
    if not isinstance(translated, list):
        return {}, f'模型未返回 JSONLINE 或 JSON 陣列（收到 {type(translated).__name__}）'

    if translated and all(isinstance(x, dict) for x in translated):
        for x in translated:
            try:
                ix = int(x.get('index'))
                val = x.get('text') if x.get('text') is not None else x.get('translation')
                if 0 <= ix < n and val is not None and ix not in by_idx:
                    by_idx[ix] = str(val)
            except (TypeError, ValueError):
                pass
        if len(by_idx) == n:
            ordered = [by_idx[i] for i in range(n)]
            if _are_adjacent_duplicates_suspicious(texts, ordered):
                return {}, '偵測到相鄰段落譯文高度重複且原文不同，自動拆批重譯'
            return by_idx, None
        return by_idx, f'段落數量不對齊 ({len(by_idx)} != {n})'

    if len(translated) != n:
        return {}, f'段落數量不對齊 ({len(translated)} != {n})'

    out = [str(item if item is not None else '') for item in translated]
    if _are_adjacent_duplicates_suspicious(texts, out):
        return {}, '偵測到相鄰段落譯文高度重複且原文不同，自動拆批重譯'
    return {i: out[i] for i in range(n)}, None


def _parse_batch_response(content, texts):
    by_idx, err = _parse_batch_response_partial(content, texts)
    if err:
        raise ValueError(err)
    return [by_idx[i] for i in range(len(texts))]


async def _translate_batch_async_with_status(
    async_client,
    model,
    texts,
    glossary_dict,
    custom_prompt="",
    should_stop=None,
    output_language="zh-HK",
    context_texts=None,
    glossary_notes=None,
    sibling_notes=None,
    post_replace_config=None,
    precompiled_glossary=None,
    system_prompt_override=None,
):
    if not texts:
        return [], None, 0
    if all(is_translation_skippable(t) for t in texts):
        return list(texts), None, 0
    messages = _build_batch_messages(
        texts,
        glossary_dict,
        custom_prompt=custom_prompt,
        output_language=output_language,
        context_texts=context_texts,
        glossary_notes=glossary_notes,
        sibling_notes=sibling_notes,
        precompiled_glossary=precompiled_glossary,
        system_prompt_override=system_prompt_override,
    )
    req_max_tokens = min(8192, max(1536, sum(len(str(t or "")) for t in texts) * 4))
    max_attempts = 3
    last_err = None
    last_exc = None
    partial_hits = {}
    retried_count = 0
    for attempt in range(max_attempts):
        if should_stop and should_stop():
            return texts, '已手動停止', retried_count
        try:
            response = await async_client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=0.3,
                max_tokens=req_max_tokens,
            )
            content = response.choices[0].message.content
            if not content or not str(content).strip():
                raise ValueError('模型回傳空白內容')
            by_idx, parse_err = _parse_batch_response_partial(content, texts)
            if parse_err:
                if by_idx and len(by_idx) < len(texts):
                    partial_hits = by_idx
                    last_err = parse_err
                    last_exc = ValueError(parse_err)
                    break
                raise ValueError(parse_err)
            parsed = [by_idx[i] for i in range(len(texts))]
            if post_replace_config is not None or normalize_output_language(output_language or "zh-HK") != "simplified" or any(texts):
                parsed = [
                    apply_default_traditional_rules(
                        tgt_t,
                        target_lang=output_language,
                        post_replace_config=post_replace_config,
                        source_text=src_t,
                    )
                    for src_t, tgt_t in zip(texts, parsed)
                ]
            return parsed, None, retried_count
        except Exception as e:
            last_exc = e
            last_err = str(e)
            is_val = isinstance(e, ValueError)
            # On ValueError (count mismatch/duplicate), retry briefly before halving or dropping context
            max_for_err = 1 if is_val else (max_attempts - 1)
            if attempt < max_for_err and (_is_retryable_exc(e) or is_val):
                retried_count += 1
                wait_s = 0.2 if is_val else min(15.0, (2 ** attempt) * 0.5 + random.uniform(0.05, 0.35))
                await asyncio.sleep(wait_s)
                continue
            break

    # Targeted missing-line retry: keep every matched JSONLINE sentence & only re-translate dropped indices!
    if partial_hits and len(partial_hits) < len(texts) and not (should_stop and should_stop()):
        missing_idxs = [i for i in range(len(texts)) if i not in partial_hits]
        missing_texts = [texts[i] for i in missing_idxs]
        miss_res, miss_err, miss_ret = await _translate_batch_async_with_status(
            async_client, model, missing_texts, glossary_dict,
            custom_prompt=custom_prompt, should_stop=should_stop,
            output_language=output_language, context_texts=None,
            glossary_notes=glossary_notes, sibling_notes=sibling_notes,
            post_replace_config=post_replace_config,
            precompiled_glossary=precompiled_glossary,
            system_prompt_override=system_prompt_override,
        )
        merged = []
        miss_map = {idx: val for idx, val in zip(missing_idxs, miss_res)}
        apply_rules = (post_replace_config is not None or normalize_output_language(output_language or "zh-HK") != "simplified" or any(texts))
        for i, src_t in enumerate(texts):
            if i in partial_hits:
                tgt_t = partial_hits[i]
                if apply_rules:
                    tgt_t = apply_default_traditional_rules(
                        tgt_t, target_lang=output_language, post_replace_config=post_replace_config, source_text=src_t
                    )
                merged.append(tgt_t)
            else:
                merged.append(miss_map.get(i, src_t))
        return merged, miss_err, retried_count + 1 + miss_ret

    # Recursive halving split-and-retry on alignment/parse/duplicate errors so paragraphs NEVER shift
    if isinstance(last_exc, ValueError) and len(texts) > 1 and not (should_stop and should_stop()):
        mid = len(texts) // 2
        left_res, left_err, left_ret = await _translate_batch_async_with_status(
            async_client, model, texts[:mid], glossary_dict,
            custom_prompt=custom_prompt, should_stop=should_stop,
            output_language=output_language, context_texts=context_texts,
            glossary_notes=glossary_notes, sibling_notes=sibling_notes,
            post_replace_config=post_replace_config,
            precompiled_glossary=precompiled_glossary,
            system_prompt_override=system_prompt_override,
        )
        right_ctx = texts[max(0, mid - 2):mid] if context_texts else None
        right_res, right_err, right_ret = await _translate_batch_async_with_status(
            async_client, model, texts[mid:], glossary_dict,
            custom_prompt=custom_prompt, should_stop=should_stop,
            output_language=output_language, context_texts=right_ctx,
            glossary_notes=glossary_notes, sibling_notes=sibling_notes,
            post_replace_config=post_replace_config,
            precompiled_glossary=precompiled_glossary,
            system_prompt_override=system_prompt_override,
        )
        comb_err = '; '.join(x for x in (left_err, right_err) if x) or None
        return left_res + right_res, comb_err, retried_count + 1 + left_ret + right_ret

    # If a 1-item batch failed with count mismatch because [Context] leaked into the output array, retry without context
    if isinstance(last_exc, ValueError) and len(texts) == 1 and context_texts and not (should_stop and should_stop()):
        solo_res, solo_err, solo_ret = await _translate_batch_async_with_status(
            async_client, model, texts, glossary_dict,
            custom_prompt=custom_prompt, should_stop=should_stop,
            output_language=output_language, context_texts=None,
            glossary_notes=glossary_notes, sibling_notes=sibling_notes,
            post_replace_config=post_replace_config,
            precompiled_glossary=precompiled_glossary,
            system_prompt_override=system_prompt_override,
        )
        return solo_res, solo_err, retried_count + 1 + solo_ret

    print(f"Translation batch failed: {last_err}")
    return texts, (last_err or '翻譯失敗'), retried_count


async def _translate_batch_async(async_client, model, texts, glossary_dict, custom_prompt="", should_stop=None):
    translated, _, _ = await _translate_batch_async_with_status(
        async_client, model, texts, glossary_dict, custom_prompt=custom_prompt, should_stop=should_stop
    )
    return translated


def _translate_batch_with_status(
    client,
    model,
    texts,
    glossary_dict,
    custom_prompt="",
    should_stop=None,
    output_language="zh-HK",
    context_texts=None,
    glossary_notes=None,
    sibling_notes=None,
    post_replace_config=None,
):
    """
    Translate a batch of text with exponential backoff + jitter and recursive halving on alignment mismatch.
    """
    if not texts:
        return [], None, 0
    if all(is_translation_skippable(t) for t in texts):
        return list(texts), None, 0
    messages = _build_batch_messages(
        texts,
        glossary_dict,
        custom_prompt=custom_prompt,
        output_language=output_language,
        context_texts=context_texts,
        glossary_notes=glossary_notes,
        sibling_notes=sibling_notes,
    )
    max_attempts = 4
    last_err = None
    last_exc = None
    retried_count = 0
    for attempt in range(max_attempts):
        if should_stop and should_stop():
            return texts, '已手動停止', retried_count
        try:
            response = client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=0.3,
                max_tokens=8192
            )
            content = response.choices[0].message.content
            if not content or not str(content).strip():
                raise ValueError('模型回傳空白內容')
            parsed = _parse_batch_response(content, texts)
            if post_replace_config is not None or normalize_output_language(output_language or "zh-HK") != "simplified" or any(texts):
                parsed = [
                    apply_default_traditional_rules(
                        tgt_t,
                        target_lang=output_language,
                        post_replace_config=post_replace_config,
                        source_text=src_t,
                    )
                    for src_t, tgt_t in zip(texts, parsed)
                ]
            return parsed, None, retried_count
        except Exception as e:
            last_exc = e
            last_err = str(e)
            is_val = isinstance(e, ValueError)
            max_for_err = 1 if is_val else (max_attempts - 1)
            if attempt < max_for_err and (_is_retryable_exc(e) or is_val):
                retried_count += 1
                wait_s = 0.25 if is_val else min(30.0, (2 ** attempt) * 0.6 + random.uniform(0.05, 0.5))
                time.sleep(wait_s)
                continue
            break

    if isinstance(last_exc, ValueError) and len(texts) > 1 and not (should_stop and should_stop()):
        mid = len(texts) // 2
        left_res, left_err, left_ret = _translate_batch_with_status(
            client, model, texts[:mid], glossary_dict,
            custom_prompt=custom_prompt, should_stop=should_stop,
            output_language=output_language, context_texts=context_texts,
            glossary_notes=glossary_notes, sibling_notes=sibling_notes,
            post_replace_config=post_replace_config,
        )
        right_ctx = texts[max(0, mid - 2):mid] if context_texts else None
        right_res, right_err, right_ret = _translate_batch_with_status(
            client, model, texts[mid:], glossary_dict,
            custom_prompt=custom_prompt, should_stop=should_stop,
            output_language=output_language, context_texts=right_ctx,
            glossary_notes=glossary_notes, sibling_notes=sibling_notes,
            post_replace_config=post_replace_config,
        )
        comb_err = '; '.join(x for x in (left_err, right_err) if x) or None
        return left_res + right_res, comb_err, retried_count + 1 + left_ret + right_ret

    if isinstance(last_exc, ValueError) and len(texts) == 1 and context_texts and not (should_stop and should_stop()):
        solo_res, solo_err, solo_ret = _translate_batch_with_status(
            client, model, texts, glossary_dict,
            custom_prompt=custom_prompt, should_stop=should_stop,
            output_language=output_language, context_texts=None,
            glossary_notes=glossary_notes, sibling_notes=sibling_notes,
            post_replace_config=post_replace_config,
        )
        return solo_res, solo_err, retried_count + 1 + solo_ret

    print(f"Translation batch failed: {last_err}")
    return texts, (last_err or '翻譯失敗'), retried_count


def translate_batch(client, model, texts, glossary_dict, custom_prompt="", should_stop=None):
    """
    Translate a batch of text with exponential backoff + jitter on transient 429/5xx/timeout errors.
    """
    translated, _, _ = _translate_batch_with_status(
        client, model, texts, glossary_dict, custom_prompt=custom_prompt, should_stop=should_stop
    )
    return translated


if __name__ == '__main__':
    # Test
    import sys
    if len(sys.argv) > 1:
        epub_path = sys.argv[1]
        api_key = os.getenv('DEEPSEEK_API_KEY', '')

        if not api_key:
            print("請設置 DEEPSEEK_API_KEY 環境變量")
            sys.exit(1)

        def progress_callback(prog):
            print(f"{prog['message']} - {prog['percent']}%")

        result = translate_epub_streaming(epub_path, [], api_key, callback=progress_callback)
        print(f"翻譯完成：{result}")
