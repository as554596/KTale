// ==================== 無損合併 EPUB ====================

const _epubMergeState = {
    items: [], // { uid, type: 'file'|'project', name, size, file?, projectId? }
    coverFile: null,
    dragUid: null,
    isMerging: false,
};

function _isCompletedMergeableProject(p) {
    if (!p) return false;
    const ftype = String(p.file_type || '').toLowerCase();
    return (ftype === 'epub' || ftype === 'txt') && (p.status === 'completed' || Boolean(p.meta && p.meta.result_file));
}

function _isCompletedEpubProject(p) {
    return _isCompletedMergeableProject(p);
}

function _loadVolumesIntoEpubMerger(vols, suggestedTitle, autoRun = false) {
    const sorted = [...vols].sort((a, b) => {
        const va = Number((a.meta && a.meta.volume_index) || 0);
        const vb = Number((b.meta && b.meta.volume_index) || 0);
        if (va && vb && va !== vb) return va - vb;
        return _epubVolumeSortCompare(a.original_filename || a.filename, b.original_filename || b.filename);
    });
    _epubMergeState.items = sorted.map(v => ({
        uid: `p_${v.id}_${Math.random().toString(36).slice(2, 6)}`,
        type: 'project',
        name: v.original_filename || v.filename || v.id,
        fileType: v.file_type || '',
        size: 0,
        projectId: v.id,
    }));
    const titleInput = document.getElementById('epubMergeTitleInput');
    if (titleInput && !titleInput.dataset.userEdited) {
        titleInput.value = _stripVolumeSuffixForBase(suggestedTitle) || suggestedTitle || '';
    }
    _setEpubMergeStatus('');
    _renderEpubMergeQueue();
    if (autoRun) {
        return runEpubMerge();
    } else {
        navigateTo('toc-editor');
        switchEpubToolsSubTab('merge');
        const card = document.getElementById('epubMergeCard');
        if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
}

function _refreshEpubMergeProjectSelect() {
    _refreshBatchReplaceProjectSelect();
    if (typeof _refreshQuoteRestoreProjectSelect === 'function') {
        _refreshQuoteRestoreProjectSelect();
    }
    if (typeof _refreshTocSourceProjectSelect === 'function') {
        _refreshTocSourceProjectSelect();
    }
    const sel = document.getElementById('epubMergeProjectSelect');
    if (!sel) return;
    const prev = sel.value;
    const entries = _groupProjectsIntoDisplayEntries(state.projects || []);
    const seriesOpts = [];
    const singleOpts = [];

    entries.forEach(entry => {
        if (entry.kind === 'series') {
            const epubs = entry.volumes.filter(_isCompletedEpubProject);
            if (epubs.length >= 2) {
                seriesOpts.push(
                    `<option value="series:${escapeHtml(entry.seriesId)}">【整個合集】${escapeHtml(_cleanDisplayProjectTitle(entry.title))}（共 ${epubs.length} 卷）</option>`
                );
            } else if (epubs.length === 1) {
                const p = epubs[0];
                const label = _cleanDisplayProjectTitle(p.original_filename || p.filename || p.id);
                singleOpts.push(`<option value="project:${escapeHtml(p.id)}">${escapeHtml(label)}</option>`);
            }
        } else if (_isCompletedEpubProject(entry.project)) {
            const p = entry.project;
            const label = _cleanDisplayProjectTitle(p.original_filename || p.filename || p.id);
            singleOpts.push(`<option value="project:${escapeHtml(p.id)}">${escapeHtml(label)}</option>`);
        }
    });

    let html = '<option value="">選擇已完成的 EPUB 合集或單卷加入書單...</option>';
    if (seriesOpts.length) {
        html += `<optgroup label="合集專案（一次加入全部卷）">${seriesOpts.join('')}</optgroup>`;
    }
    if (singleOpts.length) {
        html += `<optgroup label="單卷 EPUB">${singleOpts.join('')}</optgroup>`;
    }
    sel.innerHTML = html;
    if (prev && sel.querySelector(`option[value="${CSS.escape(prev)}"]`)) {
        sel.value = prev;
    } else {
        sel.value = '';
    }
}

function _setEpubMergeStatus(msg, variant = '') {
    const el = document.getElementById('epubMergeStatus');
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

const _txtRegexState = {
    previewToken: '',
    lastSignature: '',
    presets: [],
    selectedPresetId: 'auto',
    activePreview: null,
    busy: false,
    debounceTimer: null,
};

function _isTxtMergeItem(item) {
    if (!item) return false;
    if (String(item.fileType || '').toLowerCase() === 'txt') return true;
    return /\.txt$/i.test(String(item.name || ''));
}

function _getTxtQueueSignature() {
    return (_epubMergeState.items || [])
        .filter(_isTxtMergeItem)
        .map(it => `${it.uid}:${it.name}`)
        .join('|');
}

function _renderEpubMergeQueue() {
    const wrap = document.getElementById('epubMergeQueueWrap');
    const list = document.getElementById('epubMergeQueueList');
    const countEl = document.getElementById('epubMergeQueueCount');
    const clearBtn = document.getElementById('btnClearEpubMergeQueue');
    const mergeBtn = document.getElementById('btnStartEpubMerge');
    const txtSec = document.getElementById('epubMergeTxtRegexSection');
    const items = _epubMergeState.items;
    const hasTxt = items.some(_isTxtMergeItem);
    const allTxt = items.length > 0 && items.every(_isTxtMergeItem);

    if (countEl) countEl.textContent = `已選 ${items.length} 本${allTxt ? ' TXT' : (hasTxt ? ' 書籍' : ' EPUB')}`;
    if (wrap) wrap.classList.toggle('hidden', items.length === 0);
    if (clearBtn) clearBtn.classList.toggle('hidden', items.length === 0);
    if (mergeBtn) {
        const canSubmit = items.length >= 2 || (items.length === 1 && hasTxt);
        mergeBtn.disabled = _epubMergeState.isMerging || !canSubmit;
        mergeBtn.textContent = (allTxt && items.length === 1)
            ? '轉為並下載 EPUB'
            : (allTxt ? '多卷 TXT 合併轉為 EPUB' : '合併並下載 EPUB');
    }

    const titleInput = document.getElementById('epubMergeTitleInput');
    if (titleInput && items.length === 0) {
        delete titleInput.dataset.userEdited;
        titleInput.value = '';
    } else if (titleInput && !titleInput.dataset.userEdited && !titleInput.value.trim() && items.length > 0) {
        const firstClean = _stripVolumeSuffixForBase(items[0].name);
        if (firstClean) titleInput.value = firstClean;
    }

    if (list) {
        list.innerHTML = items.map((item, idx) => {
            const uid = escapeHtml(item.uid);
            const isTxt = _isTxtMergeItem(item);
            const tag = item.type === 'project'
                ? (isTxt ? '已保存 TXT' : '已保存 EPUB')
                : (isTxt ? '本地 TXT' : '本地 EPUB');
            const sizeLabel = item.size > 0 ? ` (${formatFileSize(item.size)})` : '';
            const cleanItemName = _cleanDisplayProjectTitle(item.name);
            return `
                <div class="epub-merge-item"
                     draggable="${!_epubMergeState.isMerging}"
                     data-uid="${uid}"
                     ondragstart="_onEpubMergeDragStart(event, '${uid}')"
                     ondragover="_onEpubMergeDragOver(event)"
                     ondrop="_onEpubMergeDrop(event, '${uid}')"
                     ondragend="_onEpubMergeDragEnd()">
                    <div class="epub-merge-item-left">
                        <span class="epub-merge-drag-handle" title="拖拽排序">::</span>
                        <span class="epub-merge-index">#${idx + 1}</span>
                        <span class="epub-merge-name" title="${escapeHtml(item.name)}">${escapeHtml(cleanItemName)}${escapeHtml(sizeLabel)}</span>
                        <span class="epub-merge-tag">${tag}</span>
                    </div>
                    <div class="epub-merge-actions">
                        <button type="button" class="btn btn-secondary btn-sm" onclick="moveEpubMergeItem('${uid}', -1)" ${idx === 0 || _epubMergeState.isMerging ? 'disabled' : ''} title="上移">↑</button>
                        <button type="button" class="btn btn-secondary btn-sm" onclick="moveEpubMergeItem('${uid}', 1)" ${idx === items.length - 1 || _epubMergeState.isMerging ? 'disabled' : ''} title="下移">↓</button>
                        <button type="button" class="btn btn-danger-outline btn-sm" onclick="removeEpubMergeItem('${uid}')" ${_epubMergeState.isMerging ? 'disabled' : ''} title="移除">×</button>
                    </div>
                </div>
            `;
        }).join('');
    }

    if (txtSec) {
        txtSec.classList.toggle('hidden', !hasTxt);
        const sig = _getTxtQueueSignature();
        if (!hasTxt) {
            _txtRegexState.previewToken = '';
            _txtRegexState.lastSignature = '';
        } else if (sig !== _txtRegexState.lastSignature) {
            _txtRegexState.previewToken = '';
            _txtRegexState.lastSignature = sig;
            clearTimeout(_txtRegexState.debounceTimer);
            _txtRegexState.debounceTimer = setTimeout(() => {
                scanTxtRegexPresets(true);
            }, 180);
        }
    }
}

function _addLocalEpubFilesToMerge(fileList) {
    const incoming = Array.from(fileList || []).filter(f => f && /\.(epub|txt)$/i.test(f.name));
    if (!incoming.length) {
        showToast('請選擇 .epub 或 .txt 格式的檔案');
        return;
    }
    incoming.sort((a, b) => _epubVolumeSortCompare(a.name, b.name));
    for (const file of incoming) {
        _epubMergeState.items.push({
            uid: `f_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
            type: 'file',
            name: file.name,
            size: file.size || 0,
            file,
        });
    }
    const titleInput = document.getElementById('epubMergeTitleInput');
    if (titleInput && !titleInput.dataset.userEdited && !titleInput.value.trim() && _epubMergeState.items.length >= 2) {
        const firstClean = _stripVolumeSuffixForBase(_epubMergeState.items[0].name);
        if (firstClean) titleInput.value = firstClean;
    }
    _setEpubMergeStatus('');
    _renderEpubMergeQueue();
}

function handleEpubMergeFileSelect(event) {
    const files = event && event.target && event.target.files;
    if (files && files.length) {
        _addLocalEpubFilesToMerge(files);
        event.target.value = '';
    }
}

function handleEpubMergeDrop(event) {
    event.preventDefault();
    const zone = document.getElementById('epubMergeDropzone');
    if (zone) zone.classList.remove('dragover');
    if (event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files.length) {
        _addLocalEpubFilesToMerge(event.dataTransfer.files);
    }
}

function addSavedProjectToEpubMerger() {
    const sel = document.getElementById('epubMergeProjectSelect');
    const rawVal = sel ? sel.value : '';
    if (!rawVal) {
        showToast('請先選擇一個已完成的 EPUB 合集或單卷');
        return;
    }
    if (rawVal.startsWith('series:')) {
        const sid = rawVal.slice('series:'.length);
        loadSeriesIntoEpubMerger(sid, false);
        return;
    }
    const pid = rawVal.startsWith('project:') ? rawVal.slice('project:'.length) : rawVal;
    if (_epubMergeState.items.some(it => it.type === 'project' && it.projectId === pid)) {
        showToast('此專案已在待合併書單中');
        return;
    }
    const proj = (state.projects || []).find(p => p.id === pid);
    const label = (proj && (proj.original_filename || proj.filename)) || pid;
    _epubMergeState.items.push({
        uid: `p_${pid}_${Math.random().toString(36).slice(2, 6)}`,
        type: 'project',
        name: label,
        fileType: (proj && proj.file_type) || '',
        size: 0,
        projectId: pid,
    });
    _setEpubMergeStatus('');
    _renderEpubMergeQueue();
}

function mergeSelectedProjectsToEpub() {
    const selectedIds = new Set(state.selectedProjectIdsToGroup || []);
    const picked = (state.projects || []).filter(p => selectedIds.has(p.id) && _isCompletedEpubProject(p));
    if (picked.length < 2) {
        showToast('請至少勾選 2 本已完成的 EPUB 單卷');
        return;
    }
    const titleInput = document.getElementById('mergeSeriesTitleInput');
    const suggested = (titleInput && titleInput.value.trim()) || _deriveSeriesTitle(picked.map(p => p.filename), picked.length);
    _loadVolumesIntoEpubMerger(picked, suggested, true);
}

function loadSeriesIntoEpubMerger(seriesId, autoRun = true) {
    const entry = _getSeriesEntry(seriesId);
    if (!entry) return;
    const epubVols = entry.volumes.filter(_isCompletedEpubProject);
    if (epubVols.length < 2) {
        showToast('合集中至少需要 2 本已完成的 EPUB');
        return;
    }
    const titleInput = document.getElementById('epubMergeTitleInput');
    if (titleInput) delete titleInput.dataset.userEdited;
    const authorInput = document.getElementById('epubMergeAuthorInput');
    const savedAuthor = epubVols.map(v => (v.meta && v.meta.author) || '').find(Boolean) || '';
    if (authorInput) authorInput.value = savedAuthor;
    return _loadVolumesIntoEpubMerger(epubVols, entry.title || '', autoRun);
}

function moveEpubMergeItem(uid, delta) {
    const idx = _epubMergeState.items.findIndex(it => it.uid === uid);
    const nextIdx = idx + delta;
    if (idx < 0 || nextIdx < 0 || nextIdx >= _epubMergeState.items.length) return;
    const [moved] = _epubMergeState.items.splice(idx, 1);
    _epubMergeState.items.splice(nextIdx, 0, moved);
    _renderEpubMergeQueue();
}

function removeEpubMergeItem(uid) {
    _epubMergeState.items = _epubMergeState.items.filter(it => it.uid !== uid);
    _renderEpubMergeQueue();
}

function clearEpubMergeQueue() {
    _epubMergeState.items = [];
    const titleInput = document.getElementById('epubMergeTitleInput');
    if (titleInput) {
        delete titleInput.dataset.userEdited;
        titleInput.value = '';
    }
    const authorInput = document.getElementById('epubMergeAuthorInput');
    if (authorInput) authorInput.value = '';
    _setEpubMergeStatus('');
    _renderEpubMergeQueue();
}

function _onEpubMergeDragStart(event, uid) {
    _epubMergeState.dragUid = uid;
    if (event.dataTransfer) {
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', uid);
    }
    const row = event.currentTarget;
    if (row) row.classList.add('dragging');
}

function _onEpubMergeDragOver(event) {
    if (!_epubMergeState.dragUid || _epubMergeState.isMerging) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
}

function _onEpubMergeDrop(event, targetUid) {
    event.preventDefault();
    const srcUid = _epubMergeState.dragUid;
    _epubMergeState.dragUid = null;
    if (!srcUid || srcUid === targetUid) return;
    const srcIdx = _epubMergeState.items.findIndex(it => it.uid === srcUid);
    const tgtIdx = _epubMergeState.items.findIndex(it => it.uid === targetUid);
    if (srcIdx < 0 || tgtIdx < 0) return;
    const rect = event.currentTarget.getBoundingClientRect();
    const insertAfter = event.clientY > rect.top + rect.height / 2;
    const [moved] = _epubMergeState.items.splice(srcIdx, 1);
    const adjusted = srcIdx < tgtIdx ? tgtIdx - 1 : tgtIdx;
    _epubMergeState.items.splice(adjusted + (insertAfter ? 1 : 0), 0, moved);
    _renderEpubMergeQueue();
}

function _onEpubMergeDragEnd() {
    _epubMergeState.dragUid = null;
    document.querySelectorAll('.epub-merge-item.dragging').forEach(el => el.classList.remove('dragging'));
}

function handleEpubMergeCoverChange(event) {
    const file = event && event.target && event.target.files && event.target.files[0];
    if (!file) return;
    _epubMergeState.coverFile = file;
    _coverState.merge = { file, url: '', palette: '' };
    const urlInput = document.getElementById('epubMergeCoverUrlInput');
    if (urlInput) urlInput.value = '';
    const nameEl = document.getElementById('epubMergeCoverName');
    const clearBtn = document.getElementById('btnClearEpubMergeCover');
    if (nameEl) nameEl.textContent = file.name;
    if (clearBtn) clearBtn.classList.remove('hidden');
}

function clearEpubMergeCover() {
    _epubMergeState.coverFile = null;
    _coverState.merge = { file: null, url: '', palette: '' };
    const input = document.getElementById('epubMergeCoverInput');
    const urlInput = document.getElementById('epubMergeCoverUrlInput');
    const nameEl = document.getElementById('epubMergeCoverName');
    const clearBtn = document.getElementById('btnClearEpubMergeCover');
    const candBox = document.getElementById('mergeCoverCandidates');
    if (input) input.value = '';
    if (urlInput) urlInput.value = '';
    if (nameEl) nameEl.textContent = '未選擇自訂封面（將沿用首卷或自動生成純文字封面）';
    if (clearBtn) clearBtn.classList.add('hidden');
    if (candBox) candBox.classList.add('hidden');
}

function _getEffectiveTxtChapterRegex() {
    const rawInput = (document.getElementById('txtChapterRegexInput')?.value || '').trim();
    if (rawInput) return rawInput;
    if (_txtRegexState.selectedPresetId && _txtRegexState.selectedPresetId !== 'auto') {
        return _txtRegexState.selectedPresetId;
    }
    return '';
}

function _buildTxtQueueRequestBody(extraFields = {}) {
    const useToken = Boolean(_txtRegexState.previewToken && _txtRegexState.lastSignature === _getTxtQueueSignature());
    if (useToken) {
        return {
            isForm: false,
            body: JSON.stringify({ preview_token: _txtRegexState.previewToken, ...extraFields }),
            headers: { 'Content-Type': 'application/json' },
        };
    }
    const fd = new FormData();
    const specs = [];
    let fileIdx = 0;
    for (const item of _epubMergeState.items) {
        if (!_isTxtMergeItem(item)) continue;
        if (item.type === 'file' && item.file) {
            fd.append('files', item.file, item.name);
            specs.push({ type: 'file', file_index: fileIdx });
            fileIdx += 1;
        } else if (item.type === 'project' && item.projectId) {
            specs.push({ type: 'project', id: item.projectId });
        }
    }
    fd.append('items', JSON.stringify(specs));
    Object.entries(extraFields).forEach(([k, v]) => {
        if (v !== undefined && v !== null) fd.append(k, String(v));
    });
    return { isForm: true, body: fd, headers: {} };
}

function _setTxtRegexStatus(msg, variant = '') {
    const el = document.getElementById('txtRegexStatusBar');
    if (!el) return;
    if (!msg) {
        el.className = 'alert hidden';
        el.textContent = '';
        return;
    }
    el.className = variant === 'error'
        ? 'alert alert-error'
        : (variant === 'success' ? 'alert alert-success' : 'alert alert-info');
    el.textContent = msg;
}

const TXT_REGEX_MAX_TOKENS_PREF_KEY = 'ktale_txt_regex_ai_max_tokens';
let _txtRegexPrefsLoaded = false;

function _getTxtRegexAiMaxTokens() {
    const el = document.getElementById('txtRegexAiMaxTokens');
    if (el && !_txtRegexPrefsLoaded) {
        _txtRegexPrefsLoaded = true;
        try {
            const saved = parseInt(localStorage.getItem(TXT_REGEX_MAX_TOKENS_PREF_KEY) || '', 10);
            if (Number.isFinite(saved) && saved >= 256 && saved <= 32768) {
                el.value = String(saved);
            }
        } catch (_) { /* ignore */ }
    }
    const raw = parseInt(el?.value || '10000', 10);
    const clamped = Number.isFinite(raw) ? Math.max(256, Math.min(32768, raw)) : 10000;
    if (el && String(el.value) !== String(clamped)) el.value = String(clamped);
    return clamped;
}

function saveTxtRegexAiPrefs() {
    _txtRegexPrefsLoaded = true;
    const val = _getTxtRegexAiMaxTokens();
    try {
        localStorage.setItem(TXT_REGEX_MAX_TOKENS_PREF_KEY, String(val));
    } catch (_) { /* ignore */ }
}

function _renderTxtRegexPresets() {
    _getTxtRegexAiMaxTokens();
    const grid = document.getElementById('txtRegexPresetGrid');
    if (!grid) return;
    const presets = _txtRegexState.presets || [];
    if (!presets.length) {
        grid.innerHTML = '<div style="font-size:12px;color:var(--text-muted);">正在分析 TXT 章節格式...</div>';
        return;
    }
    const curInput = (document.getElementById('txtChapterRegexInput')?.value || '').trim();
    grid.innerHTML = presets.map(p => {
        const isActive = (!curInput && _txtRegexState.selectedPresetId === p.id) || (curInput && curInput === p.pattern);
        const hits = Number(p.matched_count || 0);
        return `
            <button type="button" class="txt-regex-preset-btn${isActive ? ' active' : ''}" onclick="selectTxtRegexPreset('${escapeHtml(p.id)}')">
                <div class="txt-regex-preset-top">
                    <span class="txt-regex-preset-name">${escapeHtml(p.label)}</span>
                    <span class="txt-regex-hit${hits > 0 ? ' has-hits' : ''}">${hits} 章</span>
                </div>
                <div class="txt-regex-preset-ex" title="${escapeHtml(p.pattern)}">${escapeHtml(p.example)}</div>
            </button>
        `;
    }).join('');
}

function _renderTxtRegexPreview(preview) {
    const box = document.getElementById('txtRegexPreviewBox');
    const sumEl = document.getElementById('txtRegexPreviewSummary');
    const listEl = document.getElementById('txtRegexChaptersPreview');
    if (!box || !sumEl || !listEl) return;
    if (!preview) {
        box.classList.add('hidden');
        return;
    }
    if (!preview.valid) {
        box.classList.add('hidden');
        _setTxtRegexStatus(preview.error || '正則表達式語法無效', 'error');
        return;
    }

    const vols = Array.isArray(preview.volumes) ? preview.volumes : [];
    const chs = Array.isArray(preview.chapters) ? preview.chapters : [];
    const matchedCount = Number(preview.matched_count || 0);
    const totalCh = Number(preview.total_chapters || 0);
    const volBadges = vols.length > 1
        ? vols.map(v => `<span class="badge" style="font-size:11px;padding:2px 6px;">${escapeHtml(v.label)}：${v.matched_count} 標題 / ${v.chapter_count} 章</span>`).join('')
        : '';

    sumEl.innerHTML = `
        <span>${matchedCount > 0
            ? `識別成功：共匹配 ${matchedCount} 個章節標題（將生成 ${totalCh} 章）`
            : `未匹配到標題（將自動按段落切成 ${totalCh} 部分）`
        }${preview.truncated ? ` · 以下顯示前 ${chs.length} 章` : ''}</span>
        <span style="display:flex;gap:4px;flex-wrap:wrap;">${volBadges}</span>
    `;
    listEl.innerHTML = chs.map((ch, idx) => `
        <div class="txt-regex-chapter-item">
            <span class="txt-regex-chapter-item-main" title="${escapeHtml(ch.preview || '')}">
                <strong>#${idx + 1}</strong>${vols.length > 1 ? ` · <span style="color:var(--text-muted);">${escapeHtml(ch.volume || '')}</span>` : ''} · ${escapeHtml(ch.title)}
            </span>
            <span class="txt-regex-chapter-item-meta">${ch.paragraph_count || 0} 段</span>
        </div>
    `).join('');
    box.classList.remove('hidden');
}

async function scanTxtRegexPresets(forceRefresh = false) {
    const hasTxt = (_epubMergeState.items || []).some(_isTxtMergeItem);
    if (!hasTxt || _txtRegexState.busy) return;
    if (forceRefresh) _txtRegexState.previewToken = '';
    const customRegex = _getEffectiveTxtChapterRegex();
    _txtRegexState.busy = true;
    const scanBtn = document.getElementById('btnScanTxtRegex');
    if (scanBtn) scanBtn.disabled = true;

    try {
        const req = _buildTxtQueueRequestBody({ custom_regex: customRegex });
        const resp = await apiFetch('/api/epub/txt-regex-preview', {
            method: 'POST',
            headers: req.headers,
            body: req.body,
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || 'TXT 章節識別失敗');
        }
        if (data.preview_token) _txtRegexState.previewToken = data.preview_token;
        _txtRegexState.presets = data.presets || [];
        _txtRegexState.activePreview = data.active_preview || null;
        _renderTxtRegexPresets();
        _renderTxtRegexPreview(_txtRegexState.activePreview);
        if (_txtRegexState.activePreview && _txtRegexState.activePreview.valid) {
            _setTxtRegexStatus('');
        }
    } catch (err) {
        _setTxtRegexStatus(err.message || '掃描失敗', 'error');
    } finally {
        _txtRegexState.busy = false;
        if (scanBtn) scanBtn.disabled = false;
    }
}

async function selectTxtRegexPreset(presetId) {
    const preset = (_txtRegexState.presets || []).find(p => p.id === presetId);
    _txtRegexState.selectedPresetId = presetId || 'auto';
    const input = document.getElementById('txtChapterRegexInput');
    if (input) {
        input.value = (presetId === 'auto' || !preset) ? '' : preset.pattern;
    }
    _renderTxtRegexPresets();
    await previewCustomTxtRegex();
}

function _onTxtRegexInputChanged() {
    clearTimeout(_txtRegexState.debounceTimer);
    _txtRegexState.debounceTimer = setTimeout(() => {
        previewCustomTxtRegex();
    }, 350);
}

async function previewCustomTxtRegex() {
    const hasTxt = (_epubMergeState.items || []).some(_isTxtMergeItem);
    if (!hasTxt) return;
    const customRegex = _getEffectiveTxtChapterRegex();
    try {
        const req = _buildTxtQueueRequestBody({ custom_regex: customRegex });
        const resp = await apiFetch('/api/epub/txt-regex-preview', {
            method: 'POST',
            headers: req.headers,
            body: req.body,
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '測試正則失敗');
        }
        if (data.preview_token) _txtRegexState.previewToken = data.preview_token;
        if (Array.isArray(data.presets) && data.presets.length) _txtRegexState.presets = data.presets;
        _txtRegexState.activePreview = data.active_preview || null;
        _renderTxtRegexPresets();
        _renderTxtRegexPreview(_txtRegexState.activePreview);
        if (_txtRegexState.activePreview && _txtRegexState.activePreview.valid) {
            const cnt = _txtRegexState.activePreview.matched_count || 0;
            _setTxtRegexStatus(
                cnt > 0
                    ? `正則已套用：共匹配 ${cnt} 個章節標題`
                    : '此正則目前匹配 0 處標題（可改選其他預設或點「AI 自動寫正則」）',
                cnt > 0 ? 'success' : ''
            );
        }
    } catch (err) {
        _setTxtRegexStatus(err.message || '測試正則失敗', 'error');
    }
}

function resetTxtChapterRegex() {
    _txtRegexState.selectedPresetId = 'auto';
    const input = document.getElementById('txtChapterRegexInput');
    if (input) input.value = '';
    _renderTxtRegexPresets();
    previewCustomTxtRegex();
}

async function generateTxtChapterRegexWithAi() {
    const hasTxt = (_epubMergeState.items || []).some(_isTxtMergeItem);
    if (!hasTxt || _txtRegexState.busy) return;
    if (typeof hasAnyKeyForRole === 'function' && !hasAnyKeyForRole('translate')) {
        showToast('請先設定翻譯 API 金鑰以呼叫 AI 生成正則');
        if (typeof openAccessModal === 'function') openAccessModal('translate');
        return;
    }

    const aiBtn = document.getElementById('btnAiGenTxtRegex');
    _txtRegexState.busy = true;
    if (aiBtn) {
        aiBtn.disabled = true;
        aiBtn.textContent = 'AI 分析中...';
    }
    _setTxtRegexStatus('正在僅抽取少量短行樣本請 AI 推斷最佳章節正則（極省 Token）...', 'info');

    try {
        const extra = {};
        const settings = typeof loadSettings === 'function' ? loadSettings() : {};
        const inlineKey = typeof getStageSessionKey === 'function' ? getStageSessionKey('translate') : '';
        const selectCfgId = document.getElementById('translateApiConfigSelect')?.value || '';
        const settingsCfgId = (settings.translate_api_config_id || '').trim();
        const defaultCfg = Array.isArray(state.apiConfigs)
            ? (state.apiConfigs.find(c => c.is_default) || state.apiConfigs[0])
            : null;
        const apiConfigId = inlineKey ? '' : (selectCfgId || settingsCfgId || (defaultCfg && defaultCfg.id) || '');
        const baseUrl = document.getElementById('translateApiUrl')?.value.trim() || settings.translate_api_url || '';
        const model = document.getElementById('translateApiModel')?.value.trim() || settings.translate_api_model || '';
        const maxTokens = _getTxtRegexAiMaxTokens();
        saveTxtRegexAiPrefs();
        extra.max_tokens = maxTokens;
        if (apiConfigId) {
            extra.api_config_id = apiConfigId;
        }
        if (baseUrl) extra.base_url = baseUrl;
        if (model) extra.model = model;

        let req = _buildTxtQueueRequestBody(extra);
        let resp = await apiFetch('/api/epub/txt-regex-ai', {
            method: 'POST',
            headers: req.headers,
            body: req.body,
            byokRole: 'translate',
        });
        let data = await resp.json().catch(() => ({}));
        if (!resp.ok && _txtRegexState.previewToken) {
            // Token may have expired or belong to another worker; clear cache and retry with full items payload
            _txtRegexState.previewToken = '';
            req = _buildTxtQueueRequestBody(extra);
            resp = await apiFetch('/api/epub/txt-regex-ai', {
                method: 'POST',
                headers: req.headers,
                body: req.body,
                byokRole: 'translate',
            });
            data = await resp.json().catch(() => ({}));
        }
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || 'AI 生成正則失敗');
        }
        if (data.preview_token) _txtRegexState.previewToken = data.preview_token;
        if (Array.isArray(data.presets) && data.presets.length) _txtRegexState.presets = data.presets;
        _txtRegexState.selectedPresetId = '';

        const input = document.getElementById('txtChapterRegexInput');
        if (input) input.value = data.regex || '';

        _txtRegexState.activePreview = data.active_preview || null;
        _renderTxtRegexPresets();
        _renderTxtRegexPreview(_txtRegexState.activePreview);

        const tok = (data.usage && data.usage.total_tokens) ? `（僅耗用 ${data.usage.total_tokens} Tokens）` : '';
        const hits = Number((data.active_preview && data.active_preview.matched_count) || 0);
        const ch1Info = data.chapter1_line ? `首章「${data.chapter1_line}」｜` : '';
        _setTxtRegexStatus(
            `AI 正則已生成並完成驗證${tok}：${ch1Info}${data.reason || ''}｜共匹配 ${hits} 章`,
            hits > 0 ? 'success' : 'info'
        );
    } catch (err) {
        _setTxtRegexStatus(err.message || 'AI 生成正則失敗', 'error');
        showToast(err.message || 'AI 生成正則失敗');
    } finally {
        _txtRegexState.busy = false;
        if (aiBtn) {
            aiBtn.disabled = false;
            aiBtn.textContent = 'AI 自動寫正則';
        }
    }
}

async function runEpubMerge() {
    if (_epubMergeState.isMerging) return;
    const hasTxt = (_epubMergeState.items || []).some(_isTxtMergeItem);
    if (_epubMergeState.items.length < 2 && !(_epubMergeState.items.length === 1 && hasTxt)) {
        _setEpubMergeStatus('請至少選擇 2 本 EPUB 檔案（或 1 本 TXT 檔案）再進行合併／轉檔。', 'error');
        return;
    }

    _epubMergeState.isMerging = true;
    _renderEpubMergeQueue();
    const titleVal = (document.getElementById('epubMergeTitleInput')?.value || '').trim();
    const authorVal = (document.getElementById('epubMergeAuthorInput')?.value || '').trim();
    const chapterRegex = hasTxt ? _getEffectiveTxtChapterRegex() : '';
    _setEpubMergeStatus(`正在${hasTxt && _epubMergeState.items.length === 1 ? '將 TXT 轉為 EPUB' : `無損合併 ${_epubMergeState.items.length} 本書籍`}，請稍候...`, 'info');
    showToast(`正在處理 ${_epubMergeState.items.length} 本書籍...`);

    try {
        const fd = new FormData();
        const specs = [];
        let fileIdx = 0;
        for (const item of _epubMergeState.items) {
            if (item.type === 'file' && item.file) {
                fd.append('files', item.file, item.name);
                specs.push({ type: 'file', file_index: fileIdx });
                fileIdx += 1;
            } else if (item.type === 'project' && item.projectId) {
                specs.push({ type: 'project', id: item.projectId });
            }
        }
        fd.append('items', JSON.stringify(specs));
        if (titleVal) fd.append('title', titleVal);
        if (authorVal) fd.append('author', authorVal);
        if (chapterRegex) fd.append('chapter_regex', chapterRegex);
        const mergeCov = _coverState.merge || {};
        if (_epubMergeState.coverFile) {
            fd.append('cover', _epubMergeState.coverFile, _epubMergeState.coverFile.name);
        } else if (mergeCov.file) {
            fd.append('cover', mergeCov.file, mergeCov.file.name);
        } else if (mergeCov.url) {
            fd.append('cover_url', mergeCov.url);
        } else if (mergeCov.palette) {
            fd.append('cover_palette', mergeCov.palette);
        }

        const autoTranslateTitle = Boolean(document.getElementById('epubMergeAutoTranslateTitle')?.checked);
        const stripFonts = Boolean(document.getElementById('epubMergeStripFonts')?.checked);
        fd.append('auto_translate_title', autoTranslateTitle ? 'true' : 'false');
        fd.append('strip_fonts', stripFonts ? 'true' : 'false');

        if (autoTranslateTitle) {
            const settings = typeof loadSettings === 'function' ? loadSettings() : {};
            const inlineKey = typeof getStageSessionKey === 'function' ? getStageSessionKey('translate') : '';
            const selectCfgId = document.getElementById('translateApiConfigSelect')?.value || '';
            const settingsCfgId = (settings.translate_api_config_id || '').trim();
            const defaultCfg = Array.isArray(state.apiConfigs)
                ? (state.apiConfigs.find(c => c.is_default) || state.apiConfigs[0])
                : null;
            const apiConfigId = inlineKey ? '' : (selectCfgId || settingsCfgId || (defaultCfg && defaultCfg.id) || '');
            const outLang = typeof normalizeOutputLanguage === 'function'
                ? normalizeOutputLanguage(settings.output_language)
                : (settings.output_language || 'zh-TW');
            if (apiConfigId) {
                fd.append('api_config_id', apiConfigId);
            } else {
                const baseUrl = document.getElementById('translateApiUrl')?.value.trim() || settings.translate_api_url || '';
                const model = document.getElementById('translateApiModel')?.value.trim() || settings.translate_api_model || '';
                if (baseUrl) fd.append('base_url', baseUrl);
                if (model) fd.append('model', model);
            }
            if (outLang) fd.append('output_language', outLang);
        }

        const response = await apiFetch('/api/epub/merge', { method: 'POST', body: fd, byokRole: 'translate' });
        if (!response.ok) {
            let errText = 'EPUB 合併失敗';
            try {
                const errJson = await response.json();
                errText = errJson.error || errText;
            } catch (e) {}
            _setEpubMergeStatus(errText, 'error');
            showToast(errText);
            return;
        }

        const blob = await response.blob();
        const disp = response.headers.get('Content-Disposition') || '';
        const titleNote = response.headers.get('X-Epub-Title-Note') || '';
        const fontsRemoved = parseInt(response.headers.get('X-Epub-Fonts-Removed') || '0', 10) || 0;
        const fallbackName = titleVal ? `${titleVal}.epub` : 'merged_book.epub';
        const dlName = _parseContentDispositionFilename(disp, fallbackName);
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = dlName;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        const notes = [];
        if (titleNote === 'translated') notes.push('已翻譯書名');
        else if (titleNote && (titleNote.startsWith('config_error:') || titleNote.startsWith('llm_error:') || titleNote === 'no_api_key')) {
            notes.push(`書名未翻譯 (${titleNote})`);
        }
        if (stripFonts) notes.push(`已刪除字型 ${fontsRemoved} 個`);
        const suffix = notes.length ? `（${notes.join('、')}）` : '';
        _setEpubMergeStatus(`合併完成${suffix}，已開始下載：${dlName}`, 'success');
        showToast(`合併完成${suffix}：${dlName}`);
    } catch (err) {
        const msg = `合併失敗：${err.message || err}`;
        _setEpubMergeStatus(msg, 'error');
        showToast(msg);
    } finally {
        _epubMergeState.isMerging = false;
        _renderEpubMergeQueue();
    }
}

function onEpubMergeOptionChange() {
    const autoTrans = Boolean(document.getElementById('epubMergeAutoTranslateTitle')?.checked);
    const stripFonts = Boolean(document.getElementById('epubMergeStripFonts')?.checked);
    state.settings = {
        ...(state.settings || {}),
        epub_merge_auto_translate_title: autoTrans,
        epub_merge_strip_fonts: stripFonts,
    };
    try {
        const guestRaw = localStorage.getItem('ktale_guest_settings');
        const g = guestRaw ? JSON.parse(guestRaw) : {};
        g.epub_merge_auto_translate_title = autoTrans;
        g.epub_merge_strip_fonts = stripFonts;
        localStorage.setItem('ktale_guest_settings', JSON.stringify(g));
    } catch (e) {}
    if (state.authStatus && state.authStatus.authenticated) {
        apiFetch('/api/settings', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                settings: {
                    epub_merge_auto_translate_title: autoTrans,
                    epub_merge_strip_fonts: stripFonts,
                }
            })
        }).catch(() => {});
    }
}

