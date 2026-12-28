"""
Batch find-and-replace engine for KTale (.epub and .txt).

Supports sequential multi-rule execution with plain text or regular expressions,
case-sensitivity control, per-rule error isolation, occurrence context capture,
lossless EPUB slot replacement (preserving XML declarations, DOCTYPE, inline tags,
ruby annotations, CSS, and whitespace), and rule file parsing (.txt / .json / .red).
"""
from __future__ import annotations

import gzip
import html
import json
import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote

from bs4 import BeautifulSoup, CData, Comment, Declaration, Doctype, NavigableString, ProcessingInstruction


MAX_STORED_OCCURRENCES_PER_RULE = 200
DEFAULT_CONTEXT_CHARS = 18

_SKIP_TAG_NAMES = frozenset({"script", "style", "noscript", "meta", "link", "rt", "rp"})
_RULE_DECODE_ENCODINGS = ("utf-8-sig", "utf-8", "cp949", "euc-kr", "gb18030", "big5")
_TXT_DECODE_ENCODINGS = ("utf-8", "utf-16", "cp949", "euc-kr", "gb18030", "big5")

_NCX_TEXT_RE = re.compile(r"(<text\b[^>]*>)(.*?)(</text>)", re.DOTALL | re.IGNORECASE)


_RED_HEADER = b"RED\x01"
_RED_V2_HEADER = b"RED\x10"
_RED_V2_HEADER_SIZE = 8
_RED_V2_PLAIN_ALGORITHMS = frozenset({"", "none", "plain", "identity", "plain-json"})
_RED_SRC_KEYS = ("src", "source", "find", "rule", "替换原文", "原文", "pattern", "from")
_RED_DST_KEYS = ("dst", "target", "replace", "替换后", "替换为", "to", "replacement")
_JS_BACKREF_RE = re.compile(r"\$\$|\$&|\$(\d+)")


@dataclass
class ReplacementRule:
    src: str
    dst: str = ""
    regex: bool = False
    case_sensitive: bool = True
    enabled: bool = True
    multiline: bool = False

    def to_dict(self) -> Dict[str, object]:
        out: Dict[str, object] = {
            "src": self.src,
            "dst": self.dst,
            "regex": bool(self.regex),
            "case_sensitive": bool(self.case_sensitive),
            "enabled": bool(self.enabled),
        }
        if self.multiline:
            out["multiline"] = True
        return out


@dataclass
class ReplacementOccurrence:
    rule_index: int
    src: str
    dst: str
    regex: bool
    case_sensitive: bool
    before_context: str
    match_text: str
    after_context: str
    replacement_text: str
    file_name: str = ""
    location: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {
            "rule_index": self.rule_index,
            "src": self.src,
            "dst": self.dst,
            "regex": self.regex,
            "case_sensitive": self.case_sensitive,
            "before_context": self.before_context,
            "match_text": self.match_text,
            "after_context": self.after_context,
            "replacement_text": self.replacement_text,
            "file_name": self.file_name,
            "location": self.location,
        }


@dataclass
class ReplacementApplyResult:
    text: str
    replacement_count: int = 0
    errors: List[str] = field(default_factory=list)
    occurrences: List[ReplacementOccurrence] = field(default_factory=list)


@dataclass
class FileReplacementResult:
    file_path: str
    file_name: str
    replacement_count: int = 0
    changed: bool = False
    errors: List[str] = field(default_factory=list)
    occurrences: List[ReplacementOccurrence] = field(default_factory=list)


def coerce_rules(raw_rules: Sequence[object]) -> List[ReplacementRule]:
    """Normalize dict / ReplacementRule inputs into clean ReplacementRule objects."""
    rules: List[ReplacementRule] = []
    for item in raw_rules or ():
        if isinstance(item, ReplacementRule):
            rules.append(item)
            continue
        if not isinstance(item, dict):
            continue
        src = str(item.get("src", "") or "")
        dst = str(item.get("dst", "") or "")
        if not src:
            continue
        rules.append(
            ReplacementRule(
                src=src,
                dst=dst,
                regex=bool(item.get("regex", item.get("isRegex", False))),
                case_sensitive=bool(item.get("case_sensitive", True)),
                enabled=bool(item.get("enabled", True)),
                multiline=bool(item.get("multiline", item.get("isMultiline", False))),
            )
        )
    return rules


def parse_rule_line(raw_line: str) -> Optional[ReplacementRule]:
    """
    Parse one replacement rule line (`src->dst` or `src#->#dst`).

    Lines starting with `#` (when not an anchored `#->#` rule) or empty lines are skipped.
    """
    line = str(raw_line or "").rstrip("\r\n")
    stripped = line.strip()
    if not stripped:
        return None
    if stripped.startswith("#") and "#->#" not in line:
        return None

    if "#->#" in line:
        src_raw, dst_raw = line.split("#->#", 1)
        src = _strip_marker_edge_space(src_raw, side="right")
        dst = _strip_marker_edge_space(dst_raw, side="left")
    elif "->" in line:
        src_raw, dst_raw = line.split("->", 1)
        src = _strip_marker_edge_space(src_raw, side="right")
        dst = _strip_marker_edge_space(dst_raw, side="left")
    else:
        return None

    if not src:
        return None
    return ReplacementRule(src=src, dst=dst, regex=False, case_sensitive=True, enabled=True)


def _strip_marker_edge_space(value: str, *, side: str) -> str:
    if side == "right":
        return value[:-1] if value.endswith((" ", "\t")) else value
    return value[1:] if value.startswith((" ", "\t")) else value


def parse_rule_text(text: str) -> Tuple[List[ReplacementRule], List[str]]:
    """Parse multiline TXT rules or JSON rule payloads into ReplacementRule objects."""
    raw = (text or "").lstrip("\ufeff")
    stripped = raw.strip()
    if not stripped:
        return [], []

    if stripped.startswith(("[", "{")):
        try:
            payload = json.loads(stripped)
            return _rules_from_json_payload(payload)
        except Exception as exc:
            return [], [f"JSON 規則解析失敗: {exc}"]

    rules: List[ReplacementRule] = []
    warnings: List[str] = []
    for idx, line in enumerate(raw.splitlines(), start=1):
        line_stripped = line.strip()
        if not line_stripped:
            continue
        if line_stripped.startswith("#") and "#->#" not in line:
            continue
        parsed = parse_rule_line(line)
        if parsed is None:
            warnings.append(f"第 {idx} 行未包含 -> 分隔符，已略過")
            continue
        rules.append(parsed)
    return rules, warnings


def _first_str_field(item: dict, keys: Tuple[str, ...]) -> str:
    for k in keys:
        val = item.get(k)
        if isinstance(val, str):
            return val
    return ""


def _rules_from_json_payload(payload: object) -> Tuple[List[ReplacementRule], List[str]]:
    rules: List[ReplacementRule] = []
    warnings: List[str] = []

    if isinstance(payload, dict):
        for list_key in ("data", "rules", "items"):
            if isinstance(payload.get(list_key), list):
                return _rules_from_json_payload(payload[list_key])
        if isinstance(payload.get("glossary"), dict):
            payload = payload["glossary"]
        else:
            # Plain {src: dst} mapping
            for k, v in payload.items():
                src = str(k or "")
                if not src:
                    continue
                if isinstance(v, dict):
                    dst = _first_str_field(v, _RED_DST_KEYS)
                    rules.append(
                        ReplacementRule(
                            src=src,
                            dst=dst,
                            regex=bool(v.get("regex", v.get("isRegex", False))),
                            case_sensitive=bool(v.get("case_sensitive", True)),
                            enabled=bool(v.get("enabled", True)),
                            multiline=bool(v.get("multiline", v.get("isMultiline", False))),
                        )
                    )
                else:
                    rules.append(ReplacementRule(src=src, dst=str(v or "")))
            return rules, warnings

    if isinstance(payload, list):
        indexed_items = []
        has_sort_order = any(
            isinstance(it, dict) and isinstance(it.get("sortOrder"), (int, float))
            for it in payload
        )
        for pos, item in enumerate(payload):
            if not isinstance(item, dict):
                warnings.append(f"第 {pos + 1} 項規則不是物件，已略過")
                continue
            src = _first_str_field(item, _RED_SRC_KEYS)
            dst = _first_str_field(item, _RED_DST_KEYS)
            if not src:
                warnings.append(f"第 {pos + 1} 項規則原文為空，已略過")
                continue
            order_val = item.get("sortOrder")
            sort_key = (float(order_val), pos) if isinstance(order_val, (int, float)) else (float("inf"), pos)
            indexed_items.append((
                sort_key,
                ReplacementRule(
                    src=src,
                    dst=dst,
                    regex=bool(item.get("regex", item.get("isRegex", False))),
                    case_sensitive=bool(item.get("case_sensitive", True)),
                    enabled=bool(item.get("enabled", True)),
                    multiline=bool(item.get("multiline", item.get("isMultiline", False))),
                ),
            ))
        if has_sort_order:
            indexed_items.sort(key=lambda pair: pair[0])
        rules = [pair[1] for pair in indexed_items]
        return rules, warnings

    warnings.append("不支援的 JSON 規則格式")
    return rules, warnings


def _decode_red_v2_payload(raw: bytes) -> bytes:
    if len(raw) < _RED_V2_HEADER_SIZE:
        raise ValueError("此 .red 檔案為 Reeden 私人加密或損毀格式，無法匯入。")
    manifest_len = int.from_bytes(raw[4:8], "big")
    manifest_start = _RED_V2_HEADER_SIZE
    manifest_end = manifest_start + manifest_len
    if manifest_len <= 0 or manifest_end > len(raw):
        raise ValueError("此 .red 檔案標頭長度無效，無法匯入。")
    try:
        manifest = json.loads(raw[manifest_start:manifest_end].decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"無法解析 .red 檔頭資訊: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValueError("無效的 .red 檔頭格式")
    container_mode = str(manifest.get("containerMode") or "").strip().lower()
    algorithm = str(manifest.get("algorithm") or "").strip().lower()
    if "private" in container_mode or (algorithm and algorithm not in _RED_V2_PLAIN_ALGORITHMS):
        raise ValueError("此 .red 檔案為 Reeden 私人加密格式，無法直接匯入；請改用未加密／可分享的 .red、.json 或 .txt 規則檔。")
    return raw[manifest_end:]


def _parse_red_bytes(raw: bytes) -> Tuple[List[ReplacementRule], List[str]]:
    is_red_v1 = raw.startswith(_RED_HEADER)
    is_red_v2 = raw.startswith(_RED_V2_HEADER)
    payload_bytes = raw
    if is_red_v1:
        payload_bytes = raw[len(_RED_HEADER):]
    elif is_red_v2:
        payload_bytes = _decode_red_v2_payload(raw)

    candidates: List[bytes] = [payload_bytes]
    if payload_bytes[:2] == b"\x1f\x8b":
        try:
            candidates.insert(0, gzip.decompress(payload_bytes))
        except Exception as exc:
            if is_red_v1 or is_red_v2:
                raise ValueError(f"此 .red 檔案為 Reeden 私人加密格式或壓縮損毀，無法匯入 ({exc})") from exc
            raise ValueError(f".red gzip 解壓失敗: {exc}") from exc

    for candidate in candidates:
        for enc in _RULE_DECODE_ENCODINGS:
            try:
                text = candidate.decode(enc)
            except UnicodeDecodeError:
                continue
            stripped = text.strip()
            if not stripped:
                return [], []
            if stripped.startswith(("{", "[")):
                try:
                    payload = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    if is_red_v1 or is_red_v2:
                        raise ValueError(f"此 .red 檔案為 Reeden 私人加密格式或 JSON 損毀，無法匯入 ({exc})") from exc
                    raise
                return _rules_from_json_payload(payload)
            if not (is_red_v1 or is_red_v2):
                return parse_rule_text(text)

    if is_red_v1 or is_red_v2:
        raise ValueError("此 .red 檔案為 Reeden 私人加密格式，無法直接匯入；請改用純文字 .txt 或未加密的 .json / .red 規則檔。")
    raise ValueError("無法解析此 .red 規則檔內容")


def parse_rule_file_bytes(filename: str, raw: bytes) -> Tuple[List[ReplacementRule], List[str]]:
    """Decode and parse uploaded .txt / .json / .red replacement rules."""
    ext = os.path.splitext(filename or "")[1].lower()
    if ext == ".red":
        return _parse_red_bytes(raw)

    last_err: Optional[Exception] = None
    for enc in _RULE_DECODE_ENCODINGS:
        try:
            text = raw.decode(enc)
            if ext == ".json":
                payload = json.loads(text)
                return _rules_from_json_payload(payload)
            return parse_rule_text(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            last_err = exc
            continue

    raise ValueError(f"規則檔案無法解析 ({last_err})")


def format_rules_as_txt(rules: Sequence[ReplacementRule]) -> str:
    """Serialize rules back to portable .txt (`src->dst` or `#->#` when edge spaces exist)."""
    lines: List[str] = []
    for r in rules:
        if not r.src:
            continue
        use_anchor = r.src.endswith((" ", "\t")) or r.dst.startswith((" ", "\t"))
        sep = "#->#" if use_anchor else "->"
        lines.append(f"{r.src}{sep}{r.dst}")
    return "\n".join(lines) + ("\n" if lines else "")


def _python_regex_template(dst: str) -> str:
    """Convert JS/Reeden $1..$N and $& backreferences into Python re.Match.expand syntax."""
    if "$" not in dst:
        return dst

    def _sub(m: re.Match[str]) -> str:
        tok = m.group(0)
        if tok == "$$":
            return "$"
        if tok == "$&":
            return r"\g<0>"
        return rf"\g<{m.group(1)}>"

    return _JS_BACKREF_RE.sub(_sub, dst)


def _prepare_rules(
    rules: Sequence[ReplacementRule],
) -> Tuple[List[Tuple[int, ReplacementRule, re.Pattern[str]]], List[str]]:
    compiled: List[Tuple[int, ReplacementRule, re.Pattern[str]]] = []
    errors: List[str] = []
    for idx, rule in enumerate(rules):
        if not rule.enabled or not rule.src:
            continue
        flags = 0 if rule.case_sensitive else re.IGNORECASE
        if rule.regex and getattr(rule, "multiline", False):
            flags |= re.MULTILINE
        pattern_src = rule.src if rule.regex else re.escape(rule.src)
        try:
            pattern = re.compile(pattern_src, flags)
        except re.error as exc:
            errors.append(f"Rule {idx + 1} invalid regex ({rule.src!r}): {exc}")
            continue
        compiled.append((idx, rule, pattern))
    return compiled, errors


def _substitute_with_pattern(
    text: str,
    rule_index: int,
    rule: ReplacementRule,
    pattern: re.Pattern[str],
    *,
    capture_occurrences: bool = False,
    max_occurrences: int = MAX_STORED_OCCURRENCES_PER_RULE,
    file_name: str = "",
    location: str = "",
) -> Tuple[str, int, List[ReplacementOccurrence], Optional[str]]:
    matches = list(pattern.finditer(text))
    if not matches:
        return text, 0, [], None

    out_parts: List[str] = []
    occurrences: List[ReplacementOccurrence] = []
    cursor = 0
    count = 0

    for m in matches:
        start, end = m.span()
        if start == end and count > 0 and start == cursor:
            continue
        if rule.regex:
            try:
                repl = m.expand(_python_regex_template(rule.dst))
            except re.error as exc:
                return text, 0, [], f"Rule {rule_index + 1} invalid replacement template ({rule.dst!r}): {exc}"
        else:
            repl = rule.dst

        out_parts.append(text[cursor:start])
        out_parts.append(repl)
        cursor = end
        count += 1

        if capture_occurrences and len(occurrences) < max_occurrences:
            before_start = max(0, start - DEFAULT_CONTEXT_CHARS)
            after_end = min(len(text), end + DEFAULT_CONTEXT_CHARS)
            occurrences.append(
                ReplacementOccurrence(
                    rule_index=rule_index,
                    src=rule.src,
                    dst=rule.dst,
                    regex=rule.regex,
                    case_sensitive=rule.case_sensitive,
                    before_context=text[before_start:start],
                    match_text=text[start:end],
                    after_context=text[end:after_end],
                    replacement_text=repl,
                    file_name=file_name,
                    location=location,
                )
            )

    out_parts.append(text[cursor:])
    return "".join(out_parts), count, occurrences, None


def apply_rules(
    text: str,
    rules: Sequence[ReplacementRule],
    *,
    capture_occurrences: bool = True,
    file_name: str = "",
    location: str = "",
) -> ReplacementApplyResult:
    """Apply enabled replacement rules sequentially to a single string."""
    compiled, errors = _prepare_rules(rules)
    current = text or ""
    total_count = 0
    collected: List[ReplacementOccurrence] = []

    for rule_index, rule, pattern in compiled:
        new_text, count, occs, err = _substitute_with_pattern(
            current,
            rule_index,
            rule,
            pattern,
            capture_occurrences=capture_occurrences,
            file_name=file_name,
            location=location,
        )
        if err:
            errors.append(err)
            continue
        current = new_text
        total_count += count
        collected.extend(occs)

    return ReplacementApplyResult(
        text=current,
        replacement_count=total_count,
        errors=errors,
        occurrences=collected,
    )


def _apply_rules_to_slots(
    slots: List[Tuple[str, str]],
    compiled: Sequence[Tuple[int, ReplacementRule, re.Pattern[str]]],
    *,
    capture_occurrences: bool = True,
    file_name: str = "",
    occ_counts: Optional[Dict[int, int]] = None,
) -> Tuple[List[str], int, List[ReplacementOccurrence], List[str]]:
    """Apply compiled rules sequentially across text slots, preserving slot boundaries."""
    texts = [val for _, val in slots]
    total_count = 0
    collected: List[ReplacementOccurrence] = []
    errors: List[str] = []
    counts = occ_counts if occ_counts is not None else {}

    for rule_index, rule, pattern in compiled:
        remaining = MAX_STORED_OCCURRENCES_PER_RULE - counts.get(rule_index, 0)
        rule_failed = False
        for i, slot_text in enumerate(texts):
            if not slot_text:
                continue
            loc = slots[i][0]
            new_val, c, occs, err = _substitute_with_pattern(
                slot_text,
                rule_index,
                rule,
                pattern,
                capture_occurrences=capture_occurrences and remaining > 0,
                max_occurrences=max(0, remaining),
                file_name=file_name,
                location=loc,
            )
            if err:
                errors.append(err)
                rule_failed = True
                break
            if c:
                texts[i] = new_val
                total_count += c
                if occs:
                    collected.extend(occs)
                    counts[rule_index] = counts.get(rule_index, 0) + len(occs)
                    remaining = MAX_STORED_OCCURRENCES_PER_RULE - counts[rule_index]
        if rule_failed:
            continue

    return texts, total_count, collected, errors


def _read_text_preserving_encoding(path: str) -> Tuple[str, str, bool]:
    with open(path, "rb") as f:
        raw = f.read()
    has_utf8_bom = raw.startswith(b"\xef\xbb\xbf")
    if has_utf8_bom:
        try:
            return raw.decode("utf-8-sig"), "utf-8-sig", True
        except UnicodeDecodeError:
            pass
    for enc in _TXT_DECODE_ENCODINGS:
        try:
            return raw.decode(enc), enc, False
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8", False


def _atomic_write_bytes(path: str, data: bytes) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".ktale_repl_", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _apply_transform_to_slots(
    slots: List[Tuple[str, str]],
    slot_transform: Callable[[str], str],
) -> Tuple[List[str], int]:
    """Transform each slot string cleanly and return (new_texts, changed_slot_count)."""
    new_texts: List[str] = []
    changed_count = 0
    for _, raw_val in slots:
        updated = slot_transform(raw_val) if raw_val else raw_val
        if updated != raw_val:
            changed_count += 1
        new_texts.append(updated)
    return new_texts, changed_count


def replace_txt_file(
    file_path: str,
    rules: Sequence[ReplacementRule],
    *,
    dry_run: bool = False,
    capture_occurrences: bool = True,
    display_name: Optional[str] = None,
    slot_transform: Optional[Callable[[str], str]] = None,
) -> FileReplacementResult:
    """Apply rules (or a direct slot_transform) to a TXT file (preserving original encoding / BOM)."""
    fname = display_name or os.path.basename(file_path)
    text, encoding, has_bom = _read_text_preserving_encoding(file_path)
    if slot_transform is not None:
        new_text = slot_transform(text)
        rep_count = 1 if new_text != text else 0
        errs: List[str] = []
        occs: List[ReplacementOccurrence] = []
    else:
        res = apply_rules(
            text,
            rules,
            capture_occurrences=capture_occurrences,
            file_name=fname,
            location="TXT",
        )
        new_text = res.text
        rep_count = res.replacement_count
        errs = res.errors
        occs = res.occurrences
    changed = (new_text != text) and rep_count > 0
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
        replacement_count=rep_count,
        changed=changed,
        errors=errs,
        occurrences=occs,
    )


def _should_skip_navigable_string(node: NavigableString) -> bool:
    if isinstance(node, (Comment, Doctype, ProcessingInstruction, CData, Declaration)):
        return True
    if not str(node):
        return True
    parent = getattr(node, "parent", None)
    while parent is not None:
        pname = getattr(parent, "name", None)
        if pname and pname.lower() in _SKIP_TAG_NAMES:
            return True
        parent = getattr(parent, "parent", None)
    return False


def _replace_xhtml_markup(
    markup: str,
    compiled: Sequence[Tuple[int, ReplacementRule, re.Pattern[str]]],
    *,
    capture_occurrences: bool,
    file_name: str,
    internal_path: str,
    occ_counts: Dict[int, int],
    slot_transform: Optional[Callable[[str], str]] = None,
) -> Tuple[str, int, List[ReplacementOccurrence], List[str], bool]:
    # Preserve exact leading XML declaration / DOCTYPE header untouched if present.
    header_match = re.match(
        r"^(\s*(?:<\?xml\b[^>]*\?>\s*)?(?:<!DOCTYPE\b[^>]*>\s*)?)",
        markup,
        flags=re.IGNORECASE | re.DOTALL,
    )
    prefix_header = header_match.group(1) if header_match else ""
    body_markup = markup[len(prefix_header):]

    soup = BeautifulSoup(body_markup, "html.parser")
    root = soup.body if soup.body is not None else soup

    nodes: List[NavigableString] = []
    slots: List[Tuple[str, str]] = []
    for desc in root.descendants:
        if isinstance(desc, NavigableString) and not _should_skip_navigable_string(desc):
            raw_val = str(desc)
            if raw_val.strip():
                nodes.append(desc)
                slots.append((internal_path, raw_val))

    if not nodes:
        return markup, 0, [], [], False

    if slot_transform is not None:
        new_texts, count = _apply_transform_to_slots(slots, slot_transform)
        occs, errors = [], []
    else:
        new_texts, count, occs, errors = _apply_rules_to_slots(
            slots,
            compiled,
            capture_occurrences=capture_occurrences,
            file_name=file_name,
            occ_counts=occ_counts,
        )
    if count <= 0:
        return markup, 0, [], errors, False

    changed = False
    for node, new_val in zip(nodes, new_texts):
        if str(node) != new_val:
            node.replace_with(NavigableString(new_val))
            changed = True

    if not changed:
        return markup, 0, occs, errors, False

    return prefix_header + str(soup), count, occs, errors, True


def _replace_ncx_markup(
    markup: str,
    compiled: Sequence[Tuple[int, ReplacementRule, re.Pattern[str]]],
    *,
    capture_occurrences: bool,
    file_name: str,
    internal_path: str,
    occ_counts: Dict[int, int],
    slot_transform: Optional[Callable[[str], str]] = None,
) -> Tuple[str, int, List[ReplacementOccurrence], List[str], bool]:
    slots: List[Tuple[str, str]] = []
    matches = list(_NCX_TEXT_RE.finditer(markup))
    for m in matches:
        inner = html.unescape(m.group(2))
        slots.append((internal_path, inner))

    if not slots:
        return markup, 0, [], [], False

    if slot_transform is not None:
        new_texts, count = _apply_transform_to_slots(slots, slot_transform)
        occs, errors = [], []
    else:
        new_texts, count, occs, errors = _apply_rules_to_slots(
            slots,
            compiled,
            capture_occurrences=capture_occurrences,
            file_name=file_name,
            occ_counts=occ_counts,
        )
    if count <= 0:
        return markup, 0, [], errors, False

    out_parts: List[str] = []
    cursor = 0
    changed = False
    for m, new_inner in zip(matches, new_texts):
        old_inner = html.unescape(m.group(2))
        out_parts.append(markup[cursor:m.start()])
        if new_inner != old_inner:
            changed = True
            escaped = html.escape(new_inner, quote=False)
            out_parts.append(f"{m.group(1)}{escaped}{m.group(3)}")
        else:
            out_parts.append(m.group(0))
        cursor = m.end()
    out_parts.append(markup[cursor:])
    return "".join(out_parts), count, occs, errors, changed


def _collect_spine_and_toc_targets(zf: zipfile.ZipFile) -> Tuple[List[str], List[str]]:
    """Find ordered XHTML spine files and NCX files from META-INF/container.xml -> OPF."""
    namelist = set(zf.namelist())
    opf_path: Optional[str] = None
    if "META-INF/container.xml" in namelist:
        try:
            container_xml = zf.read("META-INF/container.xml").decode("utf-8", errors="ignore")
            m = re.search(r'full-path=["\']([^"\']+)["\']', container_xml)
            if m and m.group(1) in namelist:
                opf_path = m.group(1)
        except Exception:
            opf_path = None

    if not opf_path:
        for name in zf.namelist():
            if name.lower().endswith(".opf"):
                opf_path = name
                break

    xhtml_files: List[str] = []
    ncx_files: List[str] = []
    if opf_path and opf_path in namelist:
        try:
            opf_bytes = zf.read(opf_path)
            opf_root = ET.fromstring(opf_bytes)
            opf_dir = os.path.dirname(opf_path)
            id_to_entry: Dict[str, Tuple[str, str]] = {}
            for elem in opf_root.iter():
                tag = elem.tag.split("}", 1)[-1].lower()
                if tag != "item":
                    continue
                item_id = elem.attrib.get("id")
                href = elem.attrib.get("href")
                mtype = (elem.attrib.get("media-type") or "").lower()
                if not item_id or not href:
                    continue
                resolved = unquote(href).split("#", 1)[0]
                full = f"{opf_dir}/{resolved}" if opf_dir else resolved
                full = os.path.normpath(full).replace("\\", "/").lstrip("./")
                if full not in namelist:
                    continue
                id_to_entry[item_id] = (full, mtype)
                if mtype == "application/x-dtbncx+xml" or full.lower().endswith(".ncx"):
                    if full not in ncx_files:
                        ncx_files.append(full)
                elif mtype in ("application/xhtml+xml", "text/html") and "nav" in (elem.attrib.get("properties") or ""):
                    if full not in xhtml_files:
                        xhtml_files.append(full)

            for elem in opf_root.iter():
                tag = elem.tag.split("}", 1)[-1].lower()
                if tag != "itemref":
                    continue
                ref_id = elem.attrib.get("idref")
                if ref_id in id_to_entry:
                    full, _ = id_to_entry[ref_id]
                    if full not in xhtml_files:
                        xhtml_files.append(full)
        except Exception:
            pass

    # Fallback: include any remaining xhtml/html/ncx files not listed in spine/manifest
    for name in zf.namelist():
        low = name.lower()
        if low.endswith((".xhtml", ".html", ".htm")) and name not in xhtml_files:
            xhtml_files.append(name)
        elif low.endswith(".ncx") and name not in ncx_files:
            ncx_files.append(name)

    return xhtml_files, ncx_files


def replace_epub_file(
    file_path: str,
    rules: Sequence[ReplacementRule],
    *,
    dry_run: bool = False,
    capture_occurrences: bool = True,
    display_name: Optional[str] = None,
    slot_transform: Optional[Callable[[str], str]] = None,
    member_gate: Optional[Callable[[str], bool]] = None,
) -> FileReplacementResult:
    """
    Apply replacement rules sequentially across an EPUB's text slots without damaging
    CSS, inline HTML/ruby tags, whitespace, XML declarations, DOCTYPE, or archive packaging.
    """
    fname = display_name or os.path.basename(file_path)
    compiled: List[Tuple[int, ReplacementRule, re.Pattern[str]]] = []
    errors: List[str] = []
    if slot_transform is None:
        compiled, errors = _prepare_rules(rules)
        if not compiled:
            return FileReplacementResult(
                file_path=file_path,
                file_name=fname,
                replacement_count=0,
                changed=False,
                errors=errors,
                occurrences=[],
            )

    occ_counts: Dict[int, int] = {}
    all_occurrences: List[ReplacementOccurrence] = []
    total_count = 0
    replacements_by_member: Dict[str, bytes] = {}

    tmp_zip_to_replace: Optional[str] = None
    with zipfile.ZipFile(file_path, "r") as zf:
        xhtml_targets, ncx_targets = _collect_spine_and_toc_targets(zf)
        for member in xhtml_targets:
            raw = zf.read(member)
            text = raw.decode("utf-8", errors="replace")
            if member_gate is not None and not member_gate(text):
                continue
            new_text, c, occs, errs, changed = _replace_xhtml_markup(
                text,
                compiled,
                capture_occurrences=capture_occurrences,
                file_name=fname,
                internal_path=member,
                occ_counts=occ_counts,
                slot_transform=slot_transform,
            )
            total_count += c
            all_occurrences.extend(occs)
            for err in errs:
                if err not in errors:
                    errors.append(err)
            if changed:
                replacements_by_member[member] = new_text.encode("utf-8")

        for member in ncx_targets:
            raw = zf.read(member)
            text = raw.decode("utf-8", errors="replace")
            if member_gate is not None and not member_gate(text):
                continue
            new_text, c, occs, errs, changed = _replace_ncx_markup(
                text,
                compiled,
                capture_occurrences=capture_occurrences,
                file_name=fname,
                internal_path=member,
                occ_counts=occ_counts,
                slot_transform=slot_transform,
            )
            total_count += c
            all_occurrences.extend(occs)
            for err in errs:
                if err not in errors:
                    errors.append(err)
            if changed:
                replacements_by_member[member] = new_text.encode("utf-8")

        if not dry_run and replacements_by_member:
            parent = os.path.dirname(os.path.abspath(file_path))
            os.makedirs(parent, exist_ok=True)
            fd, tmp_zip = tempfile.mkstemp(prefix=".ktale_epub_repl_", suffix=".epub", dir=parent)
            os.close(fd)
            try:
                infos = zf.infolist()
                with zipfile.ZipFile(tmp_zip, "w") as zout:
                    # Write mimetype first uncompressed when present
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
                        new_info.compress_type = zipfile.ZIP_DEFLATED if info.compress_type != zipfile.ZIP_STORED else zipfile.ZIP_STORED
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
        errors=errors,
        occurrences=all_occurrences,
    )


_CJK_IDEOGRAPH_RE = re.compile(r"[\u4e00-\u9fff]")
_HANGUL_CHAR_RE = re.compile(r"[\uac00-\ud7af]")


def _looks_like_chinese_content(raw_markup_or_text: str) -> bool:
    """Return True only when text contains Chinese characters and is not predominantly Hangul."""
    zh_count = len(_CJK_IDEOGRAPH_RE.findall(raw_markup_or_text or ""))
    if zh_count == 0:
        return False
    ko_count = len(_HANGUL_CHAR_RE.findall(raw_markup_or_text or ""))
    return zh_count >= ko_count


def normalize_file_default_traditional_rules(
    file_path: str,
    target_lang: str = "zh-HK",
    *,
    dry_run: bool = False,
    post_replace_config: Optional[Dict[str, object]] = None,
) -> bool:
    """
    Apply default (or user-customized) Traditional Chinese & post-replace normalization
    in-place on an EPUB/TXT file. Skips non-Chinese chapters/files cleanly.
    """
    from language.traditional_converter import apply_default_traditional_rules, normalize_output_language

    if post_replace_config is None and normalize_output_language(target_lang) == "simplified":
        return False
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in (".epub", ".txt") or not os.path.exists(file_path):
        return False

    def _transform(val: str) -> str:
        return apply_default_traditional_rules(
            val, target_lang=target_lang, post_replace_config=post_replace_config
        )

    if ext == ".epub":
        res = replace_epub_file(
            file_path,
            (),
            dry_run=dry_run,
            capture_occurrences=False,
            slot_transform=_transform,
            member_gate=_looks_like_chinese_content,
        )
        return bool(res.changed)

    res = replace_txt_file(
        file_path,
        (),
        dry_run=dry_run,
        capture_occurrences=False,
        slot_transform=lambda txt: _transform(txt) if _looks_like_chinese_content(txt) else txt,
    )
    return bool(res.changed)


def replace_file(
    file_path: str,
    rules: Sequence[ReplacementRule],
    *,
    dry_run: bool = False,
    capture_occurrences: bool = True,
    display_name: Optional[str] = None,
) -> FileReplacementResult:
    """Dispatch replacement by file extension (.epub vs .txt)."""
    ext = os.path.splitext(file_path)[1].lower()
    if ext == ".epub":
        return replace_epub_file(
            file_path,
            rules,
            dry_run=dry_run,
            capture_occurrences=capture_occurrences,
            display_name=display_name,
        )
    if ext == ".txt":
        return replace_txt_file(
            file_path,
            rules,
            dry_run=dry_run,
            capture_occurrences=capture_occurrences,
            display_name=display_name,
        )
    return FileReplacementResult(
        file_path=file_path,
        file_name=display_name or os.path.basename(file_path),
        errors=[f"不支援的檔案格式: {ext or '未知'}"],
    )


def summarize_results(
    results: Iterable[FileReplacementResult],
    rules: Sequence[ReplacementRule],
) -> Dict[str, object]:
    """Build structured report payload grouped by rule + flat file stats."""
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
                entry = {
                    "rule_index": occ.rule_index,
                    "src": occ.src,
                    "dst": occ.dst,
                    "regex": occ.regex,
                    "case_sensitive": occ.case_sensitive,
                    "match_count": 0,
                    "occurrences": [],
                }
                by_rule[occ.rule_index] = entry
            entry["match_count"] += 1
            if len(entry["occurrences"]) < MAX_STORED_OCCURRENCES_PER_RULE:
                entry["occurrences"].append(occ.to_dict())

    # Include zero-hit enabled rules if desired? Keep compact: summarize active rule hit counts separately
    rule_summaries = [by_rule[k] for k in sorted(by_rule.keys())]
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
        "enabled_rules": sum(1 for rule in rules if rule.enabled and rule.src),
        "errors": all_errors,
        "files": files_summary,
        "rule_summaries": rule_summaries,
    }
