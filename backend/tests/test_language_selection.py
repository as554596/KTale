# -*- coding: utf-8 -*-
"""
Test Traditional/Simplified Chinese selection
"""
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _paths  # noqa: F401 - registers backend subfolders on sys.path

from traditional_converter import (
    s2t_glossary,
    unified_glossary,
)

TEST_GLOSSARY = [
    {"src": "노아", "dst": "诺亚", "info": "男性人名"},
    {"src": "소피아", "dst": "索菲亞", "info": "女性人名"},
    {"src": "갤러리", "dst": "畫廊", "info": "地名"},
    {"src": "드래곤", "dst": "龍", "info": "專有名詞"},
]


def test_unified_glossary_converts_to_traditional():
    result = unified_glossary(TEST_GLOSSARY)
    assert len(result) == len(TEST_GLOSSARY)
    assert result[0]["dst"] == "諾亞"
    assert result[2]["dst"] == "畫廊"


def test_s2t_glossary_to_simplified():
    result = s2t_glossary(TEST_GLOSSARY, to_simplified=True)
    assert len(result) == len(TEST_GLOSSARY)
    assert result[0]["dst"] == "诺亚"
    assert result[2]["dst"] == "画廊"
    assert result[3]["dst"] == "龙"


def test_s2t_glossary_to_traditional():
    result = s2t_glossary(TEST_GLOSSARY, to_simplified=False)
    assert len(result) == len(TEST_GLOSSARY)
    assert result[0]["dst"] == "諾亞"
    assert result[2]["dst"] == "畫廊"


if __name__ == "__main__":
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
    print("=" * 60)
    print("繁簡體選擇功能測試")
    print("=" * 60)
    print("unified_glossary:", unified_glossary(TEST_GLOSSARY))
    print("s2t_glossary(True):", s2t_glossary(TEST_GLOSSARY, to_simplified=True))
    print("s2t_glossary(False):", s2t_glossary(TEST_GLOSSARY, to_simplified=False))
    print("✅ 測試完成")
