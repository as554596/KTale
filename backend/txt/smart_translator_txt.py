# -*- coding: utf-8 -*-
"""
TXT Smart Translator - Wrapper function with integrated quality detection
"""

from txt_translator import TxtTranslator
from smart_translator import SmartTranslator, build_quality_report_v2
import httpx
import openai
import os
from urllib.parse import urlparse


def _normalize_base_url(base_url):
    return (base_url or "https://api.deepseek.com").strip().rstrip("/")


def _is_openrouter_url(base_url):
    try:
        host = (urlparse(_normalize_base_url(base_url)).hostname or "").lower()
    except Exception:
        return False
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def _clamp_workers(max_workers):
    try:
        val = int(max_workers or 10)
    except (TypeError, ValueError):
        val = 10
    return max(1, val)


def _build_pooled_http_client(concurrency):
    workers = _clamp_workers(concurrency)
    limits = httpx.Limits(
        max_connections=max(workers + 4, 20),
        max_keepalive_connections=max(workers, 16),
    )
    return httpx.Client(limits=limits, timeout=httpx.Timeout(120.0, connect=15.0))


def translate_txt_smart(txt_path, glossary, api_key, callback=None,
                       base_url="https://api.deepseek.com",
                       model="deepseek-chat",
                       batch_size=15,
                       custom_prompt="",
                       project_id=None,
                       user_uid=None,
                       db_path=None,
                       should_stop=None,
                       initial_results=None,
                       checkpoint_out=None,
                       max_workers=10,
                       max_batch_chars=None,
                       target_lang="zh-HK",
                       output_language=None,
                       post_replace_config=None):
    """
    Translate TXT using the smart translator (with quality detection and automatic retry)

    Args:
        txt_path: Source TXT path
        glossary: Glossary List[dict]
        api_key: API key
        callback: Progress callback function
        base_url: API endpoint URL
        model: Model name
        batch_size: Batch size
        custom_prompt: Custom translation prompt

    Returns:
        (output_path, stats)
    """
    # Reuse shared pooled HTTP client cleanly (only allocate fallback pool if needed)
    workers = _clamp_workers(max_workers)
    http_client = None
    normalized_url = _normalize_base_url(base_url)
    client = None
    try:
        from app_state import _build_openai_client
        client = _build_openai_client(api_key, normalized_url, max_concurrency=workers)
    except Exception:
        http_client = _build_pooled_http_client(workers)
        client_kwargs = {
            "api_key": api_key,
            "base_url": normalized_url,
            "http_client": http_client,
            "max_retries": 0,
        }
        if _is_openrouter_url(normalized_url):
            client_kwargs["default_headers"] = {
                "HTTP-Referer": os.environ.get("OPENROUTER_REFERER", "http://localhost:5000"),
                "X-Title": "KTale",
            }
        try:
            client = openai.OpenAI(**client_kwargs)
        except TypeError:
            client_kwargs.pop("max_retries", None)
            try:
                client = openai.OpenAI(**client_kwargs)
            except TypeError:
                client_kwargs.pop("http_client", None)
                client = openai.OpenAI(**client_kwargs)

    # Build compact glossary dictionary + optional non-empty notes
    glossary_dict = {term['src']: term['dst'] for term in glossary if term.get('src') and term.get('dst')}
    glossary_notes = {}
    for term in glossary:
        src = term.get('src')
        note = (term.get('notes') or term.get('info') or '').strip()
        if src and note:
            glossary_notes[src] = note

    try:
        # Extract paragraphs
        txt_translator = TxtTranslator()
        paragraphs = txt_translator.extract_paragraphs(txt_path)

        if len(paragraphs) == 0:
            raise Exception("TXT 文件中沒有找到有效段落")

        if post_replace_config is None and user_uid:
            from language.traditional_converter import resolve_post_replace_config
            post_replace_config = resolve_post_replace_config(user_uid=user_uid)

        async_creds = (
            (api_key, normalized_url)
            if (workers > 1 and str(getattr(openai.OpenAI, "__module__", "") or "").startswith("openai"))
            else None
        )

        # Use the smart translator
        smart_translator = SmartTranslator(
            client=client,
            model=model,
            glossary_dict=glossary_dict,
            glossary_notes=glossary_notes,
            chunk_size=batch_size,
            context_lines=3,
            source_lang="ko",  # Assume Korean
            target_lang=target_lang or "zh-HK",
            output_language=output_language,
            custom_prompt=custom_prompt,
            max_workers=workers,
            max_batch_chars=max_batch_chars,
            async_creds=async_creds,
            post_replace_config=post_replace_config,
        )

        # Translate (with optional SQLite + in-memory checkpoint & resume)
        translated_paragraphs = smart_translator.translate_paragraphs(
            paragraphs,
            callback,
            project_id=project_id,
            user_uid=user_uid,
            chapter_idx=0,
            db_path=db_path,
            should_stop=should_stop,
            initial_results=initial_results,
            checkpoint_out=checkpoint_out,
        )

        # Get statistics
        stats = smart_translator.get_stats()
        stats['stopped'] = bool(smart_translator.stopped)

        # Generate output file name
        output_path = txt_path.replace('.txt', '_translated_smart.txt')

        if translated_paragraphs:
            # Write back to file (preserves completed chunks even when stopped)
            txt_translator.write_translated(translated_paragraphs, output_path)

            # Save quality report (for missed-translation review)
            quality_report_path = txt_path.replace('.txt', '_quality_report.json')
            save_quality_report(
                translated_paragraphs,
                quality_report_path,
                stats,
                glossary=glossary_dict,
                output_file=output_path,
            )
            return output_path, stats

        return None, stats
    finally:
        if http_client is not None:
            try:
                http_client.close()
            except Exception:
                pass


def save_quality_report(translated_paragraphs, report_path, stats, glossary=None, output_file=""):
    """
    Save report_version=2 quality report JSON (with categorized issue_types and calibrated scores).
    """
    import json

    report = build_quality_report_v2(
        translated_paragraphs,
        file_type="txt",
        output_file=output_file,
        stats=stats,
        glossary=glossary,
        rescore=True,
    )

    with open(report_path, 'w', encoding='utf-8') as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(f"✅ 質量報告已保存: {report_path}")
    print(f"   低質量段落: {report['summary']['problem_count']} / {len(translated_paragraphs)}")

    return report_path


if __name__ == "__main__":
    print("✅ SmartTranslator for TXT 已就緒")
