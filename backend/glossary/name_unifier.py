# -*- coding: utf-8 -*-
"""
Standalone related-name clustering + one-shot AI name unification.
Kept completely separate from glossary_review_engine.py.
Never deletes, drops, or merges away any Korean source entry.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import re
import threading
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

try:
    from traditional_converter import (
        advanced_to_traditional,
        normalize_output_language,
    )
except ImportError:
    from language.traditional_converter import (
        advanced_to_traditional,
        normalize_output_language,
    )


_KOREAN_TITLES = tuple(sorted([
    '선생님', '과장님', '팀장님', '실장님', '부장님', '차장님', '대리님', '이사님',
    '본부장님', '사장님', '회장님', '대표님', '원장님', '교수님', '박사님', '단장님',
    '선배님', '상무님', '전무님',
    '본부장', '선생', '과장', '팀장', '실장', '부장', '차장', '대리', '이사',
    '상무', '전무', '사장', '회장', '대표', '원장', '교수', '박사', '단장', '선배',
    '공작', '백작', '후작', '남작', '자작', '황제', '왕자', '공주', '신관', '기사',
    '님', '씨', '군', '양',
], key=len, reverse=True))

_SUBSTANTIVE_TITLES = {
    '선생', '과장', '팀장', '실장', '부장', '차장', '대리', '이사',
    '본부장', '상무', '전무', '사장', '회장', '대표', '원장', '교수', '박사', '단장', '선배',
    '공작', '백작', '후작', '남작', '자작', '황제', '왕자', '공주', '신관', '기사',
}

_WORKPLACE_ROLE_TITLES = {
    '과장', '대리', '이사', '팀장', '부장', '사장', '대표',
    '회장', '실장', '원장', '선배', '교수', '박사',
}

_ORG_SUFFIXES = (
    '주식회사', '고등학교', '대학교', '홈쇼핑', '백화점', '리조트', '아파트', '계열사',
    '중학교', '빌딩', '타워', '맨션', '하우스', '센터', '마켓', '카페',
    '그룹', '기업', '회사', '물류', '건설', '전자', '제약', '은행', '증권',
    '호텔', '병원', '의원', '학원', '학교', '대학', '고교', '재단', '협회',
    '연맹', '길드', '클랜', '본부', '본사', '본점', '지점', '지부', '부서',
    '팀', '실', '과', '부', '당', '관', '원',
)

_MODERN_PLACE_SUFFIXES = (
    '특별시', '광역시', '자치시', '공항', '공원', '대교',
    '시', '구', '군', '동', '로', '길', '역', '산', '강', '도',
)

_FANTASY_PLACE_SUFFIXES = (
    '공작가', '후작가', '백작가', '자작가', '남작가',
    '제국', '왕국', '공국', '황국', '영지', '대륙', '산맥', '던전', '구역', '가문',
    '성', '궁', '전', '탑', '숲',
)

_ALL_COMPOUND_SUFFIXES = tuple(sorted(
    set(_ORG_SUFFIXES) | set(_MODERN_PLACE_SUFFIXES) | set(_FANTASY_PLACE_SUFFIXES),
    key=len,
    reverse=True,
))

_SINGLE_CHAR_SUFFIXES = {
    s for s in _ALL_COMPOUND_SUFFIXES if len(s) == 1
}

GENERIC_BRIDGE_STOPWORDS = {
    '세가', '가문', '가네', '문파', '객관', '상단', '지파',
    '그룹', '엔터테인먼트', '엔터', '컴파운드',
}

_GENERIC_TERM_SET = set(_ALL_COMPOUND_SUFFIXES) | set(_KOREAN_TITLES) | GENERIC_BRIDGE_STOPWORDS

_TIER_PREFIXES = tuple(sorted([
    '최상급', '최고급', 'sss급', 'ss급', 'ex급',
    's급', 'a급', 'b급', 'c급', 'd급', 'e급', 'f급',
    '상급', '중급', '하급', '초급', '고급',
], key=len, reverse=True))

_CORE_STOPWORDS = {
    '작은', '큰', '새로운', '오래된', '붉은', '검은', '하얀', '푸른', '황금',
    '비밀', '특별', '마지막', '모든', '대한민국', '한국', '서울', '세계',
    '인간', '소녀', '소년', '남자', '여자', '이벤트', '페스티벌',
    '프로젝트', '시스템', '스킬', '아이템', '어워즈',
}

_KO_PARTICLES = tuple(sorted([
    '에서', '으로', '의', '은', '는', '이', '가', '을', '를', '에', '로',
], key=len, reverse=True))

_PERSON_CAT_RE = re.compile(r'人名|男性|女性|性別|角色|人物|主角|配角|反派|인물|사람')
_NON_PERSON_CAT_RE = re.compile(r'組織|團體|機構|公司|品牌|場所|地名|地點|地區|物品|技能|道具|事件|稱號|職稱|職業|조직|장소|지명')


def _is_hangul(text: str) -> bool:
    return bool(text) and all('\uAC00' <= ch <= '\uD7A3' for ch in text)


def _hangul_choseong(ch: str) -> Optional[int]:
    """Return the leading-consonant (choseong) index 0-18 of a Hangul syllable, or None."""
    if not ch:
        return None
    code = ord(ch[0])
    if 0xAC00 <= code <= 0xD7A3:
        return (code - 0xAC00) // 588
    return None


def _same_surname_initial(name_a: str, name_b: str) -> bool:
    """True if the leading Hangul chars of two names share the same initial consonant (e.g. 건/권 -> ㄱ)."""
    if not name_a or not name_b:
        return False
    ca = _hangul_choseong(name_a[0])
    cb = _hangul_choseong(name_b[0])
    return ca is not None and ca == cb


def _cn_stem(text: str) -> str:
    """Drop leading surname CJK char so '權亨采' and '建亨采' both reduce to '亨采'."""
    cjk = re.sub(r'[^\u4e00-\u9fff]', '', (text or '').strip())
    return cjk[1:] if len(cjk) >= 2 else cjk


def _is_single_nickname_of(base: str, candidate: str) -> bool:
    """True if candidate is the '-이'/'-아' nickname form of a single-syllable Hangul name (e.g. 청 -> 청이/청아)."""
    b = re.sub(r'\s+', '', base or '')
    c = re.sub(r'\s+', '', candidate or '')
    if len(b) != 1 or _hangul_choseong(b) is None:
        return False
    return c == b + '이' or c == b + '아'


def _compact(text: str) -> str:
    return re.sub(r'\s+', '', text).lower()


def _base_title(title_tok: str) -> str:
    tok = title_tok.strip()
    if tok.endswith('님') and len(tok) > 2 and tok[:-1] in _SUBSTANTIVE_TITLES:
        return tok[:-1]
    return tok


def _is_person_category(cat: str) -> bool:
    return bool(cat and _PERSON_CAT_RE.search(cat) and not _NON_PERSON_CAT_RE.search(cat))


def _is_non_person_category(cat: str) -> bool:
    return bool(cat and _NON_PERSON_CAT_RE.search(cat))


def _normalize_entry(t: Dict[str, Any]) -> Dict[str, Any]:
    src = str(t.get('src') or t.get('source') or t.get('source_term') or '').strip()
    dst = str(t.get('dst') or t.get('translation') or t.get('target_term') or '').strip()
    cat = str(t.get('category') or t.get('info') or '').strip()
    try:
        freq = max(0, int(t.get('frequency') if t.get('frequency') is not None else 1))
    except (ValueError, TypeError):
        freq = 1
    raw_ctx = t.get('contexts') or []
    contexts = [str(c).strip() for c in raw_ctx[:5] if str(c).strip()] if isinstance(raw_ctx, list) else []
    return {
        'src': src,
        'dst': dst,
        'category': cat,
        'frequency': freq,
        'contexts': contexts,
        'locked': bool(t.get('approved')) and not bool(t.get('is_new')),
    }


def _extract_title_info(src: str) -> Optional[Dict[str, str]]:
    """
    Parse name/surname + title/honorific combinations, or standalone title+님.
    Returns dict with keys: kind ('surname_title' | 'name_title' | 'standalone_title'), prefix, title.
    """
    tokens = re.findall(r'[A-Za-z0-9]+|[\uAC00-\uD7A3]+', src)
    if not tokens:
        return None

    if len(tokens) == 1 and _is_hangul(tokens[0]):
        tok = tokens[0]
        if tok in _KOREAN_TITLES and tok not in ('님', '씨', '군', '양'):
            return {'kind': 'standalone_title', 'prefix': '', 'title': _base_title(tok)}
        for t_sfx in _KOREAN_TITLES:
            if tok.endswith(t_sfx) and len(tok) > len(t_sfx):
                head = tok[:-len(t_sfx)]
                btitle = _base_title(t_sfx)
                if len(head) == 1 and btitle in _SUBSTANTIVE_TITLES:
                    return {'kind': 'surname_title', 'prefix': head, 'title': btitle}
                if len(head) >= 2:
                    return {'kind': 'name_title', 'prefix': head, 'title': btitle}
        return None

    last = tokens[-1]
    if last in _KOREAN_TITLES:
        btitle = _base_title(last)
        head = ' '.join(tokens[:-1]).strip()
        if _is_hangul(head):
            if len(head) == 1 and btitle in _SUBSTANTIVE_TITLES:
                return {'kind': 'surname_title', 'prefix': head, 'title': btitle}
            if len(head) >= 2:
                return {'kind': 'name_title', 'prefix': head, 'title': btitle}
    return None


def _extract_compound_stem(src: str, category: str = '') -> Optional[Tuple[str, str]]:
    """
    Extract (stem, suffix) for organization, brand, modern place, or fantasy location compounds.
    Category-agnostic: never skips entries due to mislabeled category tags.
    """
    compact_src = re.sub(r'\s+', '', src)
    if not compact_src or compact_src in _GENERIC_TERM_SET:
        return None

    for sfx in _ALL_COMPOUND_SUFFIXES:
        if not compact_src.endswith(sfx):
            continue
        if len(compact_src) <= len(sfx):
            continue
        raw_stem = src[:-len(sfx)].strip() if src.endswith(sfx) else compact_src[:-len(sfx)].strip()
        stem_compact = re.sub(r'\s+', '', raw_stem)
        if len(stem_compact) < 2:
            continue
        # Guard against generic modifiers acting as stems
        if stem_compact in _CORE_STOPWORDS:
            continue
        return stem_compact, sfx
    return None


def _extract_series_skeleton(src: str) -> Optional[str]:
    """
    Normalize numbered/ordinal or tier/rank prefixes into a `#`-skeleton.
    Returns None when no numeric or tier prefix replacement applies or non-# length < 2.
    """
    norm = re.sub(r'\s+', '', src).lower()
    if not norm:
        return None

    replaced = False
    skel = norm

    # Numbered / ordinal series: 제\d+ or \d+ -> #
    num_skel = re.sub(r'제?\d+', '#', skel)
    if num_skel != skel:
        skel = num_skel
        replaced = True

    # Tier / rank prefix series: 하급포션 -> #포션, s급던전 -> #던전
    for tier in _TIER_PREFIXES:
        if skel.startswith(tier) and len(skel) > len(tier):
            skel = '#' + skel[len(tier):]
            replaced = True
            break

    if not replaced:
        return None
    non_placeholder = skel.replace('#', '')
    if len(non_placeholder) < 2:
        return None
    return skel


def _extract_core_content_tokens(src: str) -> List[str]:
    """Extract non-stopword core content tokens for multi-word proper nouns."""
    parts = [p.strip() for p in src.split() if p.strip()]
    if len(parts) < 2:
        return []

    tokens: List[str] = []
    for tok in parts:
        # Clean leading/trailing non-word punctuation
        cleaned = re.sub(r'^[^\w가-힣]+|[^\w가-힣]+$', '', tok)
        if not cleaned:
            continue
        if _is_hangul(cleaned):
            stripped = cleaned
            for pfx in _KO_PARTICLES:
                if stripped.endswith(pfx) and len(stripped) - len(pfx) >= 3:
                    stripped = stripped[:-len(pfx)]
                    break
            if len(stripped) >= 3 and stripped not in _CORE_STOPWORDS and stripped not in _GENERIC_TERM_SET and stripped not in GENERIC_BRIDGE_STOPWORDS:
                tokens.append(stripped)
        elif re.match(r'^[A-Za-z0-9]{2,}$', cleaned):
            low = cleaned.lower()
            if low not in _CORE_STOPWORDS:
                tokens.append(low)
    return tokens


_ZH_COMPOUND_SUFFIXES = tuple(sorted([
    '股份有限公司', '株式會社', '高等學校', '公爵家', '侯爵家', '伯爵家', '子爵家', '男爵家',
    '購物中心', '百貨公司', '特別市', '廣域市', '自治市', '帝國', '王國', '公國', '皇國',
    '集團', '企業', '公司', '物流', '建設', '電子', '製藥', '銀行', '證券', '酒店', '飯店',
    '醫院', '學院', '學校', '大學', '中學', '高中', '協會', '聯盟', '公會', '本部', '總部',
    '本店', '分店', '分部', '支部', '市場', '大廈', '大樓', '大廳', '中心', '團隊', '部門',
    '領地', '大陸', '山脈', '地下城', '地城', '迷宮', '區域', '家族', '家門',
    '機場', '公園', '大橋', '區', '站', '市', '縣', '鎮', '路', '街', '山', '江', '河',
    '島', '城', '宮', '殿', '塔', '森', '林', '館', '堂', '室', '部', '組', '隊', '社',
], key=len, reverse=True))

_ZH_TIER_PREFIXES = tuple(sorted([
    '最上級', '最高級', '超高級', '特級', '高級', '上級', '中級', '下級', '初級',
    '低級', '劣質', '極品', '傳說級', '史詩級', '稀有級', 'SSS級', 'SS級', 'EX級',
    'S級', 'A級', 'B級', 'C級', 'D級', 'E級', 'F級',
], key=len, reverse=True))


def _strip_zh_compound_suffix(dst: str) -> str:
    text = re.sub(r'\s+', '', dst)
    for sfx in _ZH_COMPOUND_SUFFIXES:
        if text.endswith(sfx) and len(text) > len(sfx):
            return text[:-len(sfx)]
    return text


def _strip_zh_tier_prefix(dst: str) -> str:
    text = re.sub(r'\s+', '', dst)
    for pfx in _ZH_TIER_PREFIXES:
        if text.upper().startswith(pfx.upper()) and len(text) > len(pfx):
            return text[len(pfx):]
    return text


def _has_common_zh_substring(a: str, b: str, min_len: int = 2) -> bool:
    """Return True if two strings share any contiguous substring of length >= min_len."""
    ca = re.sub(r'\s+', '', a)
    cb = re.sub(r'\s+', '', b)
    if len(ca) < min_len or len(cb) < min_len:
        return False
    for i in range(len(ca) - min_len + 1):
        if ca[i:i + min_len] in cb:
            return True
    return False


def _compute_has_mismatch(entries: List[Dict[str, Any]], reasons: List[str]) -> bool:
    """Detect collisions, containment mismatch, slash-separated person names, spacing/language drift, numeral/tier/title/place mismatch."""
    if '譯名撞名' in reasons or '同音姓氏／譯名分歧' in reasons or '人名含多個候選（/）' in reasons:
        return True

    if any(_is_person_category(e.get('category', '')) and re.search(r'[|/／]', e.get('dst', '')) for e in entries):
        return True

    non_empty_dsts = [e['dst'] for e in entries if e['dst']]
    if len(non_empty_dsts) < 2:
        return False

    # 1. Target collision
    normalized_dsts = [re.sub(r'\s+', '', d) for d in non_empty_dsts]
    if len(set(normalized_dsts)) < len(normalized_dsts):
        return True

    # 2. Full name vs short name containment check
    hangul_names = [
        e for e in entries
        if _is_hangul(e['src']) and e['dst'] and not _extract_title_info(e['src'])
    ]
    for short_e in hangul_names:
        for long_e in hangul_names:
            if len(long_e['src']) > len(short_e['src']) and long_e['src'].endswith(short_e['src']):
                if short_e['dst'] not in long_e['dst']:
                    return True

    # 3. Name + honorific / vocative check against base name
    for e in entries:
        src = e['src']
        if not e['dst']:
            continue
        tinfo = _extract_title_info(src)
        if tinfo and tinfo['kind'] == 'name_title' and tinfo['prefix']:
            for base_e in entries:
                if base_e['src'] == tinfo['prefix'] and base_e['dst']:
                    if base_e['dst'] not in e['dst']:
                        return True
        if _is_hangul(src) and len(src) >= 2 and src.endswith(('아', '야', '이')):
            base = src[:-1]
            for base_e in entries:
                if base_e['src'] == base and base_e['dst'] and base_e['dst'] != e['dst']:
                    return True

    # 4. Shared ASCII brand prefix spacing or English/Chinese mixing (e.g. WS기업 vs WS 企業, Paprika Market vs 紅椒市場)
    ascii_entries = [e for e in entries if re.match(r'^[A-Za-z]{2,}', e['src']) and e['dst']]
    if len(ascii_entries) >= 2:
        lead_match = re.match(r'^([A-Za-z]{2,})', ascii_entries[0]['src'])
        if lead_match:
            pfx_re = re.compile(re.escape(lead_match.group(1)), re.IGNORECASE)
            with_ascii = [e for e in ascii_entries if pfx_re.search(e['dst'])]
            without_ascii = [e for e in ascii_entries if not pfx_re.search(e['dst'])]
            if with_ascii and without_ascii:
                return True
            has_space = any(bool(re.search(r'[A-Za-z0-9]\s+\S', e['dst'])) for e in with_ascii)
            no_space = any(bool(re.search(r'[A-Za-z0-9][^\sA-Za-z0-9]', e['dst'])) for e in with_ascii)
            if has_space and no_space:
                return True

    # 5. Numbered series mixing Arabic digits and Chinese numerals (設計一組 vs 設計2組)
    series_entries = [e for e in entries if e['dst'] and _extract_series_skeleton(e['src'])]
    if len(series_entries) >= 2:
        has_arabic = any(bool(re.search(r'\d', e['dst'])) for e in series_entries)
        has_zh_num = any(bool(re.search(r'[一二三四五六七八九十百千]', e['dst'])) for e in series_entries)
        if has_arabic and has_zh_num:
            return True

    # 6. Shared Korean title translated differently (e.g., 윤 과장=尹課長 vs 김 과장=金科長)
    title_groups: Dict[str, List[Dict[str, Any]]] = {}
    for e in entries:
        if not e['dst']:
            continue
        tinfo = _extract_title_info(e['src'])
        if tinfo and tinfo['title'] in _WORKPLACE_ROLE_TITLES:
            title_groups.setdefault(tinfo['title'], []).append(e)
    for t_entries in title_groups.values():
        if len(t_entries) >= 2:
            tails = {re.sub(r'\s+', '', te['dst'])[-2:] for te in t_entries if len(re.sub(r'\s+', '', te['dst'])) >= 2}
            if len(tails) > 1:
                return True

    # 7. Compound stem (org/place) or tier-series entries failing to align stem/base translation
    compound_groups: Dict[str, List[Dict[str, Any]]] = {}
    for e in entries:
        if not e['dst']:
            continue
        cs = _extract_compound_stem(e['src'], e['category'])
        if cs:
            compound_groups.setdefault(cs[0].lower(), []).append(e)
    for c_entries in compound_groups.values():
        if len(c_entries) >= 2:
            stems = [_strip_zh_compound_suffix(ce['dst']) for ce in c_entries]
            ref_stem = stems[0]
            for other_stem in stems[1:]:
                if ref_stem != other_stem and not (
                    min(len(ref_stem), len(other_stem)) <= 2 and _has_common_zh_substring(ref_stem, other_stem, min_len=2)
                ):
                    return True

    if len(series_entries) >= 2:
        tier_entries = [
            e for e in series_entries
            if any(_compact(e['src']).startswith(t) for t in _TIER_PREFIXES)
        ]
        if len(tier_entries) >= 2:
            bases = {_strip_zh_tier_prefix(te['dst']) for te in tier_entries}
            if len(bases) > 1:
                return True
        ref_dst = series_entries[0]['dst']
        for other in series_entries[1:]:
            if not _has_common_zh_substring(ref_dst, other['dst'], min_len=2):
                return True

    return False


def find_related_name_clusters(glossary: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Deterministically group related glossary terms (zero LLM tokens) using Union-Find.
    Returns only clusters with len(entries) >= 2. Caps large clusters cleanly at <= 15 entries
    while prioritizing mismatched entries and never dropping any entry.
    """
    entries: List[Dict[str, Any]] = []
    seen_src = set()
    for raw in (glossary or []):
        if not isinstance(raw, dict):
            continue
        norm = _normalize_entry(raw)
        if not norm['src'] or norm['src'] in seen_src:
            continue
        seen_src.add(norm['src'])
        entries.append(norm)

    n = len(entries)
    if n < 2:
        return []

    parent = list(range(n))
    edge_reasons: List[set] = [set() for _ in range(n)]

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int, reason: str) -> None:
        ra, rb = find(a), find(b)
        edge_reasons[a].add(reason)
        edge_reasons[b].add(reason)
        if ra != rb:
            parent[rb] = ra

    src_to_idx = {e['src']: i for i, e in enumerate(entries)}

    # Index helper lookups (category-agnostic so mislabeled terms still cluster cleanly)
    hangul_plain_indices: List[int] = []
    title_infos: Dict[int, Dict[str, str]] = {}
    for i, e in enumerate(entries):
        src = e['src']
        tinfo = _extract_title_info(src)
        if tinfo:
            title_infos[i] = tinfo
        elif _is_hangul(src):
            hangul_plain_indices.append(i)

    # 1. Whitespace-Insensitive Exact Variants (WS기업 <-> WS 기업, 디자인2팀 <-> 디자인 2팀)
    compact_buckets: Dict[str, List[int]] = {}
    for i, e in enumerate(entries):
        compact_buckets.setdefault(_compact(e['src']), []).append(i)
    for idxs in compact_buckets.values():
        if len(idxs) >= 2:
            for other in idxs[1:]:
                union(idxs[0], other, '同詞異空')

    # 2. Full-Name <-> Given-Name Suffix Match (이강현 <-> 강현)
    for idx_full in hangul_plain_indices:
        full_src = entries[idx_full]['src']
        if len(full_src) != 3:
            continue
        given_src = full_src[1:]
        idx_given = src_to_idx.get(given_src)
        if idx_given is not None and idx_given != idx_full:
            union(idx_full, idx_given, '全名與簡稱')

    # 3. Vocative / Suffix Variants (강현 <-> 강현아 / 강현이, 상희야 <-> 우상희, 청 <-> 청이 / 청아)
    for i, e in enumerate(entries):
        src = e['src']
        if not _is_hangul(src):
            continue
        if len(src) == 1 and src not in _GENERIC_TERM_SET:
            for cand_suffix in ('이', '아'):
                idx_nick = src_to_idx.get(src + cand_suffix)
                if idx_nick is not None and idx_nick != i:
                    union(i, idx_nick, '呼稱／助詞變體')
            continue
        if len(src) < 3:
            continue
        if src.endswith(('아', '야', '이')):
            base = src[:-1]
            if not (_is_hangul(base) and len(base) >= 2):
                continue
            if src.endswith('이') and title_infos.get(i, {}).get('kind') == 'standalone_title':
                continue
            idx_base = src_to_idx.get(base)
            if idx_base is not None and idx_base != i:
                union(i, idx_base, '呼稱／助詞變體')
            if len(base) == 2:
                for idx_full in hangul_plain_indices:
                    if idx_full != i and len(entries[idx_full]['src']) == 3 and entries[idx_full]['src'].endswith(base):
                        union(i, idx_full, '呼稱／助詞變體')

    # 3b. Phonetic surname initial + Chinese stem / shared given-name split detection (권형채→權亨采 vs 건형채→建亨采)
    person_name_indices = [
        idx for idx in hangul_plain_indices
        if 2 <= len(entries[idx]['src']) <= 4
    ]
    for pos_a in range(len(person_name_indices)):
        idx_a = person_name_indices[pos_a]
        ea = entries[idx_a]
        sa = _cn_stem(ea['dst'])
        for pos_b in range(pos_a + 1, len(person_name_indices)):
            idx_b = person_name_indices[pos_b]
            eb = entries[idx_b]
            if ea['src'] == eb['src'] or not _same_surname_initial(ea['src'], eb['src']):
                continue
            sb = _cn_stem(eb['dst'])
            same_cn_stem = bool(sa and len(sa) >= 2 and sa == sb)
            same_given_ko = (
                len(ea['src']) >= 3
                and len(eb['src']) >= 3
                and ea['src'][1:] == eb['src'][1:]
            )
            if same_cn_stem or same_given_ko:
                union(idx_a, idx_b, '同音姓氏／譯名分歧')

    # 4. Name <-> Surname/Name + Title/Honorific & Shared Workplace Titles Across Characters
    title_buckets: Dict[str, List[int]] = {}
    for i, tinfo in title_infos.items():
        btitle = tinfo['title']
        if btitle in _SUBSTANTIVE_TITLES:
            title_buckets.setdefault(btitle, []).append(i)

        kind = tinfo['kind']
        prefix = tinfo['prefix']
        if kind == 'name_title' and prefix:
            idx_base = src_to_idx.get(prefix)
            if idx_base is not None and idx_base != i:
                union(i, idx_base, '人名＋職稱／敬稱')
        elif kind == 'surname_title' and prefix:
            for idx_cand in hangul_plain_indices:
                cand_src = entries[idx_cand]['src']
                if 2 <= len(cand_src) <= 4 and cand_src.startswith(prefix):
                    union(i, idx_cand, '姓氏＋職稱關聯')

    for btitle, idxs in title_buckets.items():
        if len(idxs) < 2:
            continue
        standalone_idxs = [i for i in idxs if title_infos[i]['kind'] == 'standalone_title']
        if btitle in _WORKPLACE_ROLE_TITLES:
            anchor = standalone_idxs[0] if standalone_idxs else idxs[0]
            for other in idxs:
                if other != anchor:
                    union(anchor, other, '跨角色職稱統一')
        elif standalone_idxs:
            anchor = standalone_idxs[0]
            for other in idxs:
                if other != anchor:
                    union(anchor, other, '職稱稱謂一致')

    # 5. Spaceless Organization, Brand, Modern Place & Fantasy Location Compounds
    stem_buckets: Dict[str, List[int]] = {}
    for i, e in enumerate(entries):
        cs = _extract_compound_stem(e['src'], e['category'])
        if cs:
            stem_lower = cs[0].lower()
            stem_buckets.setdefault(stem_lower, []).append(i)
            # Also link to standalone term matching that stem if present (e.g., 발렌타인 <-> 발렌타인 공작가)
            for j, cand in enumerate(entries):
                if j != i and _compact(cand['src']) == stem_lower and _compact(cand['src']) not in _GENERIC_TERM_SET:
                    stem_buckets[stem_lower].append(j)
    for bucket_idxs in stem_buckets.values():
        uniq = list(dict.fromkeys(bucket_idxs))
        if len(uniq) >= 2:
            for other in uniq[1:]:
                union(uniq[0], other, '同詞幹機構／地名複合詞')

    # 6. Abbreviation <-> Full-Name Containment (해화당 <-> 해화당 본점, 스카이 <-> 스카이학원, WS <-> WS 홈쇼핑)
    for i, short_e in enumerate(entries):
        short_compact = _compact(short_e['src'])
        if (
            len(short_compact) < 2
            or short_compact in _GENERIC_TERM_SET
            or short_compact in _CORE_STOPWORDS
            or short_compact in GENERIC_BRIDGE_STOPWORDS
        ):
            continue
        if i in title_infos and title_infos[i]['kind'] == 'standalone_title':
            continue
        short_norm = short_e['src'].strip().lower()
        is_ascii_word = bool(re.match(r'^[a-z0-9]{2,}$', short_compact))

        for j, long_e in enumerate(entries):
            if i == j:
                continue
            long_compact = _compact(long_e['src'])
            if len(long_compact) <= len(short_compact):
                continue
            long_tokens = [t.lower() for t in re.findall(r'[A-Za-z0-9]+|[\uAC00-\uD7A3]+', long_e['src'])]
            if short_norm in long_tokens:
                union(i, j, '簡稱與全稱包含')
                continue
            if long_compact.startswith(short_compact):
                rem = long_compact[len(short_compact):]
                if (
                    is_ascii_word
                    or len(short_compact) >= 3
                    or rem in _GENERIC_TERM_SET
                ):
                    union(i, j, '簡稱與全稱包含')

    # 7. Shared Organization / Brand ASCII Prefix fallback (WS, WS 기업, WS 본사)
    org_buckets: Dict[str, List[int]] = {}
    for i, e in enumerate(entries):
        if i in title_infos:
            continue
        src = e['src']
        ascii_match = re.match(r'^([A-Za-z]{2,})', src)
        if ascii_match:
            org_buckets.setdefault(f'ascii:{ascii_match.group(1).lower()}', []).append(i)
    for bucket_idxs in org_buckets.values():
        if len(bucket_idxs) >= 2:
            for other in bucket_idxs[1:]:
                union(bucket_idxs[0], other, '組織／品牌前綴')

    # 8. Numbered / Ordinal & Tier / Rank Series Alignment
    series_buckets: Dict[str, List[int]] = {}
    for i, e in enumerate(entries):
        skel = _extract_series_skeleton(e['src'])
        if skel:
            series_buckets.setdefault(skel, []).append(i)
    for bucket_idxs in series_buckets.values():
        if len(bucket_idxs) >= 2:
            for other in bucket_idxs[1:]:
                union(bucket_idxs[0], other, '系列數字／等級詞組')

    # 9. Shared Core Content Token for Multi-Word Proper Nouns (크리스마스 소녀 <-> 크리스마스의 작은 요정)
    core_buckets: Dict[str, List[int]] = {}
    for i, e in enumerate(entries):
        for tok in _extract_core_content_tokens(e['src']):
            core_buckets.setdefault(tok, []).append(i)
    for bucket_idxs in core_buckets.values():
        uniq = list(dict.fromkeys(bucket_idxs))
        if len(uniq) >= 2:
            for other in uniq[1:]:
                union(uniq[0], other, '核心專有詞根')

    # 10. Target-Name Collisions (譯名撞名: different src mapped to same dst)
    dst_buckets: Dict[str, List[int]] = {}
    for i, e in enumerate(entries):
        dst_key = re.sub(r'\s+', '', e['dst'])
        if dst_key:
            dst_buckets.setdefault(dst_key, []).append(i)
    for bucket_idxs in dst_buckets.values():
        if len(bucket_idxs) >= 2:
            for other in bucket_idxs[1:]:
                union(bucket_idxs[0], other, '譯名撞名')

    # Build connected components with size >= 2; cap oversized clusters (> 15) cleanly without losing entries
    comp_map: Dict[int, List[int]] = {}
    for i in range(n):
        root = find(i)
        comp_map.setdefault(root, []).append(i)

    raw_clusters = []
    max_cluster_size = 15
    for member_idxs in comp_map.values():
        if len(member_idxs) < 2:
            continue
        if len(member_idxs) <= max_cluster_size:
            sub_groups = [member_idxs]
        else:
            # Split oversized component cleanly into bounded <= 15 slices keeping trailing overlap anchor
            sub_groups = []
            step = max_cluster_size - 1
            for start in range(0, len(member_idxs), step):
                part = member_idxs[start:start + max_cluster_size]
                if len(part) == 1 and sub_groups:
                    part = [member_idxs[start - 1], member_idxs[start]]
                sub_groups.append(part)

        for sg in sub_groups:
            comp_entries = [entries[i] for i in sg]
            reasons = sorted({r for i in sg for r in edge_reasons[i]})
            has_mismatch = _compute_has_mismatch(comp_entries, reasons)
            raw_clusters.append({
                'has_mismatch': has_mismatch,
                'reasons': reasons,
                'entries': comp_entries,
                '_first_idx': sg[0],
            })

    # Prioritize mismatched clusters first, then larger / earlier clusters
    raw_clusters.sort(key=lambda c: (0 if c['has_mismatch'] else 1, -len(c['entries']), c['_first_idx']))

    clusters: List[Dict[str, Any]] = []
    for cid, c in enumerate(raw_clusters, start=1):
        clusters.append({
            'cluster_id': cid,
            'has_mismatch': c['has_mismatch'],
            'reasons': c['reasons'],
            'entries': c['entries'],
        })
    return clusters


def _parse_proposals_json(raw_text: str) -> List[Dict[str, Any]]:
    clean = re.sub(r'```json\s*|\s*```', '', str(raw_text or '')).strip()
    if not clean:
        return []
    try:
        parsed = json.loads(clean)
        if isinstance(parsed, dict) and isinstance(parsed.get('proposals'), list):
            return [p for p in parsed['proposals'] if isinstance(p, dict)]
        if isinstance(parsed, list):
            return [p for p in parsed if isinstance(p, dict)]
    except (ValueError, TypeError):
        pass

    obj_match = re.search(r'\{[\s\S]*\}', clean)
    if obj_match:
        try:
            parsed = json.loads(obj_match.group(0))
            if isinstance(parsed, dict) and isinstance(parsed.get('proposals'), list):
                return [p for p in parsed['proposals'] if isinstance(p, dict)]
        except (ValueError, TypeError):
            pass

    arr_match = re.search(r'\[[\s\S]*\]', clean)
    if arr_match:
        try:
            parsed = json.loads(arr_match.group(0))
            if isinstance(parsed, list):
                return [p for p in parsed if isinstance(p, dict)]
        except (ValueError, TypeError):
            pass
    return []


def _build_unify_system_prompt(output_language: str = 'zh-HK') -> str:
    norm = normalize_output_language(output_language)
    if norm == 'simplified':
        return (
            '你是韩中小说术语统一审查专家。请逐组核对上下文，先确认是否为同一角色/组织/地名/专有名词再决定是否统一译名：\n'
            '1. 同角色全名与简称/敬称（如 이강현=李姜贤 与 강현=强贤 → 강현=姜贤）。\n'
            '2. 同组织/公司/品牌词干与简称（如 제일물류+제일그룹，해화당+해화당 본점），并统一群组内的中英文混用与空格规则（如 WS 空格、홈쇼핑/마켓 统一译法）。\n'
            '3. 同地名/奇幻地点词干统一（如 서초구+서초역 统一为瑞草；아르카디아 제국+아르카디아 성 统一音译为阿爾卡迪亞）。\n'
            '4. 其他专有名词、贵族家族、阶位等级与外语间隔号（·）统一（如 하급 포션+상급 포션 统一后缀为药水）。\n'
            '5. 数字/序号系列（1팀/2팀）统一使用全中文数字或全阿拉伯数字，不可混用。\n'
            '6. 跨角色职称统一（如 윤 과장+김 과장 统一为课长或科长）。\n'
            '7. 若遇译名撞名（不同韩文词被误译为相同中文），请为不同角色区隔译名。\n'
            '严禁删除或遗漏任何韩文原文条目；仅在 proposals 中返回需要修改译名的项目，格式为 {"proposals": [...]}。'
        )
    if norm == 'zh-TW':
        header_rule = '1. 目標文體：一律使用純正自然的「繁體中文書面語」，符合台灣讀者的閱讀與用詞習慣（如「網路」「軟體」「資訊」），嚴禁廣東話口語字（佢、係、啲、唔、嘅、喺、咗、咁、冇）、中國內地專用詞及簡體字殘留。\n'
    else:
        header_rule = '1. 目標文體：一律使用純正自然的「繁體中文書面語」，適合香港讀者閱讀，嚴禁廣東話口語字（佢、係、啲、唔、嘅、喺、咗、咁、冇）及簡體字殘留。\n'

    return (
        '你是韓中小說術語統一審查專家。\n'
        f'【{("繁體中文（台灣）與台灣讀者規範" if norm == "zh-TW" else "繁體中文書面語與香港讀者規範")}（務必嚴格遵守）】\n'
        + header_rule
        + '2. 同一角色（全名／簡稱／職稱／別稱）：結合 `contexts` 確認為同一角色後，將名字與姓氏譯名對齊為權威全名寫法（例如 이강현＝李姜賢 與 강현＝強賢 → 강현 統一為 姜賢）；若只是同姓巧合的不同角色，絕不可合併。\n'
        '3. 同一組織／公司／品牌：統一無空格複合詞與簡稱的共用詞幹（例如 제일물류＋제일그룹 統一為 第一；해화당＋해화당 본점），並對齊同品牌家族的**中英文混用與空格規則**（例如統一 WS 與後方文字空格，以及 홈쇼핑／마켓 一律譯為中文或保留英文）。\n'
        '4. 地名（現代地理與奇幻地點）：統一相同地名在不同行政／交通／建築後綴中的共用詞幹與音譯（例如 서초구＝瑞草區＋서초역＝徐草站 → 統一詞幹為 瑞草；아르카디아 제국＋아르카디아 성 → 統一音譯為 阿爾卡迪亞）。\n'
        '5. 其他專有名詞（事件、活動、稱號、道具、技能、貴族家族、階位系列）與外語譯名：統一核心詞根、間隔號（·）與系列後綴格式（例如 크리스마스 소녀＋크리스마스의 작은 요정；발렌타인＋발렌타인 공작가；하급 포션＋상급 포션 → 統一後綴為 藥水）。\n'
        '6. 同系列數字／序號（1팀／2팀）：全系列強制統一一種數字表示法（全數採用 `設計一組／設計二組` 或全數採用 `設計1組／設計2組`，嚴禁混用）。\n'
        '7. 跨角色職稱統一：相同韓文職稱（如 윤 과장 尹課長＋김 과장 金科長＋과장님）須統一為同一個中文職稱（如全數統一為 課長）。\n'
        '8. 解決譯名撞名與人名斜線多譯：若不同韓文詞條被誤譯成完全相同的中文（譯名撞名），須為不同角色區隔譯名；若任何角色／人名譯名含斜線 `/` 多選一（如「海柱/海週/海宙」或「韓海週/韓海柱」），必須收斂為**唯一單一譯名**並與關聯全名用字對齊。\n'
        '9. 嚴格保留原則與 JSON 輸出：絕不可刪除或遺漏任何韓文原文詞條；只返回確實需要更改譯名的項目，格式必須為 {"proposals": [...]}。'
    )


def unify_related_names(
    glossary: List[Dict[str, Any]],
    client: Any,
    model: str = 'deepseek-chat',
    output_language: str = 'zh-HK',
    chunk_size: int = 30,
    concurrency: int = 1,
    batch_size: Optional[int] = None,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """
    Cluster related terms locally and run one-shot AI verification & unification per <=chunk_size clusters.
    Never mutates or deletes input glossary entries; returns proposals for user approval.
    """
    clusters = find_related_name_clusters(glossary)
    # Collect standalone person entries whose dst still contains '/' alternatives so unify_related_names also resolves them
    clustered_srcs = {e['src'] for c in clusters for e in c.get('entries', [])}
    slash_solo_entries = [
        _normalize_entry(item)
        for item in (glossary or [])
        if isinstance(item, dict)
        and (_normalize_entry(item)['src'] not in clustered_srcs)
        and _is_person_category(_normalize_entry(item)['category'])
        and re.search(r'[|/／]', _normalize_entry(item)['dst'])
    ]
    if slash_solo_entries:
        next_cid = (max((c['cluster_id'] for c in clusters), default=0) + 1)
        for start in range(0, len(slash_solo_entries), 15):
            clusters.append({
                'cluster_id': next_cid,
                'has_mismatch': True,
                'reasons': ['人名含多個候選（/）'],
                'entries': slash_solo_entries[start:start + 15],
            })
            next_cid += 1

    if not clusters:
        return {
            'cluster_count': 0,
            'clusters': [],
            'proposals': [],
            'message': '未偵測到需要檢查的關聯詞群或撞名衝突',
        }

    lang = normalize_output_language(output_language)
    to_trad = lang != 'simplified'
    system_prompt = _build_unify_system_prompt(lang)

    current_by_src: Dict[str, Dict[str, Any]] = {}
    for item in (glossary or []):
        if not isinstance(item, dict):
            continue
        norm = _normalize_entry(item)
        if norm['src'] and norm['src'] not in current_by_src:
            current_by_src[norm['src']] = norm

    raw_bs = batch_size if batch_size is not None else chunk_size
    try:
        batch_limit = max(1, int(raw_bs or 30))
    except (TypeError, ValueError):
        batch_limit = 30
    try:
        workers = max(1, int(concurrency or 1))
    except (TypeError, ValueError):
        workers = 1

    cluster_chunks = [clusters[start:start + batch_limit] for start in range(0, len(clusters), batch_limit)]
    total_clusters = len(clusters)
    total_batches = len(cluster_chunks)

    if progress_callback:
        try:
            progress_callback({
                'current_clusters': 0,
                'total_clusters': total_clusters,
                'current_batches': 0,
                'total_batches': total_batches,
                'percent': 0,
                'message': f'開始分析 {total_clusters} 組關聯詞群（共 {total_batches} 批）...',
            })
        except Exception:
            pass

    def _run_chunk(chunk):
        payload = [
            {
                'cluster_id': c['cluster_id'],
                'has_mismatch': c['has_mismatch'],
                'trigger_hints': c['reasons'],
                'terms': [
                    {
                        'source': e['src'],
                        'current_translation': e['dst'],
                        'category': e['category'],
                        'frequency': e['frequency'],
                        'locked': bool(e.get('locked', False)),
                        'contexts': e['contexts'][:5],
                    }
                    for e in c['entries']
                ],
            }
            for c in chunk
        ]

        has_any_locked = any(e.get('locked') for c in chunk for e in c.get('entries', []))
        locked_rule = (
            '\n重要：凡標註 "locked": true 的詞條為前卷已鎖定譯名（權威基準）。'
            '若群組內有未鎖定新詞與其指同一角色／稱謂／組織，請將未鎖定新詞向 "locked": true 詞條的用字對齊，'
            '絕不可提議修改任何 "locked": true 詞條本身。'
            if has_any_locked else ''
        )

        user_prompt = (
            '請檢查以下已分組的關聯韓文術語群組（不分類別，涵蓋人名、機構品牌、地名、數字與等級系列、專有名詞核心詞根及跨角色職稱）。\n'
            '先依據詞條名稱與 `contexts` 確認實體身分與一致性，不要受 `category` 標籤差異或誤標影響，提出需要統一或區隔（撞名）的譯名建議，絕不可刪除任何詞條。'
            f'{locked_rule}\n\n'
            f'候選關聯詞群：\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n\n'
            '請嚴格返回 JSON 物件，僅包含**確實需要修改譯名**的詞條：\n'
            '{\n'
            '  "proposals": [\n'
            '    {\n'
            '      "cluster_id": 1,\n'
            '      "source": "需修改的原文詞條",\n'
            '      "current_translation": "目前譯名",\n'
            '      "suggested_translation": "建議統一後譯名",\n'
            '      "canonical_source": "作為統一基準的關聯原文（如適用，否則填空字串）",\n'
            '      "reason": "簡潔說明原因（例如：與全名 이강현（李姜賢）為同一角色，統一譯名）"\n'
            '    }\n'
            '  ]\n'
            '}'
        )

        response = client.chat.completions.create(
            model=model,
            messages=[
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_prompt},
            ],
            temperature=0.2,
        )
        raw_content = response.choices[0].message.content if response and response.choices else ''
        return _parse_proposals_json(raw_content)

    chunk_parsed_lists: List[List[Dict[str, Any]]] = [[] for _ in cluster_chunks]
    done_clusters = 0
    done_batches = 0
    prog_lock = threading.Lock()

    def _report_batch_done(batch_len: int) -> None:
        nonlocal done_clusters, done_batches
        if not progress_callback:
            return
        with prog_lock:
            done_clusters = min(total_clusters, done_clusters + batch_len)
            done_batches = min(total_batches, done_batches + 1)
            pct = int(round((done_clusters / max(1, total_clusters)) * 100))
            snapshot = {
                'current_clusters': done_clusters,
                'total_clusters': total_clusters,
                'current_batches': done_batches,
                'total_batches': total_batches,
                'percent': pct,
                'message': f'已檢查關聯詞群 {done_clusters} / {total_clusters} 組（第 {done_batches} / {total_batches} 批）...',
            }
        try:
            progress_callback(snapshot)
        except Exception:
            pass

    if workers > 1 and len(cluster_chunks) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(cluster_chunks))) as pool:
            futs = {pool.submit(_run_chunk, ch): (idx, len(ch)) for idx, ch in enumerate(cluster_chunks)}
            for fut in as_completed(futs):
                idx, ch_len = futs[fut]
                if should_stop and should_stop():
                    continue
                chunk_parsed_lists[idx] = fut.result()
                _report_batch_done(ch_len)
    else:
        for idx, ch in enumerate(cluster_chunks):
            if should_stop and should_stop():
                break
            chunk_parsed_lists[idx] = _run_chunk(ch)
            _report_batch_done(len(ch))

    all_proposals: List[Dict[str, Any]] = []
    seen_proposed_sources: Set[str] = set()
    for parsed_items in chunk_parsed_lists:
        for prop in parsed_items:
            src = str(prop.get('source') or prop.get('src') or '').strip()
            if not src or src not in current_by_src or src in seen_proposed_sources:
                continue
            if current_by_src[src].get('locked'):
                continue
            orig_dst = current_by_src[src]['dst']
            suggested = str(prop.get('suggested_translation') or '').strip()
            if _is_person_category(current_by_src[src].get('category', '')) and re.search(r'[|/／]', suggested):
                parts = [p.strip() for p in re.split(r'[|/／]+', suggested) if p.strip()]
                suggested = parts[0] if parts else suggested
            if to_trad and suggested:
                suggested = advanced_to_traditional(suggested, target_lang=lang)
            if not suggested or suggested == orig_dst:
                continue

            canonical = str(prop.get('canonical_source') or '').strip()
            reason = str(prop.get('reason') or '').strip()
            if to_trad and reason:
                reason = advanced_to_traditional(reason, target_lang=lang)

            try:
                cid = int(prop.get('cluster_id') or 0)
            except (ValueError, TypeError):
                cid = 0

            seen_proposed_sources.add(src)
            all_proposals.append({
                'cluster_id': cid,
                'source': src,
                'current_translation': orig_dst,
                'suggested_translation': suggested,
                'canonical_source': canonical,
                'reason': reason or '統一關聯詞群譯名',
            })

    msg = (
        f'已檢查 {len(clusters)} 組關聯詞群，提出 {len(all_proposals)} 筆譯名統一建議'
        if all_proposals
        else f'已檢查 {len(clusters)} 組關聯詞群，所有關聯譯名皆已一致'
    )
    return {
        'cluster_count': len(clusters),
        'clusters': clusters,
        'proposals': all_proposals,
        'message': msg,
    }
