"""
TXT file translation support
Supports translation of plain text novels
"""
import os
import re


class TxtTranslator:
    """TXT file translator"""

    def __init__(self):
        self.paragraphs = []

    def extract_paragraphs(self, txt_path, encoding='utf-8'):
        """
        Extract paragraphs from a TXT file

        Args:
            txt_path: TXT file path
            encoding: File encoding (default utf-8)

        Returns:
            List[dict]: List of paragraphs
        """
        paragraphs = []

        try:
            # Try different encodings
            encodings = [encoding, 'utf-8', 'utf-8-sig', 'gbk', 'big5']
            content = None

            for enc in encodings:
                try:
                    with open(txt_path, 'r', encoding=enc) as f:
                        content = f.read()
                    break
                except (UnicodeDecodeError, LookupError):
                    continue

            if content is None:
                raise Exception("無法解碼文件，請檢查編碼")

            # Split into paragraphs (separated by blank lines)
            raw_paragraphs = re.split(r'\n\s*\n', content)

            for index, para in enumerate(raw_paragraphs):
                para = para.strip()
                if not para:
                    continue

                # Filter out lines that are pure symbols
                if re.match(r'^[=\-*#\s]+$', para):
                    continue

                paragraphs.append({
                    'text': para,
                    'index': index,
                    'original': para  # Keep original text for verification
                })

            self.paragraphs = paragraphs
            return paragraphs

        except Exception as e:
            raise Exception(f"讀取 TXT 失敗: {e}")

    def write_translated(self, paragraphs, output_path, encoding='utf-8'):
        """
        Write translated paragraphs back to a TXT file

        Args:
            paragraphs: List of translated paragraphs [{index, text, original}]
            output_path: Output file path
            encoding: File encoding
        """
        # Sort by index
        sorted_paragraphs = sorted(paragraphs, key=lambda x: x['index'])

        # Join into text (paragraphs separated by double newline)
        content = '\n\n'.join(p['text'] for p in sorted_paragraphs)

        # Write to file
        with open(output_path, 'w', encoding=encoding) as f:
            f.write(content)

    def translate_txt(self, txt_path, client, model, glossary_dict, batch_size=10, custom_prompt="", callback=None,
                      max_workers=10, should_stop=None):
        """
        Translate an entire TXT file concurrently using pooled HTTP connections.
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed
        import threading
        from translator import _translate_batch_with_status

        paragraphs = self.extract_paragraphs(txt_path)
        total = len(paragraphs)

        if total == 0:
            raise Exception("TXT 文件中沒有找到有效段落")

        step = max(1, int(batch_size or 10))
        batches = [
            (bi, paragraphs[i:i + step])
            for bi, i in enumerate(range(0, total, step))
        ]
        try:
            workers = max(1, min(int(max_workers or 10), 900))
        except (TypeError, ValueError):
            workers = 10

        batch_results = {}
        progress_lock = threading.Lock()
        done_count = 0
        stats_state = {'translated': 0, 'retried': 0, 'failed': 0, 'error_logs': []}

        def _process_batch(batch_idx, batch):
            nonlocal done_count
            if should_stop and should_stop():
                return batch_idx, [
                    {'index': p['index'], 'text': p['text'], 'original': p['original']}
                    for p in batch
                ]
            texts = [p['text'] for p in batch]
            try:
                translated_texts, batch_err, retried_cnt = _translate_batch_with_status(
                    client, model, texts, glossary_dict, custom_prompt, should_stop=should_stop
                )
                out_items = [
                    {'index': para['index'], 'text': trans_text, 'original': para['original']}
                    for para, trans_text in zip(batch, translated_texts)
                ]
            except Exception as e:
                print(f"Batch translation failed: {e}")
                batch_err = str(e)
                retried_cnt = 0
                out_items = [
                    {'index': para['index'], 'text': para['text'], 'original': para['original']}
                    for para in batch
                ]
            with progress_lock:
                done_count += len(out_items)
                cur = done_count
                stats_state['retried'] += retried_cnt
                if batch_err:
                    stats_state['failed'] += len(out_items)
                    if len(stats_state['error_logs']) < 200:
                        first_idx = batch[0]['index']
                        last_idx = batch[-1]['index']
                        stats_state['error_logs'].append({
                            'index': first_idx,
                            'label': f"段落 #{first_idx + 1}" if len(batch) == 1 else f"段落 #{first_idx + 1}–#{last_idx + 1} ({len(batch)} 段)",
                            'reason': batch_err,
                        })
                else:
                    stats_state['translated'] += len(out_items)
                stats_snapshot = {
                    'total_paragraphs': total,
                    'translated': stats_state['translated'],
                    'retried': stats_state['retried'],
                    'failed': stats_state['failed'],
                    'error_logs': list(stats_state['error_logs']),
                }
            if callback:
                callback({
                    'current': cur,
                    'total': total,
                    'percent': int((cur / total) * 100),
                    'message': f'翻譯中... ({cur}/{total})',
                    'stats': stats_snapshot,
                })
            return batch_idx, out_items

        if workers > 1 and len(batches) > 1:
            pool_size = min(workers, len(batches))
            with ThreadPoolExecutor(max_workers=pool_size) as executor:
                futures = [executor.submit(_process_batch, bi, b) for bi, b in batches]
                for fut in as_completed(futures):
                    bi, items = fut.result()
                    batch_results[bi] = items
        else:
            for bi, b in batches:
                if should_stop and should_stop():
                    batch_results[bi] = [
                        {'index': p['index'], 'text': p['text'], 'original': p['original']}
                        for p in b
                    ]
                    continue
                _, items = _process_batch(bi, b)
                batch_results[bi] = items

        translated_paragraphs = []
        for bi in sorted(range(len(batches))):
            translated_paragraphs.extend(batch_results.get(bi, []))

        output_path = txt_path.replace('.txt', '_translated.txt')
        self.write_translated(translated_paragraphs, output_path)
        return output_path


def translate_txt_streaming(txt_path, glossary, api_key, callback=None,
                            base_url="https://api.deepseek.com",
                            model="deepseek-chat",
                            batch_size=10,
                            custom_prompt="",
                            max_workers=10,
                            should_stop=None):
    """
    Stream-translate a TXT file (compatible with the EPUB translation interface)
    """
    try:
        workers = max(1, min(int(max_workers or 10), 900))
    except (TypeError, ValueError):
        workers = 10

    try:
        from app_state import _build_openai_client
        client = _build_openai_client(api_key, base_url, max_concurrency=workers)
    except Exception:
        import httpx
        import openai
        http_client = httpx.Client(
            limits=httpx.Limits(max_connections=max(workers + 32, 128), max_keepalive_connections=max(workers, 64)),
            timeout=httpx.Timeout(120.0, connect=15.0),
        )
        client = openai.OpenAI(api_key=api_key, base_url=base_url, http_client=http_client)

    glossary_dict = {term['src']: term['dst'] for term in glossary if term.get('dst')}

    translator = TxtTranslator()
    output_path = translator.translate_txt(
        txt_path,
        client,
        model,
        glossary_dict,
        batch_size=batch_size,
        custom_prompt=custom_prompt,
        callback=callback,
        max_workers=workers,
        should_stop=should_stop,
    )

    return output_path


if __name__ == '__main__':
    # Test code
    import sys
    import os

    if len(sys.argv) > 1:
        txt_path = sys.argv[1]
        api_key = os.getenv('DEEPSEEK_API_KEY', '')

        if not api_key:
            print("請設置 DEEPSEEK_API_KEY 環境變量")
            sys.exit(1)

        def progress_callback(prog):
            print(f"{prog['message']} - {prog['percent']}%")

        print(f"開始翻譯: {txt_path}")
        result = translate_txt_streaming(txt_path, [], api_key, callback=progress_callback)
        print(f"翻譯完成: {result}")
