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
        if (pill.dataset.step === page) {
            pill.classList.add('active');
        }
    });

    const targetPage = document.getElementById(`page-${page}`);
    if (targetPage) {
        document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
        targetPage.classList.add('active');
    }

    const titles = {
        'files': '上傳與專案',
        'glossary-extract': '術語提取',
        'glossary-review': '術語校對',
        'translate': '翻譯與進度',
        'quality-check': '校對與匯出',
        'post-replace': '譯後整理',
        'toc-editor': 'EPUB 工具箱',
        'assistant': 'AI 閱讀與全書助手',
        'prompts': '提示詞庫',
        'settings': 'API 與偏好設定'
    };
    if (titles[page]) {
        document.getElementById('pageTitle').textContent = titles[page];
    }
    if (window.innerWidth <= 900) closeSidebar();

    if (page === 'quality-check') {
        const batchIds = Array.isArray(state.completedBatchTasks)
            ? state.completedBatchTasks.map(t => t && (t.taskId || t.projectId)).filter(Boolean)
            : [];
        if (batchIds.length > 1) {
            window.open(`quality_checker.html?task_ids=${encodeURIComponent(batchIds.join(','))}`, '_blank');
            return;
        }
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
    if (page === 'assistant' && typeof renderAssistantWorkspace === 'function') {
        renderAssistantWorkspace();
    }
    if (page === 'post-replace') {
        if (typeof _refreshBatchReplaceProjectSelect === 'function') {
            _refreshBatchReplaceProjectSelect();
        }
        if (typeof _refreshQuoteRestoreProjectSelect === 'function') {
            _refreshQuoteRestoreProjectSelect();
        }
        if (typeof _autoSelectLoadedPostReplaceMode === 'function') {
            _autoSelectLoadedPostReplaceMode();
        }
        if (typeof loadPostReplaceConfig === 'function' && !_batchReplaceState.configLoaded) {
            loadPostReplaceConfig();
        }
    }
    if (page === 'toc-editor') {
        if (typeof _refreshTocSourceProjectSelect === 'function') {
            _refreshTocSourceProjectSelect();
        }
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
            if (state.currentPage === 'assistant' && typeof renderAssistantWorkspace === 'function') {
                renderAssistantWorkspace();
            }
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
        const promptSub = typeof getStagePromptSubmission === 'function'
            ? getStagePromptSubmission(stage)
            : { prompt_id: promptId || undefined, custom_prompt: customPrompt, use_system_default: false };
        const payload = {
            api_config_id: apiConfigId || undefined,
            prompt_id: promptSub.prompt_id,
            base_url: stageUrl,
            model: stageModel,
            custom_prompt: promptSub.custom_prompt,
            use_system_default: promptSub.use_system_default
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
            if (outcome && outcome.status === 'stopped'
                && Array.isArray(stopped.remainingFileIndices) && stopped.remainingFileIndices.length > 0
                && state.stoppedTasks && state.stoppedTasks.translate) {
                state.stoppedTasks.translate.remainingFileIndices = stopped.remainingFileIndices;
            }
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

function updateStageFailurePanel(stage, info = {}) {
    const panel = document.getElementById(`${stage}FailurePanel`);
    const failedCount = Number(info.failedCount || 0);
    const errorLogs = Array.isArray(info.errorLogs) ? info.errorLogs : [];
    const failedTasks = Array.isArray(info.failedTasks) ? info.failedTasks : [];
    const taskId = info.taskId || '';
    const askPrompt = Boolean(info.askPrompt);

    if (!state.stageFailures) state.stageFailures = { extract: null, review: null, translate: null };
    if (failedCount <= 0 && errorLogs.length === 0 && failedTasks.length === 0) {
        state.stageFailures[stage] = null;
        if (panel) {
            panel.dataset.failSig = '';
            panel.classList.add('hidden');
            panel.innerHTML = '';
        }
        return;
    }

    const effectiveCount = Math.max(failedCount, errorLogs.length, failedTasks.length);
    state.stageFailures[stage] = { failedCount: effectiveCount, errorLogs, taskId, failedTasks };
    if (!panel) return;
    const lastErrReason = errorLogs.length > 0 ? String(errorLogs[errorLogs.length - 1]?.reason || '').slice(0, 32) : '';
    const failSig = `${effectiveCount}:${errorLogs.length}:${askPrompt ? 1 : 0}:${taskId}:${lastErrReason}`;
    if (panel.dataset.failSig === failSig) {
        return;
    }
    panel.dataset.failSig = failSig;

    const stageLabels = { extract: '術語提取', review: '術語校對', translate: '正文翻譯' };
    const unitLabels = { extract: '批文本', review: '個術語', translate: '個段落/節點' };
    const sLabel = stageLabels[stage] || stage;
    const uLabel = unitLabels[stage] || '項';

    const logsHtml = errorLogs.length > 0
        ? errorLogs.map(it => {
            const lbl = escapeHtml(it.label || `#${(it.index ?? 0) + 1}`);
            const rsn = escapeHtml(it.reason || '未知錯誤');
            return `<div style="padding:4px 0;border-bottom:1px dashed var(--border-hairline);font-size:12px;line-height:1.45;"><strong>${lbl}</strong>：<span style="color:var(--accent-danger,#A63232);">${rsn}</span></div>`;
        }).join('')
        : '<div style="font-size:12px;color:var(--text-muted);">未附帶詳細錯誤訊息（請檢查模型端點或網路狀態）。</div>';

    const retryBtnHtml = (taskId || failedTasks.length > 0)
        ? `<button type="button" class="btn btn-primary btn-sm" id="btnRetryFailed_${stage}" onclick="retryStageFailures('${stage}')">重試失敗項目 (${effectiveCount})</button>`
        : '';

    const askHtml = askPrompt
        ? `<div style="font-size:12px;color:var(--text-ink);margin-bottom:8px;">已保留所有成功項目，是否立即僅針對這 <strong>${effectiveCount}</strong> ${uLabel}失敗項進行重試？</div>`
        : '';

    panel.classList.remove('hidden');
    panel.innerHTML = `
        <div style="padding:12px 14px;background:var(--bg-surface,#FFFDF9);border:1px solid var(--accent-danger,#A63232);border-left:4px solid var(--accent-danger,#A63232);border-radius:6px;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:6px;">
                <strong style="font-size:13px;color:var(--accent-danger,#A63232);">${sLabel}偵測到 ${effectiveCount} ${uLabel}失敗</strong>
                ${retryBtnHtml}
            </div>
            ${askHtml}
            <details open>
                <summary style="cursor:pointer;font-size:12px;color:var(--text-muted);margin-bottom:6px;">查看失敗原因日誌（${errorLogs.length} 條）</summary>
                <div class="mono" style="max-height:200px;overflow-y:auto;padding:8px 10px;background:var(--bg-canvas,#F7F4EF);border:1px solid var(--border-hairline,#DDD6CA);border-radius:4px;">
                    ${logsHtml}
                </div>
            </details>
        </div>
    `;
}

async function retryStageFailures(stage) {
    const info = state.stageFailures && state.stageFailures[stage];
    if (!info) return;

    if (!hasAnyKeyForRole(stage)) {
        showToast('請先設定對應階段 API 金鑰');
        openAccessModal(stage);
        return;
    }

    const settings = loadSettings();
    const inlineKey = getStageSessionKey(stage);
    const outputLanguage = typeof normalizeOutputLanguage === 'function'
        ? normalizeOutputLanguage(settings.output_language)
        : (settings.output_language || 'zh-HK');

    if (stage === 'extract') {
        const taskId = info.taskId || (state.stoppedTasks.extract && state.stoppedTasks.extract.taskId);
        if (!taskId) {
            showToast('找不到可重試的提取任務');
            return;
        }
        const btn = document.getElementById('btnExtract');
        const progress = document.getElementById('extractProgress');
        updateStageFailurePanel('extract', { failedCount: 0 });
        if (btn) btn.disabled = true;
        if (progress) progress.classList.remove('hidden');
        state.activeTasks.extract = { taskId, controller: null };
        setStageRunningState('extract', true);
        try {
            const extPromptSub = typeof getStagePromptSubmission === 'function'
                ? getStagePromptSubmission('extract')
                : {
                    prompt_id: document.getElementById('extractPromptSelect')?.value || undefined,
                    custom_prompt: document.getElementById('extractPrompt')?.value || '',
                    use_system_default: false
                };
            const resp = await apiFetch(`/api/tasks/${encodeURIComponent(taskId)}/retry-failed`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                byokRole: 'extract',
                body: JSON.stringify({
                    api_config_id: inlineKey ? '' : (document.getElementById('extractApiConfigSelect')?.value || undefined),
                    prompt_id: extPromptSub.prompt_id,
                    base_url: document.getElementById('extractApiUrl')?.value.trim() || settings.extract_api_url,
                    model: document.getElementById('extractApiModel')?.value.trim() || settings.extract_api_model,
                    custom_prompt: extPromptSub.custom_prompt,
                    use_system_default: extPromptSub.use_system_default,
                    concurrency: Math.max(1, parseInt(document.getElementById('extractMaxWorkers')?.value, 10) || 5),
                    batch_size: Math.max(500, parseInt(document.getElementById('extractBatchSize')?.value, 10) || 5000),
                    output_language: outputLanguage
                })
            });
            const data = await resp.json();
            if (!resp.ok || data.status === 'error') throw new Error(data.error || '重試啟動失敗');
            showToast('開始僅重試失敗的提取批次...');
            await pollExtractProgress(taskId);
        } catch (e) {
            setStageRunningState('extract', false);
            if (btn) btn.disabled = false;
            showToast('重試失敗: ' + e.message);
        }
        return;
    }

    if (stage === 'review') {
        const taskId = info.taskId || (state.stoppedTasks.review && state.stoppedTasks.review.taskId);
        if (!taskId) {
            showToast('找不到可重試的校對任務');
            return;
        }
        const btn = document.getElementById('btnReview');
        const progress = document.getElementById('reviewProgress');
        updateStageFailurePanel('review', { failedCount: 0 });
        if (btn) btn.disabled = true;
        if (progress) progress.classList.remove('hidden');
        state.activeTasks.review = { taskId, controller: null };
        setStageRunningState('review', true);
        try {
            const revPromptSub = typeof getStagePromptSubmission === 'function'
                ? getStagePromptSubmission('review')
                : {
                    prompt_id: document.getElementById('reviewPromptSelect')?.value || undefined,
                    custom_prompt: document.getElementById('reviewPrompt')?.value || '',
                    use_system_default: false
                };
            const resp = await apiFetch(`/api/tasks/${encodeURIComponent(taskId)}/retry-failed`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                byokRole: 'review',
                body: JSON.stringify({
                    api_config_id: inlineKey ? '' : (document.getElementById('reviewApiConfigSelect')?.value || undefined),
                    prompt_id: revPromptSub.prompt_id,
                    base_url: document.getElementById('reviewApiUrl')?.value.trim() || settings.review_api_url,
                    model: document.getElementById('reviewApiModel')?.value.trim() || settings.review_api_model,
                    custom_prompt: revPromptSub.custom_prompt,
                    use_system_default: revPromptSub.use_system_default,
                    novel_background: document.getElementById('novelBackground')?.value || '',
                    concurrency: Math.max(1, parseInt(document.getElementById('reviewMaxWorkers')?.value, 10) || 5),
                    batch_size: Math.max(1, parseInt(document.getElementById('reviewBatchSize')?.value, 10) || 10),
                    output_language: outputLanguage
                })
            });
            const data = await resp.json();
            if (!resp.ok || data.status === 'error') throw new Error(data.error || '重試啟動失敗');
            showToast('開始僅重試失敗的校對術語...');
            await pollReviewProgress(taskId, state.glossary.length);
        } catch (e) {
            setStageRunningState('review', false);
            if (btn) btn.disabled = false;
            showToast('重試失敗: ' + e.message);
        }
        return;
    }

    if (stage === 'translate') {
        const targets = (info.failedTasks && info.failedTasks.length > 0)
            ? info.failedTasks
            : (info.taskId ? [{ taskId: info.taskId, name: '' }] : []);
        if (targets.length === 0) {
            showToast('找不到可重試的翻譯任務');
            return;
        }
        const btn = document.getElementById('btnTranslate');
        const progress = document.getElementById('translateProgress');
        updateStageFailurePanel('translate', { failedCount: 0 });
        if (btn) btn.disabled = true;
        if (progress) progress.classList.remove('hidden');

        const trPromptSub = typeof getStagePromptSubmission === 'function'
            ? getStagePromptSubmission('translate')
            : {
                prompt_id: document.getElementById('translatePromptSelect')?.value || undefined,
                custom_prompt: document.getElementById('translatePrompt')?.value || '',
                use_system_default: false
            };
        const commonPayload = {
            api_config_id: inlineKey ? '' : (document.getElementById('translateApiConfigSelect')?.value || undefined),
            prompt_id: trPromptSub.prompt_id,
            base_url: document.getElementById('translateApiUrl')?.value.trim() || settings.translate_api_url,
            model: document.getElementById('translateApiModel')?.value.trim() || settings.translate_api_model,
            custom_prompt: trPromptSub.custom_prompt,
            use_system_default: trPromptSub.use_system_default,
            max_workers: Math.max(1, parseInt(document.getElementById('maxWorkers')?.value, 10) || 10),
            batch_size: Math.max(1, parseInt(document.getElementById('batchSize')?.value, 10) || 15),
            output_language: outputLanguage
        };

        const remainingErrors = [];
        const remainingFailedTasks = [];
        let remainingTotalFail = 0;

        for (let i = 0; i < targets.length; i++) {
            const tgt = targets[i];
            const prefix = targets.length > 1 && tgt.name ? `[重試 · ${tgt.name}] ` : '[重試失敗項目] ';
            state.taskId = tgt.taskId;
            state.activeTasks.translate = { taskId: tgt.taskId, controller: null };
            setStageRunningState('translate', true);
            try {
                const resp = await apiFetch(`/api/tasks/${encodeURIComponent(tgt.taskId)}/retry-failed`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    byokRole: 'translate',
                    body: JSON.stringify(commonPayload)
                });
                const data = await resp.json();
                if (!resp.ok || data.status === 'error') {
                    throw new Error(data.error || '重試啟動失敗');
                }
                const outcome = await pollTranslationProgressAsync(tgt.taskId, prefix);
                const st = outcome.stats || {};
                const remFail = st.failed || 0;
                if (outcome.status === 'error') {
                    remainingTotalFail += Math.max(1, tgt.failedCount || 1);
                    remainingErrors.push({ index: 0, label: tgt.name || tgt.taskId, reason: outcome.error || '重試失敗' });
                    remainingFailedTasks.push(tgt);
                } else if (remFail > 0) {
                    remainingTotalFail += remFail;
                    (st.error_logs || []).forEach(el => {
                        remainingErrors.push({
                            ...el,
                            label: tgt.name ? `${tgt.name} · ${el.label || ''}` : el.label
                        });
                    });
                    remainingFailedTasks.push({ taskId: tgt.taskId, name: tgt.name, failedCount: remFail });
                }
            } catch (e) {
                remainingTotalFail += Math.max(1, tgt.failedCount || 1);
                remainingErrors.push({ index: 0, label: tgt.name || tgt.taskId, reason: e.message });
                remainingFailedTasks.push(tgt);
            } finally {
                setStageRunningState('translate', false);
            }
        }

        if (progress) progress.classList.add('hidden');
        if (btn) btn.disabled = false;
        await loadSavedProjects();

        if (remainingTotalFail > 0) {
            updateStageFailurePanel('translate', {
                failedCount: remainingTotalFail,
                errorLogs: remainingErrors,
                failedTasks: remainingFailedTasks,
                askPrompt: true
            });
            showToast(`重試完成，仍有 ${remainingTotalFail} 項失敗，可檢視日誌並再次重試`);
        } else {
            updateStageFailurePanel('translate', { failedCount: 0 });
            showToast('所有失敗項目已重試成功！');
        }
    }
}

function _naturalCompare(a, b) {
    return String(a || '').localeCompare(String(b || ''), undefined, { numeric: true, sensitivity: 'base' });
}

function _stripVolumeSuffixForBase(rawName) {
    let base = String(rawName || '').split(/[\\/]/).pop() || '';
    base = base.replace(/(\.zh)?\.(epub|txt)$/i, '');
    base = base.replace(/^(?:\d{10,16}[_-]+)+/, '');
    base = base.replace(/\s*[\(（]\s*\d+\s*[～~\-]\s*\d+\s*[卷集冊話]?[\)）]\s*$/i, '').trim();
    base = base.replace(/[\s_.-]*(?:외전|번외|특별|番外|外传|外傳|特别|特別)\s*\d*\s*[권卷集冊話章부편]?$/i, '').trim();
    base = base.replace(/[\s_.-]*(?:第?\s*\d+\s*[권卷集冊話章부편화]?|vol(?:ume)?\.?\s*\d+|v\d+|\(\d+\)|\[\d+\])$/i, '').trim();
    return base;
}

function _parseVolumeInfo(rawName) {
    const clean = String(rawName || '').normalize('NFC').split(/[\\/]/).pop() || '';
    const stem = clean.replace(/(\.zh)?\.(epub|txt)$/i, '').replace(/^(?:\d{10,16}[_-]+)+/, '').trim();
    const extraRe = /(?:외전|번외|특별|番外|外传|外傳|特别|特別|spinoff|side\s*story|extra|special|epilogue|prologue|에필로그|프롤로그|후기)/i;
    const isSideStory = extraRe.test(stem);
    const numRe = /(?:(?:第|제)\s*(\d+)\s*(?:권|화|부|편|卷|冊|册|話|话|章)?|(\d+)\s*(?:권|화|부|편|卷|冊|册|話|话|章)|(?:vol(?:ume)?\.?|ep|ch)\s*(\d+)|[\[(（](\d+)[\])）]|\s+(\d{1,3})$)/i;
    const m = stem.match(numRe);
    const parsedNum = m ? Number(m[1] || m[2] || m[3] || m[4] || m[5]) : null;
    const volNum = (!isSideStory && Number.isFinite(parsedNum) && parsedNum > 0) ? parsedNum : null;
    const sideNum = (isSideStory && Number.isFinite(parsedNum) && parsedNum > 0) ? parsedNum : 0;
    const sortWeight = isSideStory
        ? (100000 + sideNum)
        : (volNum !== null ? volNum : 0);
    return {
        raw: clean,
        stem,
        baseTitle: _stripVolumeSuffixForBase(clean),
        volNum,
        isSideStory,
        sortWeight,
        label: isSideStory
            ? (sideNum ? `外傳 ${sideNum}` : '外傳／番外')
            : (volNum !== null ? `第${volNum}卷` : '未標卷號'),
    };
}

function _detectVolumeGaps(items) {
    const infos = (items || []).map(it => _parseVolumeInfo(typeof it === 'string' ? it : (it.original_filename || it.filename || it.name || '')));
    const nums = Array.from(new Set(infos.map(i => i.volNum).filter(n => n !== null))).sort((a, b) => a - b);
    const missing = [];
    if (nums.length > 0) {
        const maxNum = nums[nums.length - 1];
        if (nums[0] > 1 && nums.length >= 2) {
            for (let k = 1; k < nums[0]; k++) missing.push(k);
        }
        for (let k = nums[0]; k <= maxNum; k++) {
            if (!nums.includes(k)) missing.push(k);
        }
    }
    return { infos, nums, missing: Array.from(new Set(missing)).sort((a, b) => a - b) };
}

function _epubVolumeSortCompare(aName, bName) {
    const ia = _parseVolumeInfo(aName);
    const ib = _parseVolumeInfo(bName);
    const baseCmp = _naturalCompare(ia.baseTitle.toLowerCase(), ib.baseTitle.toLowerCase());
    if (baseCmp !== 0) return baseCmp;
    if (ia.isSideStory !== ib.isSideStory) return ia.isSideStory ? 1 : -1;
    if (ia.sortWeight !== ib.sortWeight) return ia.sortWeight - ib.sortWeight;
    return _naturalCompare(ia.stem, ib.stem);
}

function _deriveSeriesTitle(names, count) {
    const sorted = [...(names || [])].sort(_epubVolumeSortCompare);
    const first = sorted[0] || '';
    let base = _stripVolumeSuffixForBase(first);
    if (!base) base = '多卷小說';
    return count > 1 ? `${base} (1～${count}卷)` : base;
}

function _groupProjectsIntoDisplayEntries(projects) {
    const seriesBuckets = new Map();
    const entries = [];
    (projects || []).forEach(p => {
        const meta = p.meta || {};
        const sid = (meta.series_id || '').trim();
        if (sid) {
            if (!seriesBuckets.has(sid)) {
                const bucket = {
                    kind: 'series',
                    seriesId: sid,
                    title: (meta.series_title || '').trim() || _deriveSeriesTitle([p.filename], 1),
                    volumes: []
                };
                seriesBuckets.set(sid, bucket);
                entries.push(bucket);
            }
            const b = seriesBuckets.get(sid);
            if (!b.title && meta.series_title) b.title = meta.series_title;
            b.volumes.push(p);
        } else {
            entries.push({ kind: 'single', project: p });
        }
    });

    return entries.map(entry => {
        if (entry.kind !== 'series') return entry;
        entry.volumes.sort((a, b) => {
            const va = Number((a.meta && a.meta.volume_index) || 0);
            const vb = Number((b.meta && b.meta.volume_index) || 0);
            if (va && vb && va !== vb) return va - vb;
            return _epubVolumeSortCompare(a.original_filename || a.filename, b.original_filename || b.filename);
        });
        if (entry.volumes.length === 1) {
            return { kind: 'single', project: entry.volumes[0] };
        }
        return entry;
    });
}

function _getStandaloneProjects() {
    return _groupProjectsIntoDisplayEntries(state.projects)
        .filter(e => e.kind === 'single')
        .map(e => e.project);
}

function _getSeriesListForSelect() {
    return _groupProjectsIntoDisplayEntries(state.projects)
        .filter(e => e.kind === 'series')
        .map(e => {
            const maxTerms = e.volumes.reduce((m, v) => Math.max(m, Number(v.glossary_count || 0)), 0);
            return { ...e, glossaryCount: maxTerms };
        });
}

let _manualShowMergeToolbar = false;

function toggleProjectMergeToolbar() {
    _manualShowMergeToolbar = !_manualShowMergeToolbar;
    _updateMergeToolbar();
}

function _updateMergeToolbar() {
    const toolbar = document.getElementById('projectMergeToolbar');
    const toggleBtn = document.getElementById('btnToggleMergeToolbar');
    if (!toolbar) return;
    const standalone = _getStandaloneProjects();
    const standaloneIds = new Set(standalone.map(p => p.id));
    state.selectedProjectIdsToGroup = (state.selectedProjectIdsToGroup || []).filter(id => standaloneIds.has(id));
    const seriesList = _getSeriesListForSelect();
    const canGroup = state.authStatus.authenticated && (standalone.length >= 2 || (standalone.length >= 1 && seriesList.length >= 1));

    if (!canGroup) {
        _manualShowMergeToolbar = false;
        toolbar.classList.add('hidden');
        if (toggleBtn) toggleBtn.classList.add('hidden');
        return;
    }

    const count = state.selectedProjectIdsToGroup.length;
    if (toggleBtn) {
        toggleBtn.classList.remove('hidden');
        toggleBtn.textContent = count > 0
            ? `多卷分組 (${count})`
            : (_manualShowMergeToolbar ? '收起分組工具' : '多卷分組 / 合併');
    }
    toolbar.classList.toggle('hidden', count === 0 && !_manualShowMergeToolbar);
    const mergeBtn = document.getElementById('btnMergeSelectedProjects');
    if (mergeBtn) {
        mergeBtn.disabled = count < 2;
        mergeBtn.textContent = count >= 2 ? `合併已選為一個專案 (${count} 卷)` : '合併已選為一個專案';
    }
    const selAllBtn = document.getElementById('btnSelectAllStandalone');
    if (selAllBtn) {
        selAllBtn.textContent = count === standalone.length ? '取消全選' : `全選未分組 (${standalone.length})`;
    }
    const titleInput = document.getElementById('mergeSeriesTitleInput');
    if (titleInput && count >= 2 && !titleInput.dataset.userEdited) {
        const picked = standalone.filter(p => state.selectedProjectIdsToGroup.includes(p.id));
        titleInput.value = _deriveSeriesTitle(picked.map(p => p.filename), picked.length);
    }
    const directEpubBtn = document.getElementById('btnDirectEpubMergeSelected');
    if (directEpubBtn) {
        const epubPicked = standalone.filter(p =>
            state.selectedProjectIdsToGroup.includes(p.id)
            && (p.file_type === 'epub' || p.file_type === 'txt')
            && (p.status === 'completed' || (p.meta && p.meta.result_file))
        );
        directEpubBtn.disabled = epubPicked.length < 2;
        directEpubBtn.textContent = epubPicked.length >= 2 ? `無損合併為 EPUB (${epubPicked.length} 卷)` : '無損合併為 EPUB';
    }

    const appendRow = document.getElementById('appendSeriesRow');
    const appendSel = document.getElementById('appendSeriesSelect');
    const appendBtn = document.getElementById('btnAppendToSeries');
    if (appendRow && appendSel && appendBtn) {
        if (seriesList.length === 0) {
            appendRow.classList.add('hidden');
        } else {
            appendRow.classList.remove('hidden');
            const prevVal = appendSel.value;
            appendSel.innerHTML = '<option value="">選擇現有合集...</option>' + seriesList.map(s =>
                `<option value="${escapeHtml(s.seriesId)}">${escapeHtml(s.title)}（共 ${s.volumes.length} 卷 · ${s.glossaryCount} 詞）</option>`
            ).join('');
            const picked = standalone.filter(p => state.selectedProjectIdsToGroup.includes(p.id));
            let matchedSid = prevVal && seriesList.some(s => s.seriesId === prevVal) ? prevVal : '';
            if (!matchedSid && picked.length > 0) {
                const pickedBases = picked.map(p => _stripVolumeSuffixForBase(p.original_filename || p.filename || '').toLowerCase()).filter(Boolean);
                const hit = seriesList.find(s => {
                    const sb = _stripVolumeSuffixForBase(s.title || '').toLowerCase();
                    return sb && pickedBases.some(pb => pb === sb || pb.includes(sb) || sb.includes(pb));
                });
                if (hit) matchedSid = hit.seriesId;
            }
            if (matchedSid) appendSel.value = matchedSid;
            appendSel.onchange = () => {
                appendBtn.disabled = count < 1 || !appendSel.value;
            };
            appendBtn.disabled = count < 1 || !appendSel.value;
            appendBtn.textContent = count >= 1 ? `加入合集並繼承術語 (${count} 卷)` : '加入合集並繼承術語';
        }
    }
    if (typeof refreshInheritGlossaryOptions === 'function') {
        refreshInheritGlossaryOptions();
    }
}

function onToggleProjectMergeCheck(projectId, checked) {
    const list = new Set(state.selectedProjectIdsToGroup || []);
    if (checked) list.add(projectId);
    else list.delete(projectId);
    state.selectedProjectIdsToGroup = Array.from(list);
    _updateMergeToolbar();
    _refreshEpubMergeProjectSelect();
}

function toggleSelectAllStandaloneProjects() {
    const standalone = _getStandaloneProjects();
    const curCount = (state.selectedProjectIdsToGroup || []).length;
    if (curCount === standalone.length) {
        state.selectedProjectIdsToGroup = [];
    } else {
        state.selectedProjectIdsToGroup = standalone.map(p => p.id);
    }
    renderSavedProjects();
}

async function mergeSelectedProjects() {
    const standalone = _getStandaloneProjects();
    const picked = standalone
        .filter(p => (state.selectedProjectIdsToGroup || []).includes(p.id))
        .sort((a, b) => _naturalCompare(a.filename, b.filename));
    if (picked.length < 2) {
        showToast('請至少勾選 2 個單卷專案進行合併');
        return;
    }
    const titleInput = document.getElementById('mergeSeriesTitleInput');
    const seriesTitle = (titleInput && titleInput.value.trim()) || _deriveSeriesTitle(picked.map(p => p.filename), picked.length);

    try {
        const resp = await apiFetch('/api/projects/group', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                project_ids: picked.map(p => p.id),
                series_title: seriesTitle,
                sync_glossary: true
            })
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '合併專案失敗');
        }
        state.selectedProjectIdsToGroup = [];
        if (titleInput) {
            titleInput.value = '';
            delete titleInput.dataset.userEdited;
        }
        state.currentSeriesId = data.series_id;
        showToast(`已將 ${picked.length} 卷建立為專案「${data.series_title}」`);
        await loadSavedProjects();
    } catch (e) {
        showToast('合併失敗: ' + e.message);
    }
}

async function appendSelectedProjectsToSeries() {
    const appendSel = document.getElementById('appendSeriesSelect');
    const targetSeriesId = appendSel ? appendSel.value : '';
    if (!targetSeriesId) {
        showToast('請先選擇要加入的現有合集');
        return;
    }
    const standalone = _getStandaloneProjects();
    const picked = standalone
        .filter(p => (state.selectedProjectIdsToGroup || []).includes(p.id))
        .sort((a, b) => _naturalCompare(a.filename, b.filename));
    if (picked.length < 1) {
        showToast('請至少勾選 1 個未分組專案');
        return;
    }
    try {
        const resp = await apiFetch('/api/projects/group', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                append_to_series_id: targetSeriesId,
                project_ids: picked.map(p => p.id),
                sync_glossary: true
            })
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '加入合集失敗');
        }
        state.selectedProjectIdsToGroup = [];
        state.currentSeriesId = data.series_id;
        const termNote = data.synced_glossary_count > 0 ? `並繼承 ${data.synced_glossary_count} 個術語` : '';
        showToast(`已將 ${picked.length} 卷加入「${data.series_title}」${termNote}`);
        await loadSavedProjects();
    } catch (e) {
        showToast('加入合集失敗: ' + e.message);
    }
}

async function groupCurrentFilesAsProject() {
    if (!state.authStatus.authenticated) {
        showToast('請先登入以儲存多卷合集專案');
        return;
    }
    const projectIds = (state.files || []).map(f => f.projectId).filter(Boolean);
    if (projectIds.length < 2) {
        showToast('待處理列表至少需要 2 個已上傳檔案');
        return;
    }
    const titleInput = document.getElementById('batchSeriesTitleInput');
    const seriesTitle = (titleInput && titleInput.value.trim()) || _deriveSeriesTitle(state.files.map(f => f.name), state.files.length);

    try {
        const resp = await apiFetch('/api/projects/group', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                project_ids: projectIds,
                series_title: seriesTitle,
                sync_glossary: true
            })
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '建立專案失敗');
        }
        state.currentSeriesId = data.series_id;
        state.files.forEach((f, idx) => {
            f.seriesId = data.series_id;
            f.seriesTitle = data.series_title;
            f.volumeIndex = idx + 1;
        });
        showToast(`已建立合集專案「${data.series_title}」（共 ${projectIds.length} 卷）`);
        await loadSavedProjects();
    } catch (e) {
        showToast('建立失敗: ' + e.message);
    }
}

function _cleanDisplayProjectTitle(rawName) {
    return String(rawName || '').trim().replace(/^(?:\d{10,16}[_-]+)+/, '').trim() || String(rawName || '');
}

function _describeProjectStage(p) {
    const prog = (p && p.progress) || {};
    const pct = Number(prog.percent || 0);
    const total = Number(prog.total_chunks || 0);
    const done = Number(prog.completed_chunks || 0);
    const glossaryCount = Number((p && p.glossary_count) || 0);
    const status = (p && p.status) || 'uploaded';

    if (status === 'completed' || (total > 0 && done >= total)) {
        const segText = total > 0 ? `${done} / ${total} 段 (100%)` : '100%';
        return {
            stepLabel: '目前步驟：05 翻譯完成',
            stepHint: `${segText} · 可校對、譯後整理或下載`,
            targetPage: 'files',
            badgeClass: 'badge-completed'
        };
    }
    if (status === 'processing') {
        const segText = total > 0 ? `${done} / ${total} 段 (${pct}%)` : `進度 ${pct}%`;
        return {
            stepLabel: '目前步驟：04 翻譯進行中',
            stepHint: segText,
            targetPage: 'translate',
            badgeClass: 'badge-processing'
        };
    }
    if (status === 'error') {
        const segText = total > 0 ? `停在 ${done} / ${total} 段 (${pct}%)` : '執行發生異常';
        return {
            stepLabel: '目前步驟：執行異常',
            stepHint: `${segText} · 請載入後檢查`,
            targetPage: glossaryCount > 0 ? 'translate' : 'glossary-extract',
            badgeClass: 'badge-error'
        };
    }
    if (status === 'stopped' || status === 'stopping' || pct > 0 || done > 0) {
        const segText = total > 0 ? `${done} / ${total} 段 (${pct}%)` : `${pct}%`;
        return {
            stepLabel: '目前步驟：04 翻譯暫停（可續翻）',
            stepHint: `已完成 ${segText} · 下一步：繼續翻譯`,
            targetPage: 'translate',
            badgeClass: 'badge-processing'
        };
    }
    if (glossaryCount > 0) {
        return {
            stepLabel: '目前步驟：03 術語表已備妥',
            stepHint: `共 ${glossaryCount} 個術語 · 下一步：術語校對或 04 翻譯`,
            targetPage: 'glossary-review',
            badgeClass: 'badge-processing'
        };
    }
    return {
        stepLabel: '目前步驟：01 已上傳待處理',
        stepHint: '下一步：02 術語提取',
        targetPage: 'glossary-extract',
        badgeClass: 'badge-processing'
    };
}

function _describeSeriesStage(vols) {
    const list = Array.isArray(vols) ? vols : [];
    const totalVols = list.length || 1;
    const doneCount = list.filter(v => v.status === 'completed').length;
    const allDone = doneCount === totalVols;
    const anyProcessing = list.some(v => v.status === 'processing');
    const anyError = list.some(v => v.status === 'error');
    const anyProgress = doneCount > 0 || list.some(v =>
        v.status === 'stopped'
        || v.status === 'stopping'
        || Number((v.progress && v.progress.percent) || 0) > 0
        || Number((v.progress && v.progress.completed_chunks) || 0) > 0
    );
    const maxGlossary = list.reduce((m, v) => Math.max(m, Number(v.glossary_count || 0)), 0);
    const avgPct = Math.round(list.reduce((s, v) => s + Number((v.progress && v.progress.percent) || 0), 0) / totalVols);

    if (allDone) {
        return {
            stepLabel: '目前步驟：05 全部完成',
            stepHint: `${doneCount} / ${totalVols} 卷 (100%) · 可校對、合併 EPUB 或下載`,
            targetPage: 'files',
            badgeClass: 'badge-completed'
        };
    }
    if (anyProcessing) {
        return {
            stepLabel: '目前步驟：04 翻譯進行中',
            stepHint: `已完成 ${doneCount} / ${totalVols} 卷（平均 ${avgPct}%）`,
            targetPage: 'translate',
            badgeClass: 'badge-processing'
        };
    }
    if (anyError) {
        return {
            stepLabel: '目前步驟：部分卷異常',
            stepHint: `已完成 ${doneCount} / ${totalVols} 卷（平均 ${avgPct}%）· 請載入檢查`,
            targetPage: 'translate',
            badgeClass: 'badge-error'
        };
    }
    if (anyProgress) {
        return {
            stepLabel: '目前步驟：04 翻譯進行中',
            stepHint: `已完成 ${doneCount} / ${totalVols} 卷（平均 ${avgPct}%）· 下一步：繼續剩餘卷`,
            targetPage: 'translate',
            badgeClass: 'badge-processing'
        };
    }
    if (maxGlossary > 0) {
        return {
            stepLabel: '目前步驟：03 術語表已備妥',
            stepHint: `已備妥 ${maxGlossary} 個術語 · 下一步：術語校對或 04 翻譯`,
            targetPage: 'glossary-review',
            badgeClass: 'badge-processing'
        };
    }
    return {
        stepLabel: '目前步驟：01 已建立合集',
        stepHint: `共 ${totalVols} 卷 · 下一步：02 術語提取`,
        targetPage: 'glossary-extract',
        badgeClass: 'badge-processing'
    };
}

function _closeMoreMenus(exceptDetails = null) {
    document.querySelectorAll('details.proj-more-menu[open]').forEach(el => {
        if (el !== exceptDetails) el.removeAttribute('open');
    });
}

function _onMoreMenuToggle(detailsEl) {
    if (!detailsEl || !detailsEl.open) return;
    _closeMoreMenus(detailsEl);
    const pop = detailsEl.querySelector('.proj-more-popover');
    if (!pop) return;
    pop.style.left = '0';
    pop.style.right = 'auto';
    requestAnimationFrame(() => {
        const rect = pop.getBoundingClientRect();
        if (rect.right > window.innerWidth - 12) {
            pop.style.left = 'auto';
            pop.style.right = '0';
        }
        const rectAfter = pop.getBoundingClientRect();
        if (rectAfter.left < 12) {
            pop.style.right = 'auto';
            pop.style.left = '0';
        }
    });
}

if (!window._ktaleMoreMenuOutsideBound) {
    window._ktaleMoreMenuOutsideBound = true;
    document.addEventListener('click', (ev) => {
        if (!ev.target || !ev.target.closest('details.proj-more-menu')) {
            _closeMoreMenus();
        }
    });
}

function _buildMoreMenuHtml(items) {
    const body = items.map(item => {
        if (item === 'divider') return '<div class="proj-more-divider"></div>';
        const cls = item.danger ? 'proj-more-item proj-more-danger' : 'proj-more-item';
        return `<button type="button" class="${cls}" onclick="_closeMoreMenus(); ${item.onclick}">${escapeHtml(item.label)}</button>`;
    }).join('');
    return `
        <details class="proj-more-menu" ontoggle="_onMoreMenuToggle(this)">
            <summary class="btn btn-secondary btn-sm">更多 ▾</summary>
            <div class="proj-more-popover">${body}</div>
        </details>
    `;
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
        _updateMergeToolbar();
        _refreshEpubMergeProjectSelect();
        return;
    }

    if (!state.projects.length) {
        const emptyHtml = '<div style="font-size:13px;color:var(--text-muted);padding:8px 0;">尚無已保存專案，請先上傳文稿。</div>';
        if (sidebarEl) sidebarEl.innerHTML = emptyHtml;
        if (mainEl) mainEl.innerHTML = emptyHtml;
        _updateMergeToolbar();
        _refreshEpubMergeProjectSelect();
        return;
    }

    const displayEntries = _groupProjectsIntoDisplayEntries(state.projects);

    if (sidebarEl) {
        sidebarEl.innerHTML = displayEntries.slice(0, 6).map(entry => {
            if (entry.kind === 'series') {
                const sid = escapeHtml(entry.seriesId);
                const vols = entry.volumes;
                const stage = _describeSeriesStage(vols);
                return `
                    <div class="project-drawer-item" style="cursor:pointer;" onclick="loadSeriesToStage('${sid}')">
                        <div class="project-drawer-title" title="${escapeHtml(entry.title)}">${escapeHtml(entry.title)}</div>
                        <div class="project-drawer-meta">
                            <span class="badge ${stage.badgeClass}">${escapeHtml(stage.stepLabel)}</span>
                            <span>共 ${vols.length} 卷</span>
                        </div>
                        <div class="project-drawer-actions" onclick="event.stopPropagation()">
                            <button class="btn btn-primary btn-sm" onclick="loadSeriesToStage('${sid}')">載入專案</button>
                            <button class="btn btn-danger-outline btn-sm" onclick="deleteSavedSeries('${sid}')">刪除</button>
                        </div>
                    </div>
                `;
            }

            const p = entry.project;
            const stage = _describeProjectStage(p);
            const pid = escapeHtml(p.id);
            const cleanProjName = _cleanDisplayProjectTitle(p.original_filename || p.filename);
            return `
                <div class="project-drawer-item" style="cursor:pointer;" onclick="loadProjectToStage('${pid}')">
                    <div class="project-drawer-title" title="${escapeHtml(cleanProjName)}">${escapeHtml(cleanProjName)}</div>
                    <div class="project-drawer-meta">
                        <span class="badge ${stage.badgeClass}">${escapeHtml(stage.stepLabel)}</span>
                    </div>
                    <div class="project-drawer-actions" onclick="event.stopPropagation()">
                        <button class="btn btn-primary btn-sm" onclick="loadProjectToStage('${pid}')">載入專案</button>
                        <button class="btn btn-danger-outline btn-sm" onclick="deleteSavedProject('${pid}')">刪除</button>
                    </div>
                </div>
            `;
        }).join('');
    }

    if (mainEl) {
        mainEl.innerHTML = displayEntries.map(entry => {
            if (entry.kind === 'series') {
                const sid = escapeHtml(entry.seriesId);
                const vols = entry.volumes;
                const doneCount = vols.filter(v => v.status === 'completed').length;
                const allDone = doneCount === vols.length;
                const hasAnyResult = vols.some(v => (v.meta && v.meta.result_file) || v.status === 'completed');
                const stage = _describeSeriesStage(vols);
                const isLoaded = state.currentSeriesId === entry.seriesId;
                const gapCheck = _detectVolumeGaps(vols);
                const gapBadge = gapCheck.missing.length > 0
                    ? `<span class="badge" style="background:var(--accent-amber-bg);color:#8A5414;border-color:#E5C896;" title="偵測到可能遺漏的卷號">⚠️ 疑缺第 ${gapCheck.missing.join('、')} 卷</span>`
                    : '';

                let volsBlockHtml = '';
                if (_editingSeriesOrderSid === entry.seriesId) {
                    volsBlockHtml = `<div style="width:100%;display:flex;flex-direction:column;gap:6px;margin-top:6px;">
                        ${vols.map((v, idx) => {
                            const vInfo = _parseVolumeInfo(v.original_filename || v.filename || '');
                            const vLabel = vInfo.volNum ? `第${vInfo.volNum}卷` : (vInfo.isSideStory ? vInfo.label : `第${idx + 1}卷`);
                            const cleanVName = _cleanDisplayProjectTitle(v.original_filename || v.filename || v.id);
                            return `
                                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 10px;background:var(--bg-canvas);border:1px solid var(--border-hairline);border-radius:6px;">
                                    <span style="font-size:12.5px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"><strong>#${idx + 1}</strong> · ${escapeHtml(vLabel)} · ${escapeHtml(cleanVName)}</span>
                                    <div style="display:flex;gap:4px;flex-shrink:0;">
                                        <button type="button" class="btn btn-secondary btn-sm" style="padding:2px 8px;" onclick="moveSeriesVolume('${sid}', ${idx}, -1)" ${idx === 0 ? 'disabled' : ''}>↑</button>
                                        <button type="button" class="btn btn-secondary btn-sm" style="padding:2px 8px;" onclick="moveSeriesVolume('${sid}', ${idx}, 1)" ${idx === vols.length - 1 ? 'disabled' : ''}>↓</button>
                                    </div>
                                </div>
                            `;
                        }).join('')}
                        <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:4px;">
                            <button type="button" class="btn btn-secondary btn-sm" onclick="toggleSeriesOrderEditor('${sid}', false)">取消</button>
                            <button type="button" class="btn btn-primary btn-sm" onclick="saveSeriesVolumeOrder('${sid}')">儲存卷序</button>
                        </div>
                       </div>`;
                } else {
                    const chips = vols.map((v, idx) => {
                        const vp = v.progress || {};
                        const vpct = Number(vp.percent || 0);
                        const vtag = v.status === 'completed' ? '✓ 完成' : (vpct > 0 ? `${vpct}%` : _statusLabel(v.status));
                        const vInfo = _parseVolumeInfo(v.original_filename || v.filename || '');
                        const vLabel = vInfo.volNum ? `第${vInfo.volNum}卷` : (vInfo.isSideStory ? vInfo.label : `第${idx + 1}卷`);
                        return `<span class="badge ${v.status === 'completed' ? 'badge-completed' : ''}" style="font-size:11px;padding:3px 7px;" title="${escapeHtml(v.filename)}">${escapeHtml(vLabel)} · ${vtag}</span>`;
                    }).join('');
                    volsBlockHtml = (allDone && vols.length > 4)
                        ? `<details class="proj-vols-details"><summary class="proj-vols-summary">檢視各卷進度（${vols.length} 卷皆已完成） ▾</summary><div class="project-series-vols" style="margin-top:8px;">${chips}</div></details>`
                        : `<div class="project-series-vols">${chips}</div>`;
                }

                const canMergeEpub = hasAnyResult && vols.filter(_isCompletedMergeableProject).length >= 2;
                const quickActionBtn = !allDone && stage.targetPage === 'translate'
                    ? `<button type="button" class="btn btn-secondary btn-sm" onclick="resumeSeriesTranslation('${sid}')">連續翻譯剩餘卷</button>`
                    : (canMergeEpub
                        ? `<button type="button" class="btn btn-secondary btn-sm" onclick="loadSeriesIntoEpubMerger('${sid}', true)">下載合併 EPUB</button>`
                        : (hasAnyResult
                            ? `<button type="button" class="btn btn-secondary btn-sm" onclick="downloadSeriesZip('${sid}')">下載全部 ZIP</button>`
                            : ''));

                const seriesMenuItems = [
                    { label: '02 全部提取術語', onclick: `openSeriesForExtraction('${sid}')` },
                ];
                if (!allDone) seriesMenuItems.push({ label: '04 連續翻譯剩餘卷', onclick: `resumeSeriesTranslation('${sid}')` });
                if (doneCount > 0) {
                    seriesMenuItems.push({ label: '05 一次校對所有卷', onclick: `openSeriesQuality('${sid}')` });
                    seriesMenuItems.push({ label: '譯後整理 / 補對話引號', onclick: `openSeriesInPostReplace('${sid}', 'quotes')` });
                }
                seriesMenuItems.push({ label: 'AI 閱讀與全書助手', onclick: `openSeriesInAssistant('${sid}')` });
                seriesMenuItems.push({ label: '編輯目錄 / 轉 EPUB', onclick: `openSeriesInTocEditor('${sid}')` });
                if (vols.length >= 2) seriesMenuItems.push({ label: '調整卷序', onclick: `toggleSeriesOrderEditor('${sid}')` });
                if (canMergeEpub) {
                    seriesMenuItems.push({ label: '一鍵無損合併 EPUB', onclick: `loadSeriesIntoEpubMerger('${sid}', true)` });
                    seriesMenuItems.push({ label: '調順序後合併 EPUB', onclick: `loadSeriesIntoEpubMerger('${sid}', false)` });
                }
                if (hasAnyResult) {
                    seriesMenuItems.push({ label: '下載全部 ZIP（分卷壓縮）', onclick: `downloadSeriesZip('${sid}')` });
                }
                seriesMenuItems.push({ label: '重新命名合集', onclick: `startSeriesRename('${sid}')` });
                seriesMenuItems.push({ label: '拆分為單卷', onclick: `ungroupSeries('${sid}')` });
                seriesMenuItems.push('divider');
                seriesMenuItems.push({ label: '刪除整套合集', onclick: `deleteSavedSeries('${sid}')`, danger: true });

                const isRenamingSeries = (_renamingSeriesId === entry.seriesId);
                const seriesTitleHtml = isRenamingSeries
                    ? `<div class="proj-rename-row" onclick="event.stopPropagation()">
                           <input type="text" class="form-input proj-rename-input" id="renameSeriesInput_${sid}" value="${escapeHtml(_cleanDisplayProjectTitle(entry.title))}" placeholder="輸入合集名稱" onkeydown="onRenameKeydown(event, 'series', '${sid}')">
                           <button type="button" class="btn btn-secondary btn-sm" id="btnTranslateSeriesTitle_${sid}" title="用翻譯 API 自動轉為「中文書名 原書名」" onclick="translateRenameTitle('series', '${sid}')">AI 譯書名</button>
                           <button type="button" class="btn btn-primary btn-sm" onclick="submitSeriesRename('${sid}')">儲存</button>
                           <button type="button" class="btn btn-secondary btn-sm" onclick="cancelProjectRename()">取消</button>
                       </div>`
                    : `<div class="project-card-title-row">
                           <span class="project-card-title">${escapeHtml(_cleanDisplayProjectTitle(entry.title))}</span>
                           <button type="button" class="btn-icon-inline" title="重新命名合集" onclick="event.stopPropagation(); startSeriesRename('${sid}')">✎</button>
                       </div>`;

                return `
                    <div class="file-item project-card project-series-card${isLoaded ? ' project-card-active' : ''}">
                        <div class="project-card-header">
                            ${seriesTitleHtml}
                            <div class="project-card-meta">
                                <span class="badge ${stage.badgeClass}">${escapeHtml(stage.stepLabel)}</span>
                                ${isLoaded ? '<span class="badge badge-completed">✓ 已載入</span>' : ''}
                                ${gapBadge}
                                <span>合集 · 共 ${vols.length} 卷 · ${escapeHtml(stage.stepHint)}</span>
                            </div>
                        </div>
                        <div class="project-card-actions" onclick="event.stopPropagation()">
                            <button type="button" class="btn btn-primary btn-sm" onclick="loadSeriesToStage('${sid}')">載入專案</button>
                            ${quickActionBtn}
                            ${_buildMoreMenuHtml(seriesMenuItems)}
                        </div>
                        ${volsBlockHtml}
                    </div>
                `;
            }

            const p = entry.project;
            const prog = p.progress || {};
            const meta = p.meta || {};
            const percent = Number(prog.percent || 0);
            const stage = _describeProjectStage(p);
            const isLoaded = state.currentProjectId === p.id && !state.currentSeriesId;
            const pid = escapeHtml(p.id);
            const isChecked = (state.selectedProjectIdsToGroup || []).includes(p.id);
            const cleanName = _cleanDisplayProjectTitle(p.original_filename || p.filename);

            const quickActionBtn = (p.status === 'completed' && meta.result_file)
                ? `<button type="button" class="btn btn-secondary btn-sm" onclick="downloadProjectResult('${pid}')">下載</button>`
                : (p.status !== 'completed' && (percent > 0 || Number(p.glossary_count || 0) > 0)
                    ? `<button type="button" class="btn btn-secondary btn-sm" onclick="resumeProject('${pid}')">繼續翻譯</button>`
                    : '');

            const projMenuItems = [
                { label: '02 術語提取 / 編輯術語', onclick: `openProjectForExtraction('${pid}')` }
            ];
            if (p.status === 'completed') {
                projMenuItems.push({ label: '05 漏翻與質量校對', onclick: `openProjectQuality('${pid}')` });
            } else {
                projMenuItems.push({ label: '04 繼續翻譯', onclick: `resumeProject('${pid}')` });
            }
            if (p.status === 'completed' || meta.result_file) {
                projMenuItems.push({ label: '譯後整理 / 補對話引號', onclick: `openProjectInPostReplace('${pid}', 'quotes')` });
            }
            projMenuItems.push({ label: 'AI 閱讀與全書助手', onclick: `openProjectInAssistant('${pid}')` });
            projMenuItems.push({ label: '目錄 / 封面 / 轉 EPUB', onclick: `openProjectInTocEditor('${pid}')` });
            projMenuItems.push({ label: '重新命名', onclick: `startProjectRename('${pid}')` });
            projMenuItems.push('divider');
            projMenuItems.push({ label: '刪除專案', onclick: `deleteSavedProject('${pid}')`, danger: true });

            const isRenamingProj = (_renamingProjectId === p.id);
            const editableBaseName = _stripProjectExt(cleanName);
            const projTitleInner = isRenamingProj
                ? `<div class="proj-rename-row" onclick="event.stopPropagation()">
                       <input type="text" class="form-input proj-rename-input" id="renameProjInput_${pid}" value="${escapeHtml(editableBaseName)}" placeholder="輸入專案名稱" onkeydown="onRenameKeydown(event, 'project', '${pid}')">
                       <button type="button" class="btn btn-secondary btn-sm" id="btnTranslateProjTitle_${pid}" title="用翻譯 API 自動轉為「中文書名 原書名」" onclick="translateRenameTitle('project', '${pid}')">AI 譯書名</button>
                       <button type="button" class="btn btn-primary btn-sm" onclick="submitProjectRename('${pid}')">儲存</button>
                       <button type="button" class="btn btn-secondary btn-sm" onclick="cancelProjectRename()">取消</button>
                   </div>`
                : `<span class="project-card-title" title="${escapeHtml(p.filename)}">${escapeHtml(cleanName)}</span>
                   <button type="button" class="btn-icon-inline" title="重新命名專案" onclick="event.stopPropagation(); startProjectRename('${pid}')">✎</button>`;

            return `
                <div class="file-item project-card${isLoaded ? ' project-card-active' : ''}">
                    <div class="project-card-header">
                        <div class="project-card-title-row">
                            <input type="checkbox" class="proj-merge-cb" value="${pid}" ${isChecked ? 'checked' : ''} onchange="onToggleProjectMergeCheck('${pid}', this.checked)" onclick="event.stopPropagation()" title="勾選以合併為單一專案">
                            ${projTitleInner}
                        </div>
                        <div class="project-card-meta">
                            <span class="badge ${stage.badgeClass}">${escapeHtml(stage.stepLabel)}</span>
                            ${isLoaded ? '<span class="badge badge-completed">✓ 已載入</span>' : ''}
                            <span>${escapeHtml((p.file_type || '').toUpperCase())}</span>
                            <span>${escapeHtml(stage.stepHint)}</span>
                        </div>
                    </div>
                    <div class="project-card-actions" onclick="event.stopPropagation()">
                        <button type="button" class="btn btn-primary btn-sm" onclick="loadProjectToStage('${pid}')">載入專案</button>
                        ${quickActionBtn}
                        ${_buildMoreMenuHtml(projMenuItems)}
                    </div>
                </div>
            `;
        }).join('');
    }
    _updateMergeToolbar();
    _refreshEpubMergeProjectSelect();
}

let _editingSeriesOrderSid = '';
const _pendingSeriesOrderIds = {};
let _renamingProjectId = '';
let _renamingSeriesId = '';

function _stripProjectExt(name) {
    return String(name || '').replace(/\.(epub|txt)$/i, '').trim();
}

function startProjectRename(projectId) {
    _renamingSeriesId = '';
    _renamingProjectId = String(projectId || '').trim();
    renderSavedProjects();
    requestAnimationFrame(() => {
        const input = document.getElementById(`renameProjInput_${_renamingProjectId}`);
        if (input) {
            input.focus();
            input.select();
        }
    });
}

function startSeriesRename(seriesId) {
    _renamingProjectId = '';
    _renamingSeriesId = String(seriesId || '').trim();
    renderSavedProjects();
    requestAnimationFrame(() => {
        const input = document.getElementById(`renameSeriesInput_${_renamingSeriesId}`);
        if (input) {
            input.focus();
            input.select();
        }
    });
}

function cancelProjectRename() {
    _renamingProjectId = '';
    _renamingSeriesId = '';
    renderSavedProjects();
}

function onRenameKeydown(event, kind, targetId) {
    if (!event) return;
    if (event.key === 'Enter') {
        event.preventDefault();
        if (kind === 'series') submitSeriesRename(targetId);
        else submitProjectRename(targetId);
    } else if (event.key === 'Escape') {
        event.preventDefault();
        cancelProjectRename();
    }
}

async function translateRenameTitle(kind, targetId) {
    const inputId = kind === 'series' ? `renameSeriesInput_${targetId}` : `renameProjInput_${targetId}`;
    const btnId = kind === 'series' ? `btnTranslateSeriesTitle_${targetId}` : `btnTranslateProjTitle_${targetId}`;
    const input = document.getElementById(inputId);
    const btn = document.getElementById(btnId);
    const rawTitle = input ? input.value.trim() : '';
    if (!rawTitle) {
        showToast('請先輸入要翻譯的書名');
        input?.focus();
        return;
    }
    const prevLabel = btn ? btn.textContent : '';
    if (btn) {
        btn.disabled = true;
        btn.textContent = '翻譯中...';
    }
    try {
        const settings = (typeof getCurrentSettings === 'function' ? getCurrentSettings() : (state.settings || {}));
        const inlineKey = (typeof getStageSessionKey === 'function') ? getStageSessionKey('translate') : '';
        const apiConfigId = inlineKey ? '' : (document.getElementById('translateApiConfigSelect')?.value || settings.translate_api_config_id || '');
        const resp = await apiFetch('/api/projects/translate-title', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            byokRole: 'translate',
            body: JSON.stringify({
                title: rawTitle,
                project_id: kind === 'project' ? targetId : undefined,
                api_config_id: apiConfigId || undefined,
                base_url: document.getElementById('translateApiUrl')?.value.trim() || settings.translate_api_url || '',
                model: document.getElementById('translateApiModel')?.value.trim() || settings.translate_api_model || '',
                output_language: settings.output_language || 'zh-HK',
            }),
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '書名翻譯失敗');
        }
        if (input && data.combined_title) {
            input.value = data.combined_title;
            input.focus();
        }
        if (data.note === 'already_bilingual' || data.note === 'already_chinese') {
            showToast('此書名已包含中文，無需重複翻譯');
        } else {
            showToast(`已填入「${data.combined_title}」，確認後按「儲存」即可！`);
        }
    } catch (e) {
        showToast('書名翻譯失敗：' + e.message);
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = prevLabel || 'AI 譯書名';
        }
    }
}

async function submitProjectRename(projectId) {
    const input = document.getElementById(`renameProjInput_${projectId}`);
    const rawName = input ? input.value.trim() : '';
    if (!rawName) {
        showToast('請輸入新的專案名稱');
        input?.focus();
        return;
    }
    try {
        const resp = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/rename`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name: rawName })
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '重新命名失敗');
        }
        const newFilename = data.filename || rawName;
        _renamingProjectId = '';
        if (state.currentProjectId === projectId && !state.currentSeriesId) {
            const p = (state.projects || []).find(x => x.id === projectId) || { status: 'uploaded' };
            const stage = _describeProjectStage(p);
            (state.files || []).forEach(f => {
                if (f.projectId === projectId) f.name = newFilename;
            });
            updateLoadedProjectFileBanner(`${_cleanDisplayProjectTitle(newFilename)}（${stage.stepLabel}）`);
        }
        await loadSavedProjects();
        if (typeof renderAssistantScopePicker === 'function') renderAssistantScopePicker();
        showToast(`已重新命名為「${_cleanDisplayProjectTitle(newFilename)}」`);
    } catch (e) {
        showToast('重新命名失敗: ' + e.message);
    }
}

async function submitSeriesRename(seriesId) {
    const input = document.getElementById(`renameSeriesInput_${seriesId}`);
    const rawTitle = input ? input.value.trim() : '';
    if (!rawTitle) {
        showToast('請輸入新的合集名稱');
        input?.focus();
        return;
    }
    try {
        const resp = await apiFetch(`/api/projects/series/${encodeURIComponent(seriesId)}/rename`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ series_title: rawTitle })
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '重新命名合集失敗');
        }
        const newTitle = data.series_title || rawTitle;
        _renamingSeriesId = '';
        await loadSavedProjects();
        if (state.currentSeriesId === seriesId) {
            const entry = _getSeriesEntry(seriesId);
            if (entry) {
                const stage = _describeSeriesStage(entry.volumes);
                updateLoadedProjectFileBanner(`${_cleanDisplayProjectTitle(newTitle)}（共 ${entry.volumes.length} 卷 · ${stage.stepLabel}）`);
            }
        }
        if (typeof renderAssistantScopePicker === 'function') renderAssistantScopePicker();
        showToast(`合集已重新命名為「${_cleanDisplayProjectTitle(newTitle)}」`);
    } catch (e) {
        showToast('重新命名合集失敗: ' + e.message);
    }
}

function toggleSeriesOrderEditor(seriesId, forceOpen = null) {
    const open = forceOpen !== null ? Boolean(forceOpen) : (_editingSeriesOrderSid !== seriesId);
    if (!open) {
        _editingSeriesOrderSid = '';
        delete _pendingSeriesOrderIds[seriesId];
        renderSavedProjectsList();
        return;
    }
    const entry = _getSeriesEntry(seriesId);
    if (!entry) return;
    _editingSeriesOrderSid = seriesId;
    _pendingSeriesOrderIds[seriesId] = entry.volumes.map(v => v.id);
    renderSavedProjectsList();
}

function moveSeriesVolume(seriesId, idx, delta) {
    const entry = _getSeriesEntry(seriesId);
    if (!entry) return;
    const ids = _pendingSeriesOrderIds[seriesId] || entry.volumes.map(v => v.id);
    const next = idx + delta;
    if (idx < 0 || next < 0 || next >= ids.length) return;
    const [item] = ids.splice(idx, 1);
    ids.splice(next, 0, item);
    _pendingSeriesOrderIds[seriesId] = ids;
    // Reflect tentative order on state.projects meta.volume_index for immediate re-render
    ids.forEach((pid, pos) => {
        const p = (state.projects || []).find(x => x.id === pid);
        if (p) p.meta = { ...(p.meta || {}), volume_index: pos + 1 };
    });
    renderSavedProjectsList();
}

async function saveSeriesVolumeOrder(seriesId) {
    const entry = _getSeriesEntry(seriesId);
    const ids = _pendingSeriesOrderIds[seriesId] || (entry ? entry.volumes.map(v => v.id) : []);
    if (!ids.length) return;
    try {
        if (state.authStatus && state.authStatus.authenticated) {
            const resp = await apiFetch('/api/projects/series/reorder', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ series_id: seriesId, ordered_project_ids: ids }),
            });
            const data = await resp.json();
            if (!resp.ok || data.status !== 'success') {
                throw new Error(data.error || '儲存卷序失敗');
            }
        }
        ids.forEach((pid, pos) => {
            const p = (state.projects || []).find(x => x.id === pid);
            if (p) p.meta = { ...(p.meta || {}), volume_index: pos + 1 };
        });
        _editingSeriesOrderSid = '';
        delete _pendingSeriesOrderIds[seriesId];
        renderSavedProjectsList();
        showToast('已更新合集各卷順序');
    } catch (e) {
        showToast(e.message || '儲存卷序失敗');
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

async function openProjectForExtraction(projectId, targetPage = 'glossary-extract') {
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
        state.currentSeriesId = (meta.series_id || '').trim() || null;
        state.glossary = data.glossary || [];
        if (proj.status === 'completed' || meta.result_file) {
            state.lastTranslateTaskId = projectId;
            state.completedBatchTasks = [];
            localStorage.setItem('last_translate_task_id', projectId);
        }
        setFileType(fileType);

        if (fileId || filename) {
            state.files = [{
                name: filename || '未命名文稿',
                path: fileId,
                fileId,
                size: 0,
                type: fileType,
                projectId,
                seriesId: state.currentSeriesId
            }];
        } else {
            state.files = [];
        }

        // Auto-inherit glossary by default if this volume belongs to or matches a series that already has glossary terms
        if (state.glossary.length === 0 && state.authStatus.authenticated) {
            const entries = _groupProjectsIntoDisplayEntries(state.projects || []);
            const curBase = _stripVolumeSuffixForBase(_cleanDisplayProjectTitle(filename)).toLowerCase();
            let matchedSeries = state.currentSeriesId
                ? entries.find(e => e.kind === 'series' && e.seriesId === state.currentSeriesId && e.volumes.some(v => Number(v.glossary_count || 0) > 0))
                : null;
            if (!matchedSeries && curBase) {
                matchedSeries = entries.find(e => {
                    if (e.kind !== 'series') return false;
                    if (!e.volumes.some(v => Number(v.glossary_count || 0) > 0)) return false;
                    const eb = _stripVolumeSuffixForBase(e.title || '').toLowerCase();
                    return eb && (eb === curBase || curBase.includes(eb) || eb.includes(curBase));
                });
            }
            if (matchedSeries) {
                try {
                    const inhResp = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/inherit-glossary`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ source_series_id: matchedSeries.seriesId, mode: 'merge', recount: true }),
                    });
                    const inhData = await inhResp.json().catch(() => ({}));
                    if (inhResp.ok && inhData.status === 'success' && Array.isArray(inhData.glossary) && inhData.glossary.length > 0) {
                        state.glossary = inhData.glossary;
                        showToast(`已預設從系列繼承 ${state.glossary.length} 個術語（可直接前往翻譯）`);
                    }
                } catch (e) {}
            }
        }

        const stage = _describeProjectStage({ ...proj, glossary_count: state.glossary.length });
        const destPage = targetPage || stage.targetPage || 'glossary-extract';

        renderFileList();
        const bannerTitle = filename
            ? `${_cleanDisplayProjectTitle(filename)}（${stage.stepLabel}）`
            : stage.stepLabel;
        updateLoadedProjectFileBanner(bannerTitle);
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
        if (typeof refreshInheritGlossaryOptions === 'function') refreshInheritGlossaryOptions();
        if (typeof updateExtractIncrementalUI === 'function') updateExtractIncrementalUI();
        updateUI();
        renderSavedProjects();
        closeSidebar();

        if (destPage === 'files') {
            if (state.currentPage !== 'files') navigateTo('files');
            document.getElementById('step01ProjectFileBanner')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            showToast(`已載入「${_cleanDisplayProjectTitle(filename)}」· ${stage.stepLabel}，可使用上方工具或「更多」選單`);
        } else {
            navigateTo(destPage);
            document.getElementById(`page-${destPage}`)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
            showToast(filename ? `已載入「${_cleanDisplayProjectTitle(filename)}」· ${stage.stepLabel}` : `已載入專案 · ${stage.stepLabel}`);
        }
    } catch (e) {
        showToast('載入專案失敗: ' + e.message);
    }
}

async function loadProjectToStage(projectId) {
    const p = (state.projects || []).find(item => item.id === projectId);
    const stage = _describeProjectStage(p || { status: 'uploaded' });
    return openProjectForExtraction(projectId, stage.targetPage);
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
        const trPromptSub = typeof getStagePromptSubmission === 'function'
            ? getStagePromptSubmission('translate')
            : {
                prompt_id: document.getElementById('translatePromptSelect')?.value || undefined,
                custom_prompt: document.getElementById('translatePrompt')?.value || '',
                use_system_default: false
            };
        const stageUrl = document.getElementById('translateApiUrl')?.value.trim() || settings.translate_api_url;
        const stageModel = document.getElementById('translateApiModel')?.value.trim() || settings.translate_api_model;
        const response = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/resume`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            byokRole: 'translate',
            body: JSON.stringify({
                api_config_id: selectedApiConfigId || undefined,
                prompt_id: trPromptSub.prompt_id,
                base_url: stageUrl,
                model: stageModel,
                custom_prompt: trPromptSub.custom_prompt,
                use_system_default: trPromptSub.use_system_default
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

function _getSeriesEntry(seriesId) {
    return _groupProjectsIntoDisplayEntries(state.projects)
        .find(e => e.kind === 'series' && e.seriesId === seriesId) || null;
}

async function _loadSeriesIntoWorkspace(seriesId) {
    const entry = _getSeriesEntry(seriesId);
    if (!entry || !entry.volumes.length) {
        throw new Error('找不到該合集專案');
    }
    const vols = entry.volumes;
    const loadedFiles = [];
    let sharedGlossary = [];

    for (let idx = 0; idx < vols.length; idx++) {
        const v = vols[idx];
        const response = await apiFetch(`/api/projects/${encodeURIComponent(v.id)}`);
        const data = await response.json();
        if (!response.ok || data.status !== 'success') {
            throw new Error(data.error || `載入第 ${idx + 1} 卷失敗`);
        }
        const proj = data.project || {};
        const meta = proj.meta || {};
        const filename = proj.original_filename || proj.filename || v.filename || `第 ${idx + 1} 卷`;
        const fileId = proj.file_id || meta.file_path || '';
        const fileType = proj.file_type || (filename.toLowerCase().endsWith('.txt') ? 'txt' : 'epub');
        if ((!sharedGlossary || sharedGlossary.length === 0) && Array.isArray(data.glossary) && data.glossary.length > 0) {
            sharedGlossary = data.glossary;
        }
        loadedFiles.push({
            name: filename,
            path: fileId,
            fileId,
            size: 0,
            type: fileType,
            projectId: v.id,
            seriesId,
            seriesTitle: entry.title
        });
    }

    state.currentProjectId = vols[0].id;
    state.currentSeriesId = seriesId;
    state.glossary = sharedGlossary;
    state.files = loadedFiles;
    setFileType(loadedFiles[0].type || 'epub');

    renderFileList();
    updateLoadedProjectFileBanner(`${entry.title}（共 ${loadedFiles.length} 卷）`);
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
        if (typeof renderGlossaryList === 'function') renderGlossaryList();
        document.getElementById('glossaryResult')?.classList.remove('hidden');
    }
    clearStageResumeState(null);
    if (typeof refreshInheritGlossaryOptions === 'function') refreshInheritGlossaryOptions();
    if (typeof updateExtractIncrementalUI === 'function') updateExtractIncrementalUI();
    updateUI();
    return entry;
}

function refreshInheritGlossaryOptions() {
    const sel = document.getElementById('inheritGlossarySelect');
    const box = document.getElementById('inheritGlossaryBox');
    const hint = document.getElementById('inheritGlossaryHint');
    const statusTag = document.getElementById('inheritGlossaryStatusTag');
    const directBtn = document.getElementById('btnDirectTranslateAfterInherit');
    if (!sel || !box) return;

    const entries = _groupProjectsIntoDisplayEntries(state.projects || []);
    const options = [];
    entries.forEach(e => {
        if (e.kind === 'series') {
            if (state.currentSeriesId && e.seriesId === state.currentSeriesId) return;
            const withGlossary = e.volumes.find(v => Number(v.glossary_count || 0) > 0);
            if (withGlossary) {
                const cnt = e.volumes.reduce((m, v) => Math.max(m, Number(v.glossary_count || 0)), 0);
                options.push({
                    value: `series:${e.seriesId}`,
                    label: `合集「${e.title}」（共 ${e.volumes.length} 卷 · ${cnt} 詞）`,
                    baseTitle: _stripVolumeSuffixForBase(e.title || ''),
                    count: cnt
                });
            }
        } else if (e.project) {
            const p = e.project;
            const cnt = Number(p.glossary_count || 0);
            if (cnt > 0 && p.id !== state.currentProjectId) {
                const cleanName = _cleanDisplayProjectTitle(p.original_filename || p.filename || '未命名');
                options.push({
                    value: `project:${p.id}`,
                    label: `單卷「${cleanName}」（${cnt} 詞）`,
                    baseTitle: _stripVolumeSuffixForBase(cleanName),
                    count: cnt
                });
            }
        }
    });

    const prevVal = sel.value;
    sel.innerHTML = '<option value="">選擇已完成校對的卷或合集術語表...</option>' + options.map(o =>
        `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`
    ).join('');

    const curFileName = (state.files && state.files[0] && state.files[0].name) || '';
    const curBase = _stripVolumeSuffixForBase(_cleanDisplayProjectTitle(curFileName)).toLowerCase();
    const matchedOpt = curBase
        ? options.find(o => {
            const ob = (o.baseTitle || '').toLowerCase();
            return ob && (ob === curBase || curBase.includes(ob) || ob.includes(curBase));
        })
        : null;

    if (prevVal && options.some(o => o.value === prevVal)) {
        sel.value = prevVal;
    } else if (matchedOpt) {
        sel.value = matchedOpt.value;
    }

    if (statusTag) {
        statusTag.textContent = (state.glossary && state.glossary.length > 0)
            ? `✓ 已預設載入／繼承 ${state.glossary.length} 個術語`
            : (options.length > 0 ? `${options.length} 份可沿用` : '尚無可沿用專案');
    }
    const proceedBtn = document.getElementById('btnExtractProceedTranslate');
    const extractBtn = document.getElementById('btnExtract');
    const hasTerms = Boolean(state.glossary && state.glossary.length > 0);
    if (directBtn) {
        directBtn.classList.toggle('hidden', !hasTerms);
    }
    if (proceedBtn) {
        proceedBtn.classList.toggle('hidden', !hasTerms);
        if (hasTerms) {
            proceedBtn.textContent = `使用已繼承 ${state.glossary.length} 個術語，直接前往 04 翻譯`;
        }
    }
    if (extractBtn) {
        extractBtn.classList.toggle('btn-primary', !hasTerms);
        extractBtn.classList.toggle('btn-secondary', hasTerms);
        const span = extractBtn.querySelector('span');
        const label = hasTerms ? '重新提取術語（可選）' : '開始提取術語';
        if (span) span.textContent = label;
        else extractBtn.textContent = label;
    }
    if (hint) {
        if (matchedOpt && (!state.glossary || state.glossary.length === 0)) {
            hint.textContent = `偵測到同系列「${matchedOpt.label}」，點擊「沿用並套用」即可直接跳去 04 翻譯，無需重頭提取或校對。`;
            hint.classList.remove('hidden');
        } else {
            hint.classList.add('hidden');
        }
    }
    const inheritBtn = document.getElementById('btnInheritGlossary');
    if (inheritBtn) {
        inheritBtn.disabled = options.length === 0;
    }
}

async function applyInheritedGlossary() {
    const sel = document.getElementById('inheritGlossarySelect');
    const val = sel ? sel.value : '';
    if (!val) {
        showToast('請先選擇要沿用的來源術語表');
        return;
    }
    if (!state.currentProjectId) {
        showToast('請先上傳或開啟目標專案檔案');
        return;
    }
    const [kind, rawId] = val.split(':');
    const payload = {
        mode: 'merge',
        recount: true,
        target_project_ids: _getUploadedProjectIds()
    };
    if (kind === 'series') payload.source_series_id = rawId;
    else payload.source_project_id = rawId;

    const btn = document.getElementById('btnInheritGlossary');
    if (btn) btn.disabled = true;
    try {
        const resp = await apiFetch(`/api/projects/${encodeURIComponent(state.currentProjectId)}/inherit-glossary`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '沿用術語表失敗');
        }
        state.glossary = data.glossary || [];
        state.glossaryReviewSummary = null;
        if (typeof setGlossaryDirty === 'function') setGlossaryDirty(false);
        if (typeof renderGlossaryList === 'function') renderGlossaryList();
        document.getElementById('glossaryResult')?.classList.toggle('hidden', state.glossary.length === 0);
        if (typeof syncGlossaryReviewState === 'function') {
            syncGlossaryReviewState({ showResult: state.glossary.length > 0 });
        }
        if (typeof updateExtractIncrementalUI === 'function') updateExtractIncrementalUI();
        refreshInheritGlossaryOptions();
        showToast(`已沿用 ${data.inherited_count || state.glossary.length} 個術語（已鎖定譯名），可直接前往 04 翻譯或勾選僅補充新詞！`);
    } catch (e) {
        showToast('沿用術語表失敗: ' + e.message);
    } finally {
        if (btn) btn.disabled = false;
    }
}

async function openSeriesForExtraction(seriesId, targetPage = 'glossary-extract') {
    try {
        const entry = await _loadSeriesIntoWorkspace(seriesId);
        const vols = entry.volumes || [];
        const completed = vols.filter(v => v.status === 'completed' || (v.meta && v.meta.result_file));
        if (completed.length > 0) {
            state.completedBatchTasks = completed.map(v => ({
                taskId: v.id,
                projectId: v.id,
                title: v.filename,
                fileType: v.file_type || 'epub',
                resultFile: (v.meta && v.meta.result_file) || '',
                stats: {}
            }));
            state.lastTranslateTaskId = completed[completed.length - 1].id;
            localStorage.setItem('last_translate_task_id', state.lastTranslateTaskId);
        }
        const stage = _describeSeriesStage(vols);
        const destPage = targetPage || stage.targetPage || 'glossary-extract';
        updateLoadedProjectFileBanner(`${_cleanDisplayProjectTitle(entry.title)}（共 ${vols.length} 卷 · ${stage.stepLabel}）`);
        renderSavedProjects();
        closeSidebar();
        if (destPage === 'files') {
            if (state.currentPage !== 'files') navigateTo('files');
            document.getElementById('step01ProjectFileBanner')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            showToast(`已載入合集「${_cleanDisplayProjectTitle(entry.title)}」· ${stage.stepLabel}`);
        } else {
            navigateTo(destPage);
            document.getElementById(`page-${destPage}`)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
            showToast(`已載入合集「${_cleanDisplayProjectTitle(entry.title)}」· ${stage.stepLabel}`);
        }
    } catch (e) {
        showToast('載入合集失敗: ' + e.message);
    }
}

async function loadSeriesToStage(seriesId) {
    const entry = _getSeriesEntry(seriesId);
    const stage = _describeSeriesStage(entry ? entry.volumes : []);
    return openSeriesForExtraction(seriesId, stage.targetPage);
}

async function resumeSeriesTranslation(seriesId) {
    if (!hasAnyKeyForRole('translate')) {
        showToast('請先設定翻譯 API 金鑰');
        openAccessModal('translate');
        return;
    }
    try {
        const entry = await _loadSeriesIntoWorkspace(seriesId);
        const vols = entry.volumes;
        const pendingIndices = [];
        state.completedBatchTasks = [];
        state.translateQueue = vols.map((v, idx) => {
            if (v.status === 'completed') {
                state.completedBatchTasks.push({
                    taskId: v.id,
                    projectId: v.id,
                    title: v.filename,
                    fileType: v.file_type || 'epub',
                    resultFile: (v.meta && v.meta.result_file) || '',
                    stats: {}
                });
                return { index: idx, name: v.filename, status: 'completed', detail: '完成' };
            }
            pendingIndices.push(idx);
            return { index: idx, name: v.filename, status: 'pending', detail: '' };
        });

        closeSidebar();
        navigateTo('translate');
        if (typeof renderTranslateQueue === 'function') renderTranslateQueue();

        if (pendingIndices.length === 0) {
            showToast('此合集全部卷都已完成翻譯');
            return;
        }
        showToast(`開始連續翻譯「${entry.title}」剩餘 ${pendingIndices.length} 卷`);
        await _runTranslateFileQueue(pendingIndices, false);
    } catch (e) {
        showToast('繼續翻譯失敗: ' + e.message);
    }
}

function openSeriesQuality(seriesId) {
    const entry = _getSeriesEntry(seriesId);
    if (!entry) return;
    const completedIds = entry.volumes.filter(v => v.status === 'completed').map(v => v.id);
    const ids = completedIds.length > 0 ? completedIds : entry.volumes.map(v => v.id);
    if (ids.length === 0) return;
    state.lastTranslateTaskId = ids[ids.length - 1];
    localStorage.setItem('last_translate_task_id', state.lastTranslateTaskId);
    const query = ids.length > 1
        ? `task_ids=${encodeURIComponent(ids.join(','))}`
        : `task_id=${encodeURIComponent(ids[0])}`;
    window.open(`quality_checker.html?${query}`, '_blank');
}

function downloadSeriesZip(seriesId) {
    const entry = _getSeriesEntry(seriesId);
    if (!entry) return;
    const ids = entry.volumes
        .filter(v => (v.meta && v.meta.result_file) || v.status === 'completed')
        .map(v => v.id);
    if (ids.length === 0) {
        showToast('尚無已完成翻譯的卷可供下載');
        return;
    }
    const strippedTitle = (entry.title || '')
        .replace(/\s*[\(（]\s*1\s*[～~\-]\s*\d+\s*卷\s*[\)）]$/, '')
        .trim() || entry.title || 'translated_volumes';
    const cleanTitle = strippedTitle.replace(/[\\/:*?"<>|]+/g, '_');
    return _triggerAuthenticatedDownload('/api/download-batch-zip', `${cleanTitle}.zh.zip`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            task_ids: ids,
            archive_name: cleanTitle
        })
    });
}

async function ungroupSeries(seriesId) {
    if (!confirm('確定要將此合集拆分為獨立的單卷專案嗎？（不會刪除任何翻譯進度與術語表）')) return;
    try {
        const resp = await apiFetch('/api/projects/ungroup', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ series_id: seriesId })
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '拆分失敗');
        }
        if (state.currentSeriesId === seriesId) state.currentSeriesId = null;
        showToast('已拆分為單卷專案');
        await loadSavedProjects();
    } catch (e) {
        showToast('拆分失敗: ' + e.message);
    }
}

async function deleteSavedSeries(seriesId) {
    const entry = _getSeriesEntry(seriesId);
    const count = entry ? entry.volumes.length : 0;
    if (!confirm(`確定要刪除此合集專案及底下全部 ${count} 卷的斷點紀錄與術語表嗎？`)) return;
    try {
        const resp = await apiFetch(`/api/projects/series/${encodeURIComponent(seriesId)}`, {
            method: 'DELETE'
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '刪除失敗');
        }
        const deleted = new Set(data.deleted_ids || []);
        if (state.currentProjectId && deleted.has(state.currentProjectId)) state.currentProjectId = null;
        if (state.currentSeriesId === seriesId) state.currentSeriesId = null;
        showToast(`已刪除合集專案（共 ${deleted.size} 卷）`);
        await loadSavedProjects();
    } catch (e) {
        showToast('刪除失敗: ' + e.message);
    }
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
    return _triggerAuthenticatedDownload(`/api/download-result/${encodeURIComponent(projectId)}`);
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

function _renderUploadVerificationChecklist(failedNames = [], inheritedCount = 0) {
    const box = document.getElementById('uploadVerificationChecklist');
    if (!box) return;
    if (!state.files || state.files.length === 0) {
        box.classList.add('hidden');
        box.innerHTML = '';
        return;
    }

    const gap = _detectVolumeGaps(state.files);
    const pills = gap.infos.map((inf, idx) => {
        const lbl = inf.volNum ? `第${inf.volNum}卷` : (inf.isSideStory ? inf.label : `#${idx + 1}`);
        return `<span class="badge badge-completed" style="font-size:11px;padding:2px 7px;" title="${escapeHtml(inf.raw)}">✓ ${escapeHtml(lbl)}</span>`;
    }).join('');

    const missingHtml = gap.missing.length > 0
        ? `<div class="upload-checklist-warn">
               <span>⚠️ 偵測到疑似缺卷：缺少 <strong>第 ${gap.missing.join('、')} 卷</strong>（請檢查是否漏選，或從下方「已保存專案」將第 1 卷併入此合集）</span>
               <button type="button" class="btn btn-secondary btn-sm" onclick="tryRecoverMissingVolOneIntoSeries()">檢查並補回已保存第 1 卷</button>
           </div>`
        : '';

    const failHtml = failedNames.length > 0
        ? `<div class="upload-checklist-warn" style="background:var(--accent-crimson-bg);border-color:#E5B5B5;color:var(--accent-crimson);">
               <span>❌ 以下檔案上傳失敗，請重新選取補傳：${failedNames.map(escapeHtml).join('、')}</span>
           </div>`
        : '';

    const inheritNote = inheritedCount > 0
        ? `<span class="badge badge-completed" style="font-size:11px;">已自動繼承 ${inheritedCount} 個合集術語（免重頭提取）</span>`
        : '';

    box.innerHTML = `
        <div class="upload-checklist-box">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
                <strong style="font-size:13px;color:var(--text-ink);">合集上傳檢查：共 ${state.files.length} 卷</strong>
                ${inheritNote}
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:6px;">${pills}</div>
            ${missingHtml}
            ${failHtml}
        </div>
    `;
    box.classList.remove('hidden');
}

async function tryRecoverMissingVolOneIntoSeries() {
    if (!state.authStatus.authenticated || !state.currentSeriesId) {
        showToast('請先登入並上傳合集');
        return;
    }
    const baseCandidates = state.files.map(f => _stripVolumeSuffixForBase(f.name).toLowerCase()).filter(Boolean);
    const standalone = _getStandaloneProjects().filter(p => {
        const info = _parseVolumeInfo(p.original_filename || p.filename || '');
        const pBase = info.baseTitle.toLowerCase();
        return (info.volNum === 1 || info.volNum === null) && baseCandidates.some(cb => cb === pBase || cb.includes(pBase) || pBase.includes(cb));
    });
    if (!standalone.length) {
        showToast('已保存單卷中找不到符合的第 1 卷，請重新選取第 1 卷檔案補傳');
        return;
    }
    try {
        const resp = await apiFetch('/api/projects/group', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                append_to_series_id: state.currentSeriesId,
                project_ids: [standalone[0].id],
                sync_glossary: true
            })
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') throw new Error(data.error || '補回失敗');
        await loadSavedProjects();
        await _loadSeriesIntoWorkspace(state.currentSeriesId);
        _renderUploadVerificationChecklist([], data.synced_glossary_count || 0);
        showToast(`已將第 1 卷併入「${data.series_title}」並同步術語表`);
    } catch (e) {
        showToast('補回失敗: ' + e.message);
    }
}

async function handleFileSelect(event) {
    const rawFiles = Array.from(event.target.files || []);
    if (rawFiles.length === 0) return;

    const validFiles = [];
    for (const file of rawFiles) {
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
        validFiles.push(file);
    }

    if (validFiles.length === 0) {
        event.target.value = '';
        return;
    }

    validFiles.sort((a, b) => _epubVolumeSortCompare(a.name, b.name));

    let batchSeriesId = '';
    let batchSeriesTitle = '';
    const autoAppend = Boolean(document.getElementById('autoAppendMatchedSeries')?.checked ?? true);

    if (state.authStatus.authenticated) {
        if (autoAppend) {
            const seriesList = _getSeriesListForSelect();
            const firstBase = _stripVolumeSuffixForBase(validFiles[0].name).toLowerCase();
            const hitSeries = firstBase ? seriesList.find(s => {
                const sb = _stripVolumeSuffixForBase(s.title || '').toLowerCase();
                return sb && (sb === firstBase || firstBase.includes(sb) || sb.includes(firstBase));
            }) : null;
            if (hitSeries) {
                batchSeriesId = hitSeries.seriesId;
                batchSeriesTitle = hitSeries.title;
            }
        }
        if (!batchSeriesId && validFiles.length >= 2) {
            batchSeriesId = `series_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
            batchSeriesTitle = _deriveSeriesTitle(validFiles.map(f => f.name), validFiles.length);
        }
    }

    const shouldGroupAsSeries = Boolean(batchSeriesId);
    const upCov = _coverState.upload || {};
    let uploadedCount = 0;
    let maxInheritedGlossary = 0;
    let sharedTranslatedZhTitle = '';
    const failedNames = [];

    const upSettings = typeof loadSettings === 'function' ? loadSettings() : {};
    const upInlineKey = typeof getStageSessionKey === 'function' ? getStageSessionKey('translate') : '';
    const upSelectCfgId = document.getElementById('translateApiConfigSelect')?.value || '';
    const upSettingsCfgId = (upSettings.translate_api_config_id || '').trim();
    const upDefaultCfg = Array.isArray(state.apiConfigs)
        ? (state.apiConfigs.find(c => c.is_default) || state.apiConfigs[0])
        : null;
    const upApiConfigId = upInlineKey ? '' : (upSelectCfgId || upSettingsCfgId || (upDefaultCfg && upDefaultCfg.id) || '');
    const upOutLang = typeof normalizeOutputLanguage === 'function'
        ? normalizeOutputLanguage(upSettings.output_language)
        : (upSettings.output_language || 'zh-HK');
    const upBaseUrl = document.getElementById('translateApiUrl')?.value.trim() || upSettings.translate_api_url || '';
    const upModel = document.getElementById('translateApiModel')?.value.trim() || upSettings.translate_api_model || '';

    for (let idx = 0; idx < validFiles.length; idx++) {
        const file = validFiles[idx];
        const vInfo = _parseVolumeInfo(file.name);
        const formData = new FormData();
        formData.append('file', file);
        formData.append('translate_title', 'true');
        if (upOutLang) formData.append('output_language', upOutLang);
        if (upApiConfigId) {
            formData.append('api_config_id', upApiConfigId);
        } else {
            if (upBaseUrl) formData.append('base_url', upBaseUrl);
            if (upModel) formData.append('model', upModel);
        }
        if (sharedTranslatedZhTitle) {
            formData.append('translated_zh_title', sharedTranslatedZhTitle);
        }
        if (shouldGroupAsSeries) {
            formData.append('series_id', batchSeriesId);
            formData.append('series_title', batchSeriesTitle);
            formData.append('volume_index', String(vInfo.volNum || (idx + 1)));
        }
        if (idx === 0) {
            if (upCov.file) formData.append('cover', upCov.file, upCov.file.name);
            else if (upCov.url) formData.append('cover_url', upCov.url);
        }

        try {
            const response = await apiFetch('/api/upload', {
                method: 'POST',
                byokRole: 'translate',
                body: formData
            });

            if (!response.ok) {
                throw new Error(`上傳失敗 (${response.status})`);
            }

            const data = await response.json();
            if (data.status === 'success') {
                uploadedCount++;
                if (data.translated_zh_title && !sharedTranslatedZhTitle) {
                    sharedTranslatedZhTitle = data.translated_zh_title;
                }
                if (data.series_title) {
                    batchSeriesTitle = data.series_title;
                }
                const displayFileName = data.filename || file.name;
                if (Number(data.inherited_glossary_count || 0) > maxInheritedGlossary) {
                    maxInheritedGlossary = Number(data.inherited_glossary_count || 0);
                }
                state.currentProjectId = data.project_id || state.currentProjectId;
                if (batchSeriesId) state.currentSeriesId = batchSeriesId;
                state.files.push({
                    name: displayFileName,
                    path: data.filepath,
                    size: file.size,
                    type: data.file_type,
                    projectId: data.project_id,
                    seriesId: batchSeriesId || null,
                    seriesTitle: batchSeriesTitle || null,
                    volumeIndex: vInfo.volNum || (idx + 1)
                });
                if (!shouldGroupAsSeries) {
                    showToast(`${displayFileName} 上傳成功`);
                }
            } else {
                failedNames.push(file.name);
                showToast(`${file.name} 上傳失敗: ${data.error || '未知錯誤'}`);
            }
        } catch (error) {
            failedNames.push(file.name);
            showToast(`上傳失敗: ${error.message}`);
        }
    }

    state.files.sort((a, b) => _epubVolumeSortCompare(a.name, b.name));

    if (uploadedCount > 0 && state.authStatus.authenticated) {
        await loadSavedProjects();
        if (shouldGroupAsSeries) {
            const inheritMsg = maxInheritedGlossary > 0 ? `（並自動繼承 ${maxInheritedGlossary} 個術語）` : '';
            showToast(`已將 ${uploadedCount} 卷加入「${batchSeriesTitle}」${inheritMsg}`);
        }
        if (maxInheritedGlossary > 0 && state.currentProjectId) {
            try {
                const pResp = await apiFetch(`/api/projects/${encodeURIComponent(state.currentProjectId)}`);
                const pData = await pResp.json();
                if (pResp.ok && Array.isArray(pData.glossary) && pData.glossary.length > 0) {
                    state.glossary = pData.glossary;
                }
            } catch (e) {}
        }
    }

    renderFileList();
    _renderUploadVerificationChecklist(failedNames, maxInheritedGlossary);
    clearStageResumeState(null);
    updateUI();
    event.target.value = '';
}

function renderFileList() {
    const card = document.getElementById('fileListCard');
    const list = document.getElementById('fileList');
    const groupBar = document.getElementById('fileGroupBar');
    const titleInput = document.getElementById('batchSeriesTitleInput');

    if (state.files.length === 0) {
        card.classList.add('hidden');
        if (groupBar) groupBar.classList.add('hidden');
        return;
    }

    card.classList.remove('hidden');
    if (groupBar) {
        const showGroupBar = state.authStatus.authenticated && state.files.length >= 2;
        groupBar.classList.toggle('hidden', !showGroupBar);
        if (showGroupBar && titleInput && !titleInput.value.trim()) {
            titleInput.value = _deriveSeriesTitle(state.files.map(f => f.name), state.files.length);
        }
    }
    list.innerHTML = state.files.map((file, index) => `
        <div class="file-item">
            <div class="file-item-info">
                <div class="file-item-name">${state.files.length > 1 ? `<span class="mono" style="color:var(--text-muted);margin-right:6px;">#${index + 1}</span>` : ''}${escapeHtml(file.name)}</div>
                <div class="file-item-size">${file.size ? formatFileSize(file.size) : (file.type || '').toUpperCase()}</div>
            </div>
            <button class="file-item-remove" onclick="removeFile(${index})">移除</button>
        </div>
    `).join('');
    if (typeof refreshInheritGlossaryOptions === 'function') {
        refreshInheritGlossaryOptions();
    }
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
        _renderUploadVerificationChecklist([], 0);
        updateUI();
    }
}

function formatFileSize(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

