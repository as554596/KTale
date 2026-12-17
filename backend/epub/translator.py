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


def _clamp_workers(val, default=3):
    try:
        n = int(val if val is not None else default)
    except (TypeError, ValueError):
        n = default
    return max(1, min(n, 900))


def _is_retryable_exc(exc):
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
                             ignore_cache=False):
    """
    Translate an EPUB file in a streaming fashion using high-concurrency async pooled HTTP I/O,
    with incremental SQLite/in-memory checkpointing and resume support.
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

        glossary_dict = {term['src']: term['dst'] for term in glossary if term.get('src') and term.get('dst')}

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
            node_with_seq = {**node, '_seq_idx': seq_idx}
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

        # Flatten pending batches across chapters
        step_size = max(1, int(batch_size or 10))
        work_batches = []
        for filename, p_nodes in pending_nodes_by_file.items():
            for batch_idx, start in enumerate(range(0, len(p_nodes), step_size)):
                work_batches.append((filename, batch_idx, p_nodes[start:start + step_size]))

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

        async def _run_async_batches():
            nonlocal processed_count
            try:
                from app_state import _build_async_openai_client
                async_client, http_client = _build_async_openai_client(api_key, base_url, max_concurrency=workers)
            except Exception:
                import httpx
                http_client = httpx.AsyncClient(
                    limits=httpx.Limits(max_connections=max(workers + 32, 128), max_keepalive_connections=max(workers, 64)),
                    timeout=httpx.Timeout(120.0, connect=15.0),
                )
                async_client = openai.AsyncOpenAI(api_key=api_key, base_url=base_url, http_client=http_client)

            sem = asyncio.Semaphore(workers)

            async def _run_one(filename, batch_idx, batch):
                nonlocal processed_count
                if should_stop and should_stop():
                    return
                async with sem:
                    if should_stop and should_stop():
                        return
                    texts = [node['text'] for node in batch]
                    translated_texts, batch_err, retried_cnt = await _translate_batch_async_with_status(
                        async_client, model, texts, glossary_dict, custom_prompt, should_stop=should_stop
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
                                'error_logs': list(stats_state['error_logs']),
                                'failed_nodes': list(stats_state['failed_nodes']),
                            },
                        })
                    if delay and delay > 0 and workers <= 5:
                        await asyncio.sleep(delay)

            try:
                if work_batches:
                    await asyncio.gather(*(_run_one(fn, bi, b) for fn, bi, b in work_batches))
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


def _build_batch_prompt(texts, glossary_dict, custom_prompt=""):
    import re
    glossary_str = ""
    if glossary_dict:
        batch_text = "\n".join(str(t or "") for t in (texts or []))
        batch_lower = batch_text.lower()
        matched_items = []
        for k, v in glossary_dict.items():
            if not k or not v:
                continue
            has_latin = bool(re.search(r"[A-Za-z]", str(k)))
            is_match = (str(k).lower() in batch_lower) if has_latin else (str(k) in batch_text)
            if is_match:
                matched_items.append(f"{k} -> {v}")
        if matched_items:
            glossary_str = "\n術語表：\n" + "\n".join(matched_items[:50])

    texts_json = json.dumps(texts, ensure_ascii=False)
    base_prompt = f"""請將以下韓文文本翻譯成繁體中文。

{glossary_str}

翻譯要求：
1. 保持原文的語氣和風格
2. 優先使用術語表中的翻譯
3. 保留段落結構
4. 自然流暢的中文表達"""

    full_prompt = f"{custom_prompt}\n\n{base_prompt}" if custom_prompt else base_prompt
    full_prompt += f"""

待翻譯文本（JSON 格式）：
{texts_json}

請嚴格返回 JSON 格式的翻譯結果（與輸入順序一致）：
["翻譯1", "翻譯2", ...]"""
    return full_prompt


def _parse_batch_response(content, texts):
    content = (content or "").strip()
    if content.startswith('```'):
        content = content.split('```')[1]
        if content.startswith('json'):
            content = content[4:]
    content = content.strip()
    translated = json.loads(content)
    if len(translated) != len(texts):
        print(f"Warning: translation count mismatch ({len(translated)} != {len(texts)})")
        while len(translated) < len(texts):
            translated.append(texts[len(translated)])
        translated = translated[:len(texts)]
    return translated


async def _translate_batch_async_with_status(async_client, model, texts, glossary_dict, custom_prompt="", should_stop=None):
    if not texts:
        return [], None, 0
    full_prompt = _build_batch_prompt(texts, glossary_dict, custom_prompt)
    max_attempts = 4
    last_err = None
    retried_count = 0
    for attempt in range(max_attempts):
        if should_stop and should_stop():
            return texts, '已手動停止', retried_count
        try:
            response = await async_client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": full_prompt}],
                temperature=0.3,
                max_tokens=8192
            )
            content = response.choices[0].message.content
            if not content or not str(content).strip():
                raise ValueError('模型回傳空白內容')
            return _parse_batch_response(content, texts), None, retried_count
        except Exception as e:
            last_err = str(e)
            if attempt < max_attempts - 1 and (_is_retryable_exc(e) or isinstance(e, ValueError)):
                retried_count += 1
                wait_s = min(30.0, (2 ** attempt) * 0.6 + random.uniform(0.05, 0.5))
                await asyncio.sleep(wait_s)
                continue
            print(f"Translation batch failed: {e}")
            return texts, last_err, retried_count
    return texts, (last_err or '翻譯失敗'), retried_count


async def _translate_batch_async(async_client, model, texts, glossary_dict, custom_prompt="", should_stop=None):
    translated, _, _ = await _translate_batch_async_with_status(
        async_client, model, texts, glossary_dict, custom_prompt=custom_prompt, should_stop=should_stop
    )
    return translated


def _translate_batch_with_status(client, model, texts, glossary_dict, custom_prompt="", should_stop=None):
    """
    Translate a batch of text with exponential backoff + jitter and return (texts, error_or_None, retried_count).
    """
    if not texts:
        return [], None, 0
    full_prompt = _build_batch_prompt(texts, glossary_dict, custom_prompt)
    max_attempts = 4
    last_err = None
    retried_count = 0
    for attempt in range(max_attempts):
        if should_stop and should_stop():
            return texts, '已手動停止', retried_count
        try:
            response = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": full_prompt}],
                temperature=0.3,
                max_tokens=8192
            )
            content = response.choices[0].message.content
            if not content or not str(content).strip():
                raise ValueError('模型回傳空白內容')
            return _parse_batch_response(content, texts), None, retried_count
        except Exception as e:
            last_err = str(e)
            if attempt < max_attempts - 1 and (_is_retryable_exc(e) or isinstance(e, ValueError)):
                retried_count += 1
                wait_s = min(30.0, (2 ** attempt) * 0.6 + random.uniform(0.05, 0.5))
                time.sleep(wait_s)
                continue
            print(f"Translation batch failed: {e}")
            return texts, last_err, retried_count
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
