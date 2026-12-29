# -*- coding: utf-8 -*-
"""
Traditional/Simplified Chinese unification tool
Resolves the issue of mixed traditional/simplified characters in AI output
"""

# Common traditional/simplified mix-up mapping table (characters AI often gets wrong)
COMMON_MIXED_CHARS = {
    # Simplified -> Traditional
    '为': '為',
    '么': '麼',
    '们': '們',
    '这': '這',
    '那': '那',
    '说': '說',
    '话': '話',
    '时': '時',
    '间': '間',
    '来': '來',
    '还': '還',
    '过': '過',
    '没': '沒',
    '应': '應',
    '该': '該',
    '会': '會',
    '关': '關',
    '门': '門',
    '头': '頭',
    '发': '發',
    '长': '長',
    '种': '種',
    '样': '樣',
    '经': '經',
    '历': '歷',
    '学': '學',
    '气': '氣',
    '电': '電',
    '台': '臺',
    '国': '國',
    '东': '東',
    '西': '西',
    '南': '南',
    '北': '北',
    '风': '風',
    '觉': '覺',
    '认': '認',
    '记': '記',
    '让': '讓',
    '听': '聽',
    '见': '見',
    '与': '與',
    '给': '給',
    '从': '從',
    '书': '書',
    '开': '開',
    '当': '當',
    '变': '變',
    '业': '業',
    '运': '運',
    '动': '動',
    '声': '聲',
    '备': '備',
    '准': '準',
    '实': '實',
    '虚': '虛',
    '处': '處',
    '节': '節',
    '龙': '龍',
    '凤': '鳳',
    '马': '馬',
    '鸟': '鳥',
    '鱼': '魚',
    '车': '車',
    '张': '張',
    '刘': '劉',
    '陈': '陳',
    '黄': '黃',
    '周': '週',
    '吴': '吳',
    '郑': '鄭',
    '亚': '亞',
    '画': '畫',
    '廊': '廊',
    '诺': '諾',
    '索': '索',
    '菲': '菲',
    '专': '專',
    '词': '詞',
    '术': '術',
    '语': '語',
    '义': '義',
    '名': '名',
    '性': '性',
    '地': '地',
    '有': '有',
    '里': '裡',
    '后': '後',
    '前': '前',
    '面': '面',
    '个': '個',
    '对': '對',
    '于': '於',
    '在': '在',
    '她': '她',
    '他': '他',
    '它': '它',
}


def detect_text_type(text):
    """
    Detect whether the text is predominantly traditional or simplified Chinese

    Args:
        text: input text

    Returns:
        'traditional' or 'simplified'
    """
    if not text:
        return 'traditional'

    traditional_count = 0
    simplified_count = 0

    # Detect characteristic characters
    for char in text:
        if char in COMMON_MIXED_CHARS.values():  # Traditional characteristic
            traditional_count += 1
        elif char in COMMON_MIXED_CHARS.keys():  # Simplified characteristic
            simplified_count += 1

    # Determine the predominant type
    if simplified_count > traditional_count:
        return 'simplified'
    else:
        return 'traditional'


# Regional lexical normalization applied only to clearly unambiguous modern terms
ZH_HK_LEXICON = {
    '軟體': '軟件',
    '網路': '網絡',
    '信息': '資訊',
    '視頻': '影片',
    '打印': '列印',
}

ZH_TW_LEXICON = {
    '軟件': '軟體',
    '網絡': '網路',
    '信息': '資訊',
    '視頻': '影片',
    '打印': '列印',
    '默認': '預設',
}


def normalize_output_language(output_language):
    """Normalize output language identifiers to 'zh-HK', 'zh-TW', or 'simplified'."""
    raw = str(output_language or '').strip().lower().replace('_', '-')
    if raw in ('simplified', 'zh-cn', 'zh-hans', 'sc', 'chs'):
        return 'simplified'
    if raw in ('zh-tw', 'traditional-tw', 'tw', 'hant-tw'):
        return 'zh-TW'
    # 'traditional', 'zh-hk', 'traditional_hk', 'hk', 'zh', '' all default to zh-HK
    return 'zh-HK'


def get_output_language_label(output_language):
    """Return human-readable Traditional/Simplified Chinese label."""
    norm = normalize_output_language(output_language)
    if norm == 'simplified':
        return '簡體中文'
    if norm == 'zh-TW':
        return '繁體中文（台灣）'
    return '繁體中文（香港）'


def get_language_prompt_guidance(output_language, scope='general'):
    """Return region-specific Chinese writing & localization instructions for LLM prompts."""
    norm = normalize_output_language(output_language)
    if norm == 'simplified':
        return (
            "【简体中文规范】\n"
            "- 一律使用自然流畅的现代简体中文书面语，避免生硬直译与繁体字混杂。"
        )
    if norm == 'zh-TW':
        return (
            "【繁體中文（台灣）規範】\n"
            "一律使用自然流暢的台灣繁體書面語（零簡體字；禁用粵語字：佢、係、啲、唔、嘅、喺、咗、咁、冇、乜、嘢、嚟）；"
            "用詞在地化（如網路、軟體、計程車、便當；수능→大學學測／大考；원룸→套房）。"
        )
    return (
        "【繁體中文（香港）規範】\n"
        "一律使用自然流暢的香港繁體書面語（零簡體字；禁用粵語字：佢、係、啲、唔、嘅、喺、咗、咁、冇、乜、嘢、嚟）；"
        "用詞在地化（如軟件、網絡、資訊；수능→公開試／大學入學試；원룸→開放式單位／套房）。"
    )


def unified_to_traditional(text, target_lang='zh-HK'):
    """
    Uniformly convert to traditional Chinese with optional regional lexicon normalization.

    Args:
        text: input text (may be mixed)
        target_lang: 'zh-HK' (default) or 'zh-TW' (also accepts 'traditional')

    Returns:
        unified traditional Chinese text
    """
    if not text:
        return text

    result = text

    # Replace simplified characters with traditional ones one by one
    for simp, trad in COMMON_MIXED_CHARS.items():
        result = result.replace(simp, trad)

    norm = normalize_output_language(target_lang)
    lexicon = ZH_TW_LEXICON if norm == 'zh-TW' else ZH_HK_LEXICON
    for src_term, dst_term in lexicon.items():
        result = result.replace(src_term, dst_term)

    return result


def unified_to_simplified(text):
    """
    Uniformly convert to simplified Chinese

    Args:
        text: input text (may be mixed)

    Returns:
        unified simplified Chinese text
    """
    if not text:
        return text

    result = text

    # Replace traditional characters with simplified ones one by one
    for simp, trad in COMMON_MIXED_CHARS.items():
        result = result.replace(trad, simp)

    return result


def batch_unified_to_traditional(texts, target_lang='zh-HK'):
    """
    Batch convert to traditional Chinese

    Args:
        texts: list of texts
        target_lang: 'zh-HK' or 'zh-TW'

    Returns:
        list of converted texts
    """
    return [unified_to_traditional(text, target_lang=target_lang) for text in texts]


def unified_glossary(glossary, target_lang='zh-HK'):
    """
    Unify the traditional/simplified characters in the glossary

    Args:
        glossary: glossary list [{src, dst, info, ...}, ...]
        target_lang: 'zh-HK' or 'zh-TW'

    Returns:
        the unified glossary
    """
    unified = []

    for term in glossary:
        unified_term = term.copy()

        # Unify the translation
        if 'dst' in unified_term and unified_term['dst']:
            unified_term['dst'] = unified_to_traditional(unified_term['dst'], target_lang=target_lang)

        # Unify the category info
        if 'info' in unified_term and unified_term['info']:
            unified_term['info'] = unified_to_traditional(unified_term['info'], target_lang=target_lang)

        unified.append(unified_term)

    return unified


def s2t_glossary(glossary, to_simplified=False, target_lang='zh-HK'):
    """
    Convert the glossary between traditional and simplified

    Args:
        glossary: glossary list [{src, dst, info, ...}, ...]
        to_simplified: True=convert to simplified, False=convert to traditional
        target_lang: 'zh-HK' or 'zh-TW'

    Returns:
        the converted glossary
    """
    converted = []

    for term in glossary:
        converted_term = term.copy()

        if to_simplified:
            # Convert to simplified
            if 'dst' in converted_term and converted_term['dst']:
                converted_term['dst'] = unified_to_simplified(converted_term['dst'])
            if 'info' in converted_term and converted_term['info']:
                converted_term['info'] = unified_to_simplified(converted_term['info'])
        else:
            # Convert to traditional
            if 'dst' in converted_term and converted_term['dst']:
                converted_term['dst'] = unified_to_traditional(converted_term['dst'], target_lang=target_lang)
            if 'info' in converted_term and converted_term['info']:
                converted_term['info'] = unified_to_traditional(converted_term['info'], target_lang=target_lang)

        converted.append(converted_term)

    return converted


def check_mixed_chars(text):
    """
    Check for mixed traditional/simplified characters in the text

    Args:
        text: input text

    Returns:
        {
            'has_mixed': bool,
            'simplified_chars': List[str],
            'examples': List[dict]
        }
    """
    if not text:
        return {'has_mixed': False, 'simplified_chars': [], 'examples': []}

    simplified_found = []
    examples = []

    for simp, trad in COMMON_MIXED_CHARS.items():
        if simp in text:
            simplified_found.append(simp)
            # Find the surrounding context
            index = text.find(simp)
            start = max(0, index - 10)
            end = min(len(text), index + 11)
            context = text[start:end]
            examples.append({
                'char': simp,
                'should_be': trad,
                'context': context
            })

    return {
        'has_mixed': len(simplified_found) > 0,
        'simplified_chars': simplified_found,
        'examples': examples[:5]  # Only return the first 5 examples
    }


# Use opencc for more precise conversion (optional)
try:
    import opencc
    converter = opencc.OpenCC('s2twp.json')  # Simplified to Traditional (Taiwan)
    try:
        converter_hk = opencc.OpenCC('s2hk.json')  # Simplified to Traditional (Hong Kong)
    except Exception:
        converter_hk = opencc.OpenCC('s2t.json')

    def advanced_to_traditional(text, target_lang='zh-HK'):
        """Advanced conversion using OpenCC with regional variant support."""
        if not text:
            return text
        norm = normalize_output_language(target_lang)
        try:
            conv = converter if norm == 'zh-TW' else converter_hk
            return unified_to_traditional(conv.convert(text), target_lang=norm)
        except Exception:
            # Fall back to basic conversion
            return unified_to_traditional(text, target_lang=norm)

    print("[OK] OpenCC available (advanced conversion)")
    HAS_OPENCC = True

except ImportError:
    print("[WARNING] OpenCC not installed, using basic conversion")
    HAS_OPENCC = False

    def advanced_to_traditional(text, target_lang='zh-HK'):
        """Fallback to basic conversion"""
        return unified_to_traditional(text, target_lang=target_lang)


import re as _re

_DEFAULT_TRAD_PROTECTED_RE = _re.compile(
    r'\[\[/?T\d+\]\]|\{\{[^}\n]+\}\}|https?://[^\s<>"\')」』]+'
)

# Default Traditional Chinese post-translation cleanup rules:
# - Derived from 替換規則_8845.red (quote/symbol fixes, Kangxi/variant fixes, parentheses cleanup)
# - Augmented with common AI Simplified/Traditional mixed symbol & punctuation fixes
_DEFAULT_TRAD_LITERAL_REPLACEMENTS = (
    # Mixed quote + variation selectors (from 替換規則_8845.red & AI glitches)
    ('」”\ufe01', '」'),
    ('「“\ufe01', '「'),
    ('」”', '」'),
    ('”」', '」'),
    ('」"', '」'),
    ('"」', '」'),
    ('「“', '「'),
    ('“「', '「'),
    ('「"', '「'),
    ('"「', '「'),
    ('』’\ufe01', '』'),
    ('『‘\ufe01', '『'),
    ('』’', '』'),
    ('’』', '』'),
    ('『‘', '『'),
    ('‘『', '『'),
    ('﹁', '「'),
    ('﹂', '」'),
    ('﹃', '『'),
    ('﹄', '』'),
    ('〝', '「'),
    ('〞', '」'),
    ('<《', '《'),
    ('《<', '《'),
    ('>》', '》'),
    ('》>', '》'),
    ('〈〈', '《'),
    ('〉〉', '》'),
    ('【【', '【'),
    ('】】', '】'),
    # Variant & phrase normalizations (from 替換規則_8845.red + Kangxi/AI mix-ups)
    ('羣聊', '群聊'),
    ('讚助人', '贊助人'),
    ('讚助', '贊助'),
    ('髮來', '發來'),
    ('操乾', '操幹'),
    ('幹嘔', '乾嘔'),
    ('乾什麼', '幹什麼'),
    ('籤合同', '簽合同'),
    ('麵皮', '臉皮'),
    ('喫', '吃'),
    ('纔', '才'),
    ('揹', '背'),
    ('黴', '霉'),
    ('脣', '唇'),
    ('衆', '眾'),
    ('羣', '群'),
    ('爲', '為'),
    ('説', '說'),
    ('閲', '閱'),
    ('麪', '麵'),
    ('（', ''),
    ('）', ''),
)

_DEFAULT_TRAD_REGEX_REPLACEMENTS = (
    # Stray variation selectors / zero-width space attached to CJK quotes
    (_re.compile(r'([「」『』“”‘’])[\ufe00-\ufe0f\u200b]+'), r'\1'),
    # Paired Simplified / ASCII quotes -> Traditional corner quotes (run BEFORE mixed-pair fallback, never crossing existing CJK brackets)
    (_re.compile(r'“([^“”「」\n]*?)”'), r'「\1」'),
    (_re.compile(r'‘([^‘’「」『』“”"\n]*?)’'), r'『\1』'),
    (_re.compile(r'(?<![A-Za-z0-9=])"([^"「」“”\n]*?)"(?![A-Za-z0-9>])'), r'「\1」'),
    (_re.compile(r"(?<![A-Za-z0-9])'([^'「」『』“”\n]*?)'(?![A-Za-z0-9])"), r'『\1』'),
    # Mismatched open/close quote pairs (allow balanced inner 『...』 inside outer quotes, never cross unclosed/other quotes)
    (_re.compile(r'「((?:[^「」『』“”‘’"\n]|『[^『』\n]*』)*?)”'), r'「\1」'),
    (_re.compile(r'“((?:[^「」『』“”‘’"\n]|『[^『』\n]*』)*?)」'), r'「\1」'),
    (_re.compile(r'「((?:[^「」『』“”‘’"\n]|『[^『』\n]*』)*?)"'), r'「\1」'),
    (_re.compile(r'(?<![A-Za-z0-9=])"((?:[^「」『』“”‘’"\n]|『[^『』\n]*』)*?)」'), r'「\1」'),
    (_re.compile(r'‘((?:[^「」『』“”‘’"\n]|『[^『』\n]*』)*?)」'), r'「\1」'),
    (_re.compile(r'「((?:[^「」『』“”‘’"\n]|『[^『』\n]*』)*?)’'), r'「\1」'),
    (_re.compile(r'“([^「」『』“”‘’"\n]*?)』'), r'『\1』'),
    (_re.compile(r'『([^「」『』“”‘’"\n]*?)”'), r'『\1』'),
    (_re.compile(r'『([^「」『』“”‘’"\n]*?)"'), r'『\1』'),
    (_re.compile(r'(?<![A-Za-z0-9=])"([^「」『』“”‘’"\n]*?)』'), r'『\1』'),
    (_re.compile(r'『([^『』‘’\'\n]*?)’'), r'『\1』'),
    (_re.compile(r'‘([^『』‘’\'\n]*?)』'), r'『\1』'),
    (_re.compile(r"(?<![A-Za-z0-9])'([^「」『』“”‘’'\n]*?)」"), r'「\1」'),
    (_re.compile(r"(?<![A-Za-z0-9])'([^「」『』“”‘’'\n]*?)』"), r'『\1』'),
    (_re.compile(r"「([^「」『』“”‘’'\n]*?)'(?![A-Za-z0-9])"), r'「\1」'),
    (_re.compile(r"『([^「」『』“”‘’'\n]*?)'(?![A-Za-z0-9])"), r'『\1』'),
    # Ellipsis & dash errors
    (_re.compile(r'\.{3,}'), '……'),
    (_re.compile(r'。{3,}'), '……'),
    (_re.compile(r'(?<!…)…(?!…)'), '……'),
    (_re.compile(r'(?<![A-Za-z0-9-])-{2,}(?![A-Za-z0-9-])'), '——'),
    (_re.compile(r'──+'), '——'),
    # Half-width ASCII punctuation immediately after CJK characters / CJK punctuation
    (_re.compile(r'([\u4e00-\u9fff」』》〉）】？！。，、；：]),'), r'\1，'),
    (_re.compile(r'([\u4e00-\u9fff」』》〉）】？！。，、；：])\?(?![A-Za-z0-9=])'), r'\1？'),
    (_re.compile(r'([\u4e00-\u9fff」』》〉）】？！。，、；：])!(?!=)'), r'\1！'),
    (_re.compile(r'([\u4e00-\u9fff」』》〉）】？！。，、；：]);'), r'\1；'),
    (_re.compile(r'([\u4e00-\u9fff」』》〉）】？！。，、；：]):(?![/\\0-9])'), r'\1：'),
    (_re.compile(r'([\u4e00-\u9fff」』》〉）】？！。，、；：])\.(?!\.|[ \t]*\d)(?![A-Za-z0-9])'), r'\1。'),
    # Duplicate / colliding punctuation glitches
    (_re.compile(r'，。|。，'), '。'),
    (_re.compile(r'。。+'), '。'),
    (_re.compile(r'，，+'), '，'),
    (_re.compile(r'、。'), '。'),
    (_re.compile(r'：。'), '：'),
    # Final fallback for any remaining curly double quotes (e.g. nested inside 「...」 or split across inline EPUB tags)
    (_re.compile(r'“'), '「'),
    (_re.compile(r'”'), '」'),
)


def _describe_trad_rule(src: str, dst: str, is_regex: bool) -> tuple[str, str]:
    """Return (group_label, concise_description) for a built-in Traditional rule."""
    if not is_regex:
        if any(q in src for q in ('「', '」', '『', '』', '“', '”', '‘', '’', '﹁', '﹂', '﹃', '﹄', '〝', '〞')):
            return ('繁體引號', f'修正混雜引號「{src}」→「{dst}」')
        if any(b in src for b in ('《', '》', '〈', '〉', '【', '】', '（', '）')):
            return ('括號書名號', f'清除或正規化符號「{src}」→「{dst or "刪除"}」')
        return ('異體字與用詞', f'修正錯混或康熙異體字「{src}」→「{dst}」')
    if '「' in dst or '『' in dst or '“' in src or '”' in src or '‘' in src or '’' in src or '「' in src or '『' in src:
        return ('繁體引號', f'引號正規化：{src} → {dst}')
    if '…' in dst or '—' in dst:
        return ('省略與破折號', f'省略號／破折號正規化 → {dst}')
    if '\\1' in dst and len(dst) <= 4:
        return ('半形標點修正', f'中文字後誤用半形標點 → {dst[-1]}')
    return ('重複標點清理', f'清理重複標點 → {dst}')


def get_default_traditional_rule_specs():
    """Return editable list of built-in Traditional Chinese post-translation replacement rules."""
    specs = [
        {
            'id': 'builtin_nested_curly',
            'src': r'“((?:[^“”「」\n]|「[^「」\n]*」)+)”',
            'dst': r'「\1」',
            'regex': True,
            'case_sensitive': True,
            'enabled': True,
            'builtin': True,
            'group': '繁體引號',
            'description': '保留外層雙引號包裹既有「…」之巢狀對話引號',
        }
    ]
    for idx, (src, dst) in enumerate(_DEFAULT_TRAD_LITERAL_REPLACEMENTS):
        grp, desc = _describe_trad_rule(src, dst, False)
        specs.append({
            'id': f'builtin_lit_{idx}',
            'src': src,
            'dst': dst,
            'regex': False,
            'case_sensitive': True,
            'enabled': True,
            'builtin': True,
            'group': grp,
            'description': desc,
        })
    for idx, (pat, repl) in enumerate(_DEFAULT_TRAD_REGEX_REPLACEMENTS):
        src_pat = pat.pattern
        grp, desc = _describe_trad_rule(src_pat, repl, True)
        specs.append({
            'id': f'builtin_re_{idx}',
            'src': src_pat,
            'dst': repl,
            'regex': True,
            'case_sensitive': True,
            'enabled': True,
            'builtin': True,
            'group': grp,
            'description': desc,
        })
    return specs


def get_default_simplified_rule_specs():
    """Return editable list of built-in Simplified Chinese post-translation cleanup rules."""
    literals = (
        ('「', '“', '簡體引號', '將混入簡體譯文的繁體左引號「轉為“'),
        ('」', '”', '簡體引號', '將混入簡體譯文的繁體右引號」轉為”'),
        ('『', '‘', '簡體引號', '將混入簡體譯文的繁體左單引號『轉為‘'),
        ('』', '’', '簡體引號', '將混入簡體譯文的繁體右單引號』轉為’'),
        ('”」', '”', '簡體引號', '清理混雜引號 ”」'),
        ('「“', '“', '簡體引號', '清理混雜引號 「“'),
        ('贊助', '赞助', '簡體符號與用詞', '修正 AI 混入的繁體詞「贊助」→「赞助」'),
        ('讚助', '赞助', '簡體符號與用詞', '修正 AI 混入的繁體詞「讚助」→「赞助」'),
        ('爲', '为', '簡體符號與用詞', '修正康熙／繁體字「爲」→「为」'),
        ('説', '说', '簡體符號與用詞', '修正康熙／繁體字「説」→「说」'),
        ('閲', '阅', '簡體符號與用詞', '修正繁體字「閲」→「阅」'),
        ('衆', '众', '簡體符號與用詞', '修正繁體字「衆」→「众」'),
        ('羣', '群', '簡體符號與用詞', '修正異體字「羣」→「群」'),
        ('喫', '吃', '簡體符號與用詞', '修正異體字「喫」→「吃」'),
        ('纔', '才', '簡體符號與用詞', '修正異體字「纔」→「才」'),
    )
    regexes = (
        (r'([“”‘’])[\ufe00-\ufe0f\u200b]+', r'\1', '簡體引號', '清除引號附帶的隱藏變體選擇符'),
        (r'(?<![A-Za-z0-9=])"([^"“”\n]*?)"(?![A-Za-z0-9>])', r'“\1”', '簡體引號', '成對 ASCII 雙引號轉簡體彎引號 “...”'),
        (r"(?<![A-Za-z0-9])'([^'‘’“”\n]*?)'(?![A-Za-z0-9])", r'‘\1’', '簡體引號', "成對 ASCII 單引號轉簡體單引號 ‘...’"),
        (r'\.{3,}', '……', '簡體符號與用詞', '連續半形句點正規化為中文省略號 ……'),
        (r'。{3,}', '……', '簡體符號與用詞', '連續全形句號正規化為中文省略號 ……'),
        (r'([\u4e00-\u9fff])[ ]*,', r'\1，', '簡體符號與用詞', '中文後誤用半形逗號轉全形 ，'),
        (r'([\u4e00-\u9fff])[ ]*!', r'\1！', '簡體符號與用詞', '中文後誤用半形驚嘆號轉全形 ！'),
        (r'([\u4e00-\u9fff])[ ]*\?', r'\1？', '簡體符號與用詞', '中文後誤用半形問號轉全形 ？'),
    )
    specs = []
    for idx, (src, dst, grp, desc) in enumerate(literals):
        specs.append({
            'id': f'simp_lit_{idx}',
            'src': src,
            'dst': dst,
            'regex': False,
            'case_sensitive': True,
            'enabled': True,
            'builtin': True,
            'group': grp,
            'description': desc,
        })
    for idx, (src_pat, repl, grp, desc) in enumerate(regexes):
        specs.append({
            'id': f'simp_re_{idx}',
            'src': src_pat,
            'dst': repl,
            'regex': True,
            'case_sensitive': True,
            'enabled': True,
            'builtin': True,
            'group': grp,
            'description': desc,
        })
    return specs


def is_rule_active_for_target_lang(rule, target_lang='zh-HK'):
    """Return True if a replacement rule dict applies to `target_lang` (Traditional vs Simplified)."""
    if not isinstance(rule, dict):
        return False
    if not rule.get('builtin'):
        return True
    is_simplified = normalize_output_language(target_lang) == 'simplified'
    is_simp_builtin = str(rule.get('id') or '').startswith('simp_') or '簡體' in str(rule.get('group') or '')
    return is_simp_builtin if is_simplified else (not is_simp_builtin)


def sanitize_post_replace_config(raw):
    """Validate and normalize user-editable post-translation replacement configuration."""
    if not isinstance(raw, dict):
        return {
            'auto_apply_on_translate': True,
            'auto_punctuation_fix': False,
            'auto_restore_quotes': True,
            'punctuation_rule_ids': None,
            'rules': None,
        }

    auto_apply = bool(raw.get('auto_apply_on_translate', True))
    auto_punc = bool(raw.get('auto_punctuation_fix', False))
    auto_restore_quotes = bool(raw.get('auto_restore_quotes', True))

    punc_ids = raw.get('punctuation_rule_ids')
    clean_punc_ids = None
    if isinstance(punc_ids, list):
        clean_punc_ids = [str(x).strip() for x in punc_ids if str(x or '').strip()]

    raw_rules = raw.get('rules')
    clean_rules = None
    if isinstance(raw_rules, list):
        clean_rules = []
        for idx, item in enumerate(raw_rules):
            if not isinstance(item, dict):
                continue
            src = str(item.get('src') or '')
            if not src:
                continue
            dst = str(item.get('dst') or '')
            clean_rules.append({
                'id': str(item.get('id') or f'rule_{idx}'),
                'src': src,
                'dst': dst,
                'regex': bool(item.get('regex', False)),
                'case_sensitive': bool(item.get('case_sensitive', True)),
                'enabled': bool(item.get('enabled', True)),
                'builtin': bool(item.get('builtin', False)),
                'group': str(item.get('group') or ('預設繁體符號' if item.get('builtin') else '自訂規則')),
                'description': str(item.get('description') or ''),
            })

    return {
        'auto_apply_on_translate': auto_apply,
        'auto_punctuation_fix': auto_punc,
        'auto_restore_quotes': auto_restore_quotes,
        'punctuation_rule_ids': clean_punc_ids,
        'rules': clean_rules,
    }


def resolve_post_replace_config(user_uid=None, override=None):
    """Resolve effective post-replace configuration from explicit override or user DB settings."""
    if isinstance(override, dict):
        return sanitize_post_replace_config(override)
    if user_uid:
        try:
            import db
            settings = db.get_all_settings(user_uid) or {}
            saved = settings.get('post_replace_config')
            if isinstance(saved, dict):
                return sanitize_post_replace_config(saved)
        except Exception:
            pass
    return sanitize_post_replace_config(None)


_RESTORE_PAIR_FN = None
_QUOTE_PREFIX_CHARS = frozenset('"\'“‘「『')


def _get_restore_pair_fn():
    global _RESTORE_PAIR_FN
    if _RESTORE_PAIR_FN is None:
        from quality.quote_restorer import restore_pair_dialogue_quote
        _RESTORE_PAIR_FN = restore_pair_dialogue_quote
    return _RESTORE_PAIR_FN


def _has_opening_dialogue_quote(source_text: str) -> bool:
    s = str(source_text or '').lstrip()
    return bool(s) and s[0] in _QUOTE_PREFIX_CHARS


def apply_default_traditional_rules(text, target_lang='zh-HK', post_replace_config=None, source_text=None):
    """Apply default (or user-customized) Traditional Chinese symbol, quote-restore & post-replace rules."""
    if not text or not isinstance(text, str):
        return text

    is_simplified = normalize_output_language(target_lang) == 'simplified'
    quote_style = 'simplified' if is_simplified else 'traditional'
    if post_replace_config is None:
        out = text
        if not is_simplified:
            protected = []

            def _mask(match):
                token = f'\ue000{len(protected)}\ue001'
                protected.append(match.group(0))
                return token

            out = _DEFAULT_TRAD_PROTECTED_RE.sub(_mask, out)
            # Resolve outer curly quotes wrapping existing 「...」 before literal 」” cleanup runs
            out = _re.sub(r'“((?:[^“”「」\n]|「[^「」\n]*」)+)”', r'「\1」', out)
            for src, dst in _DEFAULT_TRAD_LITERAL_REPLACEMENTS:
                if src in out:
                    out = out.replace(src, dst)
            for pat, repl in _DEFAULT_TRAD_REGEX_REPLACEMENTS:
                out = pat.sub(repl, out)
            if protected:
                for idx, orig in enumerate(protected):
                    out = out.replace(f'\ue000{idx}\ue001', orig)
        if source_text and _has_opening_dialogue_quote(source_text):
            try:
                out, _ = _get_restore_pair_fn()(source_text, out, quote_style=quote_style)
            except Exception:
                pass
        return out

    cfg = sanitize_post_replace_config(post_replace_config)
    auto_apply = cfg.get('auto_apply_on_translate', True)
    auto_punc = cfg.get('auto_punctuation_fix', False)
    auto_restore_quotes = cfg.get('auto_restore_quotes', True)
    custom_rules = cfg.get('rules')

    out = text
    if auto_apply:
        if custom_rules is None:
            if not is_simplified:
                out = apply_default_traditional_rules(out, target_lang=target_lang, post_replace_config=None)
        else:
            active = [
                r for r in custom_rules
                if r.get('enabled', True) and r.get('src') and is_rule_active_for_target_lang(r, target_lang=target_lang)
            ]
            if active:
                from quality.batch_replacement import apply_rules, coerce_rules

                protected = []

                def _mask_custom(match):
                    token = f'\ue000{len(protected)}\ue001'
                    protected.append(match.group(0))
                    return token

                masked = _DEFAULT_TRAD_PROTECTED_RE.sub(_mask_custom, out)
                res = apply_rules(masked, coerce_rules(active), capture_occurrences=False)
                out = res.text
                if protected:
                    for idx, orig in enumerate(protected):
                        out = out.replace(f'\ue000{idx}\ue001', orig)

    if auto_restore_quotes and source_text and _has_opening_dialogue_quote(source_text):
        try:
            out, _ = _get_restore_pair_fn()(source_text, out, quote_style=quote_style)
        except Exception:
            pass

    if auto_punc:
        try:
            from quality.punctuation_fixer import fix_chinese_spacing_and_punctuation

            out, _ = fix_chinese_spacing_and_punctuation(
                out, enabled_rule_ids=cfg.get('punctuation_rule_ids')
            )
        except Exception:
            pass

    return out


if __name__ == "__main__":
    # Test
    print("=" * 60)
    print("繁簡體統一轉換測試")
    print("=" * 60)

    test_cases = [
        "这是一个测试。",  # pure simplified
        "這是一個測試。",  # pure traditional
        "这是一个测试，包含繁体：測試",  # mixed
        "爲什麼會這樣？應該怎麼辦？",  # mixed
        "他說話的時候很認真。",  # mixed
    ]

    for i, text in enumerate(test_cases, 1):
        print(f"\n測試 {i}: {text}")

        # Detect the type
        text_type = detect_text_type(text)
        print(f"  檢測類型: {text_type}")

        # Check for mixing
        mixed_info = check_mixed_chars(text)
        if mixed_info['has_mixed']:
            print(f"  ⚠️ 發現簡體字符: {', '.join(mixed_info['simplified_chars'])}")
            for ex in mixed_info['examples']:
                print(f"     '{ex['char']}' 應爲 '{ex['should_be']}' (上下文: {ex['context']})")

        # Unify conversion
        unified = unified_to_traditional(text)
        print(f"  統一後: {unified}")

        # Advanced conversion (if available)
        if HAS_OPENCC:
            advanced = advanced_to_traditional(text)
            print(f"  高級轉換: {advanced}")

    print("\n" + "=" * 60)
    print("測試術語表統一")
    print("=" * 60)

    test_glossary = [
        {"src": "노아", "dst": "諾亞", "info": "男性人名"},
        {"src": "소피아", "dst": "索菲亚", "info": "女性人名"},  # simplified "亞"
        {"src": "갤러리", "dst": "画廊", "info": "地名"},  # simplified "畫"
        {"src": "드래곤", "dst": "龍", "info": "專有名詞"},  # traditional
    ]

    print("\n原始術語表:")
    for term in test_glossary:
        print(f"  {term['src']} -> {term['dst']} ({term['info']})")

    unified = unified_glossary(test_glossary)

    print("\n統一後:")
    for term in unified:
        print(f"  {term['src']} -> {term['dst']} ({term['info']})")

    print("\n✅ 測試完成")
