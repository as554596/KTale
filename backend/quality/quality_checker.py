# -*- coding: utf-8 -*-
"""
Translation quality checker - detects missed translations, mistranslations,
and leftover source-language text.
"""

from collections import Counter
from dataclasses import dataclass
import json
import random
import re
import time
import unicodedata
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

class QualityChecker:
    """Translation quality checker"""

    # English function words (should not appear in Chinese translations)
    ENGLISH_FUNCTION_WORDS = {
        "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
        "have", "has", "had", "do", "does", "did", "will", "would", "should",
        "could", "may", "might", "can", "must", "shall", "of", "in", "on",
        "at", "to", "for", "with", "by", "from", "as", "and", "or", "but",
        "if", "then", "than", "that", "this", "these", "those", "it", "its"
    }

    # AI filler/boilerplate patterns
    AI_NONSENSE_PATTERNS = [
        r"^\s*(?:translation|translated text|target text)\s*[:：]",
        r"^\s*(?:譯文|译文|翻譯結果|翻译结果|翻譯|翻译|目標文本|目标文本)\s*[:：]",
        r"^\s*(?:here is|here's)\b.{0,40}\btranslation\b",
        r"^\s*(?:以下是|下面是).{0,16}(?:譯文|译文|翻譯|翻译)",
        r"^\s*(?:as an ai|i(?:'|’)m sorry|i cannot)",
        r"^\s*(?:作為|作為一個|作為一位)(?:AI|人工智能)",
        r"^\s*(?:對不起|抱歉|很抱歉)",
        r"```",
    ]

    def __init__(self, source_lang="ko", target_lang="zh"):
        self.source_lang = source_lang
        self.target_lang = target_lang

    def check_translation(self, source: str, translation: str) -> Dict:
        """
        Check translation quality

        Returns: {
            "is_valid": bool,
            "confidence": float (0-1),
            "issues": List[str],
            "scores": Dict
        }
        """
        if not source or not translation:
            return {
                "is_valid": False,
                "confidence": 0.0,
                "issues": ["空文本"],
                "scores": {}
            }

        issues = []
        scores = {}

        # 1. Length ratio check
        length_score, length_issue = self._check_length_ratio(source, translation)
        scores["length_ratio"] = length_score
        if length_issue:
            issues.append(length_issue)

        # 2. Punctuation check
        punct_score, punct_issue = self._check_punctuation(source, translation)
        scores["punctuation"] = punct_score
        if punct_issue:
            issues.append(punct_issue)

        # 3. Truncation detection
        truncation_issue = self._check_truncation(source, translation)
        if truncation_issue:
            issues.append(truncation_issue)
            scores["truncation"] = 0.0
        else:
            scores["truncation"] = 1.0

        # 4. Source-language residue detection
        residue_score, residue_issue = self._check_source_residue(source, translation)
        scores["source_residue"] = residue_score
        if residue_issue:
            issues.append(residue_issue)

        # 5. English function word leakage (Chinese target only)
        if self.target_lang == "zh":
            function_score, function_issue = self._check_function_words(translation)
            scores["function_words"] = function_score
            if function_issue:
                issues.append(function_issue)

        # 6. AI filler/boilerplate detection
        nonsense_issue = self._check_ai_nonsense(translation)
        if nonsense_issue:
            issues.append(nonsense_issue)
            scores["nonsense"] = 0.0
        else:
            scores["nonsense"] = 1.0

        # Calculate overall confidence
        confidence = sum(scores.values()) / len(scores)
        is_valid = confidence >= 0.7 and len(issues) == 0

        return {
            "is_valid": is_valid,
            "confidence": confidence,
            "issues": issues,
            "scores": scores
        }

    def _check_length_ratio(self, source: str, translation: str) -> Tuple[float, str]:
        """Check the length ratio"""
        src_len = len(source.strip())
        dst_len = len(translation.strip())

        if src_len == 0:
            return 0.0, "源文本爲空"

        ratio = dst_len / src_len

        # Korean->Chinese: typically 0.5-1.5x
        # Japanese->Chinese: typically 0.6-1.2x
        if ratio < 0.3:
            return 0.0, f"譯文過短 (比率: {ratio:.2f})"
        elif ratio > 2.5:
            return 0.5, f"譯文過長 (比率: {ratio:.2f})"
        elif ratio < 0.4 or ratio > 2.0:
            return 0.7, f"長度可疑 (比率: {ratio:.2f})"
        else:
            return 1.0, None

    def _check_punctuation(self, source: str, translation: str) -> Tuple[float, str]:
        """Check the punctuation count"""
        src_punct = self._count_punctuation(source)
        dst_punct = self._count_punctuation(translation)

        delta = abs(dst_punct - src_punct)

        if delta > 12:
            return 0.3, f"標點差異過大 ({src_punct} -> {dst_punct})"
        elif delta > 8:
            return 0.6, f"標點差異較大 ({src_punct} -> {dst_punct})"
        elif delta > 5:
            return 0.8, None
        else:
            return 1.0, None

    def _count_punctuation(self, text: str) -> int:
        """Count punctuation marks"""
        punct = r'[.!?。！？;；:：,，、]'
        return len(re.findall(punct, text))

    def _check_truncation(self, source: str, translation: str) -> str:
        """Check whether the translation was truncated"""
        src_sentences = re.split(r'[.!?。！？]', source.strip())
        dst_sentences = re.split(r'[.!?。！？]', translation.strip())

        # If the source has multiple sentences but the translation only has one
        if len(src_sentences) > 2 and len(dst_sentences) <= 1:
            return "可能只翻譯了第一句"

        # If the translation ends mid-word/mid-character (no punctuation)
        if source.rstrip()[-1] in '.!?。！？' and translation.rstrip()[-1] not in '.!?。！？':
            if len(translation) < len(source) * 0.6:
                return "譯文可能被截斷"

        return None

    def _check_source_residue(self, source: str, translation: str) -> Tuple[float, str]:
        """Check for leftover source-language text"""
        issues = []
        score = 1.0

        if self.source_lang == "ko":
            # Hangul characters (U+AC00 - U+D7AF)
            hangul_count = len(re.findall(r'[가-힯]', translation))
            if hangul_count > 0:
                issues.append(f"{hangul_count}個韓文字符")
                score = 0.0

        elif self.source_lang == "ja":
            # Japanese kana (U+3040 - U+30FF)
            kana_count = len(re.findall(r'[぀-ヿ]', translation))
            if kana_count > 5:  # a small amount of kana may just be onomatopoeia
                issues.append(f"{kana_count}個日文假名")
                score = 0.2

        # Check for long runs of Latin characters (could be names/places, be cautious)
        latin_words = re.findall(r'\b[a-zA-Z]{4,}\b', translation)
        if len(latin_words) > 10:
            issues.append(f"{len(latin_words)}個英文詞")
            score = min(score, 0.5)

        if issues:
            return score, "源語言殘留: " + ", ".join(issues)
        return 1.0, None

    def _check_function_words(self, translation: str) -> Tuple[float, str]:
        """Check for English function word leakage (a Chinese translation should not contain many English function words)"""
        words = re.findall(r'\b[a-z]+\b', translation.lower())
        if not words:
            return 1.0, None

        function_word_count = sum(1 for w in words if w in self.ENGLISH_FUNCTION_WORDS)
        ratio = function_word_count / len(words)

        if ratio > 0.4:
            return 0.0, f"大量英文功能詞 ({function_word_count}/{len(words)})"
        elif ratio > 0.2:
            return 0.5, f"較多英文功能詞 ({function_word_count}/{len(words)})"
        else:
            return 1.0, None

    def _check_ai_nonsense(self, translation: str) -> str:
        """Check for AI filler/boilerplate text"""
        for pattern in self.AI_NONSENSE_PATTERNS:
            if re.search(pattern, translation, re.IGNORECASE | re.MULTILINE):
                return "包含AI廢話或格式標記"
        return None

    def batch_check(self, pairs: List[Tuple[str, str]]) -> List[Dict]:
        """Batch check"""
        return [self.check_translation(src, dst) for src, dst in pairs]

    def get_failed_indices(self, pairs: List[Tuple[str, str]], confidence_threshold=0.7) -> List[int]:
        """Return the indices of paragraphs that need to be retried"""
        results = self.batch_check(pairs)
        return [
            i for i, result in enumerate(results)
            if not result["is_valid"] or result["confidence"] < confidence_threshold
        ]


# ==================== Failure Classification Taxonomy (from Transoria failureType.ts) ====================

FAILURE_LABELS = {
    "thinkingRequired": "模型強制要求開啟推理模式",
    "thinkingIgnored": "模型未遵守關閉推理設定",
    "outputLimit": "超出模型輸出長度上限 (max_tokens)",
    "contentFilter": "觸發內容審查攔截 (content_filter)",
    "rateLimit": "請求過於頻繁，觸發限流 (429)",
    "timeout": "API 請求逾時 (Timeout)",
    "connection": "網路或伺服器連線異常",
    "lineCount": "譯文換行／段落行數與原文不符",
    "format": "模型回應格式解析失敗 (JSON)",
    "languageMismatch": "偵測語言或目標語言不符",
    "emptyInput": "空白輸入或模型未回傳有效譯文",
    "unknown": "其他翻譯錯誤",
}


def classify_failure_type(code: str, message: str) -> Tuple[str, str]:
    """Classify an API/parsing/validation error into (failure_type, localized_label)."""
    haystack = f"{code or ''} {message or ''}".lower()
    if "thinking_off_unsupported" in haystack:
        kind = "thinkingRequired"
    elif "thinking_off_ignored" in haystack:
        kind = "thinkingIgnored"
    elif (
        "length_truncated" in haystack
        or re.search(r"finish_reason=['\"]?(?:length|max_tokens|model_context_window_exceeded)\b", haystack)
    ):
        kind = "outputLimit"
    elif "content_filter" in haystack:
        kind = "contentFilter"
    elif any(k in haystack for k in ("429", "rate", "限流", "too many requests", "too frequent")):
        kind = "rateLimit"
    elif any(k in haystack for k in ("timeout", "timed out", "逾時")):
        kind = "timeout"
    elif any(k in haystack for k in ("connect", "network", "readerror", "transport", "502", "503", "504")):
        kind = "connection"
    elif any(k in haystack for k in ("line_count", "line count", "行數", "換行")):
        kind = "lineCount"
    elif any(k in haystack for k in ("json", "format", "decode", "格式", "invalid review reply")):
        kind = "format"
    elif any(k in haystack for k in ("source language", "configured source", "源語言", "未檢測到", "目標語言")):
        kind = "languageMismatch"
    elif any(k in haystack for k in ("empty", "no chunks", "no usable", "空", "未回傳有效譯文")):
        kind = "emptyInput"
    else:
        kind = "unknown"
    return kind, FAILURE_LABELS[kind]


# ==================== Post-Translation AI Review & Quality Gate ====================

AI_REVIEW_ISSUE_TYPES: Tuple[str, ...] = (
    "name",
    "gender",
    "pronoun",
    "omission",
    "mistranslation",
    "address",
    "style",
    "residue",
    "other",
)

_PLACEHOLDER_SYMBOL_RE = re.compile(r"[-]|\[\[T\d+\]\]|\{\{[A-Z0-9_]+\}\}|[□■○●◯◇◆△▲☐]{2,}")
_NAME_PAUSE_RE = re.compile(r"[\s…‥·・.,，、\-—~～]+")


@dataclass(frozen=True)
class ReviewItem:
    segment_id: str
    src: str
    dst: str


@dataclass(frozen=True)
class ReviewProposal:
    segment_id: str
    dst: str
    issue: str
    reason: str
    unplaced: str = ""
    term: str = ""
    term_to: str = ""
    quotes: Tuple[str, ...] = ()


def apply_fragment(dst: str, old: str, new: str) -> str:
    """Replace an exact single occurrence of `old` in `dst`; raises ValueError if missing or ambiguous."""
    count = dst.count(old) if old else 0
    if count == 0:
        raise ValueError("fragment_not_found")
    if count > 1:
        raise ValueError("fragment_ambiguous")
    return dst.replace(old, new, 1)


def _target_lang_label(output_language: str) -> str:
    low = (output_language or "zh-TW").lower()
    if "cn" in low or "hans" in low or low == "simplified":
        return "簡體中文"
    if "hk" in low:
        return "繁體中文（香港書面語）"
    return "繁體中文"


def build_review_prompts(
    items: Sequence[ReviewItem],
    *,
    context_items: Sequence[ReviewItem] = (),
    glossary: Sequence[Mapping[str, object]] = (),
    source_lang: str = "ko",
    target_lang: str = "zh-TW",
    custom_brief: str = "",
) -> Tuple[str, str]:
    """Build Transoria-aligned system + user prompts for post-translation AI review."""
    tgt_label = _target_lang_label(target_lang)
    brief_block = f"\nAdditional style/domain rules:\n{custom_brief.strip()}\n" if custom_brief.strip() else ""
    system_prompt = (
        f"You are a senior literary translation proofreader reviewing translated passages ({source_lang} -> {tgt_label}).\n"
        f"{brief_block}\n"
        "Output format (strict JSONL, one JSON object per line):\n"
        '- For each real defect found in [Review], output one JSON object per line:\n'
        '  {"id": "<id>", "old": "<wrong exact substring copied verbatim from dst>", "new": "<correction>", "issue": "<issue>", "reason": "<short reason>"}\n'
        '- <old> MUST occur verbatim and uniquely in that item\'s dst (include a few neighbouring chars if needed).\n'
        '- Before reporting an omission, verify the meaning is not already expressed in the sentence or adjacent context.\n'
        f'- <issue> must be one of: {", ".join(AI_REVIEW_ISSUE_TYPES)}.\n'
        '- Narration POV & pronoun check (issue="pronoun"): In third-person narration (outside dialogue quotes), '
        'check whether Korean reflexives/dropped objects (자신/자기/제/저/본인) referring to the subject were mistranslated as "我/我們" '
        '(e.g., "向我跪下" should be "向他/自己跪下"), or written 3rd-person "당신" as "你" instead of "他自己/自己".\n'
        '- For a name issue, also include "term" (exact name in source) and "term_to" (corrected name).\n'
        '- For identical name fixes across multiple items with the same "old", "new", "term", and "term_to", '
        'you may merge them into one line using "ids": ["0", "2"] instead of "id".\n'
        f'- Write <reason> concisely in {tgt_label}.\n'
        '- Output nothing (or OK) for accurate translations. Do not invent facts or extra sentences.'
    )

    sections: List[str] = []
    if glossary:
        batch_blob = "\n".join(
            f"{it.src}\n{it.dst}" for it in (*items, *context_items)
        )
        gl_lines = []
        for g in glossary:
            s = str(g.get("src") or g.get("source_term") or "").strip()
            d = str(g.get("dst") or g.get("target_term") or "").strip()
            if not (s and d):
                continue
            variants = [v.strip() for v in re.split(r"[|/／]", d) if v.strip()] or [d]
            if s not in batch_blob and not any(v in batch_blob for v in variants):
                continue
            sibling_note = str(g.get("sibling_note") or "").strip()
            if sibling_note:
                gl_lines.append(f"{s}->{d} ({sibling_note})")
            else:
                gl_lines.append(f"{s}->{d}")
        if gl_lines:
            has_slash = any("/" in line or "／" in line for line in gl_lines)
            hdr = (
                "[Glossary] (When options are separated by '/', pick by context)"
                if has_slash
                else "[Glossary]"
            )
            sections.append(hdr + "\n" + "\n".join(gl_lines))

    if context_items:
        ctx_lines = [
            json.dumps({"src": c.src, "dst": c.dst}, ensure_ascii=False, separators=(",", ":"))
            for c in context_items
        ]
        sections.append("[Context] read-only\n" + "\n".join(ctx_lines))

    rev_lines = [
        json.dumps({"id": it.segment_id, "src": it.src, "dst": it.dst}, ensure_ascii=False, separators=(",", ":"))
        for it in items
    ]
    sections.append("[Review]\n" + "\n".join(rev_lines))
    return system_prompt, "\n\n".join(sections)


def _strip_code_fences(raw: str) -> str:
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def parse_review_reply(raw: str, *, items_by_id: Mapping[str, str]) -> List[ReviewProposal]:
    """Parse JSONL/JSON model review reply safely; one malformed line never discards valid proposals."""
    cleaned = _strip_code_fences(raw)
    proposals: Dict[str, ReviewProposal] = {}

    candidate_objects: List[Mapping] = []
    for line in cleaned.splitlines():
        s = line.strip().rstrip(",")
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, Mapping):
                candidate_objects.append(obj)
        except ValueError:
            continue

    if not candidate_objects and cleaned.startswith("["):
        try:
            arr = json.loads(cleaned)
            if isinstance(arr, list):
                candidate_objects = [o for o in arr if isinstance(o, Mapping)]
        except ValueError:
            pass

    for parsed in candidate_objects:
        raw_ids = parsed.get("ids")
        issue = str(parsed.get("issue", "")).strip().lower()
        if isinstance(raw_ids, list) and not str(parsed.get("id", "")).strip():
            if issue != "name":
                continue
            target_ids = list(dict.fromkeys(
                str(x).strip() for x in raw_ids if str(x).strip() in items_by_id
            ))
        else:
            single_id = str(parsed.get("id", "")).strip()
            target_ids = [single_id] if single_id in items_by_id else []
        if not target_ids:
            continue

        reason = str(parsed.get("reason", "")).strip()
        old, new, dst = parsed.get("old"), parsed.get("new"), parsed.get("dst")
        term = str(parsed.get("term") or "").strip()
        term_to = str(parsed.get("term_to") or "").strip()
        if issue == "name" and isinstance(raw_ids, list) and not term_to and isinstance(new, str):
            term_to = new.strip()

        for segment_id in target_ids:
            earlier = proposals.get(segment_id)
            if earlier is not None and earlier.unplaced:
                continue

            quotes = earlier.quotes if earlier is not None else ()
            if isinstance(old, str) and isinstance(new, str):
                base = earlier.dst if earlier is not None else items_by_id[segment_id]
                try:
                    text = apply_fragment(base, old, new)
                    unplaced = ""
                    quotes = (*quotes, old)
                except ValueError:
                    text = base
                    unplaced = old
            elif isinstance(dst, str):
                text = dst
                unplaced = ""
            else:
                continue

            proposals[segment_id] = ReviewProposal(
                segment_id=segment_id,
                dst=text,
                issue=earlier.issue if earlier is not None else (issue if issue in AI_REVIEW_ISSUE_TYPES else "other"),
                reason="；".join(part for part in (earlier.reason if earlier else "", reason) if part),
                unplaced=unplaced,
                term=earlier.term if earlier is not None and earlier.term else term,
                term_to=earlier.term_to if earlier is not None and earlier.term_to else term_to,
                quotes=quotes,
            )
    return list(proposals.values())


def _split_sentences_norm(text: str) -> List[str]:
    parts = re.split(r"[。!?！？…\n]+|(?<!\d)\.|\.(?!\d)", unicodedata.normalize("NFKC", text or ""))
    out = []
    for p in parts:
        c = re.sub(r"""[\s,，、:：;；“”‘’「」『』"']+""", "", p)
        if c:
            out.append(c)
    return out


def _duplicates_translated_sentence(original: str, suggested: str, source: str) -> bool:
    if len(suggested) <= len(original) or not original.strip():
        return False
    before, after = _split_sentences_norm(original), _split_sentences_norm(suggested)
    if len(after) <= len(before):
        return False
    old_c, new_c = Counter(before), Counter(after)
    retained = old_c & new_c
    added = new_c - old_c
    if not any(len(line) >= 10 and line in retained for line in added):
        return False
    src_lines = _split_sentences_norm(source)
    return len(src_lines) < len(after) and len(src_lines) == len(set(src_lines))


def gate_proposal(
    proposal: ReviewProposal,
    item: ReviewItem,
    *,
    glossary: Sequence[Mapping[str, object]] = (),
    source_lang: str = "ko",
    target_lang: str = "zh-TW",
) -> Optional[Dict[str, object]]:
    """Validate an AI review proposal with deterministic safety checks before surfacing to user."""
    from quality.epub_quality_report import evaluate_translation_quality

    suggested = proposal.dst
    base_dict: Dict[str, object] = {
        "segment_id": item.segment_id,
        "original_dst": item.dst,
        "suggested_dst": suggested,
        "issue": proposal.issue,
        "reason": proposal.reason,
    }
    if proposal.term and proposal.term_to:
        base_dict["term"] = proposal.term
        base_dict["term_to"] = proposal.term_to
    if proposal.quotes:
        base_dict["quotes"] = list(proposal.quotes)

    if proposal.unplaced:
        return {**base_dict, "accepted": False, "failed": ["fragment_not_found"]}

    if suggested.strip() == item.dst.strip():
        return None

    reference = item.src or item.dst
    if suggested.count("\n") != reference.count("\n"):
        return {**base_dict, "accepted": False, "failed": ["line_count"]}

    if _duplicates_translated_sentence(item.dst, suggested, item.src):
        return {**base_dict, "accepted": False, "failed": ["duplicate_translation"]}

    ev = evaluate_translation_quality(
        reference,
        suggested,
        glossary=list(glossary) if glossary else None,
        source_lang=source_lang,
        target_lang=target_lang,
    )
    blocking = [
        t for t in (ev.get("issue_types") or [])
        if t in ("untranslated", "empty", "anomaly", "placeholder", "line_break")
    ]
    if blocking:
        return {**base_dict, "accepted": False, "failed": blocking}

    # Ensure existing correctly-applied glossary terms aren't accidentally dropped by AI edit
    for g in glossary or ():
        g_src = str(g.get("src") or g.get("source_term") or "").strip()
        g_dst = str(g.get("dst") or g.get("target_term") or "").strip()
        if not (g_src and g_dst and g_src in item.src):
            continue
        variants = [v.strip() for v in re.split(r"[|/／]", g_dst) if v.strip()] or [g_dst]
        if any(v in item.dst for v in variants) and not any(v in suggested for v in variants):
            return {**base_dict, "accepted": False, "failed": ["glossary_dropped"], "dropped_term": g_dst}

    # Placeholder & invented number guards
    if len(_PLACEHOLDER_SYMBOL_RE.findall(suggested)) < len(_PLACEHOLDER_SYMBOL_RE.findall(item.dst)):
        return {**base_dict, "accepted": False, "failed": ["placeholder_filled"]}

    sugg_nums = Counter(re.findall(r"\d+", unicodedata.normalize("NFKC", suggested)))
    orig_nums = Counter(re.findall(r"\d+", unicodedata.normalize("NFKC", item.dst)))
    src_nums = Counter(re.findall(r"\d+", unicodedata.normalize("NFKC", item.src)))
    if any(sugg_nums[n] > src_nums[n] for n in (sugg_nums - orig_nums)):
        return {**base_dict, "accepted": False, "failed": ["number_unsupported"]}

    # Name fix evidence check
    if proposal.issue == "name" and proposal.term and proposal.term_to:
        bare = lambda t: _NAME_PAUSE_RE.sub("", t or "")
        b_term, b_to = bare(proposal.term), bare(proposal.term_to)
        if not (b_term and b_to):
            return {**base_dict, "accepted": False, "failed": ["name_unsupported"]}
        before = bare(item.dst).count(b_to)
        after = bare(suggested).count(b_to)
        if after <= before:
            return {**base_dict, "accepted": False, "failed": ["name_mismatch"]}
        if item.src and b_term not in bare(item.src):
            return {**base_dict, "accepted": False, "failed": ["name_unsupported"]}
        if before and (not item.src or after > bare(item.src).count(b_term)):
            return {**base_dict, "accepted": False, "failed": ["name_collision"]}

    return {**base_dict, "accepted": True, "status": "pending"}


def run_ai_review_batch(
    client,
    model: str,
    items: Sequence[ReviewItem],
    *,
    context_items: Sequence[ReviewItem] = (),
    glossary: Sequence[Mapping[str, object]] = (),
    source_lang: str = "ko",
    target_lang: str = "zh-TW",
    custom_brief: str = "",
    max_retries: int = 2,
    max_tokens: int = 4096,
) -> Dict[str, object]:
    """Call LLM once (with backoff retries on transient errors) and return gated AI review suggestions."""
    if not items:
        return {"suggestions": [], "rejected": [], "reviewed_ids": [], "usage": {"total_tokens": 0}}

    safe_max_tokens = max(512, min(int(max_tokens or 4096), 32768))
    sys_prompt, user_prompt = build_review_prompts(
        items,
        context_items=context_items,
        glossary=glossary,
        source_lang=source_lang,
        target_lang=target_lang,
        custom_brief=custom_brief,
    )
    items_by_id = {it.segment_id: it.dst for it in items}
    item_lookup = {it.segment_id: it for it in items}

    last_exc = None
    raw_reply = ""
    usage_tokens = 0
    for attempt in range(max_retries + 1):
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.1,
                max_tokens=safe_max_tokens,
            )
            raw_reply = (resp.choices[0].message.content or "").strip()
            usage = getattr(resp, "usage", None)
            usage_tokens = int(getattr(usage, "total_tokens", 0) or 0) if usage else 0
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            ftype, _ = classify_failure_type("", str(exc))
            if attempt < max_retries and ftype in ("rateLimit", "timeout", "connection"):
                time.sleep(min(16.0, 0.6 * (2 ** attempt)) + random.uniform(0.05, 0.35))
                continue
            raise

    if last_exc is not None:
        raise last_exc

    proposals = parse_review_reply(raw_reply, items_by_id=items_by_id)
    suggestions: List[Dict[str, object]] = []
    rejected: List[Dict[str, object]] = []
    for prop in proposals:
        it = item_lookup.get(prop.segment_id)
        if not it:
            continue
        gated = gate_proposal(
            prop,
            it,
            glossary=glossary,
            source_lang=source_lang,
            target_lang=target_lang,
        )
        if gated is None:
            continue
        if gated.get("accepted"):
            suggestions.append(gated)
        else:
            rejected.append(gated)

    return {
        "suggestions": suggestions,
        "rejected": rejected,
        "reviewed_ids": [it.segment_id for it in items],
        "usage": {"total_tokens": usage_tokens},
    }


if __name__ == "__main__":
    # Test
    checker = QualityChecker(source_lang="ko", target_lang="zh")

    # Test cases
    test_cases = [
        ("안녕하세요. 저는 학생입니다.", "你好。我是學生。"),  # normal
        ("안녕하세요. 저는 학생입니다.", "你好"),  # too short
        ("안녕하세요.", "안녕하세요."),  # Korean residue
        ("こんにちは。", "こんにちは。"),  # Japanese residue
        ("Hello, how are you?", "譯文：你好，你好嗎？"),  # AI filler
        ("This is a test.", "This is a test."),  # English function words
    ]

    for src, dst in test_cases:
        result = checker.check_translation(src, dst)
        print(f"\n源文: {src}")
        print(f"譯文: {dst}")
        print(f"有效: {result['is_valid']}, 置信度: {result['confidence']:.2f}")
        if result['issues']:
            print(f"問題: {', '.join(result['issues'])}")
