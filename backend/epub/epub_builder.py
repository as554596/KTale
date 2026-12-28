# -*- coding: utf-8 -*-
"""
EPUB builder, TXT-to-chapter auto-splitter, TOC/chapter inspector & rebuilder,
cover fetcher (URL / book title search), and clean typographic SVG cover generator.
"""
from __future__ import annotations

import base64
import html
import ipaddress
import json
import os
import re
import socket
import unicodedata
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from bs4 import BeautifulSoup

from epub.epub_merger import (
    _EXT_BY_IMAGE_MIME,
    _IMAGE_MIME_BY_EXT,
    _MIMETYPE,
    _OPF_MEDIA_TYPE,
    _clean_text,
    _encode_href,
    _find_archive_entry,
    _local_name,
    _resolve_epub_href,
    _xml_escape,
)

_CHAPTER_HEADING_RE = re.compile(
    r"^(?:"
    r"第\s*[一二三四五六七八九十百千萬零〇\d]+\s*[章回節节篇話话集卷部](?:[\s：:\-—·.].{0,60}|$)"
    r"|Day\s*\d+(?:[\s：:\-—·.].{0,60}|$)"
    r"|Chapter\s*\d+(?:[\s：:\-—·.].{0,60}|$)"
    r"|Episode\s*\d+(?:[\s：:\-—·.].{0,60}|$)"
    r"|Part\s*\d+(?:[\s：:\-—·.].{0,60}|$)"
    r"|Prologue(?:[\s：:\-—·.].{0,60}|$)"
    r"|Epilogue(?:[\s：:\-—·.].{0,60}|$)"
    r"|(?:序章|楔子|前言|引子|尾聲|尾声|後記|后记|番外|外傳|外传)(?:[\s：:\-—·.].{0,50}|$)"
    r"|제\s*\d+\s*[장화회권편부](?:.{0,60})"
    r"|(?:에필로그|프롤로그|외전|번외)(?:[\s：:\-—·.].{0,50}|$)"
    r"|(?:===+|───+|━━━+)\s*[^\s].{0,50}\s*(?:===+|───+|━━━+)"
    r"|【[^【】\n]{1,36}】"
    r")$",
    re.IGNORECASE,
)

TXT_CHAPTER_REGEX_PRESETS: List[Dict[str, str]] = [
    {
        "id": "auto",
        "label": "預設綜合全能（推薦）",
        "example": "第1章 / Day 1 / Chapter 1 / 제1화 / 【標題】",
        "pattern": _CHAPTER_HEADING_RE.pattern,
    },
    {
        "id": "zh_chapter",
        "label": "中文章節（第X章 / 回 / 節 / 序 / 番外）",
        "example": "第1章 啟程 / 第十二回 / 序章 / 番外 1",
        "pattern": (
            r"^(?:第\s*[一二三四五六七八九十百千萬零〇兩两\d]+\s*[章回節节篇話话卷集部]"
            r"(?:[\s：:\-—·.].{0,60})?"
            r"|(?:序章|楔子|前言|引子|尾聲|尾声|後記|后记|番外|外傳|外传|終章|终章)"
            r"(?:[\s：:\-—·.\d].{0,50})?)$"
        ),
    },
    {
        "id": "day_ep",
        "label": "Day / Episode / Part",
        "example": "Day 1 / Day 02: 雨夜 / Episode 3 / Part 1",
        "pattern": r"^(?:Day|Episode|Ep\.?|Part|Act|Scene)\s*\d+(?:[\s：:\-—·.].{0,60})?$",
    },
    {
        "id": "en_chapter",
        "label": "英文章節（Chapter / Prologue / Epilogue）",
        "example": "Chapter 1 / Ch. 12 / Prologue / Epilogue",
        "pattern": r"^(?:Chapter|Ch\.?|Prologue|Epilogue|Interlude)(?:\s+\d+(?:[\s：:\-—·.].{0,60})?|[\s：:\-—·.].{0,50}|$)$",
    },
    {
        "id": "ko_chapter",
        "label": "韓文章節（1화 / 제1장 / 프롤로그 / 외전）",
        "example": "제1장 / 12화. 각성 / 프롤로그 / 외전 1",
        "pattern": (
            r"^(?:제\s*\d+\s*[장화회권편부](?:.{0,60})"
            r"|\d{1,4}\s*[화회편장](?:[\s.:：\-—].{0,50})?"
            r"|(?:프롤로그|에필로그|외전|번외|작가의\s*말)(?:[\s.:：\-—\d].{0,50})?)$"
        ),
    },
    {
        "id": "num_dot",
        "label": "數字點號標題（1. 標題 / (1) 標題）",
        "example": "1. 開端 / 02、重逢 / (3) 決裂",
        "pattern": r"^(?:\d{1,4}[\.．、]\s*[^\d\s].{0,60}|[\(（\[【]\d{1,4}[\)）\]】]\s*[^\s].{0,60})$",
    },
    {
        "id": "num_only",
        "label": "純數字單行分章（1 / 001 / - 1 -）",
        "example": "1 / 012 / (3) / - 4 -",
        "pattern": r"^(?:\d{1,4}|[\(（\[【]\d{1,4}[\)）\]】]|[=\-─━*~•]+\s*\d{1,4}\s*[=\-─━*~•]+)$",
    },
    {
        "id": "brackets",
        "label": "括號標籤（【標題】 / [標題] / 《標題》）",
        "example": "【第1幕】 / [轉折點] / 《終焉》",
        "pattern": r"^(?:【[^【】\n]{1,40}】|\[[^\[\]\n]{1,40}\]|《[^《》\n]{1,40}》|<[^<>\n]{1,40}>)$",
    },
    {
        "id": "title_num",
        "label": "書名＋數字編號（書名. 1 / 標題 - 02）",
        "example": "百老匯藍調. 1 / 惡役騎士 - 12",
        "pattern": r"^.{1,36}[\s·.\-—_:：]+\d{1,4}(?:\s*[\(（].{0,20}[\)）])?$",
    },
    {
        "id": "symbol_div",
        "label": "分隔線／符號標題（=== / *** / ◆ 標題）",
        "example": "=== 第一節 === / *** / ◆ 新篇章",
        "pattern": r"^(?:={3,}|-{3,}|─{3,}|━{3,}|\*{3,}|※{2,}|[◆●■★☆◈◇▶]\s*.{0,50})$",
    },
    {
        "id": "markdown_heading",
        "label": "Markdown / 星號包裹標題（# 標題 / *標題*）",
        "example": "# 第一章 / ## Epilogue / *幕間*",
        "pattern": r"^(?:#{1,3}\s+\S.{0,60}|\*{1,3}\s*[^*\n]{1,40}\s*\*{1,3}|〈[^〈〉\n]{1,40}〉)$",
    },
]

_TXT_PRESET_BY_ID: Dict[str, str] = {p["id"]: p["pattern"] for p in TXT_CHAPTER_REGEX_PRESETS}


def compile_chapter_regex(chapter_regex: Optional[str] = None) -> Tuple[re.Pattern, Optional[str]]:
    """Compile a preset ID or custom regex string safely for single-line TXT headings."""
    raw = str(chapter_regex or "").strip()
    if not raw or raw.lower() == "auto":
        return _CHAPTER_HEADING_RE, None
    resolved = _TXT_PRESET_BY_ID.get(raw, raw)
    if len(resolved) > 500:
        raise ValueError("章節正則表達式過長（上限 500 字元）")
    try:
        return re.compile(resolved, re.IGNORECASE), resolved
    except re.error as exc:
        raise ValueError(f"正則表達式語法錯誤: {exc}") from exc

_COVER_PALETTES: Dict[str, Dict[str, str]] = {
    "pine": {
        "name": "松林暖綠",
        "bg": "#243D30",
        "frame": "#C7B28E",
        "text": "#F7F4EF",
        "muted": "#D8C9AE",
        "accent": "#8FB59F",
    },
    "crimson": {
        "name": "朱砂藏書",
        "bg": "#632222",
        "frame": "#DEC69A",
        "text": "#FCF8F2",
        "muted": "#E6D2AF",
        "accent": "#D48872",
    },
    "ink": {
        "name": "墨石典藏",
        "bg": "#221F1C",
        "frame": "#C8B89E",
        "text": "#F7F4EF",
        "muted": "#C9BFB0",
        "accent": "#9E8D74",
    },
    "amber": {
        "name": "琥珀羊皮",
        "bg": "#F2E9D8",
        "frame": "#9A5B13",
        "text": "#231E18",
        "muted": "#6E5436",
        "accent": "#A34A28",
    },
}

_DEFAULT_EPUB_CSS = """
body {
    line-height: 1.8;
    margin: 0 5%;
}
h1, h2, h3, .chapter-title {
    font-size: 1.3em;
    font-weight: 600;
    line-height: 1.45;
    text-align: center;
    margin: 1.6em 0 1.4em;
    border: none;
}
p {
    margin: 0.7em 0;
    text-indent: 0;
}
.cover-wrap {
    text-align: center;
    margin: 0;
    padding: 0;
}
.cover-wrap img {
    max-width: 100%;
    max-height: 100vh;
}
""".strip()


def _wrap_cover_title(title: str, max_units_per_line: int = 12, max_lines: int = 4) -> List[str]:
    clean = re.sub(r"\s+", " ", str(title or "未命名書籍")).strip() or "未命名書籍"
    lines: List[str] = []
    cur = ""
    units = 0.0
    for ch in clean:
        w = 1.0 if ord(ch) > 127 else 0.58
        if units + w > max_units_per_line and cur:
            lines.append(cur.strip())
            if len(lines) >= max_lines - 1:
                rem = clean[len("".join(lines)):].strip()
                if len(rem) > max_units_per_line * 1.4:
                    rem = rem[: int(max_units_per_line * 1.2)] + "…"
                if rem:
                    lines.append(rem)
                return lines
            cur = ch
            units = w
        else:
            cur += ch
            units += w
    if cur.strip():
        lines.append(cur.strip())
    return lines[:max_lines] or [clean]


def generate_svg_cover(title: str, author: str = "", palette: str = "pine") -> bytes:
    """Generate a crisp, clean warm-editorial typographic SVG book cover."""
    pal = _COVER_PALETTES.get(str(palette or "").lower(), _COVER_PALETTES["pine"])
    lines = _wrap_cover_title(title)
    font_size = 42 if max(len(l) for l in lines) <= 10 else 34
    line_height = int(font_size * 1.42)
    start_y = 330 - ((len(lines) - 1) * line_height) // 2

    text_elems = []
    for idx, line in enumerate(lines):
        y = start_y + idx * line_height
        text_elems.append(
            f'<text x="300" y="{y}" text-anchor="middle" fill="{pal["text"]}" '
            f'font-size="{font_size}" font-weight="600" '
            f'font-family="Noto Serif TC, PingFang TC, Microsoft JhengHei, Georgia, serif">'
            f"{_xml_escape(line)}</text>"
        )

    author_clean = str(author or "").strip()
    author_svg = ""
    if author_clean:
        author_svg = (
            f'<text x="300" y="650" text-anchor="middle" fill="{pal["muted"]}" '
            f'font-size="22" font-family="PingFang TC, Microsoft JhengHei, sans-serif">'
            f"{_xml_escape(author_clean)}</text>"
        )

    svg = f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 900" width="600" height="900">
  <rect width="600" height="900" fill="{pal['bg']}"/>
  <rect x="28" y="28" width="544" height="844" fill="none" stroke="{pal['frame']}" stroke-width="2" opacity="0.85"/>
  <rect x="40" y="40" width="520" height="820" fill="none" stroke="{pal['frame']}" stroke-width="0.8" opacity="0.45"/>
  <line x1="210" y1="150" x2="390" y2="150" stroke="{pal['accent']}" stroke-width="2"/>
  <text x="300" y="130" text-anchor="middle" fill="{pal['muted']}" font-size="14" letter-spacing="4" font-family="Georgia, serif">KTALE EDITION</text>
  {"".join(text_elems)}
  <line x1="230" y1="590" x2="370" y2="590" stroke="{pal['accent']}" stroke-width="1.5"/>
  {author_svg}
  <text x="300" y="818" text-anchor="middle" fill="{pal['muted']}" font-size="13" opacity="0.75" font-family="Georgia, serif">LITERARY COLLECTION</text>
</svg>
"""
    return svg.encode("utf-8")


def _is_public_http_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip_str = info[4][0].split("%")[0]
            ip_obj = ipaddress.ip_address(ip_str)
            if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
                return False
    except Exception:
        return False
    return True


def _extract_og_image_url(html_bytes: bytes, page_url: str) -> Optional[str]:
    """Extract og:image / twitter:image URL from a book/store webpage when pasted instead of a direct image link."""
    text = html_bytes[:512 * 1024].decode("utf-8", errors="ignore")
    try:
        soup = BeautifulSoup(text, "html.parser")
        for attr_name, attr_val in (
            ("property", "og:image"),
            ("property", "og:image:secure_url"),
            ("name", "twitter:image"),
            ("itemprop", "image"),
        ):
            tag = soup.find("meta", attrs={attr_name: attr_val})
            if tag and tag.get("content"):
                cand = urllib.parse.urljoin(page_url, str(tag["content"]).strip())
                if _is_public_http_url(cand):
                    return cand
    except Exception:
        pass
    return None


def fetch_cover_from_url(url: str, max_bytes: int = 8 * 1024 * 1024, _depth: int = 0) -> Tuple[bytes, str]:
    """Download an image cover from a safe public HTTP(S) URL (or extract og:image from a book webpage)."""
    clean_url = urllib.parse.urldefrag(str(url or "").strip())[0].strip()
    if not clean_url:
        raise ValueError("封面圖片網址不可為空")
    if clean_url.startswith("data:image/"):
        header, sep, b64 = clean_url.partition(",")
        if not sep or ";base64" not in header.lower():
            raise ValueError("不支援的 data:image 格式")
        mime = header[5:].split(";", 1)[0].strip().lower()
        ext = _EXT_BY_IMAGE_MIME.get(mime)
        if not ext:
            raise ValueError(f"不支援的封面圖片格式: {mime}")
        raw = base64.b64decode(b64)
        if len(raw) > max_bytes:
            raise ValueError("封面圖片超過 8MB 上限")
        return raw, f"cover{ext}"

    if not _is_public_http_url(clean_url):
        raise ValueError("封面網址僅支援公開的 http:// 或 https:// 圖片連結")

    req = urllib.request.Request(
        clean_url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            "Referer": f"{urllib.parse.urlparse(clean_url).scheme}://{urllib.parse.urlparse(clean_url).netloc}/",
        },
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("封面圖片不可超過 8MB")

    ext = _EXT_BY_IMAGE_MIME.get(ctype)
    if not ext:
        url_ext = Path(urllib.parse.urlparse(clean_url).path).suffix.lower()
        if url_ext in _IMAGE_MIME_BY_EXT:
            ext = url_ext
        elif data.startswith(b"\xff\xd8\xff"):
            ext = ".jpg"
        elif data.startswith(b"\x89PNG\r\n\x1a\n"):
            ext = ".png"
        elif data.startswith(b"GIF8"):
            ext = ".gif"
        elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            ext = ".webp"
        elif b"<svg" in data[:400].lower():
            ext = ".svg"
    if not ext and _depth == 0 and (
        "html" in ctype or b"<html" in data[:600].lower() or b"<!doctype" in data[:600].lower()
    ):
        og_url = _extract_og_image_url(data, clean_url)
        if og_url and og_url != clean_url:
            return fetch_cover_from_url(og_url, max_bytes=max_bytes, _depth=1)
    if not ext:
        raise ValueError("網址回傳內容不是有效的圖片格式（JPG/PNG/WEBP/GIF/SVG）")
    return data, f"cover{ext}"


def _clean_cover_search_title(title: str) -> str:
    clean_title = re.sub(r"^(?:\d{10,16}[_-]+)+", "", str(title or "")).strip()
    # Strip bracketed author tags at start/end e.g. "[유영하브] 책제목" or "(완결)"
    clean_title = re.sub(r"^(?:\[[^\]]{1,40}\]|\([^)]{1,40}\))\s*", "", clean_title).strip()
    clean_title = re.sub(r"\.(?:epub|txt|zh)$", "", clean_title, flags=re.IGNORECASE).strip()
    # Repeatedly strip trailing volume/bundle/side-story suffixes like "(2)", "1~9권", "합본", "1권", "외전", "Vol.1"
    for _ in range(3):
        updated = re.sub(
            r"[\s_\-]*(?:"
            r"[\(（\[][^\)）\]]*(?:권|화|회|부|편|卷|話|集|冊|완결|완|외전|합본|단행본|개정|증보|\d+)[^\)）\]]*[\)）\]]"
            r"|\(\s*\d+\s*\)"
            r"|(?:제\s*)?\d+(?:\s*[～~\-]\s*\d+)?\s*(?:권|화|회|장|부|편|卷|話|章|回|集|冊)"
            r"|(?:vol(?:ume)?\.?|part|ch(?:apter)?\.?)\s*\d+(?:\s*[～~\-]\s*\d+)?"
            r"|(?:합본판?|완결판?|단행본|개정판|증보판|외전|번외|전집|合集|番外|外傳|完結)"
            r")+$",
            "",
            clean_title,
            flags=re.IGNORECASE,
        ).strip()
        if updated == clean_title or not updated:
            break
        clean_title = updated
    m_bi = re.match(r"^[\u4e00-\u9fff\u3000-\u303f\s·・:：\-—/!&]+?\s+([\uac00-\ud7af].+)$", clean_title)
    if m_bi and m_bi.group(1).strip():
        clean_title = m_bi.group(1).strip()
    return clean_title


def _build_default_image_query(clean_title: str, author: str = "") -> str:
    return str(clean_title or "").strip()


def _search_web_cover_images(image_query: str, max_results: int = 12) -> List[Dict[str, str]]:
    """Query public web image search (Bing Images) for book/webnovel covers."""
    results: List[Dict[str, str]] = []
    if not image_query:
        return results
    try:
        q = urllib.parse.quote(image_query)
        url = f"https://www.bing.com/images/search?q={q}&form=HDRSC2&adlt=moderate"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "ko-KR,ko;q=0.9,zh-TW;q=0.8,en;q=0.7",
            },
        )
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            raw_html = resp.read().decode("utf-8", errors="ignore")
        for encoded_meta in re.findall(r'class="iusc"[^>]*?\bm="([^"]+)"', raw_html):
            try:
                obj = json.loads(html.unescape(encoded_meta))
            except Exception:
                continue
            murl = str(obj.get("murl") or "").strip()
            turl = str(obj.get("turl") or "").strip()
            title_txt = str(obj.get("t") or image_query).strip()
            if not murl.startswith(("http://", "https://")):
                continue
            preview = turl if turl.startswith(("http://", "https://")) else murl
            results.append({
                "kind": "url",
                "url": murl,
                "preview_url": preview,
                "label": title_txt[:42],
                "source": "網頁圖片",
            })
            if len(results) >= max_results:
                break
    except Exception:
        pass
    return results


def _search_google_books_covers(book_query: str, clean_title: str) -> List[Dict[str, str]]:
    results: List[Dict[str, str]] = []
    if not book_query:
        return results
    try:
        gb_url = f"https://www.googleapis.com/books/v1/volumes?q={urllib.parse.quote(book_query)}&maxResults=4"
        req = urllib.request.Request(gb_url, headers={"User-Agent": "KTale-CoverSearch/1.0"})
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
        for item in (payload.get("items") or []):
            info = item.get("volumeInfo") or {}
            links = info.get("imageLinks") or {}
            thumb = links.get("large") or links.get("medium") or links.get("thumbnail") or links.get("smallThumbnail")
            if thumb and isinstance(thumb, str):
                thumb = thumb.replace("http://", "https://").replace("&edge=curl", "")
                results.append({
                    "kind": "url",
                    "url": thumb,
                    "preview_url": thumb,
                    "label": str(info.get("title") or clean_title or book_query)[:42],
                    "source": "Google Books",
                })
    except Exception:
        pass
    return results


def _search_open_library_covers(book_query: str, clean_title: str) -> List[Dict[str, str]]:
    results: List[Dict[str, str]] = []
    if not book_query:
        return results
    try:
        ol_url = f"https://openlibrary.org/search.json?q={urllib.parse.quote(book_query)}&limit=4"
        req = urllib.request.Request(ol_url, headers={"User-Agent": "KTale-CoverSearch/1.0"})
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
        for doc in (payload.get("docs") or []):
            cover_i = doc.get("cover_i")
            if cover_i:
                img_url = f"https://covers.openlibrary.org/b/id/{cover_i}-L.jpg"
                results.append({
                    "kind": "url",
                    "url": img_url,
                    "preview_url": img_url,
                    "label": str(doc.get("title") or clean_title or book_query)[:42],
                    "source": "Open Library",
                })
    except Exception:
        pass
    return results


def _strip_cover_noise_words(q: str) -> str:
    cleaned = re.sub(r"\b(?:book\s+cover|cover)\b", "", str(q or ""), flags=re.IGNORECASE)
    cleaned = re.sub(r"(?:표지|封面|小說)", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _search_ridibooks_covers(book_query: str, max_results: int = 6) -> List[Dict[str, str]]:
    """Query Ridibooks public search HTML (__NEXT_DATA__) for Korean webnovel/ebook covers."""
    results: List[Dict[str, str]] = []
    q_clean = _strip_cover_noise_words(book_query)
    if not q_clean:
        return results
    try:
        url = f"https://ridibooks.com/search?q={urllib.parse.quote(q_clean)}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.7",
            },
        )
        with urllib.request.urlopen(req, timeout=4.5) as resp:
            raw_html = resp.read().decode("utf-8", errors="ignore")
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', raw_html)
        if not m:
            return results
        payload = json.loads(m.group(1))
        seen = set()

        def _walk(node):
            if len(results) >= max_results:
                return
            if isinstance(node, dict):
                thumb = node.get("thumbnail")
                if isinstance(thumb, dict):
                    cover_url = str(thumb.get("xxlarge") or thumb.get("large") or thumb.get("small") or "").strip()
                    if cover_url.startswith(("http://", "https://")) and cover_url not in seen:
                        seen.add(cover_url)
                        raw_title = node.get("title")
                        if isinstance(raw_title, dict):
                            title_txt = str(raw_title.get("main") or q_clean)
                        else:
                            title_txt = str(raw_title or node.get("web_title") or q_clean)
                        results.append({
                            "kind": "url",
                            "url": cover_url,
                            "preview_url": cover_url,
                            "label": title_txt[:42],
                            "source": "Ridibooks",
                        })
                for v in node.values():
                    _walk(v)
            elif isinstance(node, list):
                for item in node:
                    _walk(item)

        _walk(payload)
    except Exception:
        pass
    return results


def _search_aladin_covers(book_query: str, max_results: int = 6) -> List[Dict[str, str]]:
    """Query Aladin search results for Korean novel / ebook cover images."""
    results: List[Dict[str, str]] = []
    q_clean = _strip_cover_noise_words(book_query)
    if not q_clean:
        return results
    try:
        url = f"https://www.aladin.co.kr/search/wsearchresult.aspx?SearchTarget=All&SearchWord={urllib.parse.quote(q_clean)}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.7",
            },
        )
        with urllib.request.urlopen(req, timeout=4.5) as resp:
            raw_html = resp.read().decode("utf-8", errors="ignore")
        seen = set()
        for img_url in re.findall(
            r'https://image\.aladin\.co\.kr/product/\d+/\d+/cover\d*/[^"\'<> ]+\.(?:jpg|jpeg|png|webp)',
            raw_html,
            re.I,
        ):
            if img_url in seen:
                continue
            seen.add(img_url)
            results.append({
                "kind": "url",
                "url": img_url,
                "preview_url": img_url,
                "label": q_clean[:42],
                "source": "Aladin",
            })
            if len(results) >= max_results:
                break
    except Exception:
        pass
    return results


def search_cover_candidates(
    title: str,
    author: str = "",
    query_override: str = "",
) -> List[Dict[str, str]]:
    """
    Fetch candidate book/novel covers concurrently using clean book title only
    (stripping author, volume numbers, and edition tags) across Ridibooks, Aladin,
    Web Image Search, Google Books, and Open Library, plus editorial SVG covers.
    """
    clean_title = _clean_cover_search_title(title)
    custom_q = str(query_override or "").strip()
    book_query = custom_q or clean_title
    image_query = custom_q or clean_title

    candidates: List[Dict[str, str]] = []
    seen_urls = set()

    if book_query or image_query:
        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [
                pool.submit(_search_ridibooks_covers, book_query, 6),
                pool.submit(_search_aladin_covers, book_query, 6),
                pool.submit(_search_web_cover_images, image_query, 10),
                pool.submit(_search_google_books_covers, _strip_cover_noise_words(book_query), clean_title),
                pool.submit(_search_open_library_covers, _strip_cover_noise_words(book_query), clean_title),
            ]
            for fut in futures:
                try:
                    for cand in fut.result(timeout=5.0):
                        u = cand.get("url") or ""
                        if u and u not in seen_urls:
                            seen_urls.add(u)
                            candidates.append(cand)
                except Exception:
                    pass

    # Always include instant clean typographic SVG cover options
    for key, pal in _COVER_PALETTES.items():
        svg_bytes = generate_svg_cover(clean_title or custom_q or "文字合集", author=author, palette=key)
        b64 = base64.b64encode(svg_bytes).decode("ascii")
        candidates.append({
            "kind": "svg",
            "palette": key,
            "preview_url": f"data:image/svg+xml;base64,{b64}",
            "label": f"純文字封面 · {pal['name']}",
            "source": "自動生成",
        })

    return candidates


def read_txt_content(path: Union[str, Path]) -> str:
    """Decode a TXT file preserving CJK/Korean/UTF-8 encodings cleanly."""
    raw = Path(path).read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8", "utf-16", "cp949", "euc-kr", "gb18030", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def split_txt_with_stats(
    text: str,
    fallback_title: str = "正文",
    *,
    auto_chunk_paragraphs: int = 100,
    chapter_regex: Optional[str] = None,
) -> Dict[str, Any]:
    """Split raw TXT content into logical chapters and return match counts + titles."""
    heading_re, custom_pat = compile_chapter_regex(chapter_regex)
    max_len = 120 if custom_pat else 72

    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    chapters: List[Dict[str, Any]] = []
    cur_title = ""
    cur_paras: List[str] = []
    matched_count = 0
    matched_titles: List[str] = []

    def _flush():
        nonlocal cur_title, cur_paras
        cleaned = [p.strip() for p in cur_paras if p and p.strip()]
        if cleaned:
            chapters.append({
                "title": cur_title or (fallback_title if not chapters else f"{fallback_title} ({len(chapters) + 1})"),
                "paragraphs": cleaned,
                "matched": bool(cur_title),
            })
        cur_paras = []

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        is_heading = False
        if len(stripped) <= max_len:
            is_heading = bool(heading_re.search(stripped) if custom_pat else heading_re.match(stripped))
        if is_heading:
            if cur_paras:
                _flush()
            cleaned_title = stripped.strip("=─━* ").strip()
            if not cleaned_title:
                cleaned_title = f"{fallback_title} · 第 {matched_count + 1} 節"
            cur_title = cleaned_title
            matched_count += 1
            matched_titles.append(cleaned_title)
        else:
            cur_paras.append(stripped)

    _flush()

    if not chapters:
        return {
            "chapters": [{"title": fallback_title, "paragraphs": ["（空白內容）"], "matched": False}],
            "matched_count": 0,
            "matched_titles": [],
            "used_fallback": False,
        }

    # If zero headings matched (single huge block) and book is long, split cleanly into readable parts
    used_fallback = False
    if len(chapters) == 1 and matched_count == 0 and len(chapters[0]["paragraphs"]) > max(120, auto_chunk_paragraphs):
        all_p = chapters[0]["paragraphs"]
        parted: List[Dict[str, Any]] = []
        for idx in range(0, len(all_p), auto_chunk_paragraphs):
            part_num = (idx // auto_chunk_paragraphs) + 1
            parted.append({
                "title": f"{fallback_title} · 第 {part_num} 部分",
                "paragraphs": all_p[idx: idx + auto_chunk_paragraphs],
                "matched": False,
            })
        chapters = parted
        used_fallback = True

    return {
        "chapters": chapters,
        "matched_count": matched_count,
        "matched_titles": matched_titles,
        "used_fallback": used_fallback,
    }


def split_txt_into_chapters(
    text: str,
    fallback_title: str = "正文",
    *,
    auto_chunk_paragraphs: int = 100,
    chapter_regex: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Split raw TXT content into logical chapters using headings such as
    'Day 1', 'Chapter X', '第X章', '序章', '番外', or a user-supplied regex.
    Falls back to balanced chunks when no headings exist in long books.
    """
    res = split_txt_with_stats(
        text,
        fallback_title=fallback_title,
        auto_chunk_paragraphs=auto_chunk_paragraphs,
        chapter_regex=chapter_regex,
    )
    return [{"title": ch["title"], "paragraphs": ch["paragraphs"]} for ch in res["chapters"]]


def evaluate_txt_regex_presets(
    volumes: Sequence[Tuple[str, str]],
    *,
    custom_regex: Optional[str] = None,
    max_preview_chapters: int = 300,
) -> Dict[str, Any]:
    """Evaluate all built-in TXT chapter regex presets plus an optional active/custom regex."""
    prepared: List[Tuple[str, str, List[str]]] = []
    for idx, (label, text) in enumerate(volumes, start=1):
        clean_lbl = str(label or f"第 {idx} 卷").strip()
        raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
        short_lines = [ln.strip() for ln in raw.split("\n") if 0 < len(ln.strip()) <= 120]
        prepared.append((clean_lbl, raw, short_lines))

    preset_results: List[Dict[str, Any]] = []
    for preset in TXT_CHAPTER_REGEX_PRESETS:
        pat = re.compile(preset["pattern"], re.IGNORECASE)
        total_matches = 0
        matched_vols = 0
        samples: List[str] = []
        for _lbl, _raw, short_lines in prepared:
            vol_hits = 0
            for ln in short_lines:
                if pat.match(ln):
                    vol_hits += 1
                    if len(samples) < 6:
                        samples.append(ln.strip("=─━* ").strip() or ln)
            if vol_hits > 0:
                matched_vols += 1
            total_matches += vol_hits
        preset_results.append({
            "id": preset["id"],
            "label": preset["label"],
            "example": preset["example"],
            "pattern": preset["pattern"],
            "matched_count": total_matches,
            "matched_volumes": matched_vols,
            "sample_titles": samples,
        })

    # Active regex evaluation
    active_raw = str(custom_regex or "").strip()
    active_preview: Dict[str, Any] = {
        "pattern": active_raw or _CHAPTER_HEADING_RE.pattern,
        "valid": True,
        "error": "",
        "matched_count": 0,
        "total_chapters": 0,
        "used_fallback": False,
        "volumes": [],
        "chapters": [],
        "truncated": False,
    }
    try:
        compile_chapter_regex(active_raw or None)
    except ValueError as exc:
        active_preview["valid"] = False
        active_preview["error"] = str(exc)
        return {"presets": preset_results, "active_preview": active_preview}

    all_chapters_out: List[Dict[str, Any]] = []
    vol_summaries: List[Dict[str, Any]] = []
    total_matched = 0
    total_ch = 0
    any_fallback = False

    for clean_lbl, raw, _short_lines in prepared:
        stats = split_txt_with_stats(raw, fallback_title=clean_lbl, chapter_regex=active_raw or None)
        chs = stats["chapters"]
        total_matched += stats["matched_count"]
        total_ch += len(chs)
        if stats["used_fallback"]:
            any_fallback = True
        vol_summaries.append({
            "label": clean_lbl,
            "matched_count": stats["matched_count"],
            "chapter_count": len(chs),
            "used_fallback": stats["used_fallback"],
        })
        for ch in chs:
            if len(all_chapters_out) < max_preview_chapters:
                paras = ch.get("paragraphs") or []
                all_chapters_out.append({
                    "volume": clean_lbl,
                    "title": ch.get("title") or clean_lbl,
                    "paragraph_count": len(paras),
                    "matched": bool(ch.get("matched", True)),
                    "preview": (paras[0][:70] if paras else ""),
                })

    active_preview["matched_count"] = total_matched
    active_preview["total_chapters"] = total_ch
    active_preview["used_fallback"] = any_fallback
    active_preview["volumes"] = vol_summaries
    active_preview["chapters"] = all_chapters_out
    active_preview["truncated"] = total_ch > len(all_chapters_out)

    return {"presets": preset_results, "active_preview": active_preview}


def extract_txt_heading_samples_for_ai(
    volumes: Sequence[Tuple[str, str]],
    *,
    max_positives: int = 24,
    max_negatives: int = 6,
) -> Dict[str, Any]:
    """
    Build a compact ~200-350 token sample of likely heading lines and short body
    non-heading counter-examples across volumes for lowest-token AI regex inference.
    """
    total_lines = 0
    all_cands: List[Tuple[str, bool, int]] = []  # (line, after_blank, shape_freq)
    negatives: List[str] = []
    seen_neg = set()
    shape_counts: Dict[str, int] = {}

    def _shape_sig(line: str) -> str:
        # Collapse digit runs to '#' and long word runs to keep structural clusters tight
        s = re.sub(r"\d+", "#", line.strip())
        s = re.sub(r"[가-힣]{2,}", "KO", s)
        s = re.sub(r"[\u4e00-\u9fff]{2,}", "ZH", s)
        s = re.sub(r"[A-Za-z]{3,}", "EN", s)
        return s[:40]

    for _lbl, text in volumes:
        raw_lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
        prev_blank = True
        for raw_ln in raw_lines:
            s = raw_ln.strip()
            if not s:
                prev_blank = True
                continue
            total_lines += 1
            if len(s) <= 58:
                starts_quote = s[0] in "\"“‘「『'—-"
                ends_sentence = len(s) > 12 and s[-1] in "。！？!?…”』”\""
                if starts_quote or ends_sentence:
                    if 6 <= len(s) <= 36 and len(negatives) < max_negatives and s not in seen_neg:
                        seen_neg.add(s)
                        negatives.append(s)
                else:
                    sig = _shape_sig(s)
                    shape_counts[sig] = shape_counts.get(sig, 0) + 1
                    all_cands.append((s, prev_blank, 0))
            prev_blank = False

    # Prioritize candidates whose structural signature repeats (>=2) or follow blank lines
    scored: List[Tuple[int, int, str]] = []
    for idx, (line, after_blank, _z) in enumerate(all_cands):
        sig = _shape_sig(line)
        freq = shape_counts.get(sig, 1)
        has_num = 1 if re.search(r"\d", line) else 0
        score = (3 if after_blank else 0) + min(freq, 8) * 2 + has_num * 2 - (len(line) // 25)
        scored.append((score, idx, line))

    # Pick diverse lines: top clusters + evenly spaced high-score samples without repeating exact lines
    scored.sort(key=lambda x: (-x[0], x[1]))
    positives: List[str] = []
    seen_pos = set()
    sig_seen_count: Dict[str, int] = {}

    # Pass 1: up to 3 samples per repeated structural shape so AI sees number variation & prologue/side-story variants
    for _sc, _idx, line in scored:
        sig = _shape_sig(line)
        if sig_seen_count.get(sig, 0) >= 3:
            continue
        if line not in seen_pos:
            seen_pos.add(line)
            sig_seen_count[sig] = sig_seen_count.get(sig, 0) + 1
            positives.append(line)
            if len(positives) >= max_positives:
                break

    return {
        "total_lines": total_lines,
        "volume_count": len(volumes),
        "positives": positives,
        "negatives": negatives,
    }


def generate_txt_chapter_regex_with_ai(
    volumes: Sequence[Tuple[str, str]],
    *,
    client: Any,
    model: str,
) -> Dict[str, Any]:
    """Infer an accurate Python single-line chapter heading regex with minimal tokens."""
    if client is None or not model:
        raise ValueError("尚未設定可用的 AI 模型或 API 金鑰")

    samples = extract_txt_heading_samples_for_ai(volumes)
    positives = samples["positives"]
    negatives = samples["negatives"]
    if not positives:
        return {
            "regex": _CHAPTER_HEADING_RE.pattern,
            "reason": "文稿中無短行候選標題，沿用預設全能正則",
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            "sample_count": 0,
        }

    pos_block = "\n".join(positives)
    neg_block = "\n".join(negatives) if negatives else "（無）"
    sys_prompt = (
        "你是 Python re 章節標題正則專家。根據候選短行與非標題反例，"
        "寫一個精準匹配章節／序章／番外標題行的單行正則（用於對每行 strip() 後 re.search），"
        "必須用 ^ 與 $ 錨定整行且不可誤傷反例或對話。僅輸出 JSON："
        '{"regex":"...","reason":"一句繁體中文說明"}'
    )
    user_prompt = (
        f"共{samples['volume_count']}卷/{samples['total_lines']}行，抽取候選行：\n"
        f"{pos_block}\n"
        f"反例（勿匹配）：\n{neg_block}"
    )

    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.1,
        max_tokens=260,
    )
    usage_obj = getattr(resp, "usage", None)
    usage = {
        "prompt_tokens": int(getattr(usage_obj, "prompt_tokens", 0) or 0),
        "completion_tokens": int(getattr(usage_obj, "completion_tokens", 0) or 0),
        "total_tokens": int(getattr(usage_obj, "total_tokens", 0) or 0),
    }

    raw_out = (resp.choices[0].message.content or "").strip()
    raw_out = re.sub(r"<think>.*?</think>", "", raw_out, flags=re.IGNORECASE | re.DOTALL).strip()
    # Extract JSON block cleanly
    json_match = re.search(r"\{[\s\S]*\}", raw_out)
    regex_str = ""
    reason = ""
    if json_match:
        try:
            parsed = json.loads(json_match.group(0))
            regex_str = str(parsed.get("regex") or "").strip()
            reason = str(parsed.get("reason") or "").strip()
        except ValueError:
            pass
    if not regex_str:
        # Fallback if model returned raw regex line wrapped in backticks
        cleaned = raw_out.strip("` \n")
        if cleaned and "\n" not in cleaned and len(cleaned) <= 400:
            regex_str = cleaned
            reason = "AI 直接推斷之章節正則"
    if not regex_str:
        raise ValueError("AI 未回傳有效的正則表達式")

    compile_chapter_regex(regex_str)
    return {
        "regex": regex_str,
        "reason": reason or "依樣本結構推斷的章節標題正則",
        "usage": usage,
        "sample_count": len(positives),
    }


def _paragraphs_to_body_html(paragraphs: Sequence[str]) -> str:
    return "\n".join(f"<p>{_xml_escape(p)}</p>" for p in paragraphs if str(p or "").strip())


def _render_chapter_xhtml(title: str, body_html: str, css_rel_href: str = "../Styles/main.css") -> bytes:
    content = (body_html or "").strip()
    if not content:
        content = "<p></p>"
    # Ensure chapter title heading is at top if body doesn't already start with <h1>/<h2>
    if title and not re.match(r"^\s*<h[12]\b", content, re.IGNORECASE):
        heading = f'<h2 class="chapter-title">{_xml_escape(title)}</h2>\n'
    else:
        heading = ""
    doc = f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-Hant">
<head>
  <meta charset="utf-8"/>
  <title>{_xml_escape(title or '章節')}</title>
  <link rel="stylesheet" type="text/css" href="{_xml_escape(css_rel_href)}"/>
</head>
<body>
{heading}{content}
</body>
</html>
"""
    return doc.encode("utf-8")


def _extract_body_and_paragraphs(xhtml_bytes: bytes) -> Tuple[str, str, List[str]]:
    """Extract (h_title, inner_body_html, paragraphs_preview_list) from chapter XHTML."""
    text = xhtml_bytes.decode("utf-8", errors="replace")
    soup = BeautifulSoup(text, "html.parser")
    h_title = ""
    head_title = soup.title.get_text(" ", strip=True) if soup.title else ""
    body = soup.body if soup.body is not None else soup
    first_h = body.find(["h1", "h2", "h3"])
    if first_h:
        h_title = _clean_text(first_h.get_text(" ", strip=True))
    if not h_title:
        h_title = _clean_text(head_title)

    paragraphs: List[str] = []
    for tag in body.find_all(["p", "h1", "h2", "h3", "h4", "li", "blockquote"]):
        t = _clean_text(tag.get_text(" ", strip=True))
        if t:
            paragraphs.append(t)
    if not paragraphs:
        raw_txt = _clean_text(body.get_text("\n", strip=True))
        if raw_txt:
            paragraphs = [raw_txt]

    if soup.body is not None:
        inner_html = "".join(str(child) for child in soup.body.contents)
    else:
        inner_html = str(soup)
    return h_title, inner_html, paragraphs


def _collect_toc_titles_map(zf: zipfile.ZipFile, opf_path: str, opf_root: ET.Element) -> Dict[str, str]:
    """Build {normalized_internal_path: toc_title} from EPUB 3 nav or EPUB 2 toc.ncx."""
    opf_dir = os.path.dirname(opf_path).replace("\\", "/")
    titles: Dict[str, str] = {}
    nav_href = ""
    ncx_href = ""

    for elem in opf_root.iter():
        if _local_name(elem.tag).lower() != "item":
            continue
        href = elem.attrib.get("href") or ""
        props = (elem.attrib.get("properties") or "").split()
        mtype = (elem.attrib.get("media-type") or "").lower()
        resolved = _resolve_epub_href(opf_dir, href)
        if "nav" in props and not nav_href:
            nav_href = resolved
        if (mtype == "application/x-dtbncx+xml" or resolved.lower().endswith(".ncx")) and not ncx_href:
            ncx_href = resolved

    if nav_href:
        entry = _find_archive_entry(zf, nav_href)
        if entry:
            soup = BeautifulSoup(zf.read(entry).decode("utf-8", errors="replace"), "html.parser")
            nav_dir = os.path.dirname(entry).replace("\\", "/")
            for a in soup.select("nav a[href]"):
                t = _clean_text(a.get_text(" ", strip=True))
                raw_href = (a.get("href") or "").split("#", 1)[0]
                target = _resolve_epub_href(nav_dir, raw_href)
                if target and t and target not in titles:
                    titles[target] = t

    if ncx_href:
        entry = _find_archive_entry(zf, ncx_href)
        if entry:
            try:
                ncx_root = ET.fromstring(zf.read(entry))
                ncx_dir = os.path.dirname(entry).replace("\\", "/")
                for np in ncx_root.iter():
                    if _local_name(np.tag) != "navPoint":
                        continue
                    label_el = None
                    content_el = None
                    for child in np:
                        ln = _local_name(child.tag)
                        if ln == "navLabel":
                            for sub in child:
                                if _local_name(sub.tag) == "text":
                                    label_el = sub
                        elif ln == "content":
                            content_el = child
                    if label_el is not None and content_el is not None:
                        t = _clean_text(label_el.text or "")
                        raw_src = (content_el.attrib.get("src") or "").split("#", 1)[0]
                        src = _resolve_epub_href(ncx_dir, raw_src)
                        if src and t and src not in titles:
                            titles[src] = t
            except Exception:
                pass
    return titles


def inspect_chapters_from_file(
    file_path: Union[str, Path],
    *,
    fallback_title: str = "書籍",
    chapter_regex: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Inspect chapters & metadata from an existing .epub or .txt file for the TOC/Chapter Editor.
    """
    path = Path(file_path)
    ext = path.suffix.lower()
    if ext == ".txt":
        raw_txt = read_txt_content(path)
        clean_title = re.sub(r"^(?:\d{10,16}[_-]+)+", "", path.stem).strip() or fallback_title
        split = split_txt_into_chapters(raw_txt, fallback_title=clean_title, chapter_regex=chapter_regex)
        chapters = []
        for idx, ch in enumerate(split):
            paras = ch["paragraphs"]
            chapters.append({
                "id": f"ch_{idx}",
                "title": ch["title"],
                "body_html": _paragraphs_to_body_html(paras),
                "paragraphs": paras[:60],
                "paragraph_count": len(paras),
                "preview": " / ".join(paras[:2])[:140],
                "source_href": "",
            })
        return {
            "title": clean_title,
            "author": "",
            "has_cover": False,
            "file_type": "txt",
            "chapters": chapters,
        }

    if ext != ".epub":
        raise ValueError(f"不支援的檔案格式: {ext}")

    with zipfile.ZipFile(path, "r") as zf:
        opf_path = ""
        if "META-INF/container.xml" in zf.namelist():
            c_root = ET.fromstring(zf.read("META-INF/container.xml"))
            for elem in c_root.iter():
                if _local_name(elem.tag) == "rootfile" and elem.attrib.get("full-path"):
                    opf_path = elem.attrib["full-path"]
                    break
        if not opf_path:
            for n in zf.namelist():
                if n.lower().endswith(".opf"):
                    opf_path = n
                    break
        if not opf_path:
            raise ValueError("EPUB 缺少 OPF 清單檔")

        opf_entry = _find_archive_entry(zf, opf_path) or opf_path
        opf_root = ET.fromstring(zf.read(opf_entry))
        opf_dir = os.path.dirname(opf_entry).replace("\\", "/")

        book_title = fallback_title
        book_author = ""
        cover_id = ""
        has_cover = False
        for elem in opf_root.iter():
            ln = _local_name(elem.tag).lower()
            if ln == "title" and elem.text and book_title == fallback_title:
                book_title = _clean_text(elem.text)
            elif ln == "creator" and elem.text and not book_author:
                book_author = _clean_text(elem.text)
            elif ln == "meta" and elem.attrib.get("name") == "cover" and elem.attrib.get("content"):
                cover_id = elem.attrib["content"]

        id_to_item: Dict[str, Dict[str, str]] = {}
        for elem in opf_root.iter():
            if _local_name(elem.tag).lower() != "item":
                continue
            iid = elem.attrib.get("id") or ""
            href = elem.attrib.get("href") or ""
            mtype = (elem.attrib.get("media-type") or "").lower()
            props = elem.attrib.get("properties") or ""
            if iid and href:
                id_to_item[iid] = {"href": _resolve_epub_href(opf_dir, href), "media_type": mtype, "properties": props}
                if "cover-image" in props.split() or iid == cover_id:
                    has_cover = True

        toc_map = _collect_toc_titles_map(zf, opf_entry, opf_root)
        chapters = []
        idx = 0
        for elem in opf_root.iter():
            if _local_name(elem.tag).lower() != "itemref":
                continue
            ref = elem.attrib.get("idref") or ""
            info = id_to_item.get(ref)
            if not info or info["media_type"] not in ("application/xhtml+xml", "text/html"):
                continue
            if "nav" in info["properties"].split():
                continue
            entry = _find_archive_entry(zf, info["href"])
            if not entry:
                continue
            h_title, inner_html, paras = _extract_body_and_paragraphs(zf.read(entry))
            low_href = info["href"].lower()
            is_cover_page = ("cover" in low_href and len(paras) <= 1) or ref == "cover"
            if is_cover_page and not paras:
                continue
            resolved_title = toc_map.get(info["href"]) or h_title or f"第 {idx + 1} 章"
            chapters.append({
                "id": f"ch_{idx}",
                "title": resolved_title,
                "body_html": inner_html,
                "paragraphs": paras[:60],
                "paragraph_count": len(paras),
                "preview": " / ".join(paras[:2])[:140] or "（圖片／章節頁）",
                "source_href": info["href"],
                "is_cover_page": is_cover_page,
            })
            idx += 1

    return {
        "title": book_title,
        "author": book_author,
        "has_cover": has_cover,
        "file_type": "epub",
        "chapters": chapters,
    }


def _write_epub_package(
    out_path: Union[str, Path],
    *,
    title: str,
    author: str,
    language: str,
    chapters: Sequence[Dict[str, Any]],
    cover_bytes: Optional[bytes] = None,
    cover_filename: Optional[str] = None,
    cover_palette: str = "pine",
    include_cover: bool = True,
    extra_assets: Optional[Sequence[Tuple[str, str, bytes]]] = None,
    css_text: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Write a valid EPUB 3 + EPUB 2 archive with freshly generated nav.xhtml, toc.ncx,
    content.opf, and cover (uploaded/URL cover or clean auto-generated SVG cover).
    """
    if not chapters:
        raise ValueError("至少需要 1 個章節才能生成 EPUB")

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    book_uuid = f"urn:uuid:{uuid.uuid4()}"
    book_title = str(title or "未命名書籍").strip() or "未命名書籍"
    book_author = str(author or "未知作者").strip() or "未知作者"
    book_lang = str(language or "zh-TW").strip() or "zh-TW"

    cov_bytes: Optional[bytes] = None
    cov_mime = ""
    cov_href = ""
    if cover_bytes:
        cext = Path(cover_filename or "cover.jpg").suffix.lower()
        if cext not in _IMAGE_MIME_BY_EXT:
            cext = ".jpg"
        cov_bytes = cover_bytes
        cov_mime = _IMAGE_MIME_BY_EXT[cext]
        cov_href = f"Images/cover{cext}"
    elif include_cover:
        cov_bytes = generate_svg_cover(book_title, author=book_author, palette=cover_palette)
        cov_mime = "image/svg+xml"
        cov_href = "Images/cover.svg"

    manifest_items: List[Tuple[str, str, str, str]] = [
        ("css_main", "Styles/main.css", "text/css", ""),
        ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
        ("ncx", "toc.ncx", "application/x-dtbncx+xml", ""),
    ]
    spine_refs: List[Tuple[str, str]] = []
    nav_entries: List[Tuple[str, str]] = []
    if cov_bytes is not None:
        manifest_items.append(("cover_img", cov_href, cov_mime, "cover-image"))
        manifest_items.append(("cover_page", "Text/cover.xhtml", "application/xhtml+xml", "svg" if cov_mime == "image/svg+xml" else ""))
        spine_refs.append(("cover_page", "yes"))
        nav_entries.append(("封面", "Text/cover.xhtml"))

    written_chapters: List[Tuple[str, str, bytes]] = []
    for idx, ch in enumerate(chapters, start=1):
        ch_id = f"ch_{idx:03d}"
        ch_href = f"Text/{ch_id}.xhtml"
        ch_title = str(ch.get("title") or f"第 {idx} 章").strip() or f"第 {idx} 章"
        body_html = ch.get("body_html")
        if body_html is None:
            body_html = _paragraphs_to_body_html(ch.get("paragraphs") or [])
        xhtml_bytes = _render_chapter_xhtml(ch_title, str(body_html))
        manifest_items.append((ch_id, ch_href, "application/xhtml+xml", ""))
        spine_refs.append((ch_id, "yes"))
        nav_entries.append((ch_title, ch_href))
        written_chapters.append((f"OEBPS/{ch_href}", ch_title, xhtml_bytes))

    extra_entries: List[Tuple[str, bytes]] = []
    used_hrefs = {href for _, href, _, _ in manifest_items}
    for idx, (rel_href, mtype, raw_data) in enumerate(extra_assets or (), start=1):
        clean_rel = str(rel_href).replace("\\", "/").lstrip("/")
        if clean_rel.startswith("OEBPS/"):
            clean_rel = clean_rel[len("OEBPS/"):]
        if not clean_rel or clean_rel in used_hrefs:
            continue
        used_hrefs.add(clean_rel)
        manifest_items.append((f"asset_{idx:04d}", clean_rel, mtype or "application/octet-stream", ""))
        extra_entries.append((f"OEBPS/{clean_rel}", raw_data))

    cover_xhtml = f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-Hant">
<head>
  <meta charset="utf-8"/>
  <title>{_xml_escape(book_title)}</title>
  <link rel="stylesheet" type="text/css" href="../Styles/main.css"/>
</head>
<body>
  <div class="cover-wrap"><img src="../{_xml_escape(cov_href)}" alt="{_xml_escape(book_title)}"/></div>
</body>
</html>
""".encode("utf-8")

    nav_lis = "\n      ".join(
        f'<li><a href="{_xml_escape(_encode_href(href))}">{_xml_escape(t)}</a></li>'
        for t, href in nav_entries
    )
    nav_xhtml = f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="zh-Hant">
<head>
  <meta charset="utf-8"/>
  <title>目錄</title>
  <link rel="stylesheet" type="text/css" href="Styles/main.css"/>
</head>
<body>
  <nav epub:type="toc" id="toc">
    <h1>目錄</h1>
    <ol>
      {nav_lis}
    </ol>
  </nav>
</body>
</html>
""".encode("utf-8")

    ncx_points = "\n    ".join(
        f'<navPoint id="np_{i}" playOrder="{i}">'
        f'<navLabel><text>{_xml_escape(t)}</text></navLabel>'
        f'<content src="{_xml_escape(_encode_href(href))}"/>'
        f"</navPoint>"
        for i, (t, href) in enumerate(nav_entries, start=1)
    )
    toc_ncx = f"""<?xml version="1.0" encoding="utf-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head>
    <meta name="dtb:uid" content="{_xml_escape(book_uuid)}"/>
    <meta name="dtb:depth" content="1"/>
    <meta name="dtb:totalPageCount" content="0"/>
    <meta name="dtb:maxPageNumber" content="0"/>
  </head>
  <docTitle><text>{_xml_escape(book_title)}</text></docTitle>
  <navMap>
    {ncx_points}
  </navMap>
</ncx>
""".encode("utf-8")

    manifest_xml = "\n    ".join(
        f'<item id="{_xml_escape(iid)}" href="{_xml_escape(_encode_href(href))}" media-type="{_xml_escape(mt)}"'
        + (f' properties="{_xml_escape(props)}"' if props else "")
        + "/>"
        for iid, href, mt, props in manifest_items
    )
    spine_xml = "\n    ".join(
        f'<itemref idref="{_xml_escape(iid)}" linear="{_xml_escape(lin)}"/>'
        for iid, lin in spine_refs
    )
    meta_cover_line = '\n    <meta name="cover" content="cover_img"/>' if cov_bytes is not None else ""
    content_opf = f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="{_xml_escape(book_lang)}">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="bookid">{_xml_escape(book_uuid)}</dc:identifier>
    <dc:title>{_xml_escape(book_title)}</dc:title>
    <dc:creator>{_xml_escape(book_author)}</dc:creator>
    <dc:language>{_xml_escape(book_lang)}</dc:language>{meta_cover_line}
  </metadata>
  <manifest>
    {manifest_xml}
  </manifest>
  <spine toc="ncx">
    {spine_xml}
  </spine>
</package>
""".encode("utf-8")

    container_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        f'    <rootfile full-path="OEBPS/content.opf" media-type="{_OPF_MEDIA_TYPE}"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    ).encode("utf-8")

    with zipfile.ZipFile(out, "w") as zout:
        zout.writestr("mimetype", _MIMETYPE.encode("ascii"), compress_type=zipfile.ZIP_STORED)
        zout.writestr("META-INF/container.xml", container_xml, compress_type=zipfile.ZIP_DEFLATED)
        zout.writestr("OEBPS/content.opf", content_opf, compress_type=zipfile.ZIP_DEFLATED)
        zout.writestr("OEBPS/nav.xhtml", nav_xhtml, compress_type=zipfile.ZIP_DEFLATED)
        zout.writestr("OEBPS/toc.ncx", toc_ncx, compress_type=zipfile.ZIP_DEFLATED)
        zout.writestr("OEBPS/Styles/main.css", (css_text or _DEFAULT_EPUB_CSS).encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        if cov_bytes is not None:
            zout.writestr(f"OEBPS/{cov_href}", cov_bytes, compress_type=zipfile.ZIP_DEFLATED)
            zout.writestr("OEBPS/Text/cover.xhtml", cover_xhtml, compress_type=zipfile.ZIP_DEFLATED)
        for ch_path, _t, ch_bytes in written_chapters:
            zout.writestr(ch_path, ch_bytes, compress_type=zipfile.ZIP_DEFLATED)
        for asset_path, asset_bytes in extra_entries:
            zout.writestr(asset_path, asset_bytes, compress_type=zipfile.ZIP_DEFLATED)

    return {
        "title": book_title,
        "author": book_author,
        "chapter_count": len(written_chapters),
        "cover_generated": not bool(cover_bytes),
    }


def build_epub_from_txt_volumes(
    sources: Sequence[Tuple[Union[str, Path], str]],
    out_path: Union[str, Path],
    *,
    title: Optional[str] = None,
    author: Optional[str] = None,
    language: str = "zh-TW",
    cover_bytes: Optional[bytes] = None,
    cover_filename: Optional[str] = None,
    cover_palette: str = "pine",
    include_cover: bool = True,
    chapter_regex: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Convert 1 or multiple ordered TXT files into a single EPUB with auto-split chapters,
    full nav.xhtml + toc.ncx, and an attached or clean generated cover.
    """
    if not sources:
        raise ValueError("請至少提供 1 個 TXT 檔案")

    combined_chapters: List[Dict[str, Any]] = []
    first_label = ""
    multi = len(sources) > 1

    for idx, (src_path, vol_label) in enumerate(sources, start=1):
        clean_vol = re.sub(r"^(?:\d{10,16}[_-]+)+", "", str(vol_label or Path(src_path).stem)).strip()
        clean_vol = re.sub(r"\.(?:txt|zh)$", "", clean_vol, flags=re.IGNORECASE).strip() or f"第 {idx} 卷"
        if not first_label:
            first_label = clean_vol
        raw_txt = read_txt_content(src_path)
        split = split_txt_into_chapters(raw_txt, fallback_title=clean_vol, chapter_regex=chapter_regex)
        for ch in split:
            ch_title = f"{clean_vol} · {ch['title']}" if (multi and len(split) > 1 and not ch["title"].startswith(clean_vol)) else ch["title"]
            combined_chapters.append({
                "title": ch_title,
                "paragraphs": ch["paragraphs"],
            })

    final_title = str(title or "").strip() or first_label or "文字合集"
    return _write_epub_package(
        out_path,
        title=final_title,
        author=author or "",
        language=language,
        chapters=combined_chapters,
        cover_bytes=cover_bytes,
        cover_filename=cover_filename,
        cover_palette=cover_palette,
        include_cover=include_cover,
    )


def rebuild_epub_chapters(
    chapters: Sequence[Dict[str, Any]],
    out_path: Union[str, Path],
    *,
    source_epub_path: Optional[Union[str, Path]] = None,
    title: Optional[str] = None,
    author: Optional[str] = None,
    language: str = "zh-TW",
    cover_bytes: Optional[bytes] = None,
    cover_filename: Optional[str] = None,
    cover_palette: str = "pine",
) -> Dict[str, Any]:
    """
    Rebuild an EPUB with user-edited chapters (renamed, reordered, merged, split),
    regenerating nav.xhtml, toc.ncx, and content.opf while preserving original images/assets.
    """
    extra_assets: List[Tuple[str, str, bytes]] = []
    inherited_cover_bytes = cover_bytes
    inherited_cover_name = cover_filename
    inherited_title = title
    inherited_author = author

    if source_epub_path and Path(source_epub_path).exists():
        with zipfile.ZipFile(source_epub_path, "r") as zf:
            opf_path = ""
            if "META-INF/container.xml" in zf.namelist():
                c_root = ET.fromstring(zf.read("META-INF/container.xml"))
                for elem in c_root.iter():
                    if _local_name(elem.tag) == "rootfile" and elem.attrib.get("full-path"):
                        opf_path = elem.attrib["full-path"]
                        break
            if opf_path:
                opf_entry = _find_archive_entry(zf, opf_path) or opf_path
                opf_root = ET.fromstring(zf.read(opf_entry))
                opf_dir = os.path.dirname(opf_entry).replace("\\", "/")
                cover_id = ""
                for elem in opf_root.iter():
                    ln = _local_name(elem.tag).lower()
                    if ln == "title" and elem.text and not inherited_title:
                        inherited_title = _clean_text(elem.text)
                    elif ln == "creator" and elem.text and not inherited_author:
                        inherited_author = _clean_text(elem.text)
                    elif ln == "meta" and elem.attrib.get("name") == "cover" and elem.attrib.get("content"):
                        cover_id = elem.attrib["content"]

                for elem in opf_root.iter():
                    if _local_name(elem.tag).lower() != "item":
                        continue
                    iid = elem.attrib.get("id") or ""
                    href = elem.attrib.get("href") or ""
                    mtype = (elem.attrib.get("media-type") or "").lower()
                    props = (elem.attrib.get("properties") or "").split()
                    resolved = _resolve_epub_href(opf_dir, href)
                    entry = _find_archive_entry(zf, resolved)
                    if not entry:
                        continue
                    is_cov = ("cover-image" in props) or (iid == cover_id)
                    if is_cov:
                        if not inherited_cover_bytes and mtype in _EXT_BY_IMAGE_MIME:
                            inherited_cover_bytes = zf.read(entry)
                            inherited_cover_name = Path(entry).name
                        continue
                    if mtype.startswith("image/") or mtype in ("text/css", "font/ttf", "font/otf", "font/woff", "font/woff2"):
                        extra_assets.append((resolved, mtype, zf.read(entry)))

    return _write_epub_package(
        out_path,
        title=inherited_title or "已編輯書籍",
        author=inherited_author or "",
        language=language,
        chapters=chapters,
        cover_bytes=inherited_cover_bytes,
        cover_filename=inherited_cover_name,
        cover_palette=cover_palette,
        extra_assets=extra_assets,
    )
