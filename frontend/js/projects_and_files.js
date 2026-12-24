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
        'assistant': 'AI 閱讀與改名助手',
        'prompts': '提示詞庫',
        'settings': '已保存 API 與偏好'
    };
    if (titles[page]) {
        document.getElementById('pageTitle').textContent = titles[page];
    }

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
            panel.classList.add('hidden');
            panel.innerHTML = '';
        }
        return;
    }

    const effectiveCount = Math.max(failedCount, errorLogs.length, failedTasks.length);
    state.stageFailures[stage] = { failedCount: effectiveCount, errorLogs, taskId, failedTasks };
    if (!panel) return;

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
                    batch_size: Math.max(500, parseInt(document.getElementById('extractBatchSize')?.value, 10) || 3000),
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

function _epubVolumeSortCompare(aName, bName) {
    const clean = (s) => String(s || '').normalize('NFC').replace(/(\.zh)?\.epub$/i, '');
    const sa = clean(aName);
    const sb = clean(bName);
    const extraRe = /외전|번외|특별|番外|外传|外傳|特别|特別|spinoff|side\s*story|extra|special/i;
    const baseA = _stripVolumeSuffixForBase(sa).toLowerCase();
    const baseB = _stripVolumeSuffixForBase(sb).toLowerCase();
    const baseCmp = _naturalCompare(baseA, baseB);
    if (baseCmp !== 0) return baseCmp;
    const exA = extraRe.test(sa) ? 1 : 0;
    const exB = extraRe.test(sb) ? 1 : 0;
    if (exA !== exB) return exA - exB;
    const numRe = /(?:(?:第|제)\s*(\d+)\s*(?:권|화|부|편|卷|冊|册|話|话|章)?|(\d+)\s*(?:권|화|부|편|卷|冊|册|話|话|章)|(?:vol(?:ume)?\.?|ep|ch|extra|외전|번외|番外|外傳)\s*(\d+))/i;
    const ma = sa.match(numRe);
    const mb = sb.match(numRe);
    const na = ma ? Number(ma[1] || ma[2] || ma[3]) : 999999;
    const nb = mb ? Number(mb[1] || mb[2] || mb[3]) : 999999;
    if (na !== nb) return na - nb;
    return _naturalCompare(sa, sb);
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
            return _naturalCompare(a.filename, b.filename);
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

function _updateMergeToolbar() {
    const toolbar = document.getElementById('projectMergeToolbar');
    if (!toolbar) return;
    const standalone = _getStandaloneProjects();
    const standaloneIds = new Set(standalone.map(p => p.id));
    state.selectedProjectIdsToGroup = (state.selectedProjectIdsToGroup || []).filter(id => standaloneIds.has(id));
    const seriesList = _getSeriesListForSelect();

    if (!state.authStatus.authenticated || (standalone.length < 2 && !(standalone.length >= 1 && seriesList.length >= 1))) {
        toolbar.classList.add('hidden');
        return;
    }
    toolbar.classList.remove('hidden');

    const count = state.selectedProjectIdsToGroup.length;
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
            && p.file_type === 'epub'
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
                const doneCount = vols.filter(v => v.status === 'completed').length;
                const allDone = doneCount === vols.length;
                const avgPct = Math.round(vols.reduce((s, v) => s + Number((v.progress && v.progress.percent) || 0), 0) / vols.length);
                return `
                    <div class="project-drawer-item" style="cursor:pointer;" onclick="openSeriesForExtraction('${sid}')">
                        <div class="project-drawer-title" title="${escapeHtml(entry.title)}">${escapeHtml(entry.title)}</div>
                        <div class="project-drawer-meta">
                            <span class="badge ${allDone ? 'badge-completed' : 'badge-processing'}">共 ${vols.length} 卷</span>
                            <span>完成 ${doneCount}/${vols.length} · ${avgPct}%</span>
                        </div>
                        <div class="project-drawer-actions" onclick="event.stopPropagation()">
                            <button class="btn btn-primary btn-sm" onclick="openSeriesForExtraction('${sid}')">開啟全部卷</button>
                            ${!allDone ? `<button class="btn btn-secondary btn-sm" onclick="resumeSeriesTranslation('${sid}')">連續翻譯</button>` : ''}
                            ${doneCount > 0 ? `<button class="btn btn-secondary btn-sm" onclick="openSeriesQuality('${sid}')">一次校對</button>` : ''}
                            <button class="btn btn-danger-outline btn-sm" onclick="deleteSavedSeries('${sid}')">刪除</button>
                        </div>
                    </div>
                `;
            }

            const p = entry.project;
            const prog = p.progress || {};
            const percent = Number(prog.percent || 0);
            const isUntranslated = (p.status === 'uploaded' || (percent === 0 && p.status !== 'completed'));
            const countText = prog.total_chunks > 0
                ? `${prog.completed_chunks}/${prog.total_chunks}`
                : `${percent}%`;
            const pid = escapeHtml(p.id);
            const cleanProjName = _cleanDisplayProjectTitle(p.original_filename || p.filename);
            return `
                <div class="project-drawer-item"${isUntranslated ? ` style="cursor:pointer;" onclick="openProjectForExtraction('${pid}')"` : ''}>
                    <div class="project-drawer-title" title="${escapeHtml(cleanProjName)}">${escapeHtml(cleanProjName)}</div>
                    <div class="project-drawer-meta">
                        <span class="badge ${_badgeClass(p.status)}">${_statusLabel(p.status)}</span>
                        <span>${countText}</span>
                    </div>
                    <div class="project-drawer-actions">
                        ${isUntranslated
                            ? `<button class="btn btn-primary btn-sm" onclick="event.stopPropagation(); openProjectForExtraction('${pid}')">前往 02 術語提取</button>`
                            : `${p.status !== 'completed' ? `<button class="btn btn-primary btn-sm" onclick="event.stopPropagation(); resumeProject('${pid}')">繼續翻譯</button>` : ''}
                               <button class="btn btn-secondary btn-sm" onclick="event.stopPropagation(); openProjectForExtraction('${pid}')">前往 02 術語提取</button>
                               ${p.status === 'completed' ? `<button class="btn btn-secondary btn-sm" onclick="event.stopPropagation(); openProjectQuality('${pid}')">校對</button>` : ''}
                               <button class="btn btn-secondary btn-sm" onclick="event.stopPropagation(); openProjectInAssistant('${pid}')">AI 閱讀助手</button>`
                        }
                        <button class="btn btn-danger-outline btn-sm" onclick="event.stopPropagation(); deleteSavedProject('${pid}')">刪除</button>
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
                const avgPct = Math.round(vols.reduce((s, v) => s + Number((v.progress && v.progress.percent) || 0), 0) / vols.length);
                const volsHtml = vols.map((v, idx) => {
                    const vp = v.progress || {};
                    const vpct = Number(vp.percent || 0);
                    const vtag = v.status === 'completed' ? '✓ 完成' : (vpct > 0 ? `${vpct}%` : _statusLabel(v.status));
                    return `<span class="badge ${v.status === 'completed' ? 'badge-completed' : ''}" style="font-size:11px;padding:3px 7px;" title="${escapeHtml(v.filename)}">第${idx + 1}卷 · ${vtag}</span>`;
                }).join('');

                return `
                    <div class="file-item project-card project-series-card">
                        <div class="project-card-header">
                            <div class="project-card-title">${escapeHtml(_cleanDisplayProjectTitle(entry.title))}</div>
                            <div class="project-card-meta">
                                <span class="badge ${allDone ? 'badge-completed' : 'badge-processing'}">合集專案 · 共 ${vols.length} 卷</span>
                                <span>已完成 ${doneCount} / ${vols.length} 卷 · 總進度 ${avgPct}%</span>
                            </div>
                        </div>
                        <div class="project-card-actions" onclick="event.stopPropagation()">
                            <button class="btn btn-primary btn-sm" onclick="openSeriesForExtraction('${sid}')">開啟全部 ${vols.length} 卷（02 術語提取）</button>
                            ${!allDone ? `<button class="btn btn-secondary btn-sm" onclick="resumeSeriesTranslation('${sid}')">連續翻譯剩餘卷</button>` : ''}
                            ${doneCount > 0 ? `<button class="btn btn-secondary btn-sm" onclick="openSeriesQuality('${sid}')">一次校對所有卷</button>` : ''}
                            <button class="btn btn-secondary btn-sm" onclick="openSeriesInAssistant('${sid}')">AI 閱讀助手</button>
                            ${hasAnyResult ? `<button class="btn btn-secondary btn-sm" onclick="downloadSeriesZip('${sid}')">下載全部 ZIP</button>` : ''}
                            ${hasAnyResult && vols.filter(v => v.file_type === 'epub' && ((v.meta && v.meta.result_file) || v.status === 'completed')).length >= 2 ? `<button class="btn btn-secondary btn-sm" onclick="loadSeriesIntoEpubMerger('${sid}', true)">一鍵無損合併 EPUB</button>` : ''}
                            <button class="btn btn-secondary btn-sm" onclick="ungroupSeries('${sid}')">拆分為單卷</button>
                            <button class="btn btn-danger-outline btn-sm" onclick="deleteSavedSeries('${sid}')">刪除</button>
                        </div>
                        <div class="project-series-vols">${volsHtml}</div>
                    </div>
                `;
            }

            const p = entry.project;
            const prog = p.progress || {};
            const meta = p.meta || {};
            const percent = Number(prog.percent || 0);
            const isUntranslated = (p.status === 'uploaded' || (percent === 0 && p.status !== 'completed'));
            const countText = prog.total_chunks > 0
                ? `${prog.completed_chunks} / ${prog.total_chunks} 段 (${percent}%)`
                : `${percent}%`;
            const pid = escapeHtml(p.id);
            const isChecked = (state.selectedProjectIdsToGroup || []).includes(p.id);
            const cleanName = _cleanDisplayProjectTitle(p.original_filename || p.filename);
            return `
                <div class="file-item project-card"${isUntranslated ? ' style="cursor:pointer;"' : ''}${isUntranslated ? ` onclick="openProjectForExtraction('${pid}')"` : ''}>
                    <div class="project-card-header">
                        <div class="project-card-title-row">
                            <input type="checkbox" class="proj-merge-cb" value="${pid}" ${isChecked ? 'checked' : ''} onchange="onToggleProjectMergeCheck('${pid}', this.checked)" onclick="event.stopPropagation()" title="勾選以合併為單一專案">
                            <span class="project-card-title" title="${escapeHtml(p.filename)}">${escapeHtml(cleanName)}</span>
                        </div>
                        <div class="project-card-meta">
                            <span class="badge ${_badgeClass(p.status)}">${_statusLabel(p.status)}</span>
                            <span>${escapeHtml((p.file_type || '').toUpperCase())}</span>
                            <span>進度：${countText}</span>
                        </div>
                    </div>
                    <div class="project-card-actions" onclick="event.stopPropagation()">
                        ${isUntranslated
                            ? `<button class="btn btn-primary btn-sm" onclick="openProjectForExtraction('${pid}')">前往 02 術語提取</button>`
                            : `${p.status !== 'completed' ? `<button class="btn btn-primary btn-sm" onclick="resumeProject('${pid}')">繼續翻譯</button>` : ''}
                               <button class="btn btn-secondary btn-sm" onclick="openProjectForExtraction('${pid}')">前往 02 術語提取</button>
                               ${p.status === 'completed' ? `<button class="btn btn-secondary btn-sm" onclick="openProjectQuality('${pid}')">漏翻校對</button>` : ''}
                               <button class="btn btn-secondary btn-sm" onclick="openProjectInAssistant('${pid}')">AI 閱讀助手</button>
                               ${meta.result_file ? `<button class="btn btn-secondary btn-sm" onclick="downloadProjectResult('${pid}')">下載</button>` : ''}`
                        }
                        <button class="btn btn-danger-outline btn-sm" onclick="deleteSavedProject('${pid}')">刪除</button>
                    </div>
                </div>
            `;
        }).join('');
    }
    _updateMergeToolbar();
    _refreshEpubMergeProjectSelect();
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
        if (typeof refreshInheritGlossaryOptions === 'function') refreshInheritGlossaryOptions();
        if (typeof updateExtractIncrementalUI === 'function') updateExtractIncrementalUI();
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
            ? `目前已載入 ${state.glossary.length} 詞`
            : (options.length > 0 ? `${options.length} 份可沿用` : '尚無可沿用專案');
    }
    if (directBtn) {
        directBtn.classList.toggle('hidden', !state.glossary || state.glossary.length === 0);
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

async function openSeriesForExtraction(seriesId) {
    try {
        const entry = await _loadSeriesIntoWorkspace(seriesId);
        closeSidebar();
        navigateTo('glossary-extract');
        showToast(`已載入合集「${entry.title}」（共 ${entry.volumes.length} 卷）`);
    } catch (e) {
        showToast('載入合集失敗: ' + e.message);
    }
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
    _triggerAuthenticatedDownload('/api/download-batch-zip', `${cleanTitle}.zh.zip`, {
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

    validFiles.sort((a, b) => _naturalCompare(a.name, b.name));

    const shouldGroupAsSeries = validFiles.length >= 2 && state.authStatus.authenticated;
    const batchSeriesId = shouldGroupAsSeries
        ? `series_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`
        : '';
    const batchSeriesTitle = shouldGroupAsSeries
        ? _deriveSeriesTitle(validFiles.map(f => f.name), validFiles.length)
        : '';
    let uploadedCount = 0;

    for (let idx = 0; idx < validFiles.length; idx++) {
        const file = validFiles[idx];
        const formData = new FormData();
        formData.append('file', file);
        if (shouldGroupAsSeries) {
            formData.append('series_id', batchSeriesId);
            formData.append('series_title', batchSeriesTitle);
            formData.append('volume_index', String(idx + 1));
        }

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
                uploadedCount++;
                state.currentProjectId = data.project_id || state.currentProjectId;
                if (batchSeriesId) state.currentSeriesId = batchSeriesId;
                state.files.push({
                    name: file.name,
                    path: data.filepath,
                    size: file.size,
                    type: data.file_type,
                    projectId: data.project_id,
                    seriesId: batchSeriesId || null,
                    seriesTitle: batchSeriesTitle || null
                });
                if (!shouldGroupAsSeries) {
                    showToast(`${file.name} 上傳成功`);
                }
            } else {
                showToast(`${file.name} 上傳失敗: ${data.error || '未知錯誤'}`);
            }
        } catch (error) {
            showToast(`上傳失敗: ${error.message}`);
        }
    }

    if (uploadedCount > 0 && state.authStatus.authenticated) {
        await loadSavedProjects();
        if (shouldGroupAsSeries) {
            showToast(`已將 ${uploadedCount} 卷建立為專案「${batchSeriesTitle}」`);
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
    detectedGroups: [],
};

function _isCompletedEpubProject(p) {
    return Boolean(p && p.file_type === 'epub' && (p.status === 'completed' || (p.meta && p.meta.result_file)));
}

function _detectAutoMergeGroups() {
    const entries = _groupProjectsIntoDisplayEntries(state.projects || []);
    const groups = [];
    const groupedProjectIds = new Set();

    entries.forEach(entry => {
        if (entry.kind === 'series') {
            const epubs = entry.volumes.filter(_isCompletedEpubProject);
            if (epubs.length >= 2) {
                epubs.forEach(v => groupedProjectIds.add(v.id));
                const cleanTitle = _stripVolumeSuffixForBase(entry.title) || entry.title;
                groups.push({
                    id: `series:${entry.seriesId}`,
                    title: cleanTitle,
                    displayTitle: entry.title,
                    volumes: epubs,
                    sourceLabel: '合集專案',
                });
            }
        }
    });

    // Also auto-group standalone completed EPUBs sharing the same normalized series stem
    const standaloneByBase = new Map();
    (state.projects || []).forEach(p => {
        if (!_isCompletedEpubProject(p) || groupedProjectIds.has(p.id)) return;
        const raw = p.original_filename || p.filename || '';
        const base = _stripVolumeSuffixForBase(raw);
        const key = base.toLowerCase();
        if (!key) return;
        if (!standaloneByBase.has(key)) standaloneByBase.set(key, { base, volumes: [] });
        standaloneByBase.get(key).volumes.push(p);
    });
    standaloneByBase.forEach((bucket, key) => {
        if (bucket.volumes.length >= 2) {
            bucket.volumes.sort((a, b) => _epubVolumeSortCompare(a.original_filename || a.filename, b.original_filename || b.filename));
            groups.push({
                id: `auto:${key}`,
                title: bucket.base,
                displayTitle: `${bucket.base}（自動分組）`,
                volumes: bucket.volumes,
                sourceLabel: '同名多卷自動識別',
            });
        }
    });

    return groups;
}

function _renderEpubMergeAutoBar() {
    const bar = document.getElementById('epubMergeAutoBar');
    if (!bar) return;
    const groups = _detectAutoMergeGroups();
    _epubMergeState.detectedGroups = groups;
    if (!groups.length) {
        bar.classList.add('hidden');
        bar.innerHTML = '';
        return;
    }
    bar.classList.remove('hidden');
    bar.innerHTML =
        '<div class="epub-merge-auto-header">自動識別到的多卷已翻譯 EPUB（一鍵整套加入或直接合併下載，不用逐卷點選）</div>' +
        groups.map((g, idx) => `
            <div class="epub-merge-auto-row">
                <div class="epub-merge-auto-title">
                    <strong>${escapeHtml(g.displayTitle)}</strong>
                    <span class="epub-merge-tag" style="margin-left:6px;">${escapeHtml(g.sourceLabel)} · ${g.volumes.length} 卷</span>
                </div>
                <div class="epub-merge-auto-actions">
                    <button type="button" class="btn btn-primary btn-sm" onclick="quickMergeDetectedGroup(${idx}, true)">一鍵無損合併下載</button>
                    <button type="button" class="btn btn-secondary btn-sm" onclick="quickMergeDetectedGroup(${idx}, false)">匯入書單微調</button>
                </div>
            </div>
        `).join('');
}

function quickMergeDetectedGroup(groupIdx, autoRun = true) {
    const grp = (_epubMergeState.detectedGroups || [])[groupIdx];
    if (!grp || !grp.volumes || grp.volumes.length < 2) return;
    _loadVolumesIntoEpubMerger(grp.volumes, grp.title, autoRun);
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
        runEpubMerge();
    } else {
        const card = document.getElementById('epubMergeCard');
        if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
}

function _refreshEpubMergeProjectSelect() {
    _renderEpubMergeAutoBar();
    _refreshBatchReplaceProjectSelect();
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
                    `<option value="series:${escapeHtml(entry.seriesId)}">【整個合集】${escapeHtml(entry.title)}（共 ${epubs.length} 卷）</option>`
                );
            }
            epubs.forEach(p => {
                const label = p.original_filename || p.filename || p.id;
                singleOpts.push(`<option value="project:${escapeHtml(p.id)}">${escapeHtml(label)}</option>`);
            });
        } else if (_isCompletedEpubProject(entry.project)) {
            const p = entry.project;
            const label = p.original_filename || p.filename || p.id;
            singleOpts.push(`<option value="project:${escapeHtml(p.id)}">${escapeHtml(label)}</option>`);
        }
    });

    let html = '<option value="">選擇已完成的 EPUB 合集或單卷...</option>';
    if (seriesOpts.length) {
        html += `<optgroup label="合集專案（一次加入全部卷）">${seriesOpts.join('')}</optgroup>`;
    }
    if (singleOpts.length) {
        html += `<optgroup label="單卷 EPUB">${singleOpts.join('')}</optgroup>`;
    }
    sel.innerHTML = html;
    if (prev && sel.querySelector(`option[value="${CSS.escape(prev)}"]`)) {
        sel.value = prev;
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

function _renderEpubMergeQueue() {
    const wrap = document.getElementById('epubMergeQueueWrap');
    const list = document.getElementById('epubMergeQueueList');
    const countEl = document.getElementById('epubMergeQueueCount');
    const clearBtn = document.getElementById('btnClearEpubMergeQueue');
    const mergeBtn = document.getElementById('btnStartEpubMerge');
    const items = _epubMergeState.items;

    if (countEl) countEl.textContent = `已選 ${items.length} 本 EPUB`;
    if (wrap) wrap.classList.toggle('hidden', items.length === 0);
    if (clearBtn) clearBtn.classList.toggle('hidden', items.length === 0);
    if (mergeBtn) mergeBtn.disabled = _epubMergeState.isMerging || items.length < 2;

    if (!list) return;
    list.innerHTML = items.map((item, idx) => {
        const uid = escapeHtml(item.uid);
        const tag = item.type === 'project' ? '已保存專案' : '本地 EPUB';
        const sizeLabel = item.size > 0 ? ` (${formatFileSize(item.size)})` : '';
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
                    <span class="epub-merge-name" title="${escapeHtml(item.name)}">${escapeHtml(item.name)}${escapeHtml(sizeLabel)}</span>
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

function _addLocalEpubFilesToMerge(fileList) {
    const incoming = Array.from(fileList || []).filter(f => f && f.name.toLowerCase().endsWith('.epub'));
    if (!incoming.length) {
        showToast('請選擇 .epub 格式的檔案');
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
    _loadVolumesIntoEpubMerger(epubVols, entry.title || '', autoRun);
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
    const nameEl = document.getElementById('epubMergeCoverName');
    const clearBtn = document.getElementById('btnClearEpubMergeCover');
    if (nameEl) nameEl.textContent = file.name;
    if (clearBtn) clearBtn.classList.remove('hidden');
}

function clearEpubMergeCover() {
    _epubMergeState.coverFile = null;
    const input = document.getElementById('epubMergeCoverInput');
    const nameEl = document.getElementById('epubMergeCoverName');
    const clearBtn = document.getElementById('btnClearEpubMergeCover');
    if (input) input.value = '';
    if (nameEl) nameEl.textContent = '未選擇自訂封面（將沿用首卷封面）';
    if (clearBtn) clearBtn.classList.add('hidden');
}

async function runEpubMerge() {
    if (_epubMergeState.isMerging) return;
    if (_epubMergeState.items.length < 2) {
        _setEpubMergeStatus('請至少選擇 2 本 EPUB 檔案再進行合併。', 'error');
        return;
    }

    _epubMergeState.isMerging = true;
    _renderEpubMergeQueue();
    const titleVal = (document.getElementById('epubMergeTitleInput')?.value || '').trim();
    const authorVal = (document.getElementById('epubMergeAuthorInput')?.value || '').trim();
    _setEpubMergeStatus(`正在無損合併 ${_epubMergeState.items.length} 本 EPUB，請稍候...`, 'info');
    showToast(`正在無損合併 ${_epubMergeState.items.length} 本 EPUB...`);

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
        if (_epubMergeState.coverFile) fd.append('cover', _epubMergeState.coverFile, _epubMergeState.coverFile.name);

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

// ==================== 批量替換工具 (Stage 01) ====================

const _batchReplaceState = {
    mode: 'files',
    files: [],
    rules: [{ src: '', dst: '', regex: false, case_sensitive: true, enabled: true }],
    busy: false,
};

document.addEventListener('DOMContentLoaded', () => {
    _renderBatchReplaceRules();
    _renderBatchReplaceFiles();
});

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

function _refreshBatchReplaceProjectSelect() {
    const sel = document.getElementById('batchReplaceProjectSelect');
    if (!sel) return;
    const prev = sel.value;
    const entries = _groupProjectsIntoDisplayEntries(state.projects || []);
    const isCompletedTranslatable = p => {
        if (!p || p.status !== 'completed') return false;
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
                seriesOpts.push(`<option value="series:${escapeHtml(entry.seriesId)}">【整個合集】${escapeHtml(entry.title)}（${doneVols.length} 卷）</option>`);
            }
            doneVols.forEach(p => {
                const label = _cleanDisplayProjectTitle(p.original_filename || p.filename || p.id);
                singleOpts.push(`<option value="project:${escapeHtml(p.id)}">${escapeHtml(label)}</option>`);
            });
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
    }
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
    if (!container) return;

    const active = _batchReplaceState.rules.filter(r => r.enabled && r.src).length;
    if (countEl) countEl.textContent = `${active} / ${_batchReplaceState.rules.length} 條啟用`;

    const visible = _batchReplaceState.rules
        .map((rule, idx) => ({ rule, idx }))
        .filter(({ rule }) => !kw || String(rule.src || '').toLowerCase().includes(kw) || String(rule.dst || '').toLowerCase().includes(kw));

    if (!visible.length) {
        container.innerHTML = `<div style="padding:16px;text-align:center;font-size:13px;color:var(--text-muted);">${kw ? '沒有符合搜尋的規則' : '尚未新增規則'}</div>`;
        return;
    }

    container.innerHTML = visible.map(({ rule, idx }) => `
        <div class="br-rule-row">
            <input type="checkbox" ${rule.enabled ? 'checked' : ''} onchange="updateBatchReplaceRule(${idx}, 'enabled', this.checked)">
            <input type="text" class="form-input br-rule-input" data-field="src" value="${escapeHtml(rule.src)}" placeholder="尋找原文 / 正則" oninput="updateBatchReplaceRule(${idx}, 'src', this.value)">
            <span class="br-rule-arrow">→</span>
            <input type="text" class="form-input br-rule-input" data-field="dst" value="${escapeHtml(rule.dst)}" placeholder="替換為（可留空）" oninput="updateBatchReplaceRule(${idx}, 'dst', this.value)">
            <label class="br-rule-flag"><input type="checkbox" ${rule.regex ? 'checked' : ''} onchange="updateBatchReplaceRule(${idx}, 'regex', this.checked)"> 正則</label>
            <label class="br-rule-flag"><input type="checkbox" ${rule.case_sensitive ? 'checked' : ''} onchange="updateBatchReplaceRule(${idx}, 'case_sensitive', this.checked)"> 大小寫</label>
            <button type="button" class="btn btn-secondary btn-sm" onclick="deleteBatchReplaceRule(${idx})">刪</button>
        </div>
    `).join('');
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

function _renderBatchReplaceReport(data) {
    const box = document.getElementById('batchReplaceReportBox');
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
                targetIds = entry ? entry.volumes.filter(v => v.status === 'completed').map(v => v.id) : [];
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
            const fd = new FormData();
            _batchReplaceState.files.forEach(f => fd.append('files', f));
            fd.append('rules', JSON.stringify(validRules));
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

