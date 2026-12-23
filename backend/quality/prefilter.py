# -*- coding: utf-8 -*-
"""Content prefilter for translation and glossary extraction (ported from Transoria)."""

from __future__ import annotations

import re
import unicodedata


_ISBN_PREFIX_RE = re.compile(r"^\s*ISBN(?:-1[03])?\s*(?:[:：|｜]\s*)?", re.IGNORECASE)
_MASKED_KOREAN_PHONE_RE = re.compile(
    r"^(?=[0-9Xx*\s-]*[Xx*])"
    r"(?:01[016789]|02|0[3-6][1-5])[-\s][0-9Xx*]{3,4}[-\s][0-9Xx*]{4}$"
)
_STANDALONE_URL_RE = re.compile(
    r"^(?:https?://|www\.)"
    r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?"
    r"(?::[0-9]{1,5})?(?:[/?#][^\s]*)?$",
    re.IGNORECASE,
)
_STANDALONE_SOCIAL_HANDLE_RE = re.compile(r"^@[A-Za-z0-9_][A-Za-z0-9_.-]*$")


def is_fixed_identifier_line(text: str) -> bool:
    """True for standalone URLs, social handles, masked phone numbers, or ISBN lines."""
    stripped = str(text or "").strip()
    if not stripped:
        return False
    if (
        _MASKED_KOREAN_PHONE_RE.fullmatch(stripped)
        or _STANDALONE_URL_RE.fullmatch(stripped)
        or _STANDALONE_SOCIAL_HANDLE_RE.fullmatch(stripped)
    ):
        return True
    match = _ISBN_PREFIX_RE.match(stripped)
    if match is None:
        return False
    compact = re.sub(r"[-\s]", "", stripped[match.end():])
    return bool(re.fullmatch(r"(?:97[89]\d{10}|\d{9}[\dXx])", compact))


def is_translation_skippable(text: str) -> bool:
    """
    True when text carries no translatable letter content (Unicode category 'L*')
    or is a fixed identifier line (standalone URL, @handle, masked phone, ISBN).

    Skips: empty lines, pure numbers (1234), pure dividers (——— / ---),
    ellipsis (...), pure emoji lines, standalone URLs and @handles.
    """
    stripped = str(text or "").strip()
    if not stripped:
        return True
    if is_fixed_identifier_line(stripped):
        return True
    for ch in stripped:
        if unicodedata.category(ch).startswith("L"):
            return False
    return True
