"""
Test EPUB glossary extraction
Used to diagnose the issue where EPUB extraction returns 0 terms on mobile
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _paths  # noqa: F401 - registers backend subfolders on sys.path

def test_epub_parsing(epub_path):
    """Test EPUB parsing"""
    print("=" * 60)
    print(f"測試 EPUB 文件: {epub_path}")
    print("=" * 60)

    # 1. Check whether the file exists
    assert os.path.exists(epub_path), f"文件不存在: {epub_path}"

    file_size = os.path.getsize(epub_path)
    print(f"✓ 文件大小: {file_size} bytes")

    # 2. Test the EPUB parser
    from enhanced_epub_parser import EnhancedEPUBParser
    print("✓ EnhancedEPUBParser 導入成功")

    parser = EnhancedEPUBParser()
    nodes = parser.extract_text_from_epub(epub_path)

    print(f"✓ 提取到 {len(nodes)} 個節點")
    assert len(nodes) > 0, "沒有提取到任何文本節點"

    total_chars = sum(len(n['text']) for n in nodes)
    print(f"\n總字符數: {total_chars}")
    assert total_chars > 0


def test_glossary_extraction(epub_path, monkeypatch):
    """Test glossary term extraction offline using a mocked OpenAI client."""
    import json
    from types import SimpleNamespace
    import openai
    import glossary_extractor_llm as gel

    fake_payload = json.dumps([
        {"src": "노아 레온하르트", "dst": "諾亞·萊因哈特", "info": "主角"},
        {"src": "에테르 탑", "dst": "乙太之塔", "info": "地名"},
    ], ensure_ascii=False)

    class FakeCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=fake_payload))]
            )

    class FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)

    glossary = gel.extract_glossary_with_llm(
        [epub_path],
        "test-offline-key",
        "https://api.deepseek.com",
        "deepseek-chat",
        callback=None,
    )
    assert isinstance(glossary, list)
    assert len(glossary) >= 1
    assert any(term.get("src") == "노아 레온하르트" for term in glossary)


if __name__ == '__main__':
    # Get it from command-line arguments
    if len(sys.argv) < 2:
        print("用法: python test_epub_extract.py <epub_path> [api_key]")
        sys.exit(1)

    epub_path = sys.argv[1]
    api_key = sys.argv[2] if len(sys.argv) > 2 else None

    # Test EPUB parsing
    if test_epub_parsing(epub_path):
        print("\n✓ EPUB 解析正常")

        # If an API key was provided, test glossary extraction
        if api_key:
            glossary = test_glossary_extraction(epub_path, api_key)
            if glossary:
                print("\n✓ 術語提取正常")
            else:
                print("\n❌ 術語提取異常")
        else:
            print("\n未提供 API Key，跳過術語提取測試")
    else:
        print("\n❌ EPUB 解析異常")
