# -*- coding: utf-8 -*-
"""
Korean <-> Chinese dialogue quote restorer for EPUB and TXT (preserving 100% of EPUB CSS/HTML/assets).

Supports:
- Pairwise inline restoration during live translation / retranslation (`restore_pair_dialogue_quote`).
- Cross-format post-translation restoration for previously translated EPUB/TXT files:
  EPUB <-> EPUB, TXT <-> TXT, TXT <-> EPUB, EPUB <-> TXT.
- Chapter-aligned + +/-2 sliding-window paragraph matching to prevent minor line drift from
  cascading misalignment across chapters.
- Surgical leaf-block Text Node modification only: XML declarations, DOCTYPE, `<head>`,
  CSS stylesheets, fonts, images, OPF, NCX, NAV, inline `<span>`/`<em>`/`<ruby>` styles and
  class attributes remain untouched.
"""
from __future__ import annotations

import os
import re
import tempfile
import zipfile
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple, Union

from bs4 import BeautifulSoup, NavigableString

from epub.epub_merger import _find_archive_entry, _local_name, _resolve_epub_href
from quality.batch_replacement import (
    MAX_STORED_OCCURRENCES_PER_RULE,
    FileReplacementResult,
    ReplacementOccurrence,
    _atomic_write_bytes,
    _read_text_preserving_encoding,
    _should_skip_navigable_string,
)

_BLOCK_TAGS = ("p", "li", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6")
_BLOCK_TAG_SET = frozenset(_BLOCK_TAGS)

_QUOTE_STYLE_MAPS: Dict[str, Dict[str, Tuple[str, str]]] = {
    "traditional": {
        '"': ("「", "」"),
        "“": ("「", "」"),
        "「": ("「", "」"),
        "'": ("『", "』"),
        "‘": ("『", "』"),
        "『": ("『", "』"),
    },
    "simplified": {
        '"': ("“", "”"),
        "“": ("“", "”"),
        "「": ("“", "”"),
        "'": ("‘", "’"),
        "‘": ("‘", "’"),
        "『": ("‘", "’"),
    },
}

_EXPECTED_KO_CLOSE = {
    '"': '"',
    "“": "”",
    "「": "」",
    "'": "'",
    "‘": "’",
    "『": "』",
}

_ZH_QUOTE_CHARS = frozenset("「」『』“”‘’\"'")
_TRAILING_AFTER_QUOTE = frozenset(".!?…~。！？")


def _normalize_ws(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def detect_wrapped_quote(ko_text: str, *, quote_style: str = "traditional") -> Optional[Tuple[str, str]]:
    """
    Detect if a Korean paragraph starts with an opening dialogue quote and ends with its matching close quote.
    Returns (target_open_quote, target_close_quote) or None.
    """
    t = _normalize_ws(ko_text)
    if len(t) < 2:
        return None
    style_map = _QUOTE_STYLE_MAPS.get(
        "simplified" if str(quote_style).lower() == "simplified" else "traditional"
    )
    first = t[0]
    if first not in style_map:
        return None
    expected = _EXPECTED_KO_CLOSE[first]
    last = t[-1]
    if last == expected:
        return style_map[first]
    if len(t) >= 3 and t[-2] == expected and last in _TRAILING_AFTER_QUOTE:
        return style_map[first]
    return None


def has_zh_quote(zh_text: str) -> bool:
    """Return True if the Chinese paragraph already has opening & closing dialogue quotes at its edges."""
    t = _normalize_ws(zh_text)
    if not t:
        return True
    has_open = any(ch in _ZH_QUOTE_CHARS for ch in t[:2])
    has_close = any(ch in _ZH_QUOTE_CHARS for ch in t[-2:])
    return has_open and has_close


def restore_pair_dialogue_quote(
    ko_text: str,
    zh_text: str,
    *,
    quote_style: str = "traditional",
) -> Tuple[str, Optional[Tuple[str, str]]]:
    """Restore outer dialogue quotes onto a translated Chinese string when Korean had them and Chinese dropped them."""
    if not ko_text or not zh_text or not str(zh_text).strip():
        return zh_text, None
    q = detect_wrapped_quote(ko_text, quote_style=quote_style)
    if not q or has_zh_quote(zh_text):
        return zh_text, None
    s = str(zh_text)
    l_stripped = s.lstrip()
    l_pad = s[: len(s) - len(l_stripped)]
    r_stripped = l_stripped.rstrip()
    r_pad = l_stripped[len(r_stripped):]
    return f"{l_pad}{q[0]}{r_stripped}{q[1]}{r_pad}", q


def _is_leaf_block(tag) -> bool:
    return not any(child.name in _BLOCK_TAG_SET for child in tag.find_all(_BLOCK_TAGS))


def _get_spine_xhtml_paths(zf: zipfile.ZipFile) -> List[str]:
    """Return EPUB spine HTML/XHTML paths resolved safely via META-INF/container.xml -> OPF."""
    import xml.etree.ElementTree as ET

    names = zf.namelist()
    opf_path = ""
    if "META-INF/container.xml" in names:
        try:
            c_root = ET.fromstring(zf.read("META-INF/container.xml"))
            for elem in c_root.iter():
                if _local_name(elem.tag) == "rootfile" and elem.attrib.get("full-path"):
                    opf_path = elem.attrib["full-path"]
                    break
        except Exception:
            opf_path = ""
    if not opf_path:
        opf_path = next((n for n in names if n.lower().endswith(".opf")), "") or ""

    opf_entry = _find_archive_entry(zf, opf_path) if opf_path else None
    if not opf_entry:
        return sorted(n for n in names if n.lower().endswith((".xhtml", ".html", ".htm")))

    opf_dir = os.path.dirname(opf_entry).replace("\\", "/")
    try:
        opf_root = ET.fromstring(zf.read(opf_entry))
    except Exception:
        return sorted(n for n in names if n.lower().endswith((".xhtml", ".html", ".htm")))

    manifest: Dict[str, Tuple[str, str]] = {}
    for elem in opf_root.iter():
        if _local_name(elem.tag).lower() != "item":
            continue
        iid = elem.attrib.get("id") or ""
        href = elem.attrib.get("href") or ""
        props = elem.attrib.get("properties") or ""
        if iid and href:
            resolved = _resolve_epub_href(opf_dir, href)
            entry = _find_archive_entry(zf, resolved)
            if entry:
                manifest[iid] = (entry, props)

    ordered: List[str] = []
    for elem in opf_root.iter():
        if _local_name(elem.tag).lower() != "itemref":
            continue
        ref = elem.attrib.get("idref") or ""
        if ref in manifest:
            entry, props = manifest[ref]
            if "nav" in props.split():
                continue
            if entry.lower().endswith((".xhtml", ".html", ".htm")) and entry not in ordered:
                ordered.append(entry)

    return ordered or sorted(n for n in names if n.lower().endswith((".xhtml", ".html", ".htm")))


def _split_xhtml_header(markup: str) -> Tuple[str, str]:
    header_match = re.match(
        r"^(\s*(?:<\?xml\b[^>]*\?>\s*)?(?:<!DOCTYPE\b[^>]*>\s*)?)",
        markup,
        flags=re.IGNORECASE | re.DOTALL,
    )
    prefix_header = header_match.group(1) if header_match else ""
    return prefix_header, markup[len(prefix_header):]


def _extract_epub_chapters_paragraphs(path: Path) -> List[List[str]]:
    """Extract non-empty leaf block paragraph strings grouped by spine XHTML file."""
    chapters: List[List[str]] = []
    with zipfile.ZipFile(path, "r") as zf:
        for html_path in _get_spine_xhtml_paths(zf):
            raw = zf.read(html_path).decode("utf-8", errors="replace")
            _, body_markup = _split_xhtml_header(raw)
            soup = BeautifulSoup(body_markup, "html.parser")
            root = soup.body if soup.body is not None else soup
            paras: List[str] = []
            for tag in root.find_all(_BLOCK_TAGS):
                if _is_leaf_block(tag):
                    t = _normalize_ws(tag.get_text(" ", strip=True))
                    if t:
                        paras.append(t)
            chapters.append(paras)
    return chapters


def _extract_txt_paragraphs(path: Path) -> List[str]:
    text, _, _ = _read_text_preserving_encoding(str(path))
    return [line.strip() for line in text.splitlines() if line.strip()]


def _add_quotes_to_tag(tag, open_q: str, close_q: str) -> bool:
    """Insert open_q / close_q into the first and last visible text nodes, leaving all HTML/CSS intact."""
    text_nodes = [
        n for n in tag.descendants
        if isinstance(n, NavigableString) and not _should_skip_navigable_string(n) and str(n).strip()
    ]
    if not text_nodes:
        return False

    first_node = text_nodes[0]
    first_str = str(first_node)
    l_stripped = first_str.lstrip()
    l_pad = first_str[: len(first_str) - len(l_stripped)]
    first_node.replace_with(NavigableString(l_pad + open_q + l_stripped))

    # Re-read last text node cleanly (first and last may be the exact same node)
    updated_nodes = [
        n for n in tag.descendants
        if isinstance(n, NavigableString) and not _should_skip_navigable_string(n) and str(n).strip()
    ]
    last_node = updated_nodes[-1]
    last_str = str(last_node)
    r_stripped = last_str.rstrip()
    r_pad = last_str[len(r_stripped):]
    last_node.replace_with(NavigableString(r_stripped + close_q + r_pad))
    return True


def _pick_aligned_ko_quote(
    ko_paras: Sequence[str],
    zh_idx: int,
    zh_total: int,
    zh_text: str,
    *,
    quote_style: str,
    zh_has_heading_offset: bool = False,
) -> Optional[Tuple[str, str]]:
    """
    Match `zh_idx` against `ko_paras` with exact 1-to-1 preference when paragraph counts match,
    falling back to a small proportional +/-2 window only when counts diverge.
    """
    if not ko_paras:
        return None
    if len(ko_paras) == zh_total and not zh_has_heading_offset:
        return detect_wrapped_quote(ko_paras[zh_idx], quote_style=quote_style)

    # Approximate proportional center + look in [-2..+2] window favoring quoted matches
    if zh_total > 0 and len(ko_paras) != zh_total:
        center = int(round(zh_idx * (len(ko_paras) / max(zh_total, 1))))
    else:
        center = zh_idx
    center = max(0, min(len(ko_paras) - 1, center))

    q_exact = detect_wrapped_quote(ko_paras[center], quote_style=quote_style)
    if q_exact:
        return q_exact

    # Only probe +/-2 when paragraph counts differ slightly
    if abs(len(ko_paras) - zh_total) <= max(3, int(len(ko_paras) * 0.08)):
        zh_len = max(len(_normalize_ws(zh_text)), 1)
        best_q = None
        best_dist = 99
        for delta in (-1, 1, -2, 2):
            cand_i = center + delta
            if 0 <= cand_i < len(ko_paras):
                q = detect_wrapped_quote(ko_paras[cand_i], quote_style=quote_style)
                if not q:
                    continue
                ko_len = max(len(_normalize_ws(ko_paras[cand_i])), 1)
                ratio = zh_len / ko_len
                if 0.25 <= ratio <= 2.2 and abs(delta) < best_dist:
                    best_dist = abs(delta)
                    best_q = q
        return best_q
    return None


def restore_quotes_between_files(
    ko_path: Union[str, Path],
    zh_in_path: Union[str, Path],
    zh_out_path: Optional[Union[str, Path]] = None,
    *,
    dry_run: bool = False,
    quote_style: str = "traditional",
    display_name: Optional[str] = None,
    max_occurrences: int = 200,
) -> FileReplacementResult:
    """
    Compare a Korean source file (.epub/.txt) with a Chinese translated file (.epub/.txt)
    and restore missing dialogue quotes onto Chinese paragraphs while preserving all EPUB CSS/HTML.
    If `zh_out_path` is None and `dry_run=False`, edits `zh_in_path` atomically in-place.
    """
    ko_p = Path(ko_path)
    zh_p = Path(zh_in_path)
    out_p = Path(zh_out_path) if zh_out_path else zh_p
    fname = display_name or zh_p.name

    ko_is_epub = ko_p.suffix.lower() == ".epub"
    zh_is_epub = zh_p.suffix.lower() == ".epub"

    ko_chapters = _extract_epub_chapters_paragraphs(ko_p) if ko_is_epub else [_extract_txt_paragraphs(ko_p)]
    ko_flat = [p for ch in ko_chapters for p in ch]

    occurrences: List[ReplacementOccurrence] = []

    if not zh_is_epub:
        raw_text, encoding, has_bom = _read_text_preserving_encoding(str(zh_p))
        raw_lines = raw_text.splitlines()
        non_empty_idx = [i for i, line in enumerate(raw_lines) if line.strip()]
        zh_total = len(non_empty_idx)
        fixed = 0

        for p_idx, line_idx in enumerate(non_empty_idx):
            orig_line = raw_lines[line_idx]
            if has_zh_quote(orig_line):
                continue
            q = _pick_aligned_ko_quote(
                ko_flat,
                p_idx,
                zh_total,
                orig_line,
                quote_style=quote_style,
            )
            if not q:
                continue
            s = orig_line
            l_pad = s[: len(s) - len(s.lstrip())]
            r_stripped = s.lstrip().rstrip()
            r_pad = s[len(l_pad) + len(r_stripped):]
            new_line = f"{l_pad}{q[0]}{r_stripped}{q[1]}{r_pad}"
            if new_line != orig_line:
                raw_lines[line_idx] = new_line
                fixed += 1
                if len(occurrences) < max_occurrences:
                    occurrences.append(
                        ReplacementOccurrence(
                            rule_index=0,
                            src=f"補回對話引號 {q[0]}…{q[1]}",
                            dst=f"{q[0]}{q[1]}",
                            regex=False,
                            case_sensitive=True,
                            before_context="",
                            match_text=r_stripped[:60],
                            after_context="",
                            replacement_text=f"{q[0]}{r_stripped[:60]}{q[1]}",
                            file_name=fname,
                            location=f"第 {p_idx + 1} 段",
                        )
                    )

        changed = fixed > 0
        if not dry_run and changed:
            newline = "\r\n" if "\r\n" in raw_text else "\n"
            out_text = newline.join(raw_lines) + (newline if raw_text.endswith(("\n", "\r")) else "")
            out_enc = "utf-8-sig" if (has_bom and encoding.lower() in ("utf-8", "utf-8-sig")) else encoding
            try:
                encoded = out_text.encode(out_enc)
            except UnicodeEncodeError:
                encoded = out_text.encode("utf-8-sig" if has_bom else "utf-8")
            _atomic_write_bytes(str(out_p), encoded)

        return FileReplacementResult(
            file_path=str(out_p),
            file_name=fname,
            replacement_count=fixed,
            changed=changed,
            errors=[],
            occurrences=occurrences,
        )

    # EPUB target: preserve 100% of XML headers, DOCTYPE, CSS, fonts, images, OPF, NCX, NAV
    fixed = 0
    replacements_by_member: Dict[str, bytes] = {}
    tmp_zip_to_replace: Optional[str] = None

    with zipfile.ZipFile(zh_p, "r") as zin:
        spine_files = _get_spine_xhtml_paths(zin)
        # Inspect leaf block counts per chapter first so chapter-to-chapter alignment works accurately
        zh_chapter_paras: List[List[str]] = []
        parsed_chapters: Dict[str, Tuple[str, BeautifulSoup, List]] = {}
        for member in spine_files:
            raw_str = zin.read(member).decode("utf-8", errors="replace")
            prefix_header, body_markup = _split_xhtml_header(raw_str)
            soup = BeautifulSoup(body_markup, "html.parser")
            root = soup.body if soup.body is not None else soup
            tags = []
            texts = []
            for tag in root.find_all(_BLOCK_TAGS):
                if _is_leaf_block(tag):
                    t = _normalize_ws(tag.get_text(" ", strip=True))
                    if t:
                        tags.append(tag)
                        texts.append(t)
            zh_chapter_paras.append(texts)
            parsed_chapters[member] = (prefix_header, soup, tags)

        use_chapter_alignment = (
            ko_is_epub
            and len(ko_chapters) == len(spine_files)
            and len(spine_files) > 0
        )

        global_zh_total = sum(len(x) for x in zh_chapter_paras)
        global_idx = 0

        for ch_idx, member in enumerate(spine_files):
            prefix_header, soup, tags = parsed_chapters[member]
            texts = zh_chapter_paras[ch_idx]
            ch_modified = False
            ko_pool = ko_chapters[ch_idx] if use_chapter_alignment else ko_flat
            pool_total = len(texts) if use_chapter_alignment else global_zh_total

            for local_i, (tag, zh_text) in enumerate(zip(tags, texts)):
                lookup_i = local_i if use_chapter_alignment else global_idx
                global_idx += 1
                if has_zh_quote(zh_text):
                    continue
                q = _pick_aligned_ko_quote(
                    ko_pool,
                    lookup_i,
                    pool_total,
                    zh_text,
                    quote_style=quote_style,
                )
                if not q:
                    continue
                if _add_quotes_to_tag(tag, q[0], q[1]):
                    fixed += 1
                    ch_modified = True
                    if len(occurrences) < max_occurrences:
                        snippet = zh_text[:60]
                        occurrences.append(
                            ReplacementOccurrence(
                                rule_index=0,
                                src=f"補回對話引號 {q[0]}…{q[1]}",
                                dst=f"{q[0]}{q[1]}",
                                regex=False,
                                case_sensitive=True,
                                before_context="",
                                match_text=snippet,
                                after_context="",
                                replacement_text=f"{q[0]}{snippet}{q[1]}",
                                file_name=fname,
                                location=member,
                            )
                        )

            if ch_modified:
                replacements_by_member[member] = (prefix_header + str(soup)).encode("utf-8")

        if not dry_run and (replacements_by_member or out_p != zh_p):
            dest_parent = out_p.resolve().parent
            dest_parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_zip = tempfile.mkstemp(prefix=".ktale_qrest_", suffix=".epub", dir=str(dest_parent))
            os.close(fd)
            try:
                infos = zin.infolist()
                with zipfile.ZipFile(tmp_zip, "w") as zout:
                    for info in infos:
                        if info.filename == "mimetype":
                            zout.writestr("mimetype", zin.read("mimetype"), compress_type=zipfile.ZIP_STORED)
                            break
                    for info in infos:
                        if info.filename == "mimetype":
                            continue
                        data = replacements_by_member.get(info.filename)
                        if data is None:
                            data = zin.read(info.filename)
                        new_info = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                        new_info.compress_type = (
                            zipfile.ZIP_DEFLATED if info.compress_type != zipfile.ZIP_STORED else zipfile.ZIP_STORED
                        )
                        zout.writestr(new_info, data)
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
            os.replace(tmp_zip_to_replace, str(out_p))
        finally:
            if os.path.exists(tmp_zip_to_replace):
                try:
                    os.remove(tmp_zip_to_replace)
                except OSError:
                    pass

    return FileReplacementResult(
        file_path=str(out_p),
        file_name=fname,
        replacement_count=fixed,
        changed=bool(replacements_by_member),
        errors=[],
        occurrences=occurrences,
    )


def summarize_quote_results(
    results: Iterable[FileReplacementResult],
) -> Dict[str, object]:
    """Build structured report payload compatible with KTale batch-replacement preview cards."""
    file_items = list(results)
    by_quote: Dict[str, Dict[str, object]] = {}
    all_errors: List[str] = []

    for r in file_items:
        for err in r.errors:
            if err not in all_errors:
                all_errors.append(err)
        for occ in r.occurrences:
            key = occ.dst or occ.src or "quotes"
            entry = by_quote.get(key)
            if entry is None:
                entry = {
                    "rule_index": len(by_quote),
                    "src": occ.src,
                    "dst": occ.dst,
                    "regex": False,
                    "case_sensitive": True,
                    "match_count": 0,
                    "occurrences": [],
                }
                by_quote[key] = entry
            entry["match_count"] += 1
            if len(entry["occurrences"]) < MAX_STORED_OCCURRENCES_PER_RULE:
                entry["occurrences"].append(occ.to_dict())

    rule_summaries = list(by_quote.values())
    files_summary = [
        {
            "file_name": r.file_name,
            "replacement_count": r.replacement_count,
            "changed": r.changed,
            "errors": list(r.errors),
        }
        for r in file_items
    ]
    total_replacements = sum(r.replacement_count for r in file_items)
    changed_files = sum(1 for r in file_items if r.changed)

    return {
        "total_files": len(file_items),
        "changed_files": changed_files,
        "total_replacements": total_replacements,
        "errors": all_errors,
        "files": files_summary,
        "rule_summaries": rule_summaries,
    }
