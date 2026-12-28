// 漏翻校對頁面邏輯

const API_BASE = '/api';
const STAGE_TRANSLATE_KEY_STORAGE = 'ktale_stage_key_translate';
const LEGACY_BYOK_STORAGE_KEY = 'ktale_byok_keys';

let qualityReport = null;
let reportFileType = 'txt';
let problemParagraphs = [];
let suspectedParagraphs = [];
let allParagraphs = [];
let filteredParagraphs = [];
let selectedIndices = new Set();
let dirtyIndices = new Set();
const dirtyOverrides = new Map();
let currentFilter = 'low';
let allSectionExpanded = false;
let allTotalItems = 0;
let allOffset = 0;
let allHasMore = false;
let lastCheckedIndex = null;
let selectedChapter = '';
let selectedBookTaskId = '';
let reportChapters = [];
const contextDrawerCache = new Map();
const contextParagraphLookup = new Map();
const bookMetaByTaskId = new Map();
const projectGlossaryCache = new Map();
const projectGlossaryIndexCache = new Map();
const _QC_PERSON_CATEGORY_RE = /(人名|男性|女性|性別|角色|人物|인물|person)/i;
let glossaryPersonOnly = false;
const expandedContextIndices = new Set();
let lastDismissedUndo = null;
const QC_PAGE_LIMIT = 50;
const qcModelCache = {};
let qcApiConfigs = [];
let qcPrompts = [];
let qcTranslatePromptText = '';
let qcTranslatePromptId = '';
let qcTranslatePromptSource = '系統內建「正文翻譯」範本';
let qcActiveTask = { taskId: null, controller: null, total: 0 };
const qcActiveBatchControllers = new Map();
let qcStoppedTask = null;
const QC_DEFAULT_BATCH_SIZE = 10;
const QC_RETRY_PACING_MS = 50;
let qcBatchStopRequested = false;
let qcConcurrencySaveTimer = null;
let qcBatchSizeSaveTimer = null;
const cardStatusMap = new Map();
const aiSuggestionsMap = new Map();
let aiReviewRunning = false;
let aiReviewStopRequested = false;

const _QC_FAILURE_LABELS = {
    thinkingRequired: '模型需開啟推理模式',
    thinkingIgnored: '未遵守關閉推理設定',
    outputLimit: '超出輸出長度上限 (max_tokens)',
    contentFilter: '觸發內容審查攔截',
    rateLimit: '觸發速率限制 (429)',
    timeout: '請求逾時',
    connection: '連線或伺服器異常',
    lineCount: '換行行數不符',
    format: 'JSON 格式解析失敗',
    languageMismatch: '目標語言不符',
    emptyInput: '空白或無有效譯文',
    unknown: '未知錯誤',
};

function _qcClassifyFailure(rawErr, explicitType = '') {
    if (explicitType && _QC_FAILURE_LABELS[explicitType]) {
        return { type: explicitType, label: _QC_FAILURE_LABELS[explicitType] };
    }
    const haystack = String(rawErr || '').toLowerCase();
    let type = 'unknown';
    if (haystack.includes('thinking_off_unsupported')) type = 'thinkingRequired';
    else if (haystack.includes('thinking_off_ignored')) type = 'thinkingIgnored';
    else if (haystack.includes('length_truncated') || /finish_reason=['"]?(?:length|max_tokens|model_context_window_exceeded)\b/.test(haystack)) type = 'outputLimit';
    else if (haystack.includes('content_filter')) type = 'contentFilter';
    else if (haystack.includes('429') || haystack.includes('rate') || haystack.includes('限流') || haystack.includes('too many requests')) type = 'rateLimit';
    else if (haystack.includes('timeout') || haystack.includes('timed out') || haystack.includes('逾時')) type = 'timeout';
    else if (haystack.includes('connect') || haystack.includes('network') || haystack.includes('readerror') || haystack.includes('transport') || haystack.includes('502') || haystack.includes('503')) type = 'connection';
    else if (haystack.includes('line_count') || haystack.includes('line count') || haystack.includes('行數') || haystack.includes('換行')) type = 'lineCount';
    else if (haystack.includes('json') || haystack.includes('format') || haystack.includes('decode') || haystack.includes('格式') || haystack.includes('invalid review reply')) type = 'format';
    else if (haystack.includes('source language') || haystack.includes('目標語言') || haystack.includes('未檢測到')) type = 'languageMismatch';
    else if (haystack.includes('empty') || haystack.includes('no chunks') || haystack.includes('未回傳有效譯文')) type = 'emptyInput';
    return { type, label: _QC_FAILURE_LABELS[type] };
}

function _isPersonGlossaryCategory(cat) {
    return _QC_PERSON_CATEGORY_RE.test(String(cat || '').trim());
}

function _compactGlossaryLen(text) {
    return String(text || '').replace(/\s+/g, '').length;
}

function _isSingleCharPersonGlossaryEntry(entry) {
    if (!entry) return false;
    const cat = entry.category || entry.info || entry.notes || '';
    if (!_isPersonGlossaryCategory(cat)) return false;
    const src = String(entry.src || entry.source_term || '').trim();
    if (_compactGlossaryLen(src) <= 1) return true;
    const dst = String(entry.dst || entry.target_term || '').trim();
    const variants = dst.split(/[|/／]/).map(v => v.trim()).filter(Boolean);
    if (variants.length > 0 && variants.every(v => _compactGlossaryLen(v) <= 1)) {
        return true;
    }
    return false;
}

function _getTaskGlossaryIndex(tid) {
    const ownerTid = tid || taskId;
    const list = projectGlossaryCache.get(ownerTid);
    if (!Array.isArray(list)) return null;
    const cached = projectGlossaryIndexCache.get(ownerTid);
    if (cached && cached.sourceList === list) return cached.map;
    const map = new Map();
    list.forEach(entry => {
        if (!entry) return;
        const src = String(entry.src || entry.source_term || '').trim();
        if (!src) return;
        const cat = entry.category || entry.info || entry.notes || '';
        const isPerson = _isPersonGlossaryCategory(cat);
        const isSingleCharPerson = _isSingleCharPersonGlossaryEntry(entry);
        const prev = map.get(src);
        if (!prev) {
            map.set(src, { src, isPerson, isSingleCharPerson });
        } else {
            map.set(src, {
                src,
                isPerson: prev.isPerson || isPerson,
                isSingleCharPerson: prev.isSingleCharPerson && isSingleCharPerson
            });
        }
    });
    projectGlossaryIndexCache.set(ownerTid, { sourceList: list, map });
    return map;
}

function _parseGlossaryIssueText(msg) {
    const m = /^術語不一致：(.+?)\s+應譯為\s+(.+)$/.exec(String(msg || '').trim());
    if (!m) return null;
    return { gSrc: m[1].trim(), gDst: m[2].trim() };
}

function _classifyGlossaryIssueForPara(para, issueMsg) {
    const parsed = _parseGlossaryIssueText(issueMsg);
    if (!parsed) return null;
    const gIndex = _getTaskGlossaryIndex(para && (para._taskId || taskId));
    const meta = gIndex ? gIndex.get(parsed.gSrc) : null;
    const isPerson = meta ? meta.isPerson : false;
    const isSingleCharPerson = meta ? meta.isSingleCharPerson : false;
    return { ...parsed, isPerson, isSingleCharPerson };
}

function _getVisibleIssuesForPara(para) {
    const rawIssues = Array.isArray(para && para.issues) ? para.issues : [];
    return rawIssues.filter(msg => {
        const info = _classifyGlossaryIssueForPara(para, msg);
        return !(info && info.isSingleCharPerson);
    });
}

function _hasVisibleGlossaryIssue(para, personOnly = false) {
    if (!para || para.dismissed) return false;
    const types = Array.isArray(para.issue_types) ? para.issue_types : [];
    if (!types.includes('glossary')) return false;
    const rawIssues = Array.isArray(para.issues) ? para.issues : [];
    const glossaryInfos = rawIssues
        .map(msg => _classifyGlossaryIssueForPara(para, msg))
        .filter(Boolean);
    if (glossaryInfos.length === 0) {
        return personOnly ? Boolean(para.glossary_person) : true;
    }
    const nonSingle = glossaryInfos.filter(info => !info.isSingleCharPerson);
    if (nonSingle.length === 0) return false;
    if (!personOnly) return true;
    if (nonSingle.some(info => info.isPerson)) return true;
    const gIndex = _getTaskGlossaryIndex(para._taskId || taskId);
    if (!gIndex && para.glossary_person) return true;
    return false;
}

function buildGlossaryConflictSummary(entries) {
    const active = (entries || []).filter(
        e => e && (e.src || e.source_term) && (e.dst || e.target_term) && !_isSingleCharPersonGlossaryEntry(e)
    );
    const conflicts = [];
    const bySource = new Map();
    active.forEach(e => {
        const s = String(e.src || e.source_term || '').trim();
        const d = String(e.dst || e.target_term || '').trim();
        if (!bySource.has(s)) bySource.set(s, new Set());
        bySource.get(s).add(d);
    });
    bySource.forEach((dstSet, src) => {
        if (dstSet.size > 1) {
            conflicts.push({ kind: 'duplicateSource', src, dsts: Array.from(dstSet) });
        }
    });
    const uniqueEntries = [];
    const seenPairs = new Set();
    active.forEach(e => {
        const s = String(e.src || e.source_term || '').trim();
        const d = String(e.dst || e.target_term || '').trim();
        const key = `${s}\0${d}`;
        if (!seenPairs.has(key)) {
            seenPairs.add(key);
            uniqueEntries.push({ src: s, dst: d });
        }
    });
    for (let i = 0; i < uniqueEntries.length; i++) {
        for (let j = i + 1; j < uniqueEntries.length; j++) {
            const a = uniqueEntries[i];
            const b = uniqueEntries[j];
            if (a.src === b.src || a.dst === b.dst) continue;
            const shorter = a.src.length <= b.src.length ? a : b;
            const longer = a.src.length <= b.src.length ? b : a;
            if (shorter.src.length >= 2 && longer.src.includes(shorter.src) && !longer.dst.includes(shorter.dst)) {
                conflicts.push({ kind: 'overlap', pair: [shorter, longer] });
            }
        }
    }
    return conflicts;
}

function _renderGlossaryConflictBanner(glossary) {
    const banner = document.getElementById('qcGlossaryConflictBanner');
    if (!banner) return;
    const conflicts = buildGlossaryConflictSummary(glossary);
    if (!conflicts.length) {
        banner.style.display = 'none';
        banner.innerHTML = '';
        return;
    }
    const samples = conflicts.slice(0, 4).map(c => {
        if (c.kind === 'duplicateSource') {
            return `「${escapeHtml(c.src)}」有多個不同譯名：${c.dsts.map(d => escapeHtml(d)).join(' / ')}`;
        }
        return `包含詞條衝突：「${escapeHtml(c.pair[0].src)}→${escapeHtml(c.pair[0].dst)}」vs「${escapeHtml(c.pair[1].src)}→${escapeHtml(c.pair[1].dst)}」`;
    }).join('；');
    const extra = conflicts.length > 4 ? `（共 ${conflicts.length} 組衝突）` : '';
    banner.innerHTML = `<strong>術語表潛在衝突提示：</strong>${samples}${escapeHtml(extra)}`;
    banner.style.display = 'block';
}

function qcNormalizeConcurrency(val) {
    const n = parseInt(val, 10);
    return Number.isFinite(n) && n >= 1 ? Math.min(n, 900) : 2;
}

function qcNormalizeBatchSize(val) {
    const n = parseInt(val, 10);
    return Number.isFinite(n) && n >= 1 ? Math.min(n, 30) : QC_DEFAULT_BATCH_SIZE;
}

function qcNormalizeOutputLanguage(lang) {
    const raw = String(lang || '').trim().toLowerCase().replace(/_/g, '-');
    if (raw === 'simplified' || raw === 'zh-cn' || raw === 'zh-hans' || raw === 'sc') {
        return 'simplified';
    }
    if (raw === 'zh-tw' || raw === 'traditional-tw' || raw === 'tw') {
        return 'zh-TW';
    }
    return 'zh-HK';
}

const QC_PROVIDER_PRESETS = {
    deepseek: 'https://api.deepseek.com',
    openrouter: 'https://openrouter.ai/api/v1',
    deepinfra: 'https://api.deepinfra.com/v1/openai'
};

const urlParams = new URLSearchParams(window.location.search);
const rawTaskIdsParam = urlParams.get('task_ids') || '';
const parsedTaskIds = rawTaskIdsParam
    .split(',')
    .map(s => s.trim())
    .filter(s => s && s !== 'undefined' && s !== 'null');
const rawTaskId = urlParams.get('task_id') || urlParams.get('project_id') || '';
const singleTaskId = (rawTaskId && rawTaskId !== 'undefined' && rawTaskId !== 'null') ? rawTaskId.trim() : '';
const taskIds = parsedTaskIds.length > 0 ? Array.from(new Set(parsedTaskIds)) : (singleTaskId ? [singleTaskId] : []);
const taskId = taskIds[0] || '';
const isMultiBookMode = taskIds.length > 1;

function getSessionByokKey() {
    try {
        const direct = (sessionStorage.getItem(STAGE_TRANSLATE_KEY_STORAGE) || '').trim();
        if (direct) return direct;
        const raw = sessionStorage.getItem(LEGACY_BYOK_STORAGE_KEY);
        if (!raw) return '';
        const parsed = JSON.parse(raw);
        return (parsed.translate || parsed.extract || parsed.review || '').trim();
    } catch (e) {
        return '';
    }
}

function setQcSessionKey(val) {
    const trimmed = String(val || '').trim();
    try {
        if (trimmed) {
            sessionStorage.setItem(STAGE_TRANSLATE_KEY_STORAGE, trimmed);
        } else {
            sessionStorage.removeItem(STAGE_TRANSLATE_KEY_STORAGE);
        }
    } catch (e) {}
}

function escapeHtml(str) {
    return String(str || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
}

async function parseJsonResponse(res) {
    const contentType = (res.headers.get('content-type') || '').toLowerCase();
    if (!contentType.includes('application/json')) {
        await res.text().catch(() => '');
        if (res.status === 401) {
            throw new Error('HTTP 401：請先登入');
        }
        if (res.status === 404) {
            throw new Error('HTTP 404：找不到對應的校對資料');
        }
        throw new Error(`HTTP ${res.status}：伺服器回傳非 JSON 回應`);
    }

    const data = await res.json();
    if (!res.ok) {
        const msg = (data && (data.error || data.message)) || '請求失敗';
        const detail = data && data.detail ? ` (${data.detail})` : '';
        if (res.status === 401) {
            throw new Error(String(msg).includes('401') ? `${msg}${detail}` : `HTTP 401：${msg}${detail}`);
        }
        if (res.status === 404) {
            throw new Error(String(msg).includes('404') ? `${msg}${detail}` : `HTTP 404：${msg}${detail}`);
        }
        throw new Error(`HTTP ${res.status}：${msg}${detail}`);
    }
    return data;
}

function showEmptyState(title, message) {
    const loadingEl = document.getElementById('loading');
    const emptyEl = document.getElementById('emptyState');
    const titleEl = document.getElementById('emptyStateTitle');
    const msgEl = document.getElementById('emptyStateMessage');
    if (loadingEl) loadingEl.style.display = 'none';
    if (titleEl && title) titleEl.textContent = title;
    if (msgEl && message) msgEl.textContent = message;
    if (emptyEl) emptyEl.style.display = 'block';
}

async function initFirebaseAuthBridge() {
    try {
        const resp = await fetch(`${API_BASE}/auth/config`, { credentials: 'include' });
        const cfg = await parseJsonResponse(resp);
        if (window.ktaleFirebase) {
            const enabled = window.ktaleFirebase.init(cfg);
            if (enabled) {
                await Promise.race([
                    window.ktaleFirebase.waitUntilReady(),
                    new Promise(resolve => setTimeout(resolve, 4000))
                ]);
            }
        }
    } catch (e) {
        console.warn('Auth config init skipped:', e);
    }
}

async function qcFetch(url, options = {}) {
    const headers = new Headers(options.headers || {});
    if (window.ktaleFirebase) {
        const token = await window.ktaleFirebase.getIdToken();
        if (token && !headers.has('Authorization')) {
            headers.set('Authorization', `Bearer ${token}`);
        }
    }
    return fetch(url, {
        cache: 'no-store',
        ...options,
        headers,
        credentials: 'include'
    });
}

document.addEventListener('DOMContentLoaded', async () => {
    setupEventListeners();
    if (!taskId) {
        showEmptyState('尚未選擇校對任務', '請先從主頁選擇已完成的翻譯任務或專案，再進入質量校對');
        return;
    }

    await initFirebaseAuthBridge();
    await initQcProviderSettings();
    loadQualityReport();
});

function handleAuthRedirect(response) {
    if (response.status === 401) {
        showToast('HTTP 401：需要登入帳號，正在返回主頁...', 'error');
        setTimeout(() => { window.location.href = '/'; }, 900);
    }
}

function _extractCleanBookTitle(outputFile, fallbackId, volNum) {
    if (outputFile) {
        const base = String(outputFile).split(/[\\/]/).pop() || '';
        let stem = base.replace(/\.(epub|txt)$/i, '');
        stem = stem.replace(/(_smart_translated|_translated)$/i, '');
        stem = stem.replace(/^(?:\d{10,16}[_-]+)+/, '').trim();
        if (stem) return stem;
    }
    return volNum ? `第 ${volNum} 卷` : (fallbackId || '未命名');
}

function _makeParaUid(ownerTaskId, index) {
    return isMultiBookMode && ownerTaskId ? `${ownerTaskId}::${index}` : String(index);
}

function _findParaByUid(uidKey) {
    const keyStr = String(uidKey);
    return allParagraphs.find(p => p._uid === keyStr)
        || problemParagraphs.find(p => p._uid === keyStr)
        || suspectedParagraphs.find(p => p._uid === keyStr)
        || allParagraphs.find(p => String(p.index) === keyStr)
        || problemParagraphs.find(p => String(p.index) === keyStr)
        || suspectedParagraphs.find(p => String(p.index) === keyStr)
        || null;
}

function _normalizeReportParagraph(p, ownerTaskId = taskId, volNum = 1, bookTitle = '') {
    const tid = p._taskId || ownerTaskId || taskId;
    const uid = p._uid || _makeParaUid(tid, p.index);
    const base = {
        ...p,
        _taskId: tid,
        _volNum: p._volNum || volNum,
        _bookTitle: p._bookTitle || bookTitle || '',
        _uid: uid,
        original: p.original ?? p.source_text ?? '',
        text: p.text ?? p.translated_text ?? '',
        issue_types: Array.isArray(p.issue_types) ? p.issue_types : [],
        issues: Array.isArray(p.issues) ? p.issues : []
    };
    const override = dirtyOverrides.get(uid) || dirtyOverrides.get(base.index);
    return override ? { ...base, ...override } : base;
}

function _updateAllToggleButtons() {
    const toggleBtn = document.getElementById('toggleAllParagraphsBtn');
    if (toggleBtn) {
        toggleBtn.style.display = isMultiBookMode ? 'none' : 'inline-flex';
        toggleBtn.textContent = allSectionExpanded
            ? '收起全部段落'
            : `展開全部段落（共 ${allTotalItems} 段）`;
    }
    const bar = document.getElementById('allPaginationBar');
    const loadMoreBtn = document.getElementById('loadMoreBtn');
    if (bar) {
        bar.style.display = (!isMultiBookMode && allSectionExpanded) ? 'flex' : 'none';
    }
    if (loadMoreBtn && allSectionExpanded && !isMultiBookMode) {
        const shown = allParagraphs.length;
        loadMoreBtn.style.display = allHasMore ? 'inline-block' : 'none';
        loadMoreBtn.disabled = !allHasMore;
        loadMoreBtn.textContent = `載入更多（已顯示 ${shown} / ${allTotalItems} 段）`;
    }
}

function updateUnsavedBanner() {
    const banner = document.getElementById('qcUnsavedBanner');
    const countEl = document.getElementById('qcUnsavedCount');
    if (!banner) return;
    const count = dirtyIndices.size;
    if (countEl) countEl.textContent = count;
    banner.style.display = count > 0 ? 'flex' : 'none';
}

function _hideUndoBanner() {
    const banner = document.getElementById('qcUndoBanner');
    if (banner) banner.style.display = 'none';
    lastDismissedUndo = null;
}

async function loadQualityReport(preserveDirty = false) {
    try {
        if (!preserveDirty) {
            dirtyIndices.clear();
            dirtyOverrides.clear();
        }

        if (!isMultiBookMode) {
            const response = await qcFetch(`${API_BASE}/quality-report/${encodeURIComponent(taskId)}?mode=problems`);
            handleAuthRedirect(response);
            const data = await parseJsonResponse(response);

            if (data.status === 'success') {
                qualityReport = data.report;
                reportFileType = (data.file_type || (qualityReport && qualityReport.file_type) || 'txt').toLowerCase();
                const summary = qualityReport.summary || {};
                allTotalItems = data.total_items ?? qualityReport.total_items ?? summary.total ?? 0;
                reportChapters = Array.isArray(data.chapters) ? data.chapters : (Array.isArray(qualityReport.chapters) ? qualityReport.chapters : []);
                const bookTitle = _extractCleanBookTitle(qualityReport.output_file, taskId, 1);
                bookMetaByTaskId.set(taskId, { volNum: 1, title: bookTitle, fileType: reportFileType });
                _syncAiSuggestionsFromReport(qualityReport.ai_suggestions, taskId);
                problemParagraphs = (qualityReport.all_paragraphs || qualityReport.low_quality_paragraphs || [])
                    .map(p => _normalizeReportParagraph(p, taskId, 1, bookTitle));
                suspectedParagraphs = (qualityReport.suspected_false_positives || [])
                    .map(p => _normalizeReportParagraph(p, taskId, 1, bookTitle));
                fetchProjectGlossary(taskId).then(gl => {
                    _renderGlossaryConflictBanner(gl);
                    _recomputeLiveReportSummary();
                    if (currentFilter === 'glossary' || currentFilter === 'low') {
                        applyFilter(currentFilter);
                    }
                }).catch(() => {});
                lastCheckedIndex = null;
                updateUnsavedBanner();

                if (allSectionExpanded) {
                    await expandAllParagraphs(true);
                } else {
                    allParagraphs = [...problemParagraphs];
                    displayReport();
                }
            } else {
                throw new Error(data.error || '加載失敗');
            }
            return;
        }

        // Multi-volume batch quality check
        const fetched = await Promise.all(taskIds.map(async (tid, idx) => {
            const resp = await qcFetch(`${API_BASE}/quality-report/${encodeURIComponent(tid)}?mode=problems`);
            handleAuthRedirect(resp);
            const data = await parseJsonResponse(resp);
            return { tid, volNum: idx + 1, data };
        }));

        let aggTotal = 0;
        let aggProblem = 0;
        let aggMissed = 0;
        let aggAnomaly = 0;
        let aggGlossary = 0;
        let aggSuspected = 0;
        let aggRetried = 0;
        const combinedProblems = [];
        const combinedSuspected = [];
        const chapterSet = new Set();
        bookMetaByTaskId.clear();

        fetched.forEach(({ tid, volNum, data }) => {
            if (!data || data.status !== 'success') return;
            const rep = data.report || {};
            const sum = rep.summary || {};
            const fType = (data.file_type || rep.file_type || 'txt').toLowerCase();
            const title = _extractCleanBookTitle(rep.output_file, tid, volNum);
            bookMetaByTaskId.set(tid, { volNum, title, fileType: fType, tocAudit: rep.toc_audit || null });
            _syncAiSuggestionsFromReport(rep.ai_suggestions, tid);

            aggTotal += (data.total_items ?? rep.total_items ?? sum.total ?? 0);
            aggProblem += (sum.problem_count ?? sum.low_quality_count ?? 0);
            aggMissed += (sum.missed_count ?? 0);
            aggAnomaly += (sum.anomaly_count ?? 0);
            aggGlossary += (sum.glossary_count ?? 0);
            aggSuspected += (sum.suspected_false_positive_count ?? 0);
            aggRetried += ((rep.stats && rep.stats.retried) || 0);
            (data.chapters || rep.chapters || []).forEach(c => chapterSet.add(c));

            const probs = rep.all_paragraphs || rep.low_quality_paragraphs || [];
            probs.forEach(p => {
                combinedProblems.push(_normalizeReportParagraph(p, tid, volNum, title));
            });
            (rep.suspected_false_positives || []).forEach(p => {
                combinedSuspected.push(_normalizeReportParagraph(p, tid, volNum, title));
            });
        });

        const lowPct = aggTotal > 0 ? (aggProblem / aggTotal) * 100 : 0;
        reportFileType = 'zip';
        allTotalItems = aggTotal;
        reportChapters = Array.from(chapterSet);
        qualityReport = {
            file_type: 'zip',
            stats: { retried: aggRetried },
            summary: {
                total: aggTotal,
                problem_count: aggProblem,
                low_quality_count: aggProblem,
                missed_count: aggMissed,
                anomaly_count: aggAnomaly,
                glossary_count: aggGlossary,
                suspected_false_positive_count: aggSuspected,
                low_quality_percent: lowPct
            }
        };
        problemParagraphs = combinedProblems;
        suspectedParagraphs = combinedSuspected;
        allSectionExpanded = false;
        allParagraphs = [...problemParagraphs];
        lastCheckedIndex = null;
        updateUnsavedBanner();
        displayReport();
        Promise.all(taskIds.map(tid => fetchProjectGlossary(tid))).then(() => {
            _recomputeLiveReportSummary();
            if (currentFilter === 'glossary' || currentFilter === 'low') {
                applyFilter(currentFilter);
            }
        }).catch(() => {});
    } catch (error) {
        console.error('加載質量報告失敗:', error);
        showToast(`加載失敗: ${error.message}`, 'error');
        showEmptyState('無法載入質量報告', error.message || '找不到對應的校對資料');
    }
}

async function expandAllParagraphs(skipScroll = false) {
    try {
        const toggleBtn = document.getElementById('toggleAllParagraphsBtn');
        if (toggleBtn) {
            toggleBtn.disabled = true;
            toggleBtn.textContent = '載入全部段落中...';
        }
        const resp = await qcFetch(
            `${API_BASE}/quality-report/${encodeURIComponent(taskId)}?mode=all&offset=0&limit=${QC_PAGE_LIMIT}`
        );
        handleAuthRedirect(resp);
        const data = await parseJsonResponse(resp);
        const report = data.report || {};
        allTotalItems = data.total_items ?? report.total_items ?? allTotalItems;
        const pageItems = (report.all_paragraphs || []).map(_normalizeReportParagraph);
        allSectionExpanded = true;
        currentFilter = 'all';
        allOffset = pageItems.length;
        allHasMore = Boolean(data.has_more ?? report.has_more);
        allParagraphs = pageItems;
        lastCheckedIndex = null;
        document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
        displayReport();
        if (!skipScroll) {
            document.getElementById('paragraphList')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
    } catch (error) {
        showToast(`載入全部段落失敗: ${error.message}`, 'error');
    } finally {
        const toggleBtn = document.getElementById('toggleAllParagraphsBtn');
        if (toggleBtn) toggleBtn.disabled = false;
        _updateAllToggleButtons();
    }
}

async function loadMoreAllParagraphs() {
    if (!allHasMore) return;
    const loadMoreBtn = document.getElementById('loadMoreBtn');
    if (loadMoreBtn) {
        loadMoreBtn.disabled = true;
        loadMoreBtn.textContent = '載入中...';
    }
    try {
        const resp = await qcFetch(
            `${API_BASE}/quality-report/${encodeURIComponent(taskId)}?mode=all&offset=${allOffset}&limit=${QC_PAGE_LIMIT}`
        );
        handleAuthRedirect(resp);
        const data = await parseJsonResponse(resp);
        const report = data.report || {};
        allTotalItems = data.total_items ?? report.total_items ?? allTotalItems;
        const nextItems = (report.all_paragraphs || []).map(_normalizeReportParagraph);
        const existingIdx = new Set(allParagraphs.map(p => p.index));
        nextItems.forEach(item => {
            if (!existingIdx.has(item.index)) {
                allParagraphs.push(item);
                existingIdx.add(item.index);
            }
        });
        allOffset += nextItems.length;
        allHasMore = Boolean(data.has_more ?? report.has_more);
        applyFilter('all');
    } catch (error) {
        showToast(`載入更多失敗: ${error.message}`, 'error');
    } finally {
        _updateAllToggleButtons();
    }
}

function collapseAllParagraphs() {
    allSectionExpanded = false;
    allOffset = 0;
    allHasMore = false;
    allParagraphs = problemParagraphs.map(_normalizeReportParagraph);
    lastCheckedIndex = null;
    if (currentFilter === 'all') {
        currentFilter = 'low';
    }
    document.querySelectorAll('.filter-btn').forEach(b => {
        b.classList.toggle('active', b.dataset.filter === currentFilter);
    });
    _updateAllToggleButtons();
    applyFilter(currentFilter);
}

function toggleAllParagraphs() {
    if (allSectionExpanded) {
        collapseAllParagraphs();
    } else {
        expandAllParagraphs(false);
    }
}

function _populateChapterFilter() {
    const sel = document.getElementById('qcChapterFilter');
    if (!sel) return;
    const chapterSet = new Set(reportChapters || []);
    allParagraphs.forEach(p => {
        if (p.chapter_href) chapterSet.add(p.chapter_href);
    });
    const chapters = Array.from(chapterSet).sort();
    if (chapters.length === 0) {
        sel.style.display = 'none';
        selectedChapter = '';
        return;
    }
    const prev = selectedChapter;
    sel.innerHTML = '<option value="">全部章節</option>' +
        chapters.map(ch => {
            const shortName = ch.split('/').pop() || ch;
            return `<option value="${escapeHtml(ch)}">${escapeHtml(shortName)}</option>`;
        }).join('');
    sel.value = chapters.includes(prev) ? prev : '';
    selectedChapter = sel.value;
    sel.style.display = 'inline-block';
}

function _updateFilterCounts() {
    const summary = (qualityReport && qualityReport.summary) || {};
    const activeProblems = problemParagraphs.filter(p => !p.dismissed);

    const lowCount = summary.problem_count ?? summary.low_quality_count ?? activeProblems.length;
    const missedCount = summary.missed_count ?? activeProblems.filter(p => _isMissedType(p)).length;
    const anomalyCount = summary.anomaly_count ?? activeProblems.filter(p => (p.issue_types || []).some(t => t === 'anomaly' || t === 'placeholder')).length;
    const glossaryCount = activeProblems.length > 0
        ? activeProblems.filter(p => _hasVisibleGlossaryIssue(p, false)).length
        : (summary.glossary_count ?? 0);
    const glossaryPersonCount = activeProblems.length > 0
        ? activeProblems.filter(p => _hasVisibleGlossaryIssue(p, true)).length
        : (summary.glossary_person_count ?? 0);
    const lineBreakCount = activeProblems.filter(p => (p.issue_types || []).some(t => t === 'line_break' || t === 'punctuation' || t === 'inline_boundary')).length;
    const suspectedCount = Array.isArray(suspectedParagraphs)
        ? suspectedParagraphs.filter(p => !p.dismissed).length
        : (summary.suspected_false_positive_count ?? 0);
    const aiSuggCount = Array.from(aiSuggestionsMap.values()).filter(s => s && s.status === 'pending').length;

    const cLow = document.getElementById('countLow');
    const cMissed = document.getElementById('countMissed');
    const cAnomaly = document.getElementById('countAnomaly');
    const cGlossary = document.getElementById('countGlossary');
    const cGlossaryPerson = document.getElementById('countGlossaryPerson');
    const cLineBreak = document.getElementById('countLineBreak');
    const cSuspected = document.getElementById('countSuspected');
    const cAiSugg = document.getElementById('countAiSuggestion');
    if (cLow) cLow.textContent = lowCount;
    if (cMissed) cMissed.textContent = missedCount;
    if (cAnomaly) cAnomaly.textContent = anomalyCount;
    if (cGlossary) cGlossary.textContent = glossaryCount;
    if (cGlossaryPerson) cGlossaryPerson.textContent = glossaryPersonCount;
    if (cLineBreak) cLineBreak.textContent = lineBreakCount;
    if (cSuspected) cSuspected.textContent = suspectedCount;
    if (cAiSugg) cAiSugg.textContent = aiSuggCount;
    _updateAiReviewBar();
}

function _populateBookFilter() {
    const sel = document.getElementById('qcBookFilter');
    if (!sel) return;
    if (!isMultiBookMode || bookMetaByTaskId.size <= 1) {
        sel.style.display = 'none';
        selectedBookTaskId = '';
        return;
    }
    const prev = selectedBookTaskId;
    sel.innerHTML = `<option value="">全部卷 (${bookMetaByTaskId.size} 卷)</option>` +
        Array.from(bookMetaByTaskId.entries()).map(([tid, meta]) =>
            `<option value="${escapeHtml(tid)}">第 ${meta.volNum} 卷 · ${escapeHtml(meta.title)}</option>`
        ).join('');
    sel.value = bookMetaByTaskId.has(prev) ? prev : '';
    selectedBookTaskId = sel.value;
    sel.style.display = 'inline-block';
}

function _renderQcTocAuditBanner() {
    const banner = document.getElementById('qcTocAuditBanner');
    const textEl = document.getElementById('qcTocAuditText');
    if (!banner || !textEl) return;

    const issueEntries = [];
    if (isMultiBookMode) {
        bookMetaByTaskId.forEach((meta, tid) => {
            if (meta.fileType === 'epub' && meta.tocAudit && meta.tocAudit.has_issues) {
                issueEntries.push({ tid, title: meta.title, audit: meta.tocAudit });
            }
        });
    } else if (reportFileType === 'epub' && qualityReport && qualityReport.toc_audit && qualityReport.toc_audit.has_issues) {
        issueEntries.push({ tid: currentTaskId, title: '', audit: qualityReport.toc_audit });
    }

    if (!issueEntries.length) {
        banner.style.display = 'none';
        return;
    }
    const totalUntrans = issueEntries.reduce((s, e) => s + (e.audit.untranslated_count || 0), 0);
    const totalIncon = issueEntries.reduce((s, e) => s + (e.audit.inconsistent_count || 0), 0);
    const titleUntransCount = issueEntries.filter(e => e.audit.book_title_untranslated).length;
    const parts = [];
    if (titleUntransCount) parts.push(`${titleUntransCount} 冊書名未翻譯`);
    if (totalUntrans) parts.push(`目錄名漏翻共 ${totalUntrans} 章`);
    if (totalIncon) parts.push(`目錄譯名／標點不統一 ${totalIncon} 章`);
    textEl.textContent = `EPUB 目錄／書名檢查：${parts.join('、')}`;
    banner.style.display = 'flex';
}

async function qcUnifyTocTitles() {
    const btn = document.getElementById('btnQcUnifyToc');
    const targets = [];
    if (isMultiBookMode) {
        bookMetaByTaskId.forEach((meta, tid) => {
            if (meta.fileType === 'epub' && meta.tocAudit && meta.tocAudit.has_issues) {
                targets.push(tid);
            }
        });
    } else if (currentTaskId) {
        targets.push(currentTaskId);
    }
    if (!targets.length) return;
    if (btn) {
        btn.disabled = true;
        btn.textContent = 'AI 統一寫回中...';
    }
    try {
        let totalUpdated = 0;
        for (const tid of targets) {
            const resp = await fetch('/api/epub/unify-toc-titles', {
                method: 'POST',
                headers: getAuthHeaders({ 'Content-Type': 'application/json' }),
                body: JSON.stringify({ task_id: tid, apply_to_file: true }),
            });
            const data = await resp.json();
            if (!resp.ok || data.status !== 'success') {
                throw new Error(data.error || '目錄統一失敗');
            }
            totalUpdated += Number(data.changed_count || 0);
            if (!isMultiBookMode && qualityReport) {
                qualityReport.toc_audit = data.toc_audit;
            } else if (bookMetaByTaskId.has(tid)) {
                bookMetaByTaskId.get(tid).tocAudit = data.toc_audit;
            }
        }
        _renderQcTocAuditBanner();
        showToast(`已完成統一並寫回 EPUB（共更新 ${totalUpdated} 個章節目錄）`);
    } catch (err) {
        showToast('目錄統一失敗：' + (err.message || err));
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = 'AI 一鍵統一書名／目錄並寫回';
        }
    }
}

function onBookFilterChange(tidVal) {
    selectedBookTaskId = tidVal || '';
    applyFilter(currentFilter);
}

function displayReport() {
    document.getElementById('loading').style.display = 'none';

    const stats = qualityReport.stats || {};
    const summary = qualityReport.summary || {};
    const problemCount = summary.problem_count ?? summary.low_quality_count ?? 0;

    document.getElementById('totalCount').textContent = summary.total ?? allTotalItems ?? 0;
    document.getElementById('lowQualityCount').textContent = problemCount;
    document.getElementById('retriedCount').textContent = stats.retried || 0;
    document.getElementById('qualityPercent').textContent =
        `${(100 - (summary.low_quality_percent || 0)).toFixed(1)}%`;

    document.getElementById('statsBar').style.display = 'block';
    document.getElementById('filterBar').style.display = 'flex';
    document.getElementById('actionBar').style.display = 'flex';

    _updateFilterCounts();
    _renderQcTocAuditBanner();
    _populateBookFilter();
    _populateChapterFilter();

    const missedBtn = document.getElementById('batchRetryMissedBtn');
    if (missedBtn) {
        const missedTotal = summary.missed_count ?? problemParagraphs.filter(p => !p.dismissed && _isMissedType(p)).length;
        missedBtn.disabled = missedTotal === 0;
        missedBtn.textContent = missedTotal > 0 ? `批次重譯漏翻段落 (${missedTotal})` : '批次重譯漏翻段落';
    }

    const dlBtn = document.getElementById('downloadBtn');
    if (dlBtn) {
        dlBtn.textContent = isMultiBookMode
            ? `下載全部修訂後 ZIP (${taskIds.length} 卷)`
            : (reportFileType === 'epub' ? '下載修訂後 EPUB' : '下載修訂後 TXT');
    }

    const repairBtn = document.getElementById('repairEpubBtn');
    if (repairBtn) {
        const hasEpub = reportFileType === 'epub'
            || Array.from(bookMetaByTaskId.values()).some(m => m && m.fileType === 'epub');
        repairBtn.style.display = hasEpub ? 'inline-flex' : 'none';
    }

    updateUnsavedBanner();
    _updateAllToggleButtons();
    applyFilter(currentFilter);
}

function _normConf(p) {
    const raw = p && p.confidence !== undefined && p.confidence !== null ? Number(p.confidence) : 1.0;
    return raw > 1 ? raw / 100.0 : raw;
}

function _isMissedType(p) {
    const types = Array.isArray(p.issue_types) ? p.issue_types : [];
    return types.some(t => t === 'untranslated' || t === 'hangul_leak' || t === 'empty' || t === 'truncated');
}

function _isProblemPara(p) {
    const visibleIssues = _getVisibleIssuesForPara(p);
    return visibleIssues.length > 0 || _normConf(p) < 0.80;
}

function _syncGlossaryPersonOptionUI() {
    const cb = document.getElementById('glossaryPersonOnlyCheckbox');
    const label = document.getElementById('glossaryPersonOnlyLabel');
    if (cb) cb.checked = Boolean(glossaryPersonOnly);
    if (label) {
        label.classList.toggle('is-active', Boolean(glossaryPersonOnly && currentFilter === 'glossary'));
    }
}

function onGlossaryPersonOnlyChange(checked) {
    glossaryPersonOnly = Boolean(checked);
    if (glossaryPersonOnly && currentFilter !== 'glossary') {
        if (allSectionExpanded) {
            allSectionExpanded = false;
            allOffset = 0;
            allHasMore = false;
            allParagraphs = problemParagraphs.map(_normalizeReportParagraph);
            _updateAllToggleButtons();
        }
        document.querySelectorAll('.filter-btn').forEach(b => {
            b.classList.toggle('active', b.dataset.filter === 'glossary');
        });
        lastCheckedIndex = null;
        applyFilter('glossary');
        return;
    }
    _syncGlossaryPersonOptionUI();
    if (currentFilter === 'glossary') {
        applyFilter('glossary');
    }
}

function onChapterFilterChange(chapterVal) {
    selectedChapter = chapterVal || '';
    applyFilter(currentFilter);
}

function applyFilter(filter) {
    currentFilter = filter;

    if (filter === 'all') {
        filteredParagraphs = [...allParagraphs];
    } else if (filter === 'low') {
        filteredParagraphs = allParagraphs
            .filter(p => !p.dismissed && _isProblemPara(p))
            .sort((a, b) => _normConf(a) - _normConf(b));
    } else if (filter === 'missed') {
        filteredParagraphs = allParagraphs
            .filter(p => !p.dismissed && _isMissedType(p))
            .sort((a, b) => _normConf(a) - _normConf(b));
    } else if (filter === 'anomaly') {
        filteredParagraphs = allParagraphs
            .filter(p => !p.dismissed && (p.issue_types || []).some(t => t === 'anomaly' || t === 'placeholder'))
            .sort((a, b) => _normConf(a) - _normConf(b));
    } else if (filter === 'glossary') {
        filteredParagraphs = allParagraphs
            .filter(p => _hasVisibleGlossaryIssue(p, glossaryPersonOnly))
            .sort((a, b) => _normConf(a) - _normConf(b));
    } else if (filter === 'line_break') {
        filteredParagraphs = allParagraphs
            .filter(p => !p.dismissed && (p.issue_types || []).some(t => t === 'line_break' || t === 'punctuation' || t === 'inline_boundary'))
            .sort((a, b) => _normConf(a) - _normConf(b));
    } else if (filter === 'suspected') {
        const pool = (Array.isArray(suspectedParagraphs) && suspectedParagraphs.length > 0)
            ? suspectedParagraphs
            : allParagraphs.filter(p => (p.issue_types || []).includes('false_positive_suspect'));
        filteredParagraphs = pool.filter(p => !p.dismissed);
    } else if (filter === 'ai_suggestion') {
        filteredParagraphs = allParagraphs
            .filter(p => {
                const u = p._uid || _makeParaUid(p._taskId || taskId, p.index);
                const s = aiSuggestionsMap.get(u);
                return s && s.status === 'pending';
            });
    } else if (filter === 'high') {
        filteredParagraphs = allParagraphs.filter(p => !_isProblemPara(p));
    }

    if (selectedBookTaskId) {
        filteredParagraphs = filteredParagraphs.filter(p => (p._taskId || taskId) === selectedBookTaskId);
    }

    if (selectedChapter) {
        filteredParagraphs = filteredParagraphs.filter(p => p.chapter_href === selectedChapter);
    }

    _syncGlossaryPersonOptionUI();
    renderParagraphs();
}

const _ISSUE_BADGE_MAP = {
    untranslated: { label: '原文未翻譯', cls: 'qc-issue-crimson' },
    hangul_leak: { label: '韓文殘留', cls: 'qc-issue-crimson' },
    empty: { label: '譯文空白', cls: 'qc-issue-crimson' },
    anomaly: { label: '模型異常', cls: 'qc-issue-crimson' },
    truncated: { label: '疑似嚴重漏翻', cls: 'qc-issue-amber' },
    over_expanded: { label: '譯文異常膨脹', cls: 'qc-issue-amber' },
    placeholder: { label: '佔位符異常', cls: 'qc-issue-amber' },
    glossary: { label: '術語不一致', cls: 'qc-issue-amber' },
    line_break: { label: '換行漂移', cls: 'qc-issue-amber' },
    punctuation: { label: '標點差異大', cls: 'qc-issue-amber' },
    inline_boundary: { label: '行內格式不符', cls: 'qc-issue-amber' },
    false_positive_suspect: { label: '疑似誤判', cls: 'qc-issue-sage' }
};

function _renderIssueBadges(para) {
    const types = Array.isArray(para.issue_types) ? para.issue_types : [];
    const showGlossaryBadge = types.includes('glossary')
        ? _hasVisibleGlossaryIssue({ ...para, dismissed: false }, false)
        : false;
    const badges = types
        .filter(t => t !== 'glossary' || showGlossaryBadge)
        .map(t => _ISSUE_BADGE_MAP[t])
        .filter(Boolean)
        .map(b => `<span class="qc-issue-badge ${b.cls}">${escapeHtml(b.label)}</span>`);
    if (para.dismissed) {
        badges.push('<span class="qc-issue-badge qc-issue-sage">已忽略</span>');
    } else if (para.edited && types.length === 0 && (para.issues || []).length === 0) {
        badges.push('<span class="qc-issue-badge qc-issue-sage">已修訂</span>');
    }
    return badges.join('');
}

function _escSelectorVal(val) {
    return String(val).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
}

function _escapeAttr(val) {
    return escapeHtml(val).replace(/"/g, '&quot;');
}

function _renderContextDrawerHtml(para) {
    const uid = (para && para._uid) || _makeParaUid((para && para._taskId) || taskId, para && para.index);
    const centerIndex = para ? para.index : 0;
    const ownerTaskId = (para && para._taskId) || taskId;
    if (!expandedContextIndices.has(uid)) return '';
    const items = contextDrawerCache.get(uid);
    if (!items) {
        return '<div class="qc-context-drawer"><div style="font-size:12px;color:var(--text-muted);">載入前後文中...</div></div>';
    }
    if (!items.length) {
        return '<div class="qc-context-drawer"><div style="font-size:12px;color:var(--text-muted);">無前後文資料</div></div>';
    }
    const blockUids = items
        .filter(it => it && it.index !== undefined && it.index !== null)
        .map(it => _makeParaUid(ownerTaskId, it.index));
    const blockUidsAttr = _escapeAttr(JSON.stringify(blockUids));
    const rowsHtml = items.map(it => {
        const isCurr = it.index === centerIndex;
        const ch = it.chapter_href ? ` · ${escapeHtml(it.chapter_href.split('/').pop() || it.chapter_href)}` : '';
        return `
            <div class="qc-context-row ${isCurr ? 'is-current' : ''}">
                <div class="qc-context-meta">#${it.index + 1}${ch}${isCurr ? '（目前段落）' : ''}</div>
                <div class="qc-context-grid">
                    <div style="color:var(--text-muted);">${escapeHtml(it.source_text || '')}</div>
                    <div>${escapeHtml(it.translated_text || '')}</div>
                </div>
            </div>
        `;
    }).join('');

    return `
        <div class="qc-context-drawer">
            <div class="qc-context-header">
                <span>前後文預覽（±2 段）</span>
                <button type="button" class="btn btn-secondary" style="padding:4px 10px;font-size:12px;" onclick="selectContextBlock(${blockUidsAttr})">選取此區間重譯</button>
            </div>
            ${rowsHtml}
        </div>
    `;
}

function renderParagraphs() {
    const container = document.getElementById('paragraphList');
    container.innerHTML = '';

    if (filteredParagraphs.length === 0) {
        const summary = (qualityReport && qualityReport.summary) || {};
        const problemCount = summary.problem_count ?? summary.low_quality_count ?? 0;
        if (!allSectionExpanded && problemCount === 0 && currentFilter === 'low' && !selectedChapter) {
            container.innerHTML = `
                <div class="qc-clean-state">
                    <h3>太好了！未發現漏翻或品質問題段落。</h3>
                    <p>全書共 ${allTotalItems} 個段落皆通過品質檢查。</p>
                    <button type="button" class="btn btn-secondary" onclick="expandAllParagraphs(false)">展開全部段落（共 ${allTotalItems} 段）</button>
                </div>
            `;
        } else {
            container.innerHTML = '<div class="empty-state"><p>沒有符合條件的段落</p></div>';
        }
        updateSelectedCount();
        _updateAllToggleButtons();
        return;
    }

    filteredParagraphs.forEach(para => {
        const uid = para._uid || _makeParaUid(para._taskId || taskId, para.index);
        const uidAttr = _escapeAttr(uid);
        const confidence = _normConf(para);
        const isProblem = _isProblemPara(para);
        const isSevere = isProblem && confidence < 0.80;
        const isWarning = isProblem && confidence >= 0.80;
        const isSelected = selectedIndices.has(uid);
        const isDismissed = Boolean(para.dismissed);

        const item = document.createElement('div');
        item.className = [
            'paragraph-item',
            isSevere ? 'low-quality' : (isWarning ? 'warning-quality' : ''),
            isDismissed ? 'dismissed-item' : '',
            isSelected ? 'selected' : ''
        ].filter(Boolean).join(' ');
        item.dataset.uid = uid;
        item.dataset.index = para.index;

        const bookBadgeHtml = isMultiBookMode
            ? `<span class="chapter-tag" style="background: var(--accent-soft, #EFE6D8); color: var(--accent, #2F5241); font-weight: 600;" title="${_escapeAttr(para._bookTitle || '')}">第 ${para._volNum || 1} 卷 · ${escapeHtml(para._bookTitle || para._taskId || '')}</span>`
            : '';
        const chapterLabel = para.chapter_href
            ? `<span class="chapter-tag" title="${_escapeAttr(para.chapter_href)}">${escapeHtml(para.chapter_href.split('/').pop() || para.chapter_href)}</span>`
            : '';
        const issueBadges = _renderIssueBadges(para);
        const visibleIssues = _getVisibleIssuesForPara(para);
        const issueDetailHtml = visibleIssues.length > 0
            ? `<div class="qc-issue-detail">${escapeHtml(visibleIssues.join('；'))}</div>`
            : '';
        const dismissBtnHtml = isProblem && !isDismissed
            ? `<button type="button" class="btn-small btn-dismiss" data-action="dismiss" data-uid="${uidAttr}" data-index="${para.index}">忽略此項</button>`
            : (isDismissed
                ? `<button type="button" class="btn-small btn-dismiss" data-action="undismiss" data-uid="${uidAttr}" data-index="${para.index}">取消忽略</button>`
                : '');
        const ctxOpen = expandedContextIndices.has(uid);
        const ctxBtnHtml = `<button type="button" class="btn-small btn-context" data-action="context" data-uid="${uidAttr}" data-index="${para.index}">${ctxOpen ? '收起前後文' : '查看前後文'}</button>`;
        const ctxDrawerHtml = _renderContextDrawerHtml(para);
        const cardStatus = cardStatusMap.get(uid);
        const cardStatusCls = cardStatus
            ? (cardStatus.tone === 'loading' ? 'is-loading' : (cardStatus.tone === 'error' ? 'is-error' : 'is-success'))
            : '';
        const cardStatusHtml = `<span class="qc-card-status ${cardStatusCls}" data-status-uid="${uidAttr}" data-status-index="${para.index}" title="${cardStatus ? _escapeAttr(cardStatus.text) : ''}" style="${cardStatus ? '' : 'display:none;'}">${cardStatus ? escapeHtml(cardStatus.text) : ''}</span>`;

        const aiSugg = aiSuggestionsMap.get(uid);
        const aiBoxHtml = (aiSugg && aiSugg.status === 'pending')
            ? `
                <div class="qc-ai-suggestion-box">
                    <div class="qc-ai-suggestion-head">
                        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                            <span class="qc-ai-issue-tag">AI 建議 · ${escapeHtml(aiSugg.issue || 'revision')}</span>
                            <span class="qc-ai-reason">${escapeHtml(aiSugg.reason || '建議修訂譯文')}</span>
                        </div>
                    </div>
                    <div class="qc-ai-suggestion-text">${escapeHtml(aiSugg.suggested_dst || '')}</div>
                    <div class="qc-ai-suggestion-btns">
                        <button type="button" class="btn-small btn-save" onclick="acceptAiSuggestion('${uidAttr}')">套用建議</button>
                        <button type="button" class="btn-small btn-dismiss" onclick="dismissAiSuggestion('${uidAttr}')">略過</button>
                    </div>
                </div>
            `
            : '';

        item.innerHTML = `
            <div class="paragraph-header">
                <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap;">
                    <input type="checkbox" class="checkbox" data-uid="${uidAttr}" data-index="${para.index}" ${isSelected ? 'checked' : ''}>
                    ${bookBadgeHtml}
                    <span class="paragraph-index">#${para.index + 1}</span>
                    ${chapterLabel}
                    ${issueBadges}
                </div>
                <span class="confidence-badge confidence-${getConfidenceLevel(confidence)}">
                    置信度 ${(confidence * 100).toFixed(0)}%
                </span>
            </div>
            ${issueDetailHtml}
            <div class="paragraph-content">
                <div class="text-box original">
                    <label>原文</label>
                    <textarea readonly>${escapeHtml(para.original || para.source_text || para.text)}</textarea>
                </div>
                <div class="text-box translation">
                    <label>譯文</label>
                    <textarea data-uid="${uidAttr}" data-index="${para.index}">${escapeHtml(para.text ?? para.translated_text ?? '')}</textarea>
                </div>
            </div>
            ${aiBoxHtml}
            <div class="paragraph-actions">
                <button class="btn-small btn-retry" data-uid="${uidAttr}" data-index="${para.index}">重新翻譯</button>
                <button class="btn-small btn-save" data-uid="${uidAttr}" data-index="${para.index}">暫存修訂</button>
                ${ctxBtnHtml}
                ${dismissBtnHtml}
                ${cardStatusHtml}
            </div>
            ${ctxDrawerHtml}
        `;

        container.appendChild(item);
    });

    updateSelectedCount();
    _updateAllToggleButtons();
}

function getConfidenceLevel(confidence) {
    if (confidence >= 0.8) return 'high';
    if (confidence >= 0.5) return 'medium';
    return 'low';
}

function setupEventListeners() {
    document.querySelectorAll('.filter-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            if (allSectionExpanded) {
                allSectionExpanded = false;
                allOffset = 0;
                allHasMore = false;
                allParagraphs = problemParagraphs.map(_normalizeReportParagraph);
                _updateAllToggleButtons();
            }
            document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            if (btn.dataset.filter !== 'glossary') {
                glossaryPersonOnly = false;
            }
            lastCheckedIndex = null;
            applyFilter(btn.dataset.filter);
        });
    });

    document.getElementById('batchRetryBtn').addEventListener('click', batchRetry);
    document.getElementById('saveAllBtn').addEventListener('click', saveAll);
    document.getElementById('downloadBtn').addEventListener('click', downloadFile);

    document.getElementById('paragraphList').addEventListener('click', async (e) => {
        const target = e.target;

        if (target.classList.contains('checkbox')) {
            const uid = target.dataset.uid || String(target.dataset.index || '');
            const shouldCheck = target.checked;
            if (e.shiftKey && lastCheckedIndex !== null && lastCheckedIndex !== uid) {
                const visible = filteredParagraphs.map(p => p._uid || _makeParaUid(p._taskId || taskId, p.index));
                const startPos = visible.indexOf(lastCheckedIndex);
                const endPos = visible.indexOf(uid);
                if (startPos !== -1 && endPos !== -1) {
                    const [lo, hi] = startPos < endPos ? [startPos, endPos] : [endPos, startPos];
                    for (let i = lo; i <= hi; i++) {
                        if (shouldCheck) {
                            selectedIndices.add(visible[i]);
                        } else {
                            selectedIndices.delete(visible[i]);
                        }
                    }
                }
            } else if (shouldCheck) {
                selectedIndices.add(uid);
            } else {
                selectedIndices.delete(uid);
            }
            lastCheckedIndex = uid;
            updateSelectedCount();
            renderParagraphs();
        }

        if (target.classList.contains('btn-retry')) {
            const uid = target.dataset.uid || String(target.dataset.index || '');
            await retryParagraph(uid);
        }

        if (target.classList.contains('btn-save')) {
            const uid = target.dataset.uid || String(target.dataset.index || '');
            await saveParagraph(uid);
        }

        if (target.dataset.action === 'context') {
            const uid = target.dataset.uid || String(target.dataset.index || '');
            await toggleContextDrawer(uid);
        }

        if (target.dataset.action === 'dismiss') {
            const uid = target.dataset.uid || String(target.dataset.index || '');
            await dismissParagraph(uid, true);
        }

        if (target.dataset.action === 'undismiss') {
            const uid = target.dataset.uid || String(target.dataset.index || '');
            await dismissParagraph(uid, false);
        }
    });

    document.getElementById('paragraphList').addEventListener('input', (e) => {
        const target = e.target;
        if (target.tagName === 'TEXTAREA' && (target.dataset.uid !== undefined || target.dataset.index !== undefined)) {
            const uid = target.dataset.uid || String(target.dataset.index || '');
            const para = _findParaByUid(uid);
            if (!para) return;
            const paraUid = para._uid || uid;
            const newText = target.value;
            para.text = newText;
            para.translated_text = newText;
            dirtyIndices.add(paraUid);
            dirtyOverrides.set(paraUid, {
                ...(dirtyOverrides.get(paraUid) || {}),
                text: newText,
                translated_text: newText
            });
            updateUnsavedBanner();
        }
    });
}

function toggleSelectAllVisible(checked) {
    filteredParagraphs.forEach(p => {
        const uid = p._uid || _makeParaUid(p._taskId || taskId, p.index);
        if (checked) {
            selectedIndices.add(uid);
        } else {
            selectedIndices.delete(uid);
        }
    });
    updateSelectedCount();
    renderParagraphs();
}

function updateSelectedCount() {
    const count = selectedIndices.size;
    document.getElementById('selectedCount').textContent =
        count > 0 ? `已選中 ${count} 段` : '';
    document.getElementById('batchRetryBtn').disabled = count === 0;
    const selectAllCb = document.getElementById('selectAllVisibleCheckbox');
    if (selectAllCb) {
        selectAllCb.checked = filteredParagraphs.length > 0 && filteredParagraphs.every(p => selectedIndices.has(p._uid || _makeParaUid(p._taskId || taskId, p.index)));
    }
    if (count === 0) {
        _qcSetResumeState(null);
    }
}

async function toggleContextDrawer(uidKey) {
    const para = _findParaByUid(uidKey);
    const uid = para ? para._uid : String(uidKey);
    const targetTaskId = (para && para._taskId) || taskId;
    const index = para ? para.index : parseInt(String(uid).split('::').pop(), 10);

    if (expandedContextIndices.has(uid)) {
        expandedContextIndices.delete(uid);
        renderParagraphs();
        return;
    }
    expandedContextIndices.add(uid);
    if (!contextDrawerCache.has(uid)) {
        renderParagraphs();
        try {
            const resp = await qcFetch(
                `${API_BASE}/quality-report/${encodeURIComponent(targetTaskId)}/context?index=${encodeURIComponent(index)}&radius=2`
            );
            handleAuthRedirect(resp);
            const data = await parseJsonResponse(resp);
            const items = data.items || [];
            contextDrawerCache.set(uid, items);
            items.forEach(it => {
                if (it && it.index !== undefined) {
                    const itemUid = _makeParaUid(targetTaskId, it.index);
                    contextParagraphLookup.set(itemUid, {
                        _uid: itemUid,
                        _taskId: targetTaskId,
                        _volNum: para ? para._volNum : 1,
                        _bookTitle: para ? para._bookTitle : '',
                        index: it.index,
                        chapter_href: it.chapter_href,
                        original: it.source_text || '',
                        text: it.translated_text || '',
                        translated_text: it.translated_text || ''
                    });
                }
            });
        } catch (err) {
            expandedContextIndices.delete(uid);
            showToast(`無法載入前後文: ${err.message}`, 'error');
        }
    }
    renderParagraphs();
}

function selectContextBlock(uids) {
    (uids || []).forEach(u => selectedIndices.add(String(u)));
    updateSelectedCount();
    renderParagraphs();
    showToast(`已選取 ${(uids || []).length} 段前後文加入重譯佇列`, 'info');
}

async function dismissParagraph(uidKey, dismissed = true) {
    const para = _findParaByUid(uidKey);
    const uid = para ? para._uid : String(uidKey);
    const targetTaskId = (para && para._taskId) || taskId;
    const index = para ? para.index : parseInt(String(uid).split('::').pop(), 10);
    const labelPrefix = (isMultiBookMode && para && para._volNum) ? `第 ${para._volNum} 卷 #${index + 1}` : `#${index + 1}`;
    try {
        const resp = await qcFetch(`${API_BASE}/quality-report/${encodeURIComponent(targetTaskId)}/dismiss`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ index, dismissed })
        });
        handleAuthRedirect(resp);
        const data = await parseJsonResponse(resp);
        if (data.status !== 'success') {
            throw new Error(data.error || '更新忽略狀態失敗');
        }
        if (!isMultiBookMode) {
            qualityReport.summary = data.summary || qualityReport.summary;
        }

        const updateItemFlag = (arr) => {
            const target = arr.find(p => (p._uid || _makeParaUid(p._taskId || taskId, p.index)) === uid);
            if (target) target.dismissed = dismissed;
        };
        updateItemFlag(allParagraphs);
        updateItemFlag(problemParagraphs);

        if (dismissed) {
            selectedIndices.delete(uid);
            lastDismissedUndo = uid;
            const undoBanner = document.getElementById('qcUndoBanner');
            const undoText = document.getElementById('qcUndoText');
            if (undoText) undoText.textContent = `已忽略段落 ${labelPrefix}（已從需校對統計中排除）`;
            if (undoBanner) undoBanner.style.display = 'flex';
            showToast(`已忽略段落 ${labelPrefix}`, 'success');
        } else {
            _hideUndoBanner();
            showToast(`已恢復顯示段落 ${labelPrefix}`, 'success');
        }
        if (isMultiBookMode) {
            _recomputeLiveReportSummary();
        }
        displayReport();
    } catch (err) {
        showToast(`操作失敗: ${err.message}`, 'error');
    }
}

async function undoLastDismiss() {
    if (lastDismissedUndo === null || lastDismissedUndo === undefined) return;
    const uid = lastDismissedUndo;
    await dismissParagraph(uid, false);
}

async function fetchProjectGlossary(targetTaskId = taskId) {
    const tid = targetTaskId || taskId;
    if (!tid) return [];
    if (projectGlossaryCache.has(tid)) {
        return projectGlossaryCache.get(tid);
    }
    try {
        const token = window.ktaleFirebase ? await window.ktaleFirebase.getIdToken() : null;
        if (!token) return [];
        const resp = await qcFetch(`${API_BASE}/projects/${encodeURIComponent(tid)}/glossary`);
        const data = await parseJsonResponse(resp);
        const list = data.glossary || [];
        projectGlossaryCache.set(tid, list);
        return list;
    } catch (e) {
        return [];
    }
}

function _qcSetResumeState(info) {
    const resumeBtn = document.getElementById('resumeQcBtn');
    const batchBtn = document.getElementById('batchRetryBtn');
    const hasMore = Boolean(info && info.taskId && (!info.total || info.done < info.total));
    qcStoppedTask = hasMore ? info : null;
    if (resumeBtn) {
        resumeBtn.style.display = hasMore ? 'inline-block' : 'none';
        resumeBtn.disabled = !hasMore;
        resumeBtn.textContent = '繼續檢查';
    }
    if (batchBtn) {
        batchBtn.classList.toggle('btn-primary', !hasMore);
        batchBtn.classList.toggle('btn-secondary', hasMore);
        batchBtn.textContent = hasMore ? '重新開始' : '批量重譯選中段落';
    }
}

function _qcSetStopState(isRunning, total = 0) {
    const stopBtn = document.getElementById('stopQcBtn');
    const resumeBtn = document.getElementById('resumeQcBtn');
    const batchBtn = document.getElementById('batchRetryBtn');
    const banner = document.getElementById('qcStopBanner');
    if (stopBtn) {
        stopBtn.style.display = isRunning ? 'inline-block' : 'none';
        stopBtn.disabled = !isRunning;
        stopBtn.textContent = '停止';
    }
    if (isRunning && resumeBtn) {
        resumeBtn.style.display = 'none';
        resumeBtn.disabled = true;
    }
    if (batchBtn) {
        batchBtn.disabled = isRunning || selectedIndices.size === 0;
    }
    if (isRunning && banner) {
        banner.style.display = 'none';
        banner.textContent = '';
    }
    if (!isRunning) {
        qcActiveTask = { taskId: null, controller: null, total: 0 };
    } else {
        qcActiveTask.total = total;
    }
}

function _qcShowStoppedBanner(done, total) {
    const banner = document.getElementById('qcStopBanner');
    const msg = `已手動停止（已完成 ${done}/${total}，已保留目前進度）`;
    if (banner) {
        banner.textContent = msg;
        banner.style.display = 'block';
    }
    showToast(msg, 'info');
}

async function qcStopActiveTask() {
    if (qcActiveBatchControllers.size > 0) {
        await stopBatchRetry();
        return;
    }
    const stopBtn = document.getElementById('stopQcBtn');
    if (stopBtn) {
        stopBtn.textContent = '正在停止...';
        stopBtn.disabled = true;
    }
    const { taskId: activeId, controller } = qcActiveTask;
    if (activeId) {
        try {
            const resp = await qcFetch(`${API_BASE}/tasks/${encodeURIComponent(activeId)}/stop`, { method: 'POST' });
            if (resp.ok) return;
        } catch (e) {}
    }
    if (controller) {
        try { controller.abort(); } catch (e) {}
    }
}

function _setCardStatus(uidKey, text, tone = 'loading') {
    const key = String(uidKey);
    if (text) {
        cardStatusMap.set(key, { text, tone });
    } else {
        cardStatusMap.delete(key);
    }
    const statusEl = document.querySelector(`.qc-card-status[data-status-uid="${_escSelectorVal(key)}"]`);
    if (statusEl) {
        statusEl.textContent = text || '';
        statusEl.title = text || '';
        statusEl.className = `qc-card-status ${tone === 'loading' ? 'is-loading' : (tone === 'error' ? 'is-error' : 'is-success')}`;
        statusEl.style.display = text ? 'inline-flex' : 'none';
    }
}

function _getParagraphContext(targetTaskId, index) {
    const tid = targetTaskId || taskId;
    const ctx = [];
    for (let i = index - 3; i < index; i++) {
        if (i < 0) continue;
        const itemUid = _makeParaUid(tid, i);
        const p = allParagraphs.find(item => (item._uid || _makeParaUid(item._taskId || taskId, item.index)) === itemUid)
            || contextParagraphLookup.get(itemUid)
            || (!isMultiBookMode ? contextParagraphLookup.get(i) : null);
        const text = p ? (p.original || p.text || '') : '';
        if (text) ctx.push(text);
    }
    return ctx;
}

function _qcEncodeKeysForHeader(raw) {
    return Array.from(new Set(
        String(raw || '').split(/[\r\n,;]+/).map(s => s.trim()).filter(Boolean)
    )).join(',');
}

function _buildRetryHeaders() {
    const headers = { 'Content-Type': 'application/json' };
    const userKey = _qcEncodeKeysForHeader(getSessionByokKey());
    if (userKey) {
        headers['X-User-API-Key'] = userKey;
    }
    return headers;
}

function _sleepWithSignal(ms, signal) {
    return new Promise((resolve, reject) => {
        if (signal && signal.aborted) {
            const err = new Error('Aborted');
            err.name = 'AbortError';
            reject(err);
            return;
        }
        const timer = setTimeout(() => {
            if (signal) signal.removeEventListener('abort', onAbort);
            resolve();
        }, ms);
        const onAbort = () => {
            clearTimeout(timer);
            const err = new Error('Aborted');
            err.name = 'AbortError';
            reject(err);
        };
        if (signal) signal.addEventListener('abort', onAbort, { once: true });
    });
}

function _isRetryableBatchError(err) {
    if (!err || err.name === 'AbortError') return false;
    const msg = String(err.message || '');
    if (/HTTP\s*(429|500|502|503|504)\b/i.test(msg)) return true;
    return err instanceof TypeError || /network|failed to fetch|timeout|ECONNRESET/i.test(msg);
}

function _recomputeLiveReportSummary() {
    if (!qualityReport) return;
    const activeProblems = problemParagraphs.filter(p => !p.dismissed && _isProblemPara(p));
    const problemCount = activeProblems.length;
    const missedCount = activeProblems.filter(p => _isMissedType(p)).length;
    const anomalyCount = activeProblems.filter(p => (p.issue_types || []).some(t => t === 'anomaly' || t === 'placeholder')).length;
    const glossaryCount = activeProblems.filter(p => _hasVisibleGlossaryIssue(p, false)).length;
    const glossaryPersonCount = activeProblems.filter(p => _hasVisibleGlossaryIssue(p, true)).length;
    const total = (qualityReport.summary && qualityReport.summary.total) ?? allTotalItems ?? allParagraphs.length;
    const lowPct = total > 0 ? (problemCount / total) * 100 : 0;

    qualityReport.summary = {
        ...(qualityReport.summary || {}),
        total,
        problem_count: problemCount,
        low_quality_count: problemCount,
        missed_count: missedCount,
        anomaly_count: anomalyCount,
        glossary_count: glossaryCount,
        glossary_person_count: glossaryPersonCount,
        low_quality_percent: lowPct
    };

    const lowEl = document.getElementById('lowQualityCount');
    if (lowEl) lowEl.textContent = problemCount;
    const pctEl = document.getElementById('qualityPercent');
    if (pctEl) pctEl.textContent = `${(100 - lowPct).toFixed(1)}%`;

    const missedBtn = document.getElementById('batchRetryMissedBtn');
    if (missedBtn) {
        missedBtn.textContent = missedCount > 0 ? `批次重譯漏翻段落 (${missedCount})` : '批次重譯漏翻段落';
        if (qcActiveBatchControllers.size === 0) {
            missedBtn.disabled = missedCount === 0;
        }
    }
    _updateFilterCounts();
    _renderQcTocAuditBanner();
}

function _setCardRetryBusy(uidKey, isBusy) {
    const btn = document.querySelector(`.btn-retry[data-uid="${_escSelectorVal(String(uidKey))}"]`);
    if (btn) {
        btn.disabled = Boolean(isBusy);
        btn.textContent = isBusy ? '重譯中...' : '重新翻譯';
    }
}

async function retryParagraph(uidKey) {
    const para = _findParaByUid(uidKey);
    if (!para) return;
    const uid = para._uid || _makeParaUid(para._taskId || taskId, para.index);
    const targetTaskId = para._taskId || taskId;
    const index = para.index;

    const controller = new AbortController();
    qcActiveTask = { taskId: null, controller, total: 1 };
    _qcSetStopState(true, 1);
    _setCardRetryBusy(uid, true);
    _setCardStatus(uid, '重譯中...', 'loading');

    try {
        showToast(`正在重新翻譯 #${index + 1}...`, 'info');

        const headers = _buildRetryHeaders();
        const context = _getParagraphContext(targetTaskId, index);
        const glossary = await fetchProjectGlossary(targetTaskId);
        const cfgPayload = _getQcLlmPayload();

        const response = await qcFetch(`${API_BASE}/retry-paragraph`, {
            method: 'POST',
            headers,
            signal: controller.signal,
            body: JSON.stringify({
                original: para.original || para.text,
                context,
                glossary,
                report_task_id: targetTaskId,
                ...cfgPayload
            })
        });

        handleAuthRedirect(response);
        const data = await parseJsonResponse(response);

        if (data.status === 'success') {
            para.text = data.translation;
            para.translated_text = data.translation;
            para.confidence = data.confidence;
            para.issue_types = Array.isArray(data.issue_types) ? data.issue_types : [];
            para.issues = Array.isArray(data.issues) ? data.issues : [];
            para.glossary_person = Boolean(data.glossary_person);
            para.edited = true;
            dirtyIndices.add(uid);
            dirtyOverrides.set(uid, {
                text: para.text,
                translated_text: para.translated_text,
                confidence: para.confidence,
                issue_types: para.issue_types,
                issues: para.issues,
                glossary_person: para.glossary_person,
                edited: true
            });
            const probTarget = problemParagraphs.find(p => (p._uid || _makeParaUid(p._taskId || taskId, p.index)) === uid);
            if (probTarget) Object.assign(probTarget, dirtyOverrides.get(uid));

            _setCardStatus(uid, '已更新', 'success');
            const textarea = document.querySelector(`textarea[data-uid="${_escSelectorVal(uid)}"]`);
            if (textarea) textarea.value = data.translation;

            updateUnsavedBanner();
            renderParagraphs();
            showToast(`段落 #${index + 1} 重新翻譯成功`, 'success');
        } else {
            throw new Error(data.error || '翻譯失敗');
        }
    } catch (error) {
        if (error && error.name === 'AbortError') {
            _setCardStatus(uid, '', 'loading');
            _qcShowStoppedBanner(0, 1);
            return;
        }
        _setCardStatus(uid, `重譯失敗（${_qcClassifyFailure(error.message).label}）`, 'error');
        showToast(`翻譯失敗（${_qcClassifyFailure(error.message).label}）: ${error.message}`, 'error');
    } finally {
        _setCardRetryBusy(uid, false);
        _qcSetStopState(false);
    }
}

function _updateBatchProgressUI({ visible = true, done = 0, total = 0, succeeded = 0, failed = 0, currentLabel = '', stopping = false }) {
    const card = document.getElementById('qcBatchProgressCard');
    const textEl = document.getElementById('qcBatchProgressText');
    const curEl = document.getElementById('qcBatchCurrentIdx');
    const barEl = document.getElementById('qcBatchProgressBar');
    const stopBtn = document.getElementById('stopBatchRetryBtn');

    if (card) card.style.display = visible ? 'block' : 'none';
    if (!visible) return;

    const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
    if (textEl) textEl.textContent = `重譯進度：${done} / ${total}（成功 ${succeeded}，失敗 ${failed}）`;
    if (curEl) curEl.textContent = currentLabel || '';
    if (barEl) barEl.style.width = `${pct}%`;
    if (stopBtn) {
        stopBtn.disabled = stopping || done >= total;
        stopBtn.textContent = stopping ? '正在停止...' : '停止重譯';
    }
}

async function stopBatchRetry() {
    qcBatchStopRequested = true;
    const stopBtn = document.getElementById('stopBatchRetryBtn');
    if (stopBtn) {
        stopBtn.disabled = true;
        stopBtn.textContent = '正在停止...';
    }
    const pendingStops = [];
    for (const [subTaskId, controller] of qcActiveBatchControllers.entries()) {
        if (subTaskId) {
            pendingStops.push(
                qcFetch(`${API_BASE}/tasks/${encodeURIComponent(subTaskId)}/stop`, { method: 'POST' }).catch(() => {})
            );
        }
        if (controller) {
            try { controller.abort(); } catch (e) {}
        }
    }
    const { taskId: activeId, controller } = qcActiveTask;
    if (activeId && !qcActiveBatchControllers.has(activeId)) {
        pendingStops.push(
            qcFetch(`${API_BASE}/tasks/${encodeURIComponent(activeId)}/stop`, { method: 'POST' }).catch(() => {})
        );
    }
    if (controller) {
        try { controller.abort(); } catch (e) {}
    }
    if (pendingStops.length) {
        await Promise.allSettled(pendingStops);
    }
}

function _applySubBatchTranslations(data, persisted, targetTaskId = taskId) {
    const ownerTaskId = targetTaskId || taskId;
    const translations = Array.isArray(data.translations) ? data.translations : [];
    translations.forEach(trans => {
        const transUid = _makeParaUid(ownerTaskId, trans.index);
        const updateTarget = (arr) => {
            const target = arr.find(p => (p._taskId || taskId) === ownerTaskId && p.index === trans.index);
            if (!target) return;
            if (trans.ok !== false) {
                target.text = trans.translation;
                target.translated_text = trans.translation;
                target.confidence = trans.confidence;
                target.issue_types = Array.isArray(trans.issue_types) ? trans.issue_types : [];
                target.issues = Array.isArray(trans.issues) ? trans.issues : [];
                target.glossary_person = Boolean(trans.glossary_person);
                target.edited = true;
            }
        };
        updateTarget(allParagraphs);
        updateTarget(problemParagraphs);

        if (trans.ok !== false) {
            selectedIndices.delete(transUid);
            if (persisted) {
                dirtyIndices.delete(transUid);
                dirtyOverrides.delete(transUid);
            } else {
                dirtyIndices.add(transUid);
                dirtyOverrides.set(transUid, {
                    text: trans.translation,
                    translated_text: trans.translation,
                    confidence: trans.confidence,
                    issue_types: Array.isArray(trans.issue_types) ? trans.issue_types : [],
                    issues: Array.isArray(trans.issues) ? trans.issues : [],
                    glossary_person: Boolean(trans.glossary_person),
                    edited: true
                });
            }
            _setCardStatus(transUid, persisted ? '已更新並保存' : '已更新', 'success');
        } else {
            const errDetail = String(trans.error || '').trim();
            _setCardStatus(transUid, errDetail ? `重譯失敗：${errDetail}` : '重譯失敗', 'error');
        }
    });
    _recomputeLiveReportSummary();
    updateUnsavedBanner();
    updateSelectedCount();
    renderParagraphs();
}

async function batchRetryMissed() {
    const missedParas = problemParagraphs.filter(p => {
        if (p.dismissed || !_isMissedType(p)) return false;
        if (selectedBookTaskId && (p._taskId || taskId) !== selectedBookTaskId) return false;
        return true;
    });
    if (!missedParas.length) {
        showToast('目前沒有待重譯的漏翻段落', 'info');
        return;
    }
    selectedIndices = new Set(missedParas.map(p => p._uid || _makeParaUid(p._taskId || taskId, p.index)));
    updateSelectedCount();
    await _runBatchRetryForIndices(Array.from(selectedIndices), true);
}

async function batchRetry() {
    if (selectedIndices.size === 0) return;
    if (!confirm(`確定要重新翻譯選中的 ${selectedIndices.size} 個段落嗎？`)) return;
    await _runBatchRetryForIndices(Array.from(selectedIndices), true);
}

async function _runBatchRetryForIndices(uids, autoPersist = true) {
    const totalCount = uids.length;
    if (!totalCount) return;

    qcBatchStopRequested = false;
    _qcSetResumeState(null);

    const headers = _buildRetryHeaders();
    const cfgPayload = _getQcLlmPayload();
    const paragraphs = uids.map(uidKey => {
        const keyStr = String(uidKey);
        const para = _findParaByUid(keyStr) || contextParagraphLookup.get(keyStr);
        const ownerTaskId = (para && para._taskId)
            || (keyStr.includes('::') ? keyStr.split('::')[0] : taskId);
        const index = para ? para.index : parseInt(keyStr.split('::').pop(), 10);
        const uid = (para && para._uid) || _makeParaUid(ownerTaskId, index);
        return {
            _uid: uid,
            _taskId: ownerTaskId,
            index,
            original: para ? (para.original || para.text || '') : '',
            context: _getParagraphContext(ownerTaskId, index)
        };
    });

    const missedBtn = document.getElementById('batchRetryMissedBtn');
    const batchBtn = document.getElementById('batchRetryBtn');
    if (missedBtn) missedBtn.disabled = true;
    if (batchBtn) batchBtn.disabled = true;

    let doneCount = 0;
    let succeededCount = 0;
    let failedCount = 0;
    let persistedAny = false;
    const failedDetails = [];
    const completedParaUids = new Set();
    const concurrency = qcNormalizeConcurrency(document.getElementById('qcConcurrency')?.value);
    const batchSize = qcNormalizeBatchSize(document.getElementById('qcBatchSize')?.value);
    const subBatches = [];
    let currentSub = [];
    let currentChars = 0;
    for (const item of paragraphs) {
        const itemChars = String(item.original || '').length;
        if (
            currentSub.length > 0 &&
            (currentSub.length >= batchSize ||
                currentSub[0]._taskId !== item._taskId ||
                currentChars + itemChars > 2800)
        ) {
            subBatches.push(currentSub);
            currentSub = [];
            currentChars = 0;
        }
        currentSub.push(item);
        currentChars += itemChars;
    }
    if (currentSub.length > 0) subBatches.push(currentSub);

    qcActiveBatchControllers.clear();
    _qcSetStopState(true, totalCount);
    _updateBatchProgressUI({
        visible: true,
        done: 0,
        total: totalCount,
        succeeded: 0,
        failed: 0,
        currentLabel: `受控並發 ${Math.min(concurrency, subBatches.length)} 啟動中...`,
        stopping: false
    });

    try {
        let nextBatchIdx = 0;
        const workerCount = Math.min(concurrency, subBatches.length);

        const _sendSubBatchWithRetry = async (sub, subTaskId, controller) => {
            const retryBackoffs = [1200, 3000, 6000];
            const subOwnerTaskId = (sub[0] && sub[0]._taskId) || taskId;
            const glossary = await fetchProjectGlossary(subOwnerTaskId);
            const cleanSub = sub.map(({ index, original, context }) => ({ index, original, context }));
            let lastErr = null;
            for (let attempt = 0; attempt <= retryBackoffs.length; attempt++) {
                if (qcBatchStopRequested || controller.signal.aborted) {
                    const abortErr = new Error('Aborted');
                    abortErr.name = 'AbortError';
                    throw abortErr;
                }
                try {
                    const response = await qcFetch(`${API_BASE}/batch-retry`, {
                        method: 'POST',
                        headers,
                        signal: controller.signal,
                        body: JSON.stringify({
                            task_id: `${subTaskId}_a${attempt}`,
                            report_task_id: subOwnerTaskId,
                            persist: Boolean(autoPersist && subOwnerTaskId),
                            batch_size: cleanSub.length,
                            concurrency: 1,
                            paragraphs: cleanSub,
                            glossary,
                            ...cfgPayload
                        })
                    });
                    handleAuthRedirect(response);
                    if (response.status === 429 && attempt < retryBackoffs.length) {
                        const ra = parseInt(response.headers.get('Retry-After') || '0', 10);
                        const waitMs = (Number.isFinite(ra) && ra > 0)
                            ? Math.min(ra * 1000, 30000)
                            : retryBackoffs[attempt];
                        await _sleepWithSignal(waitMs, controller.signal);
                        continue;
                    }
                    const data = await parseJsonResponse(response);
                    if (data.status !== 'success') {
                        throw new Error(data.error || '子批次重譯失敗');
                    }
                    return data;
                } catch (err) {
                    lastErr = err;
                    if (attempt < retryBackoffs.length && _isRetryableBatchError(err)) {
                        await _sleepWithSignal(retryBackoffs[attempt], controller.signal);
                        continue;
                    }
                    throw err;
                }
            }
            throw lastErr || new Error('重譯失敗');
        };

        const runWorker = async (workerSlot) => {
            if (workerSlot > 0) {
                try {
                    await _sleepWithSignal(Math.min(workerSlot * 50, 500), null);
                } catch (e) {}
            }
            let handledByWorker = 0;
            while (!qcBatchStopRequested) {
                const batchIdx = nextBatchIdx++;
                if (batchIdx >= subBatches.length) break;

                if (handledByWorker > 0 && QC_RETRY_PACING_MS > 0) {
                    try {
                        await _sleepWithSignal(QC_RETRY_PACING_MS, null);
                    } catch (e) {}
                    if (qcBatchStopRequested) break;
                }
                handledByWorker++;

                const sub = subBatches[batchIdx];
                const subOwnerTaskId = (sub[0] && sub[0]._taskId) || taskId;
                const subTaskId = `qc_sub_${Date.now()}_${batchIdx}`;
                const controller = new AbortController();
                qcActiveTask = { taskId: subTaskId, controller, total: totalCount };
                qcActiveBatchControllers.set(subTaskId, controller);

                const rangeLabel = sub.length === 1
                    ? `#${sub[0].index + 1}`
                    : `#${sub[0].index + 1}–#${sub[sub.length - 1].index + 1}（${sub.length} 句）`;
                sub.forEach(p => _setCardStatus(p._uid, '重譯中...', 'loading'));
                _updateBatchProgressUI({
                    visible: true,
                    done: doneCount,
                    total: totalCount,
                    succeeded: succeededCount,
                    failed: failedCount,
                    currentLabel: `並發 ${workerCount} · 正在重譯 ${rangeLabel}（進行中 ${qcActiveBatchControllers.size} 組）`,
                    stopping: qcBatchStopRequested
                });

                try {
                    const data = await _sendSubBatchWithRetry(sub, subTaskId, controller);
                    const subTrans = Array.isArray(data.translations) ? data.translations : [];
                    const subOk = data.succeeded_count ?? subTrans.filter(t => t.ok !== false).length;
                    const subFail = data.failed_count ?? (sub.length - subOk);
                    succeededCount += subOk;
                    failedCount += subFail;
                    doneCount += subTrans.length || sub.length;
                    subTrans.forEach(t => {
                        if (t && t.ok === false) {
                            const fInfo = _qcClassifyFailure(t.error, t.failure_type);
                            failedDetails.push(`#${(t.index ?? 0) + 1} [${fInfo.label}]: ${t.error || '重譯失敗'}`);
                        }
                    });
                    if (data.stopped) {
                        subTrans.forEach(t => {
                            if (t && typeof t.index === 'number') {
                                completedParaUids.add(_makeParaUid(subOwnerTaskId, t.index));
                            }
                        });
                        qcBatchStopRequested = true;
                    } else {
                        sub.forEach(p => completedParaUids.add(p._uid));
                    }
                    if (data.persisted) persistedAny = true;

                    _applySubBatchTranslations(data, Boolean(data.persisted), subOwnerTaskId);
                } catch (subErr) {
                    if (subErr && subErr.name === 'AbortError') {
                        sub.forEach(p => _setCardStatus(p._uid, '', 'loading'));
                        qcBatchStopRequested = true;
                        break;
                    }
                    const errMsg = (subErr && subErr.message) ? subErr.message : '請求失敗';
                    const fInfo = _qcClassifyFailure(errMsg);
                    sub.forEach(p => {
                        _setCardStatus(p._uid, `重譯失敗（${fInfo.label}）：${errMsg}`, 'error');
                        completedParaUids.add(p._uid);
                        failedDetails.push(`#${p.index + 1} [${fInfo.label}]: ${errMsg}`);
                    });
                    failedCount += sub.length;
                    doneCount += sub.length;
                } finally {
                    qcActiveBatchControllers.delete(subTaskId);
                }

                _updateBatchProgressUI({
                    visible: true,
                    done: doneCount,
                    total: totalCount,
                    succeeded: succeededCount,
                    failed: failedCount,
                    currentLabel: qcBatchStopRequested
                        ? '已停止'
                        : (doneCount >= totalCount ? '已完成' : `並發 ${workerCount} · 已完成 ${rangeLabel}`),
                    stopping: qcBatchStopRequested
                });
            }
        };

        await Promise.all(Array.from({ length: workerCount }, (_, slot) => runWorker(slot)));

        if (qcBatchStopRequested) {
            const remainingIndices = paragraphs
                .filter(p => !completedParaUids.has(p._uid))
                .map(p => p._uid);
            if (remainingIndices.length > 0) {
                _qcSetResumeState({
                    taskId: `qc_resume_${Date.now()}`,
                    done: doneCount,
                    total: totalCount,
                    remainingIndices,
                    autoPersist
                });
            }
            _qcShowStoppedBanner(doneCount, totalCount);
            showToast(
                `已停止重譯（已完成 ${doneCount}/${totalCount}，成功 ${succeededCount}，失敗 ${failedCount}${persistedAny ? '，已保存已完成項目' : ''}）`,
                'info'
            );
        } else {
            _qcSetResumeState(null);
            const firstErr = failedDetails.length > 0 ? `（${failedDetails[0]}）` : '';
            showToast(
                `批次重譯完成：成功 ${succeededCount} 段，失敗 ${failedCount} 段${firstErr}`,
                failedCount > 0 ? 'error' : 'success'
            );
        }

        if (persistedAny && succeededCount > 0) {
            await loadQualityReport(dirtyIndices.size > 0);
        }
    } finally {
        _qcSetStopState(false);
        if (missedBtn) {
            const summary = (qualityReport && qualityReport.summary) || {};
            const missedTotal = summary.missed_count ?? problemParagraphs.filter(p => !p.dismissed && _isMissedType(p)).length;
            missedBtn.disabled = missedTotal === 0;
        }
        updateSelectedCount();
    }
}

async function qcResumeStoppedTask() {
    if (!qcStoppedTask) return;
    const saved = qcStoppedTask;
    if (Array.isArray(saved.remainingIndices) && saved.remainingIndices.length > 0) {
        await _runBatchRetryForIndices(saved.remainingIndices, Boolean(saved.autoPersist));
        return;
    }
    if (!saved.taskId) return;
    const resumeBtn = document.getElementById('resumeQcBtn');
    if (resumeBtn) {
        resumeBtn.disabled = true;
        resumeBtn.textContent = '繼續中...';
    }

    const controller = new AbortController();
    qcActiveTask = { taskId: saved.taskId, controller, total: saved.total };
    _qcSetStopState(true, saved.total);

    try {
        showToast(`繼續檢查剩餘段落 (${saved.done}/${saved.total})...`, 'info');
        const headers = { 'Content-Type': 'application/json' };
        const userKey = _qcEncodeKeysForHeader(getSessionByokKey());
        if (userKey) headers['X-User-API-Key'] = userKey;

        const glossary = await fetchProjectGlossary();
        const cfgPayload = _getQcLlmPayload();
        const response = await qcFetch(`${API_BASE}/tasks/${encodeURIComponent(saved.taskId)}/resume`, {
            method: 'POST',
            headers,
            signal: controller.signal,
            body: JSON.stringify({
                paragraphs: saved.paragraphs,
                glossary,
                ...cfgPayload
            })
        });
        handleAuthRedirect(response);
        const data = await parseJsonResponse(response);
        if (data.status !== 'success') {
            throw new Error(data.error || '繼續檢查失敗');
        }
        _applySubBatchTranslations(data, Boolean(data.persisted));
        _qcSetResumeState(null);
    } catch (error) {
        if (error && error.name === 'AbortError') {
            _qcSetStopState(false);
            _qcSetResumeState(saved);
            _qcShowStoppedBanner(saved.done, saved.total);
            return;
        }
        _qcSetStopState(false);
        _qcSetResumeState(saved);
        showToast(`繼續檢查失敗: ${error.message}`, 'error');
    } finally {
        _qcSetStopState(false);
    }
}

async function saveParagraph(uidKey) {
    const para = _findParaByUid(uidKey);
    const uid = para ? para._uid : String(uidKey);
    const textarea = document.querySelector(`textarea[data-uid="${_escSelectorVal(uid)}"]`);
    if (!textarea) return;

    const newText = textarea.value.trim();
    if (!newText) {
        showToast('譯文不能為空', 'error');
        return;
    }

    if (para) {
        para.text = newText;
        para.translated_text = newText;
        para.confidence = 1.0;
        para.issue_types = [];
        para.issues = [];
        para.edited = true;
        dirtyIndices.add(uid);
        dirtyOverrides.set(uid, {
            text: para.text,
            translated_text: para.translated_text,
            confidence: para.confidence,
            issue_types: para.issue_types,
            issues: para.issues,
            edited: true
        });
        updateUnsavedBanner();
        renderParagraphs();
    }

    showToast('已暫存修改（請點擊「保存全部修改」寫回檔案）', 'success');
}

async function saveAll() {
    try {
        showToast('正在保存修改...', 'info');

        const targetsByTask = new Map();
        if (dirtyIndices.size > 0) {
            Array.from(dirtyIndices).forEach(uidKey => {
                const keyStr = String(uidKey);
                const ov = dirtyOverrides.get(keyStr);
                const found = _findParaByUid(keyStr);
                const tid = (found && found._taskId)
                    || (keyStr.includes('::') ? keyStr.split('::')[0] : taskId);
                const idx = found ? found.index : parseInt(keyStr.split('::').pop(), 10);
                const text = (ov && ov.text) || (found && found.text) || '';
                if (!tid || !text || Number.isNaN(idx)) return;
                if (!targetsByTask.has(tid)) targetsByTask.set(tid, []);
                targetsByTask.get(tid).push({ index: idx, text });
            });
        } else {
            allParagraphs.forEach(p => {
                const tid = p._taskId || taskId;
                if (!tid || !p.text) return;
                if (!targetsByTask.has(tid)) targetsByTask.set(tid, []);
                targetsByTask.get(tid).push({ index: p.index, text: p.text });
            });
        }

        if (targetsByTask.size === 0) {
            showToast('沒有需要保存的修改', 'info');
            return;
        }

        for (const [tid, targets] of targetsByTask.entries()) {
            const response = await qcFetch(`${API_BASE}/update-translation`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    task_id: tid,
                    paragraphs: targets
                })
            });

            handleAuthRedirect(response);
            const data = await parseJsonResponse(response);
            if (data.status !== 'success') {
                throw new Error(data.error || '保存失敗');
            }
        }

        showToast('全部修改已保存', 'success');
        await loadQualityReport();
    } catch (error) {
        showToast(`保存失敗: ${error.message}`, 'error');
    }
}

function _parseContentDispositionFilename(disp, fallbackName) {
    if (!disp) return fallbackName;
    const starMatch = disp.match(/filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)/i);
    if (starMatch && starMatch[1]) {
        try {
            return decodeURIComponent(starMatch[1].trim().replace(/^"|"$/g, ''));
        } catch (e) {}
    }
    const plainMatch = disp.match(/filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\r\n]+)/i);
    if (plainMatch) {
        const raw = (plainMatch[1] || plainMatch[2] || '').trim();
        if (raw) {
            try { return decodeURIComponent(raw); } catch (e) { return raw; }
        }
    }
    return fallbackName;
}

async function downloadFile() {
    try {
        let response;
        let fallbackName;
        if (isMultiBookMode) {
            const firstMeta = bookMetaByTaskId.get(taskIds[0]);
            const rawTitle = (firstMeta && firstMeta.title) ? String(firstMeta.title).trim() : '';
            const stripped = rawTitle
                .replace(/[\s_.-]*(?:第?\s*\d+\s*[卷集冊話章]|vol(?:ume)?\.?\s*\d+|v\d+|\(\d+\)|\[\d+\])$/i, '')
                .trim() || rawTitle;
            const archiveBase = (stripped || 'translated_volumes').replace(/[\\/:*?"<>|]+/g, '_');
            response = await qcFetch(`${API_BASE}/download-batch-zip`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    task_ids: taskIds,
                    archive_name: archiveBase
                })
            });
            fallbackName = `${archiveBase}.zh.zip`;
        } else {
            response = await qcFetch(`${API_BASE}/download-result/${encodeURIComponent(taskId)}`);
            fallbackName = reportFileType === 'epub' ? 'translated_novel.zh.epub' : 'translated_novel.zh.txt';
        }
        handleAuthRedirect(response);
        if (!response.ok) {
            await parseJsonResponse(response);
        }
        const blob = await response.blob();
        const disp = response.headers.get('Content-Disposition') || '';
        const filename = _parseContentDispositionFilename(disp, fallbackName);
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        showToast('開始下載...', 'success');
    } catch (error) {
        showToast(`下載失敗: ${error.message}`, 'error');
    }
}

function showToast(message, type = 'info') {
    const toast = document.getElementById('toast');
    toast.textContent = message;
    toast.className = 'toast show';

    if (type === 'error') {
        toast.style.background = '#A63A3A';
    } else if (type === 'success') {
        toast.style.background = '#3A6B4C';
    } else {
        toast.style.background = '#1F1D1A';
    }

    setTimeout(() => {
        toast.classList.remove('show');
    }, 3000);
}

// ==================== 服務商預設與模型選擇 ====================

function _qcNormalizeUrl(url) {
    return String(url || '').trim().replace(/\/+$/, '');
}

function _qcDetectPreset(url) {
    const norm = _qcNormalizeUrl(url).toLowerCase();
    for (const [k, v] of Object.entries(QC_PROVIDER_PRESETS)) {
        if (norm === v.toLowerCase()) return k;
    }
    return 'custom';
}

function _getQcLlmPayload() {
    const baseUrl = _qcNormalizeUrl(document.getElementById('qcApiUrl')?.value);
    const model = (document.getElementById('qcApiModel')?.value || '').trim();
    const inlineKey = getSessionByokKey();
    const apiConfigId = inlineKey ? '' : (document.getElementById('qcApiConfigSelect')?.value || '').trim();
    const outputLang = qcNormalizeOutputLanguage(document.getElementById('qcOutputLanguage')?.value || 'zh-HK');
    const concurrency = qcNormalizeConcurrency(document.getElementById('qcConcurrency')?.value);
    const promptSelVal = document.getElementById('qcPromptSelect')?.value || '';
    const promptTextVal = (document.getElementById('qcCustomPrompt')?.value || '').trim();
    const out = {
        output_language: outputLang,
        target_lang: outputLang,
        concurrency,
        max_workers: concurrency
    };
    if (baseUrl) out.base_url = baseUrl;
    if (model) out.model = model;
    if (apiConfigId) out.api_config_id = apiConfigId;
    if (promptSelVal === '__system_only__' || !promptTextVal) {
        out.use_system_default = true;
        out.custom_prompt = '';
    } else {
        out.custom_prompt = promptTextVal;
        const matchedPrompt = promptSelVal
            ? qcPrompts.find(p => String(p.id) === String(promptSelVal))
            : null;
        if (matchedPrompt && qcGetPromptUnifiedContent(matchedPrompt).trim() === promptTextVal) {
            out.prompt_id = matchedPrompt.id;
        }
    }
    return out;
}

function qcGetPromptUnifiedContent(p) {
    if (!p || typeof p !== 'object') return '';
    if (typeof p.content === 'string' && p.content.trim()) return p.content.trim();
    return [p.system_prompt || '', p.user_prompt || '']
        .map(s => String(s || '').trim())
        .filter(Boolean)
        .join('\n\n');
}

function _setQcPromptStatus(text) {
    const el = document.getElementById('qcPromptStatus');
    if (el) el.textContent = text || '';
}

function _populateQcPromptSelector() {
    const sel = document.getElementById('qcPromptSelect');
    if (!sel) return;
    const prev = sel.value;
    const eligible = (qcPrompts || [])
        .filter(p => p.category === 'translation' || p.category === 'quality')
        .sort((a, b) => {
            if (a.category !== b.category) return a.category === 'translation' ? -1 : 1;
            return (a.name || '').localeCompare(b.name || '');
        });
    sel.innerHTML =
        '<option value="">預設：與「04 正文翻譯」相同</option>' +
        '<option value="__system_only__">僅使用系統格式保護（無風格提示詞）</option>' +
        eligible.map(p => {
            const tag = p.category === 'quality' ? '校對' : '翻譯';
            const defTag = p.is_default ? ' (預設)' : '';
            return `<option value="${escapeHtml(p.id)}">[${tag}] ${escapeHtml(p.name)}${defTag}</option>`;
        }).join('');
    if (prev && (prev === '__system_only__' || eligible.some(p => String(p.id) === String(prev)))) {
        sel.value = prev;
    } else {
        sel.value = '';
    }
}

function qcApplyDefaultTranslationPrompt() {
    const sel = document.getElementById('qcPromptSelect');
    const ta = document.getElementById('qcCustomPrompt');
    if (sel) sel.value = '';
    if (ta) ta.value = qcTranslatePromptText || '';
    if (qcTranslatePromptText && qcTranslatePromptText.trim()) {
        _setQcPromptStatus(`目前預設使用：「04 正文翻譯」提示詞（來源：${qcTranslatePromptSource}）`);
    } else {
        _setQcPromptStatus('目前預設使用：「04 正文翻譯」設定（僅系統內建格式保護）');
    }
}

function qcOnPromptSelectChange() {
    const sel = document.getElementById('qcPromptSelect');
    const ta = document.getElementById('qcCustomPrompt');
    if (!sel || !ta) return;
    const val = sel.value;
    if (!val) {
        qcApplyDefaultTranslationPrompt();
        return;
    }
    if (val === '__system_only__') {
        ta.value = '';
        _setQcPromptStatus('目前使用：僅系統內建格式保護（無額外風格提示詞）');
        return;
    }
    const p = qcPrompts.find(item => String(item.id) === String(val));
    if (p) {
        ta.value = qcGetPromptUnifiedContent(p);
        _setQcPromptStatus(`已套用提示詞庫：「${p.name}」`);
    }
}

function qcOnPromptTextInput() {
    const sel = document.getElementById('qcPromptSelect');
    const ta = document.getElementById('qcCustomPrompt');
    if (!ta) return;
    const val = ta.value.trim();
    if (!val) {
        if (sel) sel.value = '__system_only__';
        _setQcPromptStatus('目前為空：將僅使用系統內建格式保護（可點「同步翻譯提示詞」恢復）');
        return;
    }
    if (sel && sel.value && sel.value !== '__system_only__') {
        const p = qcPrompts.find(item => String(item.id) === String(sel.value));
        if (!p || qcGetPromptUnifiedContent(p).trim() !== val) {
            sel.value = '';
        }
    } else if (sel && sel.value === '__system_only__') {
        sel.value = '';
    }
    if (val === (qcTranslatePromptText || '').trim()) {
        _setQcPromptStatus(`目前預設使用：「04 正文翻譯」提示詞（來源：${qcTranslatePromptSource}）`);
    } else {
        _setQcPromptStatus('目前使用：手動編輯的重譯提示詞（本次分頁有效）');
    }
}

function qcSyncTranslationPrompt() {
    qcApplyDefaultTranslationPrompt();
    showToast('已同步「04 正文翻譯」提示詞', 'success');
}

function qcUseBuiltinTranslatePrompt() {
    const builtin = (window.DEFAULT_PROMPTS && window.DEFAULT_PROMPTS.translate) || '';
    const sel = document.getElementById('qcPromptSelect');
    const ta = document.getElementById('qcCustomPrompt');
    if (sel) sel.value = '';
    if (ta) ta.value = builtin;
    _setQcPromptStatus('已載入系統預設「正文翻譯」範本');
    showToast('已載入預設翻譯範本', 'success');
}

function qcClearPrompt() {
    const sel = document.getElementById('qcPromptSelect');
    const ta = document.getElementById('qcCustomPrompt');
    if (sel) sel.value = '__system_only__';
    if (ta) ta.value = '';
    _setQcPromptStatus('已清空：僅使用系統內建格式保護（無額外風格提示詞）');
}

function qcOnOutputLangChange() {
    const el = document.getElementById('qcOutputLanguage');
    if (el) el.value = qcNormalizeOutputLanguage(el.value);
}

function qcOnConcurrencyChange(commit = false) {
    const el = document.getElementById('qcConcurrency');
    if (!el) return;
    const parsed = parseInt(el.value, 10);
    if (!Number.isFinite(parsed) || parsed < 1) {
        if (commit) el.value = '2';
        return;
    }
    const clamped = Math.min(parsed, 900);
    const normalized = String(clamped);
    if (commit) el.value = normalized;
    try {
        sessionStorage.setItem('ktale_qc_concurrency', normalized);
    } catch (e) {}
    try {
        const guestRaw = localStorage.getItem('ktale_guest_settings');
        const g = guestRaw ? JSON.parse(guestRaw) : {};
        g.qc_concurrency = clamped;
        localStorage.setItem('ktale_guest_settings', JSON.stringify(g));
    } catch (e) {}

    if (qcConcurrencySaveTimer) clearTimeout(qcConcurrencySaveTimer);
    qcConcurrencySaveTimer = setTimeout(async () => {
        try {
            const token = window.ktaleFirebase ? await window.ktaleFirebase.getIdToken() : null;
            if (!token) return;
            await qcFetch(`${API_BASE}/settings`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ settings: { qc_concurrency: clamped } })
            });
        } catch (e) {}
    }, commit ? 0 : 250);
}

function qcOnBatchSizeChange(commit = false) {
    const el = document.getElementById('qcBatchSize');
    if (!el) return;
    const parsed = parseInt(el.value, 10);
    if (!Number.isFinite(parsed) || parsed < 1) {
        if (commit) el.value = String(QC_DEFAULT_BATCH_SIZE);
        return;
    }
    const clamped = Math.min(parsed, 30);
    const normalized = String(clamped);
    if (commit) el.value = normalized;
    try {
        sessionStorage.setItem('ktale_qc_batch_size', normalized);
    } catch (e) {}
    try {
        const guestRaw = localStorage.getItem('ktale_guest_settings');
        const g = guestRaw ? JSON.parse(guestRaw) : {};
        g.qc_batch_size = clamped;
        localStorage.setItem('ktale_guest_settings', JSON.stringify(g));
    } catch (e) {}

    if (qcBatchSizeSaveTimer) clearTimeout(qcBatchSizeSaveTimer);
    qcBatchSizeSaveTimer = setTimeout(async () => {
        try {
            const token = window.ktaleFirebase ? await window.ktaleFirebase.getIdToken() : null;
            if (!token) return;
            await qcFetch(`${API_BASE}/settings`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ settings: { qc_batch_size: clamped } })
            });
        } catch (e) {}
    }, commit ? 0 : 250);
}

function qcUpdateKeyNote() {
    const noteEl = document.getElementById('qcKeyNote');
    const keyInput = document.getElementById('qcApiKey');
    if (!noteEl) return;
    const inlineKey = getSessionByokKey();
    const cfgId = (document.getElementById('qcApiConfigSelect')?.value || '').trim();
    const cfg = cfgId ? qcApiConfigs.find(c => c.id === cfgId) : null;
    if (inlineKey) {
        const keyCnt = _qcEncodeKeysForHeader(inlineKey).split(',').filter(Boolean).length;
        const poolNote = keyCnt > 1 ? `（共 ${keyCnt} 把金鑰自動輪詢）` : '';
        if (keyInput) keyInput.placeholder = '貼上 API Key（支援一行一個 Key 自動輪詢）';
        noteEl.style.color = 'var(--text-muted)';
        noteEl.textContent = cfg
            ? `已輸入工作階段金鑰${poolNote}（僅存於目前分頁 sessionStorage，將暫時覆寫「${cfg.label}」）。`
            : `已載入金鑰${poolNote}，僅暫存於目前分頁 sessionStorage，不會寫入資料庫。`;
        return;
    }
    if (cfg && cfg.masked_key) {
        if (keyInput) keyInput.placeholder = `已套用已保存金鑰（${cfg.masked_key}），留空即可使用`;
        noteEl.style.color = 'var(--accent-sage)';
        noteEl.textContent = `已套用加密配置「${cfg.label}」（${cfg.masked_key}），留空即使用已保存金鑰。`;
        return;
    }
    if (keyInput) keyInput.placeholder = '貼上 API Key（例如 sk-...）';
    noteEl.style.color = 'var(--text-muted)';
    noteEl.textContent = '僅暫存於目前分頁 sessionStorage，不會寫入資料庫。';
}

function qcClearTestStatus() {
    const el = document.getElementById('qcTestStatus');
    if (!el) return;
    el.textContent = '';
    el.classList.remove('error');
}

function qcOnKeyInput() {
    const input = document.getElementById('qcApiKey');
    setQcSessionKey(input ? input.value : '');
    qcUpdateKeyNote();
    qcClearTestStatus();
}

function qcToggleKeyVisibility(btn) {
    const input = document.getElementById('qcApiKey');
    if (!input) return;
    if (input.tagName === 'TEXTAREA') {
        const isHidden = input.classList.contains('api-key-masked');
        input.classList.toggle('api-key-masked', !isHidden);
        if (btn) btn.textContent = isHidden ? '隱藏' : '顯示';
        return;
    }
    const isHidden = input.type === 'password';
    input.type = isHidden ? 'text' : 'password';
    if (btn) btn.textContent = isHidden ? '隱藏' : '顯示';
}

function _setQcModelStatus(text, isError = false) {
    const el = document.getElementById('qcModelStatus');
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('error', Boolean(isError));
}

function _qcApplyConfigToForm(cfg) {
    if (!cfg) return;
    const urlInput = document.getElementById('qcApiUrl');
    const modelInput = document.getElementById('qcApiModel');
    const presetEl = document.getElementById('qcProviderPreset');
    const resolvedUrl = cfg.base_url || (cfg.provider && QC_PROVIDER_PRESETS[cfg.provider]) || '';
    const resolvedModel = cfg.model_name || cfg.model || '';
    if (urlInput && resolvedUrl) {
        urlInput.value = _qcNormalizeUrl(resolvedUrl);
    }
    if (modelInput && resolvedModel) {
        modelInput.value = resolvedModel;
    }
    if (presetEl) {
        const byUrl = _qcDetectPreset(urlInput ? urlInput.value : resolvedUrl);
        presetEl.value = (byUrl !== 'custom')
            ? byUrl
            : ((cfg.provider && QC_PROVIDER_PRESETS[cfg.provider]) ? cfg.provider : 'custom');
    }
}

async function initQcProviderSettings() {
    const builtinTranslatePrompt = (window.DEFAULT_PROMPTS && window.DEFAULT_PROMPTS.translate) || '';
    qcTranslatePromptText = builtinTranslatePrompt;
    qcTranslatePromptId = '';
    qcTranslatePromptSource = '系統內建「正文翻譯」範本';

    try {
        const guestRaw = localStorage.getItem('ktale_guest_settings');
        if (guestRaw) {
            const g = JSON.parse(guestRaw);
            if (g.translate_api_url) document.getElementById('qcApiUrl').value = g.translate_api_url;
            if (g.translate_api_model) document.getElementById('qcApiModel').value = g.translate_api_model;
            if (g.output_language && document.getElementById('qcOutputLanguage')) {
                document.getElementById('qcOutputLanguage').value = qcNormalizeOutputLanguage(g.output_language);
            }
            if (Object.prototype.hasOwnProperty.call(g, 'translate_prompt') && typeof g.translate_prompt === 'string') {
                qcTranslatePromptText = g.translate_prompt;
                qcTranslatePromptSource = g.translate_prompt.trim()
                    ? '訪客「04 正文翻譯」設定'
                    : '訪客「04 正文翻譯」設定（僅系統格式保護）';
            }
            if (g.qc_concurrency && document.getElementById('qcConcurrency')) {
                document.getElementById('qcConcurrency').value = String(qcNormalizeConcurrency(g.qc_concurrency));
            }
            if (g.qc_batch_size && document.getElementById('qcBatchSize')) {
                document.getElementById('qcBatchSize').value = String(qcNormalizeBatchSize(g.qc_batch_size));
            }
        }
    } catch (e) {}

    try {
        const sessConc = sessionStorage.getItem('ktale_qc_concurrency');
        if (sessConc && document.getElementById('qcConcurrency')) {
            document.getElementById('qcConcurrency').value = String(qcNormalizeConcurrency(sessConc));
        }
        const sessBatch = sessionStorage.getItem('ktale_qc_batch_size');
        if (sessBatch && document.getElementById('qcBatchSize')) {
            document.getElementById('qcBatchSize').value = String(qcNormalizeBatchSize(sessBatch));
        }
    } catch (e) {}

    const keyInput = document.getElementById('qcApiKey');
    if (keyInput) keyInput.value = getSessionByokKey();

    const token = window.ktaleFirebase ? await window.ktaleFirebase.getIdToken() : null;
    if (token) {
        try {
            const [sResp, cResp, pResp] = await Promise.all([
                qcFetch(`${API_BASE}/settings`),
                qcFetch(`${API_BASE}/api-configs`),
                qcFetch(`${API_BASE}/prompts`)
            ]);
            let savedSettings = {};
            let savedTranslateCfgId;
            if (sResp.ok) {
                const sd = await parseJsonResponse(sResp);
                const s = sd.settings || {};
                savedSettings = s;
                if (Object.prototype.hasOwnProperty.call(s, 'translate_api_config_id')) {
                    savedTranslateCfgId = s.translate_api_config_id || '';
                }
                if (s.translate_api_url) document.getElementById('qcApiUrl').value = s.translate_api_url;
                if (s.translate_api_model) document.getElementById('qcApiModel').value = s.translate_api_model;
                if (s.output_language && document.getElementById('qcOutputLanguage')) {
                    document.getElementById('qcOutputLanguage').value = qcNormalizeOutputLanguage(s.output_language);
                }
                if (s.qc_concurrency && !sessionStorage.getItem('ktale_qc_concurrency') && document.getElementById('qcConcurrency')) {
                    document.getElementById('qcConcurrency').value = String(qcNormalizeConcurrency(s.qc_concurrency));
                }
                if (s.qc_batch_size && !sessionStorage.getItem('ktale_qc_batch_size') && document.getElementById('qcBatchSize')) {
                    document.getElementById('qcBatchSize').value = String(qcNormalizeBatchSize(s.qc_batch_size));
                }
            }
            if (pResp.ok) {
                const pd = await parseJsonResponse(pResp);
                qcPrompts = Array.isArray(pd.prompts) ? pd.prompts : [];
            }

            const savedTranslatePromptId = String(savedSettings.translate_prompt_id || '').trim();
            const matchedTranslatePrompt = savedTranslatePromptId
                ? qcPrompts.find(p => String(p.id) === savedTranslatePromptId)
                : null;
            const defaultTranslatePrompt = qcPrompts.find(p => p.category === 'translation' && p.is_default);

            if (matchedTranslatePrompt) {
                qcTranslatePromptId = matchedTranslatePrompt.id;
                qcTranslatePromptText = qcGetPromptUnifiedContent(matchedTranslatePrompt);
                qcTranslatePromptSource = `已保存提示詞「${matchedTranslatePrompt.name}」`;
            } else if (typeof savedSettings.translate_prompt === 'string' && savedSettings.translate_prompt.trim()) {
                qcTranslatePromptText = savedSettings.translate_prompt;
                qcTranslatePromptSource = '資料庫「04 正文翻譯」設定';
            } else if (defaultTranslatePrompt) {
                qcTranslatePromptId = defaultTranslatePrompt.id;
                qcTranslatePromptText = qcGetPromptUnifiedContent(defaultTranslatePrompt);
                qcTranslatePromptSource = `預設翻譯提示詞「${defaultTranslatePrompt.name}」`;
            } else if (Object.prototype.hasOwnProperty.call(savedSettings, 'translate_prompt') && savedSettings.translate_prompt === '') {
                qcTranslatePromptText = '';
                qcTranslatePromptSource = '「04 正文翻譯」設定（僅系統格式保護）';
            }

            if (cResp.ok) {
                const cd = await parseJsonResponse(cResp);
                qcApiConfigs = cd.configs || [];
                if (qcApiConfigs.length > 0) {
                    document.getElementById('qcConfigWrap').style.display = 'block';
                    const sel = document.getElementById('qcApiConfigSelect');
                    sel.innerHTML = '<option value="">手動輸入</option>' +
                        qcApiConfigs.map(c => `<option value="${escapeHtml(c.id)}">${escapeHtml(c.label)} (${escapeHtml(c.masked_key)})</option>`).join('');
                    const defCfg = qcApiConfigs.find(c => c.is_default) || qcApiConfigs[0];
                    let chosenId = '';
                    if (savedTranslateCfgId && qcApiConfigs.some(c => String(c.id) === String(savedTranslateCfgId))) {
                        chosenId = String(savedTranslateCfgId);
                    } else if (defCfg && savedTranslateCfgId !== '') {
                        chosenId = String(defCfg.id);
                    }
                    sel.value = chosenId;
                    const chosenCfg = chosenId ? qcApiConfigs.find(c => String(c.id) === String(chosenId)) : null;
                    if (chosenCfg) {
                        _qcApplyConfigToForm(chosenCfg);
                    }
                }
            }
        } catch (e) {}
    }
    _populateQcPromptSelector();
    qcApplyDefaultTranslationPrompt();
    qcOnUrlInput();
    qcUpdateKeyNote();
}

function qcOnProviderPresetChange() {
    const preset = document.getElementById('qcProviderPreset')?.value || 'custom';
    const urlInput = document.getElementById('qcApiUrl');
    if (!urlInput) return;
    if (QC_PROVIDER_PRESETS[preset]) {
        urlInput.value = QC_PROVIDER_PRESETS[preset];
    } else {
        const curr = _qcNormalizeUrl(urlInput.value).toLowerCase();
        if (Object.values(QC_PROVIDER_PRESETS).some(u => u.toLowerCase() === curr)) {
            urlInput.value = '';
        }
        urlInput.focus();
    }
    qcOnUrlInput();
}

function qcOnUrlInput() {
    const url = document.getElementById('qcApiUrl')?.value || '';
    const presetEl = document.getElementById('qcProviderPreset');
    if (presetEl) presetEl.value = _qcDetectPreset(url);

    const norm = _qcNormalizeUrl(url);
    const picker = document.getElementById('qcModelPicker');
    if (norm && qcModelCache[norm]) {
        picker?.classList.remove('hidden');
        qcFilterModels();
        _setQcModelStatus(`已載入 ${qcModelCache[norm].length} 個模型（工作階段快取）`, false);
    } else {
        picker?.classList.add('hidden');
        _setQcModelStatus('', false);
    }
    qcClearTestStatus();
}

function qcOnApiConfigChange() {
    const cfgId = document.getElementById('qcApiConfigSelect')?.value || '';
    const cfg = qcApiConfigs.find(c => c.id === cfgId);
    if (cfg) {
        _qcApplyConfigToForm(cfg);
        qcOnUrlInput();
    }
    qcUpdateKeyNote();
    qcClearTestStatus();
}

async function qcFetchModels() {
    const baseUrl = _qcNormalizeUrl(document.getElementById('qcApiUrl')?.value);
    if (!baseUrl) {
        _setQcModelStatus('請先輸入 API 端點 URL', true);
        return;
    }
    const userKey = _qcEncodeKeysForHeader(getSessionByokKey());
    const apiConfigId = userKey ? '' : (document.getElementById('qcApiConfigSelect')?.value || '').trim();
    const headers = { 'Content-Type': 'application/json' };
    if (userKey) headers['X-User-API-Key'] = userKey;

    _setQcModelStatus('正在取得可用模型列表...', false);
    try {
        const resp = await qcFetch(`${API_BASE}/models/list`, {
            method: 'POST',
            headers,
            body: JSON.stringify({ base_url: baseUrl, api_config_id: apiConfigId || undefined })
        });
        const data = await parseJsonResponse(resp);
        if (data.status !== 'success') {
            throw new Error(data.error || `取得失敗 (${resp.status})`);
        }
        const models = data.models || [];
        const resolvedBase = _qcNormalizeUrl(data.base_url || baseUrl);
        qcModelCache[resolvedBase] = models;
        if (resolvedBase !== baseUrl) qcModelCache[baseUrl] = models;
        document.getElementById('qcModelPicker')?.classList.remove('hidden');
        document.getElementById('qcModelSearch').value = '';
        qcFilterModels();
        _setQcModelStatus(`已載入 ${models.length} 個模型`, false);
    } catch (e) {
        _setQcModelStatus(e.message || '無法取得模型列表', true);
    }
}

function qcFilterModels() {
    const url = _qcNormalizeUrl(document.getElementById('qcApiUrl')?.value);
    const models = qcModelCache[url] || [];
    const q = (document.getElementById('qcModelSearch')?.value || '').trim().toLowerCase();
    const sel = document.getElementById('qcModelSelect');
    const modelInput = document.getElementById('qcApiModel');
    if (!sel) return;

    const filtered = q
        ? models.filter(m => m.id.toLowerCase().includes(q) || (m.name || '').toLowerCase().includes(q))
        : models;

    if (!filtered.length) {
        sel.innerHTML = '<option value="">（無符合關鍵字的模型，可直接手動輸入）</option>';
        return;
    }
    const curr = modelInput ? modelInput.value.trim() : '';
    sel.innerHTML = '<option value="">— 請選擇模型 —</option>' +
        filtered.map(m => {
            const labelText = (m.name && m.name !== m.id) ? `${m.id} — ${m.name}` : m.id;
            return `<option value="${escapeHtml(m.id)}"${m.id === curr ? ' selected' : ''}>${escapeHtml(labelText)}</option>`;
        }).join('');
}

function qcSelectModel() {
    const sel = document.getElementById('qcModelSelect');
    const modelInput = document.getElementById('qcApiModel');
    if (sel && modelInput && sel.value) {
        modelInput.value = sel.value;
    }
    qcClearTestStatus();
}

async function qcTestApi() {
    const baseUrl = _qcNormalizeUrl(document.getElementById('qcApiUrl')?.value);
    const model = (document.getElementById('qcApiModel')?.value || '').trim();
    const btn = document.getElementById('qcTestBtn');
    const statusEl = document.getElementById('qcTestStatus');
    if (!statusEl) return;

    if (!baseUrl || !model) {
        statusEl.classList.add('error');
        statusEl.textContent = '測試失敗：請先填寫端點 URL 與模型名稱';
        return;
    }

    const userKey = _qcEncodeKeysForHeader(getSessionByokKey());
    const apiConfigId = userKey ? '' : (document.getElementById('qcApiConfigSelect')?.value || '').trim();
    const headers = { 'Content-Type': 'application/json' };
    if (userKey) headers['X-User-API-Key'] = userKey;

    if (btn) {
        btn.disabled = true;
        btn.textContent = '測試中...';
    }
    statusEl.classList.remove('error');
    statusEl.textContent = '';

    try {
        const resp = await qcFetch(`${API_BASE}/models/test`, {
            method: 'POST',
            headers,
            body: JSON.stringify({ base_url: baseUrl, model, api_config_id: apiConfigId || undefined })
        });
        const contentType = (resp.headers.get('content-type') || '').toLowerCase();
        const data = contentType.includes('application/json')
            ? await resp.json().catch(() => ({}))
            : { status_code: resp.status, error: `伺服器回傳非 JSON 回應 (${resp.status})` };
        if (resp.ok && data.ok) {
            statusEl.classList.remove('error');
            statusEl.textContent = `連線成功（${data.latency_ms} ms）`;
        } else {
            const code = data.status_code || resp.status;
            const errMsg = data.error || '連線失敗';
            const suffix = String(errMsg).includes(String(code)) ? '' : ` (${code})`;
            statusEl.classList.add('error');
            statusEl.textContent = `測試失敗：${errMsg}${suffix}`;
        }
    } catch (e) {
        statusEl.classList.add('error');
        statusEl.textContent = `測試失敗：${e.message || '無法連線'}`;
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = '測試 API';
        }
    }
}

// ==================== Post-Translation AI Review ====================

function _syncAiSuggestionsFromReport(rawMap, ownerTaskId = taskId) {
    if (!rawMap || typeof rawMap !== 'object') return;
    Object.values(rawMap).forEach(s => {
        if (!s || s.segment_id === undefined) return;
        const idx = Number.isFinite(Number(s.index)) ? Number(s.index) : Number(s.segment_id);
        if (!Number.isFinite(idx)) return;
        const uid = _makeParaUid(ownerTaskId || taskId, idx);
        aiSuggestionsMap.set(uid, { ...s, _taskId: ownerTaskId || taskId, index: idx });
    });
}

function _updateAiReviewBar() {
    const bar = document.getElementById('qcAiReviewBar');
    const summaryEl = document.getElementById('qcAiReviewSummary');
    const acceptAllBtn = document.getElementById('btnAcceptAllAi');
    const stopBtn = document.getElementById('btnStopAiReview');
    const runBtn = document.getElementById('aiReviewBtn');
    if (!bar) return;

    const pendingCount = Array.from(aiSuggestionsMap.values()).filter(s => s && s.status === 'pending').length;
    if (runBtn) {
        runBtn.disabled = aiReviewRunning;
        runBtn.textContent = aiReviewRunning ? 'AI 複核中...' : 'AI 複核建議';
    }
    if (!aiReviewRunning && pendingCount === 0) {
        bar.style.display = 'none';
        return;
    }
    bar.style.display = 'flex';
    if (summaryEl && !aiReviewRunning) {
        summaryEl.textContent = `AI 複核待確認建議：${pendingCount} 筆（套用前不會自動覆寫原文）`;
    }
    if (acceptAllBtn) {
        acceptAllBtn.style.display = (!aiReviewRunning && pendingCount > 0) ? 'inline-block' : 'none';
    }
    if (stopBtn) {
        stopBtn.style.display = aiReviewRunning ? 'inline-block' : 'none';
    }
}

function stopAiReview() {
    aiReviewStopRequested = true;
    showToast('正在停止 AI 複核...', 'info');
}

async function startAiReview() {
    if (aiReviewRunning) return;
    let targetUids = Array.from(selectedIndices);
    if (targetUids.length === 0) {
        targetUids = filteredParagraphs
            .filter(p => !p.dismissed)
            .slice(0, 60)
            .map(p => p._uid || _makeParaUid(p._taskId || taskId, p.index));
    }
    if (targetUids.length === 0) {
        showToast('沒有可複核的段落', 'warning');
        return;
    }

    const byOwner = new Map();
    targetUids.forEach(uid => {
        const p = _findParaByUid(uid);
        if (!p) return;
        const owner = p._taskId || taskId;
        if (!byOwner.has(owner)) byOwner.set(owner, []);
        byOwner.get(owner).push(p);
    });

    aiReviewRunning = true;
    aiReviewStopRequested = false;
    _updateAiReviewBar();
    const summaryEl = document.getElementById('qcAiReviewSummary');
    const headers = _buildRetryHeaders();
    const cfgPayload = _getQcLlmPayload();
    let done = 0;
    let newSuggestions = 0;
    const total = targetUids.length;

    try {
        for (const [ownerId, paras] of byOwner.entries()) {
            const glossary = await fetchProjectGlossary(ownerId);
            for (let i = 0; i < paras.length; i += 15) {
                if (aiReviewStopRequested) break;
                const chunk = paras.slice(i, i + 15);
                if (summaryEl) {
                    summaryEl.textContent = `AI 複核進行中：${done} / ${total}（已產生 ${newSuggestions} 筆建議）`;
                }
                const overrides = {};
                chunk.forEach(p => {
                    overrides[String(p.index)] = p.text ?? p.translated_text ?? '';
                });
                const resp = await qcFetch(`${API_BASE}/quality-report/${encodeURIComponent(ownerId)}/ai-review`, {
                    method: 'POST',
                    headers,
                    body: JSON.stringify({
                        indices: chunk.map(p => p.index),
                        overrides,
                        glossary,
                        ...cfgPayload,
                    }),
                });
                handleAuthRedirect(resp);
                const data = await parseJsonResponse(resp);
                if (data.status !== 'success') {
                    const cls = _qcClassifyFailure(data.error, data.failure_type);
                    throw new Error(`${cls.label}：${data.error || 'AI 複核失敗'}`);
                }
                (data.suggestions || []).forEach(s => {
                    const uid = _makeParaUid(ownerId, s.index);
                    aiSuggestionsMap.set(uid, { ...s, _taskId: ownerId });
                    newSuggestions += 1;
                });
                done += chunk.length;
            }
            if (aiReviewStopRequested) break;
        }
        showToast(`AI 複核完成，共產生 ${newSuggestions} 筆安全建議`, 'success');
    } catch (err) {
        showToast(`AI 複核中斷：${err.message}`, 'error');
    } finally {
        aiReviewRunning = false;
        _updateFilterCounts();
    _renderQcTocAuditBanner();
        renderParagraphs();
    }
}

async function _resolveAiSuggestions(action, uidList) {
    const byOwner = new Map();
    uidList.forEach(uid => {
        const s = aiSuggestionsMap.get(uid);
        if (!s || s.status !== 'pending') return;
        const owner = s._taskId || taskId;
        if (!byOwner.has(owner)) byOwner.set(owner, []);
        byOwner.get(owner).push({ uid, index: s.index, s });
    });
    if (byOwner.size === 0) return;

    const headers = _buildRetryHeaders();
    for (const [ownerId, entries] of byOwner.entries()) {
        const resp = await qcFetch(`${API_BASE}/quality-report/${encodeURIComponent(ownerId)}/ai-review/apply`, {
            method: 'POST',
            headers,
            body: JSON.stringify({
                action,
                indices: entries.map(e => e.index),
            }),
        });
        handleAuthRedirect(resp);
        const data = await parseJsonResponse(resp);
        if (data.status !== 'success') {
            throw new Error(data.error || '套用失敗');
        }
        const updatedMap = new Map((data.updated_paragraphs || []).map(p => [p.index, p]));
        entries.forEach(({ uid, index, s }) => {
            s.status = action === 'accept' ? 'accepted' : 'dismissed';
            aiSuggestionsMap.set(uid, s);
            if (action === 'accept') {
                const updated = updatedMap.get(index);
                const newText = updated ? (updated.text ?? updated.translated_text) : s.suggested_dst;
                const applyToArr = (arr) => {
                    const target = arr.find(p => (p._taskId || taskId) === ownerId && p.index === index);
                    if (!target) return;
                    target.text = newText;
                    target.translated_text = newText;
                    target.edited = true;
                    if (updated) {
                        target.confidence = updated.confidence;
                        target.issue_types = updated.issue_types || [];
                        target.issues = updated.issues || [];
                    }
                };
                applyToArr(allParagraphs);
                applyToArr(problemParagraphs);
                dirtyIndices.delete(uid);
                dirtyOverrides.delete(uid);
                _setCardStatus(uid, '已套用 AI 建議', 'success');
            }
        });
    }
    _recomputeLiveReportSummary();
    updateUnsavedBanner();
    renderParagraphs();
}

async function acceptAiSuggestion(uid) {
    try {
        await _resolveAiSuggestions('accept', [uid]);
        showToast('已套用並寫入 AI 建議', 'success');
    } catch (err) {
        showToast(`套用失敗: ${err.message}`, 'error');
    }
}

async function dismissAiSuggestion(uid) {
    try {
        await _resolveAiSuggestions('dismiss', [uid]);
    } catch (err) {
        showToast(`略過失敗: ${err.message}`, 'error');
    }
}

async function acceptAllAiSuggestions() {
    const pendingUids = Array.from(aiSuggestionsMap.entries())
        .filter(([, s]) => s && s.status === 'pending')
        .map(([uid]) => uid);
    if (!pendingUids.length) return;
    try {
        await _resolveAiSuggestions('accept', pendingUids);
        showToast(`已套用 ${pendingUids.length} 筆 AI 建議`, 'success');
    } catch (err) {
        showToast(`批量套用失敗: ${err.message}`, 'error');
    }
}

async function rescanQualityReport() {
    const btn = document.getElementById('rescanReportBtn');
    const targets = isMultiBookMode ? [...taskIds] : [taskId];
    if (!targets.length) return;
    if (btn) {
        btn.disabled = true;
        btn.textContent = '重新掃描中...';
    }
    try {
        let totalProblems = 0;
        for (const tid of targets) {
            const resp = await qcFetch(`${API_BASE}/quality-report/${encodeURIComponent(tid)}/rescan`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
            });
            handleAuthRedirect(resp);
            const data = await parseJsonResponse(resp);
            if (!resp.ok || data.status !== 'success') {
                throw new Error(data.error || '重新掃描失敗');
            }
            totalProblems += Number((data.summary && data.summary.problem_count) || 0);
        }
        await loadQualityReport(false);
        showToast(`重新掃描完成，目前偵測到 ${totalProblems} 筆需關注段落`, 'success');
    } catch (err) {
        showToast(`重新掃描失敗: ${err.message}`, 'error');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = '重新掃描規則';
        }
    }
}

async function repairBrokenEpub() {
    const targets = (isMultiBookMode ? [...taskIds] : [taskId]).filter(tid => {
        const meta = bookMetaByTaskId.get(tid);
        return (meta && meta.fileType === 'epub') || reportFileType === 'epub';
    });
    if (!targets.length) {
        showToast('目前沒有可修復的 EPUB 專案', 'error');
        return;
    }
    const btn = document.getElementById('repairEpubBtn');
    if (btn) {
        btn.disabled = true;
        btn.textContent = '修復重建中...';
    }
    try {
        let repairedCount = 0;
        let matchedTotal = 0;
        for (const tid of targets) {
            const resp = await qcFetch(`${API_BASE}/quality-report/${encodeURIComponent(tid)}/repair-epub`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
            });
            handleAuthRedirect(resp);
            const data = await parseJsonResponse(resp);
            if (!resp.ok || data.status !== 'success') {
                throw new Error(data.error || 'EPUB 修復失敗');
            }
            repairedCount += 1;
            matchedTotal += Number(data.matched_translations || 0);
        }
        await loadQualityReport(false);
        showToast(`已無損修復 ${repairedCount} 卷 EPUB 檔頭（套用 ${matchedTotal} 段已存譯文，0 Token）並重掃完畢`, 'success');
    } catch (err) {
        showToast(`EPUB 修復失敗: ${err.message}`, 'error');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = '修復 EPUB 檔頭 (0 Token)';
        }
    }
}

// ==================== 批量替換 (Quality Checker) ====================

const qcReplaceState = {
    rules: [{ src: '', dst: '', regex: false, case_sensitive: true, enabled: true }],
    busy: false,
    report: null,
};

function _qcEscapeHtml(str) {
    return String(str || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}

function _qcGetReplaceTargetIds() {
    if (isMultiBookMode && Array.isArray(taskIds) && taskIds.length > 0) {
        if (selectedBookTaskId) return [selectedBookTaskId];
        return [...taskIds];
    }
    return taskId ? [taskId] : [];
}

function openQcBatchReplaceModal() {
    const modal = document.getElementById('qcBatchReplaceModal');
    if (!modal) return;
    const targets = _qcGetReplaceTargetIds();
    const scopeEl = document.getElementById('qcReplaceScopeText');
    if (scopeEl) {
        scopeEl.textContent = targets.length > 1
            ? `目標範圍：已載入合集全部 ${targets.length} 卷（套用後將自動重掃質量報告）`
            : `目標範圍：目前檢視中的單卷專案（套用後將自動重掃質量報告）`;
    }
    qcRenderReplaceRules();
    modal.style.display = 'flex';
}

function closeQcBatchReplaceModal() {
    const modal = document.getElementById('qcBatchReplaceModal');
    if (modal) modal.style.display = 'none';
}

function qcAddReplaceRule(src = '', dst = '', regex = false, caseSensitive = true) {
    qcReplaceState.rules.push({
        src,
        dst,
        regex: Boolean(regex),
        case_sensitive: caseSensitive !== false,
        enabled: true,
    });
    qcRenderReplaceRules();
}

function qcDeleteReplaceRule(idx) {
    qcReplaceState.rules.splice(idx, 1);
    if (qcReplaceState.rules.length === 0) {
        qcReplaceState.rules.push({ src: '', dst: '', regex: false, case_sensitive: true, enabled: true });
    }
    qcRenderReplaceRules();
}

function qcUpdateReplaceRule(idx, field, value) {
    const r = qcReplaceState.rules[idx];
    if (!r) return;
    r[field] = value;
    const countEl = document.getElementById('qcReplaceRuleCount');
    if (countEl) {
        const active = qcReplaceState.rules.filter(item => item.enabled && item.src).length;
        countEl.textContent = `${active} / ${qcReplaceState.rules.length} 條啟用`;
    }
}

function qcTogglePasteRulesBox(forceState) {
    const box = document.getElementById('qcReplacePasteBox');
    if (!box) return;
    const show = typeof forceState === 'boolean' ? forceState : box.style.display === 'none';
    box.style.display = show ? 'block' : 'none';
}

function qcRenderReplaceRules() {
    const container = document.getElementById('qcReplaceRulesContainer');
    const countEl = document.getElementById('qcReplaceRuleCount');
    const kw = (document.getElementById('qcReplaceRuleSearch')?.value || '').trim().toLowerCase();
    if (!container) return;

    const activeCount = qcReplaceState.rules.filter(r => r.enabled && r.src).length;
    if (countEl) countEl.textContent = `${activeCount} / ${qcReplaceState.rules.length} 條啟用`;

    const visible = qcReplaceState.rules
        .map((rule, idx) => ({ rule, idx }))
        .filter(({ rule }) => !kw || String(rule.src || '').toLowerCase().includes(kw) || String(rule.dst || '').toLowerCase().includes(kw));

    if (!visible.length) {
        container.innerHTML = `<div class="qc-replace-empty">${kw ? '沒有符合搜尋條件的規則' : '尚未新增規則'}</div>`;
        return;
    }

    container.innerHTML = visible.map(({ rule, idx }) => `
        <div class="qc-replace-rule-row">
            <input type="checkbox" ${rule.enabled ? 'checked' : ''} title="啟用此規則" onchange="qcUpdateReplaceRule(${idx}, 'enabled', this.checked)">
            <input type="text" class="qc-replace-input" data-field="src" value="${_qcEscapeHtml(rule.src)}" placeholder="尋找原文 / 正則" oninput="qcUpdateReplaceRule(${idx}, 'src', this.value)">
            <span class="qc-replace-arrow">→</span>
            <input type="text" class="qc-replace-input" data-field="dst" value="${_qcEscapeHtml(rule.dst)}" placeholder="替換為（可留空刪除）" oninput="qcUpdateReplaceRule(${idx}, 'dst', this.value)">
            <label class="qc-replace-flag" title="使用正則表達式"><input type="checkbox" ${rule.regex ? 'checked' : ''} onchange="qcUpdateReplaceRule(${idx}, 'regex', this.checked)"> 正則</label>
            <label class="qc-replace-flag" title="區分大小寫"><input type="checkbox" ${rule.case_sensitive ? 'checked' : ''} onchange="qcUpdateReplaceRule(${idx}, 'case_sensitive', this.checked)"> 大小寫</label>
            <button type="button" class="btn btn-secondary" style="padding:4px 8px;font-size:12px;" onclick="qcDeleteReplaceRule(${idx})">刪</button>
        </div>
    `).join('');
}

function _qcMergeImportedRules(imported) {
    if (!Array.isArray(imported) || !imported.length) return 0;
    if (qcReplaceState.rules.length === 1 && !qcReplaceState.rules[0].src && !qcReplaceState.rules[0].dst) {
        qcReplaceState.rules = [];
    }
    for (const r of imported) {
        if (!r || !r.src) continue;
        qcReplaceState.rules.push({
            src: String(r.src),
            dst: String(r.dst || ''),
            regex: Boolean(r.regex),
            case_sensitive: r.case_sensitive !== false,
            enabled: r.enabled !== false,
        });
    }
    if (!qcReplaceState.rules.length) {
        qcReplaceState.rules.push({ src: '', dst: '', regex: false, case_sensitive: true, enabled: true });
    }
    qcRenderReplaceRules();
    return imported.length;
}

async function qcImportPastedRules() {
    const input = document.getElementById('qcReplacePasteInput');
    const text = (input?.value || '').trim();
    if (!text) {
        showToast('請先貼上規則內容', 'error');
        return;
    }
    try {
        const resp = await qcFetch(`${API_BASE}/replacement/parse-rules`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ rules_text: text }),
        });
        const data = await parseJsonResponse(resp);
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '規則解析失敗');
        }
        const added = _qcMergeImportedRules(data.rules || []);
        qcTogglePasteRulesBox(false);
        if (input) input.value = '';
        showToast(`已匯入 ${added} 條規則${(data.warnings && data.warnings.length) ? `（略過 ${data.warnings.length} 行）` : ''}`, 'success');
    } catch (err) {
        showToast(err.message || '規則解析失敗', 'error');
    }
}

async function qcHandleRuleFileImport(event) {
    const file = event.target?.files?.[0];
    if (event.target) event.target.value = '';
    if (!file) return;
    try {
        const fd = new FormData();
        fd.append('file', file);
        const resp = await qcFetch(`${API_BASE}/replacement/parse-rules`, { method: 'POST', body: fd });
        const data = await parseJsonResponse(resp);
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '規則檔匯入失敗');
        }
        const added = _qcMergeImportedRules(data.rules || []);
        showToast(`從 ${file.name} 匯入 ${added} 條規則`, 'success');
    } catch (err) {
        showToast(err.message || '規則檔匯入失敗', 'error');
    }
}

function qcExportRulesTxt() {
    const valid = qcReplaceState.rules.filter(r => r && r.src);
    if (!valid.length) {
        showToast('目前沒有可匯出的規則', 'error');
        return;
    }
    const content = valid.map(r => {
        const useAnchor = r.src.endsWith(' ') || r.src.endsWith('\t') || r.dst.startsWith(' ') || r.dst.startsWith('\t');
        return `${r.src}${useAnchor ? '#->#' : '->'}${r.dst}`;
    }).join('\n') + '\n';
    const blob = new Blob([content], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'replacement_rules.txt';
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function _qcSetReplaceStatus(msg, kind = 'info') {
    const el = document.getElementById('qcReplaceStatus');
    if (!el) return;
    if (!msg) {
        el.style.display = 'none';
        el.textContent = '';
        el.className = 'qc-replace-status';
        return;
    }
    el.style.display = 'block';
    el.className = `qc-replace-status ${kind === 'error' ? 'is-error' : kind === 'success' ? 'is-success' : ''}`;
    el.textContent = msg;
}

function _qcRenderReplaceReport(data) {
    const box = document.getElementById('qcReplaceReportBox');
    if (!box) return;
    const ruleSums = Array.isArray(data.rule_summaries) ? data.rule_summaries : [];
    const errs = Array.isArray(data.errors) ? data.errors : [];

    const errHtml = errs.length
        ? `<div class="qc-replace-status is-error">規則執行警告：${errs.map(_qcEscapeHtml).join('；')}</div>`
        : '';

    const rulesHtml = ruleSums.length
        ? ruleSums.map(rs => {
            const occs = Array.isArray(rs.occurrences) ? rs.occurrences : [];
            const occItems = occs.map(o => `
                <div class="qc-replace-occ-item">
                    <div class="qc-replace-occ-meta">${_qcEscapeHtml(o.file_name)} · ${_qcEscapeHtml(o.location || '')}</div>
                    <div>${_qcEscapeHtml(o.before_context)}<span class="qc-replace-match">${_qcEscapeHtml(o.match_text)}</span> → <span class="qc-replace-after">${_qcEscapeHtml(o.replacement_text)}</span>${_qcEscapeHtml(o.after_context)}</div>
                </div>
            `).join('');
            return `
                <details class="qc-replace-rule-detail" open>
                    <summary>
                        <span><code>${_qcEscapeHtml(rs.src)}</code> → <code>${_qcEscapeHtml(rs.dst || '（刪除）')}</code></span>
                        <span style="font-family:var(--font-mono);color:var(--accent-primary);font-weight:600;">${rs.match_count} 處</span>
                    </summary>
                    <div class="qc-replace-occ-list">${occItems}</div>
                </details>
            `;
        }).join('')
        : '<div class="qc-replace-empty">未命中任何符合條件的內容</div>';

    box.innerHTML = `
        <div class="qc-replace-stats">
            <div class="qc-replace-stat"><div class="qc-replace-stat-label">掃描卷數</div><div class="qc-replace-stat-val">${data.total_files || 0}</div></div>
            <div class="qc-replace-stat"><div class="qc-replace-stat-label">命中卷數</div><div class="qc-replace-stat-val">${data.changed_files || 0}</div></div>
            <div class="qc-replace-stat"><div class="qc-replace-stat-label">總替換次數</div><div class="qc-replace-stat-val">${data.total_replacements || 0}</div></div>
        </div>
        ${errHtml}
        ${rulesHtml}
    `;
    box.style.display = 'flex';
}

async function qcRunBatchReplace(dryRun) {
    if (qcReplaceState.busy) return;
    const validRules = qcReplaceState.rules.filter(r => r && r.enabled && String(r.src || '').length > 0);
    if (!validRules.length) {
        _qcSetReplaceStatus('請至少輸入一條已啟用的替換規則', 'error');
        return;
    }
    const targetIds = _qcGetReplaceTargetIds();
    if (!targetIds.length) {
        _qcSetReplaceStatus('找不到目前載入的專案任務 ID', 'error');
        return;
    }

    const previewBtn = document.getElementById('qcReplacePreviewBtn');
    const applyBtn = document.getElementById('qcReplaceApplyBtn');
    qcReplaceState.busy = true;
    if (previewBtn) previewBtn.disabled = true;
    if (applyBtn) applyBtn.disabled = true;
    _qcSetReplaceStatus(dryRun ? '正在掃描預覽替換影響...' : '正在套用批量替換並重新掃描報告...', 'info');

    try {
        const resp = await qcFetch(`${API_BASE}/replacement/projects`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                task_ids: targetIds,
                rules: validRules,
                dry_run: Boolean(dryRun),
            }),
        });
        handleAuthRedirect(resp);
        const data = await parseJsonResponse(resp);
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '批量替換執行失敗');
        }
        _qcRenderReplaceReport(data);
        if (dryRun) {
            _qcSetReplaceStatus(`預覽完成：預計共替換 ${data.total_replacements || 0} 處（尚未寫入檔案）`, 'success');
        } else {
            _qcSetReplaceStatus(`已套用 ${data.total_replacements || 0} 處替換並更新質量報告`, 'success');
            await loadQualityReport(false);
            showToast(`批量替換完成：共更新 ${data.total_replacements || 0} 處`, 'success');
        }
    } catch (err) {
        _qcSetReplaceStatus(`執行失敗：${err.message || err}`, 'error');
    } finally {
        qcReplaceState.busy = false;
        if (previewBtn) previewBtn.disabled = false;
        if (applyBtn) applyBtn.disabled = false;
    }
}

// ==================== AI 校對助手 (Interactive Proofreading Assistant) ====================

const qcAiAssistState = {
    history: [],
    busy: false,
};

function toggleQcAiAssistDrawer(forceState) {
    const drawer = document.getElementById('qcAiAssistDrawer');
    if (!drawer) return;
    const isHidden = drawer.style.display === 'none' || !drawer.style.display;
    const show = typeof forceState === 'boolean' ? forceState : isHidden;
    drawer.style.display = show ? 'block' : 'none';
    if (show) {
        const scopeEl = document.getElementById('qcAiAssistScopeText');
        if (scopeEl) {
            const selCount = selectedIndices.size;
            scopeEl.textContent = selCount > 0
                ? `目前已勾選 ${selCount} 個段落（將納入上下文一併分析）`
                : '尚未勾選段落，將自動分析目前篩選列表前 15 個問題段落';
        }
    }
}

function clearQcAiAssistHistory() {
    qcAiAssistState.history = [];
    const box = document.getElementById('qcAiAssistMessages');
    if (box) {
        box.innerHTML = '<div class="qc-ai-assist-empty">點擊上方快捷按鈕或輸入問題，AI 校對助手會檢查選中／問題段落並提供可一鍵套用的安全修訂建議。</div>';
    }
}

function _renderQcAiAssistHistory() {
    const box = document.getElementById('qcAiAssistMessages');
    if (!box) return;
    if (!qcAiAssistState.history.length) {
        clearQcAiAssistHistory();
        return;
    }
    box.innerHTML = qcAiAssistState.history.map(turn => {
        const roleLabel = turn.role === 'user' ? '譯者' : 'AI 校對助手';
        const bodyHtml = escapeHtml(turn.content || '').replace(/\n/g, '<br>');
        const suggs = Array.isArray(turn.suggestions) ? turn.suggestions : [];
        const suggHtml = suggs.length > 0
            ? `<div class="qc-ai-assist-sugg-list">${suggs.map(s => {
                const uid = _makeParaUid(s._taskId || taskId, s.index);
                const liveSugg = aiSuggestionsMap.get(uid) || s;
                const resolved = liveSugg.status === 'accepted'
                    ? '<span style="color:var(--accent-primary);font-weight:600;">✓ 已套用</span>'
                    : (liveSugg.status === 'dismissed'
                        ? '<span style="color:var(--text-muted);">已略過</span>'
                        : `<div style="display:flex;gap:6px;"><button type="button" class="btn btn-primary" style="padding:4px 10px;font-size:11.5px;" onclick="acceptAiSuggestion('${escapeHtml(uid)}').then(_renderQcAiAssistHistory)">套用建議修訂</button><button type="button" class="btn btn-secondary" style="padding:4px 10px;font-size:11.5px;" onclick="dismissAiSuggestion('${escapeHtml(uid)}').then(_renderQcAiAssistHistory)">略過</button></div>`);
                return `
                    <div class="qc-ai-assist-sugg-card">
                        <div class="qc-ai-assist-sugg-head">
                            <span>段落 #${Number(s.index) + 1} · ${escapeHtml(s.issue || '修訂')}</span>
                            <span>${escapeHtml(s.reason || '')}</span>
                        </div>
                        <div class="qc-ai-assist-sugg-diff">
                            <span class="old">${escapeHtml(s.original_dst || '')}</span>
                            <span class="new">${escapeHtml(s.suggested_dst || '')}</span>
                        </div>
                        ${resolved}
                    </div>
                `;
            }).join('')}</div>`
            : '';
        return `
            <div class="qc-ai-assist-turn ${turn.role === 'user' ? 'user' : 'assistant'}">
                <div class="qc-ai-assist-role">${roleLabel}</div>
                <div>${bodyHtml}</div>
                ${suggHtml}
            </div>
        `;
    }).join('');
    box.scrollTop = box.scrollHeight;
}

async function sendQcAiAssist(mode = 'chat') {
    if (qcAiAssistState.busy) return;
    toggleQcAiAssistDrawer(true);

    const inputEl = document.getElementById('qcAiAssistInput');
    const question = (inputEl ? inputEl.value : '').trim();
    if (mode === 'chat' && !question) {
        showToast('請輸入想討論的問題或修訂要求', 'warning');
        return;
    }

    let targetUids = Array.from(selectedIndices);
    if (targetUids.length === 0) {
        targetUids = filteredParagraphs
            .filter(p => !p.dismissed)
            .slice(0, 15)
            .map(p => p._uid || _makeParaUid(p._taskId || taskId, p.index));
    }
    if (targetUids.length === 0) {
        targetUids = allParagraphs.slice(0, 12).map(p => p._uid || _makeParaUid(p._taskId || taskId, p.index));
    }

    const byOwner = new Map();
    targetUids.forEach(uid => {
        const p = _findParaByUid(uid);
        if (!p) return;
        const owner = p._taskId || taskId;
        if (!byOwner.has(owner)) byOwner.set(owner, []);
        byOwner.get(owner).push(p);
    });
    if (byOwner.size === 0 && taskId) {
        byOwner.set(taskId, []);
    }

    const userText = question || ({
        diagnose: '請診斷目前問題段落的異常與優先處理建議。',
        discuss: '請針對選中段落討論修辭與稱謂修訂建議。',
        unify: '請統一本頁選中／問題段落的人名與稱謂譯名。',
    }[mode] || '請協助分析目前校對段落。');

    qcAiAssistState.history.push({ role: 'user', content: userText });
    if (mode === 'chat' && inputEl) inputEl.value = '';
    _renderQcAiAssistHistory();

    qcAiAssistState.busy = true;
    const sendBtn = document.getElementById('qcAiAssistSendBtn');
    if (sendBtn) {
        sendBtn.disabled = true;
        sendBtn.textContent = '分析中...';
    }

    const headers = _buildRetryHeaders();
    const cfgPayload = _getQcLlmPayload();
    const replies = [];
    const allSuggs = [];

    try {
        for (const [ownerId, paras] of byOwner.entries()) {
            const glossary = await fetchProjectGlossary(ownerId);
            const overrides = {};
            paras.forEach(p => {
                overrides[String(p.index)] = p.text ?? p.translated_text ?? '';
            });
            const resp = await qcFetch(`${API_BASE}/quality-report/${encodeURIComponent(ownerId)}/ai-assist`, {
                method: 'POST',
                headers,
                body: JSON.stringify({
                    mode,
                    question: userText,
                    indices: paras.map(p => p.index),
                    overrides,
                    glossary,
                    history: qcAiAssistState.history
                        .slice(0, -1)
                        .slice(-6)
                        .map(h => ({ role: h.role, content: h.content })),
                    ...cfgPayload,
                }),
            });
            handleAuthRedirect(resp);
            const data = await parseJsonResponse(resp);
            if (!resp.ok || data.status !== 'success') {
                const cls = _qcClassifyFailure(data.error, data.failure_type);
                throw new Error(`${cls.label}：${data.error || 'AI 校對助手失敗'}`);
            }
            if (data.reply) replies.push(data.reply);
            (data.suggestions || []).forEach(s => {
                const uid = _makeParaUid(ownerId, s.index);
                const fullSugg = { ...s, _taskId: ownerId };
                aiSuggestionsMap.set(uid, fullSugg);
                allSuggs.push(fullSugg);
            });
        }

        qcAiAssistState.history.push({
            role: 'assistant',
            content: replies.join('\n\n') || '已完成分析，請檢視下方修訂建議。',
            suggestions: allSuggs,
        });
        _updateFilterCounts();
    _renderQcTocAuditBanner();
        _updateAiReviewBar();
        renderParagraphs();
        _renderQcAiAssistHistory();
        if (allSuggs.length > 0) {
            showToast(`AI 校對助手已產生 ${allSuggs.length} 筆可套用修訂建議`, 'success');
        }
    } catch (err) {
        qcAiAssistState.history.push({
            role: 'assistant',
            content: `校對助手失敗：${err.message}`,
            suggestions: [],
        });
        _renderQcAiAssistHistory();
        showToast(`AI 校對助手失敗：${err.message}`, 'error');
    } finally {
        qcAiAssistState.busy = false;
        if (sendBtn) {
            sendBtn.disabled = false;
            sendBtn.textContent = '詢問助手';
        }
    }
}
