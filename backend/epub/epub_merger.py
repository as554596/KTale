# -*- coding: utf-8 -*-
"""Lossless EPUB merger with per-book directory/ID isolation, cover preservation, and EPUB 2/3 TOC."""
from __future__ import annotations

import html
import os
import posixpath
import re
import tempfile
import unicodedata
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

_MIMETYPE = "application/epub+zip"
_EPUB_CONTENT_DIR = "OEBPS"
_OPF_MEDIA_TYPE = "application/oebps-package+xml"
_NCX_MEDIA_TYPE = "application/x-dtbncx+xml"
_HTML_MEDIA_TYPES = frozenset({"application/xhtml+xml", "text/html"})
_FONT_SUFFIXES = frozenset({".ttf", ".otf", ".woff", ".woff2", ".eot"})
_FONT_MEDIA_TYPES = frozenset({
    "font/ttf",
    "font/otf",
    "font/woff",
    "font/woff2",
    "application/x-font-ttf",
    "application/x-font-truetype",
    "application/x-font-opentype",
    "application/vnd.ms-opentype",
    "application/font-woff",
    "application/font-woff2",
    "application/font-sfnt",
})
_FONT_FACE_RE = re.compile(r"@font-face\s*\{[^{}]*\}", re.IGNORECASE | re.DOTALL)

_IMAGE_MIME_BY_EXT = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}
_EXT_BY_IMAGE_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
}


@dataclass(frozen=True)
class _NavEntry:
    title: str
    href: str
    children: Tuple["_NavEntry", ...] = ()


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _xml_escape(text: object) -> str:
    return html.escape(str(text), quote=True)


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(text or "")).strip()


def _normalize_path(path: str) -> str:
    return unicodedata.normalize("NFC", path.replace("\\", "/"))


def _strip_href_suffix(href: str) -> str:
    return href.split("#", 1)[0].split("?", 1)[0]


def _resolve_epub_href(base_dir: str, href: str) -> str:
    decoded = _normalize_path(urllib.parse.unquote(_strip_href_suffix(href)))
    if not decoded:
        return ""
    if decoded.startswith("/"):
        joined = posixpath.normpath(decoded.lstrip("/"))
    else:
        joined = posixpath.normpath(posixpath.join(base_dir.strip("/"), decoded))
    return "" if joined in (".", "") else joined.lstrip("./")


def _encode_href(href: str) -> str:
    path_part, sep, frag_part = str(href).partition("#")
    encoded_path = urllib.parse.quote(urllib.parse.unquote(path_part), safe="/")
    if not sep:
        return encoded_path
    encoded_frag = urllib.parse.quote(
        urllib.parse.unquote(frag_part),
        safe="-_.~!$&'()*+,;=:@/?",
    )
    return f"{encoded_path}#{encoded_frag}"


def _find_archive_entry(archive: zipfile.ZipFile, path: str) -> str:
    candidates: List[str] = []
    for cand in (
        path,
        _normalize_path(path),
        _normalize_path(urllib.parse.unquote(path)),
        _resolve_epub_href("", path),
    ):
        if cand and cand not in candidates:
            candidates.append(cand)
    for cand in candidates:
        try:
            archive.getinfo(cand)
            return cand
        except KeyError:
            continue
    lookup = {_normalize_path(urllib.parse.unquote(c)) for c in candidates}
    matches = [
        name
        for name in archive.namelist()
        if _normalize_path(urllib.parse.unquote(name)) in lookup
    ]
    return matches[0] if len(matches) == 1 else ""


def _read_archive_text(archive: zipfile.ZipFile, entry_name: str) -> str:
    raw = archive.read(entry_name)
    head = raw[:300].decode("ascii", errors="ignore")
    m = re.search(r'encoding\s*=\s*["\']([^"\']+)["\']', head, re.IGNORECASE)
    encodings = [m.group(1)] if m else []
    encodings.extend(["utf-8-sig", "utf-8", "utf-16", "euc-kr", "cp949", "latin-1"])
    for enc in encodings:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _replace_named_entities(text: str) -> str:
    predefined = {"amp", "lt", "gt", "quot", "apos"}

    def repl(match: re.Match) -> str:
        name = match.group(1)
        if name in predefined:
            return match.group(0)
        if name == "nbsp":
            return "&#160;"
        ch = html.entities.html5.get(f"{name};")
        return ch if isinstance(ch, str) else match.group(0)

    return re.sub(r"&([a-zA-Z][a-zA-Z0-9]+);", repl, text)


def _find_opf_path(archive: zipfile.ZipFile) -> str:
    container_entry = _find_archive_entry(archive, "META-INF/container.xml")
    if container_entry:
        try:
            container = ET.fromstring(_read_archive_text(archive, container_entry))
            rootfile = container.find(".//{*}rootfile")
            if rootfile is not None:
                full_path = rootfile.get("full-path", "")
                matched = _find_archive_entry(archive, full_path) if full_path else ""
                if matched:
                    return matched
        except ET.ParseError:
            pass
    for candidate in ("OEBPS/content.opf", "EPUB/content.opf", "content.opf"):
        matched = _find_archive_entry(archive, candidate)
        if matched:
            return matched
    for name in archive.namelist():
        if name.lower().endswith(".opf"):
            return name
    raise ValueError("EPUB 缺少 OPF 封裝檔 (content.opf)")


def _sanitize_xml_id(raw_id: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(raw_id or "")).strip("_.-")
    if not cleaned:
        cleaned = fallback
    if not (cleaned[0].isalpha() or cleaned[0] == "_"):
        cleaned = f"i_{cleaned}"
    return cleaned


def _strip_timestamp_prefix(name: str) -> str:
    return re.sub(r"^(?:\d{10,16}[_-]+)+", "", name or "").strip()


def extract_first_epub_title(epub_path: Path) -> str:
    """Read `<dc:title>` from an EPUB file's OPF metadata, returning empty string on failure."""
    try:
        with zipfile.ZipFile(epub_path, "r") as archive:
            opf_entry = _find_opf_path(archive)
            opf_root = ET.fromstring(_read_archive_text(archive, opf_entry))
            dc_ns = "{http://purl.org/dc/elements/1.1/}"
            title_el = opf_root.find(f".//{dc_ns}title")
            if title_el is not None:
                return _clean_text("".join(title_el.itertext()))
    except Exception:
        pass
    return ""


def build_merged_download_filename(
    raw_title: Optional[str],
    default_stem: str = "merged_book",
    append_zh: bool = False,
) -> str:
    """Return clean UTF-8 `<title>.epub` (or `<title>.zh.epub`) without timestamp prefixes or duplicate extensions."""
    stem = Path(str(raw_title or "")).name.strip()
    if stem.lower().endswith(".epub"):
        stem = stem[:-5]
    stem = _strip_timestamp_prefix(stem)
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", stem).strip(" .")
    while stem.lower().endswith(".epub") or stem.lower().endswith(".zh"):
        if stem.lower().endswith(".epub"):
            stem = stem[:-5].strip(" .")
        elif stem.lower().endswith(".zh"):
            stem = stem[:-3].strip(" .")
    if not stem:
        stem = default_stem
    return f"{stem}.zh.epub" if append_zh else f"{stem}.epub"


def _detect_image_type(data: bytes, filename: Optional[str] = None) -> Tuple[str, str]:
    ext = Path(filename or "").suffix.lower()
    if ext in _IMAGE_MIME_BY_EXT:
        mime = _IMAGE_MIME_BY_EXT[ext]
        return mime, _EXT_BY_IMAGE_MIME[mime]
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", ".gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if b"<svg" in data[:512].lower():
        return "image/svg+xml", ".svg"
    return "image/jpeg", ".jpg"


def _count_nav_entries(entries: Iterable[_NavEntry]) -> int:
    return sum(1 + _count_nav_entries(e.children) for e in entries)


def _nav_depth(entries: Iterable[_NavEntry]) -> int:
    entries_list = list(entries)
    if not entries_list:
        return 1
    return 1 + max((_nav_depth(e.children) for e in entries_list if e.children), default=0)


class _LosslessEpubMerger:
    """Lossless EPUB merger preserving per-book subdirectories, styles, fonts, covers, and TOCs."""

    def __init__(
        self,
        *,
        title: Optional[str] = None,
        author: Optional[str] = None,
        language: Optional[str] = None,
        cover_bytes: Optional[bytes] = None,
        cover_filename: Optional[str] = None,
        strip_fonts: bool = False,
    ) -> None:
        self.book_uuid = str(uuid.uuid4())
        self.custom_title = _clean_text(title or "") if title else ""
        self.custom_author = _clean_text(author or "") if author else ""
        self.custom_language = _clean_text(language or "") if language else ""
        self.cover_bytes = cover_bytes
        self.cover_filename = cover_filename
        self.strip_fonts = bool(strip_fonts)
        self.fonts_removed = 0

        self.derived_title = ""
        self.author = self.custom_author
        self.language = self.custom_language
        self.files: Dict[str, bytes] = {}
        self.manifest: List[Dict[str, str]] = []
        self.spine: List[Tuple[str, str]] = []  # (new_id, linear_attr)
        self.guide: List[Tuple[str, str, str]] = []  # (type, title, href)
        self.nav: List[_NavEntry] = []
        self.primary_cover_id = ""
        self.fallback_cover_id = ""

    def merge(self, sources: Sequence[Union[Path, str, Tuple[Union[Path, str], str]]], output_path: Path) -> Dict[str, object]:
        normalized_sources: List[Tuple[Path, str]] = []
        for item in sources:
            if isinstance(item, tuple):
                p, label = Path(item[0]), str(item[1] or "")
            else:
                p, label = Path(item), ""
            if not p.exists() or not p.is_file():
                raise FileNotFoundError(f"找不到 EPUB 檔案: {p}")
            normalized_sources.append((p, label))

        if not normalized_sources:
            raise ValueError("至少需要 1 本 EPUB 檔案進行合併")

        for idx, (src_path, label) in enumerate(normalized_sources, start=1):
            self._merge_one_book(idx, src_path, label)

        if not self.spine:
            raise ValueError("選取的 EPUB 檔案中沒有可讀取的閱讀章節 (spine)")

        if self.cover_bytes:
            mime, ext = _detect_image_type(self.cover_bytes, self.cover_filename)
            cover_href = f"cover{ext}"
            self.files[cover_href] = self.cover_bytes
            self.manifest.append(
                {
                    "id": "master_cover",
                    "href": cover_href,
                    "media-type": mime,
                    "properties": "cover-image",
                }
            )
            self.primary_cover_id = "master_cover"

            cover_page_href = "cover.xhtml"
            while cover_page_href in self.files:
                cover_page_href = f"master_{cover_page_href}"
            cover_page_title = self.custom_title or self.derived_title or "封面"
            cover_xhtml_bytes = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<!DOCTYPE html>\n'
                '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-Hant">\n'
                '<head><meta charset="utf-8"/>'
                f'<title>{_xml_escape(cover_page_title)}</title>'
                '<style type="text/css">body{margin:0;padding:0;text-align:center;}img{max-width:100%;max-height:100vh;}</style>'
                '</head>\n'
                f'<body><div><img src="{_xml_escape(_encode_href(cover_href))}" alt="{_xml_escape(cover_page_title)}"/></div></body>\n'
                '</html>\n'
            ).encode("utf-8")
            self.files[cover_page_href] = cover_xhtml_bytes
            self.manifest.append(
                {
                    "id": "master_cover_page",
                    "href": cover_page_href,
                    "media-type": "application/xhtml+xml",
                    **({"properties": "svg"} if mime == "image/svg+xml" else {}),
                }
            )
            self.spine.insert(0, ("master_cover_page", "yes"))
            self.nav.insert(0, _NavEntry(title="封面", href=cover_page_href))
            self.guide = [g for g in self.guide if g[0].lower() != "cover"]
            self.guide.insert(0, ("cover", "封面", cover_page_href))
        elif self.fallback_cover_id:
            for item in self.manifest:
                if item["id"] == self.fallback_cover_id:
                    props = [p for p in item.get("properties", "").split() if p != "cover-image"]
                    props.append("cover-image")
                    item["properties"] = " ".join(props)
                    self.primary_cover_id = self.fallback_cover_id
                    break

        final_title = self.custom_title or self.derived_title or "Merged EPUB"
        final_author = self.author or "Unknown"
        final_lang = self.language or "zh-TW"

        self.manifest.append(
            {
                "id": "nav",
                "href": "nav.xhtml",
                "media-type": "application/xhtml+xml",
                "properties": "nav",
            }
        )
        self.manifest.append(
            {
                "id": "ncx",
                "href": "toc.ncx",
                "media-type": _NCX_MEDIA_TYPE,
            }
        )

        nav_bytes = self._build_nav(final_title, final_lang).encode("utf-8")
        ncx_bytes = self._build_ncx(final_title).encode("utf-8")
        opf_bytes = self._build_opf(final_title, final_author, final_lang).encode("utf-8")
        container_bytes = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
            '<rootfiles>'
            f'<rootfile full-path="{_EPUB_CONTENT_DIR}/content.opf" media-type="{_OPF_MEDIA_TYPE}"/>'
            '</rootfiles>'
            '</container>'
        ).encode("utf-8")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            prefix=".merge_",
            suffix=".epub.tmp",
            dir=str(output_path.parent),
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)

        try:
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(zipfile.ZipInfo("mimetype"), _MIMETYPE.encode("ascii"), compress_type=zipfile.ZIP_STORED)
                zf.writestr("META-INF/container.xml", container_bytes)
                zf.writestr(f"{_EPUB_CONTENT_DIR}/content.opf", opf_bytes)
                zf.writestr(f"{_EPUB_CONTENT_DIR}/nav.xhtml", nav_bytes)
                zf.writestr(f"{_EPUB_CONTENT_DIR}/toc.ncx", ncx_bytes)
                for href, data in self.files.items():
                    zf.writestr(f"{_EPUB_CONTENT_DIR}/{href}", data)
            self._verify_merged_epub(tmp_path)
            os.replace(tmp_path, output_path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        return {
            "title": final_title,
            "author": final_author,
            "language": final_lang,
            "uuid": self.book_uuid,
            "books_merged": len(normalized_sources),
            "spine_count": len(self.spine),
            "manifest_count": len(self.manifest),
            "toc_entries": _count_nav_entries(self.nav),
            "fonts_removed": self.fonts_removed,
        }

    def _merge_one_book(self, book_num: int, src_path: Path, label: str) -> None:
        book_prefix = f"book_{book_num:03d}"
        id_prefix = f"b{book_num:03d}_"

        with zipfile.ZipFile(src_path, "r") as archive:
            opf_entry = _find_opf_path(archive)
            opf_dir = posixpath.dirname(_normalize_path(opf_entry))
            if opf_dir == ".":
                opf_dir = ""
            opf_root = ET.fromstring(_read_archive_text(archive, opf_entry))

            # Metadata from first books (only fill if not overridden)
            dc_ns = "{http://purl.org/dc/elements/1.1/}"
            raw_title = _clean_text(
                "".join(opf_root.find(f".//{dc_ns}title").itertext())
                if opf_root.find(f".//{dc_ns}title") is not None
                else ""
            )
            fallback_name = _strip_timestamp_prefix(label or src_path.stem)
            book_title = raw_title or fallback_name or f"Book {book_num}"
            if not self.derived_title:
                self.derived_title = raw_title or fallback_name

            if not self.author:
                creator_el = opf_root.find(f".//{dc_ns}creator")
                if creator_el is not None:
                    c_text = _clean_text("".join(creator_el.itertext()))
                    if c_text:
                        self.author = c_text

            if not self.language:
                lang_el = opf_root.find(f".//{dc_ns}language")
                if lang_el is not None:
                    l_text = _clean_text("".join(lang_el.itertext()))
                    if l_text:
                        self.language = l_text

            raw_manifest = []
            for item in opf_root.findall(".//{*}manifest/{*}item"):
                raw_manifest.append(
                    {
                        "id": item.get("id", ""),
                        "href": item.get("href", ""),
                        "media-type": item.get("media-type", "application/octet-stream"),
                        "properties": item.get("properties", ""),
                    }
                )

            # Spine references
            spine_items: List[Tuple[str, str]] = []
            spine_id_set = set()
            for itemref in opf_root.findall(".//{*}spine/{*}itemref"):
                idref = itemref.get("idref", "")
                if idref:
                    spine_items.append((idref, itemref.get("linear", "")))
                    spine_id_set.add(idref)

            # Detect source declared cover ID (EPUB 3 cover-image or EPUB 2 <meta name="cover">)
            declared_cover_orig_id = ""
            for item in raw_manifest:
                if "cover-image" in item["properties"].split():
                    declared_cover_orig_id = item["id"]
                    break
            if not declared_cover_orig_id:
                for meta in opf_root.findall(".//{*}metadata/{*}meta"):
                    if (meta.get("name") or "").lower() == "cover" and meta.get("content"):
                        cand_ref = meta.get("content", "")
                        if any(it["id"] == cand_ref for it in raw_manifest):
                            declared_cover_orig_id = cand_ref
                            break
                        for it in raw_manifest:
                            if it["href"] == cand_ref and it["media-type"].startswith("image/"):
                                declared_cover_orig_id = it["id"]
                                break
                        if declared_cover_orig_id:
                            break

            # Determine archive entry paths for items we will copy into the merged book
            resolved_entries: List[Tuple[Dict[str, str], str]] = []
            for idx, item in enumerate(raw_manifest):
                href = item["href"]
                mtype = item["media-type"]
                props = item["properties"].split()
                if not href or mtype in (_NCX_MEDIA_TYPE, _OPF_MEDIA_TYPE):
                    continue
                if "nav" in props and item["id"] not in spine_id_set:
                    continue
                if self.strip_fonts and (
                    posixpath.splitext(href.lower())[1] in _FONT_SUFFIXES
                    or mtype.lower() in _FONT_MEDIA_TYPES
                    or mtype.lower().startswith("font/")
                ):
                    self.fonts_removed += 1
                    continue
                target_rel = _resolve_epub_href(opf_dir, href)
                matched = _find_archive_entry(archive, target_rel)
                if not matched:
                    continue
                resolved_entries.append((item, _normalize_path(matched)))

            if opf_dir and resolved_entries and all(
                entry.startswith(opf_dir + "/") for _, entry in resolved_entries
            ):
                strip_prefix = opf_dir + "/"
            else:
                strip_prefix = ""

            orig_id_to_new_id: Dict[str, str] = {}
            used_book_ids = set()
            entry_to_new_href: Dict[str, str] = {}
            used_hrefs = set(self.files.keys())

            for idx, (item, entry_name) in enumerate(resolved_entries):
                rel_in_book = entry_name[len(strip_prefix):] if strip_prefix else entry_name
                rel_in_book = rel_in_book.lstrip("/")
                new_href = f"{book_prefix}/{rel_in_book}"
                while new_href in used_hrefs:
                    p = posixpath.splitext(new_href)
                    new_href = f"{p[0]}_{idx}{p[1]}"
                used_hrefs.add(new_href)

                safe_orig_id = _sanitize_xml_id(item["id"], f"item_{idx}")
                new_id = f"{id_prefix}{safe_orig_id}"
                suffix_n = 1
                while new_id in used_book_ids:
                    new_id = f"{id_prefix}{safe_orig_id}_{suffix_n}"
                    suffix_n += 1
                used_book_ids.add(new_id)

                if item["id"]:
                    orig_id_to_new_id[item["id"]] = new_id
                entry_to_new_href[entry_name] = new_href

                filtered_props = [
                    p for p in item["properties"].split()
                    if p not in ("cover-image", "nav")
                ]
                manifest_entry = {
                    "id": new_id,
                    "href": new_href,
                    "media-type": item["media-type"],
                }
                if filtered_props:
                    manifest_entry["properties"] = " ".join(filtered_props)

                raw_bytes = archive.read(entry_name)
                if self.cover_bytes and (
                    (entry_name.lower().endswith("cover.svg") and b"KTALE EDITION" in raw_bytes)
                    or (entry_name.lower().endswith(("cover.xhtml", "cover.html")) and b"cover.svg" in raw_bytes)
                ):
                    orig_id_to_new_id.pop(item["id"], None)
                    entry_to_new_href.pop(entry_name, None)
                    continue

                if self.strip_fonts and (
                    item["media-type"].lower() == "text/css"
                    or entry_name.lower().endswith(".css")
                ):
                    try:
                        css_text = raw_bytes.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        css_text = raw_bytes.decode("utf-8", errors="replace")
                    css_text = _FONT_FACE_RE.sub("", css_text)
                    raw_bytes = css_text.encode("utf-8")

                self.files[new_href] = raw_bytes
                self.manifest.append(manifest_entry)

                if not self.fallback_cover_id and item["id"] == declared_cover_orig_id:
                    self.fallback_cover_id = new_id

            # Append spine entries for this book preserving original reading position & linear attr
            id_to_href = {m["id"]: m["href"] for m in self.manifest}
            book_spine_hrefs: List[str] = []
            for idref, linear in spine_items:
                new_id = orig_id_to_new_id.get(idref)
                if not new_id:
                    continue
                self.spine.append((new_id, linear))
                if new_id in id_to_href:
                    book_spine_hrefs.append(id_to_href[new_id])

            # Remap <guide> references cleanly (keep at most one type="cover" on master guide)
            has_cover_guide = any(g[0].lower() == "cover" for g in self.guide)
            for ref in opf_root.findall(".//{*}guide/{*}reference"):
                rtype = ref.get("type", "")
                rtitle = ref.get("title", "")
                rhref = ref.get("href", "")
                if not rtype or not rhref:
                    continue
                if rtype.lower() == "cover" and has_cover_guide:
                    continue
                mapped = self._remap_toc_href(rhref, opf_dir, entry_to_new_href)
                if mapped:
                    self.guide.append((rtype, rtitle, mapped))
                    if rtype.lower() == "cover":
                        has_cover_guide = True

            # Extract and nest TOC under top-level book entry pointing to book's first spine page
            ncx_entries = self._extract_ncx(archive, opf_dir, raw_manifest, opf_root, entry_to_new_href)
            nav_entries = self._extract_nav(archive, opf_dir, raw_manifest, entry_to_new_href)
            children = (
                nav_entries
                if _count_nav_entries(nav_entries) > _count_nav_entries(ncx_entries)
                else ncx_entries
            )
            landing_href = book_spine_hrefs[0] if book_spine_hrefs else (children[0].href if children else "")
            if landing_href:
                if not children and len(book_spine_hrefs) > 1:
                    children = tuple(
                        _NavEntry(title=posixpath.basename(h), href=h)
                        for h in book_spine_hrefs
                    )
                self.nav.append(
                    _NavEntry(
                        title=book_title,
                        href=landing_href,
                        children=children,
                    )
                )

    def _remap_toc_href(
        self,
        raw_href: str,
        base_dir: str,
        entry_to_new_href: Mapping[str, str],
    ) -> str:
        if not raw_href:
            return ""
        path_part, sep, frag_part = raw_href.partition("#")
        if path_part.startswith(("http://", "https://", "mailto:")):
            return ""
        resolved = _resolve_epub_href(base_dir, path_part)
        if not resolved:
            return ""
        mapped = entry_to_new_href.get(resolved)
        if not mapped:
            # Try NFC/unquoted comparison fallback
            for k, v in entry_to_new_href.items():
                if _normalize_path(k) == _normalize_path(resolved):
                    mapped = v
                    break
        if not mapped:
            return ""
        return f"{mapped}{sep}{frag_part}" if sep else mapped

    def _extract_ncx(
        self,
        archive: zipfile.ZipFile,
        opf_dir: str,
        raw_manifest: List[Dict[str, str]],
        opf_root: ET.Element,
        entry_to_new_href: Mapping[str, str],
    ) -> Tuple[_NavEntry, ...]:
        spine_el = opf_root.find(".//{*}spine")
        toc_id = spine_el.get("toc", "") if spine_el is not None else ""
        ncx_href = ""
        if toc_id:
            for item in raw_manifest:
                if item["id"] == toc_id and item["href"]:
                    ncx_href = item["href"]
                    break
        if not ncx_href:
            for item in raw_manifest:
                if item["media-type"] == _NCX_MEDIA_TYPE and item["href"]:
                    ncx_href = item["href"]
                    break
        if not ncx_href:
            return ()

        ncx_entry = _find_archive_entry(archive, _resolve_epub_href(opf_dir, ncx_href))
        if not ncx_entry:
            return ()
        try:
            root = ET.fromstring(_read_archive_text(archive, ncx_entry))
        except ET.ParseError:
            return ()

        ncx_dir = posixpath.dirname(_normalize_path(ncx_entry))
        ncx_dir = "" if ncx_dir == "." else ncx_dir
        nav_map = root.find(".//{*}navMap")
        if nav_map is None:
            return ()

        def parse_point(node: ET.Element) -> Optional[_NavEntry]:
            label = _clean_text(
                "".join(t.text or "" for t in node.findall("./{*}navLabel/{*}text"))
            )
            content = node.find("./{*}content")
            src = content.get("src", "") if content is not None else ""
            href = self._remap_toc_href(src, ncx_dir, entry_to_new_href)
            kids = tuple(
                c for ch in list(node)
                if _local_name(ch.tag) == "navPoint"
                for c in [parse_point(ch)]
                if c is not None
            )
            if not href and kids:
                href = kids[0].href
            if not href:
                return None
            return _NavEntry(title=label or posixpath.basename(_strip_href_suffix(href)), href=href, children=kids)

        return tuple(
            e for np in list(nav_map)
            if _local_name(np.tag) == "navPoint"
            for e in [parse_point(np)]
            if e is not None
        )

    def _extract_nav(
        self,
        archive: zipfile.ZipFile,
        opf_dir: str,
        raw_manifest: List[Dict[str, str]],
        entry_to_new_href: Mapping[str, str],
    ) -> Tuple[_NavEntry, ...]:
        nav_href = ""
        for item in raw_manifest:
            if "nav" in item["properties"].split() and item["href"]:
                nav_href = item["href"]
                break
        if not nav_href:
            return ()

        nav_entry = _find_archive_entry(archive, _resolve_epub_href(opf_dir, nav_href))
        if not nav_entry:
            return ()
        try:
            root = ET.fromstring(_replace_named_entities(_read_archive_text(archive, nav_entry)))
        except ET.ParseError:
            return ()

        nav_dir = posixpath.dirname(_normalize_path(nav_entry))
        nav_dir = "" if nav_dir == "." else nav_dir

        toc_nav = None
        for node in root.iter():
            if _local_name(node.tag) == "nav":
                etype = node.get("{http://www.idpf.org/2007/ops}type", "") or node.get("epub:type", "")
                if "toc" in etype.split():
                    toc_nav = node
                    break
        if toc_nav is None:
            return ()
        ol = next((ch for ch in list(toc_nav) if _local_name(ch.tag) == "ol"), None)
        if ol is None:
            return ()

        def parse_li(li: ET.Element) -> Optional[_NavEntry]:
            href = ""
            title = ""
            kids: Tuple[_NavEntry, ...] = ()
            for ch in list(li):
                tag = _local_name(ch.tag)
                if tag == "a" and not href:
                    href = self._remap_toc_href(ch.get("href", ""), nav_dir, entry_to_new_href)
                    title = _clean_text("".join(ch.itertext()))
                elif tag == "span" and not title:
                    title = _clean_text("".join(ch.itertext()))
                elif tag == "ol":
                    kids = tuple(
                        c for sub_li in list(ch)
                        if _local_name(sub_li.tag) == "li"
                        for c in [parse_li(sub_li)]
                        if c is not None
                    )
            if not href and kids:
                href = kids[0].href
            if not href:
                return None
            return _NavEntry(title=title or posixpath.basename(_strip_href_suffix(href)), href=href, children=kids)

        return tuple(
            e for li in list(ol)
            if _local_name(li.tag) == "li"
            for e in [parse_li(li)]
            if e is not None
        )

    def _build_opf(self, title: str, author: str, language: str) -> str:
        modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        manifest_rows = []
        for item in self.manifest:
            props = f' properties="{_xml_escape(item["properties"])}"' if item.get("properties") else ""
            manifest_rows.append(
                f'  <item id="{_xml_escape(item["id"])}" '
                f'href="{_xml_escape(_encode_href(item["href"]))}" '
                f'media-type="{_xml_escape(item["media-type"])}"{props}/>'
            )

        spine_rows = []
        for idref, linear in self.spine:
            lin_attr = f' linear="{_xml_escape(linear)}"' if linear else ""
            spine_rows.append(f'  <itemref idref="{_xml_escape(idref)}"{lin_attr}/>')

        cover_meta = (
            f'\n  <meta name="cover" content="{_xml_escape(self.primary_cover_id)}"/>'
            if self.primary_cover_id
            else ""
        )

        guide_block = ""
        if self.guide:
            guide_rows = []
            for rtype, rtitle, rhref in self.guide:
                t_attr = f' title="{_xml_escape(rtitle)}"' if rtitle else ""
                guide_rows.append(
                    f'  <reference type="{_xml_escape(rtype)}"{t_attr} href="{_xml_escape(_encode_href(rhref))}"/>'
                )
            guide_block = "\n<guide>\n" + "\n".join(guide_rows) + "\n</guide>"

        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'unique-identifier="uid" version="3.0">\n'
            '<metadata>\n'
            f'  <dc:identifier id="uid">urn:uuid:{_xml_escape(self.book_uuid)}</dc:identifier>\n'
            f'  <dc:title>{_xml_escape(title)}</dc:title>\n'
            f'  <dc:language>{_xml_escape(language)}</dc:language>\n'
            f'  <dc:creator>{_xml_escape(author)}</dc:creator>\n'
            f'  <meta property="dcterms:modified">{modified}</meta>'
            f'{cover_meta}\n'
            '</metadata>\n'
            '<manifest>\n'
            + "\n".join(manifest_rows)
            + '\n</manifest>\n'
            '<spine toc="ncx">\n'
            + "\n".join(spine_rows)
            + '\n</spine>'
            + guide_block
            + '\n</package>'
        )

    def _build_nav(self, title: str, language: str) -> str:
        def render_entry(entry: _NavEntry) -> str:
            kids_html = "".join(render_entry(c) for c in entry.children)
            sub_ol = f"<ol>{kids_html}</ol>" if kids_html else ""
            return (
                f'<li><a href="{_xml_escape(_encode_href(entry.href))}">'
                f'{_xml_escape(entry.title)}</a>{sub_ol}</li>'
            )

        rows = "".join(render_entry(e) for e in self.nav)
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" '
            f'lang="{_xml_escape(language)}">\n'
            f'<head><meta charset="utf-8"/><title>{_xml_escape(title)}</title></head>\n'
            f'<body><nav epub:type="toc" id="toc"><h1>目錄</h1><ol>{rows}</ol></nav></body>\n'
            '</html>'
        )

    def _build_ncx(self, title: str) -> str:
        play = 1

        def render_point(entry: _NavEntry) -> str:
            nonlocal play
            cur = play
            play += 1
            kids_xml = "".join(render_point(c) for c in entry.children)
            return (
                f'<navPoint id="nav-{cur}" playOrder="{cur}">'
                f'<navLabel><text>{_xml_escape(entry.title)}</text></navLabel>'
                f'<content src="{_xml_escape(_encode_href(entry.href))}"/>'
                f'{kids_xml}</navPoint>'
            )

        nav_points = "".join(render_point(e) for e in self.nav)
        depth = _nav_depth(self.nav)
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
            '<head>\n'
            f'  <meta name="dtb:uid" content="urn:uuid:{_xml_escape(self.book_uuid)}"/>\n'
            f'  <meta name="dtb:depth" content="{depth}"/>\n'
            '  <meta name="dtb:totalPageCount" content="0"/>\n'
            '  <meta name="dtb:maxPageNumber" content="0"/>\n'
            '</head>\n'
            f'<docTitle><text>{_xml_escape(title)}</text></docTitle>\n'
            f'<navMap>{nav_points}</navMap>\n'
            '</ncx>'
        )

    @staticmethod
    def _verify_merged_epub(epub_path: Path) -> None:
        with zipfile.ZipFile(epub_path, "r") as zf:
            infos = zf.infolist()
            if not infos or infos[0].filename != "mimetype":
                raise ValueError("EPUB 格式錯誤：mimetype 必須為第 1 個項目")
            if infos[0].compress_type != zipfile.ZIP_STORED:
                raise ValueError("EPUB 格式錯誤：mimetype 必須未壓縮 (ZIP_STORED)")
            opf_path = f"{_EPUB_CONTENT_DIR}/content.opf"
            opf_root = ET.fromstring(_read_archive_text(zf, opf_path))
            cover_prop_count = 0
            manifest_entries = set()
            for item in opf_root.findall(".//{*}manifest/{*}item"):
                href = urllib.parse.unquote(item.get("href", ""))
                full = f"{_EPUB_CONTENT_DIR}/{href}"
                manifest_entries.add(full)
                if "cover-image" in (item.get("properties") or "").split():
                    cover_prop_count += 1
            if cover_prop_count > 1:
                raise ValueError("EPUB 規範錯誤：manifest 不可有多個 cover-image")
            archive_data_entries = {
                info.filename for info in infos
                if info.filename not in ("mimetype", "META-INF/container.xml", opf_path)
            }
            if archive_data_entries != manifest_entries:
                extra = archive_data_entries - manifest_entries
                missing = manifest_entries - archive_data_entries
                raise ValueError(f"EPUB manifest 與壓縮內容不一致: extra={extra}, missing={missing}")


def merge_epubs(
    sources: Sequence[Union[Path, str, Tuple[Union[Path, str], str]]],
    output_path: Union[Path, str],
    *,
    title: Optional[str] = None,
    author: Optional[str] = None,
    language: Optional[str] = None,
    cover_bytes: Optional[bytes] = None,
    cover_filename: Optional[str] = None,
    strip_fonts: bool = False,
) -> Dict[str, object]:
    """Merge 2+ EPUBs losslessly into `output_path` and return summary metadata."""
    merger = _LosslessEpubMerger(
        title=title,
        author=author,
        language=language,
        cover_bytes=cover_bytes,
        cover_filename=cover_filename,
        strip_fonts=strip_fonts,
    )
    return merger.merge(sources, Path(output_path))
