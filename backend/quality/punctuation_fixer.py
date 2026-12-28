"""
Chinese spacing & missing-punctuation fixer for KTale (.epub and .txt),
adapted from punctuation_fixer_v2 with Traditional + Simplified Chinese coverage,
inline placeholder protection, and lossless EPUB body text-node editing.
"""
from __future__ import annotations

import html
import os
import re
import tempfile
import zipfile
from typing import Dict, List, Optional, Sequence, Tuple

from bs4 import BeautifulSoup, NavigableString

from quality.batch_replacement import (
    FileReplacementResult,
    ReplacementOccurrence,
    _collect_spine_and_toc_targets,
    _read_text_preserving_encoding,
    _should_skip_navigable_string,
    _atomic_write_bytes,
)

_PROTECTED_SPAN_RE = re.compile(
    r"\[\[/?T\d+\]\]|\{\{[^}\n]+\}\}|https?://[^\s<>\"')」』]+"
)

_TITLE_CLASS_KEYWORDS = (
    "title",
    "heading",
    "center",
    "centered",
    "toc",
    "chapter",
    "header",
    "headline",
    "chaptitle",
)

PUNCTUATION_FIX_RULES: Tuple[Dict[str, str], ...] = (
    {
        "id": "space_before_punct",
        "label": "去除標點前的空格",
        "description": "移除逗號、句號、問號、驚嘆號等中英文標點前面的多餘空白",
        "pattern": r"\s+([，,；;：:.。！!？?])",
        "replacement": r"\1",
        "example_before": "你好 ！ 今天天氣真好 。",
        "example_after": "你好！今天天氣真好。",
    },
    {
        "id": "space_number_unit",
        "label": "數字與單位間去空格",
        "description": "消除阿拉伯數字與常見中繁簡計量／時間單位之間的空格",
        "pattern": r"(\d+)\s+([元件個只隻張頁卷本體章節節天年月日時分秒米釐米公里克千克斤兩萬億万亿个只张页节时厘米两])",
        "replacement": r"\1\2",
        "example_before": "一共花了 100 元、買了 3 本書",
        "example_after": "一共花了 100元、買了 3本書",
    },
    {
        "id": "space_numeral_measure",
        "label": "數詞與量詞間去空格",
        "description": "消除中文／阿拉伯數詞與量詞之間誤插的空白",
        "pattern": r"([一二三四五六七八九十百千萬萬億億零壹貳參肆伍陸柒捌玖拾佰仟萬億\d]+)\s+([個個只隻條條張張片塊塊把件套雙雙對對副組組批次回遍趟个条块双对组])",
        "replacement": r"\1\2",
        "example_before": "桌上有 三 張紙和 五 把椅子",
        "example_after": "桌上有 三張紙和 五把椅子",
    },
    {
        "id": "space_verb_complement",
        "label": "動作趨向補語前去空格",
        "description": "消除「走／跑／跳／站／坐／躺」與趨向補語間的空白",
        "pattern": r"([\u4e00-\u9fff]*[走跑跳站坐躺])\s+(過來|過去|起來|下去|上來|下來|進來|出去|过来|过去|起来|下去|上来|下来|进来|出去)",
        "replacement": r"\1\2",
        "example_before": "他朝這邊走 過來又坐 下去",
        "example_after": "他朝這邊走過來又坐下去",
    },
    {
        "id": "comma_before_transition",
        "label": "轉折因果詞前補逗號",
        "description": "在空格隔開的「但／然而／不過／可是／卻／所以／因此／因而」前自動補全逗號",
        "pattern": r"(?<![。！？，；：、「『“‘\n\-—])([\u4e00-\u9fff])\s+(但|然而|不過|可是|卻|所以|因此|因而|不过|却)",
        "replacement": r"\1，\2",
        "example_before": "雖然已經很晚 但他還是出門了",
        "example_after": "雖然已經很晚，但他還是出門了",
    },
    {
        "id": "space_before_conjunction",
        "label": "並列／從屬連詞前後去空格",
        "description": "消除「和／與／及／或者／但是／而且／因為／如果／雖然」前後的誤植空白，避免誤拆為逗號",
        "pattern": r"([\u4e00-\u9fff])\s+(和|與|及|以及|或者|或|但是|而且|並且|因為|如果|假如|雖然|儘管|与|并且|因为|虽然|尽管)",
        "replacement": r"\1\2",
        "example_before": "太陽 和 月亮 與 星辰",
        "example_after": "太陽和月亮與星辰",
    },
    {
        "id": "space_after_conjunction",
        "label": "並列連詞「和／與／及／或」後去空格",
        "description": "消除並列連詞「和／與／及／以及／或者／或」後方的空白，避免誤補逗號",
        "pattern": r"([\u4e00-\u9fff](?:和|與|及|以及|或者|或|与))\s+([\u4e00-\u9fff])",
        "replacement": r"\1\2",
        "example_before": "太陽和 月亮",
        "example_after": "太陽和月亮",
    },
    {
        "id": "cjk_space_to_comma",
        "label": "中文詞字間空格轉逗號",
        "description": "將正文漢字之間遺留的斷句空格轉換為中文全形逗號",
        "pattern": r"([\u4e00-\u9fff])\s+([\u4e00-\u9fff])",
        "replacement": r"\1，\2",
        "example_before": "天色已晚 我們該回去了",
        "example_after": "天色已晚，我們該回去了",
    },
)

_COMPILED_PUNCT_RULES: Tuple[Tuple[Dict[str, str], re.Pattern[str]], ...] = tuple(
    (spec, re.compile(spec["pattern"])) for spec in PUNCTUATION_FIX_RULES
)


def get_punctuation_rule_specs() -> List[Dict[str, str]]:
    """Return UI-friendly metadata for all built-in Chinese punctuation/spacing fixer rules."""
    return [
        {
            "id": spec["id"],
            "label": spec["label"],
            "description": spec["description"],
            "example_before": spec["example_before"],
            "example_after": spec["example_after"],
        }
        for spec in PUNCTUATION_FIX_RULES
    ]


def is_main_content(content: str) -> bool:
    """Return True when a paragraph looks like Chinese body prose rather than headings/metadata."""
    if not content or not content.strip():
        return False

    stripped = content.strip()
    if (
        len(stripped) < 8
        and any(ch in stripped for ch in ("第", "章", "節", "节", "篇", "卷"))
        and not any(ch in stripped for ch in ("，", "。", "！", "？"))
    ):
        return False

    metadata_keywords = (
        "作者", "版權", "版权", "出版", "編輯", "编辑", "譯者", "译者",
        "責任編輯", "责任编辑", "©", "Copyright", "版權所有", "版权所有",
        "All rights reserved", "定價", "定价", "ISBN", "書號", "书号",
    )
    if any(kw in stripped for kw in metadata_keywords):
        return False

    if re.match(r"^(?:定價|定价)[：:].+(?:元|圓)$", stripped):
        return False
    if stripped.count("…") > 3 or stripped.count("·") > 3:
        return False
    if re.match(r"^[\d\-\s]+$", stripped):
        return False
    if len(stripped) < 3:
        return False

    chinese_chars = len(re.findall(r"[\u4e00-\u9fff]", stripped))
    if chinese_chars >= 2:
        return True
    if re.search(r"\d+\s*[\u4e00-\u9fff]+", stripped):
        return True
    if chinese_chars >= 1 and re.search(r"[。！？，]", stripped):
        return True
    return False


def fix_chinese_spacing_and_punctuation(
    content: str,
    *,
    enabled_rule_ids: Optional[Sequence[str]] = None,
) -> Tuple[str, List[Dict[str, object]]]:
    """
    Fix stray Chinese spaces and missing commas using punctuation_fixer_v2 rules.
    Returns (fixed_text, changes_list).
    """
    if not content or not is_main_content(content):
        return content or "", []

    allowed_ids = set(enabled_rule_ids) if enabled_rule_ids is not None else None
    protected: List[str] = []

    def _mask(m: re.Match) -> str:
        tok = f"\ue010{len(protected)}\ue011"
        protected.append(m.group(0))
        return tok

    working = _PROTECTED_SPAN_RE.sub(_mask, content)
    changes: List[Dict[str, object]] = []

    for rule_idx, (spec, compiled) in enumerate(_COMPILED_PUNCT_RULES):
        if allowed_ids is not None and spec["id"] not in allowed_ids:
            continue
        matches = list(compiled.finditer(working))
        if not matches:
            continue
        # Iterate in reverse to preserve match offsets while mutating `working`
        for m in reversed(matches):
            original_text = m.group(0)
            if spec["id"] != "space_before_punct" and any(
                p in original_text for p in ("，", "。", "！", "？")
            ):
                continue
            replacement_text = m.expand(spec["replacement"])
            if original_text == replacement_text:
                continue
            start, end = m.span()
            before_ctx = working[max(0, start - 16):start]
            after_ctx = working[end:min(len(working), end + 16)]
            changes.append(
                {
                    "rule_index": rule_idx,
                    "rule_id": spec["id"],
                    "rule_label": spec["label"],
                    "original_text": original_text,
                    "replacement_text": replacement_text,
                    "before_context": before_ctx,
                    "after_context": after_ctx,
                }
            )
            working = working[:start] + replacement_text + working[end:]

    if protected:
        for idx, orig in enumerate(protected):
            working = working.replace(f"\ue010{idx}\ue011", orig)

    changes.reverse()
    return working, changes


def _to_occurrence(
    change: Dict[str, object],
    *,
    file_name: str,
    location: str,
) -> ReplacementOccurrence:
    return ReplacementOccurrence(
        rule_index=int(change["rule_index"]),
        src=str(change.get("rule_label") or change.get("rule_id") or ""),
        dst=str(change.get("rule_id") or ""),
        regex=False,
        case_sensitive=True,
        before_context=str(change.get("before_context") or ""),
        match_text=str(change.get("original_text") or ""),
        after_context=str(change.get("after_context") or ""),
        replacement_text=str(change.get("replacement_text") or ""),
        file_name=file_name,
        location=location,
    )


def _is_heading_or_special_tag(node: NavigableString) -> bool:
    parent = getattr(node, "parent", None)
    while parent is not None:
        pname = (getattr(parent, "name", None) or "").lower()
        if pname in ("h1", "h2", "h3", "title"):
            return True
        classes = " ".join(parent.get("class") or []).lower() if hasattr(parent, "get") else ""
        if classes and any(kw in classes for kw in _TITLE_CLASS_KEYWORDS):
            return True
        parent = getattr(parent, "parent", None)
    return False


def _fix_epub_xhtml(
    markup: str,
    *,
    file_name: str,
    internal_path: str,
    enabled_rule_ids: Optional[Sequence[str]],
    capture_occurrences: bool,
    occ_counts: Dict[int, int],
    max_occ_per_rule: int = 200,
) -> Tuple[str, int, List[ReplacementOccurrence], bool]:
    header_match = re.match(
        r"^(\s*(?:<\?xml\b[^>]*\?>\s*)?(?:<!DOCTYPE\b[^>]*>\s*)?)",
        markup,
        flags=re.IGNORECASE | re.DOTALL,
    )
    prefix_header = header_match.group(1) if header_match else ""
    body_markup = markup[len(prefix_header):]

    soup = BeautifulSoup(body_markup, "html.parser")
    root = soup.body if soup.body is not None else soup

    total_changes = 0
    occurrences: List[ReplacementOccurrence] = []
    changed = False

    for desc in list(root.descendants):
        if not isinstance(desc, NavigableString):
            continue
        if _should_skip_navigable_string(desc) or _is_heading_or_special_tag(desc):
            continue
        orig = str(desc)
        if not orig.strip():
            continue
        fixed, atomic = fix_chinese_spacing_and_punctuation(
            orig, enabled_rule_ids=enabled_rule_ids
        )
        if not atomic or fixed == orig:
            continue
        desc.replace_with(NavigableString(fixed))
        changed = True
        total_changes += len(atomic)
        if capture_occurrences:
            for ch in atomic:
                ridx = int(ch["rule_index"])
                if occ_counts.get(ridx, 0) < max_occ_per_rule:
                    occurrences.append(
                        _to_occurrence(ch, file_name=file_name, location=internal_path)
                    )
                    occ_counts[ridx] = occ_counts.get(ridx, 0) + 1

    if not changed:
        return markup, 0, [], False
    return prefix_header + str(soup), total_changes, occurrences, True


def fix_file_punctuation(
    file_path: str,
    *,
    dry_run: bool = True,
    capture_occurrences: bool = True,
    display_name: Optional[str] = None,
    enabled_rule_ids: Optional[Sequence[str]] = None,
) -> FileReplacementResult:
    """Preview or apply Chinese punctuation & spacing fixes on an EPUB or TXT file."""
    fname = display_name or os.path.basename(file_path)
    ext = os.path.splitext(file_path)[1].lower()

    if ext == ".txt":
        text, encoding, has_bom = _read_text_preserving_encoding(file_path)
        paragraphs = re.split(r"(\r?\n\r?\n)", text)
        out_parts: List[str] = []
        occs: List[ReplacementOccurrence] = []
        occ_counts: Dict[int, int] = {}
        total_count = 0
        for idx, chunk in enumerate(paragraphs):
            if idx % 2 == 1:
                out_parts.append(chunk)
                continue
            fixed, atomic = fix_chinese_spacing_and_punctuation(
                chunk, enabled_rule_ids=enabled_rule_ids
            )
            out_parts.append(fixed)
            if atomic:
                total_count += len(atomic)
                if capture_occurrences:
                    for ch in atomic:
                        ridx = int(ch["rule_index"])
                        if occ_counts.get(ridx, 0) < 200:
                            occs.append(
                                _to_occurrence(ch, file_name=fname, location=f"第 {idx // 2 + 1} 段")
                            )
                            occ_counts[ridx] = occ_counts.get(ridx, 0) + 1
        new_text = "".join(out_parts)
        changed = (new_text != text) and total_count > 0
        if not dry_run and changed:
            out_enc = "utf-8-sig" if (has_bom and encoding.lower() in ("utf-8", "utf-8-sig")) else encoding
            try:
                encoded = new_text.encode(out_enc)
            except UnicodeEncodeError:
                encoded = new_text.encode("utf-8-sig" if has_bom else "utf-8")
            _atomic_write_bytes(file_path, encoded)
        return FileReplacementResult(
            file_path=file_path,
            file_name=fname,
            replacement_count=total_count,
            changed=changed,
            errors=[],
            occurrences=occs,
        )

    if ext != ".epub":
        return FileReplacementResult(
            file_path=file_path,
            file_name=fname,
            errors=[f"不支援的檔案格式: {ext or '未知'}"],
        )

    occ_counts = {}
    all_occurrences: List[ReplacementOccurrence] = []
    total_count = 0
    replacements_by_member: Dict[str, bytes] = {}
    tmp_zip_to_replace: Optional[str] = None

    with zipfile.ZipFile(file_path, "r") as zf:
        xhtml_targets, _ = _collect_spine_and_toc_targets(zf)
        for member in xhtml_targets:
            raw = zf.read(member)
            text = raw.decode("utf-8", errors="replace")
            new_text, c, occs, changed = _fix_epub_xhtml(
                text,
                file_name=fname,
                internal_path=member,
                enabled_rule_ids=enabled_rule_ids,
                capture_occurrences=capture_occurrences,
                occ_counts=occ_counts,
            )
            total_count += c
            all_occurrences.extend(occs)
            if changed:
                replacements_by_member[member] = new_text.encode("utf-8")

        if not dry_run and replacements_by_member:
            parent = os.path.dirname(os.path.abspath(file_path))
            os.makedirs(parent, exist_ok=True)
            fd, tmp_zip = tempfile.mkstemp(prefix=".ktale_punc_", suffix=".epub", dir=parent)
            os.close(fd)
            try:
                infos = zf.infolist()
                with zipfile.ZipFile(tmp_zip, "w") as zout:
                    for info in infos:
                        if info.filename == "mimetype":
                            zout.writestr("mimetype", zf.read("mimetype"), compress_type=zipfile.ZIP_STORED)
                            break
                    for info in infos:
                        if info.filename == "mimetype":
                            continue
                        data = replacements_by_member.get(info.filename)
                        if data is None:
                            data = zf.read(info.filename)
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
            os.replace(tmp_zip_to_replace, file_path)
        finally:
            if os.path.exists(tmp_zip_to_replace):
                try:
                    os.remove(tmp_zip_to_replace)
                except OSError:
                    pass

    return FileReplacementResult(
        file_path=file_path,
        file_name=fname,
        replacement_count=total_count,
        changed=bool(replacements_by_member),
        errors=[],
        occurrences=all_occurrences,
    )


def summarize_punctuation_results(
    results: Sequence[FileReplacementResult],
) -> Dict[str, object]:
    """Build grouped UI & HTML-report summary payload from punctuation fix results."""
    file_items = list(results)
    by_rule: Dict[int, Dict[str, object]] = {}
    all_errors: List[str] = []

    for r in file_items:
        for err in r.errors:
            if err not in all_errors:
                all_errors.append(err)
        for occ in r.occurrences:
            entry = by_rule.get(occ.rule_index)
            if entry is None:
                spec = PUNCTUATION_FIX_RULES[occ.rule_index] if 0 <= occ.rule_index < len(PUNCTUATION_FIX_RULES) else {}
                entry = {
                    "rule_index": occ.rule_index,
                    "rule_id": spec.get("id", occ.dst),
                    "src": spec.get("label", occ.src),
                    "dst": spec.get("description", ""),
                    "match_count": 0,
                    "occurrences": [],
                }
                by_rule[occ.rule_index] = entry
            entry["match_count"] += 1
            if len(entry["occurrences"]) < MAX_STORED_OCCURRENCES_FOR_REPORT:
                entry["occurrences"].append(occ.to_dict())

    sorted_rules = sorted(by_rule.values(), key=lambda x: (-int(x["match_count"]), int(x["rule_index"])))
    return {
        "total_files": len(file_items),
        "changed_files": sum(1 for r in file_items if r.changed or r.replacement_count > 0),
        "total_replacements": sum(r.replacement_count for r in file_items),
        "errors": all_errors,
        "files": [
            {
                "file_name": r.file_name,
                "replacement_count": r.replacement_count,
                "changed": r.changed,
                "errors": r.errors,
            }
            for r in file_items
        ],
        "rule_summaries": sorted_rules,
    }


MAX_STORED_OCCURRENCES_FOR_REPORT = 200


def generate_punctuation_html_report(
    summary: Dict[str, object],
    title: str = "KTale 中文空格與標點修復對比報告",
) -> str:
    """Render a self-contained warm-editorial HTML diff report (modeled on punctuation_fixer_v2)."""
    rule_summaries = summary.get("rule_summaries") or []
    sections: List[str] = []
    for rs in rule_summaries:
        occs = rs.get("occurrences") or []
        cards = []
        for o in occs:
            b = html.escape(str(o.get("before_context") or ""))
            a = html.escape(str(o.get("after_context") or ""))
            del_txt = html.escape(str(o.get("match_text") or ""))
            ins_txt = html.escape(str(o.get("replacement_text") or ""))
            fname = html.escape(str(o.get("file_name") or ""))
            loc = html.escape(str(o.get("location") or ""))
            cards.append(
                f'<div class="occ">'
                f'<div class="meta">{fname} · {loc}</div>'
                f'<div class="diff">{b}<mark class="del">{del_txt}</mark> → <mark class="ins">{ins_txt}</mark>{a}</div>'
                f"</div>"
            )
        sections.append(
            f'<section class="rule-block">'
            f'<h2>{html.escape(str(rs.get("src") or ""))} <span class="badge">{int(rs.get("match_count") or 0)} 處</span></h2>'
            f'<p class="desc">{html.escape(str(rs.get("dst") or ""))}</p>'
            f'{"".join(cards)}'
            f"</section>"
        )

    body_html = "".join(sections) or '<p class="empty">未偵測到需要修復的中文空格或缺失標點。</p>'
    return (
        "<!DOCTYPE html><html lang='zh-TW'><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title>"
        "<style>"
        "body{font-family:-apple-system,BlinkMacSystemFont,'PingFang TC','Microsoft JhengHei',sans-serif;"
        "background:#F7F4EF;color:#1F1D1A;max-width:960px;margin:28px auto;padding:0 18px;line-height:1.65;}"
        "h1{font-size:22px;margin-bottom:6px;}"
        ".stats{display:flex;gap:14px;flex-wrap:wrap;margin:14px 0 22px;}"
        ".stat{background:#FFFDF9;border:1px solid #DDD6CA;border-radius:8px;padding:10px 16px;font-size:13px;}"
        ".rule-block{background:#FFFDF9;border:1px solid #DDD6CA;border-radius:8px;padding:16px;margin-bottom:16px;}"
        ".rule-block h2{font-size:16px;margin:0 0 4px;display:flex;align-items:center;gap:10px;}"
        ".badge{background:#EEF5F0;color:#2F5241;border:1px solid #C8DDD0;border-radius:999px;padding:1px 9px;font-size:12px;}"
        ".desc{color:#635D54;font-size:13px;margin:0 0 10px;}"
        ".occ{border-top:1px dashed #DDD6CA;padding:8px 0;font-size:13.5px;}"
        ".meta{font-size:11.5px;color:#635D54;font-family:monospace;}"
        "mark.del{background:#FDECEC;color:#A63232;padding:1px 4px;border-radius:3px;text-decoration:line-through;}"
        "mark.ins{background:#EEF5F0;color:#2F5241;padding:1px 4px;border-radius:3px;font-weight:600;}"
        ".empty{padding:24px;text-align:center;color:#635D54;background:#FFFDF9;border:1px solid #DDD6CA;border-radius:8px;}"
        "</style></head><body>"
        f"<h1>{html.escape(title)}</h1>"
        f'<div class="stats">'
        f'<div class="stat">掃描檔案：<strong>{int(summary.get("total_files") or 0)}</strong></div>'
        f'<div class="stat">命中檔案：<strong>{int(summary.get("changed_files") or 0)}</strong></div>'
        f'<div class="stat">總修復次數：<strong>{int(summary.get("total_replacements") or 0)}</strong></div>'
        f"</div>"
        f"{body_html}"
        "</body></html>"
    )
