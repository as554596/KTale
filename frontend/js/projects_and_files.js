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

// ==================== 封面管理（貼上／網址／依書名搜尋／SVG 自動封面） ====================

const _coverState = {
    upload: { file: null, url: '', palette: '' },
    merge: { file: null, url: '', palette: '' },
    toc: { file: null, url: '', palette: '' },
};

function _coverUiMeta(scope) {
    if (scope === 'merge') {
        return {
            statusId: 'epubMergeCoverName',
            urlInputId: 'epubMergeCoverUrlInput',
            clearBtnId: 'btnClearEpubMergeCover',
            candBoxId: 'mergeCoverCandidates',
            titleFn: () => document.getElementById('epubMergeTitleInput')?.value.trim() || (_epubMergeState.items[0]?.name || '合集書籍'),
            authorFn: () => document.getElementById('epubMergeAuthorInput')?.value.trim() || '',
            defaultMsg: '未選擇自訂封面（將沿用首卷或自動生成純文字封面）',
        };
    }
    if (scope === 'toc') {
        return {
            statusId: 'tocCoverStatus',
            urlInputId: 'tocCoverUrlInput',
            clearBtnId: 'btnClearTocCover',
            candBoxId: 'tocCoverCandidates',
            titleFn: () => document.getElementById('tocBookTitleInput')?.value.trim() || '書籍',
            authorFn: () => document.getElementById('tocBookAuthorInput')?.value.trim() || '',
            defaultMsg: '未指定新封面（將沿用原封面或自動生成乾淨純文字封面）',
        };
    }
    return {
        statusId: 'uploadCoverStatus',
        urlInputId: 'uploadCoverUrlInput',
        clearBtnId: 'btnClearUploadCover',
        candBoxId: 'uploadCoverCandidates',
        titleFn: () => (state.files[0] && _stripVolumeSuffixForBase(state.files[0].name)) || '小說書籍',
        authorFn: () => '',
        defaultMsg: '未指定封面（TXT 轉 EPUB 或無封面合併時將自動生成乾淨純文字封面）',
    };
}

function _syncCoverStatusUI(scope, label) {
    const meta = _coverUiMeta(scope);
    const stEl = document.getElementById(meta.statusId);
    const clrBtn = document.getElementById(meta.clearBtnId);
    const cur = _coverState[scope] || {};
    const hasCover = Boolean(cur.file || cur.url || cur.palette);
    if (stEl) stEl.textContent = hasCover ? label : meta.defaultMsg;
    if (clrBtn) clrBtn.classList.toggle('hidden', !hasCover);
}

function handleCoverFilePicked(event, scope) {
    const file = event?.target?.files?.[0];
    if (!file) return;
    _coverState[scope] = { file, url: '', palette: '' };
    if (scope === 'merge') _epubMergeState.coverFile = file;
    const urlInput = document.getElementById(_coverUiMeta(scope).urlInputId);
    if (urlInput) urlInput.value = '';
    _syncCoverStatusUI(scope, `已選擇封面檔案：${file.name}`);
}

function handleCoverPaste(event, scope) {
    const items = event?.clipboardData?.items;
    if (!items) return;
    for (const item of items) {
        if (item.type && item.type.startsWith('image/')) {
            const blob = item.getAsFile();
            if (blob) {
                event.preventDefault();
                const ext = item.type.split('/')[1]?.replace('jpeg', 'jpg') || 'png';
                const pastedFile = new File([blob], `pasted_cover.${ext}`, { type: item.type });
                _coverState[scope] = { file: pastedFile, url: '', palette: '' };
                if (scope === 'merge') _epubMergeState.coverFile = pastedFile;
                _syncCoverStatusUI(scope, `已從剪貼簿貼上封面圖片（${formatFileSize(pastedFile.size)}）`);
                showToast('已從剪貼簿貼上封面圖片');
                return;
            }
        }
    }
}

function onCoverUrlInput(scope, rawUrl) {
    const url = String(rawUrl || '').trim();
    if (url) {
        _coverState[scope] = { file: null, url, palette: '' };
        if (scope === 'merge') _epubMergeState.coverFile = null;
        _syncCoverStatusUI(scope, `已設定封面網址：${url.slice(0, 60)}${url.length > 60 ? '…' : ''}`);
    } else if (_coverState[scope] && !_coverState[scope].file && !_coverState[scope].palette) {
        clearPickedCover(scope);
    }
}

function clearPickedCover(scope) {
    if (scope === 'merge') {
        clearEpubMergeCover();
        return;
    }
    _coverState[scope] = { file: null, url: '', palette: '' };
    const meta = _coverUiMeta(scope);
    const urlEl = document.getElementById(meta.urlInputId);
    const candBox = document.getElementById(meta.candBoxId);
    if (urlEl) urlEl.value = '';
    if (candBox) candBox.classList.add('hidden');
    _syncCoverStatusUI(scope, '');
}

function _cleanCoverSearchTitleClient(rawTitle) {
    let t = String(rawTitle || '').trim();
    t = t.replace(/^(?:\d{10,16}[_-]+)+/, '');
    t = t.replace(/^(?:\[[^\]]{1,40}\]|\([^)]{1,40}\))\s*/, '');
    t = t.replace(/\.(?:epub|txt|zh)$/i, '').trim();
    for (let i = 0; i < 3; i++) {
        const next = t.replace(
            /[\s_\-]*(?:[\(（\[][^\)）\]]*(?:권|화|회|부|편|卷|話|集|冊|완결|완|외전|합본|단행본|개정|증보|\d+)[^\)）\]]*[\)）\]]|\(\s*\d+\s*\)|(?:제\s*)?\d+(?:\s*[～~\-]\s*\d+)?\s*(?:권|화|회|장|부|편|卷|話|章|回|集|冊)|(?:vol(?:ume)?\.?|part|ch(?:apter)?\.?)\s*\d+(?:\s*[～~\-]\s*\d+)?|(?:합본판?|완결판?|단행본|개정판|증보판|외전|번외|전집|合集|番外|外傳|完結))+$/i,
            ''
        ).trim();
        if (!next || next === t) break;
        t = next;
    }
    const biMatch = t.match(/^[\u4e00-\u9fff\u3000-\u303f\s·・:：\-—/!&]+?\s+([\uac00-\ud7af].+)$/);
    if (biMatch && biMatch[1]) t = biMatch[1].trim();
    return t || rawTitle;
}

function _buildCoverPickerBarHtml(scope, queryValue) {
    return `
        <div class="cover-search-bar">
            <input type="text" class="form-input" id="coverSearchInput_${scope}" value="${escapeHtml(queryValue)}" placeholder="直接輸入書名搜尋封面（已自動略過作者與卷數）..." onkeydown="if(event.key==='Enter'){event.preventDefault();runCoverSearch('${scope}');}">
            <button type="button" class="btn btn-primary btn-sm" onclick="runCoverSearch('${scope}')">搜尋圖片</button>
            <button type="button" class="btn btn-secondary btn-sm" onclick="openExternalGoogleImageSearch('${scope}')" title="於新分頁開啟 Google 圖片搜尋，可直接複製圖片 Ctrl+V 或貼回書頁連結（支援 Aladin/Ridibooks 等 og:image 自動擷取）">↗ Google 圖片</button>
            <button type="button" class="btn btn-secondary btn-sm" onclick="closeCoverCandidatePicker('${scope}')">收起</button>
        </div>
    `;
}

async function openCoverCandidatePicker(scope, queryOverride = null) {
    const meta = _coverUiMeta(scope);
    const box = document.getElementById(meta.candBoxId);
    if (!box) return;
    const rawTitle = meta.titleFn();
    const title = _cleanCoverSearchTitleClient(rawTitle);
    const customQ = queryOverride !== null
        ? String(queryOverride).trim()
        : (document.getElementById(`coverSearchInput_${scope}`)?.value.trim() || '');
    box.classList.remove('hidden');
    const barHtml = _buildCoverPickerBarHtml(scope, customQ || title);
    box.innerHTML = `${barHtml}<div style="grid-column:1/-1;font-size:12.5px;color:var(--text-muted);">正在依純書名「${escapeHtml(customQ || title)}」從 Ridibooks、Aladin、網頁圖片與書店資料庫搜尋封面...</div>`;
    try {
        const resp = await apiFetch('/api/epub/cover-candidates', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ title, query: customQ }),
        });
        const data = await resp.json();
        const cands = Array.isArray(data.candidates) ? data.candidates : [];
        const usedQuery = data.query || customQ || title;
        const freshBar = _buildCoverPickerBarHtml(scope, usedQuery);
        if (!cands.length) {
            box.innerHTML = `${freshBar}<div style="grid-column:1/-1;font-size:12.5px;color:var(--text-muted);">尚無候選封面，可修改關鍵字重試或點「↗ Google 圖片」搜尋後 Ctrl+V 貼上</div>`;
            return;
        }
        window[`_coverCands_${scope}`] = cands;
        box.innerHTML = freshBar + cands.map((c, idx) => `
            <div class="cover-candidate-card" onclick="selectCoverCandidate('${scope}', ${idx})">
                <img src="${escapeHtml(c.preview_url)}" alt="${escapeHtml(c.label)}" loading="lazy" referrerpolicy="no-referrer" onerror="this.closest('.cover-candidate-card').style.display='none'">
                <div class="cover-candidate-label">${escapeHtml(c.label)}<br><span style="color:var(--text-muted);">${escapeHtml(c.source || '')}</span></div>
            </div>
        `).join('');
    } catch (e) {
        box.innerHTML = `${barHtml}<div style="grid-column:1/-1;font-size:12.5px;color:var(--accent-crimson);">搜尋封面失敗：${escapeHtml(e.message)}</div>`;
    }
}

function runCoverSearch(scope) {
    const q = document.getElementById(`coverSearchInput_${scope}`)?.value.trim() || '';
    openCoverCandidatePicker(scope, q);
}

function closeCoverCandidatePicker(scope) {
    const box = document.getElementById(_coverUiMeta(scope).candBoxId);
    if (box) box.classList.add('hidden');
}

function openExternalGoogleImageSearch(scope) {
    const meta = _coverUiMeta(scope);
    const q = (document.getElementById(`coverSearchInput_${scope}`)?.value.trim() || meta.titleFn() || '').trim();
    const url = `https://www.google.com/search?udm=2&q=${encodeURIComponent(q)}`;
    window.open(url, '_blank', 'noopener,noreferrer');
}

function selectCoverCandidate(scope, idx) {
    const cands = window[`_coverCands_${scope}`] || [];
    const cand = cands[idx];
    if (!cand) return;
    const meta = _coverUiMeta(scope);
    if (cand.kind === 'url' && cand.url) {
        _coverState[scope] = { file: null, url: cand.url, palette: '' };
        if (scope === 'merge') _epubMergeState.coverFile = null;
        const urlEl = document.getElementById(meta.urlInputId);
        if (urlEl) urlEl.value = cand.url;
        _syncCoverStatusUI(scope, `已選用搜尋封面：${cand.label}`);
    } else if (cand.kind === 'svg') {
        _coverState[scope] = { file: null, url: '', palette: cand.palette || 'pine' };
        if (scope === 'merge') _epubMergeState.coverFile = null;
        const urlEl = document.getElementById(meta.urlInputId);
        if (urlEl) urlEl.value = '';
        _syncCoverStatusUI(scope, `已選用自動生成封面：${cand.label}`);
    }
    const box = document.getElementById(meta.candBoxId);
    if (box) {
        box.querySelectorAll('.cover-candidate-card').forEach((el, i) => {
            el.classList.toggle('selected', i === idx);
        });
    }
    showToast(`已選擇封面：${cand.label}`);
}

// ==================== EPUB 目錄與章節編輯工作室 (Item #2) ====================

const _tocState = {
    sourceProjectId: '',
    sourceProjectIds: [],
    localFile: null,
    chapters: [], // { uid, title, body_html, paragraphs, paragraph_count, preview, checked }
    chaptersDirty: false,
    structureDirty: false,
    dragUid: null,
    busy: false,
};

function _refreshTocSourceProjectSelect() {
    const sel = document.getElementById('tocSourceProjectSelect');
    if (!sel) return;
    const prev = sel.value;
    const entries = _groupProjectsIntoDisplayEntries(state.projects || []);
    const seriesOpts = [];
    const singleOpts = [];
    entries.forEach(entry => {
        if (entry.kind === 'series') {
            seriesOpts.push(`<option value="series:${escapeHtml(entry.seriesId)}">【合集 / 多卷合併】${escapeHtml(_cleanDisplayProjectTitle(entry.title))}（共 ${entry.volumes.length} 卷）</option>`);
        } else if (entry.project) {
            const p = entry.project;
            const label = _cleanDisplayProjectTitle(p.original_filename || p.filename || p.id);
            singleOpts.push(`<option value="project:${escapeHtml(p.id)}">${escapeHtml(label)}</option>`);
        }
    });
    let html = '<option value="">選擇已保存專案或合集（含 TXT 多卷）...</option>';
    if (seriesOpts.length) html += `<optgroup label="合集專案（一次載入全部卷並重編目錄）">${seriesOpts.join('')}</optgroup>`;
    if (singleOpts.length) html += `<optgroup label="單卷專案">${singleOpts.join('')}</optgroup>`;
    sel.innerHTML = html;
    if (prev && sel.querySelector(`option[value="${CSS.escape(prev)}"]`)) sel.value = prev;
}

function switchPostReplaceSubTab(tab) {
    const mode = tab === 'quotes' ? 'quotes' : 'rules';
    document.getElementById('subTabBtnPrRules')?.classList.toggle('active', mode === 'rules');
    document.getElementById('subTabBtnPrQuotes')?.classList.toggle('active', mode === 'quotes');
    document.getElementById('batchReplaceCard')?.classList.toggle('hidden', mode !== 'rules');
    document.getElementById('quoteRestorerCard')?.classList.toggle('hidden', mode !== 'quotes');
    if (mode === 'quotes') {
        _autoSelectLoadedPostReplaceMode();
        _syncQuoteRestoreLoadedProjectUI();
    }
}

function switchEpubToolsSubTab(tab) {
    const mode = tab === 'toc' ? 'toc' : 'merge';
    document.getElementById('subTabBtnEpubMerge')?.classList.toggle('active', mode === 'merge');
    document.getElementById('subTabBtnEpubToc')?.classList.toggle('active', mode === 'toc');
    document.getElementById('epubMergeCard')?.classList.toggle('hidden', mode !== 'merge');
    document.getElementById('tocEditorWrap')?.classList.toggle('hidden', mode !== 'toc');
}

function switchAssistantSubTab(tab) {
    const mode = tab === 'review' ? 'review' : (tab === 'graph' ? 'graph' : 'chat');
    document.getElementById('subTabBtnAstChat')?.classList.toggle('active', mode === 'chat');
    document.getElementById('subTabBtnAstReview')?.classList.toggle('active', mode === 'review');
    document.getElementById('subTabBtnAstGraph')?.classList.toggle('active', mode === 'graph');
    document.getElementById('assistantChatTabPane')?.classList.toggle('hidden', mode !== 'chat');
    document.getElementById('assistantFullReviewCard')?.classList.toggle('hidden', mode !== 'review');
    document.getElementById('assistantGraphTabPane')?.classList.toggle('hidden', mode !== 'graph');
}

function openProjectInTocEditor(projectId) {
    navigateTo('toc-editor');
    switchEpubToolsSubTab('toc');
    _refreshTocSourceProjectSelect();
    const sel = document.getElementById('tocSourceProjectSelect');
    if (sel) sel.value = `project:${projectId}`;
    loadProjectIntoTocEditor();
}

function openSeriesInTocEditor(seriesId) {
    navigateTo('toc-editor');
    switchEpubToolsSubTab('toc');
    _refreshTocSourceProjectSelect();
    const sel = document.getElementById('tocSourceProjectSelect');
    if (sel) sel.value = `series:${seriesId}`;
    loadProjectIntoTocEditor();
}

function _resolveTocTargetSelection() {
    const val = document.getElementById('tocSourceProjectSelect')?.value || '';
    if (val.startsWith('series:')) {
        const entry = _getSeriesEntry(val.slice('series:'.length));
        if (entry && entry.volumes.length) {
            return {
                kind: 'series',
                seriesId: entry.seriesId,
                projectId: '',
                projectIds: entry.volumes.map(v => v.id),
                title: _stripVolumeSuffixForBase(entry.title) || entry.title,
                author: (entry.volumes[0]?.meta && entry.volumes[0].meta.author) || '',
                hasCover: entry.volumes.some(v => v.meta && (v.meta.cover_path || v.meta.cover_url)),
            };
        }
    } else if (val.startsWith('project:')) {
        const pid = val.slice('project:'.length);
        const proj = (state.projects || []).find(p => p.id === pid);
        if (proj) {
            const pmeta = proj.meta || {};
            const cleanName = _stripVolumeSuffixForBase(_cleanDisplayProjectTitle(proj.original_filename || proj.filename || ''));
            return {
                kind: 'project',
                seriesId: '',
                projectId: pid,
                projectIds: [pid],
                title: pmeta.book_title || cleanName || '書籍',
                author: pmeta.author || '',
                hasCover: Boolean(pmeta.cover_path || pmeta.cover_url),
            };
        }
    }
    return null;
}

function _setTocTopStatus(msg, variant = '') {
    const el = document.getElementById('tocTopStatus');
    if (!el) return;
    if (!msg) {
        el.className = 'alert hidden';
        el.textContent = '';
        return;
    }
    el.className = variant === 'error' ? 'alert alert-error' : (variant === 'success' ? 'alert alert-success' : 'alert alert-info');
    el.textContent = msg;
}

function _syncTocTopSaveBarVisibility() {
    const selVal = document.getElementById('tocSourceProjectSelect')?.value || '';
    const hasProj = Boolean(selVal || _tocState.sourceProjectId || (_tocState.sourceProjectIds && _tocState.sourceProjectIds.length));
    document.getElementById('tocTopSaveBar')?.classList.toggle('hidden', !hasProj);
    document.getElementById('btnClearTocEditor')?.classList.toggle('hidden', !(hasProj || _tocState.chapters.length));
}

function onTocSourceProjectChanged() {
    const target = _resolveTocTargetSelection();
    _tocState.localFile = null;
    _tocState.chapters = [];
    _tocState.chaptersDirty = false;
    _tocState.structureDirty = false;
    _tocState.structureDirty = false;
    document.getElementById('tocChaptersCard')?.classList.add('hidden');
    _setTocEditorStatus('');
    _setTocTopStatus('');
    if (!target) {
        _tocState.sourceProjectId = '';
        _tocState.sourceProjectIds = [];
        _syncTocTopSaveBarVisibility();
        return;
    }
    _tocState.sourceProjectId = target.projectId;
    _tocState.sourceProjectIds = target.projectIds;
    clearPickedCover('toc');
    const titleEl = document.getElementById('tocBookTitleInput');
    const authorEl = document.getElementById('tocBookAuthorInput');
    if (titleEl) titleEl.value = target.title || '書籍';
    if (authorEl) authorEl.value = target.author || '';
    const covStatusEl = document.getElementById('tocCoverStatus');
    if (covStatusEl && target.hasCover) {
        covStatusEl.textContent = '✓ 已偵測到原專案封面（將沿用原封面，或於上方選擇／貼上新封面取代）';
    }
    _syncTocTopSaveBarVisibility();
}

function _applyInspectedChaptersToUI(data, titleOverride = '', preserveMeta = false) {
    const chs = Array.isArray(data.chapters) ? data.chapters : [];
    _tocState.chapters = chs.map((c, idx) => ({
        uid: `toc_${Date.now()}_${idx}_${Math.random().toString(36).slice(2, 6)}`,
        title: String(c.title || `第 ${idx + 1} 章`),
        body_html: c.body_html || '',
        paragraphs: Array.isArray(c.paragraphs) ? c.paragraphs : [],
        paragraph_count: Number(c.paragraph_count || 0),
        preview: String(c.preview || ''),
        source_href: String(c.source_href || ''),
        source_project_id: String(c.source_project_id || ''),
        volume_label: String(c.volume_label || ''),
        checked: false,
    }));
    _tocState.chaptersDirty = false;
    _tocState.structureDirty = false;
    _tocState.onlyIssues = false;
    _tocState.tocAudit = data.toc_audit || null;
    if (!preserveMeta) {
        const titleEl = document.getElementById('tocBookTitleInput');
        const authorEl = document.getElementById('tocBookAuthorInput');
        if (titleEl) titleEl.value = titleOverride || data.title || '書籍';
        if (authorEl) authorEl.value = data.author || '';
        clearPickedCover('toc');
        const covStatusEl = document.getElementById('tocCoverStatus');
        if (covStatusEl && data.has_cover) {
            covStatusEl.textContent = '✓ 已偵測到原專案封面（將沿用原封面，或於上方選擇／貼上新封面取代）';
        }
    }
    document.getElementById('tocChaptersCard')?.classList.remove('hidden');
    _syncTocTopSaveBarVisibility();
    const hasSrcProj = Boolean(_tocState.sourceProjectId || (_tocState.sourceProjectIds && _tocState.sourceProjectIds.length));
    const saveOnlyBtn = document.getElementById('btnSaveTocOnly');
    const saveProjBtn = document.getElementById('btnSaveTocToProject');
    const exportBtn = document.getElementById('btnExportTocEpub');
    if (saveOnlyBtn) saveOnlyBtn.classList.toggle('hidden', !hasSrcProj);
    if (saveProjBtn) saveProjBtn.classList.toggle('hidden', !hasSrcProj);
    if (exportBtn) {
        exportBtn.classList.toggle('btn-primary', !hasSrcProj);
        exportBtn.classList.toggle('btn-secondary', hasSrcProj);
    }
    _setTocEditorStatus('');
    _setTocTopStatus('');
    _refreshLocalTocAudit();
    _renderTocChapters();
}

function _computeClientTocAudit() {
    const hangulKanaRe = /[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f\u3040-\u309f\u30a0-\u30ff]/;
    const periodBeforeNumRe = /。\s*\d/;
    const chapSplitRe = /^(.+?)[.\s。·:：\-~—]+(\d+(?:-\d+)?(?:\s*(?:화|회|장|권|부|편|章|回|話|卷|集))?)(?:\s*[\(（\[].*?[\)）\]])?$/;
    const standaloneRe = /^(?:序章|序幕|楔子|引子|前言|序言|簡介|尾聲|終章|後記|番外|外傳|프롤로그|에필로그|작가의\s*말|외전|prologue|epilogue)/i;

    const bookTitle = (document.getElementById('tocBookTitleInput')?.value || '').trim();
    const bookUntrans = hangulKanaRe.test(bookTitle);

    const prefixCounts = new Map();
    const parsed = _tocState.chapters.map(ch => {
        const t = String(ch.title || '').trim();
        const m = !standaloneRe.test(t) ? t.match(chapSplitRe) : null;
        const pref = m ? m[1].replace(/[.\s。·:：]+$/, '').trim() : '';
        if (pref && !hangulKanaRe.test(pref) && !standaloneRe.test(pref)) {
            prefixCounts.set(pref, (prefixCounts.get(pref) || 0) + 1);
        }
        return { t, pref };
    });

    let canonicalPref = '';
    let bestCnt = 0;
    prefixCounts.forEach((cnt, pref) => {
        if (cnt > bestCnt) {
            bestCnt = cnt;
            canonicalPref = pref;
        }
    });
    if (bestCnt < 2 && prefixCounts.size > 1) canonicalPref = '';

    const untranslatedIndices = [];
    const inconsistentIndices = [];
    const issueSet = new Set();

    parsed.forEach(({ t, pref }, idx) => {
        if (!t) return;
        if (hangulKanaRe.test(t)) {
            untranslatedIndices.push(idx);
            issueSet.add(idx);
            return;
        }
        const periodGlitch = periodBeforeNumRe.test(t);
        const prefMismatch = Boolean(canonicalPref && pref && pref !== canonicalPref && !standaloneRe.test(pref));
        if (periodGlitch || prefMismatch) {
            inconsistentIndices.push(idx);
            issueSet.add(idx);
        }
    });

    return {
        book_title_untranslated: bookUntrans,
        book_title: bookTitle,
        untranslated_count: untranslatedIndices.length,
        inconsistent_count: inconsistentIndices.length,
        issue_count: issueSet.size,
        issue_indices: Array.from(issueSet).sort((a, b) => a - b),
        untranslated_indices: untranslatedIndices,
        inconsistent_indices: inconsistentIndices,
        canonical_prefix: canonicalPref,
        has_issues: bookUntrans || issueSet.size > 0,
    };
}

function _refreshLocalTocAudit() {
    const audit = _computeClientTocAudit();
    _tocState.tocAudit = audit;
    const bar = document.getElementById('tocAuditAlertBar');
    const summaryEl = document.getElementById('tocAuditSummaryText');
    const filterBtn = document.getElementById('btnFilterTocIssues');
    if (filterBtn) {
        filterBtn.classList.toggle('hidden', audit.issue_count === 0);
        filterBtn.textContent = _tocState.onlyIssues
            ? `顯示全部章節 (${_tocState.chapters.length})`
            : `只看問題章節 (${audit.issue_count})`;
    }
    if (!bar || !summaryEl) return;
    if (!audit.has_issues) {
        bar.style.background = 'var(--bg-canvas)';
        bar.style.borderColor = 'var(--border-hairline)';
        bar.style.color = 'var(--text-secondary)';
        summaryEl.innerHTML = '✓ 目前書名與章節目錄格式一致（如調整書名仍可點右側 AI 同步統一）';
        return;
    }
    const msgs = [];
    if (audit.book_title_untranslated) msgs.push(`書名未翻譯（${escapeHtml(audit.book_title)}）`);
    if (audit.untranslated_count > 0) msgs.push(`目錄漏翻 ${audit.untranslated_count} 章`);
    if (audit.inconsistent_count > 0) msgs.push(`譯名／標點不統一 ${audit.inconsistent_count} 章`);
    bar.style.background = 'var(--accent-amber-bg)';
    bar.style.borderColor = '#E5C896';
    bar.style.color = '#7D490D';
    summaryEl.innerHTML = `<strong>偵測到目錄異常：</strong>${msgs.join('、')}`;
}

function toggleTocIssueFilter() {
    _tocState.onlyIssues = !_tocState.onlyIssues;
    _refreshLocalTocAudit();
    _renderTocChapters();
}

async function unifyTocTitlesWithAi() {
    if (_tocState.busy || !_tocState.chapters.length) return;
    const btn = document.getElementById('btnAiUnifyToc');
    const origText = btn ? btn.textContent : '';
    _tocState.busy = true;
    if (btn) {
        btn.disabled = true;
        btn.textContent = 'AI 統一處理中...';
    }
    _setTocEditorStatus('正在以 AI 翻譯並統一書名與全部章節目錄（僅抽樣模板一次請求，節省 Token）...', 'info');
    try {
        const title = (document.getElementById('tocBookTitleInput')?.value || '').trim();
        const payload = {
            title,
            project_id: _tocState.sourceProjectId || (_tocState.sourceProjectIds?.[0] || ''),
            chapters: _tocState.chapters.map((c, i) => ({
                id: `ch_${i}`,
                title: c.title,
                preview: c.preview,
                source_href: c.source_href || '',
            })),
        };
        const resp = await apiFetch('/api/epub/unify-toc-titles', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || 'AI 統一目錄名失敗');
        }
        if (data.book_title) {
            const titleEl = document.getElementById('tocBookTitleInput');
            if (titleEl) titleEl.value = data.book_title;
        }
        const updated = Array.isArray(data.chapters) ? data.chapters : [];
        updated.forEach((u, idx) => {
            if (_tocState.chapters[idx] && u && u.title) {
                _tocState.chapters[idx].title = String(u.title);
            }
        });
        if (Number(data.changed_count || 0) > 0) _tocState.chaptersDirty = true;
        _tocState.onlyIssues = false;
        _refreshLocalTocAudit();
        _renderTocChapters();
        const modeLabel = data.used_ai ? 'AI 已翻譯並統一' : '已按既定譯名格式統一';
        const statusMsg = `${modeLabel}：書名「${data.book_title || title}」，共更新 ${data.changed_count || 0} 個章節標題（記得按下方按鈕寫回或下載 EPUB）`;
        _setTocEditorStatus(statusMsg, 'success');
        showToast(statusMsg);
    } catch (e) {
        _setTocEditorStatus(e.message || '統一目錄失敗', 'error');
        showToast(e.message || '統一目錄失敗');
    } finally {
        _tocState.busy = false;
        if (btn) {
            btn.disabled = false;
            btn.textContent = origText || 'AI 統一書名／目錄名';
        }
    }
}

async function loadProjectIntoTocEditor(preserveMeta = false) {
    const val = document.getElementById('tocSourceProjectSelect')?.value || '';
    if (!val) {
        showToast('請先選擇要編輯目錄的專案或合集');
        return false;
    }
    let projectIds = [];
    let titleOverride = '';
    if (val.startsWith('series:')) {
        const entry = _getSeriesEntry(val.slice('series:'.length));
        if (!entry || !entry.volumes.length) {
            showToast('找不到該合集');
            return false;
        }
        projectIds = entry.volumes.map(v => v.id);
        titleOverride = _stripVolumeSuffixForBase(entry.title) || entry.title;
        _tocState.sourceProjectId = '';
    } else if (val.startsWith('project:')) {
        const pid = val.slice('project:'.length);
        projectIds = [pid];
        _tocState.sourceProjectId = pid;
    }
    _tocState.sourceProjectIds = projectIds;
    _tocState.localFile = null;
    try {
        const resp = await apiFetch('/api/epub/inspect-chapters', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ project_ids: projectIds }),
        });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') throw new Error(data.error || '載入章節失敗');
        _applyInspectedChaptersToUI(data, titleOverride, preserveMeta);
        if (!preserveMeta) {
            showToast(`已載入 ${_tocState.chapters.length} 個章節（可重新排序、合併、拆分與編輯目錄）`);
        }
        return true;
    } catch (e) {
        showToast('載入章節失敗：' + e.message);
        return false;
    }
}

async function saveTocCardToProject(downloadFile = false) {
    if (_tocState.busy) return;
    const target = _resolveTocTargetSelection();
    const projectIds = (_tocState.sourceProjectIds && _tocState.sourceProjectIds.length)
        ? _tocState.sourceProjectIds
        : (target ? target.projectIds : []);
    if (!projectIds.length) {
        showToast('請先選擇要儲存的已保存專案或合集');
        return;
    }
    _tocState.sourceProjectIds = projectIds;
    if (projectIds.length === 1 && !_tocState.sourceProjectId) {
        _tocState.sourceProjectId = projectIds[0];
    }

    if (_tocState.chapters.length && _tocState.structureDirty) {
        return exportEditedTocEpub(true, downloadFile);
    }

    _tocState.busy = true;
    const title = document.getElementById('tocBookTitleInput')?.value.trim() || '書籍';
    const author = document.getElementById('tocBookAuthorInput')?.value.trim() || '';
    _setTocTopStatus(downloadFile ? '正在快速儲存設定並準備下載 EPUB...' : '正在儲存書名、作者與封面設定回原專案...', 'info');
    _setTocEditorStatus(downloadFile ? '正在快速儲存目錄與設定並準備下載...' : '正在快速更新目錄與中繼資料回原專案（不下載）...', 'info');
    try {
        const fd = new FormData();
        fd.append('title', title);
        fd.append('author', author);
        fd.append('project_ids', JSON.stringify(projectIds));
        if (_tocState.sourceProjectId) fd.append('project_id', _tocState.sourceProjectId);
        if (_tocState.chapters.length && _tocState.chaptersDirty) {
            const ct = _tocState.chapters.map(c => ({
                source_href: c.source_href || '',
                title: c.title,
                source_project_id: c.source_project_id || '',
            }));
            fd.append('chapters_titles', JSON.stringify(ct));
        }
        const cov = _coverState.toc || {};
        if (cov.file) fd.append('cover', cov.file, cov.file.name);
        else if (cov.url) fd.append('cover_url', cov.url);
        else if (cov.palette) fd.append('cover_palette', cov.palette);

        const resp = await apiFetch('/api/epub/save-project-meta', { method: 'POST', body: fd });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.status !== 'success') {
            throw new Error(data.error || '儲存失敗');
        }
        _tocState.chaptersDirty = false;
        _tocState.structureDirty = false;
        await loadSavedProjects();
        if (typeof renderAssistantScopePicker === 'function') renderAssistantScopePicker();
        const covStatusEl = document.getElementById('tocCoverStatus');
        if (covStatusEl && (data.has_cover || cov.file || cov.url || cov.palette)) {
            covStatusEl.textContent = '✓ 已儲存封面至原專案';
        }
        const nVols = Number(data.saved_count || projectIds.length || 1);
        const updatedEpubs = Number(data.updated_epubs || 0);

        if (downloadFile) {
            if (updatedEpubs >= projectIds.length) {
                if (projectIds.length === 1) {
                    await downloadProjectResult(projectIds[0]);
                    _setTocTopStatus(`已儲存並開始下載「${title}」EPUB`, 'success');
                    _setTocEditorStatus(`已儲存並開始下載「${title}」EPUB`, 'success');
                    showToast(`已儲存並下載「${title}」`);
                    return;
                }
                if (target && target.kind === 'series' && _quoteRestoreSeriesCanMerge(target.seriesId)) {
                    await loadSeriesIntoEpubMerger(target.seriesId, true);
                    _setTocTopStatus(`已儲存並合併下載「${title}」EPUB`, 'success');
                    _setTocEditorStatus(`已儲存並合併下載「${title}」EPUB`, 'success');
                    return;
                }
            }
            _tocState.busy = false;
            if (!_tocState.chapters.length) {
                const ok = await loadProjectIntoTocEditor(true);
                if (!ok || !_tocState.chapters.length) return;
            }
            return exportEditedTocEpub(false, true);
        }

        const detail = updatedEpubs > 0
            ? `（已同步更新 ${updatedEpubs} 份 EPUB 檔案）`
            : `（已更新 ${nVols} 個專案設定，翻譯或匯出時將套用）`;
        _setTocTopStatus(`已儲存回原專案：「${title}」${detail}`, 'success');
        _setTocEditorStatus(`已儲存回原專案：「${title}」${detail}`, 'success');
        showToast(`已儲存「${title}」至原專案`);
    } catch (e) {
        _setTocTopStatus(e.message || '儲存失敗', 'error');
        _setTocEditorStatus(e.message || '儲存失敗', 'error');
        showToast('儲存失敗：' + e.message);
    } finally {
        _tocState.busy = false;
    }
}

async function handleTocLocalFileSelect(event) {
    const file = event?.target?.files?.[0];
    if (event?.target) event.target.value = '';
    if (!file) return;
    _tocState.sourceProjectId = '';
    _tocState.sourceProjectIds = [];
    _tocState.localFile = file;
    const fd = new FormData();
    fd.append('file', file);
    try {
        const resp = await apiFetch('/api/epub/inspect-chapters', { method: 'POST', body: fd });
        const data = await resp.json();
        if (!resp.ok || data.status !== 'success') throw new Error(data.error || '解析章節失敗');
        _applyInspectedChaptersToUI(data, _stripVolumeSuffixForBase(file.name));
        showToast(`已自動拆分並載入 ${_tocState.chapters.length} 個章節`);
    } catch (e) {
        showToast('解析失敗：' + e.message);
    }
}

function clearTocEditor() {
    _tocState.sourceProjectId = '';
    _tocState.sourceProjectIds = [];
    _tocState.localFile = null;
    _tocState.chapters = [];
    _tocState.chaptersDirty = false;
    _tocState.structureDirty = false;
    const sel = document.getElementById('tocSourceProjectSelect');
    if (sel) sel.value = '';
    const titleEl = document.getElementById('tocBookTitleInput');
    const authorEl = document.getElementById('tocBookAuthorInput');
    if (titleEl) titleEl.value = '';
    if (authorEl) authorEl.value = '';
    clearPickedCover('toc');
    document.getElementById('tocChaptersCard')?.classList.add('hidden');
    _syncTocTopSaveBarVisibility();
    _setTocEditorStatus('');
    _setTocTopStatus('');
}

function _setTocEditorStatus(msg, variant = '') {
    const el = document.getElementById('tocEditorStatus');
    if (!el) return;
    if (!msg) {
        el.className = 'alert hidden';
        el.textContent = '';
        return;
    }
    el.className = variant === 'error' ? 'alert alert-error' : (variant === 'success' ? 'alert alert-success' : 'alert alert-info');
    el.textContent = msg;
}

function _renderTocChapters() {
    const listEl = document.getElementById('tocChapterList');
    const cntEl = document.getElementById('tocChapterCount');
    const mergeBtn = document.getElementById('btnMergeSelectedTocChapters');
    if (cntEl) cntEl.textContent = _tocState.chapters.length;
    const checkedCount = _tocState.chapters.filter(c => c.checked).length;
    if (mergeBtn) {
        mergeBtn.disabled = checkedCount < 2;
        mergeBtn.textContent = checkedCount >= 2 ? `合併已勾選章節 (${checkedCount})` : '合併勾選章節';
    }
    if (!listEl) return;
    if (!_tocState.chapters.length) {
        listEl.innerHTML = '<div style="padding:14px;text-align:center;color:var(--text-muted);font-size:13px;">尚無章節</div>';
        return;
    }
    const audit = _tocState.tocAudit || _computeClientTocAudit();
    const untransSet = new Set(audit.untranslated_indices || []);
    const inconSet = new Set(audit.inconsistent_indices || []);
    const visibleItems = _tocState.chapters
        .map((ch, idx) => ({ ch, idx }))
        .filter(({ idx }) => !_tocState.onlyIssues || untransSet.has(idx) || inconSet.has(idx));

    if (!visibleItems.length) {
        listEl.innerHTML = '<div style="padding:14px;text-align:center;color:var(--accent-primary);font-size:13px;">目前所有章節目錄均已翻譯且格式一致！</div>';
        return;
    }

    listEl.innerHTML = visibleItems.map(({ ch, idx }) => {
        const isUntrans = untransSet.has(idx);
        const isIncon = inconSet.has(idx);
        const uidEsc = escapeHtml(ch.uid);
        const tagHtml = isUntrans
            ? '<span class="badge" style="background:var(--accent-amber-bg);color:#7D490D;border-color:#E5C896;font-size:11px;flex-shrink:0;">目錄漏翻</span>'
            : (isIncon ? '<span class="badge" style="background:var(--bg-canvas);color:var(--text-secondary);font-size:11px;flex-shrink:0;">格式/譯名不統一</span>' : '');
        const volTagHtml = ch.volume_label
            ? `<span class="badge" style="font-size:11px;padding:2px 6px;flex-shrink:0;" title="所屬分卷（僅供編輯辨識，不會寫入閱讀器章節標題）">${escapeHtml(ch.volume_label)}</span>`
            : '';
        return `
        <div class="toc-chapter-row${isUntrans ? ' toc-chapter-row-warn' : ''}" draggable="true" data-uid="${uidEsc}"
             ondragstart="_onTocDragStart(event, '${uidEsc}')"
             ondragover="event.preventDefault()"
             ondrop="_onTocDrop(event, '${uidEsc}')">
            <div class="toc-chapter-main">
                <input type="checkbox" class="toc-row-cb" ${ch.checked ? 'checked' : ''} onchange="toggleTocChapterCheck('${uidEsc}', this.checked)" title="勾選以合併章節">
                <span class="toc-row-drag" title="拖拽調整章節順序">⋮⋮</span>
                ${volTagHtml}
                <input type="text" class="form-input toc-row-title-input" value="${escapeHtml(ch.title)}" oninput="renameTocChapter('${uidEsc}', this.value)" placeholder="章節標題">
                ${tagHtml}
                <div class="toc-chapter-actions">
                    <button type="button" class="btn btn-secondary toc-icon-btn" onclick="moveTocChapter('${uidEsc}', -1)" title="上移" aria-label="上移" ${idx === 0 ? 'disabled' : ''}>↑</button>
                    <button type="button" class="btn btn-secondary toc-icon-btn" onclick="moveTocChapter('${uidEsc}', 1)" title="下移" aria-label="下移" ${idx === _tocState.chapters.length - 1 ? 'disabled' : ''}>↓</button>
                    <button type="button" class="btn btn-danger-outline toc-icon-btn" onclick="deleteTocChapter('${uidEsc}')" title="刪除此章節" aria-label="刪除章節">✕</button>
                </div>
            </div>
            <div class="toc-chapter-preview">共 ${ch.paragraph_count || ch.paragraphs.length || 0} 段 · ${escapeHtml(ch.preview || '')}</div>
        </div>
    `;
    }).join('');
}

function toggleTocChapterCheck(uid, checked) {
    const ch = _tocState.chapters.find(c => c.uid === uid);
    if (ch) ch.checked = Boolean(checked);
    _renderTocChapters();
}

function renameTocChapter(uid, newTitle) {
    const ch = _tocState.chapters.find(c => c.uid === uid);
    if (ch) {
        ch.title = newTitle;
        _tocState.chaptersDirty = true;
    }
    _refreshLocalTocAudit();
}

function moveTocChapter(uid, delta) {
    const idx = _tocState.chapters.findIndex(c => c.uid === uid);
    const next = idx + delta;
    if (idx < 0 || next < 0 || next >= _tocState.chapters.length) return;
    const [item] = _tocState.chapters.splice(idx, 1);
    _tocState.chapters.splice(next, 0, item);
    _tocState.chaptersDirty = true;
    _tocState.structureDirty = true;
    _renderTocChapters();
}

function _onTocDragStart(event, uid) {
    _tocState.dragUid = uid;
    if (event.dataTransfer) event.dataTransfer.effectAllowed = 'move';
}

function _onTocDrop(event, targetUid) {
    event.preventDefault();
    const srcUid = _tocState.dragUid;
    _tocState.dragUid = null;
    if (!srcUid || srcUid === targetUid) return;
    const sIdx = _tocState.chapters.findIndex(c => c.uid === srcUid);
    const tIdx = _tocState.chapters.findIndex(c => c.uid === targetUid);
    if (sIdx < 0 || tIdx < 0) return;
    const [moved] = _tocState.chapters.splice(sIdx, 1);
    _tocState.chapters.splice(tIdx, 0, moved);
    _tocState.chaptersDirty = true;
    _tocState.structureDirty = true;
    _renderTocChapters();
}

function deleteTocChapter(uid) {
    if (_tocState.chapters.length <= 1) {
        showToast('至少需保留 1 個章節');
        return;
    }
    _tocState.chapters = _tocState.chapters.filter(c => c.uid !== uid);
    _tocState.chaptersDirty = true;
    _tocState.structureDirty = true;
    _renderTocChapters();
}

function addBlankTocChapter() {
    const n = _tocState.chapters.length + 1;
    _tocState.chapters.push({
        uid: `toc_${Date.now()}_new`,
        title: `第 ${n} 章`,
        body_html: '<p>（新章節內容）</p>',
        paragraphs: ['（新章節內容）'],
        paragraph_count: 1,
        preview: '（新章節內容）',
        source_project_id: _tocState.sourceProjectId || (_tocState.sourceProjectIds?.[_tocState.sourceProjectIds.length - 1] || ''),
        checked: false,
    });
    _tocState.chaptersDirty = true;
    _tocState.structureDirty = true;
    _renderTocChapters();
}

function mergeSelectedTocChapters() {
    const indices = [];
    _tocState.chapters.forEach((c, idx) => {
        if (c.checked) indices.push(idx);
    });
    if (indices.length < 2) return;
    const first = _tocState.chapters[indices[0]];
    const mergedHtml = indices.map(i => _tocState.chapters[i].body_html || '').join('\n');
    const mergedParas = [].concat(...indices.map(i => _tocState.chapters[i].paragraphs || []));
    const merged = {
        ...first,
        body_html: mergedHtml,
        paragraphs: mergedParas,
        paragraph_count: indices.reduce((s, i) => s + (_tocState.chapters[i].paragraph_count || 0), 0),
        preview: first.preview,
        checked: false,
    };
    const keepSet = new Set(indices.slice(1));
    _tocState.chapters[indices[0]] = merged;
    _tocState.chapters = _tocState.chapters.filter((_c, idx) => !keepSet.has(idx));
    _tocState.chaptersDirty = true;
    _tocState.structureDirty = true;
    _renderTocChapters();
    showToast(`已將 ${indices.length} 個章節合併為「${merged.title}」`);
}

async function exportEditedTocEpub(saveToProject = false, downloadFile = true) {
    if (_tocState.busy || !_tocState.chapters.length) return;
    const saveOnly = Boolean(saveToProject && !downloadFile);
    const hasSrcProj = Boolean(!_tocState.localFile && (_tocState.sourceProjectId || (_tocState.sourceProjectIds && _tocState.sourceProjectIds.length)));
    if (saveToProject && hasSrcProj && !_tocState.structureDirty) {
        return saveTocCardToProject(downloadFile);
    }
    _tocState.busy = true;
    const title = document.getElementById('tocBookTitleInput')?.value.trim() || '書籍';
    const author = document.getElementById('tocBookAuthorInput')?.value.trim() || '';
    _setTocEditorStatus(saveOnly ? '正在重建並儲存回原專案（不下載）...' : '正在重建 EPUB（重寫 nav.xhtml 與 toc.ncx 目錄）...', 'info');
    try {
        const fd = new FormData();
        fd.append('title', title);
        if (author) fd.append('author', author);
        if (_tocState.sourceProjectId) fd.append('project_id', _tocState.sourceProjectId);
        if (Array.isArray(_tocState.sourceProjectIds) && _tocState.sourceProjectIds.length) {
            fd.append('project_ids', JSON.stringify(_tocState.sourceProjectIds));
        }
        if (_tocState.localFile && _tocState.localFile.name.toLowerCase().endsWith('.epub')) {
            fd.append('file', _tocState.localFile, _tocState.localFile.name);
        }
        const chaptersJson = JSON.stringify(_tocState.chapters.map(c => (
            c.body_html
                ? { title: c.title, body_html: c.body_html, source_project_id: c.source_project_id || '' }
                : { title: c.title, body_html: '', paragraphs: c.paragraphs || [], source_project_id: c.source_project_id || '' }
        )));
        fd.append('chapters_file', new Blob([chaptersJson], { type: 'application/json' }), 'chapters.json');
        fd.append('save_to_project', saveToProject ? 'true' : 'false');
        fd.append('save_only', saveOnly ? 'true' : 'false');
        const cov = _coverState.toc || {};
        if (cov.file) fd.append('cover', cov.file, cov.file.name);
        else if (cov.url) fd.append('cover_url', cov.url);
        else if (cov.palette) fd.append('cover_palette', cov.palette);

        const resp = await apiFetch('/api/epub/rebuild-chapters', { method: 'POST', body: fd });
        if (!resp.ok) {
            const errJson = await resp.json().catch(() => ({}));
            throw new Error(errJson.error || '重建 EPUB 失敗');
        }
        if (saveOnly) {
            const saveData = await resp.json().catch(() => ({}));
            _tocState.chaptersDirty = false;
            _tocState.structureDirty = false;
            await loadSavedProjects();
            if (typeof renderAssistantScopePicker === 'function') renderAssistantScopePicker();
            const nVols = Number(saveData.saved_count || 0);
            const volMsg = nVols > 1 ? `（已更新全部 ${nVols} 卷）` : '（未下載檔案）';
            _setTocEditorStatus(`已儲存回原專案：「${title}」${volMsg}`, 'success');
            _setTocTopStatus(`已儲存回原專案：「${title}」${volMsg}`, 'success');
            showToast(`已更新並儲存回原專案${volMsg}`);
            return;
        }
        const blob = await resp.blob();
        const dlName = _parseContentDispositionFilename(resp.headers.get('Content-Disposition') || '', `${title}.epub`);
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = dlName;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        if (saveToProject) {
            _tocState.chaptersDirty = false;
            _tocState.structureDirty = false;
            await loadSavedProjects();
            if (typeof renderAssistantScopePicker === 'function') renderAssistantScopePicker();
        }
        _setTocEditorStatus(`完成！已更新目錄並下載：${dlName}`, 'success');
        showToast(`EPUB 目錄重建完成：${dlName}`);
    } catch (e) {
        _setTocEditorStatus(e.message || '重建失敗', 'error');
        showToast('重建失敗：' + e.message);
    } finally {
        _tocState.busy = false;
    }
}

async function _downloadReplacementJob(downloadUrl, fallbackName) {
    const resp = await apiFetch(downloadUrl);
    if (!resp.ok) {
        let msg = '下載替換結果失敗';
        try {
            const j = await resp.json();
            msg = j.error || msg;
        } catch (e) {}
        throw new Error(msg);
    }
    const blob = await resp.blob();
    const disp = resp.headers.get('Content-Disposition') || '';
    const dlName = _parseContentDispositionFilename(disp, fallbackName || 'replaced_books.zip');
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = dlName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    return dlName;
}

async function runBatchReplaceTool(dryRun) {
    if (_batchReplaceState.busy) return;
    const validRules = _batchReplaceState.rules.filter(r => r && r.enabled && String(r.src || '').length > 0);
    if (!validRules.length) {
        _setBatchReplaceStatus('請至少輸入一條已啟用的替換規則', 'error');
        return;
    }

    const previewBtn = document.getElementById('btnPreviewBatchReplace');
    const applyBtn = document.getElementById('btnApplyBatchReplace');
    _batchReplaceState.busy = true;
    if (previewBtn) previewBtn.disabled = true;
    if (applyBtn) applyBtn.disabled = true;
    _setBatchReplaceStatus(dryRun ? '正在掃描預覽替換結果...' : '正在執行批量替換...', 'info');

    try {
        let data;
        if (_batchReplaceState.mode === 'projects') {
            const val = document.getElementById('batchReplaceProjectSelect')?.value || '';
            if (!val) {
                throw new Error('請先選擇已保存的專案或合集');
            }
            let targetIds = [];
            if (val.startsWith('series:')) {
                const entry = _getSeriesEntry(val.slice('series:'.length));
                targetIds = entry
                    ? entry.volumes.filter(v => v.status === 'completed' || (v.meta && v.meta.result_file)).map(v => v.id)
                    : [];
            } else if (val.startsWith('project:')) {
                targetIds = [val.slice('project:'.length)];
            }
            if (!targetIds.length) {
                throw new Error('所選專案沒有已完成的翻譯檔案');
            }
            const resp = await apiFetch('/api/replacement/projects', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ task_ids: targetIds, rules: validRules, dry_run: Boolean(dryRun) }),
            });
            data = await resp.json();
            if (!resp.ok || data.status !== 'success') {
                throw new Error(data.error || '批量替換失敗');
            }
            _renderBatchReplaceReport(data);
            _setBatchReplaceStatus(
                dryRun
                    ? `預覽完成：預計替換 ${data.total_replacements || 0} 處（尚未寫入專案）`
                    : `已將 ${data.total_replacements || 0} 處替換寫入專案並更新質量報告`,
                'success'
            );
        } else {
            if (!_batchReplaceState.files.length) {
                throw new Error('請先選擇要替換的 EPUB 或 TXT 檔案');
            }
            const curLang = typeof normalizeOutputLanguage === 'function'
                ? normalizeOutputLanguage(state.settings?.output_language || 'zh-HK')
                : 'zh-HK';
            const isSimp = curLang === 'simplified';
            const filteredFileRules = validRules.filter(r => {
                if (!r.builtin) return true;
                const isSimpRule = String(r.id || '').startsWith('simp_') || String(r.group || '').includes('簡體');
                return isSimp ? isSimpRule : !isSimpRule;
            });
            if (!filteredFileRules.length) {
                throw new Error(isSimp ? '目前為簡體中文模式且無已啟用的簡體／自訂規則，請先點「載入預設簡體符號」或新增自訂規則' : '請至少輸入一條適用的替換規則');
            }
            const fd = new FormData();
            _batchReplaceState.files.forEach(f => fd.append('files', f));
            fd.append('rules', JSON.stringify(filteredFileRules));
            fd.append('dry_run', dryRun ? 'true' : 'false');

            const resp = await apiFetch('/api/replacement/files', { method: 'POST', body: fd });
            data = await resp.json();
            if (!resp.ok || data.status !== 'success') {
                throw new Error(data.error || '批量替換失敗');
            }
            _renderBatchReplaceReport(data);
            if (dryRun) {
                _setBatchReplaceStatus(`預覽完成：預計替換 ${data.total_replacements || 0} 處（未修改檔案）`, 'success');
            } else if (data.download_url) {
                const dlName = await _downloadReplacementJob(data.download_url, data.download_name);
                _setBatchReplaceStatus(`替換完成（共 ${data.total_replacements || 0} 處），已下載：${dlName}`, 'success');
                showToast(`批量替換完成並已下載：${dlName}`);
            } else {
                _setBatchReplaceStatus(`替換完成：共 ${data.total_replacements || 0} 處`, 'success');
            }
        }
    } catch (err) {
        const msg = err.message || '批量替換失敗';
        _setBatchReplaceStatus(msg, 'error');
        showToast(msg);
    } finally {
        _batchReplaceState.busy = false;
        if (previewBtn) previewBtn.disabled = false;
        if (applyBtn) applyBtn.disabled = false;
    }
}

