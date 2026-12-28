# -*- coding: utf-8 -*-
"""Tests for glossary frequency counting, diverse 10-sentence context sampling,
clustering, HK-written Traditional Chinese prompt, structured keep/modify/drop review,
SQLite schema migration/persistence, and #reviewPrompt HTML placement.
"""
import json
import sqlite3
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent
for _p in (
    _BACKEND_DIR,
    _BACKEND_DIR / 'glossary',
    _BACKEND_DIR / 'epub',
    _BACKEND_DIR / 'txt',
    _BACKEND_DIR / 'language',
    _BACKEND_DIR / 'utils',
):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


@pytest.fixture()
def client_and_db(tmp_path, monkeypatch):
    import app_new
    import auth
    import db

    db_path = str(tmp_path / 'test_glossary_review.db')
    db.init_db(db_path)
    monkeypatch.setenv('DB_PATH', db_path)
    monkeypatch.setattr(db, 'get_db_path', lambda p=None: Path(p or db_path))
    monkeypatch.setattr(auth, 'is_auth_enabled', lambda: True)
    monkeypatch.setattr(auth, 'verify_request_token', lambda req, db_path=None: {
        'uid': 'user_test_1',
        'email': 'tester@example.com',
        'display_name': 'Tester',
        'provider': 'google.com',
    })
    app_new.app.config['TESTING'] = True
    with app_new.app.test_client() as client:
        yield client, db_path, app_new


def _auth_headers():
    return {'Authorization': 'Bearer fake_token'}


def _make_minimal_epub(path: Path, paragraphs):
    body = ''.join(f'<p>{p}</p>' for p in paragraphs)
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip', compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            'META-INF/container.xml',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            '</container>',
        )
        zf.writestr(
            'OEBPS/content.opf',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Test</dc:title></metadata>'
            '<manifest><item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="ch1"/></spine>'
            '</package>',
        )
        zf.writestr(
            'OEBPS/ch1.xhtml',
            f'<?xml version="1.0" encoding="UTF-8"?><html xmlns="http://www.w3.org/1999/xhtml"><body>{body}</body></html>',
        )


def test_real_frequency_and_10_diverse_contexts_sampled_across_book(tmp_path):
    from glossary_review_engine import recount_glossary_entries

    # Create 25 distinct sentences containing "김도현" across the book
    chunks = []
    for i in range(25):
        chunks.append(f"제{i + 1}장, 김도현은 회의실 {i + 1}호에서 중요한 서류를 확인했다.")
    chunks.append("이 문장에는 우상희가 단 한 번만 등장한다.")

    glossary = [
        {'src': '김도현', 'dst': '金道賢', 'info': '男性人名'},
        {'src': '우상희', 'dst': '禹相熙', 'info': '女性人名'},
        {'src': '없는단어', 'dst': '無', 'info': '其他'},
    ]

    recounted = recount_glossary_entries(glossary, chunks, max_contexts=10, max_chars=200, drop_zero=False)
    by_src = {item['src']: item for item in recounted}

    assert by_src['김도현']['frequency'] == 25
    assert len(by_src['김도현']['contexts']) == 10
    # Evenly sampled from start (제1장) through middle to end (제25장)
    assert '제1장' in by_src['김도현']['contexts'][0]
    assert '제25장' in by_src['김도현']['contexts'][-1]
    assert any('제12장' in c or '제13장' in c or '제14장' in c for c in by_src['김도현']['contexts'])

    assert by_src['우상희']['frequency'] == 1
    assert len(by_src['우상희']['contexts']) == 1

    # No deterministic pre-LLM dropping when drop_zero=False
    assert '없는단어' in by_src
    assert by_src['없는단어']['frequency'] == 0


def test_extractor_count_frequencies_uses_full_count_and_up_to_10_contexts():
    from glossary_extractor_llm import GlossaryExtractor

    extractor = GlossaryExtractor.__new__(GlossaryExtractor)
    chunks = [
        '\n'.join(f"장면 {i}: 노아와 소피아가 갤러리에 도착했다." for i in range(1, 16)),
        "노아는 그림을 바라보았다.",
    ]
    normalized = [{'src': '노아', 'dst': '諾亞', 'info': '男性人名'}]
    result = extractor._count_frequencies(normalized, chunks)

    assert len(result) == 1
    assert result[0]['frequency'] == 16
    assert len(result[0]['contexts']) == 10
    assert result[0]['category'] == '男性人名'


def test_sqlite_schema_migration_and_glossary_metadata_roundtrip(tmp_path):
    import db

    legacy_db = str(tmp_path / 'legacy.db')
    conn = sqlite3.connect(legacy_db)
    conn.executescript(
        """
        CREATE TABLE users (
            uid TEXT PRIMARY KEY,
            email TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL DEFAULT '',
            provider TEXT NOT NULL DEFAULT 'firebase',
            created_at TEXT NOT NULL,
            last_login_at TEXT NOT NULL
        );
        CREATE TABLE projects (
            id TEXT PRIMARY KEY,
            user_uid TEXT NOT NULL,
            filename TEXT NOT NULL,
            file_type TEXT NOT NULL,
            source_lang TEXT NOT NULL DEFAULT 'ko',
            target_lang TEXT NOT NULL DEFAULT 'zh',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE glossaries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_uid TEXT NOT NULL,
            project_id TEXT,
            source_term TEXT NOT NULL,
            target_term TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            approved INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO users VALUES ('u1', 'a@b.com', 'A', 'firebase', '2026-01-01', '2026-01-01');
        INSERT INTO projects VALUES ('p1', 'u1', 'book.txt', 'txt', 'ko', 'zh', 'uploaded', '2026-01-01', '2026-01-01');
        INSERT INTO glossaries (user_uid, project_id, source_term, target_term, notes, approved)
        VALUES ('u1', 'p1', '노아', '諾亞', '男性人名', 1);
        """
    )
    conn.commit()
    conn.close()

    # init_db should migrate safely and preserve the existing row
    db.init_db(legacy_db)
    rows = db.get_glossary('u1', 'p1', db_path=legacy_db)
    assert len(rows) == 1
    assert rows[0]['source_term'] == '노아'

    # Save enriched entries including frequency, category, 10 contexts, review metadata
    contexts_10 = [f'Sentence {i}' for i in range(10)]
    db.save_glossary(
        'u1',
        'p1',
        [
            {
                'src': '윤 과장',
                'dst': '尹課長',
                'category': '職稱',
                'frequency': 42,
                'contexts': contexts_10,
                'review_action': 'modify',
                'review_reason': '統一職稱：科長 → 課長',
                'original_translation': '尹科長',
            },
            {
                'src': '대리',
                'dst': '代理',
                'category': '其他',
                'frequency': 3,
                'contexts': ['대리가 말했다.'],
                'review_action': 'drop',
                'review_reason': '建議移除：一般名詞／非專有名詞',
                'original_translation': '代理',
            },
        ],
        replace=True,
        db_path=legacy_db,
    )

    loaded = db.to_translator_glossary(db.get_glossary('u1', 'p1', db_path=legacy_db))
    assert len(loaded) == 2
    assert loaded[0]['src'] == '윤 과장'
    assert loaded[0]['frequency'] == 42
    assert loaded[0]['category'] == '職稱'
    assert loaded[0]['contexts'] == contexts_10
    assert loaded[0]['review_action'] == 'modify'
    assert loaded[0]['review_reason'] == '統一職稱：科長 → 課長'
    assert loaded[0]['original_translation'] == '尹科長'

    assert loaded[1]['review_action'] == 'drop'
    assert loaded[1]['review_reason'] == '建議移除：一般名詞／非專有名詞'

    # Delete a term by replacing with the updated list
    db.save_glossary('u1', 'p1', [loaded[0]], replace=True, db_path=legacy_db)
    loaded_after = db.to_translator_glossary(db.get_glossary('u1', 'p1', db_path=legacy_db))
    assert len(loaded_after) == 1
    assert loaded_after[0]['src'] == '윤 과장'


def test_auto_recount_on_project_load_and_recount_endpoint(client_and_db, tmp_path):
    client, db_path, _ = client_and_db
    import db

    epub_path = tmp_path / 'sample.epub'
    _make_minimal_epub(epub_path, [
        '윤 과장은 WS 기업 회의실에 들어갔다.',
        '윤 과장은 서류를 넘겼다.',
        'WS 기업 본사 앞에는 사람들이 많았다.',
        '윤 과장은 다시 한 번 확인했다.',
    ])

    db.upsert_user('user_test_1', email='tester@example.com', display_name='Tester', db_path=db_path)
    proj = db.create_project(
        user_uid='user_test_1',
        filename='sample.epub',
        file_type='epub',
        status='uploaded',
        meta={'file_path': str(epub_path)},
        db_path=db_path,
    )
    # Seed legacy glossary entries all stuck at frequency=1 and empty contexts
    db.save_glossary(
        'user_test_1',
        proj['id'],
        [
            {'src': '윤 과장', 'dst': '尹課長', 'info': '職稱', 'frequency': 1, 'contexts': []},
            {'src': 'WS 기업', 'dst': 'WS企業', 'info': '組織', 'frequency': 1, 'contexts': []},
        ],
        replace=True,
        db_path=db_path,
    )

    resp = client.get(f"/api/projects/{proj['id']}", headers=_auth_headers())
    assert resp.status_code == 200
    data = resp.get_json()
    by_src = {g['src']: g for g in data['glossary']}
    assert by_src['윤 과장']['frequency'] == 3
    assert len(by_src['윤 과장']['contexts']) == 3
    assert by_src['WS 기업']['frequency'] == 2
    assert len(by_src['WS 기업']['contexts']) == 2

    # Explicit POST /api/glossary/recount also succeeds
    resp2 = client.post(
        '/api/glossary/recount',
        headers=_auth_headers(),
        json={'project_id': proj['id']},
    )
    assert resp2.status_code == 200
    d2 = resp2.get_json()
    assert d2['status'] == 'success'
    assert d2['count'] == 2


def test_review_prompt_moved_into_glossary_review_page(client_and_db):
    client, _, _ = client_and_db
    resp = client.get('/')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    review_start = html.index('id="page-glossary-review"')
    translate_start = html.index('id="page-translate"')
    settings_start = html.index('id="page-settings"')

    review_section = html[review_start:translate_start]
    settings_section = html[settings_start:]

    assert 'id="reviewPrompt"' in review_section
    assert 'id="reviewPrompt"' not in settings_section


def test_clustering_groups_related_titles_surnames_and_prefixes():
    from glossary_review_engine import cluster_glossary_terms

    # Interleave unrelated and related terms across positions far apart
    glossary = [
        {'src': '윤 과장', 'dst': '尹科長', 'info': '職稱'},      # idx 0
        {'src': '갤러리', 'dst': '畫廊', 'info': '場所'},         # idx 1
        {'src': 'WS 기업', 'dst': 'WS企業', 'info': '組織'},      # idx 2
        {'src': '마법검', 'dst': '魔法劍', 'info': '其他'},       # idx 3
        {'src': '우상희', 'dst': '禹相熙', 'info': '女性人名'},   # idx 4
        {'src': '드래곤', 'dst': '龍族', 'info': '組織'},         # idx 5
        {'src': '고대어', 'dst': '古代語', 'info': '其他'},       # idx 6
        {'src': '과장님', 'dst': '課長', 'info': '職稱'},         # idx 7 -> shares title 과장 with idx 0
        {'src': 'WS 본사', 'dst': 'WS 本社', 'info': '組織'},     # idx 8 -> shares prefix WS with idx 2
        {'src': '우 이사', 'dst': '禹理事', 'info': '人名'},      # idx 9 -> shares surname 우 with idx 4
    ]

    # Use small batch_size=4 so naive slicing [0..3],[4..7],[8..9] would separate pairs
    batches = cluster_glossary_terms(glossary, batch_size=4)

    def _batch_srcs(target_src):
        for b in batches:
            srcs = {t['src'] for _, t in b}
            if target_src in srcs:
                return srcs
        return set()

    assert {'윤 과장', '과장님'}.issubset(_batch_srcs('윤 과장'))
    assert {'WS 기업', 'WS 본사'}.issubset(_batch_srcs('WS 기업'))
    assert {'우상희', '우 이사'}.issubset(_batch_srcs('우상희'))
    assert all(len(b) <= 4 for b in batches)


def test_review_system_prompt_enforces_hk_written_traditional_chinese():
    from glossary_review_engine import GlossaryReviewEngine

    engine = GlossaryReviewEngine(client=None, model='test-model', output_language='traditional')
    sys_prompt = engine._build_system_prompt('traditional')
    user_prompt = engine._build_review_prompt(
        [{'src': '수능', 'dst': '高考', 'info': '其他', 'frequency': 2, 'contexts': ['수능 시험 날이었다.']}],
        novel_background='現代校園',
        round_num=1,
        output_language='traditional',
    )

    assert '繁體中文書面語' in sys_prompt
    assert '香港' in sys_prompt
    for forbidden in ('佢', '係', '啲', '唔', '嘅', '喺'):
        assert forbidden in sys_prompt
    assert '高考' in sys_prompt
    assert '單間套房' in sys_prompt
    assert 'contexts' in user_prompt


def test_structured_review_preserves_drop_items_and_reports_counts(client_and_db, monkeypatch):
    client, db_path, app_new = client_and_db
    import db

    db.upsert_user('user_test_1', email='tester@example.com', display_name='Tester', db_path=db_path)

    captured_payloads = []

    class FakeCompletions:
        def create(self, **kwargs):
            captured_payloads.append(kwargs)
            response_items = [
                {
                    'source': '노아',
                    'original_translation': '諾亞',
                    'translation': '諾亞',
                    'category': '男性人名',
                    'action': 'keep',
                    'reason': '',
                },
                {
                    'source': '사오정',
                    'original_translation': '沙五正',
                    'translation': '沙悟淨',
                    'category': '其他',
                    'action': 'modify',
                    'reason': '修正慣用語：沙五正 → 沙悟淨',
                },
                {
                    'source': '대리',
                    'original_translation': '代理',
                    'translation': '代理',
                    'category': '其他',
                    'action': 'drop',
                    'reason': '建議移除：一般名詞／非專有名詞',
                },
            ]
            msg = SimpleNamespace(content=json.dumps(response_items, ensure_ascii=False))
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    from routes import glossary_bp
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    monkeypatch.setattr(app_new, '_build_openai_client', lambda api_key, base_url: fake_client)
    monkeypatch.setattr(glossary_bp, '_build_openai_client', lambda api_key, base_url: fake_client)

    glossary_input = [
        {'src': '노아', 'dst': '諾亞', 'info': '男性人名', 'frequency': 12, 'contexts': ['노아가 웃었다.']},
        {'src': '사오정', 'dst': '沙五正', 'info': '人名', 'frequency': 3, 'contexts': ['사오정처럼 못 알아들었다.']},
        {'src': '대리', 'dst': '代理', 'info': '其他', 'frequency': 1, 'contexts': ['김 대리가 말했다.']},
    ]

    resp = client.post(
        '/api/review_glossary',
        headers={**_auth_headers(), 'X-User-API-Key': 'sk-test-123'},
        json={
            'glossary': glossary_input,
            'output_language': 'traditional',
            'novel_background': '現代職場小說',
        },
    )
    assert resp.status_code == 200
    task_id = resp.get_json()['task_id']

    # Poll until completed
    final_data = None
    for _ in range(40):
        prog = client.get(f'/api/progress/{task_id}', headers=_auth_headers()).get_json()
        if prog.get('status') in ('completed', 'error'):
            final_data = prog
            break
        time.sleep(0.05)

    assert final_data is not None
    assert final_data['status'] == 'completed'
    res = final_data['result']

    # All 3 terms must remain (never silently delete "drop" items!)
    assert res['kept_count'] == 1
    assert res['modified_count'] == 1
    assert res['drop_suggested_count'] == 1
    assert len(res['glossary']) == 3

    by_src = {t['src']: t for t in res['glossary']}
    assert by_src['노아']['review_action'] == 'keep'
    assert by_src['사오정']['dst'] == '沙悟淨'
    assert by_src['사오정']['review_action'] == 'modify'
    assert '沙悟淨' in by_src['사오정']['review_reason']
    assert by_src['대리']['review_action'] == 'drop'
    assert '建議移除' in by_src['대리']['review_reason']

    # Verify contexts were passed to LLM
    assert len(captured_payloads) == 1
    user_msg = captured_payloads[0]['messages'][1]['content']
    assert '사오정처럼 못 알아들었다.' in user_msg


def test_review_sibling_note_and_gender_correction(client_and_db, monkeypatch):
    client, db_path, app_new = client_and_db
    import db

    db.upsert_user('user_test_1', email='tester@example.com', display_name='Tester', db_path=db_path)

    class FakeSiblingCompletions:
        def create(self, **kwargs):
            response_items = [
                {
                    'source': '강현',
                    'original_translation': '姜賢',
                    'translation': '姜賢',
                    'category': '男性人名',
                    'sibling_note': '(有妹妹：姜潤)',
                    'action': 'keep',
                    'reason': '',
                },
                {
                    'source': '강윤',
                    'original_translation': '姜潤',
                    'translation': '姜潤',
                    'category': '女性人名',
                    'sibling_note': '姜賢的妹妹',
                    'action': 'modify',
                    'reason': '修正性別與手足關係：原文提及為姜賢的妹妹',
                },
                {
                    'source': '서준',
                    'original_translation': '徐俊',
                    'translation': '徐俊',
                    'category': '男性人名',
                    'sibling_note': '',
                    'action': 'keep',
                    'reason': '',
                },
            ]
            msg = SimpleNamespace(content=json.dumps(response_items, ensure_ascii=False))
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    from routes import glossary_bp
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeSiblingCompletions()))
    monkeypatch.setattr(app_new, '_build_openai_client', lambda api_key, base_url: fake_client)
    monkeypatch.setattr(glossary_bp, '_build_openai_client', lambda api_key, base_url: fake_client)

    resp = client.post(
        '/api/glossary-review-round1',
        headers={**_auth_headers(), 'X-User-API-Key': 'sk-test-123'},
        json={
            'glossary': [
                {'src': '강현', 'dst': '姜賢', 'info': '男性人名', 'contexts': ['강현은 여동생 강윤을 바라보았다.']},
                {'src': '강윤', 'dst': '姜潤', 'info': '男性人名', 'contexts': ['강윤은 강현의 여동생이었다.']},
                {'src': '서준', 'dst': '徐俊', 'info': '男性人名', 'contexts': ['서준이 웃으며 말했다.']},
            ],
            'output_language': 'traditional',
        },
    )
    assert resp.status_code == 200
    data = resp.get_json()
    by_src = {t['src']: t for t in data['reviewed_glossary']}

    # Outer parentheses stripped, raw source left intact
    assert by_src['강현']['src'] == '강현'
    assert by_src['강현']['sibling_note'] == '有妹妹：姜潤'
    assert by_src['강현']['category'] == '男性人名'

    # Wrong gender corrected from 男性人名 -> 女性人名
    assert by_src['강윤']['src'] == '강윤'
    assert by_src['강윤']['category'] == '女性人名'
    assert by_src['강윤']['sibling_note'] == '姜賢的妹妹'
    assert by_src['강윤']['review_action'] == 'modify'
    assert '姜賢的妹妹' in by_src['강윤']['review_reason']

    assert by_src['서준']['sibling_note'] == ''


def test_sqlite_persists_sibling_note_roundtrip(tmp_path):
    import db

    test_db = str(tmp_path / 'sibling_roundtrip.db')
    db.init_db(test_db)
    db.upsert_user('u_sib', email='sib@example.com', display_name='Sib', db_path=test_db)
    db.create_project(
        user_uid='u_sib',
        filename='sib.epub',
        file_type='epub',
        project_id='proj_sib',
        db_path=test_db,
    )

    db.save_glossary(
        'u_sib',
        'proj_sib',
        [
            {'src': '강현', 'dst': '姜賢', 'info': '男性人名', 'sibling_note': '有妹妹：姜潤'},
            {'src': '강윤', 'dst': '姜潤', 'info': '女性人名', 'sibling_note': '（姜賢的妹妹）'},
            {'src': '노아', 'dst': '諾亞', 'info': '男性人名'},
        ],
        replace=True,
        db_path=test_db,
    )

    loaded = db.to_translator_glossary(db.get_glossary('u_sib', 'proj_sib', db_path=test_db))
    by_src = {t['src']: t for t in loaded}
    assert by_src['강현']['sibling_note'] == '有妹妹：姜潤'
    assert by_src['강윤']['sibling_note'] == '姜賢的妹妹'
    assert by_src['노아']['sibling_note'] == ''


def test_stage4_translator_injects_sibling_note_inline_with_parens():
    from quality.smart_translator import SmartTranslator

    translator = SmartTranslator(
        client=SimpleNamespace(),
        model='deepseek-chat',
        glossary_dict={'강현': '姜賢', '서준': '徐俊'},
        sibling_notes={'강현': '有妹妹：姜潤', '서준': ''},
    )
    prompt = translator._build_prompt(
        chunk=[{'index': 0, 'text': '강현과 서준이 걸어갔다.'}],
        context=[],
    )
    assert '姜賢(有妹妹：姜潤)' in prompt
    assert '- 서준 -> 徐俊\n' in prompt
    assert '徐俊()' not in prompt


def test_zh_hk_vs_zh_tw_prompts_and_conversion_and_legacy_fallback():
    from language.traditional_converter import (
        normalize_output_language,
        unified_to_traditional,
    )
    from glossary_review_engine import GlossaryReviewEngine
    from glossary_extractor_llm import GlossaryExtractor
    from glossary.name_unifier import _build_unify_system_prompt
    from quality.smart_translator import get_stage3_system_prompt

    assert normalize_output_language('traditional') == 'zh-HK'
    assert normalize_output_language('') == 'zh-HK'
    assert normalize_output_language('traditional_hk') == 'zh-HK'
    assert normalize_output_language('zh-HK') == 'zh-HK'
    assert normalize_output_language('zh-TW') == 'zh-TW'
    assert normalize_output_language('traditional_tw') == 'zh-TW'
    assert normalize_output_language('simplified') == 'simplified'

    assert unified_to_traditional('軟體和網路', target_lang='zh-HK') == '軟件和網絡'
    assert unified_to_traditional('軟件和網絡', target_lang='zh-TW') == '軟體和網路'

    rev_hk = GlossaryReviewEngine(client=None, model='m', output_language='traditional')._build_system_prompt()
    rev_tw = GlossaryReviewEngine(client=None, model='m', output_language='zh-TW')._build_system_prompt()
    assert '香港' in rev_hk
    assert '台灣' in rev_tw

    ext_tw = GlossaryExtractor.__new__(GlossaryExtractor).build_extract_prompt(
        '민수는 학교에 갔다.', custom_prompt='', output_language='zh-TW'
    )
    assert '台灣' in ext_tw
    assert '繁體中文（台灣）' in ext_tw

    assert '台灣' in _build_unify_system_prompt('zh-TW')
    assert '香港' in _build_unify_system_prompt('traditional')
    assert '台灣' in get_stage3_system_prompt('zh-TW')
    assert '香港' in get_stage3_system_prompt('traditional')


def test_custom_concurrency_and_batch_size_on_extract_review_and_unify_routes(client_and_db, tmp_path, monkeypatch):
    client, db_path, app_new = client_and_db
    import db

    db.upsert_user('user_test_1', email='tester@example.com', display_name='Tester', db_path=db_path)

    src_file = tmp_path / 'concurrency_book.txt'
    src_file.write_text(
        '\n\n'.join([f'제{i}장. 김도현과 우상희가 서울역에서 만났다.' for i in range(1, 30)]),
        encoding='utf-8',
    )

    recorded_extract_calls = []

    class FakeExtractCompletions:
        def create(self, **kwargs):
            recorded_extract_calls.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps([
                    {'src': '김도현', 'dst': '金道賢', 'info': '男性人名'},
                ], ensure_ascii=False)))]
            )

    class FakeExtractClient:
        def __init__(self, **_kwargs):
            self.chat = SimpleNamespace(completions=FakeExtractCompletions())

    monkeypatch.setattr('openai.OpenAI', FakeExtractClient)

    ext_res = client.post(
        '/api/extract_glossary',
        headers={**_auth_headers(), 'X-User-API-Key': 'sk-test-extract'},
        json={
            'task_id': 'ext_cfg_test',
            'files': [str(src_file)],
            'base_url': 'https://api.deepseek.com',
            'model': 'deepseek-chat',
            'concurrency': 3,
            'batch_size': 300,
            'output_language': 'zh-TW',
        },
    )
    assert ext_res.status_code == 200

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        t = app_new.tasks.get('ext_cfg_test')
        if t and t.get('status') in ('completed', 'error'):
            break
        time.sleep(0.02)
    ext_task = app_new.tasks['ext_cfg_test']
    assert ext_task['status'] == 'completed'
    assert ext_task['params']['concurrency'] == 3
    assert ext_task['params']['batch_size'] == 300
    assert ext_task['params']['output_language'] == 'zh-TW'
    assert len(recorded_extract_calls) >= 2

    # Review route with custom concurrency=3, batch_size=2, output_language=zh-TW
    rev_calls = []

    class FakeReviewCompletions:
        def create(self, **kwargs):
            rev_calls.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps([
                    {'source': '김도현', 'translation': '金道賢', 'category': '男性人名', 'action': 'keep', 'reason': ''}
                ], ensure_ascii=False)))]
            )

    class FakeReviewClient:
        def __init__(self, **_kwargs):
            self.base_url = 'https://api.deepseek.com'
            self.chat = SimpleNamespace(completions=FakeReviewCompletions())

    monkeypatch.setattr('openai.OpenAI', FakeReviewClient)

    glossary_payload = [{'src': f'용어{i}', 'dst': f'詞{i}', 'info': '專有名詞', 'frequency': 2} for i in range(6)]
    rev_res = client.post(
        '/api/review_glossary',
        headers={**_auth_headers(), 'X-User-API-Key': 'sk-test-review'},
        json={
            'task_id': 'rev_cfg_test',
            'glossary': glossary_payload,
            'base_url': 'https://api.deepseek.com',
            'model': 'deepseek-chat',
            'concurrency': 3,
            'batch_size': 2,
            'output_language': 'zh-TW',
        },
    )
    assert rev_res.status_code == 200
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        t = app_new.tasks.get('rev_cfg_test')
        if t and t.get('status') in ('completed', 'error'):
            break
        time.sleep(0.02)
    rev_task = app_new.tasks['rev_cfg_test']
    assert rev_task['status'] == 'completed'
    assert rev_task['params']['concurrency'] == 3
    assert rev_task['params']['batch_size'] == 2
    assert rev_task['params']['output_language'] == 'zh-TW'
    assert len(rev_calls) >= 3

    # Unify-names route honors custom batch_size (chunk_size) -> splits 2 clusters into 2 calls when batch_size=1
    unify_calls = []

    class FakeUnifyCompletions:
        def create(self, **kwargs):
            unify_calls.append(kwargs)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"proposals": []}'))])

    class FakeUnifyClient:
        def __init__(self, **_kwargs):
            self.base_url = 'https://api.deepseek.com'
            self.chat = SimpleNamespace(completions=FakeUnifyCompletions())

    monkeypatch.setattr('openai.OpenAI', FakeUnifyClient)
    unify_glossary = [
        {'src': '이강현', 'dst': '李姜賢', 'info': '男性人名'},
        {'src': '강현', 'dst': '強賢', 'info': '男性人名'},
        {'src': 'WS 기업', 'dst': 'WS企業', 'info': '組織'},
        {'src': 'WS 본사', 'dst': 'WS 本社', 'info': '組織'},
    ]
    unify_res = client.post(
        '/api/glossary/unify-names',
        headers={**_auth_headers(), 'X-User-API-Key': 'sk-test-unify'},
        json={
            'glossary': unify_glossary,
            'base_url': 'https://api.deepseek.com',
            'model': 'deepseek-chat',
            'batch_size': 1,
            'concurrency': 2,
            'output_language': 'zh-TW',
        },
    )
    assert unify_res.status_code == 200
    assert unify_res.get_json()['success'] is True
    assert len(unify_calls) >= 2


def test_review_batch_retries_truncated_json_tiers_and_round2_entities(monkeypatch):
    from glossary_review_engine import GlossaryReviewEngine

    # 1. Layer-3 truncated JSON array repair
    engine_parse = GlossaryReviewEngine(client=None, model='m')
    truncated = '```json\n[{"source": "김도현", "translation": "金道賢", "action": "keep", "reason": ""}, {"source": "우상희", "translation": "禹相熙", "action": "mod'
    recovered = engine_parse._parse_ai_response(truncated)
    assert len(recovered) == 1
    assert recovered[0]['source'] == '김도현'

    # 2. S / A / C tier tagging in _build_review_prompt
    prompt = engine_parse._build_review_prompt(
        [
            {'src': '태풍그룹', 'dst': '泰風集團', 'info': '組織', 'frequency': 2},
            {'src': '김도현', 'dst': '金道賢', 'info': '男性人名', 'frequency': 8},
            {'src': '단역', 'dst': '龍套', 'info': '其他', 'frequency': 1},
        ],
        novel_background='故事圍繞 태풍그룹 展開。',
        round_num=1,
    )
    assert '"tier": "S"' in prompt
    assert '"tier": "A"' in prompt
    assert '"tier": "C"' in prompt
    assert '權重等級' in prompt

    # 3. _review_batch retries transient 429/timeout and succeeds on 3rd attempt
    monkeypatch.setattr('glossary_review_engine.time.sleep', lambda _s: None)
    attempts = {'n': 0}

    class RetryCompletions:
        def create(self, **_kwargs):
            attempts['n'] += 1
            if attempts['n'] == 1:
                err = RuntimeError('HTTP 429 rate limit')
                err.status_code = 429
                raise err
            if attempts['n'] == 2:
                raise TimeoutError('request timed out')
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps([
                    {'source': '김도현', 'translation': '金道賢', 'category': '男性人名', 'action': 'keep', 'reason': ''}
                ], ensure_ascii=False)))]
            )

    retry_client = SimpleNamespace(base_url='https://api.deepseek.com', chat=SimpleNamespace(completions=RetryCompletions()))
    engine_retry = GlossaryReviewEngine(client=retry_client, model='deepseek-chat', output_language='zh-TW')
    res = engine_retry._review_batch([{'src': '김도현', 'dst': '金道賢', 'info': '男性人名'}], 'bg', round_num=1)
    assert attempts['n'] == 3
    assert len(res) == 1
    assert res[0]['translation'] == '金道賢'

    # 4. second_round_review passes output_language, covers orgs/places/characters, and updates checkpoint_out
    r2_calls = []

    class Round2Completions:
        def create(self, **kwargs):
            r2_calls.append(kwargs)
            user_msg = kwargs['messages'][1]['content']
            out = []
            if '태풍그룹' in user_msg:
                out.append({'source': '태풍그룹', 'original_translation': '泰風集團', 'translation': '太風集團', 'category': '組織', 'action': 'modify', 'reason': '統一組織譯名'})
            if '김도현' in user_msg:
                out.append({'source': '김도현', 'original_translation': '金道賢', 'translation': '金道賢', 'category': '男性人名', 'action': 'keep', 'reason': ''})
            if '서초역' in user_msg:
                out.append({'source': '서초역', 'original_translation': '瑞草站', 'translation': '瑞草站', 'category': '場所', 'action': 'keep', 'reason': ''})
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(out, ensure_ascii=False)))])

    r2_client = SimpleNamespace(base_url='https://api.deepseek.com', chat=SimpleNamespace(completions=Round2Completions()))
    engine_r2 = GlossaryReviewEngine(client=r2_client, model='deepseek-chat', output_language='zh-TW')
    ckpt = {}
    final_gloss, mods = engine_r2.second_round_review(
        [
            {'src': '김도현', 'dst': '金道賢', 'info': '男性人名'},
            {'src': '태풍그룹', 'dst': '泰風集團', 'info': '組織'},
            {'src': '서초역', 'dst': '瑞草站', 'info': '場所'},
            {'src': '사과', 'dst': '蘋果', 'info': '其他'},
        ],
        novel_background='bg',
        checkpoint_out=ckpt,
        batch_size=1,
        concurrency=2,
    )
    assert len(r2_calls) == 3  # Character + Org + Place all reviewed, '其他' skipped
    assert all('台灣' in call['messages'][0]['content'] for call in r2_calls)
    assert ckpt['total'] == 3
    assert len(ckpt['reviewed_indices']) == 3
    assert len(mods) == 1 and mods[0]['src'] == '태풍그룹'
    by_src = {t['src']: t for t in final_gloss}
    assert by_src['태풍그룹']['dst'] == '太風集團'
    assert by_src['사과']['dst'] == '蘋果'


def test_extract_and_review_failure_logs_and_selective_retry(monkeypatch):
    from types import SimpleNamespace
    from glossary_extractor_llm import GlossaryExtractor
    from glossary_review_engine import GlossaryReviewEngine

    monkeypatch.setattr('glossary_extractor_llm.time.sleep', lambda _s: None)
    # 1. Stage 02 extract tracks failed chunk errors & skips completed chunks on retry
    extract_calls = []

    class ExtractCompletions:
        def __init__(self, fail_second=True):
            self.fail_second = fail_second

        def create(self, **kwargs):
            prompt = kwargs['messages'][-1]['content']
            extract_calls.append(prompt)
            if self.fail_second and 'FAIL_CHUNK' in prompt:
                raise RuntimeError('HTTP 429 rate limit exceeded')
            term = '강태호' if '강태호' in prompt else '백련문'
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps([
                    {'src': term, 'dst': '姜泰浩' if term == '강태호' else '白蓮門', 'info': '人名', 'contexts': [term]}
                ], ensure_ascii=False)))]
            )

    ext = GlossaryExtractor(api_key='sk-test', base_url='https://api.deepseek.com', model='deepseek-chat')
    ext.client = SimpleNamespace(chat=SimpleNamespace(completions=ExtractCompletions(fail_second=True)))
    ckpt_ext = {}
    prog_events = []
    ext.extract_from_text_chunks(
        ['강태호 등장', 'FAIL_CHUNK 백련문 등장'],
        callback=prog_events.append,
        checkpoint_out=ckpt_ext,
        concurrency=1,
    )
    assert ckpt_ext['completed_indices'] == [0]
    assert ckpt_ext['failed_indices'] == [1]
    assert '429' in ckpt_ext['failed_errors']['1']
    assert any(ev.get('failed') == 1 and ev.get('error_logs') for ev in prog_events)

    # Retry only chunk 1
    extract_calls.clear()
    ext.client = SimpleNamespace(chat=SimpleNamespace(completions=ExtractCompletions(fail_second=False)))
    res_retry = ext.extract_from_text_chunks(
        ['강태호 등장', 'FAIL_CHUNK 백련문 등장'],
        skip_indices=ckpt_ext['completed_indices'],
        initial_candidates=ckpt_ext['raw_candidates'],
        checkpoint_out=ckpt_ext,
        concurrency=1,
    )
    assert len(extract_calls) == 1
    assert 'FAIL_CHUNK' in extract_calls[0]
    assert ckpt_ext['failed_indices'] == []
    assert {t['src'] for t in res_retry} == {'강태호', '백련문'}

    # 2. Stage 03 review keeps failed terms out of reviewed_indices and logs reasons
    monkeypatch.setattr('glossary_review_engine.time.sleep', lambda _s: None)
    review_calls = []

    class ReviewCompletions:
        def __init__(self, fail_second=True):
            self.fail_second = fail_second

        def create(self, **kwargs):
            user_msg = kwargs['messages'][1]['content']
            review_calls.append(user_msg)
            if self.fail_second and '실패용어' in user_msg:
                raise RuntimeError('HTTP 502 bad gateway')
            src = '성공용어' if '성공용어' in user_msg else '실패용어'
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps([
                    {'source': src, 'translation': f'{src}譯', 'action': 'modify', 'reason': 'ok'}
                ], ensure_ascii=False)))]
            )

    eng = GlossaryReviewEngine(
        client=SimpleNamespace(base_url='https://api.deepseek.com', chat=SimpleNamespace(completions=ReviewCompletions(fail_second=True))),
        model='deepseek-chat',
    )
    ckpt_rev = {}
    rev_events = []
    terms = [{'src': '성공용어', 'dst': '成功用語'}, {'src': '실패용어', 'dst': '失敗用語'}]
    eng.first_round_review(terms, 'bg', callback=rev_events.append, checkpoint_out=ckpt_rev, batch_size=1, concurrency=1)
    assert ckpt_rev['reviewed_indices'] == [0]
    assert ckpt_rev['failed_indices'] == [1]
    assert '502' in ckpt_rev['failed_errors']['1']['reason']
    assert rev_events[-1]['failed'] == 1
    assert rev_events[-1]['error_logs'][0]['label'] == '실패용어'

    # Retry only failed index 1
    review_calls.clear()
    eng.client = SimpleNamespace(base_url='https://api.deepseek.com', chat=SimpleNamespace(completions=ReviewCompletions(fail_second=False)))
    final_rev, _ = eng.first_round_review(
        terms,
        'bg',
        skip_indices=ckpt_rev['reviewed_indices'],
        initial_reviewed=ckpt_rev['reviewed_terms'],
        initial_modifications=ckpt_rev['modifications'],
        checkpoint_out=ckpt_rev,
        batch_size=1,
        concurrency=1,
    )
    assert len(review_calls) == 1
    assert '실패용어' in review_calls[0]
    assert ckpt_rev['failed_indices'] == []
    assert any(t['src'] == '실패용어' and t['dst'] == '실패용어譯' for t in final_rev)


def test_multi_meaning_slash_glossary_across_extract_review_and_translate():
    from types import SimpleNamespace
    from glossary.glossary_extractor_llm import GlossaryExtractor
    from glossary.glossary_review_engine import GlossaryReviewEngine
    from quality.epub_quality_report import evaluate_translation_quality
    from quality.quality_checker import ReviewItem, gate_proposal, parse_review_reply
    from quality.smart_translator import SmartTranslator

    # 1. Extraction prompt & normalization converge ALL categories to a single unified translation (no '/')
    extractor = GlossaryExtractor(api_key='sk-test', model='deepseek-chat')
    ex_prompt = extractor.build_extract_prompt('사내에서 그 사내를 만났다.')
    assert '單一' in ex_prompt

    merged = extractor._normalize_candidates([
        {'src': '사내', 'dst': '男子', 'info': '其他'},
        {'src': '사내', 'dst': '男子', 'info': '其他'},
        {'src': '사내', 'dst': '公司內部', 'info': '其他'},
        {'src': '노아', 'dst': '諾亞', 'info': '男性人名'},
        {'src': '노아', 'dst': '諾阿', 'info': '男性人名'},
    ])
    by_src = {m['src']: m['dst'] for m in merged}
    assert by_src['사내'] == '男子'
    assert '/' not in by_src['사내']
    assert by_src['노아'] == '諾亞'

    # 2. Glossary Review prompt enforces single unified translation across all categories
    eng = GlossaryReviewEngine(client=SimpleNamespace(), model='deepseek-chat')
    rev_prompt = eng._build_review_prompt([{'src': '사내', 'dst': '男子/公司內部', 'category': '其他', 'frequency': 5}], '', round_num=1)
    assert '單一譯名' in rev_prompt

    # 3. SmartTranslator dynamically injects '/' selection rule when matched term contains '/'
    translator = SmartTranslator(
        client=SimpleNamespace(),
        model='deepseek-chat',
        glossary_dict={'사내': '男子/公司內部', '노아': '諾亞'},
    )
    slash_prompt = translator._build_prompt([{'index': 0, 'text': '사내 이야기'}], [])
    assert "separated by '/'" in slash_prompt and '男子/公司內部' in slash_prompt

    single_prompt = translator._build_prompt([{'index': 0, 'text': '노아 이야기'}], [])
    assert "separated by '/'" not in single_prompt

    # 4. Proofreading & AI review gate accept either option from '/' glossary term
    ev = evaluate_translation_quality('그 사내가 왔다.', '那個男子來了。', glossary=[{'src': '사내', 'dst': '男子/公司內部'}])
    assert 'glossary' not in ev['issue_types']

    prop = parse_review_reply(
        '{"id": "0", "dst": "那位公司內部的人來了。", "issue": "other", "reason": "語境為公司內部"}',
        items_by_id={'0': '那個男子來了。'},
    )[0]
    gated = gate_proposal(prop, ReviewItem('0', '그 사내가 왔다.', '那個男子來了。'), glossary=[{'src': '사내', 'dst': '男子/公司內部'}])
    assert gated['accepted'] is True


def test_append_volume_to_series_and_inherit_glossary(client_and_db):
    import db

    client, db_path, _ = client_and_db
    uid = 'user_test_1'
    db.upsert_user(uid, email='tester@example.com', db_path=db_path)

    db.create_project(uid, 'novel_vol1.epub', 'epub', status='completed', project_id='proj_v1', meta={'series_id': 'ser_1', 'series_title': '測試小說 (1～2卷)', 'volume_index': 1}, db_path=db_path)
    db.create_project(uid, 'novel_vol2.epub', 'epub', status='completed', project_id='proj_v2', meta={'series_id': 'ser_1', 'series_title': '測試小說 (1～2卷)', 'volume_index': 2}, db_path=db_path)
    db.create_project(uid, 'novel_vol3.epub', 'epub', status='uploaded', project_id='proj_v3', meta={}, db_path=db_path)
    db.create_project(uid, 'novel_vol4.epub', 'epub', status='uploaded', project_id='proj_v4', meta={}, db_path=db_path)

    v1_glossary = [
        {'src': '노아', 'dst': '諾亞', 'category': '男性人名', 'sibling_note': '有妹妹：莉雅', 'review_action': 'keep'},
        {'src': '리나', 'dst': '莉娜', 'category': '女性人名', 'review_action': 'modify'},
        {'src': '잡음', 'dst': '雜音', 'category': '其他', 'review_action': 'drop'},
    ]
    db.save_glossary(uid, 'proj_v1', v1_glossary, replace=True, db_path=db_path)
    db.save_glossary(uid, 'proj_v2', v1_glossary, replace=True, db_path=db_path)
    # Give standalone v3 a conflicting raw term to confirm existing series wins on append
    db.save_glossary(uid, 'proj_v3', [
        {'src': '노아', 'dst': '諾阿', 'category': '人名'},
        {'src': '카인', 'dst': '凱因', 'category': '男性人名'},
    ], replace=True, db_path=db_path)

    # 1. GET /api/projects includes glossary_count
    list_resp = client.get('/api/projects', headers=_auth_headers())
    assert list_resp.status_code == 200
    by_pid = {p['id']: p for p in list_resp.get_json()['projects']}
    assert by_pid['proj_v1']['glossary_count'] == 3
    assert by_pid['proj_v4']['glossary_count'] == 0

    # 2. Inherit glossary into standalone v4 from series
    inh_resp = client.post(
        '/api/projects/proj_v4/inherit-glossary',
        json={'source_series_id': 'ser_1', 'recount': False},
        headers=_auth_headers(),
    )
    assert inh_resp.status_code == 200
    inh_data = inh_resp.get_json()
    assert inh_data['inherited_count'] == 2  # excludes 'drop'
    inh_by_src = {t['src']: t for t in inh_data['glossary']}
    assert inh_by_src['노아']['dst'] == '諾亞'
    assert inh_by_src['노아']['approved'] is True
    assert inh_by_src['노아']['sibling_note'] == '有妹妹：莉雅'
    assert '잡음' not in inh_by_src

    # 3. Append single standalone v3 to existing series ser_1
    grp_resp = client.post(
        '/api/projects/group',
        json={'append_to_series_id': 'ser_1', 'project_ids': ['proj_v3'], 'sync_glossary': True},
        headers=_auth_headers(),
    )
    assert grp_resp.status_code == 200
    grp_data = grp_resp.get_json()
    assert grp_data['project_ids'] == ['proj_v1', 'proj_v2', 'proj_v3']
    assert grp_data['added_project_ids'] == ['proj_v3']

    v3_proj = db.get_project('proj_v3', user_uid=uid, db_path=db_path)
    assert v3_proj['meta']['series_id'] == 'ser_1'
    assert v3_proj['meta']['volume_index'] == 3

    v3_glossary = {t['src']: t for t in db.to_translator_glossary(db.get_glossary(uid, 'proj_v3', db_path=db_path))}
    assert v3_glossary['노아']['dst'] == '諾亞'  # Vol 1 preserved, not overwritten by '諾阿'
    assert v3_glossary['노아']['approved'] is True
    assert v3_glossary['카인']['dst'] == '凱因'


def test_incremental_glossary_extract_preserves_locked_terms():
    from glossary.glossary_extractor_llm import GlossaryExtractor

    extractor = GlossaryExtractor(api_key='sk-test', model='deepseek-chat')
    captured_prompts = []

    def fake_create(**kwargs):
        captured_prompts.append(kwargs['messages'][-1]['content'])
        # LLM erroneously tries to rename '노아' to '諾阿' while extracting new '에단'
        payload = json.dumps([
            {'src': '노아', 'dst': '諾阿', 'info': '男性人名'},
            {'src': '에단', 'dst': '伊森', 'info': '男性人名'},
        ], ensure_ascii=False)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=payload))])

    extractor.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))

    existing = [
        {'src': '노아', 'dst': '諾亞', 'category': '男性人名', 'info': '男性人名', 'sibling_note': '有妹妹：莉雅'},
        {'src': '사라진인물', 'dst': '舊角色', 'category': '女性人名', 'info': '女性人名'},
    ]
    out = extractor.extract_from_text_chunks(
        ['제2권에서 노아와 에단이 만났다. 에단은 웃었다.'],
        output_language='zh-HK',
        existing_glossary=existing,
        incremental=True,
    )

    assert len(captured_prompts) == 1
    assert '노아→諾亞' in captured_prompts[0]
    by_src = {t['src']: t for t in out}
    # Existing terms preserved even if absent from Vol 2 or if LLM returned another translation
    assert by_src['노아']['dst'] == '諾亞'
    assert by_src['노아']['sibling_note'] == '有妹妹：莉雅'
    assert by_src['노아']['approved'] is True
    assert by_src['노아']['is_new'] is False
    assert by_src['사라진인물']['dst'] == '舊角色'
    assert by_src['사라진인물']['frequency'] == 0
    assert by_src['에단']['dst'] == '伊森'
    assert by_src['에단']['is_new'] is True
    assert by_src['에단']['approved'] is False


def test_review_only_new_terms_skips_inherited_locked_entries(client_and_db, monkeypatch):
    import db
    from routes import glossary_bp

    client, db_path, app_new = client_and_db
    uid = 'user_test_1'
    db.upsert_user(uid, email='tester@example.com', db_path=db_path)
    db.create_project(uid, 'vol2.epub', 'epub', status='uploaded', project_id='proj_only_new', meta={}, db_path=db_path)

    sent_prompts = []

    class FakeClient:
        def __init__(self, *a, **kw):
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create)
            )

        def _create(self, **kwargs):
            sent_prompts.append(kwargs['messages'][-1]['content'])
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps([
                                {
                                    'source': '에단',
                                    'original_translation': '伊丹',
                                    'translation': '伊森',
                                    'action': 'modify',
                                    'reason': '常見男名優化',
                                    'category': '男性人名',
                                }
                            ], ensure_ascii=False)
                        )
                    )
                ]
            )

    monkeypatch.setattr(glossary_bp, '_build_openai_client', lambda api_key, base_url: FakeClient())
    monkeypatch.setattr(glossary_bp, '_resolve_llm_config', lambda data, user_uid=None, role='review': ('sk-fake', 'https://api.deepseek.com', 'deepseek-chat'))

    mixed_glossary = [
        {'src': '노아', 'dst': '諾亞', 'info': '男性人名', 'category': '男性人名', 'sibling_note': '鎖定註記', 'approved': True, 'is_new': False},
        {'src': '에단', 'dst': '伊丹', 'info': '男性人名', 'category': '男性人名', 'approved': False, 'is_new': True},
    ]

    resp = client.post(
        '/api/review_glossary',
        json={
            'project_id': 'proj_only_new',
            'glossary': mixed_glossary,
            'only_new': True,
            'batch_size': 10,
            'concurrency': 1,
        },
        headers=_auth_headers(),
    )
    assert resp.status_code == 200
    task_id = resp.get_json()['task_id']

    for _ in range(40):
        st = client.get(f'/api/progress/{task_id}', headers=_auth_headers()).get_json()
        if st.get('status') in ('completed', 'error'):
            break
        time.sleep(0.05)

    assert st['status'] == 'completed'
    # Only the new term batch should have been reviewed by LLM
    assert len(sent_prompts) == 1
    assert '에단' in sent_prompts[0]
    by_src = {t['src']: t for t in st['result']['glossary']}
    assert by_src['노아']['dst'] == '諾亞'
    assert by_src['노아']['approved'] is True
    assert by_src['노아']['sibling_note'] == '鎖定註記'
    assert by_src['에단']['dst'] == '伊森'


def test_build_locked_reference_context_surfaces_similar_fullname_beyond_general_cap():
    from routes.glossary_bp import _build_locked_reference_context

    # Place 150 unrelated locked items BEFORE 김도현 so a naive [:120] slice would miss it
    glossary = [
        {'src': f'용어{i}', 'dst': f'詞條{i}', 'info': '其他', 'approved': True, 'is_new': False}
        for i in range(150)
    ]
    glossary.append({'src': '김도현', 'dst': '金道賢', 'info': '男性人名', 'approved': True, 'is_new': False})
    glossary.append({'src': '하급 포션', 'dst': '初級藥水', 'info': '道具', 'approved': True, 'is_new': False})
    glossary.append({'src': '아르카디아 제국', 'dst': '阿爾卡迪亞帝國', 'info': '地名', 'approved': True, 'is_new': False})
    glossary.append({'src': '드래곤 길드', 'dst': '龍之公會', 'info': '組織', 'approved': True, 'is_new': False})
    glossary.append({'src': '도현', 'dst': '道憲', 'info': '男性人名', 'approved': False, 'is_new': True})
    glossary.append({'src': '상급 포션', 'dst': '高級藥劑', 'info': '道具', 'approved': False, 'is_new': True})
    glossary.append({'src': '아르카디아 성', 'dst': '阿卡迪亞城', 'info': '地名', 'approved': False, 'is_new': True})
    glossary.append({'src': '드래곤 마법탑', 'dst': '德拉貢魔法塔', 'info': '組織', 'approved': False, 'is_new': True})

    locked_set = set(range(154))
    ctx = _build_locked_reference_context(glossary, locked_set, max_general_refs=120)
    assert '도현' in ctx and '김도현→金道賢' in ctx
    assert '상급 포션' in ctx and '하급 포션→初級藥水' in ctx
    assert '아르카디아 성' in ctx and '아르카디아 제국→阿爾卡迪亞帝國' in ctx
    assert '드래곤 마법탑' in ctx and '드래곤 길드→龍之公會' in ctx
    assert '高度相似' in ctx


def test_glossary_extract_and_review_token_optimizations():
    from glossary.glossary_extractor_llm import GlossaryExtractor
    from glossary.glossary_review_engine import GlossaryReviewEngine

    # 1. Stage 02 extract sends identical static system prompt across batches (Context Cache)
    ext_messages = []

    def fake_extract_create(**kwargs):
        ext_messages.append(kwargs['messages'])
        usr = kwargs['messages'][-1]['content']
        term = '노아' if '노아' in usr else '소피아'
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps([
                {'src': term, 'dst': '諾亞' if term == '노아' else '索菲亞', 'info': '人名'}
            ], ensure_ascii=False)))]
        )

    ext = GlossaryExtractor(api_key='sk-test', model='deepseek-chat', custom_prompt='保持奇幻風格')
    ext.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_extract_create)))
    ext.extract_from_text_chunks(['노아 등장', '소피아 등장'], output_language='zh-HK')
    assert len(ext_messages) == 2
    assert ext_messages[0][0]['role'] == 'system'
    assert ext_messages[0][0]['content'] == ext_messages[1][0]['content']
    assert '強制輸出協議' in ext_messages[0][0]['content']
    assert '強制輸出協議' not in ext_messages[0][1]['content']

    # 2. Stage 03 review puts static rules in system, trims contexts<=5, drops indent=2, and accepts sparse keep-omitted / [] output
    rev_messages = []

    def fake_review_create(**kwargs):
        rev_messages.append(kwargs['messages'])
        usr = kwargs['messages'][-1]['content']
        if '사오정' in usr:
            # Sparse output: omit '노아' (keep) and only return modified '사오정'
            content = json.dumps([{
                'source': '사오정',
                'translation': '沙悟淨',
                'category': '男性人名',
                'action': 'modify',
                'reason': '慣用語修正',
            }], ensure_ascii=False)
        else:
            # All-keep batch returns literal []
            content = '[]'
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    rev_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_review_create)))
    eng = GlossaryReviewEngine(client=rev_client, model='deepseek-chat', output_language='zh-HK')

    many_contexts = [f'語境句子 {i}' for i in range(12)]
    prompt = eng._build_review_user_prompt(
        [{'src': '노아', 'dst': '諾亞', 'info': '男性人名', 'frequency': 10, 'contexts': many_contexts}],
        novel_background='',
        round_num=1,
    )
    assert '\n  {' not in prompt  # compact JSON, no indent=2
    assert '語境句子 9' in prompt and '語境句子 10' not in prompt  # keeps 10 representative contexts
    assert '本地化規範' not in prompt  # moved into static system prompt

    terms = [
        {'src': '노아', 'dst': '諾亞', 'info': '男性人名', 'frequency': 10, 'contexts': many_contexts},
        {'src': '사오정', 'dst': '沙五正', 'info': '男性人名', 'frequency': 3, 'contexts': ['사오정처럼 굴지 마.']},
        {'src': '단역1', 'dst': '配角一', 'info': '其他', 'frequency': 1, 'contexts': ['단역1']},
    ]
    reviewed, mods = eng.first_round_review(terms, '', batch_size=2, concurrency=1)
    assert len(rev_messages) == 2
    assert rev_messages[0][0]['content'] == rev_messages[1][0]['content']  # identical system prompt for cache
    by_src = {t['src']: t for t in reviewed}
    assert by_src['노아']['dst'] == '諾亞' and by_src['노아']['review_action'] == 'keep'
    assert by_src['사오정']['dst'] == '沙悟淨' and by_src['사오정']['review_action'] == 'modify'
    assert by_src['단역1']['dst'] == '配角一' and by_src['단역1']['review_action'] == 'keep'
    assert len(mods) == 1


def test_review_glossary_auto_unifies_related_names_and_preserves_locked(client_and_db, monkeypatch):
    import db
    from routes import glossary_bp

    client, db_path, _ = client_and_db
    uid = 'user_test_1'
    db.upsert_user(uid, email='tester@example.com', db_path=db_path)
    db.create_project(uid, 'auto_unify.epub', 'epub', status='uploaded', project_id='proj_auto_unify', meta={}, db_path=db_path)

    call_stages = []

    class FakeClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            user_msg = kwargs['messages'][-1]['content']
            if '候選關聯詞群' in user_msg:
                call_stages.append('unify')
                content = json.dumps({
                    'proposals': [
                        {
                            'cluster_id': 1,
                            'source': '도현',
                            'current_translation': '道憲',
                            'suggested_translation': '道賢',
                            'canonical_source': '김도현',
                            'reason': '對齊已鎖定全名 김도현（金道賢）',
                        }
                    ]
                }, ensure_ascii=False)
            else:
                call_stages.append('review')
                content = json.dumps([
                    {
                        'source': '도현',
                        'original_translation': '道憲',
                        'translation': '道憲',
                        'category': '男性人名',
                        'action': 'keep',
                        'reason': '',
                    }
                ], ensure_ascii=False)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    monkeypatch.setattr(glossary_bp, '_build_openai_client', lambda api_key, base_url: FakeClient())
    monkeypatch.setattr(glossary_bp, '_resolve_llm_config', lambda data, user_uid=None, role='review': ('sk-fake', 'https://api.deepseek.com', 'deepseek-chat'))

    resp = client.post(
        '/api/review_glossary',
        json={
            'project_id': 'proj_auto_unify',
            'only_new': True,
            'glossary': [
                {'src': '김도현', 'dst': '金道賢', 'info': '男性人名', 'category': '男性人名', 'approved': True, 'is_new': False},
                {'src': '도현', 'dst': '道憲', 'info': '男性人名', 'category': '男性人名', 'approved': False, 'is_new': True},
            ],
            'batch_size': 10,
            'concurrency': 1,
        },
        headers=_auth_headers(),
    )
    assert resp.status_code == 200
    tid = resp.get_json()['task_id']
    for _ in range(40):
        st = client.get(f'/api/progress/{tid}', headers=_auth_headers()).get_json()
        if st.get('status') in ('completed', 'error'):
            break
        time.sleep(0.05)

    assert st['status'] == 'completed'
    assert 'review' in call_stages and 'unify' in call_stages
    by_src = {t['src']: t for t in st['result']['glossary']}
    assert by_src['김도현']['dst'] == '金道賢'
    assert by_src['도현']['dst'] == '道賢'
    assert by_src['도현']['review_action'] == 'modify'
    assert '金道賢' in by_src['도현']['review_reason']


def test_multi_key_round_robin_and_429_failover(monkeypatch):
    import openai
    import app_state

    keys = app_state.parse_api_keys("sk-key-1\nsk-key-2\nsk-key-3\nsk-key-1")
    assert keys == ['sk-key-1', 'sk-key-2', 'sk-key-3']

    used_keys = []

    class FakeOpenAI:
        def __init__(self, api_key=None, **_kwargs):
            self.api_key = api_key
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
            self.models = SimpleNamespace(list=lambda **_kw: SimpleNamespace(data=[]))

        def _create(self, **_kwargs):
            used_keys.append(self.api_key)
            if self.api_key == 'sk-key-2' and used_keys.count('sk-key-2') == 1:
                err = RuntimeError('HTTP 429 rate limit')
                err.status_code = 429
                raise err
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=f'ok:{self.api_key}'))])

    monkeypatch.setattr(openai, 'OpenAI', FakeOpenAI)
    client = app_state._build_openai_client("sk-key-1\nsk-key-2\nsk-key-3", "https://api.deepseek.com")

    r1 = client.chat.completions.create(model='deepseek-chat', messages=[])
    r2 = client.chat.completions.create(model='deepseek-chat', messages=[])
    r3 = client.chat.completions.create(model='deepseek-chat', messages=[])

    # r1 -> sk-key-1; r2 -> sk-key-2 hits 429 and fails over to sk-key-3; r3 -> sk-key-3
    assert r1.choices[0].message.content == 'ok:sk-key-1'
    assert r2.choices[0].message.content == 'ok:sk-key-3'
    assert r3.choices[0].message.content == 'ok:sk-key-3'
    assert used_keys == ['sk-key-1', 'sk-key-2', 'sk-key-3', 'sk-key-3']


def test_person_character_names_never_keep_slashes_and_align_with_full_name():
    from types import SimpleNamespace
    from glossary.glossary_extractor_llm import GlossaryExtractor
    from glossary.glossary_review_engine import GlossaryReviewEngine

    # 1. Extraction normalization: '男性角色' / '角色' must NOT join chunk variants with '/'
    #    and should align given name '해주' with full name '한해주' -> '韓海週' + '海週'.
    extractor = GlossaryExtractor(api_key='sk-test', model='deepseek-chat')
    merged = extractor._normalize_candidates([
        {'src': '해주', 'dst': '海柱', 'info': '男性角色'},
        {'src': '해주', 'dst': '海週', 'info': '男性角色'},
        {'src': '해주', 'dst': '海宙', 'info': '男性角色'},
        {'src': '한해주', 'dst': '韓海週', 'info': '男性角色'},
        {'src': '신유진', 'dst': '申有真/申宥真/申裕真', 'info': '角色'},
        {'src': '경호원', 'dst': '保鑣', 'info': '稱號／職業'},
        {'src': '경호원', 'dst': '保鑣', 'info': '稱號／職業'},
        {'src': '경호원', 'dst': '警衛', 'info': '稱號／職業'},
        {'src': '수능', 'dst': '大學入學試/公開試', 'info': '關鍵事件／時期'},
    ])
    by_src = {m['src']: m['dst'] for m in merged}
    assert '/' not in by_src['해주']
    assert by_src['해주'] == '海週'
    assert by_src['한해주'] == '韓海週'
    assert '/' not in by_src['신유진']
    assert by_src['신유진'] == '申有真'
    assert by_src['경호원'] == '保鑣'
    assert '/' not in by_src['수능']
    assert by_src['수능'] == '大學入學試'

    # 2. Review engine automatically collapses leftover '/' on ALL categories
    #    and aligns '해주' with '한해주' even when AI returns sparse [] / keep.
    class _SparseKeepCompletions:
        def create(self, **_kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='[]'))]
            )

    eng = GlossaryReviewEngine(
        client=SimpleNamespace(base_url='https://api.deepseek.com', chat=SimpleNamespace(completions=_SparseKeepCompletions())),
        model='deepseek-chat',
    )
    reviewed, _ = eng.first_round_review(
        [
            {'src': '한해주', 'dst': '韓海週', 'category': '男性角色', 'frequency': 243},
            {'src': '해주', 'dst': '海柱/海週/海宙', 'category': '男性角色', 'frequency': 301},
            {'src': '신유진', 'dst': '申有真/申宥真/申裕真', 'category': '角色', 'frequency': 16},
            {'src': '경호원', 'dst': '保鑣/警衛/護衛員', 'category': '稱號／職業', 'frequency': 76},
            {'src': '수능', 'dst': '大學入學試/公開試', 'category': '關鍵事件／時期', 'frequency': 50},
        ],
        '',
        batch_size=10,
        concurrency=1,
    )
    rev_by_src = {r['src']: r for r in reviewed}
    assert rev_by_src['해주']['dst'] == '海週'
    assert rev_by_src['해주']['review_action'] == 'modify'
    assert rev_by_src['신유진']['dst'] == '申有真'
    assert rev_by_src['경호원']['dst'] == '保鑣'
    assert rev_by_src['경호원']['review_action'] == 'modify'
    assert rev_by_src['수능']['dst'] == '大學入學試'





