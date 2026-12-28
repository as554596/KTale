# -*- coding: utf-8 -*-
"""Quality evaluation (6-layer deterministic rules) and EPUB report generation/writeback."""

import json
import os
import posixpath
import re
import tempfile
import unicodedata
import defusedxml.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

from bs4 import BeautifulSoup, Comment, Doctype, NavigableString, ProcessingInstruction

_ZERO_WIDTH_CHARS = frozenset("\u200b\u200c\u200d\u200e\u200f\ufeff\u2060")
_HANGUL_CHAR_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
_HANGUL_KANA_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f\u3040-\u309f\u30a0-\u30ff]")
_SOURCE_SCRIPT_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f\u3040-\u309f\u30a0-\u30ffA-Za-z]")
_KO_PARTICLE_SUFFIX_RE = r"(?:(?:님|씨|들)?(?:에서|에게|한테|이랑|으로|부터|까지|처럼|보다|은|는|이|가|을|를|의|에|께|도|만|와|과|랑|로))?"
_PLACEHOLDER_RE = re.compile(r"\[\[T\d+\]\]|\{\{[A-Z0-9_]+\}\}")
_ANOMALY_RULES = [
    ("模型思考標籤外洩", re.compile(r"<\s*/?\s*(?:think|thinking|reasoning|thought)\b[^>]*>", re.I)),
    ("未閉合推理前綴", re.compile(r"^\s*(?:Thought|Reasoning|Thinking)\s*:", re.I)),
    ("模型拒絕或系統提示外洩", re.compile(r"\b(?:As an AI|I cannot translate|I'm sorry,\s*I can't)\b|抱歉[，,]?\s*我無法|作為一個\s*AI|以下是翻譯結果|翻譯如下[：:]", re.I)),
    ("模型包裝前綴外洩", re.compile(r"^\s*(?:translation|translated text|target text|譯文|译文|翻譯結果|翻译结果|翻譯|翻译|目標文本|目标文本)\s*[:：]|^\s*(?:here is|here's)\b.{0,40}\btranslation\b|^\s*(?:以下是|下面是).{0,16}(?:譯文|译文|翻譯|翻译)|```", re.I | re.M)),
    ("API 錯誤訊息混入", re.compile(r"\b(?:Rate limit|429 Too Many Requests|502 Bad Gateway)\b|(?:^|\n)\s*Error:\s|Traceback \(most recent call last\)", re.I)),
    ("異常重複退化", re.compile(r"(\S{6,}?)\1{3,}|((?:(?!哈哈|呵呵|嘿嘿|哇哇|啊啊|哦哦|嗯嗯)\S){4,5}?)\2{4,}")),
]
_CJK_IDEOGRAPH_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_PUNCTUATION_COUNT_RE = re.compile(r"[,.;:!?，。；：！？、「」『』《》〈〉…—–]")
_SENTENCE_ENDER_RE = re.compile(r"[.!?。！？…]")
_TRUNCATION_CLOSING_QUOTES = frozenset("”’』」〉》】）»›\"'")
_ENGLISH_FUNCTION_WORDS = frozenset({
    "a", "about", "after", "all", "am", "an", "and", "are", "as", "at", "be", "been",
    "but", "by", "can", "could", "did", "do", "does", "for", "from", "had", "has",
    "have", "he", "her", "hers", "him", "his", "i", "if", "in", "into", "is", "it",
    "its", "me", "my", "not", "of", "on", "or", "our", "ours", "she", "should",
    "that", "the", "their", "theirs", "them", "they", "this", "those", "to", "under",
    "up", "us", "was", "we", "were", "with", "would", "you", "your", "yours",
})
_FOREIGN_SCRIPT_RE = re.compile(r"[\u0400-\u04ff\u0e00-\u0e7f\u0600-\u06ff]")
_KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")
# Lookarounds on ASCII letters avoid failing at CJK-ASCII boundaries (since CJK chars match \w in Python 3)
_ENGLISH_WORD_RE = re.compile(r"(?<![A-Za-z])[A-Za-z]{2,}(?![A-Za-z])")
_URL_OR_TAG_RE = re.compile(r"https?://\S+|www\.\S+|\S+@\S+\.\S+|<[^>]+>", re.I)
_ISBN_OR_ISSN_RE = re.compile(r"\b(?:ISBN(?:-1[03])?|ISSN|DOI)\s*[:：]?\s*[0-9Xx\-./]{6,}", re.I)
_PHONE_CODE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,4}[\s-]?)?(?:\(?\d{2,4}\)?[\s-])\d{3,4}[\s-]\d{3,4}(?!\d)")
_WHITELIST_WHOLE_ISBN_RE = re.compile(r"^(?:ISBN(?:-1[03])?|ISSN|DOI)\s*[:：]?\s*[0-9Xx\-\s./]{5,}$", re.I)
_WHITELIST_WHOLE_URL_EMAIL_RE = re.compile(r"^(?:https?://\S+|www\.\S+|\S+@\S+\.\S+|@[A-Za-z0-9_.-]{2,})$", re.I)
_WHITELIST_WHOLE_PHONE_OR_CODE_RE = re.compile(r"^[\d\s\-+().:/#*]{4,}$")
_WHITELIST_ALLCAPS_ABBR_RE = re.compile(r"^(?=.*[A-Z])[A-Z0-9&/+._-]{1,8}$")
_HANGUL_JAMO_LAUGH_RE = re.compile(r"^[ㅋㅎㅠㅜㅗㅛ\s!?.~…^]+$")
_HANGUL_SHORT_ONOMATOPOEIA_SET = frozenset({
    "아", "어", "음", "흠", "헉", "앗", "악", "으악", "와", "오", "야", "헤", "히",
    "훗", "풋", "쓱", "톡", "툭", "쿵", "쾅", "쨍", "짝짝", "두근두근", "후", "휴",
    "에이", "어머", "아이고", "이크", "켁", "콜록", "훌쩍",
})
_ALLOWED_EN_ACRONYMS = frozenset({
    "AI", "OK", "VIP", "MVP", "NPC", "BGM", "CCTV", "SNS", "SMS", "CEO", "CFO", "CTO", "COO",
    "DNA", "GPS", "PC", "TV", "ID", "IP", "IQ", "EQ", "HP", "MP", "SP", "XP", "LP", "CD",
    "DVD", "USB", "PDF", "EPUB", "TXT", "ISBN", "ISSN", "TEL", "FAX", "URL", "QR", "HTML",
    "CSS", "XML", "JSON", "HTTP", "HTTPS", "APP", "MC", "PD", "DJ", "MV", "CF", "CM", "CG",
    "OST", "PK", "VS", "KO", "NO", "NG", "OP", "ED", "SS", "SR", "SSR", "UR", "EX", "BL",
    "GL", "BG", "SM", "SF", "RPG", "MMO", "FPS", "DIY", "ATM", "ICU", "ER", "FBI", "CIA",
    "UN", "EU", "US", "UK", "IT", "HR", "PR", "UI", "UX", "AR", "VR", "LED", "FAQ", "ASAP",
    "FYI", "PV",
})
_ALLOWED_EN_UNITS = frozenset({"cm", "mm", "km", "kg", "mg", "ml", "dl", "gb", "mb", "kb", "tb", "hz"})


def _is_whitelisted_nontranslatable(src: str, tgt: str) -> bool:
    """Return True when source/target is purely a non-translatable identifier, URL, phone, or uppercase abbreviation."""
    s = (src or "").strip()
    t = (tgt or "").strip()
    if not s and not t:
        return True
    check = t or s
    if (
        _WHITELIST_WHOLE_ISBN_RE.match(check)
        or _WHITELIST_WHOLE_URL_EMAIL_RE.match(check)
        or _WHITELIST_WHOLE_PHONE_OR_CODE_RE.match(check)
    ):
        return True
    if _WHITELIST_ALLCAPS_ABBR_RE.match(s) and (t == s or _WHITELIST_ALLCAPS_ABBR_RE.match(t)):
        return True
    if s.upper() in _ALLOWED_EN_ACRONYMS and t.upper() == s.upper():
        return True
    return False


def _detect_suspected_false_positive(src: str, tgt: str, source_lang: str = "ko") -> str:
    """Classify isolated jamo laughs, short onomatopoeia, or short non-English-book ASCII labels as suspected false positives."""
    s = (src or "").strip()
    t = (tgt or "").strip()
    if not s or s != t:
        return ""
    if _HANGUL_JAMO_LAUGH_RE.match(s):
        return "疑似誤判（韓文擬聲／顏文字）"
    core = re.sub(r"[!?.~…\s]+", "", s)
    if core in _HANGUL_SHORT_ONOMATOPOEIA_SET:
        return "疑似誤判（短擬聲／感嘆詞）"
    # Repeating identical Hangul syllable onomatopoeia (e.g. 아아아, 하하하, 후후)
    if 2 <= len(core) <= 6 and _HANGUL_CHAR_RE.search(core) and len(set(core)) <= 2:
        return "疑似誤判（擬聲詞或語氣重複）"
    # Short non-sentence ASCII label/heading (e.g. "Chapter 1", "Prologue", "Side Story") in non-English source books
    if (
        (source_lang or "").lower()[:2] != "en"
        and not _HANGUL_KANA_RE.search(s)
        and not s.endswith((".", "!", "?"))
        and len(s.split()) <= 3
        and re.fullmatch(r"[A-Za-z0-9\s:_&/+#-]{2,28}", s)
    ):
        return "疑似誤判（英文專名或章節標記）"
    return ""


def _extract_glossary_en_tokens(glossary) -> set:
    tokens = set()
    if not glossary:
        return tokens
    items = glossary.items() if isinstance(glossary, dict) else glossary
    for entry in items:
        if isinstance(entry, dict):
            dst = str(entry.get("dst") or "")
        elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
            dst = str(entry[1] or "")
        else:
            dst = ""
        for tok in _ENGLISH_WORD_RE.findall(dst):
            tokens.add(tok.lower())
    return tokens


def _strip_closing_quotes(text: str) -> str:
    s = (text or "").rstrip()
    while s and s[-1] in _TRUNCATION_CLOSING_QUOTES:
        s = s[:-1].rstrip()
    return s


def _detect_truncation_reason(src: str, tgt: str) -> str:
    src_s = _strip_closing_quotes(src.strip())
    tgt_s = _strip_closing_quotes(tgt.strip())
    if src_s and src_s[-1] in ".!?。！？…" and len(src_s) >= 12 and len(tgt_s) >= 6:
        if tgt_s[-1] not in ".!?。！？…" and tgt_s[-1].isalnum() and not _SENTENCE_ENDER_RE.search(tgt_s):
            return "譯文疑似在句中截斷（句尾未閉合）"
    if len(src.strip()) >= 30:
        src_enders = len(_SENTENCE_ENDER_RE.findall(src))
        if src_enders >= 3:
            tgt_enders = len(_SENTENCE_ENDER_RE.findall(tgt))
            if tgt_enders < src_enders * 0.5:
                return f"譯文疑似遺漏句尾（原文 {src_enders} 句、譯文僅 {tgt_enders} 句）"
    return ""


def _detect_english_function_leak(src: str, tgt: str, glossary=None) -> List[str]:
    """Detect newly introduced English function words (bag-of-words diff against source)."""
    from collections import Counter
    src_clean = _URL_OR_TAG_RE.sub(" ", _PLACEHOLDER_RE.sub(" ", src or ""))
    tgt_clean = _URL_OR_TAG_RE.sub(" ", _PLACEHOLDER_RE.sub(" ", tgt or ""))
    tgt_words = _ENGLISH_WORD_RE.findall(tgt_clean)
    if not tgt_words:
        return []
    src_counts = Counter(w.lower() for w in _ENGLISH_WORD_RE.findall(src_clean))
    glossary_tokens = _extract_glossary_en_tokens(glossary)
    introduced = []
    for tok in tgt_words:
        low = tok.lower()
        if src_counts[low] > 0:
            src_counts[low] -= 1
            continue
        if tok in _ALLOWED_EN_ACRONYMS or low in _ALLOWED_EN_UNITS or low in glossary_tokens:
            continue
        introduced.append(tok)
    func_hits = [w for w in introduced if w.lower() in _ENGLISH_FUNCTION_WORDS]
    if _CJK_IDEOGRAPH_RE.search(tgt_clean) and func_hits:
        return list(dict.fromkeys(func_hits))
    if len(introduced) >= 3 and len(func_hits) >= 2 and (len(func_hits) / len(introduced)) >= 0.40:
        return list(dict.fromkeys(func_hits))
    return []


def detect_unexpected_english(src: str, tgt: str, glossary=None, source_lang: str = "ko", target_lang: str = "zh"):
    """Detect stray English words in Chinese output when the source text contained no English."""
    if not (target_lang or "zh").lower().startswith("zh"):
        return []
    if (source_lang or "").lower() == "en":
        return []
    src_str = (src or "").strip()
    tgt_str = (tgt or "").strip()
    if not src_str or not tgt_str or src_str == tgt_str:
        return []

    src_clean = _PHONE_CODE_RE.sub(" ", _ISBN_OR_ISSN_RE.sub(" ", _URL_OR_TAG_RE.sub(" ", _PLACEHOLDER_RE.sub(" ", src_str))))
    if _ENGLISH_WORD_RE.search(src_clean):
        return []

    tgt_clean = _PHONE_CODE_RE.sub(" ", _ISBN_OR_ISSN_RE.sub(" ", _URL_OR_TAG_RE.sub(" ", _PLACEHOLDER_RE.sub(" ", tgt_str))))
    candidates = _ENGLISH_WORD_RE.findall(tgt_clean)
    if not candidates:
        return []

    glossary_tokens = _extract_glossary_en_tokens(glossary)
    bad = []
    for tok in candidates:
        if tok in _ALLOWED_EN_ACRONYMS or re.fullmatch(r"[A-Z]{2,5}", tok):
            continue
        if tok.lower() in _ALLOWED_EN_UNITS or tok.lower() in glossary_tokens:
            continue
        bad.append(tok)
    return list(dict.fromkeys(bad))


def _strip_for_measure(text: str) -> str:
    """Strip whitespace, zero-width chars, and Unicode punctuation/symbols."""
    if not text:
        return ""
    return "".join(
        ch for ch in text
        if not (
            ch.isspace()
            or ch in _ZERO_WIDTH_CHARS
            or unicodedata.category(ch)[0] in ("P", "S")
        )
    )


_PERSON_CATEGORY_RE = re.compile(r"(人名|男性|女性|性別|角色|人物|인물|person)", re.I)


def _is_person_category(category: str) -> bool:
    return bool(_PERSON_CATEGORY_RE.search(str(category or "").strip()))


def _is_single_char_person_entry(g_src: str, variants: Sequence[str], is_person: bool) -> bool:
    if not is_person:
        return False
    src_compact = re.sub(r"\s+", "", str(g_src or ""))
    if len(src_compact) <= 1:
        return True
    variant_compacts = [
        re.sub(r"\s+", "", str(v or ""))
        for v in (variants or [])
        if str(v or "").strip()
    ]
    if variant_compacts and all(len(v) <= 1 for v in variant_compacts):
        return True
    return False


def _normalize_glossary_entries_with_meta(glossary) -> List[Tuple[str, List[str], bool]]:
    """Normalize glossary dict/list into [(src, [dst_variants], is_person)] sorted longest-src-first."""
    entries: List[Tuple[str, List[str], bool]] = []
    if isinstance(glossary, dict):
        for src, dst in glossary.items():
            s = str(src or "").strip()
            d = str(dst or "").strip()
            if s and d:
                variants = [v.strip() for v in re.split(r"[|/／]", d) if v.strip()]
                entries.append((s, variants or [d], False))
    elif isinstance(glossary, list):
        for term in glossary:
            if not isinstance(term, dict):
                continue
            s = str(term.get("src") or term.get("source_term") or "").strip()
            d = str(term.get("dst") or term.get("target_term") or "").strip()
            if not s or not d:
                continue
            variants = [v.strip() for v in re.split(r"[|/／]", d) if v.strip()]
            aliases = term.get("aliases") or []
            if isinstance(aliases, str):
                aliases = [a.strip() for a in aliases.split(",") if a.strip()]
            for a in aliases:
                if a and a not in variants:
                    variants.append(a)
            cat = str(term.get("category") or term.get("info") or term.get("notes") or "")
            entries.append((s, variants or [d], _is_person_category(cat)))
    entries.sort(key=lambda kv: len(kv[0]), reverse=True)
    return entries


def _normalize_glossary_entries(glossary) -> List[Tuple[str, List[str]]]:
    """Normalize glossary dict/list into [(src, [dst_variants])] sorted longest-src-first."""
    return [(src, variants) for src, variants, _ in _normalize_glossary_entries_with_meta(glossary)]


def evaluate_translation_quality(
    source_text: str,
    translated_text: str,
    glossary=None,
    source_lang: str = "ko",
    target_lang: str = "zh",
) -> Dict:
    """Evaluate a translated paragraph using Transoria-style 6-layer deterministic rules (0.0-1.0 confidence)."""
    src = str(source_text or "")
    tgt = str(translated_text or "")
    src_lang = (source_lang or "ko").lower()[:2]

    clean_src = _strip_for_measure(src)
    clean_tgt = _strip_for_measure(tgt)
    len_src = len(clean_src)
    len_tgt = len(clean_tgt)

    score = 100
    issue_types: List[str] = []
    issues: List[str] = []

    def _add(itype: str, msg: str):
        if itype not in issue_types:
            issue_types.append(itype)
        if msg not in issues:
            issues.append(msg)

    # 0. Strict whitelist (ISBN/URL/Email/Phone/Code/Short ALL-CAPS abbreviations)
    if _is_whitelisted_nontranslatable(src, tgt):
        return {
            "confidence": 1.0,
            "confidence_score": 100,
            "issue_types": [],
            "issues": [],
            "is_valid": True,
            "glossary_person": False,
        }

    # 1. Empty check
    is_empty = len_src >= 2 and len_tgt == 0
    if is_empty:
        _add("empty", "譯文空白")
        score = 0

    # 2. Untranslated / source residue check (with suspected-false-positive separation)
    is_untranslated = False
    is_suspected_fp = False
    if not is_empty and len_tgt > 0 and _SOURCE_SCRIPT_RE.search(clean_src):
        suspect_reason = _detect_suspected_false_positive(src, tgt, source_lang=src_lang)
        if suspect_reason:
            _add("false_positive_suspect", suspect_reason)
            score = min(score, 85)
            is_suspected_fp = True
        else:
            has_cjk_src_script = bool(_HANGUL_KANA_RE.search(clean_src))
            if clean_tgt == clean_src and (has_cjk_src_script or src_lang in ("ko", "ja") or len_src >= 4):
                _add("untranslated", "原文未翻譯（與原文相同）")
                score = 0
                is_untranslated = True
            else:
                rem_chars = len(_HANGUL_KANA_RE.findall(clean_tgt))
                rem_ratio = rem_chars / len_tgt
                if rem_ratio >= 0.20:
                    pct = int(round(rem_ratio * 100))
                    _add("untranslated", f"原文未翻譯（殘留比例 {pct}%）")
                    score = min(score, 0 if rem_ratio >= 0.80 else 10)
                    is_untranslated = True

    # 2b. Single stray Hangul character leak in Chinese target output
    target_is_zh = (target_lang or "zh").lower().startswith("zh")
    if target_is_zh and not is_empty and not is_untranslated and not is_suspected_fp and len_tgt > 0:
        stray_hangul = _HANGUL_CHAR_RE.findall(tgt)
        if stray_hangul:
            unique_chars = "".join(dict.fromkeys(stray_hangul))
            _add("hangul_leak", f"韓文殘留（含未譯字元：{unique_chars}）")
            score = min(score - 30, 65)

    # 3. Length-ratio, truncation, line-break drift, and punctuation checks
    if not is_empty and not is_untranslated and not is_suspected_fp and len_src >= 20 and src_lang in ("ko", "ja"):
        ratio = len_tgt / len_src
        if ratio < 0.32:
            _add("truncated", f"疑似嚴重漏翻或截斷（長度比 {ratio:.2f}）")
            score -= 50
        elif ratio > 1.65:
            _add("over_expanded", f"譯文異常膨脹（長度比 {ratio:.2f}）")
            score -= 25

    if not is_empty and not is_untranslated and not is_suspected_fp:
        trunc_reason = _detect_truncation_reason(src, tgt)
        if trunc_reason and "truncated" not in issue_types:
            _add("truncated", trunc_reason)
            score -= 35
        if tgt.strip().count("\n") > src.strip().count("\n"):
            _add("line_break", "譯文新增原文沒有的換行（可能混入前後文）")
            score -= 20
        src_punct = len(_PUNCTUATION_COUNT_RE.findall(src))
        tgt_punct = len(_PUNCTUATION_COUNT_RE.findall(tgt))
        punct_limit = max(12, round(src_punct * 0.75))
        if src_punct >= 2 and abs(tgt_punct - src_punct) > punct_limit:
            _add("punctuation", f"標點差異過大（原文 {src_punct}、譯文 {tgt_punct}）")
            score -= 15

    # 4. Model output anomalies (present in target, absent from source)
    anomaly_reasons = []
    for reason, pat in _ANOMALY_RULES:
        if pat.search(tgt) and not pat.search(src):
            anomaly_reasons.append(reason)
    if _FOREIGN_SCRIPT_RE.search(tgt) and not _FOREIGN_SCRIPT_RE.search(src):
        anomaly_reasons.append("異常外語字元外洩")
    if src_lang == "ko" and _KANA_RE.search(tgt) and not _KANA_RE.search(src):
        anomaly_reasons.append("未預期日文假名外洩")
    unexpected_en = detect_unexpected_english(
        src, tgt, glossary=glossary, source_lang=source_lang, target_lang=target_lang
    )
    if unexpected_en:
        anomaly_reasons.append(f"未預期英文外洩：{', '.join(unexpected_en[:4])}")
    elif target_is_zh and src_lang != "en" and not is_empty and not is_untranslated and not is_suspected_fp:
        func_leak = _detect_english_function_leak(src, tgt, glossary=glossary)
        if func_leak:
            anomaly_reasons.append(f"未預期英文功能詞外洩：{', '.join(func_leak[:4])}")
    if target_is_zh and not is_empty and not is_untranslated and not is_suspected_fp and len_tgt >= 20:
        latin_chars = len(re.findall(r"[A-Za-z]", clean_tgt))
        cjk_chars = len(_CJK_IDEOGRAPH_RE.findall(clean_tgt))
        if (latin_chars / max(len_tgt, 1)) >= 0.40 and (cjk_chars / max(len_tgt, 1)) < 0.10:
            anomaly_reasons.append("目標語言文字過少（疑似整句為外語）")
    if anomaly_reasons:
        _add("anomaly", f"模型異常（{'、'.join(anomaly_reasons)}）")
        score = min(score - 40, 40)

    # 5. Placeholder & inline token guard
    src_ph = set(_PLACEHOLDER_RE.findall(src))
    tgt_ph = set(_PLACEHOLDER_RE.findall(tgt))
    if (src_ph - tgt_ph) or (tgt_ph - src_ph):
        _add("placeholder", "遺失或殘留格式佔位符")
        score -= 35

    # 6. Longest-match-first glossary check (deduct -15 each, capped at -25)
    has_person_glossary = False
    if not is_empty and not is_untranslated and glossary:
        entries = _normalize_glossary_entries_with_meta(glossary)
        if entries:
            consumed_spans: List[Tuple[int, int]] = []
            norm_tgt = re.sub(r"\s+", "", tgt).lower()
            mismatched = []
            for g_src, variants, is_person in entries:
                if _is_single_char_person_entry(g_src, variants, is_person):
                    continue
                has_latin = bool(re.search(r"[A-Za-z]", g_src))
                has_hangul = bool(_HANGUL_CHAR_RE.search(g_src))
                flags = re.I if has_latin else 0
                if has_hangul:
                    pattern_str = (
                        rf"(?<![\uac00-\ud7af\u1100-\u11ff\u3130-\u318f])"
                        rf"{re.escape(g_src)}"
                        rf"{_KO_PARTICLE_SUFFIX_RE}"
                        rf"(?![\uac00-\ud7af\u1100-\u11ff\u3130-\u318f])"
                    )
                elif has_latin and re.fullmatch(r"[A-Za-z0-9_.-]+", g_src):
                    pattern_str = rf"(?<![A-Za-z0-9]){re.escape(g_src)}(?![A-Za-z0-9])"
                else:
                    pattern_str = re.escape(g_src)
                found_outside = False
                for m in re.finditer(pattern_str, src, flags):
                    span = (m.start(), m.end())
                    if not any(span[0] >= c[0] and span[1] <= c[1] for c in consumed_spans):
                        consumed_spans.append(span)
                        found_outside = True
                if not found_outside:
                    continue
                if not any(re.sub(r"\s+", "", v).lower() in norm_tgt for v in variants):
                    mismatched.append((g_src, variants[0], is_person))
            if mismatched:
                score -= min(25, 15 * len(mismatched))
                for g_src, g_dst, is_person in mismatched:
                    _add("glossary", f"術語不一致：{g_src} 應譯為 {g_dst}")
                    if is_person:
                        has_person_glossary = True

    score_int = max(0, min(100, int(round(score))))
    confidence = round(score_int / 100.0, 2)
    genuine_types = [t for t in issue_types if t != "false_positive_suspect"]
    return {
        "confidence": confidence,
        "confidence_score": score_int,
        "issue_types": issue_types,
        "issues": issues,
        "is_valid": len(genuine_types) == 0 and score_int >= 80,
        "glossary_person": has_person_glossary,
    }


def normalize_hangul_leak_tags(item: Dict) -> None:
    """Safely migrate legacy '韓文殘留' issue_types from 'untranslated' to 'hangul_leak'."""
    issue_types = list(item.get("issue_types") or [])
    issues = list(item.get("issues") or [])
    has_leak_msg = any("韓文殘留" in str(msg) for msg in issues)
    has_full_untrans_msg = any("原文未翻譯" in str(msg) for msg in issues)
    if has_leak_msg and not has_full_untrans_msg:
        issue_types = ["hangul_leak" if t == "untranslated" else t for t in issue_types]
        if "hangul_leak" not in issue_types:
            issue_types.append("hangul_leak")
        item["issue_types"] = issue_types


def compute_report_summary_and_chapters(items: List[Dict]) -> Tuple[Dict, List[Dict], List[str]]:
    """Compute summary counts (excluding dismissed and suspected false positives), sorted problem list, and sorted unique chapters."""
    problems: List[Dict] = []
    missed_count = 0
    hangul_leak_count = 0
    anomaly_count = 0
    glossary_count = 0
    glossary_person_count = 0
    suspected_fp_count = 0
    dismissed_count = 0
    chapter_set = set()

    for item in (items or []):
        if not isinstance(item, dict):
            continue
        normalize_hangul_leak_tags(item)
        ch = item.get("chapter_href")
        if ch:
            chapter_set.add(str(ch))

        if item.get("dismissed", False):
            dismissed_count += 1
            continue

        raw_conf = item.get("confidence", 1.0)
        try:
            conf_num = float(raw_conf if raw_conf not in (None, "") else 1.0)
        except (TypeError, ValueError):
            conf_num = 1.0
        conf = round(conf_num / 100.0, 2) if conf_num > 1.0 else conf_num
        issue_types = list(item.get("issue_types") or [])
        issues = list(item.get("issues") or [])
        src_text = item.get("source_text") if item.get("source_text") is not None else item.get("original", "")
        dst_text = item.get("translated_text") if item.get("translated_text") is not None else item.get("text", "")

        only_suspected_fp = (
            "false_positive_suspect" in issue_types
            and all(t == "false_positive_suspect" for t in issue_types)
        )
        if only_suspected_fp:
            suspected_fp_count += 1
            continue

        if issues or conf < 0.80:
            problems.append({
                "index": item.get("index", 0),
                "original": src_text,
                "translation": dst_text,
                "confidence": conf,
                "issue_types": issue_types,
                "issues": issues,
                **({"glossary_person": True} if item.get("glossary_person") else {}),
                **({"chapter_href": ch} if ch is not None else {}),
                **({"node_index": item["node_index"]} if "node_index" in item else {}),
            })
        if any(t in ("untranslated", "hangul_leak", "empty", "truncated") for t in issue_types):
            missed_count += 1
        if "hangul_leak" in issue_types:
            hangul_leak_count += 1
        if any(t in ("anomaly", "placeholder") for t in issue_types):
            anomaly_count += 1
        if "glossary" in issue_types:
            glossary_count += 1
            if item.get("glossary_person"):
                glossary_person_count += 1

    problems.sort(key=lambda x: x["confidence"])
    total = len(items or [])
    problem_count = len(problems)
    summary = {
        "total": total,
        "problem_count": problem_count,
        "missed_count": missed_count,
        "untranslated_count": missed_count,
        "hangul_leak_count": hangul_leak_count,
        "anomaly_count": anomaly_count,
        "glossary_count": glossary_count,
        "glossary_person_count": glossary_person_count,
        "suspected_false_positive_count": suspected_fp_count,
        "dismissed_count": dismissed_count,
        "low_quality_count": problem_count,
        "high_quality_count": total - problem_count,
        "low_quality_percent": round((problem_count / max(total, 1)) * 100, 2),
    }
    return summary, problems, sorted(chapter_set)


def build_quality_report_v2(
    paragraphs: List[Dict],
    file_type: str = "txt",
    output_file: str = "",
    stats: Dict = None,
    glossary=None,
    source_lang: str = "ko",
    target_lang: str = "zh",
    rescore: bool = True,
) -> Dict:
    """Build unified report_version=4 quality report JSON preserving EPUB metadata and dismissed state."""
    normalized_items = []

    for seq_idx, para in enumerate(paragraphs or []):
        if not isinstance(para, dict):
            continue
        idx = para.get("index", seq_idx)
        src_text = para.get("source_text")
        if src_text is None:
            src_text = para.get("original", "")
        dst_text = para.get("translated_text")
        if dst_text is None:
            dst_text = para.get("text", "")

        if rescore:
            ev = evaluate_translation_quality(
                src_text, dst_text, glossary=glossary, source_lang=source_lang, target_lang=target_lang
            )
            confidence = ev["confidence"]
            has_align_fail = "批次對齊失敗" in " ".join(para.get("issues") or [])
            issue_types = list(para.get("issue_types") or []) if has_align_fail else ev["issue_types"]
            issues = list(para.get("issues") or []) if has_align_fail else ev["issues"]
            glossary_person = bool(para.get("glossary_person")) if has_align_fail else bool(ev.get("glossary_person"))
            if "批次對齊失敗" in " ".join(issues):
                confidence = 0.0
        else:
            raw_conf = para.get("confidence", 1.0)
            confidence = round(raw_conf / 100.0, 2) if raw_conf and raw_conf > 1.0 else float(raw_conf if raw_conf is not None else 1.0)
            issue_types = list(para.get("issue_types") or [])
            issues = list(para.get("issues") or [])
            glossary_person = bool(para.get("glossary_person"))

        item = {
            "index": idx,
            "original": src_text,
            "source_text": src_text,
            "text": dst_text,
            "translated_text": dst_text,
            "confidence": confidence,
            "issue_types": issue_types,
            "issues": issues,
            "edited": bool(para.get("edited", False)),
            "dismissed": bool(para.get("dismissed", False)),
        }
        if glossary_person:
            item["glossary_person"] = True
        if para.get("chapter_href") is not None:
            item["chapter_href"] = para["chapter_href"]
        if para.get("node_index") is not None:
            item["node_index"] = para["node_index"]

        normalized_items.append(item)

    # Flag adjacent near-duplicate translations when their source texts clearly differ (context bleed / misalignment)
    if rescore and len(normalized_items) >= 2:
        from difflib import SequenceMatcher as _SeqMatch
        for pos in range(1, len(normalized_items)):
            prev_it = normalized_items[pos - 1]
            cur_it = normalized_items[pos]
            if prev_it.get("chapter_href") != cur_it.get("chapter_href"):
                continue
            p_src = str(prev_it.get("source_text") or "").strip()
            c_src = str(cur_it.get("source_text") or "").strip()
            p_dst = str(prev_it.get("translated_text") or "").strip()
            c_dst = str(cur_it.get("translated_text") or "").strip()
            if len(p_dst) < 12 or len(c_dst) < 12 or len(p_src) < 8 or len(c_src) < 8:
                continue
            if p_src != c_src and _SeqMatch(None, p_dst, c_dst).ratio() >= 0.85 and _SeqMatch(None, p_src, c_src).ratio() < 0.65:
                msg = "譯文與上一段高度相似但原文不同（疑似上下文重複或段落錯位）"
                if "anomaly" not in cur_it["issue_types"]:
                    cur_it["issue_types"].append("anomaly")
                if msg not in cur_it["issues"]:
                    cur_it["issues"].append(msg)
                cur_it["confidence"] = min(float(cur_it.get("confidence", 1.0)), 0.35)

    summary, problems, chapters = compute_report_summary_and_chapters(normalized_items)
    return {
        "report_version": 4,
        "english_leak_checked": True,
        "file_type": file_type,
        "output_file": str(output_file or ""),
        "stats": stats or {},
        "chapters": chapters,
        "summary": summary,
        "low_quality_paragraphs": problems,
        "all_paragraphs": normalized_items,
    }


def apply_unexpected_english_check(items, glossary=None, source_lang: str = "ko", target_lang: str = "zh") -> bool:
    """Backfill unexpected English leakage detection onto existing report items without overwriting edits."""
    changed = False
    for item in items or []:
        if item.get("dismissed") or item.get("edited"):
            continue
        issues = list(item.get("issues") or [])
        if any("未預期英文外洩" in str(iss) for iss in issues):
            continue
        src = item.get("source_text")
        if src is None:
            src = item.get("original", "")
        tgt = item.get("translated_text")
        if tgt is None:
            tgt = item.get("text", "")
        unexpected_en = detect_unexpected_english(
            src, tgt, glossary=glossary, source_lang=source_lang, target_lang=target_lang
        )
        if not unexpected_en:
            continue
        issue_types = list(item.get("issue_types") or [])
        if "anomaly" not in issue_types:
            issue_types.append("anomaly")
        issues.append(f"模型異常（未預期英文外洩：{', '.join(unexpected_en[:4])}）")
        conf = item.get("confidence", 1.0)
        try:
            conf_f = float(conf if conf is not None else 1.0)
        except (TypeError, ValueError):
            conf_f = 1.0
        item["issue_types"] = issue_types
        item["issues"] = issues
        item["confidence"] = max(0.0, round(min(conf_f - 0.4, 0.4), 2))
        changed = True
    return changed


def _collect_xhtml_text_nodes(soup: BeautifulSoup) -> List[NavigableString]:
    """Collect ordered non-whitespace body text nodes (matching EPUB chapter XHTML structure)."""
    root = soup.body or soup
    nodes = []
    for node in root.descendants:
        if not isinstance(node, NavigableString):
            continue
        if isinstance(node, (Comment, Doctype, ProcessingInstruction)):
            continue
        parent = getattr(node, "parent", None)
        if parent and getattr(parent, "name", None) in ("script", "style", "noscript"):
            continue
        if str(node).strip():
            nodes.append(node)
    return nodes


def _iter_epub_chapter_hrefs(zf: zipfile.ZipFile) -> List[str]:
    """Return XHTML/HTML chapter paths inside an EPUB in spine reading order."""
    names = zf.namelist()
    name_set = set(names)
    html_exts = (".xhtml", ".html", ".htm")
    ordered = []

    try:
        if "META-INF/container.xml" in name_set:
            c_root = ET.fromstring(zf.read("META-INF/container.xml"))
            rootfile = c_root.find(".//{*}rootfile")
            opf_path = rootfile.attrib.get("full-path", "") if rootfile is not None else ""
            if opf_path and opf_path in name_set:
                opf_dir = posixpath.dirname(opf_path)
                opf_root = ET.fromstring(zf.read(opf_path))
                manifest = {}
                for item in opf_root.findall(".//{*}manifest/{*}item"):
                    item_id = item.attrib.get("id")
                    href = item.attrib.get("href", "")
                    if item_id and href:
                        full_href = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else href
                        manifest[item_id] = full_href
                for ref in opf_root.findall(".//{*}spine/{*}itemref"):
                    href = manifest.get(ref.attrib.get("idref", ""), "")
                    if href in name_set and href.lower().endswith(html_exts) and href not in ordered:
                        ordered.append(href)
    except Exception:
        pass

    for name in sorted(names):
        if name.lower().endswith(html_exts) and name not in ordered:
            ordered.append(name)
    return ordered


def _extract_epub_nodes(epub_path: str) -> List[Dict]:
    items = []
    with zipfile.ZipFile(epub_path, "r") as zf:
        for href in _iter_epub_chapter_hrefs(zf):
            raw = zf.read(href)
            soup = BeautifulSoup(raw, "html.parser")
            for node_idx, node in enumerate(_collect_xhtml_text_nodes(soup)):
                items.append({
                    "chapter_href": href,
                    "node_index": node_idx,
                    "text": str(node).strip(),
                })
    return items


def generate_epub_quality_report(
    source_epub_path: str,
    output_epub_path: str,
    glossary=None,
    stats: Dict = None,
    report_path: str = None,
    source_lang: str = "ko",
    target_lang: str = "zh",
) -> Dict:
    """Build and write report_version=2 *_quality_report.json comparing source vs translated EPUB nodes."""
    src_nodes = _extract_epub_nodes(source_epub_path) if source_epub_path and os.path.exists(source_epub_path) else []
    dst_nodes = _extract_epub_nodes(output_epub_path) if output_epub_path and os.path.exists(output_epub_path) else []
    dst_by_loc = {(n["chapter_href"], n["node_index"]): n["text"] for n in dst_nodes}

    base_nodes = src_nodes if src_nodes else dst_nodes
    raw_items = []
    for idx, node in enumerate(base_nodes):
        href = node["chapter_href"]
        nidx = node["node_index"]
        src_text = node["text"] if src_nodes else ""
        dst_text = dst_by_loc.get((href, nidx), node["text"] if not src_nodes else "")
        raw_items.append({
            "index": idx,
            "chapter_href": href,
            "node_index": nidx,
            "source_text": src_text,
            "translated_text": dst_text,
        })

    report = build_quality_report_v2(
        raw_items,
        file_type="epub",
        output_file=str(output_epub_path or ""),
        stats=stats,
        glossary=glossary,
        source_lang=source_lang,
        target_lang=target_lang,
        rescore=True,
    )

    if output_epub_path and os.path.exists(output_epub_path):
        try:
            from epub.toc_unifier import audit_epub_toc_file

            toc_audit = audit_epub_toc_file(output_epub_path)
            report["toc_audit"] = toc_audit
            report["summary"]["toc_untranslated_count"] = int(toc_audit.get("untranslated_count") or 0)
            report["summary"]["toc_inconsistent_count"] = int(toc_audit.get("inconsistent_count") or 0)
            report["summary"]["book_title_untranslated"] = bool(toc_audit.get("book_title_untranslated"))
        except Exception:
            pass

    target_report_path = report_path or (
        f"{Path(output_epub_path).with_suffix('')}_quality_report.json" if output_epub_path else ""
    )
    if target_report_path:
        Path(target_report_path).parent.mkdir(parents=True, exist_ok=True)
        with open(target_report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)

    return report


def apply_epub_quality_edits(epub_path: str, items: List[Dict]) -> int:
    """Safely apply edited translations back to exact (chapter_href, node_index) nodes inside an EPUB archive."""
    if not epub_path or not os.path.exists(epub_path):
        raise FileNotFoundError(f"EPUB file not found: {epub_path}")

    edits_by_chapter: Dict[str, Dict[int, str]] = {}
    for item in items or []:
        href = item.get("chapter_href")
        nidx = item.get("node_index")
        new_text = item.get("translated_text")
        if new_text is None:
            new_text = item.get("text")
        if href is None or nidx is None or new_text is None:
            continue
        edits_by_chapter.setdefault(str(href), {})[int(nidx)] = str(new_text)

    if not edits_by_chapter:
        return 0

    updated_count = 0
    parent_dir = str(Path(epub_path).resolve().parent)
    fd, tmp_path = tempfile.mkstemp(suffix=".epub.tmp", dir=parent_dir)
    os.close(fd)

    try:
        with zipfile.ZipFile(epub_path, "r") as zin, zipfile.ZipFile(tmp_path, "w") as zout:
            infos = zin.infolist()
            mimetype_infos = [i for i in infos if i.filename == "mimetype"]
            other_infos = [i for i in infos if i.filename != "mimetype"]

            for info in mimetype_infos:
                zout.writestr("mimetype", zin.read(info.filename), compress_type=zipfile.ZIP_STORED)

            for info in other_infos:
                raw = zin.read(info.filename)
                chapter_edits = edits_by_chapter.get(info.filename)
                if chapter_edits:
                    soup = BeautifulSoup(raw, "html.parser")
                    nodes = _collect_xhtml_text_nodes(soup)
                    for nidx, new_text in chapter_edits.items():
                        if 0 <= nidx < len(nodes):
                            nodes[nidx].replace_with(NavigableString(new_text))
                            updated_count += 1
                    raw = str(soup).encode("utf-8")
                zout.writestr(info.filename, raw, compress_type=zipfile.ZIP_DEFLATED)

        os.replace(tmp_path, epub_path)
        return updated_count
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise
