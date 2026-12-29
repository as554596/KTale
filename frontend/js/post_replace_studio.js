// ==================== 譯後替換工具與繁體符號設定 ====================

const POST_REPLACE_GUEST_STORAGE_KEY = 'ktale_post_replace_config';

const _batchReplaceState = {
    mode: 'files',
    files: [],
    rules: [],
    defaultRules: [],
    simplifiedDefaultRules: [],
    ruleFilter: 'all',
    configLoaded: false,
    busy: false,
};

const _quoteRestoreState = {
    mode: 'files',
    koFiles: [],
    zhFiles: [],
    busy: false,
};

document.addEventListener('DOMContentLoaded', () => {
    _renderBatchReplaceRules();
    _renderBatchReplaceFiles();
    _renderQuoteRestoreFiles('ko');
    _renderQuoteRestoreFiles('zh');
    loadPostReplaceConfig();
});

function _cloneReplaceRules(rules) {
    return (Array.isArray(rules) ? rules : []).map((r, idx) => ({
        id: String(r.id || `rule_${idx}`),
        src: String(r.src || ''),
        dst: String(r.dst || ''),
        regex: Boolean(r.regex),
        case_sensitive: r.case_sensitive !== false,
        enabled: r.enabled !== false,
        builtin: Boolean(r.builtin),
        group: String(r.group || ''),
        description: String(r.description || ''),
    }));
}

function getGuestPostReplaceConfigPayload() {
    return {
        auto_apply_on_translate: Boolean(document.getElementById('postReplaceAutoApplyToggle')?.checked ?? true),
        auto_punctuation_fix: false,
        auto_restore_quotes: Boolean(document.getElementById('postReplaceAutoRestoreQuotesToggle')?.checked ?? true),
        rules: _cloneReplaceRules(_batchReplaceState.rules.filter(r => r && r.src)),
    };
}

function _applyPostReplaceConfigToUI(cfg, defaultRules, simplifiedDefaultRules) {
    if (Array.isArray(defaultRules) && defaultRules.length) {
        _batchReplaceState.defaultRules = _cloneReplaceRules(defaultRules);
    }
    if (Array.isArray(simplifiedDefaultRules) && simplifiedDefaultRules.length) {
        _batchReplaceState.simplifiedDefaultRules = _cloneReplaceRules(simplifiedDefaultRules);
    }

    const autoApplyEl = document.getElementById('postReplaceAutoApplyToggle');
    const autoRestoreEl = document.getElementById('postReplaceAutoRestoreQuotesToggle');
    if (autoApplyEl) autoApplyEl.checked = cfg.auto_apply_on_translate !== false;
    if (autoRestoreEl) autoRestoreEl.checked = cfg.auto_restore_quotes !== false;

    const curLang = typeof normalizeOutputLanguage === 'function'
        ? normalizeOutputLanguage(state.settings?.output_language || 'zh-HK')
        : (state.settings?.output_language || 'zh-HK');
    const isSimp = curLang === 'simplified';
    const defaultPool = isSimp && _batchReplaceState.simplifiedDefaultRules.length
        ? _batchReplaceState.simplifiedDefaultRules
        : _batchReplaceState.defaultRules;

    const rulesSource = (Array.isArray(cfg.rules) && cfg.rules.length)
        ? cfg.rules
        : defaultPool;
    _batchReplaceState.rules = rulesSource.length
        ? _cloneReplaceRules(rulesSource)
        : [{ id: 'custom_0', src: '', dst: '', regex: false, case_sensitive: true, enabled: true, builtin: false, group: '', description: '' }];

    _batchReplaceState.configLoaded = true;
    _renderBatchReplaceRules();
    syncPostReplaceLanguageUI(curLang);
}

function syncPostReplaceLanguageUI(rawLang) {
    const norm = typeof normalizeOutputLanguage === 'function'
        ? normalizeOutputLanguage(rawLang || state.settings?.output_language || 'zh-HK')
        : String(rawLang || 'zh-HK');
    const isSimp = norm === 'simplified';
    const badge = document.getElementById('postReplaceLangModeBadge');
    if (badge) {
        badge.textContent = isSimp
            ? '輸出語系：簡體中文（自動略過繁體規則）'
            : `輸出語系：${norm === 'zh-TW' ? '台灣繁體' : '香港繁體'}`;
        badge.className = `badge ${isSimp ? 'badge-processing' : 'badge-completed'}`;
    }
    const qSel = document.getElementById('quoteRestoreStyleSelect');
    if (qSel && !qSel.dataset.userPicked) {
        qSel.value = isSimp ? 'simplified' : 'traditional';
    }
}

async function loadPostReplaceConfig() {
    try {
        const resp = await apiFetch('/api/post-replace/config');
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.status !== 'success') return;

        let cfg = data.config || {};
        if (!state.authStatus || !state.authStatus.authenticated) {
            try {
                const rawGuest = localStorage.getItem(POST_REPLACE_GUEST_STORAGE_KEY);
                if (rawGuest) {
                    const parsed = JSON.parse(rawGuest);
                    if (parsed && typeof parsed === 'object') {
                        cfg = { ...cfg, ...parsed };
                    }
                }
            } catch (e) {}
        }
        _applyPostReplaceConfigToUI(cfg, data.default_rules, data.simplified_default_rules);
    } catch (err) {
        console.error('Failed to load post-replace config:', err);
    }
}

async function savePostReplaceConfig() {
    const payload = getGuestPostReplaceConfigPayload();
    try {
        localStorage.setItem(POST_REPLACE_GUEST_STORAGE_KEY, JSON.stringify(payload));
    } catch (e) {}

    if (!state.authStatus || !state.authStatus.authenticated) {
        showToast('已在目前瀏覽器暫存譯後替換設定（登入後可永久保存至帳號）');
        return;
    }

    const btn = document.getElementById('btnSavePostReplaceConfig');
    if (btn) {
        btn.disabled = true;
        btn.textContent = '儲存中...';
    }
    try {
        const resp = await apiFetch('/api/post-replace/config', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ config: payload }),
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '儲存設定失敗');
        }
        showToast('已儲存為永久譯後替換設定（新翻譯、重譯與下載/合併皆會自動套用）');
    } catch (err) {
        showToast('儲存失敗：' + (err.message || '未知錯誤'));
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = '儲存為永久譯後設定';
        }
    }
}

function resetPostReplaceToDefaults(mode = '') {
    const resolvedMode = mode || (
        typeof normalizeOutputLanguage === 'function' && normalizeOutputLanguage(state.settings?.output_language || '') === 'simplified'
            ? 'simplified'
            : 'traditional'
    );
    const pool = resolvedMode === 'simplified'
        ? _batchReplaceState.simplifiedDefaultRules
        : _batchReplaceState.defaultRules;
    const defaults = _cloneReplaceRules(pool);
    if (!defaults.length) {
        loadPostReplaceConfig();
        return;
    }
    const customRules = _cloneReplaceRules(_batchReplaceState.rules.filter(r => r && !r.builtin && r.src));
    _batchReplaceState.rules = [...defaults, ...customRules];
    _renderBatchReplaceRules();
    const label = resolvedMode === 'simplified' ? '簡體符號清理規則' : '繁體符號規則';
    showToast(`已載入 ${defaults.length} 條系統預設${label}（自訂規則已保留，記得按「儲存為永久譯後設定」）`);
}

function setBatchReplaceRuleFilter(filterVal) {
    _batchReplaceState.ruleFilter = ['all', 'builtin', 'custom'].includes(filterVal) ? filterVal : 'all';
    _renderBatchReplaceRules();
}

function setAllBatchReplaceRulesEnabled(enabled) {
    const kw = (document.getElementById('batchReplaceRuleSearch')?.value || '').trim().toLowerCase();
    const rf = _batchReplaceState.ruleFilter || 'all';
    let changed = 0;
    _batchReplaceState.rules.forEach(rule => {
        if (rf === 'builtin' && !rule.builtin) return;
        if (rf === 'custom' && rule.builtin) return;
        if (kw && !String(rule.src || '').toLowerCase().includes(kw) && !String(rule.dst || '').toLowerCase().includes(kw) && !String(rule.description || '').toLowerCase().includes(kw)) {
            return;
        }
        if (Boolean(rule.enabled) !== Boolean(enabled)) {
            rule.enabled = Boolean(enabled);
            changed++;
        }
    });
    _renderBatchReplaceRules();
    showToast(`${enabled ? '已啟用' : '已停用'} ${changed} 條規則（記得按「儲存為永久譯後設定」保存）`);
}

function switchBatchReplaceMode(mode) {
    _batchReplaceState.mode = mode === 'projects' ? 'projects' : 'files';
    const filesPane = document.getElementById('brFilesPane');
    const projPane = document.getElementById('brProjectsPane');
    const btnFiles = document.getElementById('btnBrModeFiles');
    const btnProj = document.getElementById('btnBrModeProjects');
    const isProj = _batchReplaceState.mode === 'projects';
    if (filesPane) filesPane.classList.toggle('hidden', isProj);
    if (projPane) projPane.classList.toggle('hidden', !isProj);
    if (btnFiles) {
        btnFiles.classList.toggle('btn-primary', !isProj);
        btnFiles.classList.toggle('btn-secondary', isProj);
    }
    if (btnProj) {
        btnProj.classList.toggle('btn-primary', isProj);
        btnProj.classList.toggle('btn-secondary', !isProj);
    }
}

function _populateCompletedProjectSelect(selId) {
    const sel = document.getElementById(selId);
    if (!sel) return;
    const prev = sel.value;
    const entries = _groupProjectsIntoDisplayEntries(state.projects || []);
    const isCompletedTranslatable = p => {
        if (!p) return false;
        const hasOutput = p.status === 'completed' || Boolean(p.meta && p.meta.result_file);
        if (!hasOutput) return false;
        const name = String(p.original_filename || p.filename || '').toLowerCase();
        const ftype = String(p.file_type || '').toLowerCase();
        return ftype === 'epub' || ftype === 'txt' || name.endsWith('.epub') || name.endsWith('.txt');
    };
    const seriesOpts = [];
    const singleOpts = [];
    entries.forEach(entry => {
        if (entry.kind === 'series') {
            const doneVols = entry.volumes.filter(isCompletedTranslatable);
            if (doneVols.length >= 1) {
                seriesOpts.push(`<option value="series:${escapeHtml(entry.seriesId)}">【整個合集】${escapeHtml(_cleanDisplayProjectTitle(entry.title))}（${doneVols.length} 卷）</option>`);
            }
        } else if (isCompletedTranslatable(entry.project)) {
            const p = entry.project;
            const label = _cleanDisplayProjectTitle(p.original_filename || p.filename || p.id);
            singleOpts.push(`<option value="project:${escapeHtml(p.id)}">${escapeHtml(label)}</option>`);
        }
    });
    let html = '<option value="">選擇已完成的專案或合集...</option>';
    if (seriesOpts.length) html += `<optgroup label="合集專案（一次套用全部卷）">${seriesOpts.join('')}</optgroup>`;
    if (singleOpts.length) html += `<optgroup label="單卷專案">${singleOpts.join('')}</optgroup>`;
    sel.innerHTML = html;
    if (prev && sel.querySelector(`option[value="${CSS.escape(prev)}"]`)) {
        sel.value = prev;
    } else {
        const activeKey = state.currentSeriesId
            ? `series:${state.currentSeriesId}`
            : (state.currentProjectId ? `project:${state.currentProjectId}` : '');
        if (activeKey && sel.querySelector(`option[value="${CSS.escape(activeKey)}"]`)) {
            sel.value = activeKey;
        }
    }
}

function _refreshBatchReplaceProjectSelect() {
    _populateCompletedProjectSelect('batchReplaceProjectSelect');
}

function _refreshQuoteRestoreProjectSelect() {
    _populateCompletedProjectSelect('quoteRestoreProjectSelect');
    _syncQuoteRestoreLoadedProjectUI();
}

function handleBatchReplaceFileSelect(event) {
    const picked = Array.from(event.target?.files || []);
    if (event.target) event.target.value = '';
    for (const f of picked) {
        if (!/\.(epub|txt)$/i.test(f.name)) {
            showToast(`僅支援 EPUB 與 TXT 檔案：${f.name}`);
            continue;
        }
        _batchReplaceState.files.push(f);
    }
    _renderBatchReplaceFiles();
}

function removeBatchReplaceFile(idx) {
    _batchReplaceState.files.splice(idx, 1);
    _renderBatchReplaceFiles();
}

function clearBatchReplaceFiles() {
    _batchReplaceState.files = [];
    _renderBatchReplaceFiles();
}

function _renderBatchReplaceFiles() {
    const el = document.getElementById('batchReplaceFilesList');
    if (!el) return;
    if (!_batchReplaceState.files.length) {
        el.innerHTML = '<span style="font-size:12.5px;color:var(--text-muted);">尚未選擇檔案</span>';
        return;
    }
    el.innerHTML = _batchReplaceState.files.map((f, idx) => `
        <span class="br-file-chip">
            <span>${escapeHtml(f.name)}</span>
            <button type="button" class="btn btn-secondary btn-sm" style="padding:1px 6px;font-size:11px;" onclick="removeBatchReplaceFile(${idx})">✕</button>
        </span>
    `).join('');
}

function addBatchReplaceRule(src = '', dst = '', regex = false, caseSensitive = true) {
    _batchReplaceState.rules.push({
        src,
        dst,
        regex: Boolean(regex),
        case_sensitive: caseSensitive !== false,
        enabled: true,
    });
    _renderBatchReplaceRules();
}

function deleteBatchReplaceRule(idx) {
    _batchReplaceState.rules.splice(idx, 1);
    if (!_batchReplaceState.rules.length) {
        _batchReplaceState.rules.push({ src: '', dst: '', regex: false, case_sensitive: true, enabled: true });
    }
    _renderBatchReplaceRules();
}

function updateBatchReplaceRule(idx, field, value) {
    const r = _batchReplaceState.rules[idx];
    if (!r) return;
    r[field] = value;
    const countEl = document.getElementById('batchReplaceRuleCount');
    if (countEl) {
        const active = _batchReplaceState.rules.filter(item => item.enabled && item.src).length;
        countEl.textContent = `${active} / ${_batchReplaceState.rules.length} 條啟用`;
    }
}

function _renderBatchReplaceRules() {
    const container = document.getElementById('batchReplaceRulesContainer');
    const countEl = document.getElementById('batchReplaceRuleCount');
    const kw = (document.getElementById('batchReplaceRuleSearch')?.value || '').trim().toLowerCase();
    const rf = _batchReplaceState.ruleFilter || 'all';
    if (!container) return;

    const active = _batchReplaceState.rules.filter(r => r.enabled && r.src).length;
    if (countEl) countEl.textContent = `${active} / ${_batchReplaceState.rules.length} 條啟用`;

    const visible = _batchReplaceState.rules
        .map((rule, idx) => ({ rule, idx }))
        .filter(({ rule }) => {
            if (rf === 'builtin' && !rule.builtin) return false;
            if (rf === 'custom' && rule.builtin) return false;
            if (!kw) return true;
            return (
                String(rule.src || '').toLowerCase().includes(kw) ||
                String(rule.dst || '').toLowerCase().includes(kw) ||
                String(rule.description || '').toLowerCase().includes(kw) ||
                String(rule.group || '').toLowerCase().includes(kw)
            );
        });

    if (!visible.length) {
        container.innerHTML = `<div style="padding:16px;text-align:center;font-size:13px;color:var(--text-muted);">${kw || rf !== 'all' ? '沒有符合篩選條件的規則' : '尚未新增規則'}</div>`;
        return;
    }

    container.innerHTML = visible.map(({ rule, idx }) => {
        const badgeLabel = rule.builtin ? (rule.group || '預設繁體符號') : '自訂規則';
        const metaLine = (rule.builtin || rule.description)
            ? `<div class="br-rule-meta"><span class="br-rule-badge ${rule.builtin ? 'builtin' : ''}">${escapeHtml(badgeLabel)}</span>${rule.description ? `<span>${escapeHtml(rule.description)}</span>` : ''}</div>`
            : '';
        return `
        <div class="br-rule-row">
            <input type="checkbox" ${rule.enabled ? 'checked' : ''} onchange="updateBatchReplaceRule(${idx}, 'enabled', this.checked)">
            <input type="text" class="form-input br-rule-input" data-field="src" value="${escapeHtml(rule.src)}" placeholder="尋找原文 / 正則" oninput="updateBatchReplaceRule(${idx}, 'src', this.value)">
            <span class="br-rule-arrow">→</span>
            <input type="text" class="form-input br-rule-input" data-field="dst" value="${escapeHtml(rule.dst)}" placeholder="替換為（可留空刪除）" oninput="updateBatchReplaceRule(${idx}, 'dst', this.value)">
            <label class="br-rule-flag"><input type="checkbox" ${rule.regex ? 'checked' : ''} onchange="updateBatchReplaceRule(${idx}, 'regex', this.checked)"> 正則</label>
            <label class="br-rule-flag"><input type="checkbox" ${rule.case_sensitive ? 'checked' : ''} onchange="updateBatchReplaceRule(${idx}, 'case_sensitive', this.checked)"> 大小寫</label>
            <button type="button" class="btn btn-secondary btn-sm" onclick="deleteBatchReplaceRule(${idx})">刪</button>
            ${metaLine}
        </div>`;
    }).join('');
}

function toggleBatchReplacePaste(forceState) {
    const box = document.getElementById('batchReplacePasteBox');
    if (!box) return;
    const show = typeof forceState === 'boolean' ? forceState : box.classList.contains('hidden');
    box.classList.toggle('hidden', !show);
}

function _mergeStageBatchReplaceRules(imported) {
    if (!Array.isArray(imported) || !imported.length) return 0;
    if (_batchReplaceState.rules.length === 1 && !_batchReplaceState.rules[0].src && !_batchReplaceState.rules[0].dst) {
        _batchReplaceState.rules = [];
    }
    for (const r of imported) {
        if (!r || !r.src) continue;
        _batchReplaceState.rules.push({
            src: String(r.src),
            dst: String(r.dst || ''),
            regex: Boolean(r.regex),
            case_sensitive: r.case_sensitive !== false,
            enabled: r.enabled !== false,
        });
    }
    if (!_batchReplaceState.rules.length) {
        _batchReplaceState.rules.push({ src: '', dst: '', regex: false, case_sensitive: true, enabled: true });
    }
    _renderBatchReplaceRules();
    return imported.length;
}

async function importBatchReplacePastedRules() {
    const input = document.getElementById('batchReplacePasteInput');
    const text = (input?.value || '').trim();
    if (!text) {
        showToast('請先貼上規則內容');
        return;
    }
    try {
        const resp = await apiFetch('/api/replacement/parse-rules', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ rules_text: text }),
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '規則解析失敗');
        }
        const added = _mergeStageBatchReplaceRules(data.rules || []);
        toggleBatchReplacePaste(false);
        if (input) input.value = '';
        showToast(`已匯入 ${added} 條規則`);
    } catch (err) {
        showToast(err.message || '規則解析失敗');
    }
}

async function handleBatchReplaceRuleFileImport(event) {
    const file = event.target?.files?.[0];
    if (event.target) event.target.value = '';
    if (!file) return;
    try {
        const fd = new FormData();
        fd.append('file', file);
        const resp = await apiFetch('/api/replacement/parse-rules', { method: 'POST', body: fd });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '規則檔匯入失敗');
        }
        const added = _mergeStageBatchReplaceRules(data.rules || []);
        showToast(`已從 ${file.name} 匯入 ${added} 條規則`);
    } catch (err) {
        showToast(err.message || '規則檔匯入失敗');
    }
}

function exportBatchReplaceRulesTxt() {
    const valid = _batchReplaceState.rules.filter(r => r && r.src);
    if (!valid.length) {
        showToast('沒有可匯出的規則');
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

function _setBatchReplaceStatus(msg, variant = '') {
    const el = document.getElementById('batchReplaceStatus');
    if (!el) return;
    if (!msg) {
        el.className = 'alert hidden';
        el.textContent = '';
        return;
    }
    const cls = variant === 'error'
        ? 'alert alert-error'
        : variant === 'success'
            ? 'alert alert-success'
            : 'alert alert-info';
    el.className = cls;
    el.textContent = msg;
}

function _renderBatchReplaceReport(data, boxId = 'batchReplaceReportBox') {
    const box = document.getElementById(boxId);
    if (!box) return;
    const ruleSums = Array.isArray(data.rule_summaries) ? data.rule_summaries : [];
    const errs = Array.isArray(data.errors) ? data.errors : [];

    const errHtml = errs.length
        ? `<div class="alert alert-error" style="margin:0;">${errs.map(escapeHtml).join('；')}</div>`
        : '';

    const rulesHtml = ruleSums.length
        ? ruleSums.map(rs => {
            const occs = Array.isArray(rs.occurrences) ? rs.occurrences : [];
            const occItems = occs.map(o => `
                <div class="br-occ-item">
                    <div class="br-occ-meta">${escapeHtml(o.file_name)} · ${escapeHtml(o.location || '')}</div>
                    <div>${escapeHtml(o.before_context)}<span class="br-match-del">${escapeHtml(o.match_text)}</span> → <span class="br-match-ins">${escapeHtml(o.replacement_text)}</span>${escapeHtml(o.after_context)}</div>
                </div>
            `).join('');
            return `
                <details class="br-rule-detail" open>
                    <summary>
                        <span><code>${escapeHtml(rs.src)}</code> → <code>${escapeHtml(rs.dst || '（刪除）')}</code></span>
                        <span style="font-family:var(--font-mono);color:var(--accent-primary);font-weight:600;">${rs.match_count} 處</span>
                    </summary>
                    <div class="br-occ-list">${occItems}</div>
                </details>
            `;
        }).join('')
        : '<div style="font-size:13px;color:var(--text-muted);text-align:center;padding:8px;">未命中任何符合條件的內容</div>';

    box.innerHTML = `
        <div class="br-report-stats">
            <div class="br-report-stat"><div class="br-report-stat-label">掃描檔案</div><div class="br-report-stat-val">${data.total_files || 0}</div></div>
            <div class="br-report-stat"><div class="br-report-stat-label">命中檔案</div><div class="br-report-stat-val">${data.changed_files || 0}</div></div>
            <div class="br-report-stat"><div class="br-report-stat-label">總替換次數</div><div class="br-report-stat-val">${data.total_replacements || 0}</div></div>
        </div>
        ${errHtml}
        ${rulesHtml}
    `;
    box.classList.remove('hidden');
}

// ==================== 韓中對比補回對話標點符號 ====================

function _getLoadedPostReplaceCandidateKey() {
    const sel = document.getElementById('quoteRestoreProjectSelect');
    const activeKey = state.currentSeriesId
        ? `series:${state.currentSeriesId}`
        : (state.currentProjectId ? `project:${state.currentProjectId}` : '');
    if (activeKey && sel && sel.querySelector(`option[value="${CSS.escape(activeKey)}"]`)) {
        const opt = sel.querySelector(`option[value="${CSS.escape(activeKey)}"]`);
        return { key: activeKey, label: opt ? opt.textContent : activeKey };
    }
    return null;
}

function _onQuoteRestoreProjectChanged() {
    document.getElementById('btnDownloadQuoteRestoredProject')?.classList.add('hidden');
    _syncQuoteRestoreLoadedProjectUI();
}

function _syncQuoteRestoreLoadedProjectUI() {
    const hintBox = document.getElementById('quoteLoadedProjectHint');
    const hintText = document.getElementById('quoteLoadedProjectHintText');
    const candidate = _getLoadedPostReplaceCandidateKey();
    if (hintBox && hintText) {
        if (candidate && _quoteRestoreState.mode === 'files') {
            hintText.textContent = `目前已載入「${candidate.label}」，可直接改用伺服器內原韓文檔與已譯中文檔配對。`;
            hintBox.classList.remove('hidden');
        } else {
            hintBox.classList.add('hidden');
        }
    }

    const sel = document.getElementById('quoteRestoreProjectSelect');
    const infoEl = document.getElementById('quoteRestoreProjectPairInfo');
    if (infoEl && sel) {
        const val = sel.value || '';
        if (!val) {
            infoEl.textContent = '自動對比專案內原韓文檔與已翻譯中文檔，補回後將寫回並重掃質量報告。';
        } else if (val.startsWith('series:')) {
            const entry = _getSeriesEntry(val.slice('series:'.length));
            const doneVols = entry ? entry.volumes.filter(v => v.status === 'completed' || (v.meta && v.meta.result_file)) : [];
            infoEl.textContent = `✓ 已載入合集「${_cleanDisplayProjectTitle(entry?.title || '')}」（共 ${doneVols.length} 卷）：將逐卷自動對比原韓文檔 ↔ 已翻譯中文檔並寫回專案。`;
        } else if (val.startsWith('project:')) {
            const pid = val.slice('project:'.length);
            const p = (state.projects || []).find(item => item.id === pid);
            const name = _cleanDisplayProjectTitle(p?.original_filename || p?.filename || pid);
            infoEl.textContent = `✓ 已載入專案「${name}」：將直接對比伺服器端已存的原韓文檔 ↔ 已翻譯中文檔並寫回專案。`;
        }
    }
}

function _autoSelectLoadedPostReplaceMode() {
    const candidate = _getLoadedPostReplaceCandidateKey();
    if (!candidate) return;
    if (_quoteRestoreState.koFiles.length === 0 && _quoteRestoreState.zhFiles.length === 0) {
        const qSel = document.getElementById('quoteRestoreProjectSelect');
        if (qSel) qSel.value = candidate.key;
        switchQuoteRestoreMode('projects');
    }
    if (_batchReplaceState.files.length === 0) {
        const bSel = document.getElementById('batchReplaceProjectSelect');
        if (bSel && bSel.querySelector(`option[value="${CSS.escape(candidate.key)}"]`)) {
            bSel.value = candidate.key;
        }
    }
}

function useLoadedProjectInQuoteRestore() {
    _refreshQuoteRestoreProjectSelect();
    const candidate = _getLoadedPostReplaceCandidateKey();
    const sel = document.getElementById('quoteRestoreProjectSelect');
    if (candidate && sel) {
        sel.value = candidate.key;
        switchQuoteRestoreMode('projects');
        _syncQuoteRestoreLoadedProjectUI();
        showToast(`已載入「${candidate.label}」，可直接點擊預覽或補回對話符號`);
        return;
    }
    if (sel && sel.options.length > 1) {
        switchQuoteRestoreMode('projects');
        showToast('請從下拉選單選擇已完成翻譯的專案或合集');
        sel.focus();
    } else {
        showToast('目前尚無已載入或已完成的專案，請先在「1. 上傳與專案」載入或上傳韓中配對檔案');
    }
}

function _quoteRestoreSeriesCanMerge(seriesId) {
    const entry = _getSeriesEntry(seriesId);
    return Boolean(entry && entry.volumes.filter(_isCompletedMergeableProject).length >= 2);
}

async function downloadQuoteRestoreTarget() {
    const val = _quoteRestoreState.lastTargetVal || document.getElementById('quoteRestoreProjectSelect')?.value || '';
    if (!val) {
        showToast('請先選擇專案或合集');
        return;
    }
    const isSeries = val.startsWith('series:');
    const sid = isSeries ? val.slice('series:'.length) : '';
    const useMergeEpub = isSeries && _quoteRestoreSeriesCanMerge(sid);
    const defaultLabel = isSeries ? (useMergeEpub ? '下載補回後合併 EPUB' : '下載補回後全部 ZIP') : '下載補回後檔案';
    const btn = document.getElementById('btnDownloadQuoteRestoredProject');
    const origText = btn ? btn.textContent : '';
    if (btn) {
        btn.disabled = true;
        btn.textContent = useMergeEpub ? '正在合併並下載 EPUB...' : '正在打包下載...';
    }
    _setQuoteRestoreStatus(useMergeEpub ? '正在無損合併補回後的各卷並下載 EPUB，請稍候...' : '正在準備下載補回後的檔案，請稍候...', 'info');
    try {
        if (useMergeEpub) {
            await loadSeriesIntoEpubMerger(sid, true);
        } else if (isSeries) {
            await downloadSeriesZip(sid);
        } else if (val.startsWith('project:')) {
            await downloadProjectResult(val.slice('project:'.length));
        }
        _setQuoteRestoreStatus('已開始下載補回對話引號後的檔案', 'success');
    } catch (e) {
        _setQuoteRestoreStatus('下載失敗：' + (e.message || e), 'error');
        showToast('下載失敗：' + (e.message || e));
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = origText || defaultLabel;
        }
    }
}

function openProjectInPostReplace(projectId, subTab = 'quotes') {
    const p = (state.projects || []).find(item => item.id === projectId);
    if (p) {
        state.currentProjectId = p.id;
        state.currentSeriesId = null;
    }
    navigateTo('post-replace');
    switchPostReplaceSubTab(subTab);
    _refreshBatchReplaceProjectSelect();
    _refreshQuoteRestoreProjectSelect();
    const bSel = document.getElementById('batchReplaceProjectSelect');
    if (bSel) bSel.value = `project:${projectId}`;
    const qSel = document.getElementById('quoteRestoreProjectSelect');
    if (qSel) qSel.value = `project:${projectId}`;
    switchBatchReplaceMode('projects');
    switchQuoteRestoreMode('projects');
    _syncQuoteRestoreLoadedProjectUI();
    closeSidebar();
}

function openSeriesInPostReplace(seriesId, subTab = 'quotes') {
    state.currentSeriesId = seriesId;
    navigateTo('post-replace');
    switchPostReplaceSubTab(subTab);
    _refreshBatchReplaceProjectSelect();
    _refreshQuoteRestoreProjectSelect();
    const bSel = document.getElementById('batchReplaceProjectSelect');
    if (bSel) bSel.value = `series:${seriesId}`;
    const qSel = document.getElementById('quoteRestoreProjectSelect');
    if (qSel) qSel.value = `series:${seriesId}`;
    switchBatchReplaceMode('projects');
    switchQuoteRestoreMode('projects');
    _syncQuoteRestoreLoadedProjectUI();
    closeSidebar();
}

function switchQuoteRestoreMode(mode) {
    _quoteRestoreState.mode = mode === 'projects' ? 'projects' : 'files';
    const filesPane = document.getElementById('quoteFilesPane');
    const projPane = document.getElementById('quoteProjectsPane');
    const btnFiles = document.getElementById('btnQuoteModeFiles');
    const btnProj = document.getElementById('btnQuoteModeProjects');
    const isProj = _quoteRestoreState.mode === 'projects';
    if (filesPane) filesPane.classList.toggle('hidden', isProj);
    if (projPane) projPane.classList.toggle('hidden', !isProj);
    if (btnFiles) {
        btnFiles.classList.toggle('btn-primary', !isProj);
        btnFiles.classList.toggle('btn-secondary', isProj);
    }
    if (btnProj) {
        btnProj.classList.toggle('btn-primary', isProj);
        btnProj.classList.toggle('btn-secondary', !isProj);
    }
    _syncQuoteRestoreLoadedProjectUI();
}

function handleQuoteRestoreFileSelect(side, event) {
    const picked = Array.from(event.target?.files || []);
    if (event.target) event.target.value = '';
    const arr = side === 'ko' ? _quoteRestoreState.koFiles : _quoteRestoreState.zhFiles;
    for (const f of picked) {
        if (!/\.(epub|txt)$/i.test(f.name)) {
            showToast(`僅支援 EPUB 與 TXT 檔案：${f.name}`);
            continue;
        }
        arr.push(f);
    }
    _renderQuoteRestoreFiles(side);
}

function removeQuoteRestoreFile(side, idx) {
    const arr = side === 'ko' ? _quoteRestoreState.koFiles : _quoteRestoreState.zhFiles;
    arr.splice(idx, 1);
    _renderQuoteRestoreFiles(side);
}

function clearQuoteRestoreFiles(side) {
    if (side === 'ko') _quoteRestoreState.koFiles = [];
    else _quoteRestoreState.zhFiles = [];
    _renderQuoteRestoreFiles(side);
}

function _renderQuoteRestoreFiles(side) {
    const elId = side === 'ko' ? 'quoteRestoreKoFilesList' : 'quoteRestoreZhFilesList';
    const arr = side === 'ko' ? _quoteRestoreState.koFiles : _quoteRestoreState.zhFiles;
    const el = document.getElementById(elId);
    if (!el) return;
    if (!arr.length) {
        el.innerHTML = `<span style="font-size:12.5px;color:var(--text-muted);">${side === 'ko' ? '尚未選擇韓文原檔' : '尚未選擇中文譯檔'}</span>`;
        return;
    }
    el.innerHTML = arr.map((f, idx) => `
        <span class="br-file-chip">
            <span>${idx + 1}. ${escapeHtml(f.name)}</span>
            <button type="button" class="btn btn-secondary btn-sm" style="padding:1px 6px;font-size:11px;" onclick="removeQuoteRestoreFile('${side}', ${idx})">✕</button>
        </span>
    `).join('');
}

function _setQuoteRestoreStatus(msg, variant = '') {
    const el = document.getElementById('quoteRestoreStatus');
    if (!el) return;
    if (!msg) {
        el.className = 'alert hidden';
        el.textContent = '';
        return;
    }
    el.className = variant === 'error'
        ? 'alert alert-error'
        : variant === 'success'
            ? 'alert alert-success'
            : 'alert alert-info';
    el.textContent = msg;
}

async function runQuoteRestorerTool(dryRun) {
    if (_quoteRestoreState.busy) return;
    const previewBtn = document.getElementById('btnPreviewQuoteRestore');
    const applyBtn = document.getElementById('btnApplyQuoteRestore');
    const quoteStyle = document.getElementById('quoteRestoreStyleSelect')?.value || 'traditional';
    _quoteRestoreState.busy = true;
    if (previewBtn) previewBtn.disabled = true;
    if (applyBtn) applyBtn.disabled = true;
    _setQuoteRestoreStatus(dryRun ? '正在對比韓文原檔與中文譯本（預覽補回對話引號）...' : '正在對比並補回遺失的對話標點符號...', 'info');

    try {
        let data;
        if (_quoteRestoreState.mode === 'projects') {
            const val = document.getElementById('quoteRestoreProjectSelect')?.value || '';
            if (!val) throw new Error('請先選擇已保存的專案或合集');
            let targetIds = [];
            if (val.startsWith('series:')) {
                const entry = _getSeriesEntry(val.slice('series:'.length));
                targetIds = entry
                    ? entry.volumes.filter(v => v.status === 'completed' || (v.meta && v.meta.result_file)).map(v => v.id)
                    : [];
            } else if (val.startsWith('project:')) {
                targetIds = [val.slice('project:'.length)];
            }
            if (!targetIds.length) throw new Error('所選專案沒有已完成的翻譯檔案');

            const resp = await apiFetch('/api/post-replace/restore-quotes', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ task_ids: targetIds, dry_run: Boolean(dryRun), quote_style: quoteStyle }),
            });
            data = await resp.json();
            if (!resp.ok || data.status !== 'success') throw new Error(data.error || '對比補回對話引號失敗');
            _renderBatchReplaceReport(data, 'quoteRestoreReportBox');
            _quoteRestoreState.lastTargetVal = val;
            const dlBtn = document.getElementById('btnDownloadQuoteRestoredProject');
            if (dlBtn) {
                dlBtn.classList.toggle('hidden', Boolean(dryRun));
                if (val.startsWith('series:')) {
                    const useMerge = _quoteRestoreSeriesCanMerge(val.slice('series:'.length));
                    dlBtn.textContent = useMerge ? '下載補回後合併 EPUB' : '下載補回後全部 ZIP';
                } else {
                    dlBtn.textContent = '下載補回後檔案';
                }
            }
            _setQuoteRestoreStatus(
                dryRun
                    ? `預覽完成：共偵測 ${data.total_replacements || 0} 處遺失對話引號（尚未修改專案）`
                    : `已完成補回並寫回專案共 ${data.total_replacements || 0} 處對話引號，已更新質量報告`,
                'success'
            );
        } else {
            const koFiles = _quoteRestoreState.koFiles;
            const zhFiles = _quoteRestoreState.zhFiles;
            if (!koFiles.length || !zhFiles.length) {
                throw new Error('請同時選擇韓文原檔與對應的中文譯檔');
            }
            if (koFiles.length !== zhFiles.length) {
                throw new Error(`韓文原檔（${koFiles.length} 個）與中文譯檔（${zhFiles.length} 個）數量不一致，請按相同卷數順序選取`);
            }
            const fd = new FormData();
            koFiles.forEach(f => fd.append('ko_files', f));
            zhFiles.forEach(f => fd.append('zh_files', f));
            fd.append('quote_style', quoteStyle);
            fd.append('dry_run', dryRun ? 'true' : 'false');

            const resp = await apiFetch('/api/post-replace/restore-quotes', { method: 'POST', body: fd });
            data = await resp.json();
            if (!resp.ok || data.status !== 'success') throw new Error(data.error || '對比補回對話引號失敗');
            _renderBatchReplaceReport(data, 'quoteRestoreReportBox');
            if (dryRun) {
                _setQuoteRestoreStatus(`預覽完成：共偵測 ${data.total_replacements || 0} 處遺失對話引號（未修改檔案）`, 'success');
            } else if (data.download_url) {
                const dlName = await _downloadReplacementJob(data.download_url, data.download_name);
                _setQuoteRestoreStatus(`補回完成（共 ${data.total_replacements || 0} 處），已開始下載：${dlName}`, 'success');
                showToast(`已補回 ${data.total_replacements || 0} 處對話引號並下載：${dlName}`);
            } else {
                _setQuoteRestoreStatus(`補回完成：共處理 ${data.total_replacements || 0} 處（無需修改）`, 'success');
            }
        }
    } catch (err) {
        const msg = err.message || '補回對話引號失敗';
        _setQuoteRestoreStatus(msg, 'error');
        showToast(msg);
    } finally {
        _quoteRestoreState.busy = false;
        if (previewBtn) previewBtn.disabled = false;
        if (applyBtn) applyBtn.disabled = false;
    }
}

