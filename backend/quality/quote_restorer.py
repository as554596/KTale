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

_OPEN_EDGE_QUOTES = frozenset("「『“‘\"'")
_CLOSE_EDGE_QUOTES = frozenset("」』”’\"'")
_ZH_QUOTE_CHARS = _OPEN_EDGE_QUOTES | _CLOSE_EDGE_QUOTES
_TRAILING_AFTER_QUOTE = frozenset(".!?…~。！？")


def _normalize_ws(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _detect_zh_edge_quotes(zh_text: str) -> Tuple[bool, bool]:
    """Return (has_open_quote, has_close_quote) near the outer edges of Chinese text."""
    t = _normalize_ws(zh_text)
    if not t:
        return True, True
    has_open = any(ch in _OPEN_EDGE_QUOTES for ch in t[:2])
    has_close = any(ch in _CLOSE_EDGE_QUOTES for ch in t[-2:])
    return has_open, has_close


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
    has_open, has_close = _detect_zh_edge_quotes(zh_text)
    return has_open and has_close


def _normalize_and_complete_edge_string(text: str, open_q: str, close_q: str) -> str:
    """Add only the missing opening/closing quote and replace any mismatched half-quote cleanly (never double-wrap)."""
    s = str(text or "")
    l_stripped = s.lstrip()
    l_pad = s[: len(s) - len(l_stripped)]
    r_stripped = l_stripped.rstrip()
    r_pad = l_stripped[len(r_stripped):]
    core = r_stripped
    if not core:
        return s

    has_open, has_close = _detect_zh_edge_quotes(core)
    if has_open and has_close:
        return s

    if has_open:
        if core[0] in _OPEN_EDGE_QUOTES and core[0] not in ("「", "『"):
            core = open_q + core[1:]
        elif core[0] not in _OPEN_EDGE_QUOTES and len(core) >= 2 and core[1] in _OPEN_EDGE_QUOTES:
            if core[1] not in ("「", "『"):
                core = core[0] + open_q + core[2:]
        return f"{l_pad}{core}{close_q}{r_pad}"

    if has_close:
        if core[-1] in _CLOSE_EDGE_QUOTES and core[-1] not in ("」", "』"):
            core = core[:-1] + close_q
        elif core[-1] not in _CLOSE_EDGE_QUOTES and len(core) >= 2 and core[-2] in _CLOSE_EDGE_QUOTES:
            if core[-2] not in ("」", "』"):
                core = core[:-2] + close_q + core[-1]
        return f"{l_pad}{open_q}{core}{r_pad}"

    return f"{l_pad}{open_q}{core}{close_q}{r_pad}"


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
    new_text = _normalize_and_complete_edge_string(str(zh_text), q[0], q[1])
    if new_text == zh_text:
        return zh_text, None
    return new_text, q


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


def _extract_xhtml_paragraphs_fast(body_markup: str) -> List[str]:
    """
    Fast C-accelerated paragraph extraction using xml.etree.ElementTree,
    falling back to BeautifulSoup only on non-well-formed HTML.
    """
    import xml.etree.ElementTree as ET

    try:
        xml_root = ET.fromstring(body_markup)
        body_el = None
        for el in xml_root.iter():
            if _local_name(el.tag).lower() == "body":
                body_el = el
                break
        search_root = body_el if body_el is not None else xml_root

        # Track element -> has_block_descendant in a single post-order or parent-walk pass
        has_block_child: Dict[int, bool] = {}
        parent_map: Dict[int, int] = {}
        block_elems: List[ET.Element] = []

        def _walk(node: ET.Element, pid: Optional[int]) -> bool:
            nid = id(node)
            if pid is not None:
                parent_map[nid] = pid
            is_blk = _local_name(node.tag).lower() in _BLOCK_TAG_SET
            child_has_blk = False
            for ch in node:
                if _walk(ch, nid):
                    child_has_blk = True
            has_block_child[nid] = child_has_blk
            if is_blk and not child_has_blk:
                block_elems.append(node)
            return is_blk or child_has_blk

        _walk(search_root, None)
        paras: List[str] = []
        for elem in block_elems:
            if len(elem) == 0:
                t = _normalize_ws(elem.text or "")
            else:
                t = _normalize_ws(" ".join(seg.strip() for seg in elem.itertext() if seg and seg.strip()))
            if t:
                paras.append(t)
        return paras
    except Exception:
        soup = BeautifulSoup(body_markup, "html.parser")
        root = soup.body if soup.body is not None else soup
        paras = []
        for tag in root.find_all(_BLOCK_TAGS):
            if _is_leaf_block(tag):
                t = _normalize_ws(tag.get_text(" ", strip=True))
                if t:
                    paras.append(t)
        return paras


def _extract_epub_chapters_paragraphs(path: Path) -> List[List[str]]:
    """Extract non-empty leaf block paragraph strings grouped by spine XHTML file."""
    chapters: List[List[str]] = []
    with zipfile.ZipFile(path, "r") as zf:
        for html_path in _get_spine_xhtml_paths(zf):
            raw = zf.read(html_path).decode("utf-8", errors="replace")
            _, body_markup = _split_xhtml_header(raw)
            chapters.append(_extract_xhtml_paragraphs_fast(body_markup))
    return chapters


def _extract_txt_paragraphs(path: Path) -> List[str]:
    text, _, _ = _read_text_preserving_encoding(str(path))
    return [line.strip() for line in text.splitlines() if line.strip()]


def _add_quotes_to_tag(tag, open_q: str, close_q: str) -> bool:
    """Insert missing open_q / close_q into edge text nodes, replacing mismatched half-quotes and preserving HTML/CSS."""
    text_nodes = [
        n for n in tag.descendants
        if isinstance(n, NavigableString) and not _should_skip_navigable_string(n) and str(n).strip()
    ]
    if not text_nodes:
        return False

    full_text = _normalize_ws(tag.get_text(" ", strip=True))
    has_open, has_close = _detect_zh_edge_quotes(full_text)
    if has_open and has_close:
        return False

    first_node = text_nodes[0]
    first_str = str(first_node)
    l_stripped = first_str.lstrip()
    l_pad = first_str[: len(first_str) - len(l_stripped)]
    if not has_open:
        first_node.replace_with(NavigableString(l_pad + open_q + l_stripped))
    elif l_stripped and l_stripped[0] in _OPEN_EDGE_QUOTES and l_stripped[0] not in ("「", "『"):
        first_node.replace_with(NavigableString(l_pad + open_q + l_stripped[1:]))

    updated_nodes = [
        n for n in tag.descendants
        if isinstance(n, NavigableString) and not _should_skip_navigable_string(n) and str(n).strip()
    ]
    last_node = updated_nodes[-1]
    last_str = str(last_node)
    r_stripped = last_str.rstrip()
    r_pad = last_str[len(r_stripped):]
    if not has_close:
        last_node.replace_with(NavigableString(r_stripped + close_q + r_pad))
    elif r_stripped and r_stripped[-1] in _CLOSE_EDGE_QUOTES and r_stripped[-1] not in ("」", "』"):
        last_node.replace_with(NavigableString(r_stripped[:-1] + close_q + r_pad))
    return True


def _clean_content_len(s: str) -> int:
    return len(re.sub(r"[\s\"'“”‘’「」『』.,!?;:。，！？；：…~—\-()（）\[\]【】]", "", str(s or "")))


def _is_plausible_ko_zh_pair(ko_text: str, zh_text: str) -> bool:
    """Reject misaligned narrative-vs-dialogue matches based on Korean/Chinese length consistency."""
    ko_len = _clean_content_len(ko_text)
    zh_len = _clean_content_len(zh_text)
    if ko_len == 0 or zh_len == 0:
        return False
    if ko_len <= 6 and zh_len <= 10:
        return True
    ratio = zh_len / max(ko_len, 1)
    return 0.30 <= ratio <= 1.85


def _align_ko_to_zh_indices(
    ko_paras: Sequence[str],
    zh_paras: Sequence[str],
) -> List[Optional[int]]:
    """
    Align each Chinese paragraph j -> matched Korean paragraph index i (or None) using
    banded dynamic programming over paragraph lengths, quote anchors, and terminal punctuation.
    """
    n = len(ko_paras)
    m = len(zh_paras)
    if n == 0 or m == 0:
        return [None] * m
    if n == m:
        return list(range(n))

    ko_lens = [max(_clean_content_len(p), 1) for p in ko_paras]
    zh_lens = [max(_clean_content_len(p), 1) for p in zh_paras]
    ko_quotes = [detect_wrapped_quote(p) is not None for p in ko_paras]
    zh_quotes = [
        any(bool(x) for x in _detect_zh_edge_quotes(p)) and (
            _normalize_ws(p)[:1] in _OPEN_EDGE_QUOTES or _normalize_ws(p)[-1:] in _CLOSE_EDGE_QUOTES
        )
        for p in zh_paras
    ]

    def _end_sig(s: str) -> str:
        t = re.sub(r"[\"'”’」』\s]+$", "", _normalize_ws(s))
        if not t:
            return ""
        ch = t[-1]
        if ch in "?？":
            return "?"
        if ch in "!！":
            return "!"
        if ch in "…~":
            return "…"
        return "."

    ko_ends = [_end_sig(p) for p in ko_paras]
    zh_ends = [_end_sig(p) for p in zh_paras]

    band = min(max(14, abs(n - m) + 10), 80)
    scale = n / max(m, 1)
    inf = 1e9
    skip_cost = 0.55

    prev_lo = 0
    prev_row: List[float] = [0.0]
    back_rows: List[Tuple[int, bytearray]] = []

    hi0 = min(n, band)
    row0 = [i * skip_cost for i in range(hi0 + 1)]
    b0 = bytearray([2] * (hi0 + 1))
    b0[0] = 0
    prev_row = row0
    back_rows.append((0, b0))

    for j in range(1, m + 1):
        center = int(round(j * scale))
        lo = max(0, center - band)
        hi = min(n, center + band)
        width = hi - lo + 1
        cur_row = [inf] * width
        b_row = bytearray(width)

        zj_len = zh_lens[j - 1]
        zj_q = zh_quotes[j - 1]
        zj_e = zh_ends[j - 1]
        prev_len = len(prev_row)
        prev_hi = prev_lo + prev_len - 1

        for idx_cur in range(width):
            i = lo + idx_cur
            best = inf
            op = 0
            if prev_lo <= i <= prev_hi:
                c_skip_zh = prev_row[i - prev_lo] + skip_cost
                if c_skip_zh < best:
                    best = c_skip_zh
                    op = 3
            if i > 0 and prev_lo <= (i - 1) <= prev_hi:
                exp_zh = ko_lens[i - 1] * 0.85
                len_err = abs(zj_len - exp_zh) / max(zj_len, exp_zh, 6.0)
                cost = len_err
                if ko_quotes[i - 1] and zj_q:
                    cost -= 0.45
                elif ko_quotes[i - 1] != zj_q:
                    cost += 0.25
                if ko_ends[i - 1] and ko_ends[i - 1] == zj_e and ko_ends[i - 1] in ("?", "!", "…"):
                    cost -= 0.20
                c_match = prev_row[(i - 1) - prev_lo] + cost
                if c_match < best:
                    best = c_match
                    op = 1
            if idx_cur > 0:
                c_skip_ko = cur_row[idx_cur - 1] + skip_cost
                if c_skip_ko < best:
                    best = c_skip_ko
                    op = 2

            cur_row[idx_cur] = best
            b_row[idx_cur] = op

        prev_lo = lo
        prev_row = cur_row
        back_rows.append((lo, b_row))

    prev_hi = prev_lo + len(prev_row) - 1
    if prev_lo <= n <= prev_hi:
        end_i = n
    else:
        best_end = prev_lo
        best_val = inf
        for idx_p, val in enumerate(prev_row):
            cand_i = prev_lo + idx_p
            score = val + abs(n - cand_i) * skip_cost
            if score < best_val:
                best_val = score
                best_end = cand_i
        end_i = best_end

    aligned: List[Optional[int]] = [None] * m
    j_cur, i_cur = m, end_i
    while j_cur > 0 or i_cur > 0:
        row_lo, b_row = back_rows[j_cur]
        idx_b = i_cur - row_lo
        if not (0 <= idx_b < len(b_row)):
            break
        op = b_row[idx_b]
        if op == 1 and j_cur > 0 and i_cur > 0:
            aligned[j_cur - 1] = i_cur - 1
            j_cur -= 1
            i_cur -= 1
        elif op == 2 and i_cur > 0:
            i_cur -= 1
        elif op == 3 and j_cur > 0:
            j_cur -= 1
        else:
            break
    return aligned


def _pick_aligned_ko_quote(
    ko_paras: Sequence[str],
    zh_idx: int,
    zh_text: str,
    *,
    quote_style: str,
    aligned_ko_indices: Optional[Sequence[Optional[int]]] = None,
) -> Optional[Tuple[str, str]]:
    """
    Resolve the paired Korean paragraph for `zh_idx` via sequence alignment and apply
    length sanity checks before returning missing quote pairs.
    """
    if not ko_paras or zh_idx < 0:
        return None
    if aligned_ko_indices is not None:
        if zh_idx >= len(aligned_ko_indices):
            return None
        ko_i = aligned_ko_indices[zh_idx]
        if ko_i is None or not (0 <= ko_i < len(ko_paras)):
            return None
    else:
        if zh_idx >= len(ko_paras):
            return None
        ko_i = zh_idx

    ko_candidate = ko_paras[ko_i]
    q = detect_wrapped_quote(ko_candidate, quote_style=quote_style)
    if not q:
        return None
    if not _is_plausible_ko_zh_pair(ko_candidate, zh_text):
        return None
    return q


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
        zh_lines_list = [raw_lines[li] for li in non_empty_idx]
        aligned_ko = _align_ko_to_zh_indices(ko_flat, zh_lines_list)
        fixed = 0

        for p_idx, line_idx in enumerate(non_empty_idx):
            orig_line = raw_lines[line_idx]
            if has_zh_quote(orig_line):
                continue
            q = _pick_aligned_ko_quote(
                ko_flat,
                p_idx,
                orig_line,
                quote_style=quote_style,
                aligned_ko_indices=aligned_ko,
            )
            if not q:
                continue
            new_line = _normalize_and_complete_edge_string(orig_line, q[0], q[1])
            if new_line != orig_line:
                r_stripped = orig_line.strip()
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
                            replacement_text=new_line.strip()[:64],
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
        # Fast C-accelerated text extraction pass first; parse BeautifulSoup DOM lazily only for modified chapters
        zh_chapter_paras: List[List[str]] = []
        raw_chapters: Dict[str, Tuple[str, str]] = {}
        for member in spine_files:
            raw_str = zin.read(member).decode("utf-8", errors="replace")
            prefix_header, body_markup = _split_xhtml_header(raw_str)
            texts = _extract_xhtml_paragraphs_fast(body_markup)
            zh_chapter_paras.append(texts)
            raw_chapters[member] = (prefix_header, body_markup)

        ko_nonempty = [ch for ch in ko_chapters if ch]
        zh_nonempty_indices = [i for i, ch in enumerate(zh_chapter_paras) if ch]
        use_chapter_alignment = (
            ko_is_epub
            and len(ko_nonempty) == len(zh_nonempty_indices)
            and len(zh_nonempty_indices) > 0
        )
        zh_to_ko_chapter = (
            {zh_i: ko_nonempty[k_i] for k_i, zh_i in enumerate(zh_nonempty_indices)}
            if use_chapter_alignment
            else {}
        )

        zh_flat_texts = [t for ch in zh_chapter_paras for t in ch]
        flat_aligned = None if use_chapter_alignment else _align_ko_to_zh_indices(ko_flat, zh_flat_texts)
        global_idx = 0

        for ch_idx, member in enumerate(spine_files):
            texts = zh_chapter_paras[ch_idx]
            ko_pool = zh_to_ko_chapter.get(ch_idx, []) if use_chapter_alignment else ko_flat
            ch_aligned = _align_ko_to_zh_indices(ko_pool, texts) if use_chapter_alignment else flat_aligned

            pending_edits: List[Tuple[int, str, Tuple[str, str]]] = []
            for local_i, zh_text in enumerate(texts):
                lookup_i = local_i if use_chapter_alignment else global_idx
                global_idx += 1
                if has_zh_quote(zh_text):
                    continue
                q = _pick_aligned_ko_quote(
                    ko_pool,
                    lookup_i,
                    zh_text,
                    quote_style=quote_style,
                    aligned_ko_indices=ch_aligned,
                )
                if q:
                    pending_edits.append((local_i, zh_text, q))

            if not pending_edits:
                continue

            if dry_run:
                for _local_i, zh_text, q in pending_edits:
                    fixed += 1
                    if len(occurrences) < max_occurrences:
                        snippet = zh_text[:60]
                        preview_fixed = _normalize_and_complete_edge_string(snippet, q[0], q[1])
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
                                replacement_text=preview_fixed,
                                file_name=fname,
                                location=member,
                            )
                        )
                continue

            prefix_header, body_markup = raw_chapters[member]
            soup = BeautifulSoup(body_markup, "html.parser")
            root = soup.body if soup.body is not None else soup
            tags = []
            for tag in root.find_all(_BLOCK_TAGS):
                if _is_leaf_block(tag):
                    t = _normalize_ws(tag.get_text(" ", strip=True))
                    if t:
                        tags.append(tag)

            ch_modified = False
            for local_i, zh_text, q in pending_edits:
                if local_i >= len(tags):
                    continue
                tag = tags[local_i]
                if _add_quotes_to_tag(tag, q[0], q[1]):
                    fixed += 1
                    ch_modified = True
                    if len(occurrences) < max_occurrences:
                        snippet = zh_text[:60]
                        preview_fixed = _normalize_and_complete_edge_string(snippet, q[0], q[1])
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
                                replacement_text=preview_fixed,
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
