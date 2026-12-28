# -*- coding: utf-8 -*-
"""Tests for standalone related-name clustering and one-shot AI unification."""

import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

from cryptography.fernet import Fernet
import pytest

TEST_FERNET_KEY = Fernet.generate_key().decode('utf-8')
os.environ.setdefault('DATA_ENCRYPTION_KEY', TEST_FERNET_KEY)

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import _paths  # noqa: F401,E402
import app_new  # noqa: E402
import auth  # noqa: E402
import db  # noqa: E402
from glossary.name_unifier import find_related_name_clusters, unify_related_names  # noqa: E402


TOKEN_MAP = {
    'token-unify-1': {
        'uid': 'uid_unify_1',
        'email': 'unify1@example.com',
        'name': 'Unify One',
        'firebase': {'sign_in_provider': 'password'},
    },
    'token-unify-2': {
        'uid': 'uid_unify_2',
        'email': 'unify2@example.com',
        'name': 'Unify Two',
        'firebase': {'sign_in_provider': 'password'},
    },
}


@pytest.fixture()
def client_db(tmp_path, monkeypatch):
    db_file = str(tmp_path / 'unify_test.db')
    monkeypatch.setenv('DB_PATH', db_file)
    monkeypatch.setenv('DATA_ENCRYPTION_KEY', TEST_FERNET_KEY)
    monkeypatch.setenv('ALLOW_SERVER_KEY_FOR_AUTH_USERS', 'false')
    db.init_db(db_file)

    monkeypatch.setattr(auth, 'is_auth_enabled', lambda: True)

    def _fake_verify(token):
        if token in TOKEN_MAP:
            return dict(TOKEN_MAP[token])
        raise ValueError('Invalid token')

    monkeypatch.setattr(auth.firebase_auth, 'verify_id_token', _fake_verify)
    with app_new._rate_limit_lock:
        app_new._rate_limit_buckets.clear()
    app_new.app.config['TESTING'] = True
    with app_new.app.test_client() as c:
        yield c, db_file


def test_find_related_name_clusters_covers_all_grouping_rules():
    glossary = [
        {'src': '이강현', 'dst': '李姜賢', 'info': '男性人名'},
        {'src': '강현', 'dst': '強賢', 'info': '男性人名'},          # suffix match + mismatch
        {'src': '강현아', 'dst': '姜賢', 'info': '男性人名'},         # vocative + shares dst with 강윤? wait: test explicit collision below
        {'src': '이 대리', 'dst': '李代理', 'info': '稱號'},          # surname + title -> 이강현 cluster
        {'src': '강현 씨', 'dst': '強賢先生', 'info': '人名'},         # name + honorific
        {'src': '우상희', 'dst': '禹相熙', 'info': '女性人名'},
        {'src': '우 이사', 'dst': '禹理事', 'info': '稱號'},          # surname + title -> 우상희
        {'src': '상희야', 'dst': '相熙', 'info': '女性人名'},         # vocative -> 우상희
        {'src': '윤 과장', 'dst': '尹科長', 'info': '稱號'},
        {'src': '과장님', 'dst': '課長', 'info': '職稱'},             # matches title 과장 with 윤 과장
        {'src': 'WS', 'dst': 'WS', 'info': '組織'},
        {'src': 'WS 기업', 'dst': 'WS企業', 'info': '組織'},          # brand prefix
        {'src': 'WS 본사', 'dst': 'WS 總部', 'info': '組織'},         # spacing mismatch
        {'src': '민재', 'dst': '敏在', 'info': '男性人名'},           # target collision with 준호
        {'src': '준호', 'dst': '敏在', 'info': '男性人名'},           # target collision (譯名撞名)
        {'src': '도서관', 'dst': '圖書館', 'info': '場所'},           # unrelated singleton -> excluded
    ]

    clusters = find_related_name_clusters(glossary)
    all_clustered_srcs = {e['src'] for c in clusters for e in c['entries']}
    assert '도서관' not in all_clustered_srcs
    assert all(len(c['entries']) >= 2 for c in clusters)

    def _cluster_for(src):
        for c in clusters:
            if any(e['src'] == src for e in c['entries']):
                return c
        return None

    kang_cluster = _cluster_for('이강현')
    assert kang_cluster is not None
    kang_srcs = {e['src'] for e in kang_cluster['entries']}
    assert {'이강현', '강현', '강현아', '이 대리', '강현 씨'}.issubset(kang_srcs)
    assert kang_cluster['has_mismatch'] is True

    woo_cluster = _cluster_for('우상희')
    assert woo_cluster is not None
    assert {'우상희', '우 이사', '상희야'}.issubset({e['src'] for e in woo_cluster['entries']})

    title_cluster = _cluster_for('윤 과장')
    assert title_cluster is not None
    assert {'윤 과장', '과장님'}.issubset({e['src'] for e in title_cluster['entries']})

    ws_cluster = _cluster_for('WS 기업')
    assert ws_cluster is not None
    assert {'WS', 'WS 기업', 'WS 본사'}.issubset({e['src'] for e in ws_cluster['entries']})
    assert ws_cluster['has_mismatch'] is True

    collision_cluster = _cluster_for('민재')
    assert collision_cluster is not None
    assert {'민재', '준호'}.issubset({e['src'] for e in collision_cluster['entries']})
    assert collision_cluster['has_mismatch'] is True


def test_unify_related_names_one_shot_and_never_mutates_input():
    calls = []

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            payload = {
                'proposals': [
                    {
                        'cluster_id': 1,
                        'source': '강현',
                        'current_translation': '強賢',
                        'suggested_translation': '姜賢',
                        'canonical_source': '이강현',
                        'reason': '與全名 이강현（李姜賢）為同一角色，統一譯名',
                    },
                    {
                        'cluster_id': 1,
                        'source': '이강현',
                        'current_translation': '李姜賢',
                        'suggested_translation': '李姜賢',  # no-op should be filtered out
                        'canonical_source': '이강현',
                        'reason': '',
                    },
                ]
            }
            msg = SimpleNamespace(content=json.dumps(payload, ensure_ascii=False))
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    glossary = [
        {'src': '이강현', 'dst': '李姜賢', 'info': '男性人名', 'contexts': ['이강현이 말했다.']},
        {'src': '강현', 'dst': '強賢', 'info': '男性人名', 'contexts': ['"강현 씨, 잠시만요."']},
        {'src': '마법검', 'dst': '魔法劍', 'info': '物品'},
    ]

    result = unify_related_names(glossary, client=client, model='deepseek-chat', output_language='traditional')
    assert len(calls) == 1
    sys_msg = calls[0]['messages'][0]['content']
    assert '繁體中文書面語' in sys_msg
    assert '佢' in sys_msg

    assert result['cluster_count'] == 1
    assert len(result['proposals']) == 1
    prop = result['proposals'][0]
    assert prop['source'] == '강현'
    assert prop['suggested_translation'] == '姜賢'
    # Original glossary input must stay untouched
    assert glossary[1]['dst'] == '強賢'


def test_unify_names_endpoint_auth_guest_and_context_enrichment(client_db, tmp_path, monkeypatch):
    client, db_file = client_db
    from routes import glossary_bp

    # Guest mode requires API key
    r_guest_no_key = client.post(
        '/api/glossary/unify-names',
        json={'glossary': [{'src': '이강현', 'dst': '李姜賢'}, {'src': '강현', 'dst': '強賢'}]},
    )
    assert r_guest_no_key.status_code == 400

    txt_file = tmp_path / 'story.txt'
    txt_file.write_text('이강현이 웃었다.\n강현은 조용히 고개를 끄덕였다.\n', encoding='utf-8')

    db.upsert_user('uid_unify_1', 'unify1@example.com', 'Unify One', 'password', db_path=db_file)
    db.upsert_user('uid_unify_2', 'unify2@example.com', 'Unify Two', 'password', db_path=db_file)
    proj = db.create_project(
        user_uid='uid_unify_1',
        filename='story.txt',
        file_type='txt',
        meta={'file_path': str(txt_file)},
        db_path=db_file,
    )

    # User 2 cannot access User 1 project
    r_forbidden = client.post(
        '/api/glossary/unify-names',
        headers={'Authorization': 'Bearer token-unify-2', 'X-User-API-Key': 'sk-test'},
        json={
            'project_id': proj['id'],
            'glossary': [{'src': '이강현', 'dst': '李姜賢'}, {'src': '강현', 'dst': '強賢'}],
        },
    )
    assert r_forbidden.status_code == 403

    captured_user_prompts = []

    class FakeCompletions:
        def create(self, **kwargs):
            captured_user_prompts.append(kwargs['messages'][1]['content'])
            msg = SimpleNamespace(
                content=json.dumps({
                    'proposals': [{
                        'cluster_id': 1,
                        'source': '강현',
                        'current_translation': '強賢',
                        'suggested_translation': '姜賢',
                        'canonical_source': '이강현',
                        'reason': '與全名 이강현 為同一角色，統一譯名',
                    }]
                }, ensure_ascii=False)
            )
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    monkeypatch.setattr(glossary_bp, '_build_openai_client', lambda api_key, base_url: fake_client)

    r_ok = client.post(
        '/api/glossary/unify-names',
        headers={'Authorization': 'Bearer token-unify-1', 'X-User-API-Key': 'sk-test'},
        json={
            'project_id': proj['id'],
            'glossary': [
                {'src': '이강현', 'dst': '李姜賢', 'info': '男性人名'},
                {'src': '강현', 'dst': '強賢', 'info': '男性人名'},
            ],
            'output_language': 'traditional',
        },
    )
    assert r_ok.status_code == 200
    body = r_ok.get_json()
    assert body['success'] is True
    assert body['cluster_count'] == 1
    assert len(body['proposals']) == 1
    assert body['proposals'][0]['suggested_translation'] == '姜賢'
    # Project source contexts were enriched into the LLM payload
    assert '강현은 조용히 고개를 끄덕였다.' in captured_user_prompts[0]


def test_index_html_has_unify_button_and_panel(client_db):
    client, _ = client_db
    res = client.get('/')
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert 'id="btnUnifyNames"' in html
    assert 'id="unifyProposalsPanel"' in html
    assert 'id="glossaryCategoryFilter"' in html
    for legacy_filter in ('data-filter="person"', 'data-filter="org"', 'data-filter="title"', 'data-filter="place"', 'data-filter="other"'):
        assert legacy_filter not in html


def test_expanded_clustering_whitespace_org_place_containment_series_core_and_titles():
    def _cluster_srcs(clusters, target_src):
        for c in clusters:
            if any(e['src'] == target_src for e in c['entries']):
                return c
        return None

    # 1. Whitespace variants
    c_ws = find_related_name_clusters([
        {'src': 'WS기업', 'dst': 'WS企業'},
        {'src': 'WS 기업', 'dst': 'WS 企業'},
        {'src': '디자인2팀', 'dst': '設計2組'},
        {'src': '디자인 2팀', 'dst': '設計2組'},
    ])
    assert {'WS기업', 'WS 기업'}.issubset({e['src'] for e in _cluster_srcs(c_ws, 'WS기업')['entries']})
    assert {'디자인2팀', '디자인 2팀'}.issubset({e['src'] for e in _cluster_srcs(c_ws, '디자인2팀')['entries']})

    # 2. Spaceless org compounds + false-positive guard
    c_org = find_related_name_clusters([
        {'src': '제일물류', 'dst': '第一物流'},
        {'src': '제일그룹', 'dst': '第一集團'},
        {'src': '삼성기업', 'dst': '三星企業'},
        {'src': '현대기업', 'dst': '現代企業'},
    ])
    jeil = _cluster_srcs(c_org, '제일물류')
    assert jeil is not None and {'제일물류', '제일그룹'} == {e['src'] for e in jeil['entries']}
    assert _cluster_srcs(c_org, '삼성기업') is None
    assert _cluster_srcs(c_org, '현대기업') is None

    # 3. Modern & fantasy place compounds with has_mismatch=True + false-positive guard
    c_place = find_related_name_clusters([
        {'src': '서초구', 'dst': '瑞草區', 'info': '場所'},
        {'src': '서초역', 'dst': '徐草站', 'info': '場所'},
        {'src': '강남역', 'dst': '江南站', 'info': '場所'},
        {'src': '아르카디아 제국', 'dst': '阿爾卡迪亞帝國', 'info': '場所'},
        {'src': '아르카디아 성', 'dst': '阿卡迪亞城', 'info': '場所'},
    ])
    seocho = _cluster_srcs(c_place, '서초구')
    assert seocho is not None
    assert {'서초구', '서초역'} == {e['src'] for e in seocho['entries']}
    assert seocho['has_mismatch'] is True
    assert _cluster_srcs(c_place, '강남역') is None

    arcadia = _cluster_srcs(c_place, '아르카디아 제국')
    assert arcadia is not None
    assert {'아르카디아 제국', '아르카디아 성'} == {e['src'] for e in arcadia['entries']}
    assert arcadia['has_mismatch'] is True

    # 4. Abbreviation <-> full name containment
    c_abbr = find_related_name_clusters([
        {'src': '해화당', 'dst': '海花堂'},
        {'src': '해화당 본점', 'dst': '海花堂本店'},
        {'src': '발렌타인', 'dst': '瓦倫丁'},
        {'src': '발렌타인 공작가', 'dst': '瓦倫泰因公爵家'},
    ])
    haehwa = _cluster_srcs(c_abbr, '해화당')
    assert haehwa is not None and {'해화당', '해화당 본점'} == {e['src'] for e in haehwa['entries']}
    valentine = _cluster_srcs(c_abbr, '발렌타인')
    assert valentine is not None and {'발렌타인', '발렌타인 공작가'} == {e['src'] for e in valentine['entries']}

    # 5. Numbered & tier series with has_mismatch=True
    c_series = find_related_name_clusters([
        {'src': '디자인 1팀', 'dst': '設計一組'},
        {'src': '디자인 2팀', 'dst': '設計2組'},
        {'src': '하급 포션', 'dst': '低級藥水'},
        {'src': '상급 포션', 'dst': '高級魔藥'},
    ])
    design = _cluster_srcs(c_series, '디자인 1팀')
    assert design is not None and {'디자인 1팀', '디자인 2팀'} == {e['src'] for e in design['entries']}
    assert design['has_mismatch'] is True
    potion = _cluster_srcs(c_series, '하급 포션')
    assert potion is not None and {'하급 포션', '상급 포션'} == {e['src'] for e in potion['entries']}
    assert potion['has_mismatch'] is True

    # 6. Shared core content token proper nouns + generic modifier guard
    c_core = find_related_name_clusters([
        {'src': '크리스마스 소녀', 'dst': '聖誕少女'},
        {'src': '크리스마스의 작은 요정', 'dst': '聖誕節的小精靈'},
        {'src': '작은 요정', 'dst': '小精靈'},
        {'src': '작은 집', 'dst': '小房子'},
    ])
    xmas = _cluster_srcs(c_core, '크리스마스 소녀')
    assert xmas is not None and {'크리스마스 소녀', '크리스마스의 작은 요정'} == {e['src'] for e in xmas['entries']}
    assert _cluster_srcs(c_core, '작은 집') is None

    # 7. Shared workplace title across different surnames with has_mismatch=True
    c_title = find_related_name_clusters([
        {'src': '윤 과장', 'dst': '尹課長'},
        {'src': '김 과장', 'dst': '金科長'},
    ])
    kwa = _cluster_srcs(c_title, '윤 과장')
    assert kwa is not None and {'윤 과장', '김 과장'} == {e['src'] for e in kwa['entries']}
    assert kwa['has_mismatch'] is True


def test_unify_system_prompt_covers_all_rules_and_non_destructive():
    from glossary.name_unifier import _build_unify_system_prompt

    sys_prompt = _build_unify_system_prompt('traditional')
    for expected in (
        '繁體中文書面語',
        '香港',
        '組織',
        '地名',
        '專有名詞',
        '數字',
        '職稱',
        '譯名撞名',
        '空格',
        '絕不可刪除',
    ):
        assert expected in sys_prompt


def test_choseong_cn_stem_single_nicknames_and_bridge_stopwords():
    from glossary.name_unifier import GENERIC_BRIDGE_STOPWORDS, _cn_stem, _hangul_choseong

    assert _hangul_choseong('권') == _hangul_choseong('건')
    assert _hangul_choseong('임') != _hangul_choseong('권')
    assert _cn_stem('權亨采') == '亨采'
    assert _cn_stem('建亨采') == '亨采'
    assert '세가' in GENERIC_BRIDGE_STOPWORDS

    def _cluster_for(clusters, target_src):
        for c in clusters:
            if any(e['src'] == target_src for e in c['entries']):
                return c
        return None

    # 1. Choseong + _cn_stem match (권형채 vs 건형채), while different initial (임호정 vs 권호정) does not merge
    c_phonetic = find_related_name_clusters([
        {'src': '권형채', 'dst': '權亨采', 'info': '男性人名'},
        {'src': '건형채', 'dst': '建亨采', 'info': '男性人名'},
        {'src': '임호정', 'dst': '林浩正', 'info': '男性人名'},
        {'src': '권호정', 'dst': '權浩正', 'info': '男性人名'},
    ])
    kwon = _cluster_for(c_phonetic, '권형채')
    assert kwon is not None
    assert {'권형채', '건형채'} == {e['src'] for e in kwon['entries']}
    assert kwon['has_mismatch'] is True
    assert _cluster_for(c_phonetic, '임호정') is None

    # 2. Single-syllable -이 / -아 nickname linking (청 <-> 청이 / 청아)
    c_nick = find_related_name_clusters([
        {'src': '청', 'dst': '青', 'info': '女性人名'},
        {'src': '청이', 'dst': '青兒', 'info': '女性人名'},
        {'src': '청아', 'dst': '青呀', 'info': '女性人名'},
    ])
    cheong = _cluster_for(c_nick, '청')
    assert cheong is not None
    assert {'청', '청이', '청아'} == {e['src'] for e in cheong['entries']}
    assert cheong['has_mismatch'] is True

    # 3. GENERIC_BRIDGE_STOPWORDS non-merge (unrelated clans/orgs never merge via 세가/엔터테인먼트)
    c_stop = find_related_name_clusters([
        {'src': '세가', 'dst': '世家', 'info': '組織'},
        {'src': '남궁세가', 'dst': '南宮世家', 'info': '組織'},
        {'src': '제갈세가', 'dst': '諸葛世家', 'info': '組織'},
        {'src': '스타 엔터테인먼트', 'dst': 'Star Entertainment', 'info': '組織'},
        {'src': '블루 엔터테인먼트', 'dst': 'Blue Entertainment', 'info': '組織'},
    ])
    assert c_stop == []


def test_unify_related_names_protects_locked_vol1_anchors():
    from types import SimpleNamespace
    import json
    from glossary.name_unifier import unify_related_names

    seen_payloads = []

    def fake_create(**kwargs):
        seen_payloads.append(kwargs['messages'][1]['content'])
        # Even if AI erroneously tries to propose changing locked 김도현, backend must drop it
        reply = json.dumps({
            'proposals': [
                {
                    'cluster_id': 1,
                    'source': '김도현',
                    'current_translation': '金道賢',
                    'suggested_translation': '金道玄',
                    'canonical_source': '도현',
                    'reason': '不應修改已鎖定舊詞',
                },
                {
                    'cluster_id': 1,
                    'source': '도현',
                    'current_translation': '道憲',
                    'suggested_translation': '道賢',
                    'canonical_source': '김도현',
                    'reason': '對齊已鎖定全名 김도현（金道賢）',
                },
            ]
        }, ensure_ascii=False)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    result = unify_related_names(
        [
            {'src': '김도현', 'dst': '金道賢', 'info': '男性人名', 'approved': True, 'is_new': False},
            {'src': '도현', 'dst': '道憲', 'info': '男性人名', 'approved': False, 'is_new': True},
        ],
        client=fake_client,
        output_language='zh-HK',
    )
    assert len(seen_payloads) == 1
    assert '"locked": true' in seen_payloads[0]
    assert [p['source'] for p in result['proposals']] == ['도현']
    assert result['proposals'][0]['suggested_translation'] == '道賢'


def test_unify_clusters_regardless_of_category_and_workbench_bulk_category_ui(client_db):
    def _cluster_for(clusters, target_src):
        for c in clusters:
            if any(e['src'] == target_src for e in c['entries']):
                return c
        return None

    cross_cat = find_related_name_clusters([
        {'src': '이강현', 'dst': '李姜賢', 'info': '男性人名'},
        {'src': '강현', 'dst': '強賢', 'info': '組織'},
        {'src': '청', 'dst': '青', 'info': '場所'},
        {'src': '청이', 'dst': '青兒', 'info': '女性人名'},
        {'src': '권형채', 'dst': '權亨采', 'info': '男性人名'},
        {'src': '건형채', 'dst': '建亨采', 'info': '專有名詞'},
        {'src': '아르카디아성', 'dst': '阿卡迪亞城', 'info': '人名'},
        {'src': '아르카디아 제국', 'dst': '阿爾卡迪亞帝國', 'info': '場所'},
    ])
    c_kang = _cluster_for(cross_cat, '이강현')
    assert c_kang is not None and {'이강현', '강현'} == {e['src'] for e in c_kang['entries']}
    c_cheong = _cluster_for(cross_cat, '청')
    assert c_cheong is not None and {'청', '청이'} == {e['src'] for e in c_cheong['entries']}
    c_kwon = _cluster_for(cross_cat, '권형채')
    assert c_kwon is not None and {'권형채', '건형채'} == {e['src'] for e in c_kwon['entries']}
    c_arc = _cluster_for(cross_cat, '아르카디아성')
    assert c_arc is not None and {'아르카디아성', '아르카디아 제국'} == {e['src'] for e in c_arc['entries']}

    client, _ = client_db
    html = client.get('/').get_data(as_text=True)
    assert 'id="bulkGlossaryCategorySelect"' in html
    assert 'id="btnBulkCategoryGlossary"' in html
    assert 'id="btnRenameGlossaryCategory"' in html
    gs_js = (BACKEND_DIR.parent / 'frontend' / 'js' / 'glossary_stage.js').read_text(encoding='utf-8')
    assert 'function applyBulkGlossaryCategory' in gs_js
    assert 'function renameGlossaryCategory' in gs_js


def test_unify_progress_callback_and_review_mode_ui(client_db, monkeypatch):
    import json as _json
    import time as _time
    from types import SimpleNamespace
    import routes.glossary_bp as glossary_bp

    events = []
    fake_cli = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kw: SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=_json.dumps({
                        'proposals': [{
                            'cluster_id': 1,
                            'source': '강현',
                            'current_translation': '強賢',
                            'suggested_translation': '姜賢',
                            'canonical_source': '이강현',
                            'reason': '與全名 이강현 一致',
                        }]
                    }, ensure_ascii=False)))]
                )
            )
        )
    )
    res = unify_related_names(
        [
            {'src': '이강현', 'dst': '李姜賢', 'info': '人名'},
            {'src': '강현', 'dst': '強賢', 'info': '人名'},
        ],
        client=fake_cli,
        chunk_size=1,
        progress_callback=lambda prog: events.append(prog),
    )
    assert len(events) >= 2
    assert events[-1]['percent'] == 100
    assert events[-1]['current_clusters'] == 1
    assert res['proposals'][0]['suggested_translation'] == '姜賢'

    # Test async progress endpoint + UI hooks
    client, _ = client_db
    monkeypatch.setattr(glossary_bp, '_build_openai_client', lambda *a, **kw: fake_cli)
    r_async = client.post(
        '/api/glossary/unify-names',
        headers={'Authorization': 'Bearer token-unify-1', 'X-User-API-Key': 'sk-test'},
        json={
            'async': True,
            'glossary': [
                {'src': '이강현', 'dst': '李姜賢', 'info': '人名'},
                {'src': '강현', 'dst': '強賢', 'info': '人名'},
            ],
        },
    )
    assert r_async.status_code == 200
    adata = r_async.get_json()
    assert adata['status'] == 'processing'
    tid = adata['task_id']

    final_prog = None
    for _ in range(30):
        pr = client.get(f'/api/progress/{tid}', headers={'Authorization': 'Bearer token-unify-1'}).get_json()
        if pr.get('status') == 'completed':
            final_prog = pr
            break
        _time.sleep(0.05)
    assert final_prog is not None
    assert final_prog['progress']['percent'] == 100
    assert final_prog['result']['proposals'][0]['suggested_translation'] == '姜賢'

    html = client.get('/').get_data(as_text=True)
    assert 'id="reviewUnifyModeSelect"' in html
    assert 'id="unifyAutoApplyToggle"' in html
    assert 'id="unifyProgress"' in html


def test_unify_related_names_resolves_person_slash_variants_including_standalone():
    import json
    from types import SimpleNamespace
    from glossary.name_unifier import find_related_name_clusters, unify_related_names

    glossary = [
        {'src': '한해주', 'dst': '韓海週/韓海柱', 'category': '男性角色', 'frequency': 243},
        {'src': '해주', 'dst': '海柱/海週/海宙', 'category': '男性角色', 'frequency': 301},
        {'src': '신유진', 'dst': '申有真/申宥真/申裕真', 'category': '角色', 'frequency': 16},
        {'src': '경호원', 'dst': '保鑣/警衛/護衛員', 'category': '稱號／職業', 'frequency': 76},
    ]
    clusters = find_related_name_clusters(glossary)
    assert any(c['has_mismatch'] and {e['src'] for e in c['entries']} >= {'한해주', '해주'} for c in clusters)

    class _SlashUnifyCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
                    'proposals': [
                        {'cluster_id': 1, 'source': '한해주', 'suggested_translation': '韓海週', 'reason': '統一單一人名'},
                        {'cluster_id': 1, 'source': '해주', 'suggested_translation': '海週/海柱', 'reason': '對齊韓海週'},
                        {'cluster_id': 2, 'source': '신유진', 'suggested_translation': '申宥真', 'reason': '人名僅保留單一譯名'},
                        {'cluster_id': 2, 'source': '경호원', 'suggested_translation': '保鑣/警衛', 'reason': '收斂單一譯名'},
                    ]
                }, ensure_ascii=False)))]
            )

    res = unify_related_names(
        glossary,
        client=SimpleNamespace(chat=SimpleNamespace(completions=_SlashUnifyCompletions())),
        model='deepseek-chat',
    )
    by_src = {p['source']: p['suggested_translation'] for p in res['proposals']}
    assert by_src['한해주'] == '韓海週'
    assert by_src['해주'] == '海週'  # Post-processor strips accidental '/' on person proposal
    assert by_src['신유진'] == '申宥真'  # Standalone slash person entry was included and unified
    assert by_src['경호원'] == '保鑣'  # All categories converge to single translation




