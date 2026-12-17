// ==================== 初始化 ====================

document.addEventListener('DOMContentLoaded', async () => {
    // 清理舊版不安全的 localStorage 金鑰殘留
    try {
        const legacyRaw = localStorage.getItem('settings');
        if (legacyRaw) {
            const parsed = JSON.parse(legacyRaw);
            delete parsed.extract_api_key;
            delete parsed.review_api_key;
            delete parsed.translate_api_key;
            localStorage.setItem('settings', JSON.stringify(parsed));
        }
    } catch (e) {
        // ignore
    }

    applySettingsToForm(loadSettings());
    loadStageKeysIntoInputs();
    await checkAuthStatus();
    if (state.authStatus.authenticated) {
        await loadAllUserWorkspaceData();
    } else {
        loadGuestWorkspaceData();
    }
    updateUI();
});

// ==================== 側邊欄與導航 ====================

function toggleSidebar() {
    document.getElementById('sidebar').classList.toggle('open');
    document.getElementById('overlay').classList.toggle('show');
}

function closeSidebar() {
    document.getElementById('sidebar').classList.remove('open');
    document.getElementById('overlay').classList.remove('show');
}

function navigateTo(page) {
    document.querySelectorAll('.nav-item').forEach(item => {
        item.classList.remove('active');
        if (item.getAttribute('onclick')?.includes(`'${page}'`)) {
            item.classList.add('active');
        }
    });

    document.querySelectorAll('.workflow-pill').forEach(pill => {
        pill.classList.remove('active');
        const step = pill.dataset.step;
        if (
            step === page ||
            (step === 'glossary-extract' && (page === 'glossary-extract' || page === 'glossary-review'))
        ) {
            pill.classList.add('active');
        }
    });

    const targetPage = document.getElementById(`page-${page}`);
    if (targetPage) {
        document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
        targetPage.classList.add('active');
    }

    const titles = {
        'files': '專案與上傳',
        'glossary-extract': '術語提取',
        'glossary-review': '術語校對',
        'translate': '翻譯與斷點進度',
        'quality-check': '校對與匯出',
        'prompts': '提示詞庫',
        'settings': '已保存 API 與偏好'
    };
    if (titles[page]) {
        document.getElementById('pageTitle').textContent = titles[page];
    }

    if (page === 'quality-check') {
        const taskId = state.lastTranslateTaskId || state.currentProjectId || localStorage.getItem('last_translate_task_id');
        if (taskId) {
            window.open(`quality_checker.html?task_id=${encodeURIComponent(taskId)}`, '_blank');
        } else {
            showToast('請先完成或選擇一個已翻譯專案');
        }
        return;
    }

    state.currentPage = page;

    if (page === 'glossary-review') {
        if (typeof syncGlossaryReviewState === 'function') {
            syncGlossaryReviewState({ showResult: true });
        } else {
            updateTermCount();
            updateUI();
        }
    }
    if (page === 'translate') {
        const countEl = document.getElementById('reviewedGlossaryCount');
        if (countEl) countEl.textContent = state.glossary.length;
    }

    if (window.innerWidth < 900) {
        closeSidebar();
    }
}

// ==================== 已保存專案 (SQLite) ====================

async function loadSavedProjects() {
    if (!state.authStatus.authenticated) {
        state.projects = [];
        renderSavedProjects();
        return;
    }
    try {
        const response = await apiFetch('/api/projects');
        if (!response.ok) return;
        const data = await response.json();
        if (data.status === 'success') {
            state.projects = data.projects || [];
            renderSavedProjects();
        }
    } catch (e) {
        console.error('Failed to load projects:', e);
    }
}

function _statusLabel(status) {
    const map = {
        completed: '已完成',
        processing: '翻譯中',
        stopping: '停止中',
        stopped: '已手動停止',
        uploaded: '已上傳',
        pending: '待處理',
        error: '異常'
    };
    return map[status] || status || '待處理';
}

function _badgeClass(status) {
    if (status === 'completed') return 'badge-completed';
    if (status === 'error') return 'badge-error';
    return 'badge-processing';
}

const _STAGE_STOP_BTNS = {
    extract: 'btnStopExtract',
    review: 'btnStopReview',
    translate: 'btnStopTranslate'
};

const _STAGE_RESUME_CONFIG = {
    extract: { startId: 'btnExtract', startLabel: '開始提取術語', resumeId: 'btnResumeExtract', resumeLabel: '繼續提取' },
    review: { startId: 'btnReview', startLabel: '開始批次校對', resumeId: 'btnResumeReview', resumeLabel: '繼續校對' },
    translate: { startId: 'btnTranslate', startLabel: '開始翻譯', resumeId: 'btnResumeTranslate', resumeLabel: '繼續翻譯' }
};

function setStageStoppedResumeState(stage, info) {
    const cfg = _STAGE_RESUME_CONFIG[stage];
    if (!cfg) return;
    const startBtn = document.getElementById(cfg.startId);
    const resumeBtn = document.getElementById(cfg.resumeId);
    const hasMore = Boolean(info && info.taskId && (!info.total || info.done < info.total));
    state.stoppedTasks[stage] = hasMore ? info : null;

    if (resumeBtn) {
        resumeBtn.classList.toggle('hidden', !hasMore);
        resumeBtn.disabled = !hasMore;
        resumeBtn.textContent = cfg.resumeLabel;
    }
    if (startBtn) {
        startBtn.classList.toggle('btn-primary', !hasMore);
        startBtn.classList.toggle('btn-secondary', hasMore);
        startBtn.textContent = hasMore ? '重新開始' : cfg.startLabel;
    }
}

function clearStageResumeState(stage) {
    if (!stage) {
        Object.keys(_STAGE_RESUME_CONFIG).forEach(s => setStageStoppedResumeState(s, null));
        return;
    }
    setStageStoppedResumeState(stage, null);
}

function setStageRunningState(stage, isRunning) {
    const stopBtn = document.getElementById(_STAGE_STOP_BTNS[stage]);
    const stopNotice = document.getElementById(`${stage}StopNotice`);
    const cfg = _STAGE_RESUME_CONFIG[stage];
    const resumeBtn = cfg ? document.getElementById(cfg.resumeId) : null;
    if (stopBtn) {
        stopBtn.classList.toggle('hidden', !isRunning);
        stopBtn.disabled = !isRunning;
        stopBtn.textContent = '停止';
    }
    if (isRunning && resumeBtn) {
        resumeBtn.classList.add('hidden');
        resumeBtn.disabled = true;
    }
    if (isRunning && stopNotice) {
        stopNotice.classList.add('hidden');
        stopNotice.textContent = '';
    }
    if (!isRunning) {
        state.activeTasks[stage] = { taskId: null, controller: null };
        updateUI();
    }
}

async function resumeStageTask(stage) {
    const stopped = state.stoppedTasks[stage];
    if (!stopped || !stopped.taskId) return;

    if (!hasAnyKeyForRole(stage)) {
        showToast('請先設定對應階段 API 金鑰');
        openAccessModal(stage);
        return;
    }

    const cfg = _STAGE_RESUME_CONFIG[stage];
    const startBtn = cfg ? document.getElementById(cfg.startId) : null;
    const resumeBtn = cfg ? document.getElementById(cfg.resumeId) : null;
    if (resumeBtn) {
        resumeBtn.disabled = true;
        resumeBtn.textContent = '繼續中...';
    }
    if (startBtn) startBtn.disabled = true;

    const settings = loadSettings();
    const inlineKey = getStageSessionKey(stage);
    const apiConfigId = inlineKey ? '' : (document.getElementById(`${stage}ApiConfigSelect`)?.value || '');
    const promptId = document.getElementById(`${stage}PromptSelect`)?.value || '';
    const stageUrl = document.getElementById(`${stage}ApiUrl`)?.value.trim() || settings[`${stage}_api_url`];
    const stageModel = document.getElementById(`${stage}ApiModel`)?.value.trim() || settings[`${stage}_api_model`];
    const customPrompt = document.getElementById(`${stage}Prompt`)?.value || '';

    const progressBox = document.getElementById(`${stage}Progress`);
    if (progressBox) progressBox.classList.remove('hidden');

    const done = stopped.done || 0;
    const total = stopped.total || 0;
    updateProgressDisplay(stage, {
        percent: total > 0 ? Math.round((done / total) * 100) : 0,
        processed: done,
        total,
        message: `恢復進度 (${done}/${total})...`
    });

    const controller = new AbortController();
    state.activeTasks[stage] = { taskId: stopped.taskId, controller };
    setStageRunningState(stage, true);

    try {
        const payload = {
            api_config_id: apiConfigId || undefined,
            prompt_id: promptId || undefined,
            base_url: stageUrl,
            model: stageModel,
            custom_prompt: customPrompt
        };
        if (stage === 'review') {
            payload.novel_background = settings.novel_background || '';
            payload.output_language = settings.output_language || 'traditional';
        }
        const resp = await apiFetch(`/api/tasks/${encodeURIComponent(stopped.taskId)}/resume`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            byokRole: stage,
            signal: controller.signal,
            body: JSON.stringify(payload)
        });
        const data = await resp.json();
        if (!resp.ok || (!data.ok && data.status !== 'running' && data.status !== 'processing')) {
            throw new Error(data.error || '無法恢復任務');
        }
        const activeId = data.task_id || stopped.taskId;
        state.activeTasks[stage] = { taskId: activeId, controller: null };
        clearStageResumeState(stage);

        if (stage === 'extract') {
            await pollExtractProgress(activeId);
        } else if (stage === 'review') {
            await pollReviewProgress(activeId, total || state.glossary.length);
        } else if (stage === 'translate') {
            state.taskId = activeId;
            const outcome = await pollTranslationProgress();
            if (outcome && outcome.status === 'completed'
                && Array.isArray(stopped.remainingFileIndices) && stopped.remainingFileIndices.length > 0
                && typeof _runTranslateFileQueue === 'function') {
                await _runTranslateFileQueue(stopped.remainingFileIndices, false);
            }
        }
    } catch (e) {
        setStageRunningState(stage, false);
        if (e && e.name === 'AbortError') {
            setStageStoppedResumeState(stage, stopped);
            showStageStoppedNotice(stage, done, total);
        } else {
            setStageStoppedResumeState(stage, stopped);
            showToast('恢復失敗: ' + (e.message || '未知錯誤'));
        }
        if (progressBox) progressBox.classList.add('hidden');
        if (startBtn) startBtn.disabled = false;
    }
}

function showStageStoppedNotice(stage, done, total) {
    const stopNotice = document.getElementById(`${stage}StopNotice`);
    const msg = `已手動停止（已完成 ${done}/${total}，已保留目前進度）`;
    if (stopNotice) {
        stopNotice.textContent = msg;
        stopNotice.classList.remove('hidden');
    }
    showToast(msg);
}

async function stopStageTask(stage) {
    if (stage === 'translate') {
        state.translateBatchStopRequested = true;
    }
    const stopBtn = document.getElementById(_STAGE_STOP_BTNS[stage]);
    if (stopBtn) {
        stopBtn.textContent = '正在停止...';
        stopBtn.disabled = true;
    }

    const active = state.activeTasks[stage] || {};
    if (active.controller && !active.taskId) {
        try { active.controller.abort(); } catch (e) {}
    }

    if (active.taskId) {
        try {
            await apiFetch(`/api/tasks/${encodeURIComponent(active.taskId)}/stop`, {
                method: 'POST'
            });
        } catch (e) {
            console.warn('Stop request error:', e);
        }
    }
}

function renderSavedProjects() {
    const sidebarEl = document.getElementById('sidebarProjectsList');
    const mainEl = document.getElementById('savedProjectsMainList');

    if (!state.authStatus.authenticated) {
        const guestSidebar = `
            <div class="project-drawer-item">
                <div style="font-size:12px;color:var(--text-muted);line-height:1.5;">
                    使用 Google 或電子郵件登入即可保存專案、跨工作階段斷點續翻，並加密儲存 API 金鑰。
                </div>
                <div class="project-drawer-actions">
                    <button class="btn btn-primary btn-sm" onclick="openAuthModal('login')">登入 / 建立帳號</button>
                </div>
            </div>
        `;
        const guestMain = `
            <div class="alert alert-info" style="margin-bottom:0;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
                <span>使用 Google 或電子郵件登入即可保存專案、跨工作階段斷點續翻，並加密儲存 API 金鑰。訪客模式仍可直接上傳、提取術語並完成翻譯。</span>
                <button class="btn btn-primary btn-sm" onclick="openAuthModal('login')">登入 / 建立帳號</button>
            </div>
        `;
        if (sidebarEl) sidebarEl.innerHTML = guestSidebar;
        if (mainEl) mainEl.innerHTML = guestMain;
        return;
    }

    if (!state.projects.length) {
        const emptyHtml = '<div style="font-size:13px;color:var(--text-muted);padding:8px 0;">尚無已保存專案，請先上傳文稿。</div>';
        if (sidebarEl) sidebarEl.innerHTML = emptyHtml;
        if (mainEl) mainEl.innerHTML = emptyHtml;
        return;
    }

    if (sidebarEl) {
        sidebarEl.innerHTML = state.projects.slice(0, 6).map(p => {
            const prog = p.progress || {};
            const percent = Number(prog.percent || 0);
            const isUntranslated = (p.status === 'uploaded' || (percent === 0 && p.status !== 'completed'));
            const countText = prog.total_chunks > 0
                ? `${prog.completed_chunks}/${prog.total_chunks}`
                : `${percent}%`;
            const pid = escapeHtml(p.id);
            return `
                <div class="project-drawer-item"${isUntranslated ? ` style="cursor:pointer;" onclick="openProjectForExtraction('${pid}')"` : ''}>
                    <div class="project-drawer-title" title="${escapeHtml(p.filename)}">${escapeHtml(p.filename)}</div>
                    <div class="project-drawer-meta">
                        <span class="badge ${_badgeClass(p.status)}">${_statusLabel(p.status)}</span>
                        <span>${countText}</span>
                    </div>
                    <div class="project-drawer-actions">
                        ${isUntranslated
                            ? `<button class="btn btn-primary btn-sm" onclick="event.stopPropagation(); openProjectForExtraction('${pid}')">前往 02 術語提取</button>`
                            : `${p.status !== 'completed' ? `<button class="btn btn-primary btn-sm" onclick="event.stopPropagation(); resumeProject('${pid}')">繼續翻譯</button>` : ''}
                               <button class="btn btn-secondary btn-sm" onclick="event.stopPropagation(); openProjectForExtraction('${pid}')">前往 02 術語提取</button>
                               ${p.status === 'completed' ? `<button class="btn btn-secondary btn-sm" onclick="event.stopPropagation(); openProjectQuality('${pid}')">校對</button>` : ''}`
                        }
                        <button class="btn btn-danger-outline btn-sm" onclick="event.stopPropagation(); deleteSavedProject('${pid}')">刪除</button>
                    </div>
                </div>
            `;
        }).join('');
    }

    if (mainEl) {
        mainEl.innerHTML = state.projects.map(p => {
            const prog = p.progress || {};
            const meta = p.meta || {};
            const percent = Number(prog.percent || 0);
            const isUntranslated = (p.status === 'uploaded' || (percent === 0 && p.status !== 'completed'));
            const countText = prog.total_chunks > 0
                ? `${prog.completed_chunks} / ${prog.total_chunks} 段 (${percent}%)`
                : `${percent}%`;
            const pid = escapeHtml(p.id);
            return `
                <div class="file-item" style="flex-wrap:wrap;${isUntranslated ? 'cursor:pointer;' : ''}"${isUntranslated ? ` onclick="openProjectForExtraction('${pid}')"` : ''}>
                    <div class="file-item-info">
                        <div class="file-item-name">${escapeHtml(p.filename)}</div>
                        <div class="file-item-size">
                            <span class="badge ${_badgeClass(p.status)}">${_statusLabel(p.status)}</span>
                            <span style="margin-left:8px;">${escapeHtml((p.file_type || '').toUpperCase())}</span>
                            <span style="margin-left:8px;">進度: ${countText}</span>
                        </div>
                    </div>
                    <div style="display:flex;gap:8px;flex-wrap:wrap;" onclick="event.stopPropagation()">
                        ${isUntranslated
                            ? `<button class="btn btn-primary btn-sm" onclick="openProjectForExtraction('${pid}')">前往 02 術語提取</button>`
                            : `${p.status !== 'completed' ? `<button class="btn btn-primary btn-sm" onclick="resumeProject('${pid}')">繼續翻譯</button>` : ''}
                               <button class="btn btn-secondary btn-sm" onclick="openProjectForExtraction('${pid}')">前往 02 術語提取</button>
                               ${p.status === 'completed' ? `<button class="btn btn-secondary btn-sm" onclick="openProjectQuality('${pid}')">漏翻校對</button>` : ''}
                               ${meta.result_file ? `<button class="btn btn-secondary btn-sm" onclick="downloadProjectResult('${pid}')">下載</button>` : ''}`
                        }
                        <button class="btn btn-danger-outline btn-sm" onclick="deleteSavedProject('${pid}')">刪除</button>
                    </div>
                </div>
            `;
        }).join('');
    }
}

function updateLoadedProjectFileBanner(filename) {
    const banners = [
        document.getElementById('step01ProjectFileBanner'),
        document.getElementById('extractLoadedFileBanner')
    ];
    banners.forEach(el => {
        if (!el) return;
        if (filename) {
            el.textContent = `已載入專案檔案：${filename}`;
            el.classList.remove('hidden');
        } else {
            el.textContent = '';
            el.classList.add('hidden');
        }
    });
}

async function openProjectForExtraction(projectId) {
    try {
        const response = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}`);
        const data = await response.json();
        if (!response.ok || data.status !== 'success') {
            throw new Error(data.error || '載入失敗');
        }

        const proj = data.project || {};
        const meta = proj.meta || {};
        const filename = proj.original_filename || proj.filename || '';
        const fileId = proj.file_id || meta.file_path || '';
        const fileType = proj.file_type || (filename.toLowerCase().endsWith('.txt') ? 'txt' : 'epub');

        state.currentProjectId = projectId;
        state.glossary = data.glossary || [];
        setFileType(fileType);

        if (fileId || filename) {
            state.files = [{
                name: filename || '未命名文稿',
                path: fileId,
                fileId,
                size: 0,
                type: fileType,
                projectId
            }];
        } else {
            state.files = [];
        }

        renderFileList();
        updateLoadedProjectFileBanner(filename);
        if (typeof setGlossaryDirty === 'function') setGlossaryDirty(false);
        state.glossaryReviewSummary = null;
        if (state.glossaryUI) state.glossaryUI.selectedIndices = [];
        if (typeof syncGlossaryReviewState === 'function') {
            syncGlossaryReviewState({ showResult: true });
        } else {
            renderReviewList();
            if (state.glossary.length > 0) {
                document.getElementById('reviewResult')?.classList.remove('hidden');
            }
            updateTermCount();
        }
        if (state.glossary.length > 0) {
            if (typeof renderGlossaryList === 'function') {
                renderGlossaryList();
            }
            document.getElementById('glossaryResult')?.classList.remove('hidden');
        }
        clearStageResumeState(null);
        updateUI();
        closeSidebar();
        navigateTo('glossary-extract');
        const extractPage = document.getElementById('page-glossary-extract');
        if (extractPage && typeof extractPage.scrollIntoView === 'function') {
            extractPage.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
        showToast(filename ? `已載入專案檔案：${filename}` : '已載入專案，請開始提取術語');
    } catch (e) {
        showToast('載入專案失敗: ' + e.message);
    }
}

async function openProjectGlossary(projectId) {
    return openProjectForExtraction(projectId);
}

async function resumeProject(projectId) {
    if (!hasAnyKeyForRole('translate')) {
        showToast('請先設定翻譯 API 金鑰');
        openAccessModal('translate');
        return;
    }

    try {
        const settings = loadSettings();
        const inlineKey = getStageSessionKey('translate');
        const selectedApiConfigId = inlineKey ? '' : (document.getElementById('translateApiConfigSelect')?.value || '');
        const selectedPromptId = document.getElementById('translatePromptSelect')?.value || '';
        const stageUrl = document.getElementById('translateApiUrl')?.value.trim() || settings.translate_api_url;
        const stageModel = document.getElementById('translateApiModel')?.value.trim() || settings.translate_api_model;
        const response = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/resume`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            byokRole: 'translate',
            body: JSON.stringify({
                api_config_id: selectedApiConfigId || undefined,
                prompt_id: selectedPromptId || undefined,
                base_url: stageUrl,
                model: stageModel,
                custom_prompt: document.getElementById('translatePrompt')?.value || ''
            })
        });
        const data = await response.json();
        if (data.status !== 'success') {
            throw new Error(data.error || '恢復翻譯失敗');
        }
        clearStageResumeState('translate');
        state.currentProjectId = projectId;
        state.taskId = data.task_id;
        state.activeTasks.translate = { taskId: data.task_id, controller: null };
        navigateTo('translate');
        const progInit = data.progress || {};
        const initDone = progInit.processed || progInit.current || 0;
        const initTotal = progInit.total || 0;
        updateProgressDisplay('translate', {
            percent: initTotal > 0 ? Math.round((initDone / initTotal) * 100) : 0,
            processed: initDone,
            total: initTotal,
            message: progInit.message || '恢復翻譯中...'
        });
        document.getElementById('translateProgress').classList.remove('hidden');
        document.getElementById('translateResult').classList.add('hidden');
        document.getElementById('btnTranslate').disabled = true;
        setStageRunningState('translate', true);
        pollTranslationProgress();
        showToast('已恢復未完成翻譯，並跳過已完成段落');
    } catch (e) {
        showToast('恢復失敗: ' + e.message);
    }
}

function openProjectQuality(projectId) {
    state.lastTranslateTaskId = projectId;
    localStorage.setItem('last_translate_task_id', projectId);
    window.open(`quality_checker.html?task_id=${encodeURIComponent(projectId)}`, '_blank');
}

function _cleanDownloadFilename(name, fallbackFilename) {
    const cleaned = String(name || '').trim().replace(/^(?:\d{10,16}[_-]+)+/, '');
    return cleaned || fallbackFilename;
}

function _parseContentDispositionFilename(disp, fallbackFilename) {
    if (!disp) return _cleanDownloadFilename(fallbackFilename, 'translated_novel.zh.txt');
    const starMatch = disp.match(/filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)/i);
    if (starMatch && starMatch[1]) {
        try {
            return _cleanDownloadFilename(
                decodeURIComponent(starMatch[1].trim().replace(/^"|"$/g, '')),
                fallbackFilename
            );
        } catch (e) {}
    }
    const plainMatch = disp.match(/filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\r\n]+)/i);
    if (plainMatch) {
        const raw = (plainMatch[1] || plainMatch[2] || '').trim();
        if (raw) {
            try {
                return _cleanDownloadFilename(decodeURIComponent(raw), fallbackFilename);
            } catch (e) {
                return _cleanDownloadFilename(raw, fallbackFilename);
            }
        }
    }
    return _cleanDownloadFilename(fallbackFilename, 'translated_novel.zh.txt');
}

async function _triggerAuthenticatedDownload(path, fallbackFilename = 'translated_novel.zh.txt', fetchOptions = {}) {
    const response = await apiFetch(path, fetchOptions);
    if (!response.ok) {
        let errText = '下載失敗';
        try {
            const errJson = await response.json();
            errText = errJson.error || errText;
        } catch (e) {}
        showToast(errText);
        return;
    }
    const blob = await response.blob();
    const disp = response.headers.get('Content-Disposition') || '';
    const filename = _parseContentDispositionFilename(disp, fallbackFilename);
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function downloadProjectResult(projectId) {
    _triggerAuthenticatedDownload(`/api/download-result/${encodeURIComponent(projectId)}`);
}

async function deleteSavedProject(projectId) {
    if (!confirm('確定要刪除此專案及其斷點紀錄與術語表嗎？')) return;
    try {
        const response = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}`, {
            method: 'DELETE'
        });
        const data = await response.json();
        if (data.status === 'success') {
            if (state.currentProjectId === projectId) {
                state.currentProjectId = null;
            }
            showToast('專案已刪除');
            await loadSavedProjects();
        } else {
            throw new Error(data.error || '刪除失敗');
        }
    } catch (e) {
        showToast('刪除失敗: ' + e.message);
    }
}

// ==================== 文件管理 ====================

function setFileType(type) {
    state.currentFileType = type;

    document.querySelectorAll('.file-type-tab').forEach(tab => {
        tab.classList.remove('active');
        if ((type === 'epub' && tab.textContent.includes('EPUB')) ||
            (type === 'txt' && tab.textContent.includes('TXT'))) {
            tab.classList.add('active');
        }
    });

    const input = document.getElementById('fileInput');
    if (input) {
        input.accept = type === 'epub' ? '.epub,application/epub+zip' : '.txt,text/plain';
    }
}

async function handleFileSelect(event) {
    const files = Array.from(event.target.files);
    if (files.length === 0) return;

    for (const file of files) {
        if (file.size > 50 * 1024 * 1024) {
            showToast(`${file.name} 超過 50MB 限制`);
            continue;
        }

        const isEpub = file.name.toLowerCase().endsWith('.epub') || file.type === 'application/epub+zip';
        const isTxt = file.name.toLowerCase().endsWith('.txt') || file.type === 'text/plain';

        if (!isEpub && !isTxt) {
            showToast(`${file.name} 不支持的格式`);
            continue;
        }

        const formData = new FormData();
        formData.append('file', file);

        try {
            const response = await apiFetch('/api/upload', {
                method: 'POST',
                body: formData
            });

            if (!response.ok) {
                throw new Error(`上傳失敗 (${response.status})`);
            }

            const data = await response.json();
            if (data.status === 'success') {
                state.currentProjectId = data.project_id || state.currentProjectId;
                state.files.push({
                    name: file.name,
                    path: data.filepath,
                    size: file.size,
                    type: data.file_type,
                    projectId: data.project_id
                });
                showToast(`${file.name} 上傳成功`);
                await loadSavedProjects();
            } else {
                showToast(`${file.name} 上傳失敗: ${data.error || '未知錯誤'}`);
            }
        } catch (error) {
            showToast(`上傳失敗: ${error.message}`);
        }
    }

    renderFileList();
    clearStageResumeState(null);
    updateUI();
    event.target.value = '';
}

function renderFileList() {
    const card = document.getElementById('fileListCard');
    const list = document.getElementById('fileList');

    if (state.files.length === 0) {
        card.classList.add('hidden');
        return;
    }

    card.classList.remove('hidden');
    list.innerHTML = state.files.map((file, index) => `
        <div class="file-item">
            <div class="file-item-info">
                <div class="file-item-name">${escapeHtml(file.name)}</div>
                <div class="file-item-size">${file.size ? formatFileSize(file.size) : (file.type || '').toUpperCase()}</div>
            </div>
            <button class="file-item-remove" onclick="removeFile(${index})">移除</button>
        </div>
    `).join('');
}

function removeFile(index) {
    state.files.splice(index, 1);
    if (state.files.length === 0) {
        updateLoadedProjectFileBanner('');
    }
    clearStageResumeState(null);
    renderFileList();
    updateUI();
}

function clearFiles() {
    if (confirm('確定要清空目前待處理文稿嗎？')) {
        state.files = [];
        updateLoadedProjectFileBanner('');
        clearStageResumeState(null);
        renderFileList();
        updateUI();
    }
}

function formatFileSize(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

