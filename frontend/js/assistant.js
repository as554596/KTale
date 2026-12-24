// ==================== AI 閱讀・角色關係與改名討論助手 ====================

const ASSISTANT_GUEST_STORAGE_KEY = 'ktale_assistant_sessions_v1';

const _assistantState = {
    selectedProjectIds: [],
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

function _assistantGetVolumeList() {
    const projects = Array.isArray(state.projects) ? state.projects : [];
    return projects.slice().sort((a, b) => {
        const sa = String(a.series_id || '');
        const sb = String(b.series_id || '');
        if (sa !== sb) return sa.localeCompare(sb);
        const va = Number(a.volume_number || 0);
        const vb = Number(b.volume_number || 0);
        if (va !== vb) return va - vb;
        return String(b.updated_at || '').localeCompare(String(a.updated_at || ''));
    });
}

function renderAssistantWorkspace(skipHistoryFetch = false) {
    const pickerEl = document.getElementById('assistantScopePicker');
    if (!pickerEl) return;

    const projects = _assistantGetVolumeList();
    if (projects.length === 0) {
        _assistantState.selectedProjectIds = [];
        const countBadge = document.getElementById('assistantSelectedVolBadge');
        if (countBadge) countBadge.textContent = '已選 0 卷';
        _renderAssistantHistoryBar();
        pickerEl.innerHTML = '<div style="font-size:13px;color:var(--text-muted);padding:8px 0;">目前尚無已保存專案。請先上傳或登入以載入您的書籍與合集。</div>';
        return;
    }

    // Default selection if empty: current project or first completed series/project
    const validIds = new Set(projects.map(p => p.id));
    _assistantState.selectedProjectIds = _assistantState.selectedProjectIds.filter(id => validIds.has(id));
    if (_assistantState.selectedProjectIds.length === 0) {
        const curId = state.currentProjectId;
        const curProj = projects.find(p => p.id === curId) || projects[0];
        if (curProj && curProj.series_id) {
            _assistantState.selectedProjectIds = projects
                .filter(p => p.series_id === curProj.series_id)
                .map(p => p.id);
        } else if (curProj) {
            _assistantState.selectedProjectIds = [curProj.id];
        }
    }

    // Group by series + standalone
    const seriesGroups = new Map();
    const standalone = [];
    projects.forEach(p => {
        if (p.series_id) {
            if (!seriesGroups.has(p.series_id)) {
                seriesGroups.set(p.series_id, {
                    series_id: p.series_id,
                    title: p.series_name || p.title || '未命名合集',
                    vols: [],
                });
            }
            seriesGroups.get(p.series_id).vols.push(p);
        } else {
            standalone.push(p);
        }
    });

    const selectedSet = new Set(_assistantState.selectedProjectIds);
    const parts = [];

    seriesGroups.forEach(grp => {
        const volIds = grp.vols.map(v => v.id);
        const allChecked = volIds.every(id => selectedSet.has(id));
        const pills = grp.vols.map(v => {
            const checked = selectedSet.has(v.id);
            const label = v.volume_number ? `第${v.volume_number}卷` : _cleanDisplayProjectTitle(v.original_filename || v.filename);
            return `
                <label class="assistant-vol-pill ${checked ? 'checked' : ''}">
                    <input type="checkbox" value="${escapeHtml(v.id)}" ${checked ? 'checked' : ''} onchange="onAssistantToggleProject('${escapeHtml(v.id)}', this.checked)">
                    <span>${escapeHtml(label)}</span>
                </label>
            `;
        }).join('');
        parts.push(`
            <div class="assistant-scope-group">
                <div class="assistant-scope-group-head">
                    <span class="assistant-scope-title">${escapeHtml(_cleanDisplayProjectTitle(grp.title))}（${grp.vols.length} 卷）</span>
                    <button type="button" class="btn btn-secondary btn-sm" onclick="onAssistantSelectSeries('${escapeHtml(grp.series_id)}', ${!allChecked})">${allChecked ? '取消整組' : '全選整組'}</button>
                </div>
                <div class="assistant-vol-pills">${pills}</div>
            </div>
        `);
    });

    if (standalone.length > 0) {
        const pills = standalone.map(p => {
            const checked = selectedSet.has(p.id);
            const label = _cleanDisplayProjectTitle(p.original_filename || p.title || p.filename);
            return `
                <label class="assistant-vol-pill ${checked ? 'checked' : ''}">
                    <input type="checkbox" value="${escapeHtml(p.id)}" ${checked ? 'checked' : ''} onchange="onAssistantToggleProject('${escapeHtml(p.id)}', this.checked)">
                    <span>${escapeHtml(label)}</span>
                </label>
            `;
        }).join('');
        parts.push(`
            <div class="assistant-scope-group">
                <div class="assistant-scope-group-head">
                    <span class="assistant-scope-title">單卷書籍</span>
                </div>
                <div class="assistant-vol-pills">${pills}</div>
            </div>
        `);
    }

    pickerEl.innerHTML = parts.join('');
    const countBadge = document.getElementById('assistantSelectedVolBadge');
    if (countBadge) {
        countBadge.textContent = `已選 ${_assistantState.selectedProjectIds.length} 卷`;
    }
    _renderAssistantHistoryBar();
    if (!skipHistoryFetch) {
        refreshAssistantHistory(true);
    }
}

function onAssistantToggleProject(pid, checked) {
    const prevScope = _assistantScopeKey(_assistantState.selectedProjectIds);
    const set = new Set(_assistantState.selectedProjectIds);
    if (checked) set.add(pid);
    else set.delete(pid);
    _assistantState.selectedProjectIds = Array.from(set);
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

function onAssistantSelectSeries(seriesId, selectAll) {
    const prevScope = _assistantScopeKey(_assistantState.selectedProjectIds);
    const vols = _assistantGetVolumeList().filter(p => p.series_id === seriesId);
    const set = new Set(_assistantState.selectedProjectIds);
    vols.forEach(v => {
        if (selectAll) set.add(v.id);
        else set.delete(v.id);
    });
    _assistantState.selectedProjectIds = Array.from(set);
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

function openSeriesInAssistant(seriesId) {
    const vols = _assistantGetVolumeList().filter(p => p.series_id === seriesId);
    if (vols.length > 0) {
        _assistantState.selectedProjectIds = vols.map(v => v.id);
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

function _assistantGetLlmPayload() {
    const settings = loadSettings();
    const role = (getStageSessionKey('review') || document.getElementById('reviewApiConfigSelect')?.value) ? 'review' : 'translate';
    const inlineKey = getStageSessionKey(role) || getStageSessionKey('review') || getStageSessionKey('translate');
    const apiConfigId = inlineKey
        ? ''
        : (document.getElementById(`${role}ApiConfigSelect`)?.value || document.getElementById('reviewApiConfigSelect')?.value || document.getElementById('translateApiConfigSelect')?.value || '');
    const baseUrl = document.getElementById(`${role}ApiUrl`)?.value.trim() || settings.review_api_url || settings.translate_api_url || 'https://api.deepseek.com';
    const apiModel = document.getElementById(`${role}ApiModel`)?.value.trim() || settings.review_api_model || settings.translate_api_model || 'deepseek-chat';
    return {
        role,
        api_config_id: apiConfigId || undefined,
        base_url: baseUrl,
        model: apiModel,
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

function _renderRelationsGraph(relations) {
    const container = document.getElementById('assistantRelationsPanel');
    if (!container) return;
    if (!Array.isArray(relations) || relations.length === 0) {
        container.innerHTML = '<div class="assistant-sub-empty">尚無角色關係圖資料，點擊「整理角色關係圖」即可生成。</div>';
        return;
    }

    // Build deterministic SVG radial graph using KTale warm editorial palette (NO blue)
    const nodes = [];
    const seen = new Set();
    relations.forEach(r => {
        if (r.from && !seen.has(r.from)) { seen.add(r.from); nodes.push(r.from); }
        if (r.to && !seen.has(r.to)) { seen.add(r.to); nodes.push(r.to); }
    });
    const maxNodes = nodes.slice(0, 14);
    const width = 760;
    const height = maxNodes.length > 8 ? 420 : 370;
    const cx = width / 2;
    const cy = height / 2;
    const rx = 265;
    const ry = maxNodes.length > 8 ? 148 : 126;
    const pos = {};
    const nodeBoxes = [];
    maxNodes.forEach((name, idx) => {
        const angle = (2 * Math.PI * idx) / Math.max(1, maxNodes.length) - Math.PI / 2;
        const label = String(name).length > 12 ? String(name).slice(0, 11) + '…' : String(name);
        const boxW = Math.max(76, Math.round(_assistantMeasureTextPx(label, 12.5, 7.5) + 22));
        const x = Math.round(cx + rx * Math.cos(angle));
        const y = Math.round(cy + ry * Math.sin(angle));
        pos[name] = { x, y, boxW, boxH: 32, label, full: String(name) };
        nodeBoxes.push({ x1: x - boxW / 2 - 4, y1: y - 20, x2: x + boxW / 2 + 4, y2: y + 20 });
    });

    const _overlaps = (boxA, boxB) => !(boxA.x2 < boxB.x1 || boxA.x1 > boxB.x2 || boxA.y2 < boxB.y1 || boxA.y1 > boxB.y2);
    const placedLabels = [];
    const linesSvgParts = [];
    const edgeLabelsSvgParts = [];

    relations.forEach(r => {
        const p1 = pos[r.from];
        const p2 = pos[r.to];
        if (!p1 || !p2) return;
        linesSvgParts.push(`<line x1="${p1.x}" y1="${p1.y}" x2="${p2.x}" y2="${p2.y}" stroke="#C9BFA9" stroke-width="1.6" />`);

        const rawRel = String(r.relation || '').trim();
        if (!rawRel) return;
        const relLabel = rawRel.length > 14 ? rawRel.slice(0, 13) + '…' : rawRel;
        const pillW = Math.max(58, Math.round(_assistantMeasureTextPx(relLabel, 11.2, 6.8) + 20));
        const pillH = 22;
        const mx = Math.round((p1.x + p2.x) / 2);
        const baseMy = Math.round((p1.y + p2.y) / 2);

        // Nudge edge pill vertically if it collides with node boxes or earlier edge labels
        let bestY = baseMy;
        const offsets = [0, -26, 26, -52, 52, -78, 78];
        for (const dy of offsets) {
            const cyCand = Math.max(18, Math.min(height - 18, baseMy + dy));
            const candBox = {
                x1: mx - pillW / 2 - 3,
                y1: cyCand - pillH / 2 - 3,
                x2: mx + pillW / 2 + 3,
                y2: cyCand + pillH / 2 + 3,
            };
            const hitsNode = nodeBoxes.some(nb => _overlaps(candBox, nb));
            const hitsLabel = placedLabels.some(lb => _overlaps(candBox, lb));
            if (!hitsNode && !hitsLabel) {
                bestY = cyCand;
                placedLabels.push(candBox);
                break;
            }
        }
        if (!placedLabels.some(lb => Math.abs((lb.y1 + lb.y2) / 2 - bestY) < 2 && Math.abs((lb.x1 + lb.x2) / 2 - mx) < 2)) {
            placedLabels.push({
                x1: mx - pillW / 2 - 3,
                y1: bestY - pillH / 2 - 3,
                x2: mx + pillW / 2 + 3,
                y2: bestY + pillH / 2 + 3,
            });
        }

        edgeLabelsSvgParts.push(`
            <g>
                <title>${escapeHtml(rawRel)}</title>
                <rect x="${mx - pillW / 2}" y="${bestY - pillH / 2}" width="${pillW}" height="${pillH}" rx="4" fill="#FFFDF9" stroke="#DDD6CA" />
                <text x="${mx}" y="${bestY + 4}" text-anchor="middle" font-size="11" fill="#635D54">${escapeHtml(relLabel)}</text>
            </g>
        `);
    });

    const nodesSvg = maxNodes.map((name, idx) => {
        const p = pos[name];
        const isPrimary = idx === 0;
        const fill = isPrimary ? '#2F5241' : '#EFE6D8';
        const textFill = isPrimary ? '#FFFDF9' : '#1F1D1A';
        const stroke = isPrimary ? '#244133' : '#C9BFA9';
        return `
            <g>
                <title>${escapeHtml(p.full)}</title>
                <rect x="${p.x - p.boxW / 2}" y="${p.y - p.boxH / 2}" width="${p.boxW}" height="${p.boxH}" rx="6" fill="${fill}" stroke="${stroke}" stroke-width="1.4" />
                <text x="${p.x}" y="${p.y + 4}" text-anchor="middle" font-size="12" font-weight="600" fill="${textFill}">${escapeHtml(p.label)}</text>
            </g>
        `;
    }).join('');

    const edgesSvg = linesSvgParts.join('') + edgeLabelsSvgParts.join('');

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
            <svg viewBox="0 0 ${width} ${height}" class="assistant-rel-svg" role="img" aria-label="角色關係圖">
                ${edgesSvg}
                ${nodesSvg}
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

    const cards = proposals.map((p, idx) => `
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
                <button type="button" class="btn btn-primary btn-sm" onclick="applyAssistantProposal(${idx}, { glossary: true, replace: true })">套用術語表 + 批量替換全文 (0 Token)</button>
            </div>
            <div class="assistant-proposal-status ${p._applied_msg ? 'applied' : ''}" id="assistantProposalStatus_${idx}">${p._applied_msg ? escapeHtml('✓ ' + p._applied_msg) : ''}</div>
        </div>
    `).join('');

    container.innerHTML = hintBanner + cards;
}

async function sendAssistantPrompt(mode = 'chat', presetText = '') {
    if (_assistantState.busy) return;
    if (_assistantState.selectedProjectIds.length === 0) {
        showToast('請先勾選至少一本書或合集分卷');
        return;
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
