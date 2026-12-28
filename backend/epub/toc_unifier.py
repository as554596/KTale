# -*- coding: utf-8 -*-
"""
TOC & book-title untranslated/inconsistency detector + 1-call AI template unifier.

Handles both:
1. Auditing EPUB / chapter lists for untranslated Korean/Japanese TOC headings or
   book titles (`<dc:title>`, `toc.ncx`, `nav.xhtml`) and inconsistent title prefixes
   or punctuation glitches (e.g., `百老匯藍調。74` vs `브로드웨이 블루스. 78`).
2. One-call template-compressed AI unification (sending unique `{N}` templates + book
   title + glossary instead of hundreds of redundant lines) with deterministic fallback
   from majority translated prefix / chapter body heading.
3. Lossless in-place EPUB metadata & TOC (`content.opf`, `toc.ncx`, `nav.xhtml`) rewrite
   preserving 100% of body XHTML, CSS, fonts, images, and `mimetype` `ZIP_STORED`.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from urllib.parse import unquote
from bs4 import BeautifulSoup

from epub.epub_merger import _find_archive_entry, _local_name, _resolve_epub_href

_HANGUL_KANA_RE = re.compile(
    r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f\u3040-\u309f\u30a0-\u30ff]"
)
_CHAPTER_NUM_TEMPLATE_RE = re.compile(
    r"^(?P<prefix>.+?)(?P<sep>[.\s。·:：\-~—]+)(?P<num>\d+(?:-\d+)?(?:\s*(?:화|회|장|권|부|편|章|回|話|卷|集))?)(?P<tail>(?:\s*[\(（\[].*?[\)）\]])?)$"
)
_PERIOD_BEFORE_NUM_RE = re.compile(r"。\s*(?=\d)")
_STANDALONE_SECTION_RE = re.compile(
    r"^(?:序章|序幕|楔子|引子|前言|序言|簡介|尾聲|終章|後記|番外|外傳|프롤로그|에필로그|작가의\s*말|외전|prologue|epilogue)",
    re.I,
)
_KO_UNIT_TO_ZH = {
    "화": "話",
    "회": "回",
    "장": "章",
    "권": "卷",
    "부": "部",
    "편": "篇",
}


def has_source_script(text: str) -> bool:
    """Return True if string still contains Korean Hangul or Japanese Kana."""
    return bool(_HANGUL_KANA_RE.search(str(text or "")))


def _normalize_clean_punct(text: str) -> str:
    """Fix awkward Chinese fullwidth period directly before digits (e.g. `書名。74` -> `書名. 74`)."""
    out = _PERIOD_BEFORE_NUM_RE.sub(". ", str(text or "").strip())
    return re.sub(r"\s{2,}", " ", out).strip()


def _decompose_chapter_title(raw_title: str) -> Dict[str, str]:
    """Split `<series prefix><sep><chapter number><tail>` into a reusable `{N}` template."""
    title = str(raw_title or "").strip()
    m = _CHAPTER_NUM_TEMPLATE_RE.match(title)
    if m and not _STANDALONE_SECTION_RE.match(title):
        prefix = m.group("prefix").strip()
        sep = m.group("sep")
        num = m.group("num").strip()
        tail = m.group("tail") or ""
        # Normalize Korean chapter unit suffix in the captured number when building replacement token
        num_zh = re.sub(
            r"(\d+)\s*([화회장권부편])$",
            lambda u: f"{u.group(1)} {_KO_UNIT_TO_ZH.get(u.group(2), u.group(2))}",
            num,
        )
        # Keep sep compact (convert ugly `。` into `. ` in template key normalization display, keep raw template)
        raw_tpl = f"{prefix}{sep}{{N}}{tail}"
        return {
            "prefix": prefix,
            "sep": sep,
            "num": num,
            "num_zh": num_zh,
            "tail": tail,
            "template": raw_tpl,
        }
    return {
        "prefix": "",
        "sep": "",
        "num": "",
        "num_zh": "",
        "tail": "",
        "template": title,
    }


def _apply_template_with_number(template: str, num_zh: str) -> str:
    """Instantiate a `{N}` template with normalized number token and clean punctuation."""
    if "{N}" in template and num_zh:
        filled = template.replace("{N}", num_zh)
    else:
        filled = template
    return _normalize_clean_punct(filled)


def audit_toc_and_title(
    book_title: str,
    chapters: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Detect untranslated book title, untranslated TOC chapter headings, and
    inconsistent TOC prefixes or fullwidth period glitches across chapters.
    """
    clean_book_title = str(book_title or "").strip()
    book_title_untranslated = has_source_script(clean_book_title)

    decomposed: List[Dict[str, str]] = []
    zh_prefix_counts: Counter = Counter()

    for ch in chapters or []:
        t = str((ch or {}).get("title") or "").strip()
        info = _decompose_chapter_title(t)
        decomposed.append(info)
        pref = info["prefix"]
        if pref and not has_source_script(pref) and not _STANDALONE_SECTION_RE.match(pref):
            zh_prefix_counts[re.sub(r"[.\s。·:：]+$", "", pref).strip()] += 1

    canonical_prefix = ""
    if zh_prefix_counts:
        top_pref, top_cnt = zh_prefix_counts.most_common(1)[0]
        if top_cnt >= 2 or len(zh_prefix_counts) == 1:
            canonical_prefix = top_pref
    elif clean_book_title and not book_title_untranslated:
        canonical_prefix = clean_book_title

    untranslated_indices: List[int] = []
    inconsistent_indices: List[int] = []
    details: List[Dict[str, Any]] = []

    for idx, ch in enumerate(chapters or []):
        t = str((ch or {}).get("title") or "").strip()
        if not t:
            continue
        info = decomposed[idx]
        if has_source_script(t):
            untranslated_indices.append(idx)
            if len(details) < 12:
                details.append({"index": idx, "title": t, "reason": "目錄名漏翻（含原文韓/日文）"})
            continue

        reasons: List[str] = []
        if _PERIOD_BEFORE_NUM_RE.search(t):
            reasons.append("標題與章號間誤用句號「。」")
        pref = re.sub(r"[.\s。·:：]+$", "", info["prefix"]).strip()
        if canonical_prefix and pref and pref != canonical_prefix and not _STANDALONE_SECTION_RE.match(pref):
            reasons.append(f"書名前綴與多數章節「{canonical_prefix}」不一致")
        if reasons:
            inconsistent_indices.append(idx)
            if len(details) < 12:
                details.append({"index": idx, "title": t, "reason": "；".join(reasons)})

    issue_indices = sorted(set(untranslated_indices) | set(inconsistent_indices))
    return {
        "book_title": clean_book_title,
        "book_title_untranslated": book_title_untranslated,
        "total_chapters": len(chapters or []),
        "untranslated_count": len(untranslated_indices),
        "inconsistent_count": len(inconsistent_indices),
        "issue_count": len(issue_indices),
        "untranslated_indices": untranslated_indices,
        "inconsistent_indices": inconsistent_indices,
        "issue_indices": issue_indices,
        "canonical_prefix": canonical_prefix,
        "has_issues": bool(book_title_untranslated or issue_indices),
        "details": details,
    }


def audit_epub_toc_file(epub_path: Union[str, Path]) -> Dict[str, Any]:
    """Run `audit_toc_and_title` directly on an EPUB file."""
    from epub.epub_builder import inspect_chapters_from_file

    info = inspect_chapters_from_file(epub_path)
    return audit_toc_and_title(info.get("title") or "", info.get("chapters") or [])


def _extract_json_object(raw_text: str) -> Dict[str, Any]:
    txt = str(raw_text or "").strip()
    txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.IGNORECASE | re.DOTALL).strip()
    m_fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", txt, flags=re.DOTALL | re.IGNORECASE)
    if m_fence:
        txt = m_fence.group(1)
    else:
        start = txt.find("{")
        end = txt.rfind("}")
        if start != -1 and end > start:
            txt = txt[start : end + 1]
    try:
        parsed = json.loads(txt)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def unify_toc_and_title_with_ai(
    book_title: str,
    chapters: Sequence[Dict[str, Any]],
    *,
    client: Any = None,
    model: str = "",
    glossary: Optional[Sequence[Dict[str, Any]]] = None,
    output_language: str = "zh-HK",
) -> Dict[str, Any]:
    """
    Translate untranslated book title & TOC headings and unify naming/punctuation style across all chapters.
    Uses `{N}` template deduplication so a 500-chapter book only costs one small ~200-token AI call.
    """
    from language.traditional_converter import get_language_prompt_guidance, normalize_output_language

    clean_book_title = str(book_title or "").strip()
    norm_lang = normalize_output_language(output_language or "zh-HK")
    is_simplified = norm_lang == "simplified"
    target_label = "簡體中文" if is_simplified else ("香港繁體中文書面語" if norm_lang == "zh-HK" else "繁體中文")

    ch_list = [dict(c) for c in (chapters or [])]
    decomposed = [_decompose_chapter_title(str(c.get("title") or "")) for c in ch_list]

    # Collect unique templates (max ~60 to keep prompt tiny) + optional translated body preview hint
    template_samples: Dict[str, str] = {}
    ordered_templates: List[str] = []
    for ch, dec in zip(ch_list, decomposed):
        tpl = dec["template"]
        if not tpl:
            continue
        if tpl not in template_samples:
            template_samples[tpl] = str(ch.get("preview") or "")[:90]
            ordered_templates.append(tpl)

    # Match relevant glossary hints if available
    combined_src = clean_book_title + "\n" + "\n".join(ordered_templates[:40])
    glossary_hints: List[str] = []
    for g_row in (glossary or []):
        if isinstance(g_row, dict):
            src = str(g_row.get("src") or "").strip()
            dst = str(g_row.get("dst") or "").strip()
            if src and dst and (src in combined_src or len(glossary_hints) < 12):
                glossary_hints.append(f"{src} -> {dst}")
        if len(glossary_hints) >= 25:
            break

    ai_book_title = ""
    ai_template_map: Dict[str, str] = {}

    if client and model and (clean_book_title or ordered_templates):
        sys_prompt = (
            f"你是專業輕小說／網路小說出版編輯。請將書名與目錄章節標題翻譯並統一為一致的{target_label}格式。\n"
            f"{get_language_prompt_guidance(norm_lang, scope='translate')}\n"
            "規則：\n"
            "1. 若輸入包含韓文／日文（含書名與漏翻目錄），務必完整翻成自然一致的中文譯名，不可保留韓文或日文。\n"
            "2. 所有同系列的章節前綴必須與最終書名／多數譯名完全統一（例如不要有的章用「百老滙」、有的用「百老匯」或留韓文）。\n"
            "3. 模板中的佔位符 `{N}` 必須原封不動保留在章節編號位置；書名與數字之間請用空白或半形點 `. ` 分隔（例如 `書名. {N}` 或 `書名 {N}`），嚴禁出現 `書名。{N}` 這種句號。\n"
            "4. 只輸出嚴格合法的 JSON 物件，格式：\n"
            '{"book_title": "統一後書名", "chapter_templates": {"原模板": "統一後模板"}}'
        )
        chunk_size = 70
        chunks_to_send = [
            ordered_templates[i : i + chunk_size]
            for i in range(0, len(ordered_templates), chunk_size)
        ] or [[]]
        for ch_idx_batch, tpl_batch in enumerate(chunks_to_send):
            items_payload = [
                {"template": tpl, **({"body_hint": template_samples[tpl]} if template_samples.get(tpl) else {})}
                for tpl in tpl_batch
            ]
            user_payload: Dict[str, Any] = {
                "book_title": ai_book_title or clean_book_title,
                "chapter_templates": items_payload,
            }
            if glossary_hints and ch_idx_batch == 0:
                user_payload["glossary"] = glossary_hints

            try:
                resp = client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
                    ],
                    temperature=0.1,
                    max_tokens=2048,
                )
                parsed = _extract_json_object(resp.choices[0].message.content or "")
                if not ai_book_title and isinstance(parsed.get("book_title"), str):
                    ai_book_title = parsed["book_title"].strip()
                raw_map = parsed.get("chapter_templates")
                if isinstance(raw_map, dict):
                    for k, v in raw_map.items():
                        if isinstance(k, str) and isinstance(v, str) and v.strip():
                            ai_template_map[k] = v.strip()
            except Exception:
                pass

    # Compute deterministic fallback canonical Chinese prefix when AI isn't used or missed any entries
    pre_audit = audit_toc_and_title(clean_book_title, ch_list)
    fallback_prefix = ""
    if ai_book_title and not has_source_script(ai_book_title):
        fallback_prefix = ai_book_title
    elif pre_audit.get("canonical_prefix"):
        fallback_prefix = pre_audit["canonical_prefix"]
    elif not has_source_script(clean_book_title):
        fallback_prefix = clean_book_title
    else:
        # Check whether translated body previews already show `<zh_prefix>[.。\s]+<digits>`
        body_prefixes: Counter = Counter()
        for ch, dec in zip(ch_list, decomposed):
            prev = str(ch.get("preview") or "").strip()
            first_seg = prev.split(" / ")[0].strip() if prev else ""
            if first_seg and not has_source_script(first_seg):
                p_dec = _decompose_chapter_title(first_seg)
                if p_dec["prefix"] and not has_source_script(p_dec["prefix"]):
                    body_prefixes[re.sub(r"[.\s。·:：]+$", "", p_dec["prefix"]).strip()] += 1
        if body_prefixes:
            fallback_prefix = body_prefixes.most_common(1)[0][0]

    # Pick dominant separator format among AI outputs (default `. ` if original used `.`, else space)
    sep_style = ". "
    for v in ai_template_map.values():
        if "{N}" in v and not v.endswith(". {N}"):
            if ". {N}" in v:
                sep_style = ". "
                break
            if " {N}" in v:
                sep_style = " "
                break

    final_book_title = ai_book_title if (ai_book_title and not has_source_script(ai_book_title)) else (
        clean_book_title if not has_source_script(clean_book_title) else (fallback_prefix or clean_book_title)
    )
    final_book_title = _normalize_clean_punct(final_book_title)

    changed_count = 0
    for idx, ch in enumerate(ch_list):
        orig_t = str(ch.get("title") or "").strip()
        dec = decomposed[idx]
        tpl = dec["template"]

        new_t = orig_t
        mapped_tpl = ai_template_map.get(tpl)
        if mapped_tpl and not has_source_script(mapped_tpl):
            new_t = _apply_template_with_number(mapped_tpl, dec["num_zh"] or dec["num"])
        elif dec["num"] and (has_source_script(orig_t) or _PERIOD_BEFORE_NUM_RE.search(orig_t) or fallback_prefix):
            if has_source_script(orig_t) and fallback_prefix:
                new_t = _normalize_clean_punct(f"{fallback_prefix}{sep_style}{dec['num_zh']}{dec['tail']}")
            elif _PERIOD_BEFORE_NUM_RE.search(orig_t):
                # Fix `百老匯藍調。74` -> unified prefix or clean `. `
                pref = fallback_prefix or re.sub(r"[.\s。·:：]+$", "", dec["prefix"]).strip()
                new_t = _normalize_clean_punct(f"{pref}{sep_style}{dec['num_zh']}{dec['tail']}")
            elif fallback_prefix and dec["prefix"] and not _STANDALONE_SECTION_RE.match(dec["prefix"]):
                cur_pref = re.sub(r"[.\s。·:：]+$", "", dec["prefix"]).strip()
                if pre_audit.get("canonical_prefix") and cur_pref != pre_audit["canonical_prefix"]:
                    new_t = _normalize_clean_punct(f"{fallback_prefix}{sep_style}{dec['num_zh']}{dec['tail']}")
                elif ai_book_title and cur_pref != final_book_title and cur_pref == pre_audit.get("canonical_prefix"):
                    new_t = _normalize_clean_punct(f"{final_book_title}{sep_style}{dec['num_zh']}{dec['tail']}")

        if new_t and new_t != orig_t:
            ch["title"] = new_t
            changed_count += 1

    post_audit = audit_toc_and_title(final_book_title, ch_list)
    return {
        "book_title": final_book_title,
        "book_title_changed": final_book_title != clean_book_title,
        "chapters": ch_list,
        "changed_count": changed_count,
        "toc_audit": post_audit,
    }


def rewrite_epub_toc_and_title_inplace(
    epub_path: Union[str, Path],
    *,
    new_book_title: Optional[str] = None,
    new_author: Optional[str] = None,
    cover_bytes: Optional[bytes] = None,
    cover_filename: Optional[str] = None,
    chapter_title_by_href: Optional[Dict[str, str]] = None,
    chapter_titles_ordered: Optional[Sequence[str]] = None,
) -> int:
    """
    Update `<dc:title>`, `<dc:creator>`, cover image in OPF plus titles in `toc.ncx` and
    `nav.xhtml` inside an existing EPUB, leaving 100% of body XHTML, CSS, fonts, and
    `mimetype` `ZIP_STORED` untouched.
    """
    epub_p = Path(epub_path)
    if not epub_p.exists() or not zipfile.is_zipfile(epub_p):
        raise FileNotFoundError(f"EPUB 檔案不存在或格式無效: {epub_p}")

    href_map: Dict[str, str] = {}
    for k, v in (chapter_title_by_href or {}).items():
        val = str(v or "").strip()
        if not val:
            continue
        clean_k = str(k).split("#", 1)[0].lstrip("./")
        if clean_k:
            href_map[clean_k] = val
            href_map[unquote(clean_k)] = val
    ordered_titles = [str(x or "").strip() for x in (chapter_titles_ordered or [])]

    replacements: Dict[str, bytes] = {}
    skip_members: set = set()
    updates_made = 0

    with zipfile.ZipFile(epub_p, "r") as zin:
        names = zin.namelist()
        opf_path = ""
        if "META-INF/container.xml" in names:
            c_root = ET.fromstring(zin.read("META-INF/container.xml"))
            for elem in c_root.iter():
                if _local_name(elem.tag) == "rootfile" and elem.attrib.get("full-path"):
                    opf_path = elem.attrib["full-path"]
                    break
        if not opf_path:
            opf_path = next((n for n in names if n.lower().endswith(".opf")), "")

        opf_entry = _find_archive_entry(zin, opf_path) if opf_path else None
        nav_entry = ""
        ncx_entry = ""

        if opf_entry:
            opf_raw = zin.read(opf_entry).decode("utf-8", errors="replace")
            opf_changed = False
            opf_root = ET.fromstring(opf_raw)
            opf_dir = os.path.dirname(opf_entry).replace("\\", "/")

            cover_meta_id = ""
            for elem in opf_root.iter():
                ln = _local_name(elem.tag).lower()
                if ln == "meta" and (elem.attrib.get("name") or "").lower() == "cover" and elem.attrib.get("content"):
                    cover_meta_id = elem.attrib["content"]
                    break

            existing_cover_id = ""
            existing_cover_href = ""
            existing_cover_entry = ""
            for elem in opf_root.iter():
                if _local_name(elem.tag).lower() != "item":
                    continue
                iid = elem.attrib.get("id") or ""
                href = elem.attrib.get("href") or ""
                mtype = (elem.attrib.get("media-type") or "").lower()
                props = (elem.attrib.get("properties") or "").split()
                resolved = _resolve_epub_href(opf_dir, href)
                if "nav" in props and not nav_entry:
                    nav_entry = _find_archive_entry(zin, resolved) or ""
                if (mtype == "application/x-dtbncx+xml" or resolved.lower().endswith(".ncx")) and not ncx_entry:
                    ncx_entry = _find_archive_entry(zin, resolved) or ""
                if not existing_cover_entry and (("cover-image" in props) or (cover_meta_id and iid == cover_meta_id)):
                    existing_cover_id = iid
                    existing_cover_href = href
                    existing_cover_entry = _find_archive_entry(zin, resolved) or ""

            if new_book_title and str(new_book_title).strip():
                title_val = str(new_book_title).strip()
                escaped_title = (
                    title_val.replace("&", "&amp;")
                    .replace("<", "&lt;")
                    .replace(">", "&gt;")
                )
                new_opf, n_subs = re.subn(
                    r"(<(?:dc:)?title\b[^>]*>)(.*?)(</(?:dc:)?title>)",
                    lambda m: f"{m.group(1)}{escaped_title}{m.group(3)}",
                    opf_raw,
                    count=1,
                    flags=re.DOTALL | re.IGNORECASE,
                )
                if n_subs and new_opf != opf_raw:
                    opf_raw = new_opf
                    opf_changed = True
                    updates_made += 1

            if new_author is not None:
                author_val = str(new_author or "").strip()
                escaped_author = (
                    author_val.replace("&", "&amp;")
                    .replace("<", "&lt;")
                    .replace(">", "&gt;")
                )
                new_opf, n_subs = re.subn(
                    r"(<(?:dc:)?creator\b[^>]*>)(.*?)(</(?:dc:)?creator>)",
                    lambda m: f"{m.group(1)}{escaped_author}{m.group(3)}",
                    opf_raw,
                    count=1,
                    flags=re.DOTALL | re.IGNORECASE,
                )
                if n_subs and new_opf != opf_raw:
                    opf_raw = new_opf
                    opf_changed = True
                    updates_made += 1
                elif not n_subs and author_val:
                    new_opf, n_ins = re.subn(
                        r"(</(?:opf:)?metadata>)",
                        lambda m: f"  <dc:creator>{escaped_author}</dc:creator>\n{m.group(1)}",
                        opf_raw,
                        count=1,
                        flags=re.IGNORECASE,
                    )
                    if n_ins:
                        opf_raw = new_opf
                        opf_changed = True
                        updates_made += 1

            if cover_bytes:
                ext_mime_map = {
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".png": "image/png",
                    ".gif": "image/gif",
                    ".webp": "image/webp",
                    ".svg": "image/svg+xml",
                }
                cext = Path(cover_filename or "cover.jpg").suffix.lower()
                if cext not in ext_mime_map:
                    cext = ".jpg"
                cmime = ext_mime_map[cext]
                cov_rel = f"Images/cover{cext}"
                cov_zip = f"{opf_dir}/{cov_rel}".lstrip("/")

                if existing_cover_entry and existing_cover_entry != cov_zip:
                    skip_members.add(existing_cover_entry)
                replacements[cov_zip] = cover_bytes
                updates_made += 1

                if existing_cover_id:
                    def _replace_cover_item(m):
                        tag = m.group(0)
                        if not re.search(rf'\bid=["\']{re.escape(existing_cover_id)}["\']', tag):
                            return tag
                        return f'<item id="{existing_cover_id}" href="{cov_rel}" media-type="{cmime}" properties="cover-image"/>'
                    new_opf, n_item = re.subn(r"<item\b[^>]*/?>", _replace_cover_item, opf_raw)
                    if n_item and new_opf != opf_raw:
                        opf_raw = new_opf
                        opf_changed = True
                else:
                    if not cover_meta_id:
                        opf_raw, _ = re.subn(
                            r"(</(?:opf:)?metadata>)",
                            lambda m: f'  <meta name="cover" content="cover_img"/>\n{m.group(1)}',
                            opf_raw,
                            count=1,
                            flags=re.IGNORECASE,
                        )
                    opf_raw, n_man = re.subn(
                        r"(</(?:opf:)?manifest>)",
                        lambda m: f'  <item id="cover_img" href="{cov_rel}" media-type="{cmime}" properties="cover-image"/>\n{m.group(1)}',
                        opf_raw,
                        count=1,
                        flags=re.IGNORECASE,
                    )
                    if n_man:
                        opf_changed = True

                # Update cover.xhtml image reference if an existing cover page pointed to the old href
                if existing_cover_href and existing_cover_href != cov_rel:
                    old_base = posixpath.basename(existing_cover_href)
                    new_base = posixpath.basename(cov_rel)
                    if old_base and new_base and old_base != new_base:
                        for cname in names:
                            if cname.lower().endswith(("cover.xhtml", "cover.html")):
                                craw = zin.read(cname).decode("utf-8", errors="replace")
                                if old_base in craw:
                                    replacements[cname] = craw.replace(old_base, new_base).encode("utf-8")

            if opf_changed:
                replacements[opf_entry] = opf_raw.encode("utf-8")

        if not ncx_entry:
            ncx_entry = next((n for n in names if n.lower().endswith(".ncx")), "")

        if ncx_entry and (href_map or ordered_titles):
            ncx_raw = zin.read(ncx_entry).decode("utf-8", errors="replace")
            ncx_dir = os.path.dirname(ncx_entry).replace("\\", "/")
            soup = BeautifulSoup(ncx_raw, "xml")
            ncx_changed = False
            np_idx = 0
            matched_ncx_hrefs = set()
            max_play_order = 0
            for np in soup.find_all("navPoint"):
                try:
                    po = int(np.get("playOrder") or 0)
                    if po > max_play_order:
                        max_play_order = po
                except (TypeError, ValueError):
                    pass
                nav_label = np.find("navLabel")
                text_el = nav_label.find("text") if nav_label else None
                content_el = np.find("content")
                if not text_el:
                    continue
                target_title = ""
                resolved_src = ""
                if content_el and content_el.get("src"):
                    resolved_src = _resolve_epub_href(ncx_dir, content_el["src"].split("#", 1)[0]).lstrip("./")
                    target_title = href_map.get(resolved_src) or href_map.get(unquote(resolved_src), "")
                    if target_title:
                        matched_ncx_hrefs.add(resolved_src)
                        matched_ncx_hrefs.add(unquote(resolved_src))
                if not target_title and np_idx < len(ordered_titles):
                    target_title = ordered_titles[np_idx]
                np_idx += 1
                if target_title and (text_el.string or "") != target_title:
                    text_el.string = target_title
                    ncx_changed = True
                    updates_made += 1
            # Append any chapter from chapter_title_by_href that was absent from toc.ncx
            nav_map = soup.find("navMap")
            if nav_map and chapter_title_by_href:
                for raw_h, raw_t in chapter_title_by_href.items():
                    clean_h = str(raw_h or "").split("#", 1)[0].lstrip("./")
                    clean_t = str(raw_t or "").strip()
                    if not clean_h or not clean_t:
                        continue
                    if clean_h in matched_ncx_hrefs or unquote(clean_h) in matched_ncx_hrefs:
                        continue
                    max_play_order += 1
                    rel_src = posixpath.relpath(clean_h, ncx_dir or ".") if ncx_dir else clean_h
                    np_tag = soup.new_tag("navPoint", id=f"navPoint-{max_play_order}", playOrder=str(max_play_order))
                    nl_tag = soup.new_tag("navLabel")
                    tx_tag = soup.new_tag("text")
                    tx_tag.string = clean_t
                    nl_tag.append(tx_tag)
                    ct_tag = soup.new_tag("content", src=rel_src)
                    np_tag.append(nl_tag)
                    np_tag.append(ct_tag)
                    nav_map.append(np_tag)
                    matched_ncx_hrefs.add(clean_h)
                    ncx_changed = True
                    updates_made += 1
            if ncx_changed:
                replacements[ncx_entry] = str(soup).encode("utf-8")

        if nav_entry and (href_map or ordered_titles):
            nav_raw = zin.read(nav_entry).decode("utf-8", errors="replace")
            nav_dir = os.path.dirname(nav_entry).replace("\\", "/")
            soup = BeautifulSoup(nav_raw, "html.parser")
            nav_changed = False
            nav_el = None
            for cand in soup.find_all("nav"):
                epub_type = str(cand.get("epub:type") or cand.get("role") or "").lower()
                if "toc" in epub_type:
                    nav_el = cand
                    break
            if nav_el is None:
                nav_el = soup.find("nav") or soup
            a_idx = 0
            matched_nav_hrefs = set()
            for a_tag in nav_el.find_all("a"):
                href_raw = (a_tag.get("href") or "").split("#", 1)[0]
                target_title = ""
                if href_raw:
                    resolved_href = _resolve_epub_href(nav_dir, href_raw).lstrip("./")
                    target_title = href_map.get(resolved_href) or href_map.get(unquote(resolved_href), "")
                    if target_title:
                        matched_nav_hrefs.add(resolved_href)
                        matched_nav_hrefs.add(unquote(resolved_href))
                if not target_title and a_idx < len(ordered_titles):
                    target_title = ordered_titles[a_idx]
                a_idx += 1
                if target_title and a_tag.get_text(strip=True) != target_title:
                    a_tag.string = target_title
                    nav_changed = True
                    updates_made += 1
            # Append any chapter from chapter_title_by_href that was absent from nav.xhtml
            ol_el = nav_el.find("ol")
            if ol_el and chapter_title_by_href:
                for raw_h, raw_t in chapter_title_by_href.items():
                    clean_h = str(raw_h or "").split("#", 1)[0].lstrip("./")
                    clean_t = str(raw_t or "").strip()
                    if not clean_h or not clean_t:
                        continue
                    if clean_h in matched_nav_hrefs or unquote(clean_h) in matched_nav_hrefs:
                        continue
                    rel_href = posixpath.relpath(clean_h, nav_dir or ".") if nav_dir else clean_h
                    li_tag = soup.new_tag("li")
                    a_new = soup.new_tag("a", href=rel_href)
                    a_new.string = clean_t
                    li_tag.append(a_new)
                    ol_el.append(li_tag)
                    matched_nav_hrefs.add(clean_h)
                    nav_changed = True
                    updates_made += 1
            if nav_changed:
                replacements[nav_entry] = str(soup).encode("utf-8")

        tmp_zip_to_replace: Optional[str] = None
        if replacements:
            parent_dir = epub_p.resolve().parent
            fd, tmp_zip = tempfile.mkstemp(prefix=".ktale_tocu_", suffix=".epub", dir=str(parent_dir))
            os.close(fd)
            try:
                infos = zin.infolist()
                with zipfile.ZipFile(tmp_zip, "w") as zout:
                    for info in infos:
                        if info.filename == "mimetype":
                            zout.writestr("mimetype", zin.read("mimetype"), compress_type=zipfile.ZIP_STORED)
                            break
                    for info in infos:
                        if info.filename == "mimetype" or info.filename in skip_members:
                            continue
                        data = replacements.get(info.filename)
                        if data is None:
                            data = zin.read(info.filename)
                        new_info = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                        new_info.compress_type = (
                            zipfile.ZIP_DEFLATED if info.compress_type != zipfile.ZIP_STORED else zipfile.ZIP_STORED
                        )
                        zout.writestr(new_info, data)
                    for extra_name, extra_bytes in replacements.items():
                        if extra_name not in names and extra_name != "mimetype":
                            zout.writestr(extra_name, extra_bytes, compress_type=zipfile.ZIP_DEFLATED)
                tmp_zip_to_replace = tmp_zip
            except Exception:
                if os.path.exists(tmp_zip):
                    try:
                        os.remove(tmp_zip)
                    except OSError:
                        pass
                raise

    if tmp_zip_to_replace:
        try:
            os.replace(tmp_zip_to_replace, str(epub_p))
        finally:
            if os.path.exists(tmp_zip_to_replace):
                try:
                    os.remove(tmp_zip_to_replace)
                except OSError:
                    pass

    return updates_made
