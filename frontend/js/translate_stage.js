// ==================== 翻譯與斷點 ====================

function loadTranslateDefaultPrompt() {
    const text = getBuiltinPromptText('translate');
    applyStagePromptOverride('translate', text, '已載入「正文翻譯」預設範本');
}

function clearTranslatePrompt() {
    applyStagePromptOverride('translate', '', '已清空自訂提示詞，將使用系統預設');
}

function _updateTranslateResultButtons() {
    const batchCount = Array.isArray(state.completedBatchTasks) ? state.completedBatchTasks.length : 0;
    const isMulti = batchCount > 1;
    const singleDl = document.getElementById('btnDownloadSingleResult');
    const singleQc = document.getElementById('btnGoSingleQc');
    const batchZip = document.getElementById('btnDownloadBatchZip');
    const batchQc = document.getElementById('btnBatchQualityCheck');
    const banner = document.getElementById('translateResultBanner');

    if (singleDl) singleDl.classList.toggle('hidden', isMulti);
    if (singleQc) singleQc.classList.toggle('hidden', isMulti);
    if (batchZip) {
        batchZip.classList.toggle('hidden', !isMulti);
        if (isMulti) batchZip.textContent = `下載全部卷 (.zip · 共 ${batchCount} 卷)`;
    }
    if (batchQc) {
        batchQc.classList.toggle('hidden', !isMulti);
        if (isMulti) batchQc.textContent = `一次校對所有卷 (共 ${batchCount} 卷)`;
    }
    if (banner) {
        banner.textContent = isMulti
            ? `多卷連續翻譯完成（共 ${batchCount} 卷），已全部儲存結果並同步共用術語表。`
            : '翻譯完成，已儲存結果並更新專案狀態。';
    }
}

function renderTranslateQueue() {
    const card = document.getElementById('translateBatchQueueCard');
    const listEl = document.getElementById('translateQueueList');
    const summaryEl = document.getElementById('translateQueueSummary');
    const btn = document.getElementById('btnTranslate');

    const files = Array.isArray(state.files) ? state.files : [];
    const queue = Array.isArray(state.translateQueue) ? state.translateQueue : [];
    const items = queue.length > 0
        ? queue
        : files.map((f, idx) => ({ index: idx, name: f.name, status: 'pending', detail: '' }));

    if (btn && !state.translateBatchActive && !(state.stoppedTasks && state.stoppedTasks.translate)) {
        const span = btn.querySelector('span');
        const label = files.length > 1 ? `開始連續翻譯全部 (${files.length} 卷)` : '開始翻譯';
        if (span) span.textContent = label;
        else btn.textContent = label;
    }

    if (!card || !listEl) return;
    const isRunningOrMulti = items.length > 1 || (items.length === 1 && state.translateBatchActive);
    if (items.length === 0 || !isRunningOrMulti) {
        card.classList.add('hidden');
        return;
    }

    card.classList.remove('hidden');
    const doneCount = items.filter(it => it.status === 'completed').length;
    if (summaryEl) {
        summaryEl.textContent = `已完成 ${doneCount} / ${items.length} 卷`;
    }

    const statusMap = {
        pending: { label: '等待中', cls: 'badge' },
        running: { label: '翻譯中', cls: 'badge badge-processing' },
        completed: { label: '已完成', cls: 'badge badge-completed' },
        stopped: { label: '已停止', cls: 'badge badge-processing' },
        error: { label: '失敗', cls: 'badge badge-error' }
    };

    const _fmtClock = (iso) => {
        if (!iso) return '—';
        try {
            const d = new Date(iso);
            if (isNaN(d.getTime())) return String(iso);
            return d.toLocaleTimeString('zh-TW', { hour12: false });
        } catch (e) {
            return '—';
        }
    };

    listEl.innerHTML = items.map((it, idx) => {
        const st = statusMap[it.status] || statusMap.pending;
        const pct = Math.max(0, Math.min(100, Math.round(Number(it.percent || (it.status === 'completed' ? 100 : 0)))));
        const stepText = it.stepLabel || (it.status === 'completed' ? '已完成' : (it.status === 'running' ? '正文翻譯中' : st.label));
        const segText = (it.total && it.total > 0) ? `${it.processed || 0} / ${it.total} 段 (${pct}%)` : (it.detail || `${pct}%`);
        const tsText = it.lastActivityAt ? `最後活動 ${_fmtClock(it.lastActivityAt)}` : '';
        return `
            <div class="tq-vol-row">
                <div class="tq-vol-head">
                    <div style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">
                        <span class="mono" style="color:var(--text-muted);margin-right:6px;">第 ${idx + 1} 卷</span>
                        <strong>${escapeHtml(it.name || '')}</strong>
                    </div>
                    <div style="display:flex;align-items:center;gap:6px;flex-shrink:0;">
                        <span class="badge" style="font-size:11px;">${escapeHtml(stepText)}</span>
                        <span class="${st.cls}">${st.label}</span>
                    </div>
                </div>
                <div class="tq-vol-bar-track"><div class="tq-vol-bar-fill" style="width:${pct}%"></div></div>
                <div class="tq-vol-meta">
                    <span>段落：${escapeHtml(segText)}</span>
                    <span>${escapeHtml(tsText)}</span>
                </div>
            </div>
        `;
    }).join('');
}

function _buildTranslateCommonPayload() {
    const settings = loadSettings();
    const useGlossary = document.getElementById('useGlossary').checked;
    const promptSub = typeof getStagePromptSubmission === 'function'
        ? getStagePromptSubmission('translate')
        : {
            prompt_id: document.getElementById('translatePromptSelect')?.value || undefined,
            custom_prompt: document.getElementById('translatePrompt').value,
            use_system_default: false
        };
    const maxWorkers = Math.max(1, parseInt(document.getElementById('maxWorkers').value, 10) || 10);
    const batchSize = Math.max(1, parseInt(document.getElementById('batchSize').value, 10) || 15);
    const inlineKey = getStageSessionKey('translate');
    const apiConfigId = inlineKey ? '' : (document.getElementById('translateApiConfigSelect')?.value || '');
    const stageUrl = document.getElementById('translateApiUrl')?.value.trim() || settings.translate_api_url;
    const stageModel = document.getElementById('translateApiModel')?.value.trim() || settings.translate_api_model;
    const outputLanguage = typeof normalizeOutputLanguage === 'function'
        ? normalizeOutputLanguage(settings.output_language)
        : (settings.output_language || 'zh-HK');
    return {
        glossary: useGlossary ? state.glossary : [],
        api_config_id: apiConfigId || undefined,
        prompt_id: promptSub.prompt_id,
        base_url: stageUrl,
        model: stageModel,
        custom_prompt: promptSub.custom_prompt,
        use_system_default: promptSub.use_system_default,
        max_workers: maxWorkers,
        batch_size: batchSize,
        delay: 0.0,
        use_glossary: useGlossary,
        output_language: outputLanguage,
        target_lang: outputLanguage
    };
}

async function startTranslation() {
    if (!hasAnyKeyForRole('translate')) {
        showToast('請先設定翻譯 API 金鑰');
        openAccessModal('translate');
        return;
    }

    if (state.files.length === 0) {
        showToast('請先上傳文件');
        navigateTo('files');
        return;
    }

    const btn = document.getElementById('btnTranslate');
    const progress = document.getElementById('translateProgress');
    const result = document.getElementById('translateResult');
    const isRestartAfterStopOrComplete = Boolean(
        (state.stoppedTasks && state.stoppedTasks.translate)
        || (btn && btn.textContent.includes('重新開始'))
        || (result && !result.classList.contains('hidden'))
    );
    if (isRestartAfterStopOrComplete) {
        const confirmed = confirm('確定要重新開始翻譯嗎？\n這將清除目前的翻譯進度並從第 1 段重新翻譯（如要接續已翻譯段落，請點「繼續翻譯」）。');
        if (!confirmed) return;
    }

    state.translateQueue = state.files.map((f, idx) => ({
        index: idx,
        name: f.name,
        projectId: f.projectId || null,
        status: 'pending',
        detail: ''
    }));
    state.completedBatchTasks = [];
    state.translateBatchStopRequested = false;

    const indicesToRun = state.files.map((_, idx) => idx);
    await _runTranslateFileQueue(indicesToRun, isRestartAfterStopOrComplete);
}

async function _runTranslateFileQueue(fileIndices, isRestartFirst = false) {
    const btn = document.getElementById('btnTranslate');
    const progress = document.getElementById('translateProgress');
    const result = document.getElementById('translateResult');
    const totalFiles = state.files.length;

    btn.disabled = true;
    state.translatedFilePath = null;
    state.translateBatchActive = true;
    state.translateBatchStopRequested = false;
    progress.classList.remove('hidden');
    result.classList.add('hidden');
    clearStageResumeState('translate');
    const statsContainer = document.getElementById('translateStatsContainer');
    if (statsContainer) statsContainer.innerHTML = '';

    const commonCfg = _buildTranslateCommonPayload();
    if (state.authStatus.authenticated && commonCfg.use_glossary && Array.isArray(state.glossary) && state.glossary.length > 0 && typeof syncGlossaryToServer === 'function') {
        try { await syncGlossaryToServer(); } catch (e) {}
    }

    let aggTranslated = 0;
    let aggRetried = 0;
    let aggFailed = 0;
    const aggErrorLogs = [];
    const failedTasksList = [];
    let stoppedMidBatch = false;
    if (typeof updateStageFailurePanel === 'function') {
        updateStageFailurePanel('translate', { failedCount: 0 });
    }

    for (let pos = 0; pos < fileIndices.length; pos++) {
        if (state.translateBatchStopRequested) {
            stoppedMidBatch = true;
            break;
        }
        const fileIdx = fileIndices[pos];
        const activeFile = state.files[fileIdx];
        if (!activeFile) continue;

        const qItem = state.translateQueue[fileIdx];
        if (qItem) {
            qItem.status = 'running';
            qItem.detail = totalFiles > 1 ? `(${fileIdx + 1}/${totalFiles})` : '';
        }
        renderTranslateQueue();

        const volPrefix = totalFiles > 1 ? `[第 ${fileIdx + 1}/${totalFiles} 卷 · ${activeFile.name}] ` : '';
        updateProgressDisplay('translate', {
            percent: 0,
            processed: 0,
            total: 0,
            speed: 0,
            message: `${volPrefix}${isRestartFirst && pos === 0 ? '正在重置並重新開始翻譯...' : '準備中...'}`
        });

        const controller = new AbortController();
        state.taskId = activeFile.projectId || ('task_' + Date.now() + '_' + fileIdx);
        state.currentProjectId = activeFile.projectId || state.taskId;
        state.activeTasks.translate = { taskId: null, controller };
        setStageRunningState('translate', true);

        try {
            const response = await apiFetch('/api/translate', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                byokRole: 'translate',
                signal: controller.signal,
                body: JSON.stringify({
                    task_id: state.taskId,
                    project_id: state.currentProjectId,
                    file: activeFile.path,
                    file_type: activeFile.type,
                    ...commonCfg,
                    post_replace_config: (!state.authStatus.authenticated && typeof getGuestPostReplaceConfigPayload === 'function')
                        ? getGuestPostReplaceConfigPayload()
                        : undefined,
                    restart: Boolean(isRestartFirst && pos === 0)
                })
            });

            const data = await response.json();
            if (data.status !== 'success') {
                throw new Error(data.error || '啟動翻譯失敗');
            }

            state.taskId = data.task_id;
            state.currentProjectId = data.project_id || data.task_id;
            state.activeTasks.translate = { taskId: data.task_id, controller: null };

            const outcome = await pollTranslationProgressAsync(state.taskId, volPrefix, qItem);
            if (outcome.status === 'completed') {
                if (qItem) {
                    qItem.status = 'completed';
                    qItem.stepLabel = '已完成';
                    qItem.percent = 100;
                    if (outcome.total) {
                        qItem.processed = outcome.total;
                        qItem.total = outcome.total;
                    }
                    qItem.lastActivityAt = new Date().toISOString();
                    qItem.detail = '完成';
                }
                state.translatedFilePath = outcome.result_file;
                state.lastTranslateTaskId = state.taskId;
                localStorage.setItem('last_translate_task_id', state.taskId);
                if (!state.completedBatchTasks.some(t => t.taskId === state.taskId)) {
                    state.completedBatchTasks.push({
                        taskId: state.taskId,
                        projectId: state.currentProjectId,
                        title: activeFile.name,
                        fileType: activeFile.type,
                        resultFile: outcome.result_file,
                        stats: outcome.stats || {}
                    });
                }
                aggTranslated += (outcome.stats && outcome.stats.translated) || 0;
                aggRetried += (outcome.stats && outcome.stats.retried) || 0;
                const fileFailCnt = (outcome.stats && outcome.stats.failed) || 0;
                aggFailed += fileFailCnt;
                if (fileFailCnt > 0) {
                    const logs = (outcome.stats && outcome.stats.error_logs) || [];
                    logs.forEach(el => {
                        if (aggErrorLogs.length < 200) {
                            aggErrorLogs.push({
                                ...el,
                                label: totalFiles > 1 ? `${activeFile.name} · ${el.label || ''}` : (el.label || activeFile.name)
                            });
                        }
                    });
                    failedTasksList.push({ taskId: state.taskId, name: activeFile.name, failedCount: fileFailCnt });
                }
            } else if (outcome.status === 'stopped') {
                if (qItem) {
                    qItem.status = 'stopped';
                    qItem.detail = `${outcome.done || 0}/${outcome.total || 0}`;
                }
                const remainingIndices = fileIndices.slice(pos + 1);
                setStageStoppedResumeState('translate', {
                    taskId: state.taskId,
                    done: outcome.done || 0,
                    total: outcome.total || 0,
                    remainingFileIndices: remainingIndices
                });
                showStageStoppedNotice('translate', outcome.done || 0, outcome.total || 0);
                stoppedMidBatch = true;
                break;
            } else {
                if (qItem) {
                    qItem.status = 'error';
                    qItem.detail = outcome.error || '失敗';
                }
                aggFailed += 1;
                if (aggErrorLogs.length < 200) {
                    aggErrorLogs.push({ index: fileIdx, label: activeFile.name, reason: outcome.error || '翻譯失敗' });
                }
                failedTasksList.push({ taskId: state.taskId, name: activeFile.name, failedCount: 1 });
                showToast(`${activeFile.name} 翻譯失敗: ${outcome.error || '未知錯誤'}`);
            }
        } catch (error) {
            if (error && error.name === 'AbortError') {
                if (qItem) qItem.status = 'stopped';
                const remainingIndices = fileIndices.slice(pos);
                setStageStoppedResumeState('translate', {
                    taskId: state.taskId,
                    done: 0,
                    total: 0,
                    remainingFileIndices: remainingIndices
                });
                showStageStoppedNotice('translate', 0, 0);
                stoppedMidBatch = true;
                break;
            }
            if (qItem) {
                qItem.status = 'error';
                qItem.detail = error.message || '失敗';
            }
            aggFailed += 1;
            if (aggErrorLogs.length < 200) {
                aggErrorLogs.push({ index: fileIdx, label: activeFile.name, reason: error.message || '翻譯失敗' });
            }
            failedTasksList.push({ taskId: state.taskId, name: activeFile.name, failedCount: 1 });
            showToast(`${activeFile.name} 翻譯失敗: ${error.message}`);
        } finally {
            setStageRunningState('translate', false);
            renderTranslateQueue();
        }
    }

    state.translateBatchActive = false;
    btn.disabled = false;
    progress.classList.add('hidden');
    await loadSavedProjects();
    renderTranslateQueue();

    if (!stoppedMidBatch && state.completedBatchTasks.length > 0) {
        clearStageResumeState('translate');
        const lastTask = state.completedBatchTasks[state.completedBatchTasks.length - 1];
        state.taskId = lastTask.taskId;
        state.lastTranslateTaskId = lastTask.taskId;
        state.translatedFilePath = lastTask.resultFile;
        result.classList.remove('hidden');
        _updateTranslateResultButtons();

        if (statsContainer) {
            const totalDone = aggTranslated || (lastTask.stats && lastTask.stats.translated) || 0;
            const totalRetried = aggRetried || (lastTask.stats && lastTask.stats.retried) || 0;
            const totalFailed = aggFailed || (lastTask.stats && lastTask.stats.failed) || 0;
            statsContainer.innerHTML = `
                <div class="stats-summary-card">
                    <h4>翻譯質量摘要${state.completedBatchTasks.length > 1 ? `（合計 ${state.completedBatchTasks.length} 卷）` : ''}</h4>
                    <div class="stats-summary-grid">
                        <div class="stats-summary-cell">
                            <div class="num">${totalDone}</div>
                            <div class="lbl">已處理段落</div>
                        </div>
                        <div class="stats-summary-cell">
                            <div class="num">${totalRetried}</div>
                            <div class="lbl">自動重試</div>
                        </div>
                        <div class="stats-summary-cell">
                            <div class="num" style="${totalFailed > 0 ? 'color:var(--accent-danger,#A63232);' : ''}">${totalFailed}</div>
                            <div class="lbl">失敗／待複查段落</div>
                        </div>
                    </div>
                </div>
            `;
        }
        const finalFailCnt = aggFailed || (lastTask.stats && lastTask.stats.failed) || 0;
        if (typeof updateStageFailurePanel === 'function') {
            updateStageFailurePanel('translate', {
                failedCount: finalFailCnt,
                errorLogs: aggErrorLogs.length > 0 ? aggErrorLogs : ((lastTask.stats && lastTask.stats.error_logs) || []),
                failedTasks: failedTasksList.length > 0 ? failedTasksList : (finalFailCnt > 0 ? [{ taskId: lastTask.taskId, name: lastTask.title, failedCount: finalFailCnt }] : []),
                taskId: lastTask.taskId,
                askPrompt: finalFailCnt > 0
            });
        }
        showToast(finalFailCnt > 0
            ? `翻譯完成，有 ${finalFailCnt} 項失敗，請查看錯誤日誌並重試`
            : (state.completedBatchTasks.length > 1
                ? `全部 ${state.completedBatchTasks.length} 卷翻譯完成！`
                : '翻譯完成'));
    } else if (aggFailed > 0 && typeof updateStageFailurePanel === 'function') {
        updateStageFailurePanel('translate', {
            failedCount: aggFailed,
            errorLogs: aggErrorLogs,
            failedTasks: failedTasksList,
            askPrompt: true
        });
        showToast(`翻譯結束，共有 ${aggFailed} 項失敗，請查看錯誤日誌並重試`);
    }
}

function pollTranslationProgressAsync(targetTaskId = state.taskId, volPrefix = '', qItem = null) {
    return new Promise((resolve) => {
        const startTime = Date.now();
        let lastProcessed = 0;
        let lastTime = startTime;
        let inFlight = false;

        const interval = setInterval(async () => {
            if (inFlight) return;
            inFlight = true;
            try {
                const response = await apiFetch(`/api/progress/${encodeURIComponent(targetTaskId)}`);
                const data = await response.json();

                if (data.status === 'processing' || data.status === 'running' || data.status === 'stopping') {
                    const progressData = data.progress || {};
                    const st = data.stats || {};
                    const percent = progressData.percent || 0;
                    const processed = progressData.processed || progressData.current || 0;
                    const total = progressData.total || 0;
                    const failCnt = st.failed ?? progressData.failed ?? 0;
                    const errLogs = st.error_logs || progressData.error_logs || [];
                    const rawMsg = data.status === 'stopping' ? '正在停止...' : (progressData.message || '翻譯中...');
                    const message = `${volPrefix}${rawMsg}`;

                    if (qItem) {
                        const prevStep = qItem.stepLabel;
                        const prevPct = qItem.percent;
                        const prevProc = qItem.processed;
                        qItem.status = 'running';
                        qItem.stepLabel = data.step_label || '正文翻譯中';
                        qItem.processed = processed;
                        qItem.total = total;
                        qItem.percent = percent;
                        qItem.lastActivityAt = data.last_activity_at || new Date().toISOString();
                        const queueCardVisible = (state.translateQueue || []).length > 1 || state.translateBatchActive;
                        if (queueCardVisible && (prevStep !== qItem.stepLabel || prevPct !== percent || prevProc !== processed)) {
                            renderTranslateQueue();
                        }
                    }

                    const now = Date.now();
                    const timeDiff = (now - lastTime) / 1000;
                    const processedDiff = processed - lastProcessed;
                    const speed = timeDiff > 0 ? Math.max(0, processedDiff / timeDiff) : 0;

                    lastProcessed = processed;
                    lastTime = now;

                    const remaining = total - processed;
                    const eta = speed > 0 ? remaining / speed : 0;

                    updateProgressDisplay('translate', {
                        percent,
                        processed,
                        total,
                        speed,
                        eta,
                        failed: failCnt,
                        message
                    });
                    if (failCnt > 0 && typeof updateStageFailurePanel === 'function') {
                        updateStageFailurePanel('translate', {
                            failedCount: failCnt,
                            errorLogs: errLogs,
                            taskId: targetTaskId,
                            askPrompt: false
                        });
                    }
                } else if (data.status === 'stopped') {
                    clearInterval(interval);
                    const p = data.progress || {};
                    const done = p.processed || p.current || 0;
                    const total = p.total || 0;
                    if (data.result_file) {
                        state.translatedFilePath = data.result_file;
                    }
                    resolve({ status: 'stopped', done, total, result_file: data.result_file, stats: data.stats || {} });
                } else if (data.status === 'completed') {
                    clearInterval(interval);
                    const progTotal = (data.progress && data.progress.total) || 0;
                    const st = data.stats || {};
                    updateProgressDisplay('translate', {
                        percent: 100,
                        processed: progTotal,
                        total: progTotal,
                        speed: 0,
                        failed: st.failed || 0,
                        message: `${volPrefix}翻譯完成`
                    });
                    resolve({
                        status: 'completed',
                        result_file: data.result_file,
                        total: progTotal,
                        stats: st
                    });
                } else if (data.status === 'error') {
                    clearInterval(interval);
                    resolve({ status: 'error', error: data.error || '未知錯誤', stats: data.stats || {} });
                }
            } catch (error) {
                clearInterval(interval);
                resolve({ status: 'error', error: '獲取進度失敗' });
            } finally {
                inFlight = false;
            }
        }, 2000);
    });
}

async function pollTranslationProgress() {
    if (typeof updateStageFailurePanel === 'function') {
        updateStageFailurePanel('translate', { failedCount: 0 });
    }
    const outcome = await pollTranslationProgressAsync(state.taskId, '');
    document.getElementById('translateProgress').classList.add('hidden');
    setStageRunningState('translate', false);
    document.getElementById('btnTranslate').disabled = false;

    if (outcome.status === 'stopped') {
        setStageStoppedResumeState('translate', {
            taskId: state.taskId,
            done: outcome.done,
            total: outcome.total
        });
        showStageStoppedNotice('translate', outcome.done, outcome.total);
        const st = outcome.stats || {};
        if ((st.failed || 0) > 0 && typeof updateStageFailurePanel === 'function') {
            updateStageFailurePanel('translate', {
                failedCount: st.failed,
                errorLogs: st.error_logs || [],
                failedTasks: [{ taskId: state.taskId, name: '', failedCount: st.failed }],
                taskId: state.taskId,
                askPrompt: true
            });
        }
        await loadSavedProjects();
        return outcome;
    }
    if (outcome.status === 'completed') {
        clearStageResumeState('translate');
        state.translatedFilePath = outcome.result_file;
        state.lastTranslateTaskId = state.taskId;
        localStorage.setItem('last_translate_task_id', state.taskId);
        if (!state.completedBatchTasks.some(t => t.taskId === state.taskId)) {
            const matchedFile = state.files.find(f => f.projectId === state.taskId) || state.files[0];
            state.completedBatchTasks.push({
                taskId: state.taskId,
                projectId: state.currentProjectId || state.taskId,
                title: matchedFile ? matchedFile.name : state.taskId,
                fileType: matchedFile ? matchedFile.type : 'epub',
                resultFile: outcome.result_file,
                stats: outcome.stats || {}
            });
        }
        document.getElementById('translateResult').classList.remove('hidden');
        _updateTranslateResultButtons();
        const statsContainer = document.getElementById('translateStatsContainer');
        const failCnt = (outcome.stats && outcome.stats.failed) || 0;
        if (statsContainer && outcome.stats) {
            statsContainer.innerHTML = `
                <div class="stats-summary-card">
                    <h4>翻譯質量摘要</h4>
                    <div class="stats-summary-grid">
                        <div class="stats-summary-cell">
                            <div class="num">${outcome.stats.translated || 0}</div>
                            <div class="lbl">已處理段落</div>
                        </div>
                        <div class="stats-summary-cell">
                            <div class="num">${outcome.stats.retried || 0}</div>
                            <div class="lbl">自動重試</div>
                        </div>
                        <div class="stats-summary-cell">
                            <div class="num" style="${failCnt > 0 ? 'color:var(--accent-danger,#A63232);' : ''}">${failCnt}</div>
                            <div class="lbl">失敗／待複查段落</div>
                        </div>
                    </div>
                </div>
            `;
        }
        if (typeof updateStageFailurePanel === 'function') {
            updateStageFailurePanel('translate', {
                failedCount: failCnt,
                errorLogs: (outcome.stats && outcome.stats.error_logs) || [],
                failedTasks: failCnt > 0 ? [{ taskId: state.taskId, name: '', failedCount: failCnt }] : [],
                taskId: state.taskId,
                askPrompt: failCnt > 0
            });
        }
        await loadSavedProjects();
        showToast(failCnt > 0 ? `翻譯完成，但有 ${failCnt} 段失敗，請查看錯誤日誌並重試` : '翻譯完成');
        return outcome;
    }
    const errMsg = outcome.error || '未知錯誤';
    if (typeof updateStageFailurePanel === 'function') {
        updateStageFailurePanel('translate', {
            failedCount: 1,
            errorLogs: [{ index: 0, label: '翻譯任務', reason: errMsg }],
            failedTasks: [{ taskId: state.taskId, name: '', failedCount: 1 }],
            taskId: state.taskId,
            askPrompt: true
        });
    }
    showToast('翻譯失敗: ' + errMsg);
    await loadSavedProjects();
    return outcome;
}

function downloadResult() {
    const isEpub = (state.fileType === 'epub')
        || String(state.translatedFilePath || '').toLowerCase().endsWith('.epub');
    const fallbackName = isEpub ? 'translated_novel.zh.epub' : 'translated_novel.zh.txt';
    if (state.taskId) {
        _triggerAuthenticatedDownload(`/api/download-result/${encodeURIComponent(state.taskId)}`, fallbackName);
        showToast('開始下載');
        return;
    }
    if (!state.translatedFilePath) {
        showToast('沒有可下載的文件');
        return;
    }
    _triggerAuthenticatedDownload(`/api/download/${encodeURIComponent(state.translatedFilePath)}`, fallbackName);
    showToast('開始下載');
}

function downloadBatchZip() {
    const ids = (state.completedBatchTasks || []).map(t => t.taskId).filter(Boolean);
    if (!ids.length) {
        showToast('目前沒有可打包下載的已完成譯本');
        return;
    }
    const rawSeries = (state.files && state.files[0] && state.files[0].seriesTitle) || '';
    let bookTitle = rawSeries.replace(/\s*[\(（]\s*1\s*[～~\-]\s*\d+\s*卷\s*[\)）]$/, '').trim();
    if (!bookTitle) {
        const firstName = (state.completedBatchTasks[0] && state.completedBatchTasks[0].title)
            || (state.files[0] && state.files[0].name)
            || '';
        let stem = String(firstName).split(/[\\/]/).pop().replace(/\.(epub|txt)$/i, '').replace(/^(?:\d{10,16}[_-]+)+/, '');
        bookTitle = stem.replace(/[\s_.-]*(?:第?\s*\d+\s*[卷集冊話章]|vol(?:ume)?\.?\s*\d+|v\d+|\(\d+\)|\[\d+\])$/i, '').trim() || stem;
    }
    const archiveBase = (bookTitle || 'translated_volumes').replace(/[\\/:*?"<>|]+/g, '_');
    _triggerAuthenticatedDownload('/api/download-batch-zip', `${archiveBase}.zh.zip`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ task_ids: ids, archive_name: archiveBase })
    });
    showToast(`正在打包並下載 ${archiveBase}.zh.zip（共 ${ids.length} 卷）...`);
}

function goToQualityCheck() {
    const taskId = state.lastTranslateTaskId || state.taskId || localStorage.getItem('last_translate_task_id');
    if (taskId) {
        window.open(`quality_checker.html?task_id=${encodeURIComponent(taskId)}`, '_blank');
    } else {
        showToast('無法找到翻譯任務 ID');
    }
}

function goToBatchQualityCheck() {
    const ids = (state.completedBatchTasks || []).map(t => t.taskId).filter(Boolean);
    if (ids.length > 1) {
        window.open(`quality_checker.html?task_ids=${encodeURIComponent(ids.join(','))}`, '_blank');
        return;
    }
    if (ids.length === 1) {
        window.open(`quality_checker.html?task_id=${encodeURIComponent(ids[0])}`, '_blank');
        return;
    }
    goToQualityCheck();
}

