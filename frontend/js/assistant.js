// ==================== AI 閱讀・角色關係與改名討論助手 ====================

const ASSISTANT_GUEST_STORAGE_KEY = 'ktale_assistant_sessions_v1';
const ASSISTANT_LLM_PREFS_KEY = 'ktale_assistant_llm_prefs';

const _assistantState = {
    selectedProjectIds: [],
    activeBookKey: '',
    hasInitializedSelection: false,
    currentSessionId: null,
    savedSessions: [],
    historyLoadedForUid: null,
    manualNewSession: false,
    history: [],
    lastRelations: [],
    lastEvolution: [],
    lastProposals: [],
    lastHints: [],
    busy: false,
};

function _assistantIsAuthenticated() {
    return Boolean(typeof state !== 'undefined' && state.authStatus && state.authStatus.authenticated);
}

function _assistantScopeKey(projectIds) {
    return (Array.isArray(projectIds) ? projectIds : [])
        .map(id => String(id || '').trim())
        .filter(Boolean)
        .sort()
        .join(',');
}

function _assistantFormatTime(isoStr) {
    if (!isoStr) return '';
    try {
        const d = new Date(isoStr);
        if (Number.isNaN(d.getTime())) return String(isoStr).slice(0, 16);
        const mm = String(d.getMonth() + 1).padStart(2, '0');
        const dd = String(d.getDate()).padStart(2, '0');
        const hh = String(d.getHours()).padStart(2, '0');
        const mi = String(d.getMinutes()).padStart(2, '0');
        return `${mm}/${dd} ${hh}:${mi}`;
    } catch (_) {
        return '';
    }
}

function _assistantGuestLoadAll() {
    try {
        const raw = localStorage.getItem(ASSISTANT_GUEST_STORAGE_KEY);
        const parsed = raw ? JSON.parse(raw) : [];
        return Array.isArray(parsed) ? parsed : [];
    } catch (_) {
        return [];
    }
}

function _assistantGuestSaveAll(list) {
    try {
        localStorage.setItem(ASSISTANT_GUEST_STORAGE_KEY, JSON.stringify((list || []).slice(0, 40)));
    } catch (_) { /* ignore quota errors */ }
}

function _assistantGetMatchingSessions() {
    const curScope = _assistantScopeKey(_assistantState.selectedProjectIds);
    if (!curScope) return [];
    const sessions = Array.isArray(_assistantState.savedSessions) ? _assistantState.savedSessions : [];
    return sessions.filter(s => (s.scope_key || _assistantScopeKey(s.project_ids)) === curScope);
}

function _renderAssistantHistoryBar() {
    const bar = document.getElementById('assistantHistoryBar');
    const pillsEl = document.getElementById('assistantHistoryPills');
    const delBtn = document.getElementById('assistantDeleteHistoryBtn');
    if (!bar || !pillsEl) return;

    const matching = _assistantGetMatchingSessions();
    if (matching.length === 0) {
        bar.style.display = 'none';
        pillsEl.innerHTML = '';
        if (delBtn) delBtn.disabled = true;
        return;
    }

    bar.style.display = 'flex';
    pillsEl.innerHTML = matching.map(s => {
        const count = s.message_count != null ? s.message_count : (Array.isArray(s.history) ? s.history.length : 0);
        const when = _assistantFormatTime(s.updated_at || s.created_at);
        const title = s.title || 'AI 閱讀討論';
        const isActive = _assistantState.currentSessionId === s.id;
        return `<button type="button" class="assistant-history-pill ${isActive ? 'active' : ''}" onclick="onSelectAssistantHistory('${escapeHtml(s.id)}', false)">${escapeHtml(when ? `${when} · ${title}` : title)}（${count} 則）</button>`;
    }).join('');
    if (delBtn) {
        delBtn.disabled = !_assistantState.currentSessionId;
    }
}

function _applyAssistantSessionObject(sess, syncScope = true) {
    if (!sess) return;
    _assistantState.currentSessionId = sess.id || null;
    _assistantState.manualNewSession = false;
    _assistantState.history = Array.isArray(sess.history) ? sess.history.slice() : [];
    _assistantState.lastRelations = Array.isArray(sess.relations) ? sess.relations.slice() : [];
    _assistantState.lastEvolution = Array.isArray(sess.title_evolution) ? sess.title_evolution.slice() : [];
    _assistantState.lastProposals = Array.isArray(sess.proposals) ? sess.proposals.slice() : [];
    _assistantState.lastHints = Array.isArray(sess.consistency_hints) ? sess.consistency_hints.slice() : [];

    if (syncScope && Array.isArray(sess.project_ids) && sess.project_ids.length > 0) {
        const validIds = new Set(_assistantGetVolumeList().map(p => p.id));
        const validSelected = sess.project_ids.filter(id => validIds.has(id));
        if (validSelected.length > 0) {
            _assistantState.selectedProjectIds = validSelected;
        }
    }

    _renderAssistantMessages();
    _renderRelationsGraph(_assistantState.lastRelations);
    _renderTitleEvolution(_assistantState.lastEvolution);
    _renderRenameProposals(_assistantState.lastProposals, _assistantState.lastHints);
    _renderAssistantHistoryBar();
}

async function refreshAssistantHistory(autoRestoreMatching = false) {
    if (_assistantIsAuthenticated()) {
        try {
            const resp = await apiFetch('/api/assistant/history?limit=50', { method: 'GET' });
            const data = await resp.json();
            if (resp.ok && data.status === 'success') {
                _assistantState.savedSessions = Array.isArray(data.sessions) ? data.sessions : [];
            }
        } catch (err) {
            console.warn('Failed to load assistant history:', err);
        }
    } else {
        _assistantState.savedSessions = _assistantGuestLoadAll();
    }

    _renderAssistantHistoryBar();

    if (
        autoRestoreMatching
        && !_assistantState.currentSessionId
        && !_assistantState.manualNewSession
        && _assistantState.history.length === 0
        && _assistantState.selectedProjectIds.length > 0
    ) {
        const curScope = _assistantScopeKey(_assistantState.selectedProjectIds);
        const match = (_assistantState.savedSessions || []).find(
            s => (s.scope_key || _assistantScopeKey(s.project_ids)) === curScope
        );
        if (match) {
            await onSelectAssistantHistory(match.id, false);
        }
    }
}

async function onSelectAssistantHistory(sessionId, syncScope = true) {
    const sid = String(sessionId || '').trim();
    if (!sid) {
        startNewAssistantSession();
        return;
    }
    if (_assistantIsAuthenticated()) {
        try {
            const resp = await apiFetch(`/api/assistant/history/${encodeURIComponent(sid)}`, { method: 'GET' });
            const data = await resp.json();
            if (!resp.ok || data.status !== 'success' || !data.session) {
                throw new Error(data.error || `HTTP ${resp.status}`);
            }
            _applyAssistantSessionObject(data.session, syncScope);
            if (syncScope) renderAssistantWorkspace(true);
        } catch (err) {
            showToast('載入歷史紀錄失敗: ' + err.message);
        }
        return;
    }
    const localList = _assistantGuestLoadAll();
    const found = localList.find(s => s.id === sid);
    if (found) {
        _applyAssistantSessionObject(found, syncScope);
        if (syncScope) renderAssistantWorkspace(true);
    }
}

function startNewAssistantSession() {
    _assistantState.currentSessionId = null;
    _assistantState.manualNewSession = true;
    _assistantState.history = [];
    _assistantState.lastRelations = [];
    _assistantState.lastEvolution = [];
    _assistantState.lastProposals = [];
    _assistantState.lastHints = [];
    _renderAssistantMessages();
    _renderRelationsGraph([]);
    _renderTitleEvolution([]);
    _renderRenameProposals([], []);
    _renderAssistantHistoryBar();
}

async function deleteCurrentAssistantSession() {
    const sid = _assistantState.currentSessionId;
    if (!sid) return;
    if (_assistantIsAuthenticated()) {
        try {
            const resp = await apiFetch(`/api/assistant/history/${encodeURIComponent(sid)}`, { method: 'DELETE' });
            const data = await resp.json();
            if (!resp.ok || data.status !== 'success') {
                throw new Error(data.error || `HTTP ${resp.status}`);
            }
        } catch (err) {
            showToast('刪除紀錄失敗: ' + err.message);
            return;
        }
    } else {
        const remaining = _assistantGuestLoadAll().filter(s => s.id !== sid);
        _assistantGuestSaveAll(remaining);
    }
    _assistantState.savedSessions = (_assistantState.savedSessions || []).filter(s => s.id !== sid);
    startNewAssistantSession();
    showToast('已刪除該筆歷史紀錄');
}

function _saveGuestAssistantSession(titleFallback) {
    const nowIso = new Date().toISOString();
    const list = _assistantGuestLoadAll();
    let sid = _assistantState.currentSessionId;
    let existing = sid ? list.find(s => s.id === sid) : null;
    if (!existing) {
        sid = `guest-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
        _assistantState.currentSessionId = sid;
        existing = {
            id: sid,
            created_at: nowIso,
            title: titleFallback || 'AI 閱讀討論',
        };
        list.unshift(existing);
    }
    existing.scope_key = _assistantScopeKey(_assistantState.selectedProjectIds);
    existing.project_ids = _assistantState.selectedProjectIds.slice();
    existing.history = _assistantState.history.slice();
    existing.relations = _assistantState.lastRelations.slice();
    existing.title_evolution = _assistantState.lastEvolution.slice();
    existing.proposals = _assistantState.lastProposals.slice();
    existing.hints = undefined;
    existing.consistency_hints = _assistantState.lastHints.slice();
    existing.message_count = existing.history.length;
    existing.updated_at = nowIso;
    const sorted = [existing, ...list.filter(s => s.id !== sid)];
    _assistantGuestSaveAll(sorted);
    _assistantState.savedSessions = sorted;
    _renderAssistantHistoryBar();
}

function _assistantProjectSeriesId(p) {
    return String((p && p.meta && p.meta.series_id) || (p && p.series_id) || '').trim();
}

function _assistantProjectSeriesTitle(p) {
    return String((p && p.meta && p.meta.series_title) || (p && (p.series_name || p.series_title || p.title)) || '').trim();
}

function _assistantProjectVolNum(p) {
    return Number((p && p.meta && p.meta.volume_index) || (p && p.volume_number) || 0);
}

function _assistantGetVolumeList() {
    const projects = Array.isArray(state.projects) ? state.projects : [];
    return projects.slice().sort((a, b) => {
        const sa = _assistantProjectSeriesId(a);
        const sb = _assistantProjectSeriesId(b);
        if (sa !== sb) return sa.localeCompare(sb);
        const va = _assistantProjectVolNum(a);
        const vb = _assistantProjectVolNum(b);
        if (va !== vb) return va - vb;
        if (typeof _naturalCompare === 'function') {
            return _naturalCompare(a.original_filename || a.filename || '', b.original_filename || b.filename || '');
        }
        return String(b.updated_at || '').localeCompare(String(a.updated_at || ''));
    });
}

function _assistantResolveDefaultTarget(projects, seriesGroups, standalone) {
    const curId = state.currentProjectId;
    const curSid = state.currentSeriesId;
    if (curSid && seriesGroups.has(curSid)) {
        const grp = seriesGroups.get(curSid);
        return { key: `series:${curSid}`, ids: grp.vols.map(v => v.id) };
    }
    const curProj = curId ? projects.find(p => p.id === curId) : null;
    if (curProj) {
        const sid = _assistantProjectSeriesId(curProj);
        if (sid && seriesGroups.has(sid)) {
            const grp = seriesGroups.get(sid);
            return { key: `series:${sid}`, ids: grp.vols.map(v => v.id) };
        }
        return { key: `project:${curProj.id}`, ids: [curProj.id] };
    }
    if (seriesGroups.size > 0) {
        const firstGrp = seriesGroups.values().next().value;
        return { key: `series:${firstGrp.series_id}`, ids: firstGrp.vols.map(v => v.id) };
    }
    if (standalone.length > 0) {
        return { key: `project:${standalone[0].id}`, ids: [standalone[0].id] };
    }
    return { key: '', ids: [] };
}

function renderAssistantScopePicker(skipHistoryFetch = false) {
    return renderAssistantWorkspace(skipHistoryFetch);
}

function renderAssistantWorkspace(skipHistoryFetch = false) {
    const pickerEl = document.getElementById('assistantScopePicker');
    if (!pickerEl) return;

    const projects = _assistantGetVolumeList();
    if (projects.length === 0) {
        _assistantState.selectedProjectIds = [];
        _assistantState.activeBookKey = '';
        _assistantState.hasInitializedSelection = false;
        const countBadge = document.getElementById('assistantSelectedVolBadge');
        if (countBadge) countBadge.textContent = '已選 0 卷';
        _renderAssistantHistoryBar();
        pickerEl.innerHTML = '<div style="font-size:13px;color:var(--text-muted);padding:8px 0;">目前尚無已保存專案。請先上傳或登入以載入您的書籍與合集。</div>';
        return;
    }

    // Group by series + standalone (reading meta.series_id & flattening 1-vol series cleanly)
    const rawSeriesMap = new Map();
    const standalone = [];
    projects.forEach(p => {
        const sid = _assistantProjectSeriesId(p);
        if (sid) {
            if (!rawSeriesMap.has(sid)) {
                rawSeriesMap.set(sid, {
                    series_id: sid,
                    title: _assistantProjectSeriesTitle(p) || '未命名合集',
                    vols: [],
                });
            }
            const grp = rawSeriesMap.get(sid);
            if ((!grp.title || grp.title === '未命名合集') && p.meta && p.meta.series_title) {
                grp.title = String(p.meta.series_title).trim();
            }
            grp.vols.push(p);
        } else {
            standalone.push(p);
        }
    });

    const seriesGroups = new Map();
    rawSeriesMap.forEach((grp, sid) => {
        if (grp.vols.length === 1) {
            standalone.push(grp.vols[0]);
        } else {
            seriesGroups.set(sid, grp);
        }
    });

    const validIds = new Set(projects.map(p => p.id));
    _assistantState.selectedProjectIds = _assistantState.selectedProjectIds.filter(id => validIds.has(id));

    const isKeyValid = key => {
        if (!key) return false;
        if (key.startsWith('series:')) return seriesGroups.has(key.slice('series:'.length));
        if (key.startsWith('project:')) return standalone.some(p => p.id === key.slice('project:'.length));
        return false;
    };

    if (!_assistantState.hasInitializedSelection && _assistantState.selectedProjectIds.length === 0) {
        const def = _assistantResolveDefaultTarget(projects, seriesGroups, standalone);
        _assistantState.activeBookKey = def.key;
        _assistantState.selectedProjectIds = def.ids;
        _assistantState.hasInitializedSelection = true;
    } else if (!isKeyValid(_assistantState.activeBookKey)) {
        if (_assistantState.selectedProjectIds.length > 0) {
            const firstSel = projects.find(p => p.id === _assistantState.selectedProjectIds[0]);
            const sid = firstSel ? _assistantProjectSeriesId(firstSel) : '';
            if (sid && seriesGroups.has(sid)) {
                _assistantState.activeBookKey = `series:${sid}`;
            } else if (firstSel) {
                _assistantState.activeBookKey = `project:${firstSel.id}`;
            }
        } else {
            const def = _assistantResolveDefaultTarget(projects, seriesGroups, standalone);
            _assistantState.activeBookKey = def.key;
            _assistantState.selectedProjectIds = def.ids;
        }
    }

    const activeKey = _assistantState.activeBookKey;
    const seriesOpts = [];
    seriesGroups.forEach(grp => {
        const key = `series:${grp.series_id}`;
        const label = _cleanDisplayProjectTitle(grp.title);
        seriesOpts.push(
            `<option value="${escapeHtml(key)}"${activeKey === key ? ' selected' : ''}>【合集】${escapeHtml(label)}（共 ${grp.vols.length} 卷）</option>`
        );
    });
    const singleOpts = standalone.map(p => {
        const key = `project:${p.id}`;
        const label = _cleanDisplayProjectTitle(p.original_filename || p.title || p.filename);
        return `<option value="${escapeHtml(key)}"${activeKey === key ? ' selected' : ''}>${escapeHtml(label)}</option>`;
    });

    let selectHtml = '';
    if (seriesOpts.length) selectHtml += `<optgroup label="合集專案">${seriesOpts.join('')}</optgroup>`;
    if (singleOpts.length) selectHtml += `<optgroup label="單卷書籍">${singleOpts.join('')}</optgroup>`;

    const selectedSet = new Set(_assistantState.selectedProjectIds);
    let volumeDetailHtml = '';
    if (activeKey.startsWith('series:')) {
        const sid = activeKey.slice('series:'.length);
        const grp = seriesGroups.get(sid);
        if (grp) {
            const volIds = grp.vols.map(v => v.id);
            const selectedInGrp = volIds.filter(id => selectedSet.has(id)).length;
            const allChecked = selectedInGrp === volIds.length;
            const pills = grp.vols.map((v, idx) => {
                const checked = selectedSet.has(v.id);
                const volNum = _assistantProjectVolNum(v);
                const fileName = _cleanDisplayProjectTitle(v.original_filename || v.filename || '');
                const label = volNum ? `第${volNum}卷` : (fileName || `第${idx + 1}卷`);
                return `
                    <label class="assistant-vol-pill ${checked ? 'checked' : ''}" title="${escapeHtml(fileName)}">
                        <input type="checkbox" value="${escapeHtml(v.id)}" ${checked ? 'checked' : ''} onchange="onAssistantToggleProject('${escapeHtml(v.id)}', this.checked)">
                        <span>${escapeHtml(label)}</span>
                    </label>
                `;
            }).join('');
            volumeDetailHtml = `
                <div class="assistant-scope-group">
                    <div class="assistant-scope-group-head">
                        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                            <span class="badge badge-completed">合集專案</span>
                            <span class="assistant-scope-title">${escapeHtml(_cleanDisplayProjectTitle(grp.title))}（已選 ${selectedInGrp} / ${grp.vols.length} 卷）</span>
                        </div>
                        <button type="button" class="btn btn-secondary btn-sm" onclick="onAssistantSelectSeries('${escapeHtml(grp.series_id)}', ${!allChecked})">${allChecked ? '取消整組' : '全選整組'}</button>
                    </div>
                    <div class="assistant-vol-pills">${pills}</div>
                </div>
            `;
        }
    }

    pickerEl.innerHTML = `
        <div class="assistant-book-select-row">
            <label class="form-label" for="assistantBookSelect" style="margin:0;white-space:nowrap;">選擇討論書籍 / 合集</label>
            <select class="form-select" id="assistantBookSelect" style="flex:1;min-width:220px;" onchange="onAssistantBookSelectChange(this.value)">
                ${selectHtml}
            </select>
        </div>
        ${volumeDetailHtml}
    `;

    const countBadge = document.getElementById('assistantSelectedVolBadge');
    if (countBadge) {
        countBadge.textContent = `已選 ${_assistantState.selectedProjectIds.length} 卷`;
    }
    renderAssistantApiSelector();
    _renderAssistantHistoryBar();
    if (!skipHistoryFetch) {
        refreshAssistantHistory(true);
        refreshAssistantFullReviewForSelection();
    }
}

function onAssistantBookSelectChange(val) {
    const key = String(val || '').trim();
    if (!key) return;
    const prevScope = _assistantScopeKey(_assistantState.selectedProjectIds);
    _assistantState.activeBookKey = key;
    _assistantState.hasInitializedSelection = true;
    if (key.startsWith('series:')) {
        const sid = key.slice('series:'.length);
        _assistantState.selectedProjectIds = _assistantGetVolumeList()
            .filter(p => _assistantProjectSeriesId(p) === sid)
            .map(p => p.id);
    } else if (key.startsWith('project:')) {
        const pid = key.slice('project:'.length);
        _assistantState.selectedProjectIds = pid ? [pid] : [];
    }
    _resetAssistantConversationOnScopeChange(prevScope);
}

function _resetAssistantConversationOnScopeChange(prevScope) {
    const nextScope = _assistantScopeKey(_assistantState.selectedProjectIds);
    if (nextScope !== prevScope) {
        _assistantState.currentSessionId = null;
        _assistantState.manualNewSession = false;
        _assistantState.history = [];
        _assistantState.lastRelations = [];
        _assistantState.lastEvolution = [];
        _assistantState.lastProposals = [];
        _assistantState.lastHints = [];
        _renderAssistantMessages();
        _renderRelationsGraph([]);
        _renderTitleEvolution([]);
        _renderRenameProposals([], []);
    }
    renderAssistantWorkspace(false);
}

function onAssistantToggleProject(pid, checked) {
    const prevScope = _assistantScopeKey(_assistantState.selectedProjectIds);
    const set = new Set(_assistantState.selectedProjectIds);
    if (checked) set.add(pid);
    else set.delete(pid);
    _assistantState.selectedProjectIds = Array.from(set);
    _resetAssistantConversationOnScopeChange(prevScope);
}

function onAssistantSelectSeries(seriesId, selectAll) {
    const prevScope = _assistantScopeKey(_assistantState.selectedProjectIds);
    const vols = _assistantGetVolumeList().filter(p => _assistantProjectSeriesId(p) === seriesId);
    const set = new Set(_assistantState.selectedProjectIds);
    vols.forEach(v => {
        if (selectAll) set.add(v.id);
        else set.delete(v.id);
    });
    _assistantState.selectedProjectIds = Array.from(set);
    _resetAssistantConversationOnScopeChange(prevScope);
}

function onAssistantSelectStandalone(selectAll) {
    const prevScope = _assistantScopeKey(_assistantState.selectedProjectIds);
    const projects = _assistantGetVolumeList();
    const seriesCount = new Map();
    projects.forEach(p => {
        const sid = _assistantProjectSeriesId(p);
        if (sid) seriesCount.set(sid, (seriesCount.get(sid) || 0) + 1);
    });
    const standalone = projects.filter(p => {
        const sid = _assistantProjectSeriesId(p);
        return !sid || (seriesCount.get(sid) || 0) <= 1;
    });
    const set = new Set(_assistantState.selectedProjectIds);
    standalone.forEach(p => {
        if (selectAll) set.add(p.id);
        else set.delete(p.id);
    });
    _assistantState.selectedProjectIds = Array.from(set);
    _resetAssistantConversationOnScopeChange(prevScope);
}

function _openAssistantWithProjectIds(projectIds, bookKey = '') {
    const clean = (projectIds || []).map(x => String(x || '').trim()).filter(Boolean);
    if (clean.length > 0) {
        _assistantState.selectedProjectIds = clean;
        if (bookKey) _assistantState.activeBookKey = bookKey;
        _assistantState.hasInitializedSelection = true;
        _assistantState.currentSessionId = null;
        _assistantState.manualNewSession = false;
        _assistantState.history = [];
        _assistantState.lastRelations = [];
        _assistantState.lastEvolution = [];
        _assistantState.lastProposals = [];
        _assistantState.lastHints = [];
        _renderAssistantMessages();
        _renderRelationsGraph([]);
        _renderTitleEvolution([]);
        _renderRenameProposals([], []);
    }
    navigateTo('assistant');
}

function openSeriesInAssistant(seriesId) {
    const vols = _assistantGetVolumeList().filter(p => _assistantProjectSeriesId(p) === seriesId);
    _openAssistantWithProjectIds(vols.map(v => v.id), vols.length > 1 ? `series:${seriesId}` : (vols[0] ? `project:${vols[0].id}` : ''));
}

function openProjectInAssistant(projectId) {
    _openAssistantWithProjectIds([projectId], `project:${projectId}`);
}

function _assistantLoadLlmPrefs() {
    try {
        const raw = localStorage.getItem(ASSISTANT_LLM_PREFS_KEY);
        const parsed = raw ? JSON.parse(raw) : {};
        return (parsed && typeof parsed === 'object') ? parsed : {};
    } catch (_) {
        return {};
    }
}

function _assistantSaveLlmPrefs(prefs) {
    try {
        localStorage.setItem(ASSISTANT_LLM_PREFS_KEY, JSON.stringify(prefs || {}));
    } catch (_) { /* ignore */ }
}

function _assistantResolveInheritedSource() {
    const settings = loadSettings();
    const revKey = getStageSessionKey('review');
    const trKey = getStageSessionKey('translate');
    const revCfgId = document.getElementById('reviewApiConfigSelect')?.value || settings.review_api_config_id || '';
    const trCfgId = document.getElementById('translateApiConfigSelect')?.value || settings.translate_api_config_id || '';

    if (revKey) {
        return {
            role: 'review',
            api_config_id: undefined,
            base_url: document.getElementById('reviewApiUrl')?.value.trim() || settings.review_api_url || 'https://api.deepseek.com',
            model: document.getElementById('reviewApiModel')?.value.trim() || settings.review_api_model || 'deepseek-chat',
            label: '沿用 03 校對臨時金鑰',
        };
    }
    if (trKey) {
        return {
            role: 'translate',
            api_config_id: undefined,
            base_url: document.getElementById('translateApiUrl')?.value.trim() || settings.translate_api_url || 'https://api.deepseek.com',
            model: document.getElementById('translateApiModel')?.value.trim() || settings.translate_api_model || 'deepseek-chat',
            label: '沿用 04 翻譯臨時金鑰',
        };
    }
    if (revCfgId) {
        const cfg = Array.isArray(state.apiConfigs) ? state.apiConfigs.find(c => c.id === revCfgId) : null;
        return {
            role: 'review',
            api_config_id: revCfgId,
            base_url: document.getElementById('reviewApiUrl')?.value.trim() || (cfg && cfg.base_url) || settings.review_api_url || 'https://api.deepseek.com',
            model: document.getElementById('reviewApiModel')?.value.trim() || (cfg && cfg.model_name) || settings.review_api_model || 'deepseek-chat',
            label: cfg ? `沿用校對配置：${cfg.label} (${cfg.masked_key})` : '沿用 03 校對配置',
        };
    }
    if (trCfgId) {
        const cfg = Array.isArray(state.apiConfigs) ? state.apiConfigs.find(c => c.id === trCfgId) : null;
        return {
            role: 'translate',
            api_config_id: trCfgId,
            base_url: document.getElementById('translateApiUrl')?.value.trim() || (cfg && cfg.base_url) || settings.translate_api_url || 'https://api.deepseek.com',
            model: document.getElementById('translateApiModel')?.value.trim() || (cfg && cfg.model_name) || settings.translate_api_model || 'deepseek-chat',
            label: cfg ? `沿用翻譯配置：${cfg.label} (${cfg.masked_key})` : '沿用 04 翻譯配置',
        };
    }
    return {
        role: 'review',
        api_config_id: undefined,
        base_url: document.getElementById('reviewApiUrl')?.value.trim() || settings.review_api_url || settings.translate_api_url || 'https://api.deepseek.com',
        model: document.getElementById('reviewApiModel')?.value.trim() || settings.review_api_model || settings.translate_api_model || 'deepseek-chat',
        label: '預設配置 / 伺服器金鑰',
    };
}

function _updateAssistantApiBadge() {
    const badge = document.getElementById('assistantApiStatusLabel');
    if (!badge) return;
    const inlineKey = getStageSessionKey('assistant');
    const selEl = document.getElementById('assistantApiConfigSelect');
    const modelEl = document.getElementById('assistantApiModel');
    const cfgId = selEl?.value || '';
    const modelVal = modelEl?.value.trim() || '';
    if (inlineKey) {
        const count = _parseApiKeyList(inlineKey).length;
        const keyTxt = count > 1 ? `臨時金鑰 (${count} 組輪詢)` : '臨時金鑰';
        badge.textContent = modelVal ? `${keyTxt} · ${modelVal}` : keyTxt;
        return;
    }
    if (cfgId && Array.isArray(state.apiConfigs)) {
        const cfg = state.apiConfigs.find(c => c.id === cfgId);
        if (cfg) {
            const effModel = modelVal || cfg.model_name || '';
            badge.textContent = effModel
                ? `${cfg.label} (${cfg.masked_key}) · ${effModel}`
                : `${cfg.label} (${cfg.masked_key})`;
            return;
        }
    }
    const inherited = _assistantResolveInheritedSource();
    const effModel = modelVal || inherited.model;
    badge.textContent = effModel ? `${inherited.label} · ${effModel}` : inherited.label;
}

function _setAssistantApiSaveStatus(msg = '') {
    const el = document.getElementById('assistantApiSaveStatus');
    if (el) el.textContent = msg || '';
}

function renderAssistantApiSelector(preferSettings = false) {
    const sel = document.getElementById('assistantApiConfigSelect');
    const urlEl = document.getElementById('assistantApiUrl');
    const modelEl = document.getElementById('assistantApiModel');
    const keyEl = document.getElementById('assistantApiKey');
    if (!sel) return;

    const isAuth = Boolean(state.authStatus && state.authStatus.authenticated);
    const configs = isAuth && Array.isArray(state.apiConfigs) ? state.apiConfigs : [];
    const serverSettings = state.settings || {};
    const hasServerPrefs = isAuth && (
        Object.prototype.hasOwnProperty.call(serverSettings, 'assistant_api_config_id')
        || Object.prototype.hasOwnProperty.call(serverSettings, 'assistant_api_url')
        || Object.prototype.hasOwnProperty.call(serverSettings, 'assistant_api_model')
    );

    let prefs = _assistantLoadLlmPrefs();
    if (preferSettings && hasServerPrefs) {
        prefs = {
            api_config_id: serverSettings.assistant_api_config_id || '',
            base_url: serverSettings.assistant_api_url || '',
            model: serverSettings.assistant_api_model || '',
        };
        _assistantSaveLlmPrefs(prefs);
    }

    sel.innerHTML = '<option value="">預設（沿用校對／翻譯設定）</option>' +
        configs.map(cfg => `<option value="${escapeHtml(cfg.id)}">${escapeHtml(cfg.label)} (${escapeHtml(cfg.masked_key)})</option>`).join('');

    const targetId = (prefs.api_config_id && configs.some(c => c.id === prefs.api_config_id))
        ? prefs.api_config_id
        : '';
    sel.value = targetId;

    if (urlEl && !urlEl.matches(':focus')) {
        urlEl.value = prefs.base_url || '';
    }
    if (modelEl && !modelEl.matches(':focus')) {
        modelEl.value = prefs.model || '';
    }
    if (keyEl && !keyEl.matches(':focus')) {
        keyEl.value = getStageSessionKey('assistant') || '';
    }
    const updateBtn = document.getElementById('assistantUpdateExistingBtn');
    if (updateBtn) updateBtn.classList.toggle('hidden', !targetId);
    _updateAssistantApiBadge();
}

function onAssistantApiConfigChange(configId) {
    const urlEl = document.getElementById('assistantApiUrl');
    const modelEl = document.getElementById('assistantApiModel');
    const keyEl = document.getElementById('assistantApiKey');
    const cfg = Array.isArray(state.apiConfigs) ? state.apiConfigs.find(c => c.id === configId) : null;
    if (cfg) {
        if (urlEl) urlEl.value = cfg.base_url || '';
        if (modelEl) modelEl.value = cfg.model_name || '';
        // Selecting a saved config clears any stale temporary key so the saved config actually takes effect
        if (keyEl) keyEl.value = '';
        try { sessionStorage.removeItem(STAGE_KEY_STORAGE.assistant); } catch (_) { /* ignore */ }
    } else if (!configId) {
        if (urlEl) urlEl.value = '';
        if (modelEl) modelEl.value = '';
    }
    const updateBtn = document.getElementById('assistantUpdateExistingBtn');
    if (updateBtn) updateBtn.classList.toggle('hidden', !cfg);
    _assistantSaveLlmPrefs({
        api_config_id: configId || '',
        base_url: urlEl?.value.trim() || '',
        model: modelEl?.value.trim() || '',
    });
    _setAssistantApiSaveStatus('');
    _updateAssistantApiBadge();
    if (typeof schedulePersistStageSelections === 'function') {
        schedulePersistStageSelections();
    }
}

function onAssistantApiInputChange() {
    const selEl = document.getElementById('assistantApiConfigSelect');
    const urlEl = document.getElementById('assistantApiUrl');
    const modelEl = document.getElementById('assistantApiModel');
    _assistantSaveLlmPrefs({
        api_config_id: selEl?.value || '',
        base_url: urlEl?.value.trim() || '',
        model: modelEl?.value.trim() || '',
    });
    _setAssistantApiSaveStatus('');
    _updateAssistantApiBadge();
}

function onAssistantApiKeyInput(val) {
    try {
        const clean = String(val || '').trim();
        if (clean) sessionStorage.setItem(STAGE_KEY_STORAGE.assistant, clean);
        else sessionStorage.removeItem(STAGE_KEY_STORAGE.assistant);
    } catch (_) { /* ignore */ }
    _setAssistantApiSaveStatus('');
    _updateAssistantApiBadge();
}

async function saveAssistantApiPrefs() {
    const selEl = document.getElementById('assistantApiConfigSelect');
    const urlEl = document.getElementById('assistantApiUrl');
    const modelEl = document.getElementById('assistantApiModel');
    const keyEl = document.getElementById('assistantApiKey');
    const apiConfigId = selEl?.value || '';
    const baseUrl = typeof _normalizeUrlKey === 'function'
        ? _normalizeUrlKey(urlEl?.value || '')
        : (urlEl?.value.trim().replace(/\/+$/, '') || '');
    if (urlEl && urlEl.value.trim() !== baseUrl) {
        urlEl.value = baseUrl;
    }
    const model = modelEl?.value.trim() || '';
    const rawKey = keyEl?.value.trim() || '';
    onAssistantApiKeyInput(rawKey);

    _assistantSaveLlmPrefs({
        api_config_id: apiConfigId,
        base_url: baseUrl,
        model,
    });
    _updateAssistantApiBadge();

    if (!state.authStatus || !state.authStatus.authenticated) {
        _setAssistantApiSaveStatus('✓ 已儲存至本機瀏覽器');
        showToast(rawKey
            ? '已儲存助手端點與模型（訪客模式下 API Key 僅暫存於目前分頁）'
            : '已儲存助手 API 與模型設定至本機瀏覽器');
        return;
    }

    const patch = {
        assistant_api_config_id: apiConfigId,
        assistant_api_url: baseUrl,
        assistant_api_model: model,
    };
    state.settings = { ...(state.settings || {}), ...patch };
    try {
        const resp = await apiFetch('/api/settings', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ settings: patch }),
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '儲存失敗');
        }
        if (data.settings) {
            state.settings = { ...state.settings, ...data.settings };
        }
        if (rawKey) {
            _setAssistantApiSaveStatus('✓ 已儲存端點／模型（如需永久保存金鑰請點「儲存至加密配置」）');
            showToast('已儲存端點與模型；臨時金鑰僅保留於本分頁，可點「儲存至加密配置」永久保存');
        } else {
            _setAssistantApiSaveStatus('✓ 已儲存至帳號設定');
            showToast('已儲存 AI 閱讀助手 API 與模型設定');
        }
    } catch (e) {
        _setAssistantApiSaveStatus('');
        showToast('儲存失敗: ' + e.message);
    }
}

function toggleAssistantSaveBar(forceOpen = null) {
    if (!state.authStatus || !state.authStatus.authenticated) {
        openAuthModal('login', '請先登入以加密儲存 API 配置');
        return;
    }
    const bar = document.getElementById('assistantSaveInlineBar');
    if (!bar) return;
    const shouldOpen = forceOpen !== null ? forceOpen : bar.classList.contains('hidden');
    if (!shouldOpen) {
        bar.classList.add('hidden');
        return;
    }

    const apiKey = document.getElementById('assistantApiKey')?.value.trim() || '';
    const selectedId = document.getElementById('assistantApiConfigSelect')?.value || '';
    const selectedCfg = selectedId && Array.isArray(state.apiConfigs)
        ? state.apiConfigs.find(c => c.id === selectedId)
        : null;
    if (!apiKey && !selectedCfg) {
        showToast('請先輸入 API Key，或先選擇一個已保存加密配置');
        document.getElementById('assistantApiKey')?.focus();
        return;
    }

    const rawUrl = document.getElementById('assistantApiUrl')?.value || selectedCfg?.base_url || 'https://api.deepseek.com';
    const baseUrl = typeof _normalizeUrlKey === 'function' ? _normalizeUrlKey(rawUrl) : rawUrl.trim().replace(/\/+$/, '');
    const provider = typeof _detectProviderPreset === 'function' ? _detectProviderPreset(baseUrl) : 'custom';
    const model = document.getElementById('assistantApiModel')?.value.trim() || selectedCfg?.model_name || 'deepseek-chat';
    const labelInput = document.getElementById('assistantSaveLabel');
    const defCheckbox = document.getElementById('assistantSaveDefault');
    const updateBtn = document.getElementById('assistantUpdateExistingBtn');
    if (labelInput) {
        const sameTarget = selectedCfg
            && (selectedCfg.model_name || '') === model
            && (typeof _normalizeUrlKey === 'function' ? _normalizeUrlKey(selectedCfg.base_url) : selectedCfg.base_url) === baseUrl;
        labelInput.value = sameTarget ? selectedCfg.label : `${provider} - ${model}`;
    }
    if (defCheckbox) defCheckbox.checked = Array.isArray(state.apiConfigs) && state.apiConfigs.length === 0;
    if (updateBtn) updateBtn.classList.toggle('hidden', !selectedCfg);
    bar.classList.remove('hidden');
    labelInput?.focus();
}

async function _finalizeAssistantSavedConfig(configId, baseUrl, modelName, statusMsg, toastMsg) {
    const keyEl = document.getElementById('assistantApiKey');
    if (keyEl) keyEl.value = '';
    onAssistantApiKeyInput('');
    toggleAssistantSaveBar(false);

    const prefs = { api_config_id: configId || '', base_url: baseUrl, model: modelName };
    _assistantSaveLlmPrefs(prefs);
    state.settings = {
        ...(state.settings || {}),
        assistant_api_config_id: configId || '',
        assistant_api_url: baseUrl,
        assistant_api_model: modelName,
    };
    await loadApiConfigs();
    const selEl = document.getElementById('assistantApiConfigSelect');
    if (selEl && configId) selEl.value = configId;
    const urlEl = document.getElementById('assistantApiUrl');
    const modelEl = document.getElementById('assistantApiModel');
    if (urlEl) urlEl.value = baseUrl;
    if (modelEl) modelEl.value = modelName;
    const updateBtn = document.getElementById('assistantUpdateExistingBtn');
    if (updateBtn) updateBtn.classList.toggle('hidden', !configId);
    _updateAssistantApiBadge();
    _setAssistantApiSaveStatus(statusMsg);
    if (typeof schedulePersistStageSelections === 'function') {
        schedulePersistStageSelections(true);
    }
    showToast(toastMsg);
}

async function submitAssistantInlineConfig(updateExisting = false) {
    if (!state.authStatus || !state.authStatus.authenticated) {
        openAuthModal('login', '請先登入以加密儲存 API 配置');
        return;
    }
    const apiKey = document.getElementById('assistantApiKey')?.value.trim() || '';
    const selectedId = document.getElementById('assistantApiConfigSelect')?.value || '';
    const selectedCfg = selectedId && Array.isArray(state.apiConfigs)
        ? state.apiConfigs.find(c => c.id === selectedId)
        : null;
    const rawUrl = document.getElementById('assistantApiUrl')?.value || selectedCfg?.base_url || 'https://api.deepseek.com';
    const baseUrl = (typeof _normalizeUrlKey === 'function' ? _normalizeUrlKey(rawUrl) : rawUrl.trim().replace(/\/+$/, '')) || 'https://api.deepseek.com';
    const provider = typeof _detectProviderPreset === 'function' ? _detectProviderPreset(baseUrl) : 'custom';
    const modelName = document.getElementById('assistantApiModel')?.value.trim() || selectedCfg?.model_name || 'deepseek-chat';
    const label = document.getElementById('assistantSaveLabel')?.value.trim() || `${provider} - ${modelName}`;
    const isDefault = Boolean(document.getElementById('assistantSaveDefault')?.checked);

    if (!updateExisting && !apiKey && !selectedCfg) {
        showToast('請先輸入 API Key，或先選擇一個已保存配置');
        return;
    }

    const payload = {
        label,
        provider,
        base_url: baseUrl,
        model_name: modelName,
        is_default: isDefault,
    };
    if (apiKey) {
        payload.api_key = apiKey;
    } else if (!updateExisting && selectedCfg) {
        payload.source_config_id = selectedCfg.id;
    }

    const isUpdate = Boolean(updateExisting && selectedCfg);
    const endpoint = isUpdate ? `/api/api-configs/${encodeURIComponent(selectedCfg.id)}` : '/api/api-configs';
    const method = isUpdate ? 'PUT' : 'POST';

    try {
        const resp = await apiFetch(endpoint, {
            method,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || (isUpdate ? '更新失敗' : '儲存失敗'));
        }
        const savedId = isUpdate ? selectedCfg.id : (data.config?.id || '');
        const statusMsg = isUpdate ? `✓ 已覆寫更新「${label}」` : `✓ 已加密儲存「${label}」`;
        const toastMsg = isUpdate
            ? `已覆寫更新並套用配置「${label}」`
            : (apiKey ? `已加密保存並套用配置「${label}」` : `已沿用金鑰並另存新配置「${label}」`);
        await _finalizeAssistantSavedConfig(savedId, baseUrl, modelName, statusMsg, toastMsg);
    } catch (e) {
        showToast((isUpdate ? '更新失敗: ' : '保存失敗: ') + e.message);
    }
}

function toggleAssistantKeyVisibility(btn) {
    const keyEl = document.getElementById('assistantApiKey');
    if (!keyEl) return;
    if (keyEl.tagName === 'TEXTAREA') {
        const isHidden = keyEl.classList.contains('api-key-masked');
        keyEl.classList.toggle('api-key-masked', !isHidden);
        if (btn) btn.textContent = isHidden ? '隱藏' : '顯示';
        return;
    }
    const isHidden = keyEl.type === 'password';
    keyEl.type = isHidden ? 'text' : 'password';
    if (btn) btn.textContent = isHidden ? '隱藏' : '顯示';
}

function _assistantGetLlmPayload() {
    const settings = loadSettings();
    const assistantInlineKey = getStageSessionKey('assistant');
    const assistantCfgId = document.getElementById('assistantApiConfigSelect')?.value || '';
    const assistantUrl = document.getElementById('assistantApiUrl')?.value.trim() || '';
    const assistantModel = document.getElementById('assistantApiModel')?.value.trim() || '';

    if (assistantInlineKey) {
        const inherited = _assistantResolveInheritedSource();
        return {
            role: 'assistant',
            api_config_id: undefined,
            base_url: assistantUrl || inherited.base_url,
            model: assistantModel || inherited.model,
            output_language: settings.output_language || 'traditional',
        };
    }

    if (assistantCfgId) {
        const cfg = Array.isArray(state.apiConfigs) ? state.apiConfigs.find(c => c.id === assistantCfgId) : null;
        return {
            role: 'assistant',
            api_config_id: assistantCfgId,
            base_url: assistantUrl || (cfg && cfg.base_url) || 'https://api.deepseek.com',
            model: assistantModel || (cfg && cfg.model_name) || 'deepseek-chat',
            output_language: settings.output_language || 'traditional',
        };
    }

    const inherited = _assistantResolveInheritedSource();
    return {
        role: inherited.role,
        api_config_id: inherited.api_config_id || undefined,
        base_url: assistantUrl || inherited.base_url,
        model: assistantModel || inherited.model,
        output_language: settings.output_language || 'traditional',
    };
}

function _renderAssistantMessages() {
    const listEl = document.getElementById('assistantChatMessages');
    if (!listEl) return;
    if (_assistantState.history.length === 0) {
        listEl.innerHTML = '<div class="assistant-empty-hint">選擇上方單卷或多卷合集後，可點擊「整理角色關係圖」、「追蹤跨卷稱謂變化」或直接發問，系統會結合全書術語表與相關段落分析，並可產生一鍵改名建議卡。</div>';
        return;
    }
    listEl.innerHTML = _assistantState.history.map(turn => {
        const isUser = turn.role === 'user';
        const formatted = escapeHtml(turn.content || '').replace(/\n/g, '<br>');
        return `
            <div class="assistant-msg ${isUser ? 'assistant-msg-user' : 'assistant-msg-ai'}">
                <div class="assistant-msg-role">${isUser ? '您' : 'AI 閱讀助手'}</div>
                <div class="assistant-msg-body">${formatted}</div>
            </div>
        `;
    }).join('');
    listEl.scrollTop = listEl.scrollHeight;
}

function _assistantMeasureTextPx(text, widePx = 12, narrowPx = 7) {
    let w = 0;
    for (const ch of String(text || '')) {
        w += ch.charCodeAt(0) > 127 ? widePx : narrowPx;
    }
    return w;
}

function _assistantWrapRelationLines(text, maxLinePx = 148) {
    const raw = String(text || '').trim();
    if (!raw) return [''];
    if (_assistantMeasureTextPx(raw, 11, 6.8) <= maxLinePx) {
        return [raw];
    }
    let splitAt = 0;
    let acc = 0;
    const chars = Array.from(raw);
    for (let i = 0; i < chars.length; i++) {
        acc += chars[i].charCodeAt(0) > 127 ? 11 : 6.8;
        if (acc >= maxLinePx) {
            splitAt = i;
            break;
        }
    }
    if (splitAt <= 0) splitAt = Math.ceil(chars.length / 2);
    const line1 = chars.slice(0, splitAt).join('').trim();
    let rest = chars.slice(splitAt).join('').trim();
    if (_assistantMeasureTextPx(rest, 11, 6.8) > maxLinePx) {
        const restChars = Array.from(rest);
        let kept = '';
        let w = 0;
        for (const ch of restChars) {
            const cw = ch.charCodeAt(0) > 127 ? 11 : 6.8;
            if (w + cw + 11 > maxLinePx) break;
            kept += ch;
            w += cw;
        }
        rest = kept + '…';
    }
    return rest ? [line1, rest] : [line1];
}

function _assistantClipLineToBoxEdge(x1, y1, x2, y2, boxW, boxH, pad = 4) {
    const dx = x2 - x1;
    const dy = y2 - y1;
    const hw = boxW / 2 + pad;
    const hh = boxH / 2 + pad;
    if (dx === 0 && dy === 0) return { x: x2, y: y2 };
    const sx = dx !== 0 ? Math.abs(hw / dx) : Infinity;
    const sy = dy !== 0 ? Math.abs(hh / dy) : Infinity;
    const t = Math.min(sx, sy, 0.9);
    return {
        x: Math.round(x2 - dx * t),
        y: Math.round(y2 - dy * t),
    };
}

function _renderRelationsGraph(relations) {
    const container = document.getElementById('assistantRelationsPanel');
    if (!container) return;
    if (!Array.isArray(relations) || relations.length === 0) {
        container.innerHTML = '<div class="assistant-sub-empty">尚無角色關係圖資料，點擊「整理角色關係圖」即可生成。</div>';
        return;
    }

    // Build deterministic force-directed graph using KTale warm editorial palette (NO blue)
    const nodes = [];
    const seen = new Set();
    const degree = {};
    relations.forEach(r => {
        if (r.from) degree[r.from] = (degree[r.from] || 0) + 1;
        if (r.to) degree[r.to] = (degree[r.to] || 0) + 1;
        if (r.from && !seen.has(r.from)) { seen.add(r.from); nodes.push(r.from); }
        if (r.to && !seen.has(r.to)) { seen.add(r.to); nodes.push(r.to); }
    });
    const maxNodes = nodes.slice(0, 14);
    const maxSet = new Set(maxNodes);
    const pos = {};
    maxNodes.forEach((name, idx) => {
        const angle = (2 * Math.PI * idx) / Math.max(1, maxNodes.length) - Math.PI / 2;
        const label = String(name).length > 14 ? String(name).slice(0, 13) + '…' : String(name);
        const boxW = Math.max(82, Math.round(_assistantMeasureTextPx(label, 12.5, 7.5) + 22));
        pos[name] = {
            x: 340 * Math.cos(angle),
            y: 230 * Math.sin(angle),
            boxW,
            boxH: 34,
            label,
            full: String(name),
            deg: degree[name] || 1,
        };
    });

    // Deterministic force-directed relaxation so connected nodes stay well spaced and disconnected clusters separate cleanly
    const activeEdges = relations.filter(r => maxSet.has(r.from) && maxSet.has(r.to) && r.from !== r.to);
    const idealLen = maxNodes.length <= 5 ? 240 : 300;
    for (let iter = 0; iter < 130; iter++) {
        const forces = {};
        maxNodes.forEach(n => { forces[n] = { fx: 0, fy: 0 }; });

        // Pairwise rectangle-aware repulsion
        for (let i = 0; i < maxNodes.length; i++) {
            for (let j = i + 1; j < maxNodes.length; j++) {
                const n1 = maxNodes[i];
                const n2 = maxNodes[j];
                const a = pos[n1];
                const b = pos[n2];
                let dx = b.x - a.x;
                let dy = b.y - a.y;
                if (dx === 0 && dy === 0) {
                    dx = 1 + (i % 3);
                    dy = 1 + (j % 3);
                }
                const dist = Math.hypot(dx, dy) || 1;
                const rep = 34000 / (dist * dist + 200);
                let fx = (dx / dist) * rep;
                let fy = (dy / dist) * rep;

                // Extra separation if bounding boxes are close
                const minSepX = (a.boxW + b.boxW) / 2 + 110;
                const minSepY = 118;
                if (Math.abs(dx) < minSepX && Math.abs(dy) < minSepY) {
                    const push = 18;
                    fx += (dx >= 0 ? 1 : -1) * push;
                    fy += (dy >= 0 ? 1 : -1) * (push * 0.9);
                }
                forces[n1].fx -= fx;
                forces[n1].fy -= fy;
                forces[n2].fx += fx;
                forces[n2].fy += fy;
            }
        }

        // Edge spring attraction toward idealLen
        activeEdges.forEach(e => {
            const a = pos[e.from];
            const b = pos[e.to];
            const dx = b.x - a.x;
            const dy = b.y - a.y;
            const dist = Math.hypot(dx, dy) || 1;
            const f = (dist - idealLen) * 0.06;
            const fx = (dx / dist) * f;
            const fy = (dy / dist) * f;
            forces[e.from].fx += fx;
            forces[e.from].fy += fy;
            forces[e.to].fx -= fx;
            forces[e.to].fy -= fy;

            // Push unrelated nodes out of the midpoint corridor of this edge
            const emx = (a.x + b.x) / 2;
            const emy = (a.y + b.y) / 2;
            maxNodes.forEach(n => {
                if (n === e.from || n === e.to) return;
                const p = pos[n];
                const ndx = p.x - emx;
                const ndy = p.y - emy;
                if (Math.abs(ndx) < p.boxW / 2 + 78 && Math.abs(ndy) < 56) {
                    const nd = Math.hypot(ndx, ndy) || 1;
                    forces[n].fx += (ndx / nd) * 14;
                    forces[n].fy += (ndy / nd) * 14;
                }
            });
        });

        // Gentle centering pull to keep disconnected groups cohesive
        maxNodes.forEach(n => {
            forces[n].fx -= pos[n].x * 0.018;
            forces[n].fy -= pos[n].y * 0.018;
            const stepCap = 26;
            const mag = Math.hypot(forces[n].fx, forces[n].fy) || 1;
            const scale = mag > stepCap ? stepCap / mag : 1;
            pos[n].x += forces[n].fx * scale;
            pos[n].y += forces[n].fy * scale;
        });
    }

    // Round positions & seed collision list with every node box
    const _overlaps = (boxA, boxB) => !(boxA.x2 < boxB.x1 || boxA.x1 > boxB.x2 || boxA.y2 < boxB.y1 || boxA.y1 > boxB.y2);
    const placedBoxes = [];
    maxNodes.forEach(name => {
        const p = pos[name];
        p.x = Math.round(p.x);
        p.y = Math.round(p.y);
        placedBoxes.push({
            x1: p.x - p.boxW / 2 - 8,
            y1: p.y - p.boxH / 2 - 8,
            x2: p.x + p.boxW / 2 + 8,
            y2: p.y + p.boxH / 2 + 8,
        });
    });

    const pairGroups = new Map();
    activeEdges.forEach((r, idx) => {
        const pairKey = [r.from, r.to].sort().join('|||');
        if (!pairGroups.has(pairKey)) pairGroups.set(pairKey, []);
        pairGroups.get(pairKey).push({ r, idx });
    });

    const linesSvgParts = [];
    const edgeLabelsSvgParts = [];
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    const _expandBounds = (x1, y1, x2, y2) => {
        if (x1 < minX) minX = x1;
        if (y1 < minY) minY = y1;
        if (x2 > maxX) maxX = x2;
        if (y2 > maxY) maxY = y2;
    };
    maxNodes.forEach(n => {
        const p = pos[n];
        _expandBounds(p.x - p.boxW / 2, p.y - p.boxH / 2, p.x + p.boxW / 2, p.y + p.boxH / 2);
    });

    pairGroups.forEach((group, pairKey) => {
        const count = group.length;
        const [canonA, canonB] = pairKey.split('|||');
        const pa = pos[canonA];
        const pb = pos[canonB];
        const cdx = pb.x - pa.x;
        const cdy = pb.y - pa.y;
        const clen = Math.hypot(cdx, cdy) || 1;
        const nx = -cdy / clen;
        const ny = cdx / clen;

        group.forEach(({ r }, gIdx) => {
            const p1 = pos[r.from];
            const p2 = pos[r.to];
            const baseOffset = count === 1 ? 0 : (gIdx - (count - 1) / 2) * 76;

            const startPt = _assistantClipLineToBoxEdge(p2.x, p2.y, p1.x, p1.y, p1.boxW, p1.boxH, 2);
            const endPt = _assistantClipLineToBoxEdge(p1.x, p1.y, p2.x, p2.y, p2.boxW, p2.boxH, 5);
            const rawRel = String(r.relation || '').trim();
            if (!rawRel) return;
            const lines = _assistantWrapRelationLines(rawRel, 148);
            const maxLineW = Math.max(...lines.map(ln => _assistantMeasureTextPx(ln, 11, 6.8)));
            const pillW = Math.max(58, Math.round(maxLineW + 18));
            const pillH = lines.length > 1 ? 34 : 22;

            // Search along curve parameter t and perpendicular normal offset for a spot overlapping ZERO nodes or other labels
            let chosenX = Math.round((startPt.x + endPt.x) / 2 + nx * baseOffset);
            let chosenY = Math.round((startPt.y + endPt.y) / 2 + ny * baseOffset);
            let chosenBox = null;
            const tCands = [0.5, 0.38, 0.62, 0.28, 0.72];
            const offDeltas = [0, 38, -38, 76, -76, 114, -114, 152, -152, 190, -190];
            let foundSpot = false;
            for (const od of offDeltas) {
                if (foundSpot) break;
                const off = baseOffset + od;
                for (const t of tCands) {
                    const bx = startPt.x + (endPt.x - startPt.x) * t + nx * off;
                    const by = startPt.y + (endPt.y - startPt.y) * t + ny * off;
                    const cand = {
                        x1: Math.round(bx - pillW / 2 - 5),
                        y1: Math.round(by - pillH / 2 - 5),
                        x2: Math.round(bx + pillW / 2 + 5),
                        y2: Math.round(by + pillH / 2 + 5),
                    };
                    if (!placedBoxes.some(pbx => _overlaps(cand, pbx))) {
                        chosenX = Math.round(bx);
                        chosenY = Math.round(by);
                        chosenBox = cand;
                        foundSpot = true;
                        break;
                    }
                }
            }
            if (!foundSpot) {
                const baseMidX = (startPt.x + endPt.x) / 2 + nx * baseOffset;
                const baseMidY = (startPt.y + endPt.y) / 2 + ny * baseOffset;
                for (let rad = 36; rad <= 320 && !foundSpot; rad += 26) {
                    for (let a = 0; a < 12; a++) {
                        const ang = (2 * Math.PI * a) / 12;
                        const bx = baseMidX + rad * Math.cos(ang);
                        const by = baseMidY + rad * Math.sin(ang);
                        const cand = {
                            x1: Math.round(bx - pillW / 2 - 5),
                            y1: Math.round(by - pillH / 2 - 5),
                            x2: Math.round(bx + pillW / 2 + 5),
                            y2: Math.round(by + pillH / 2 + 5),
                        };
                        if (!placedBoxes.some(pbx => _overlaps(cand, pbx))) {
                            chosenX = Math.round(bx);
                            chosenY = Math.round(by);
                            chosenBox = cand;
                            foundSpot = true;
                            break;
                        }
                    }
                }
            }
            if (!chosenBox) {
                chosenBox = {
                    x1: chosenX - Math.round(pillW / 2) - 5,
                    y1: chosenY - Math.round(pillH / 2) - 5,
                    x2: chosenX + Math.round(pillW / 2) + 5,
                    y2: chosenY + Math.round(pillH / 2) + 5,
                };
            }
            placedBoxes.push(chosenBox);
            _expandBounds(chosenBox.x1, chosenBox.y1, chosenBox.x2, chosenBox.y2);

            // Make quadratic Bezier pass directly through (chosenX, chosenY) at t=0.5
            const straightMidX = (startPt.x + endPt.x) / 2;
            const straightMidY = (startPt.y + endPt.y) / 2;
            const distFromLine = Math.hypot(chosenX - straightMidX, chosenY - straightMidY);
            if (distFromLine < 4) {
                linesSvgParts.push(
                    `<line x1="${startPt.x}" y1="${startPt.y}" x2="${endPt.x}" y2="${endPt.y}" stroke="#C9BFA9" stroke-width="1.6" marker-end="url(#assistantRelArrow)" />`
                );
            } else {
                const ctrlX = Math.round(2 * chosenX - straightMidX);
                const ctrlY = Math.round(2 * chosenY - straightMidY);
                _expandBounds(ctrlX, ctrlY, ctrlX, ctrlY);
                linesSvgParts.push(
                    `<path d="M ${startPt.x} ${startPt.y} Q ${ctrlX} ${ctrlY} ${endPt.x} ${endPt.y}" fill="none" stroke="#C9BFA9" stroke-width="1.6" marker-end="url(#assistantRelArrow)" />`
                );
            }

            const textEl = lines.length > 1
                ? `<text x="${chosenX}" y="${chosenY - 3}" text-anchor="middle" font-size="10.5" fill="#524D45">${escapeHtml(lines[0])}</text>`
                  + `<text x="${chosenX}" y="${chosenY + 11}" text-anchor="middle" font-size="10.5" fill="#524D45">${escapeHtml(lines[1])}</text>`
                : `<text x="${chosenX}" y="${chosenY + 4}" text-anchor="middle" font-size="10.8" fill="#524D45">${escapeHtml(lines[0])}</text>`;

            edgeLabelsSvgParts.push(`
                <g>
                    <title>${escapeHtml(`${r.from} → ${r.to}：${rawRel}`)}</title>
                    <rect x="${chosenX - pillW / 2}" y="${chosenY - pillH / 2}" width="${pillW}" height="${pillH}" rx="5" fill="#FFFDF9" stroke="#DDD6CA" stroke-width="1.1" />
                    ${textEl}
                </g>
            `);
        });
    });

    // Highlight highest-degree hub node
    let primaryName = maxNodes[0];
    maxNodes.forEach(n => {
        if ((pos[n].deg || 0) > (pos[primaryName].deg || 0)) primaryName = n;
    });

    const nodesSvg = maxNodes.map(name => {
        const p = pos[name];
        const isPrimary = name === primaryName;
        const fill = isPrimary ? '#2F5241' : '#EFE6D8';
        const textFill = isPrimary ? '#FFFDF9' : '#1F1D1A';
        const stroke = isPrimary ? '#244133' : '#C9BFA9';
        return `
            <g>
                <title>${escapeHtml(p.full)}</title>
                <rect x="${p.x - p.boxW / 2}" y="${p.y - p.boxH / 2}" width="${p.boxW}" height="${p.boxH}" rx="6" fill="${fill}" stroke="${stroke}" stroke-width="1.4" />
                <text x="${p.x}" y="${p.y + 4}" text-anchor="middle" font-size="12.5" font-weight="600" fill="${textFill}">${escapeHtml(p.label)}</text>
            </g>
        `;
    }).join('');

    const defsSvg = `
        <defs>
            <marker id="assistantRelArrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                <path d="M 1 2 L 9 5 L 1 8 z" fill="#A89C86" />
            </marker>
        </defs>
    `;
    const edgesSvg = defsSvg + linesSvgParts.join('') + edgeLabelsSvgParts.join('');

    if (!Number.isFinite(minX)) { minX = -320; minY = -200; maxX = 320; maxY = 200; }
    const pad = 34;
    const vbX = Math.round(minX - pad);
    const vbY = Math.round(minY - pad);
    const vbW = Math.max(520, Math.round((maxX - minX) + pad * 2));
    const vbH = Math.max(260, Math.round((maxY - minY) + pad * 2));

    const rowsHtml = relations.map(r => `
        <tr>
            <td><strong>${escapeHtml(r.from)}</strong></td>
            <td><span class="assistant-rel-badge">${escapeHtml(r.relation)}</span></td>
            <td><strong>${escapeHtml(r.to)}</strong></td>
            <td class="assistant-rel-evidence">${escapeHtml(r.evidence || '—')}</td>
        </tr>
    `).join('');

    container.innerHTML = `
        <div class="assistant-svg-wrap">
            <svg viewBox="${vbX} ${vbY} ${vbW} ${vbH}" class="assistant-rel-svg" role="img" aria-label="角色關係圖">
                ${defsSvg}
                ${linesSvgParts.join('')}
                ${nodesSvg}
                ${edgeLabelsSvgParts.join('')}
            </svg>
        </div>
        <div class="assistant-table-wrap">
            <table class="assistant-rel-table">
                <thead><tr><th>角色 A</th><th>關係</th><th>角色 B</th><th>原文／劇情依據</th></tr></thead>
                <tbody>${rowsHtml}</tbody>
            </table>
        </div>
    `;
}

function _renderTitleEvolution(evolution) {
    const container = document.getElementById('assistantEvolutionPanel');
    if (!container) return;
    if (!Array.isArray(evolution) || evolution.length === 0) {
        container.innerHTML = '<div class="assistant-sub-empty">尚無跨卷稱謂變化資料，點擊「追蹤跨卷稱謂變化」即可整理。</div>';
        return;
    }
    container.innerHTML = evolution.map(item => {
        const steps = (item.volumes || []).map(v => `
            <div class="assistant-evo-step">
                <span class="assistant-evo-vol">${escapeHtml(v.volume)}</span>
                <span class="assistant-evo-names">${(v.names || []).map(n => `<code>${escapeHtml(n)}</code>`).join(' ')}</span>
                ${v.note ? `<span class="assistant-evo-note">${escapeHtml(v.note)}</span>` : ''}
            </div>
        `).join('');
        return `
            <div class="assistant-evo-card">
                <div class="assistant-evo-char">${escapeHtml(item.character)}</div>
                <div class="assistant-evo-steps">${steps}</div>
            </div>
        `;
    }).join('');
}

function _renderRenameProposals(proposals, hints) {
    const container = document.getElementById('assistantProposalsPanel');
    if (!container) return;

    const hintBanner = Array.isArray(hints) && hints.length > 0
        ? `<div class="assistant-hints-box"><div class="assistant-hints-title">系統偵測跨卷／重複譯名提示（${hints.length}）</div>${hints.slice(0, 8).map(h => `<div class="assistant-hint-row">• ${escapeHtml(h.detail)}</div>`).join('')}</div>`
        : '';

    if (!Array.isArray(proposals) || proposals.length === 0) {
        container.innerHTML = hintBanner + '<div class="assistant-sub-empty">尚無改名建議卡。您可以直接對 AI 說「把某角色全改名為……」，或點擊「檢查改名建議」。</div>';
        return;
    }

    const cards = proposals.map((p, idx) => {
        const dstStr = String(p.new_dst || '').trim();
        const isUnsafeReplace = (p.apply_scope === 'glossary')
            || dstStr.includes('/')
            || /[→=>；\uAC00-\uD7A3\u3040-\u30FF]/.test(dstStr)
            || dstStr.length > 30;
        const replaceBtn = isUnsafeReplace
            ? '<span class="assistant-proposal-note" style="font-size:12px;color:var(--text-muted);">（含多譯名或備註格式，已停用全文替換）</span>'
            : `<button type="button" class="btn btn-primary btn-sm" onclick="applyAssistantProposal(${idx}, { glossary: true, replace: true })">套用術語表 + 批量替換全文 (0 Token)</button>`;
        return `
        <div class="assistant-proposal-card" id="assistantProposalCard_${idx}">
            <div class="assistant-proposal-top">
                <div>
                    ${p.source ? `<span class="assistant-proposal-src">${escapeHtml(p.source)}</span>` : ''}
                    <span class="assistant-proposal-diff">
                        <del>${escapeHtml(p.old_dst || '（未設定）')}</del>
                        <span>→</span>
                        <ins>${escapeHtml(p.new_dst)}</ins>
                    </span>
                </div>
                <span class="badge badge-processing">${escapeHtml(p.category || '術語')}</span>
            </div>
            ${p.reason ? `<div class="assistant-proposal-reason">${escapeHtml(p.reason)}</div>` : ''}
            <div class="assistant-proposal-actions">
                <button type="button" class="btn btn-secondary btn-sm" onclick="applyAssistantProposal(${idx}, { glossary: true, replace: false })">僅套用至術語表</button>
                ${replaceBtn}
            </div>
            <div class="assistant-proposal-status ${p._applied_msg ? 'applied' : ''}" id="assistantProposalStatus_${idx}">${p._applied_msg ? escapeHtml('✓ ' + p._applied_msg) : ''}</div>
        </div>
    `;
    }).join('');

    container.innerHTML = hintBanner + cards;
}

async function sendAssistantPrompt(mode = 'chat', presetText = '') {
    if (_assistantState.busy) return;
    if (_assistantState.selectedProjectIds.length === 0) {
        showToast('請先勾選至少一本書或合集分卷');
        return;
    }
    if (typeof switchAssistantSubTab === 'function') {
        switchAssistantSubTab(mode === 'relations' || mode === 'evolution' ? 'graph' : 'chat');
    }

    const inputEl = document.getElementById('assistantChatInput');
    const message = (presetText || (inputEl ? inputEl.value : '') || '').trim();
    if (mode === 'chat' && !message) {
        showToast('請輸入想討論的問題或改名指令');
        return;
    }

    const userDisplayText = message || ({
        relations: '請整理所選書卷的角色關係圖。',
        evolution: '請追蹤角色在各卷的稱謂與譯名變化。',
        rename_audit: '請檢查目前術語與段落並提供改名建議卡。',
    }[mode] || '請分析所選書卷。');

    _assistantState.history.push({ role: 'user', content: userDisplayText });
    if (!presetText && inputEl) inputEl.value = '';
    _renderAssistantMessages();

    _assistantState.busy = true;
    const sendBtn = document.getElementById('assistantSendBtn');
    if (sendBtn) {
        sendBtn.disabled = true;
        sendBtn.textContent = '分析中...';
    }

    try {
        const llm = _assistantGetLlmPayload();
        const reqRole = llm.role;
        delete llm.role;
        const resp = await apiFetch('/api/assistant/chat', {
            method: 'POST',
            byokRole: reqRole,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                project_ids: _assistantState.selectedProjectIds,
                session_id: _assistantState.currentSessionId || undefined,
                mode,
                message: userDisplayText,
                history: _assistantState.history.slice(0, -1).slice(-8),
                glossary: Array.isArray(state.glossary) && state.glossary.length > 0 ? state.glossary : undefined,
                ...llm,
            }),
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || `HTTP ${resp.status}`);
        }

        _assistantState.manualNewSession = false;
        _assistantState.history.push({
            role: 'assistant',
            content: data.reply_markdown || '已完成分析，請查看下方角色關係圖、稱謂演變與改名建議卡。',
        });
        _renderAssistantMessages();

        if (Array.isArray(data.relations) && data.relations.length > 0) {
            _assistantState.lastRelations = data.relations;
        }
        if (Array.isArray(data.title_evolution) && data.title_evolution.length > 0) {
            _assistantState.lastEvolution = data.title_evolution;
        }
        if (Array.isArray(data.proposals) && data.proposals.length > 0) {
            _assistantState.lastProposals = data.proposals;
        }
        _assistantState.lastHints = data.consistency_hints || [];

        _renderRelationsGraph(_assistantState.lastRelations);
        _renderTitleEvolution(_assistantState.lastEvolution);
        _renderRenameProposals(_assistantState.lastProposals, _assistantState.lastHints);

        if (data.session_id) {
            _assistantState.currentSessionId = data.session_id;
            refreshAssistantHistory(false);
        } else if (!_assistantIsAuthenticated()) {
            _saveGuestAssistantSession(userDisplayText.slice(0, 28));
        }
    } catch (err) {
        _assistantState.history.push({ role: 'assistant', content: `分析失敗：${err.message}` });
        _renderAssistantMessages();
        showToast('AI 閱讀助手失敗: ' + err.message);
    } finally {
        _assistantState.busy = false;
        if (sendBtn) {
            sendBtn.disabled = false;
            sendBtn.textContent = '發送討論';
        }
    }
}

async function applyAssistantProposal(idx, opts = { glossary: true, replace: false }) {
    const p = _assistantState.lastProposals[idx];
    if (!p) return;
    if (_assistantState.selectedProjectIds.length === 0) {
        showToast('請先選擇要套用的專案卷數');
        return;
    }

    const statusEl = document.getElementById(`assistantProposalStatus_${idx}`);
    if (statusEl) statusEl.textContent = '正在套用...';

    try {
        const resp = await apiFetch('/api/assistant/apply-proposal', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                project_ids: _assistantState.selectedProjectIds,
                session_id: _assistantState.currentSessionId || undefined,
                proposal_idx: idx,
                source: p.source,
                old_dst: p.old_dst,
                new_dst: p.new_dst,
                category: p.category,
                apply_glossary: Boolean(opts.glossary),
                apply_replacement: Boolean(opts.replace),
                dry_run: false,
            }),
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || `HTTP ${resp.status}`);
        }

        // Update in-memory glossary if loaded in workspace
        if (opts.glossary && Array.isArray(state.glossary)) {
            state.glossary.forEach(entry => {
                if ((p.source && entry.src === p.source) || (!p.source && p.old_dst && entry.dst === p.old_dst)) {
                    entry.dst = p.new_dst;
                }
            });
            if (typeof updateTermCount === 'function') updateTermCount();
        }

        const gCount = (data.glossary_updated_projects || []).length;
        const rSummary = data.replacement || {};
        const rCount = Number(rSummary.total_replacements || 0);
        const fCount = Number(rSummary.changed_files || 0);
        const msg = opts.replace
            ? `已套用：更新 ${gCount} 卷術語表、替換 ${fCount} 本譯文共 ${rCount} 處`
            : `已更新 ${gCount} 卷術語表為「${p.new_dst}」`;
        p._applied_msg = msg;
        if (!_assistantIsAuthenticated() && _assistantState.currentSessionId) {
            _saveGuestAssistantSession();
        }
        if (statusEl) {
            statusEl.textContent = `✓ ${msg}`;
            statusEl.className = 'assistant-proposal-status applied';
        }
        showToast(msg);
    } catch (err) {
        if (statusEl) statusEl.textContent = `✗ 套用失敗：${err.message}`;
        showToast('套用建議失敗: ' + err.message);
    }
}

function clearAssistantSession() {
    startNewAssistantSession();
}

// ==================== AI 全書校對 Agent ====================

const ASSISTANT_REVIEW_PREFS_KEY = 'ktale_assistant_review_prefs';

const _assistantReviewState = {
    jobId: null,
    job: null,
    pollTimer: null,
    issueFilter: 'all',
    statusFilter: 'pending',
    scopeKeyLoaded: null,
};

const _FULL_REVIEW_ISSUE_LABELS = {
    name: '人名',
    gender: '性別',
    pronoun: '代詞',
    omission: '漏譯',
    mistranslation: '誤譯',
    address: '稱謂',
    style: '語氣',
    residue: '殘留',
    other: '其他',
};

function _loadAssistantReviewPrefs() {
    try {
        const raw = localStorage.getItem(ASSISTANT_REVIEW_PREFS_KEY);
        const prefs = raw ? JSON.parse(raw) : {};
        const cEl = document.getElementById('assistantReviewConcurrency');
        const bEl = document.getElementById('assistantReviewBatchSize');
        const mEl = document.getElementById('assistantReviewMaxTokens');
        if (cEl && prefs.concurrency) cEl.value = prefs.concurrency;
        if (bEl && prefs.batchSize) bEl.value = prefs.batchSize;
        if (mEl && prefs.maxTokens) mEl.value = prefs.maxTokens;
    } catch (_) { /* ignore */ }
}

function saveAssistantReviewPrefs() {
    try {
        const cVal = Math.max(1, Math.min(900, parseInt(document.getElementById('assistantReviewConcurrency')?.value, 10) || 4));
        const bVal = Math.max(5, Math.min(60, parseInt(document.getElementById('assistantReviewBatchSize')?.value, 10) || 30));
        const mVal = Math.max(512, Math.min(32768, parseInt(document.getElementById('assistantReviewMaxTokens')?.value, 10) || 4096));
        localStorage.setItem(ASSISTANT_REVIEW_PREFS_KEY, JSON.stringify({ concurrency: cVal, batchSize: bVal, maxTokens: mVal }));
    } catch (_) { /* ignore */ }
}

function _stopFullReviewPolling() {
    if (_assistantReviewState.pollTimer) {
        clearTimeout(_assistantReviewState.pollTimer);
        _assistantReviewState.pollTimer = null;
    }
}

async function refreshAssistantFullReviewForSelection() {
    _loadAssistantReviewPrefs();
    const pids = _assistantState.selectedProjectIds || [];
    const curScope = _assistantScopeKey(pids);
    if (!curScope) {
        _stopFullReviewPolling();
        _assistantReviewState.jobId = null;
        _assistantReviewState.job = null;
        _assistantReviewState.scopeKeyLoaded = null;
        _renderAssistantFullReview();
        return;
    }
    if (_assistantReviewState.scopeKeyLoaded === curScope && _assistantReviewState.job) {
        _renderAssistantFullReview();
        return;
    }
    _stopFullReviewPolling();
    _assistantReviewState.scopeKeyLoaded = curScope;
    _assistantReviewState.jobId = null;
    _assistantReviewState.job = null;

    if (!_assistantIsAuthenticated()) {
        _renderAssistantFullReview();
        return;
    }
    try {
        const resp = await apiFetch(`/api/assistant/full-review/list?project_ids=${encodeURIComponent(pids.join(','))}&include_latest=1`, { method: 'GET' });
        const data = await resp.json();
        if (resp.ok && data.status === 'success' && data.latest_job) {
            _assistantReviewState.job = data.latest_job;
            _assistantReviewState.jobId = data.latest_job.id;
            if (data.latest_job.status === 'running') {
                _scheduleFullReviewPoll(data.latest_job.id);
            }
        }
    } catch (err) {
        console.warn('Failed to load full-book review job:', err);
    }
    _renderAssistantFullReview();
}

function _scheduleFullReviewPoll(jobId) {
    _stopFullReviewPolling();
    _assistantReviewState.pollTimer = setTimeout(async () => {
        try {
            const resp = await apiFetch(`/api/assistant/full-review/${encodeURIComponent(jobId)}`, { method: 'GET' });
            const data = await resp.json();
            if (resp.ok && data.status === 'success' && data.job) {
                _assistantReviewState.job = data.job;
                _renderAssistantFullReview();
                if (data.job.status === 'running') {
                    _scheduleFullReviewPoll(jobId);
                    return;
                }
                if (data.job.status === 'completed') {
                    const count = (data.job.suggestions || []).length;
                    showToast(`AI 全書校對完成：共發現 ${count} 條待審建議`);
                } else if (data.job.status === 'stopped') {
                    showToast('AI 全書校對已暫停，可隨時點「繼續上次校對」接續掃描');
                }
            }
        } catch (err) {
            console.warn('Full review poll error:', err);
            _scheduleFullReviewPoll(jobId);
        }
    }, 1800);
}

async function startAssistantFullReview(resume = false) {
    const pids = _assistantState.selectedProjectIds || [];
    if (pids.length === 0) {
        showToast('請先勾選至少一本書或合集分卷');
        return;
    }
    if (typeof switchAssistantSubTab === 'function') {
        switchAssistantSubTab('review');
    }
    saveAssistantReviewPrefs();
    const focus = document.getElementById('assistantReviewFocusInput')?.value.trim() || '';
    const concurrency = Math.max(1, Math.min(900, parseInt(document.getElementById('assistantReviewConcurrency')?.value, 10) || 4));
    const batchSize = Math.max(5, Math.min(60, parseInt(document.getElementById('assistantReviewBatchSize')?.value, 10) || 30));
    const maxTokens = Math.max(512, Math.min(32768, parseInt(document.getElementById('assistantReviewMaxTokens')?.value, 10) || 4096));

    const llm = _assistantGetLlmPayload();
    const reqRole = llm.role;
    delete llm.role;

    const resumeJobId = (resume && _assistantReviewState.job && _assistantReviewState.job.id)
        ? _assistantReviewState.job.id
        : undefined;

    try {
        const resp = await apiFetch('/api/assistant/full-review/start', {
            method: 'POST',
            byokRole: reqRole,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                project_ids: pids,
                focus,
                concurrency,
                batch_size: batchSize,
                max_tokens: maxTokens,
                resume_job_id: resumeJobId,
                ...llm,
            }),
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || `HTTP ${resp.status}`);
        }
        _assistantReviewState.jobId = data.job_id;
        _assistantReviewState.job = data.job;
        _assistantReviewState.scopeKeyLoaded = _assistantScopeKey(pids);
        _assistantReviewState.issueFilter = 'all';
        _assistantReviewState.statusFilter = 'pending';
        _renderAssistantFullReview();
        _scheduleFullReviewPoll(data.job_id);
    } catch (err) {
        showToast('啟動全書校對失敗: ' + err.message);
    }
}

async function stopAssistantFullReview() {
    const jobId = _assistantReviewState.jobId;
    if (!jobId) return;
    try {
        const resp = await apiFetch(`/api/assistant/full-review/${encodeURIComponent(jobId)}/stop`, { method: 'POST' });
        const data = await resp.json();
        if (resp.ok && data.status === 'success' && data.job) {
            _assistantReviewState.job = data.job;
            _renderAssistantFullReview();
        }
        showToast('正在停止並保存已完成進度...');
    } catch (err) {
        showToast('停止失敗: ' + err.message);
    }
}

function setAssistantFullReviewFilter(kind, value) {
    if (kind === 'issue') _assistantReviewState.issueFilter = value;
    if (kind === 'status') _assistantReviewState.statusFilter = value;
    _renderAssistantFullReview();
}

async function resolveAssistantFullReview(action, suggestionIds, editedTextareaId = null) {
    const jobId = _assistantReviewState.jobId;
    if (!jobId || !Array.isArray(suggestionIds) || suggestionIds.length === 0) return;
    const editedText = editedTextareaId
        ? (document.getElementById(editedTextareaId)?.value ?? undefined)
        : undefined;

    try {
        const resp = await apiFetch(`/api/assistant/full-review/${encodeURIComponent(jobId)}/resolve`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                action,
                suggestion_ids: suggestionIds,
                edited_text: editedText,
            }),
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || `HTTP ${resp.status}`);
        }
        if (_assistantReviewState.job) {
            _assistantReviewState.job.suggestions = data.suggestions || [];
            if (Array.isArray(data.conflicts)) {
                _assistantReviewState.job.conflicts = data.conflicts;
            }
        }
        _renderAssistantFullReview();
        const label = action === 'accept' ? '已寫回書檔' : (action === 'undo' ? '已復原為原譯' : '已略過');
        showToast(`${label}（${data.resolved_count || suggestionIds.length} 條）`);
    } catch (err) {
        showToast('套用全書校對修訂失敗: ' + err.message);
    }
}

async function resolveAssistantNameConflict(term, chosenName) {
    const jobId = _assistantReviewState.jobId;
    if (!jobId || !term || !chosenName) return;

    const llm = _assistantGetLlmPayload();
    const reqRole = llm.role;
    delete llm.role;

    showToast(`正在定案「${term} → ${chosenName}」並局部重檢相關段落...`);
    try {
        const resp = await apiFetch(`/api/assistant/full-review/${encodeURIComponent(jobId)}/recheck`, {
            method: 'POST',
            byokRole: reqRole,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                term,
                chosen_name: chosenName,
                concurrency: Math.max(1, Math.min(900, parseInt(document.getElementById('assistantReviewConcurrency')?.value, 10) || 4)),
                max_tokens: Math.max(512, Math.min(32768, parseInt(document.getElementById('assistantReviewMaxTokens')?.value, 10) || 4096)),
                ...llm,
            }),
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || `HTTP ${resp.status}`);
        }
        if (data.job) {
            _assistantReviewState.job = data.job;
        }
        _renderAssistantFullReview();
        showToast(`已完成「${term} → ${chosenName}」局部覆核`);
    } catch (err) {
        showToast('人名衝突局部覆核失敗: ' + err.message);
    }
}

function _renderAssistantFullReview() {
    const startBtn = document.getElementById('btnStartFullReview');
    const resumeBtn = document.getElementById('btnResumeFullReview');
    const stopBtn = document.getElementById('btnStopFullReview');
    const progEl = document.getElementById('assistantFullReviewProgress');
    const surveyEl = document.getElementById('assistantFullReviewSurvey');
    const resEl = document.getElementById('assistantFullReviewResults');
    if (!resEl) return;

    const job = _assistantReviewState.job;
    const prog = job.progress || {};
    const totalParas = Number(prog.total_paragraphs || 0);
    const doneParas = Number(prog.reviewed_paragraphs || 0);
    const isRunning = Boolean(job && job.status === 'running');
    const canResume = Boolean(
        job && !isRunning && (
            job.status === 'stopped'
            || (job.status === 'error' && (totalParas === 0 || doneParas < totalParas))
        )
    );

    if (startBtn) {
        startBtn.disabled = isRunning;
        startBtn.textContent = isRunning ? '校對進行中...' : '啟動 AI 全書校對';
    }
    if (resumeBtn) resumeBtn.classList.toggle('hidden', !canResume);
    if (stopBtn) stopBtn.classList.toggle('hidden', !isRunning);

    if (!job) {
        if (progEl) progEl.classList.add('hidden');
        if (surveyEl) surveyEl.classList.add('hidden');
        resEl.innerHTML = '<div class="assistant-sub-empty">點擊「啟動 AI 全書校對」後，AI 將先建立全書人物帳本，再從頭到尾逐段掃描所有已選書卷。</div>';
        return;
    }

    const pct = totalParas > 0 ? Math.min(100, Math.round((doneParas / totalParas) * 100)) : (job.status === 'completed' ? 100 : 0);
    const phaseMap = {
        loading: '正在載入書卷段落…',
        surveying: '步驟 1/3：兩段式全書人物／引文核實中…',
        reviewing: '步驟 2/3：全書逐段 AI 審校中…',
        relaying: '步驟 3/3：自動接力補跑遺漏段落中…',
        completed: '全書掃描完成',
        stopped: '已暫停（可接續掃描）',
        error: '校對異常中止',
    };
    const phaseText = phaseMap[prog.phase || job.status] || job.status;
    const errList = Array.isArray(job.errors) ? job.errors : [];
    const relayNote = prog.relayed_batches ? ` · 接力補批 ${prog.relayed_batches}` : '';
    const skipNote = prog.skipped_dismissed ? ` · 略過已拒 ${prog.skipped_dismissed}` : '';

    if (progEl) {
        progEl.classList.remove('hidden');
        progEl.innerHTML = `
            <div class="assistant-fullrev-progress-head">
                <strong>${escapeHtml(phaseText)}</strong>
                <span>已掃描 ${doneParas} / ${totalParas} 段（${pct}%）· 批數 ${prog.completed_batches || 0}/${prog.total_batches || 0}${relayNote}${skipNote} · 建議 ${prog.suggested_count || 0} 條 · 耗用 ${prog.total_tokens || 0} Tokens</span>
            </div>
            <div class="assistant-fullrev-bar-track"><div class="assistant-fullrev-bar-fill" style="width:${pct}%;"></div></div>
            ${errList.length > 0 ? `<div style="margin-top:8px;font-size:12px;color:var(--accent-danger);">失敗批次（${errList.length}）：${escapeHtml(errList.slice(0, 3).join(' | '))}</div>` : ''}
        `;
    }

    const survey = job.survey || {};
    const castPeople = Array.isArray(survey.people) ? survey.people : [];
    const castAddresses = Array.isArray(survey.addresses) ? survey.addresses : [];
    if (surveyEl) {
        if (castPeople.length > 0 || survey.narration) {
            surveyEl.classList.remove('hidden');
            const peopleBadges = castPeople.slice(0, 18).map(p => {
                const quoteTip = Array.isArray(p.quotes) && p.quotes.length > 0 ? ` title="引文依據：${escapeHtml(p.quotes[0])}"` : '';
                const verifiedMark = Array.isArray(p.quotes) && p.quotes.length > 0 ? ' ✓' : '';
                return `<span class="badge" style="background:var(--bg-surface);border:1px solid var(--border-hairline);color:var(--text-ink);"${quoteTip}>${escapeHtml(p.name)}（${escapeHtml(p.gender || '未知')}）${verifiedMark}</span>`;
            }).join(' ');
            const addrHtml = castAddresses.length > 0
                ? `<div style="margin-top:6px;color:var(--text-muted);">臨場稱呼（非固定人名）：${escapeHtml(castAddresses.slice(0, 15).join('、'))}</div>`
                : '';
            surveyEl.innerHTML = `
                <details>
                    <summary style="cursor:pointer;font-weight:600;">全書人物基準帳本（已辨識 ${castPeople.length} 位主要人物，✓ 含原文引文核實）</summary>
                    ${survey.narration ? `<div style="margin-top:6px;color:var(--text-muted);">敘事視角：${escapeHtml(survey.narration)}</div>` : ''}
                    ${addrHtml}
                    <div style="margin-top:6px;display:flex;flex-wrap:wrap;gap:6px;">${peopleBadges}</div>
                </details>
            `;
        } else {
            surveyEl.classList.add('hidden');
        }
    }

    const allSuggestions = Array.isArray(job.suggestions) ? job.suggestions : [];
    if (allSuggestions.length === 0) {
        resEl.innerHTML = isRunning
            ? '<div class="assistant-sub-empty">正在掃描全書段落，發現可改進之處會即時列出…</div>'
            : '<div class="assistant-sub-empty">本次掃描未發現需修訂的問題段落（或建議皆未通過證據安全檢查）。</div>';
        return;
    }

    const pendingCount = allSuggestions.filter(s => (s.status || 'pending') === 'pending').length;
    const acceptedCount = allSuggestions.filter(s => s.status === 'accepted').length;
    const dismissedCount = allSuggestions.filter(s => s.status === 'dismissed').length;

    const statusScoped = allSuggestions.filter(s => {
        const st = s.status || 'pending';
        return _assistantReviewState.statusFilter === 'all' || st === _assistantReviewState.statusFilter;
    });

    const issueCounts = {};
    statusScoped.forEach(s => {
        const iss = s.issue || 'other';
        issueCounts[iss] = (issueCounts[iss] || 0) + 1;
    });

    const visible = statusScoped.filter(s => _assistantReviewState.issueFilter === 'all' || (s.issue || 'other') === _assistantReviewState.issueFilter);
    const pendingVisibleIds = visible.filter(s => (s.status || 'pending') === 'pending').map(s => s.id);

    const statusPills = [
        ['pending', `待處理 (${pendingCount})`],
        ['accepted', `已套用 (${acceptedCount})`],
        ['dismissed', `已略過 (${dismissedCount})`],
        ['all', `全部 (${allSuggestions.length})`],
    ].map(([val, lbl]) => (
        `<button type="button" class="glossary-pill ${_assistantReviewState.statusFilter === val ? 'active' : ''}" onclick="setAssistantFullReviewFilter('status', '${val}')">${lbl}</button>`
    )).join('');

    const issuePills = [
        `<button type="button" class="glossary-pill ${_assistantReviewState.issueFilter === 'all' ? 'active' : ''}" onclick="setAssistantFullReviewFilter('issue', 'all')">全部分類 (${statusScoped.length})</button>`,
        ...Object.keys(issueCounts).map(k => (
            `<button type="button" class="glossary-pill ${_assistantReviewState.issueFilter === k ? 'active' : ''}" onclick="setAssistantFullReviewFilter('issue', '${escapeHtml(k)}')">${escapeHtml(_FULL_REVIEW_ISSUE_LABELS[k] || k)} (${issueCounts[k]})</button>`
        )),
    ].join('');

    const bulkActions = pendingVisibleIds.length > 0
        ? `<div style="display:flex;gap:8px;flex-wrap:wrap;">
             <button type="button" class="btn btn-secondary btn-sm" onclick='resolveAssistantFullReview("dismiss", ${JSON.stringify(pendingVisibleIds)})'>全部略過 (${pendingVisibleIds.length})</button>
             <button type="button" class="btn btn-primary btn-sm" onclick='resolveAssistantFullReview("accept", ${JSON.stringify(pendingVisibleIds)})'>一鍵套用並寫回書檔 (${pendingVisibleIds.length})</button>
           </div>`
        : '';

    const cardsHtml = visible.length === 0
        ? '<div class="assistant-sub-empty">此篩選條件下目前沒有建議卡。</div>'
        : visible.map(sg => {
            const st = sg.status || 'pending';
            const issueLabel = _FULL_REVIEW_ISSUE_LABELS[sg.issue || 'other'] || sg.issue || '其他';
            const taId = `fullRevEdit_${sg.id}`;
            const actionBtns = st === 'accepted'
                ? `<button type="button" class="btn btn-secondary btn-sm" onclick="resolveAssistantFullReview('undo', ['${escapeHtml(sg.id)}'])">復原為原譯</button>`
                : st === 'dismissed'
                    ? `<button type="button" class="btn btn-secondary btn-sm" onclick="resolveAssistantFullReview('accept', ['${escapeHtml(sg.id)}'], '${taId}')">仍套用此修改</button>`
                    : `<button type="button" class="btn btn-secondary btn-sm" onclick="resolveAssistantFullReview('dismiss', ['${escapeHtml(sg.id)}'])">略過</button>
                       <button type="button" class="btn btn-primary btn-sm" onclick="resolveAssistantFullReview('accept', ['${escapeHtml(sg.id)}'], '${taId}')">接受並寫回書檔</button>`;

            return `
                <div class="assistant-fullrev-card ${st}">
                    <div class="assistant-fullrev-card-head">
                        <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
                            <span class="badge badge-processing">${escapeHtml(sg.volume_label || '本書')} #${sg.index}</span>
                            <span class="badge" style="background:var(--bg-surface);border:1px solid var(--border-hairline);color:var(--accent-warning);">${escapeHtml(issueLabel)}</span>
                            ${sg.term && sg.term_to ? `<span style="font-size:12px;color:var(--text-muted);">${escapeHtml(sg.term)} → ${escapeHtml(sg.term_to)}</span>` : ''}
                        </div>
                        <div style="display:flex;gap:6px;flex-wrap:wrap;">${actionBtns}</div>
                    </div>
                    ${sg.src ? `<div class="assistant-fullrev-src">${escapeHtml(sg.src)}</div>` : ''}
                    <div class="assistant-fullrev-diff">
                        <div class="assistant-fullrev-box">
                            <div class="assistant-fullrev-box-label">原譯文</div>
                            <div>${escapeHtml(sg.original_dst || '')}</div>
                        </div>
                        <div class="assistant-fullrev-box">
                            <div class="assistant-fullrev-box-label">AI 建議修訂（可微調後套用）</div>
                            <textarea class="form-input" id="${taId}" rows="2" style="padding:6px 8px;font-size:13px;" ${st === 'accepted' ? 'disabled' : ''}>${escapeHtml(sg.suggested_dst || '')}</textarea>
                        </div>
                    </div>
                    ${sg.reason ? `<div class="assistant-fullrev-reason">依據：${escapeHtml(sg.reason)}</div>` : ''}
                </div>
            `;
        }).join('');

    const unresolvedConflicts = (Array.isArray(job.conflicts) ? job.conflicts : []).filter(c => !c.resolved_name);
    const conflictBanner = unresolvedConflicts.length > 0
        ? `<div class="assistant-fullrev-conflicts">
             <div class="assistant-fullrev-conflicts-title">人名衝突待裁決（${unresolvedConflicts.length} 組）— 點選統一譯名後將自動局部重檢相關段落：</div>
             ${unresolvedConflicts.map(c => {
                 const optsHtml = (c.options || []).map(o => (
                     `<button type="button" class="btn btn-secondary btn-sm" onclick="resolveAssistantNameConflict('${escapeHtml(c.term)}', '${escapeHtml(o.name)}')">定案「${escapeHtml(o.name)}」(${o.count}處) 並重檢</button>`
                 )).join('');
                 return `<div class="assistant-fullrev-conflict-row"><span><strong>${escapeHtml(c.term)}</strong></span><div style="display:flex;gap:6px;flex-wrap:wrap;">${optsHtml}</div></div>`;
             }).join('')}
           </div>`
        : '';

    resEl.innerHTML = `
        ${conflictBanner}
        <div class="assistant-fullrev-filterbar">
            <div style="display:flex;gap:6px;flex-wrap:wrap;">${statusPills}</div>
            ${bulkActions}
        </div>
        <div class="assistant-fullrev-filterbar">
            <div style="display:flex;gap:6px;flex-wrap:wrap;">${issuePills}</div>
        </div>
        ${cardsHtml}
    `;
}
