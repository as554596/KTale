// ==================== 術語提取 ====================

function loadGlossaryDefaultPrompt(stage) {
    if (stage !== 'extract' && stage !== 'review') return;
    const text = getBuiltinPromptText(stage);
    const label = stage === 'extract' ? '術語提取' : '術語校對';
    applyStagePromptOverride(stage, text, `已載入「${label}」預設範本`);
}

function clearGlossaryPrompt(stage) {
    if (stage !== 'extract' && stage !== 'review') return;
    applyStagePromptOverride(stage, '', '已清空自訂提示詞，將使用系統預設');
}

async function extractGlossary() {
    const settings = loadSettings();

    if (!hasAnyKeyForRole('extract')) {
        showToast('請先設定術語提取 API 金鑰');
        openAccessModal('extract');
        return;
    }

    if (state.files.length === 0) {
        showToast('請先上傳文件');
        navigateTo('files');
        return;
    }

    const btn = document.getElementById('btnExtract');
    const progress = document.getElementById('extractProgress');
    const result = document.getElementById('glossaryResult');

    btn.disabled = true;
    progress.classList.remove('hidden');
    result.classList.add('hidden');
    clearStageResumeState('extract');
    if (typeof updateStageFailurePanel === 'function') {
        updateStageFailurePanel('extract', { failedCount: 0 });
    }
    const controller = new AbortController();
    state.activeTasks.extract = { taskId: null, controller };
    setStageRunningState('extract', true);

    updateProgressDisplay('extract', {
        percent: 0,
        processed: 0,
        total: 0,
        found: 0,
        message: '正在提取術語...'
    });

    try {
        const promptSub = typeof getStagePromptSubmission === 'function'
            ? getStagePromptSubmission('extract')
            : {
                prompt_id: document.getElementById('extractPromptSelect')?.value || undefined,
                custom_prompt: document.getElementById('extractPrompt').value,
                use_system_default: false
            };
        const inlineKey = getStageSessionKey('extract');
        const apiConfigId = inlineKey ? '' : (document.getElementById('extractApiConfigSelect')?.value || '');
        const stageUrl = document.getElementById('extractApiUrl')?.value.trim() || settings.extract_api_url;
        const stageModel = document.getElementById('extractApiModel')?.value.trim() || settings.extract_api_model;
        const concurrency = Math.max(1, parseInt(document.getElementById('extractMaxWorkers')?.value, 10) || 5);
        const batchSize = Math.max(500, parseInt(document.getElementById('extractBatchSize')?.value, 10) || 3000);
        const outputLanguage = typeof normalizeOutputLanguage === 'function'
            ? normalizeOutputLanguage(settings.output_language)
            : (settings.output_language || 'zh-HK');
        const incremental = state.glossary.length > 0 && Boolean(document.getElementById('extractIncrementalMode')?.checked);
        const response = await apiFetch('/api/extract_glossary', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            byokRole: 'extract',
            signal: controller.signal,
            body: JSON.stringify({
                project_id: state.currentProjectId,
                project_ids: _getUploadedProjectIds(),
                files: state.files.map(f => f.path || f.fileId).filter(Boolean),
                api_config_id: apiConfigId || undefined,
                prompt_id: promptSub.prompt_id,
                base_url: stageUrl,
                model: stageModel,
                custom_prompt: promptSub.custom_prompt,
                use_system_default: promptSub.use_system_default,
                output_language: outputLanguage,
                concurrency,
                batch_size: batchSize,
                incremental,
                existing_glossary: incremental ? state.glossary : undefined
            })
        });

        const data = await response.json();
        if (data.status !== 'success') {
            throw new Error(data.error || '啟動提取任務失敗');
        }

        state.activeTasks.extract = { taskId: data.task_id, controller: null };
        await pollExtractProgress(data.task_id);
    } catch (error) {
        setStageRunningState('extract', false);
        if (error && error.name === 'AbortError') {
            showStageStoppedNotice('extract', 0, 0);
            progress.classList.add('hidden');
            return;
        }
        let errorMsg = error.message || '未知錯誤';
        if (errorMsg.includes('Failed to fetch')) {
            errorMsg = '網絡連接失敗，請檢查後端是否運行';
        }
        showToast('提取失敗: ' + errorMsg);
        updateProgressDisplay('extract', { percent: 0, message: errorMsg });
        btn.disabled = false;
        setTimeout(() => progress.classList.add('hidden'), 2000);
    }
}

async function pollExtractProgress(taskId) {
    const btn = document.getElementById('btnExtract');
    const progress = document.getElementById('extractProgress');
    const result = document.getElementById('glossaryResult');
    const startTime = Date.now();

    return new Promise((resolve) => {
        const interval = setInterval(async () => {
            try {
                const response = await apiFetch(`/api/progress/${encodeURIComponent(taskId)}`);
                const data = await response.json();

                if (data.status === 'processing' || data.status === 'running' || data.status === 'stopping') {
                    const p = data.progress || {};
                    const st = data.stats || {};
                    const failCnt = p.failed ?? st.failed ?? 0;
                    const errLogs = p.error_logs || st.error_logs || [];
                    updateProgressDisplay('extract', {
                        percent: p.percent || 0,
                        processed: p.current || 0,
                        total: p.total || 0,
                        found: p.found,
                        failed: failCnt,
                        elapsed: Date.now() - startTime,
                        message: data.status === 'stopping' ? '正在停止...' : (p.message || '提取中...')
                    });
                    if (failCnt > 0 && typeof updateStageFailurePanel === 'function') {
                        updateStageFailurePanel('extract', { failedCount: failCnt, errorLogs: errLogs, taskId, askPrompt: false });
                    }
                } else if (data.status === 'stopped') {
                    clearInterval(interval);
                    const p = data.progress || {};
                    const st = data.stats || {};
                    const failCnt = p.failed ?? st.failed ?? 0;
                    const errLogs = p.error_logs || st.error_logs || [];
                    const partialTerms = Array.isArray(data.result) ? data.result : [];
                    if (partialTerms.length > 0) {
                        state.glossary = partialTerms;
                        renderGlossaryList();
                        result.classList.remove('hidden');
                        setGlossaryDirty(false);
                        syncGlossaryReviewState({ showResult: true });
                    }
                    setStageRunningState('extract', false);
                    setStageStoppedResumeState('extract', {
                        taskId,
                        done: p.current || 0,
                        total: p.total || 0
                    });
                    btn.disabled = false;
                    progress.classList.add('hidden');
                    showStageStoppedNotice('extract', p.current || 0, p.total || 0);
                    if (typeof updateStageFailurePanel === 'function') {
                        updateStageFailurePanel('extract', { failedCount: failCnt, errorLogs: errLogs, taskId, askPrompt: failCnt > 0 });
                    }
                    resolve();
                } else if (data.status === 'completed') {
                    clearInterval(interval);
                    clearStageResumeState('extract');
                    const p = data.progress || {};
                    const st = data.stats || {};
                    const failCnt = p.failed ?? st.failed ?? 0;
                    const errLogs = p.error_logs || st.error_logs || [];
                    state.glossary = data.result || [];
                    state.glossaryReviewSummary = null;
                    if (state.glossaryUI) state.glossaryUI.selectedCategory = '';
                    const catFilterEl = document.getElementById('glossaryCategoryFilter');
                    if (catFilterEl) catFilterEl.value = '';

                    updateProgressDisplay('extract', {
                        percent: 100,
                        processed: state.glossary.length,
                        total: state.glossary.length,
                        found: state.glossary.length,
                        failed: failCnt,
                        message: failCnt > 0 ? `提取完成（${failCnt} 批失敗）` : '提取完成'
                    });

                    if (state.glossary.length === 0) {
                        result.classList.remove('hidden');
                        document.getElementById('glossaryList').innerHTML = `
                            <div class="alert alert-warning">
                                未提取到任何術語。建議確認文件內容長度或改用 TXT 格式。
                            </div>
                        `;
                    } else {
                        renderGlossaryList();
                        result.classList.remove('hidden');
                        showToast(failCnt > 0
                            ? `提取到 ${state.glossary.length} 個術語，但有 ${failCnt} 批失敗，請檢查錯誤日誌並重試`
                            : `提取到 ${state.glossary.length} 個術語`);
                    }

                    if (typeof updateStageFailurePanel === 'function') {
                        updateStageFailurePanel('extract', { failedCount: failCnt, errorLogs: errLogs, taskId, askPrompt: failCnt > 0 });
                    }
                    setGlossaryDirty(false);
                    syncGlossaryReviewState({ showResult: state.glossary.length > 0 });
                    setStageRunningState('extract', false);
                    btn.disabled = false;
                    setTimeout(() => progress.classList.add('hidden'), 1500);
                    resolve();
                } else if (data.status === 'error') {
                    clearInterval(interval);
                    const errMsg = data.error || '未知錯誤';
                    showToast('提取失敗: ' + errMsg);
                    updateProgressDisplay('extract', { percent: 0, failed: 1, message: errMsg });
                    if (typeof updateStageFailurePanel === 'function') {
                        updateStageFailurePanel('extract', {
                            failedCount: 1,
                            errorLogs: [{ index: 0, label: '提取任務', reason: errMsg }],
                            taskId,
                            askPrompt: true
                        });
                    }
                    setStageRunningState('extract', false);
                    btn.disabled = false;
                    setTimeout(() => progress.classList.add('hidden'), 2000);
                    resolve();
                }
            } catch (error) {
                clearInterval(interval);
                showToast('獲取進度失敗');
                setStageRunningState('extract', false);
                btn.disabled = false;
                resolve();
            }
        }, 1500);
    });
}

function updateExtractIncrementalUI() {
    const row = document.getElementById('extractIncrementalRow');
    const cntEl = document.getElementById('extractExistingCount');
    const hasExisting = Array.isArray(state.glossary) && state.glossary.length > 0;
    if (cntEl) cntEl.textContent = hasExisting ? state.glossary.length : 0;
    if (row) {
        row.classList.toggle('hidden', !hasExisting);
    }
}

function renderGlossaryList() {
    const list = document.getElementById('glossaryList');
    list.innerHTML = state.glossary.map((term, idx) => {
        const displayContexts = (term.contexts || []).slice(0, 3);
        const hasMore = (term.contexts || []).length > 3;
        const originTag = term.is_new
            ? ' <span class="glossary-badge-amber">新增</span>'
            : (term.approved ? ' <span class="glossary-badge-sage">沿用</span>' : '');
        const catLabel = term.category || term.info || '其他';

        return `
        <div class="term-item">
            <div class="term-item-left">
                <div class="term-label">原文${originTag}</div>
                <div class="term-text">${escapeHtml(term.src)}</div>
                <div class="term-freq" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                    <span>出現 ${term.frequency || 1} 次</span>
                    ${_buildGlossaryCategorySelectHtml(idx, catLabel)}
                </div>
                ${displayContexts.length > 0 ? `
                    <details class="term-contexts">
                        <summary class="term-context-summary">
                            查看原文參考（前 ${displayContexts.length} 條${hasMore ? '，共 ' + term.contexts.length + ' 條' : ''}）
                        </summary>
                        <div>
                            ${displayContexts.map((ctx, i) => `
                                <div class="context-item">
                                    <strong>[${i + 1}]</strong> ${escapeHtml(truncateContext(ctx, 100))}
                                </div>
                            `).join('')}
                            ${hasMore ? `
                                <div class="context-note">
                                    完整上下文已保存，匯出與校對時將包含全部 ${term.contexts.length} 條參考。
                                </div>
                            ` : ''}
                        </div>
                    </details>
                ` : ''}
            </div>
            <div class="term-item-right">
                <div class="term-label">翻譯</div>
                <div class="term-text ${!term.dst ? 'text-gray' : ''}">${escapeHtml(term.dst) || '（未翻譯）'}</div>
            </div>
        </div>
    `;
    }).join('');
}

function truncateContext(context, maxLength = 100) {
    if (!context || context.length <= maxLength) return context;
    return context.substring(0, maxLength) + '...';
}

function exportGlossary() {
    const dataStr = JSON.stringify(state.glossary, null, 2);
    const dataBlob = new Blob([dataStr], { type: 'application/json' });
    const url = URL.createObjectURL(dataBlob);
    const link = document.createElement('a');
    link.href = url;
    link.download = 'glossary_full.json';
    link.click();
    URL.revokeObjectURL(url);
    showToast('完整術語表已匯出');
}

// ==================== 術語校對與 SQLite 同步 ====================

async function loadGlobalGlossary() {
    try {
        const response = await apiFetch('/api/glossary');
        if (!response.ok) return;
        const data = await response.json();
        if (data.status === 'success' && Array.isArray(data.glossary) && data.glossary.length > 0 && state.glossary.length === 0) {
            state.glossary = data.glossary;
            setGlossaryDirty(false);
            syncGlossaryReviewState({ showResult: true });
        }
    } catch (e) {
        // ignore
    }
}

function _getUploadedProjectIds() {
    const ids = new Set();
    if (Array.isArray(state.files)) {
        state.files.forEach(f => {
            if (f && f.projectId) ids.add(String(f.projectId));
        });
    }
    if (state.currentProjectId) ids.add(String(state.currentProjectId));
    return Array.from(ids);
}

async function syncGlossaryToServer() {
    if (!state.authStatus.authenticated) return { ok: false, guest: true };
    const projectIds = _getUploadedProjectIds();
    const primaryId = state.currentProjectId || projectIds[0] || '';
    const targetPath = primaryId
        ? `/api/projects/${encodeURIComponent(primaryId)}/glossary`
        : '/api/glossary';
    const response = await apiFetch(targetPath, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            glossary: state.glossary,
            project_ids: projectIds
        })
    });
    const data = await response.json();
    if (!response.ok || data.status !== 'success') {
        throw new Error(data.error || '保存術語表失敗');
    }
    return { ok: true, count: data.count, syncedProjectIds: data.synced_project_ids || projectIds };
}

function setGlossaryDirty(isDirty) {
    state.glossaryDirty = Boolean(isDirty);
    const banner = document.getElementById('glossaryDirtyBanner');
    if (banner) {
        banner.classList.toggle('hidden', !state.glossaryDirty);
    }
}

function syncGlossaryReviewState({ showResult = true } = {}) {
    updateTermCount();
    renderReviewList();
    if (showResult && state.glossary.length > 0) {
        document.getElementById('reviewResult')?.classList.remove('hidden');
    }
    const recountBtn = document.getElementById('btnRecountGlossary');
    if (recountBtn) {
        const canRecount = state.glossary.length > 0 && (state.currentProjectId || state.files.length > 0);
        recountBtn.classList.toggle('hidden', !canRecount);
    }
    const unifyBtn = document.getElementById('btnUnifyNames');
    if (unifyBtn) {
        unifyBtn.disabled = state.glossary.length < 2 || !hasAnyKeyForRole('review');
    }
    const lockedCount = (state.glossary || []).filter(t => Boolean(t.approved) && !Boolean(t.is_new)).length;
    const newCount = (state.glossary || []).length - lockedCount;
    const reviewNewBtn = document.getElementById('btnReviewNewOnly');
    const reviewNewCountEl = document.getElementById('reviewNewCount');
    if (reviewNewCountEl) reviewNewCountEl.textContent = newCount;
    if (reviewNewBtn) {
        reviewNewBtn.classList.toggle('hidden', !(lockedCount > 0 && newCount > 0));
    }
    updateExtractIncrementalUI();
    if (typeof refreshInheritGlossaryOptions === 'function') {
        refreshInheritGlossaryOptions();
    }
    if (typeof updateUI === 'function') {
        updateUI();
    }
}

function useExtractedGlossary() {
    if (state.glossary.length === 0) {
        showToast('沒有已提取的術語，請先進行術語提取');
        navigateTo('glossary-extract');
        return;
    }
    syncGlossaryReviewState({ showResult: true });
    showToast(`已載入 ${state.glossary.length} 個術語`);
}

function updateTermCount() {
    const countEl = document.getElementById('extractedCount');
    if (countEl) countEl.textContent = state.glossary.length;
    const revCountEl = document.getElementById('reviewedGlossaryCount');
    if (revCountEl) revCountEl.textContent = state.glossary.length;
}

function handleGlossaryJsonUpload(event) {
    const file = event.target.files[0];
    if (!file) return;

    const reader = new FileReader();
    reader.onload = async function (e) {
        try {
            const json = JSON.parse(e.target.result);
            if (!Array.isArray(json)) {
                showToast('JSON 格式錯誤：必須是陣列');
                return;
            }

            const validGlossary = json.filter(term => term.src && typeof term.src === 'string')
                .map(term => ({
                    src: term.src.trim(),
                    dst: term.dst || '',
                    info: term.category || term.info || term.type || '其他',
                    category: term.category || term.info || term.type || '其他',
                    frequency: term.frequency != null ? Number(term.frequency) : 1,
                    contexts: Array.isArray(term.contexts) ? term.contexts.slice(0, 10) : [],
                    review_action: term.review_action || '',
                    review_reason: term.review_reason || '',
                    original_translation: term.original_translation || '',
                    sibling_note: _cleanSiblingNote(term.sibling_note || '')
                }));

            if (validGlossary.length === 0) {
                showToast('JSON 中沒有有效的術語');
                return;
            }

            state.glossary = validGlossary;
            state.glossaryReviewSummary = null;
            state.glossaryUI.selectedIndices = [];
            state.glossaryUI.selectedCategory = '';
            const catFilterEl = document.getElementById('glossaryCategoryFilter');
            if (catFilterEl) catFilterEl.value = '';
            if (state.authStatus.authenticated) {
                try {
                    await syncGlossaryToServer();
                    setGlossaryDirty(false);
                } catch (err) {
                    setGlossaryDirty(true);
                }
            } else {
                setGlossaryDirty(false);
            }
            showToast(`成功載入 ${validGlossary.length} 個術語`);
            syncGlossaryReviewState({ showResult: true });
            event.target.value = '';
        } catch (error) {
            showToast('JSON 解析失敗: ' + error.message);
        }
    };
    reader.readAsText(file);
}



function getReviewUnifyMode() {
    const sel = document.getElementById('reviewUnifyModeSelect');
    const saved = localStorage.getItem('ktale_review_unify_mode');
    const raw = (sel && sel.value) || saved || 'review';
    return ['review', 'auto', 'off'].includes(raw) ? raw : 'review';
}

function syncReviewUnifyModeUI() {
    const sel = document.getElementById('reviewUnifyModeSelect');
    const mode = getReviewUnifyMode();
    if (sel && sel.value !== mode) sel.value = mode;
    const btn = document.getElementById('btnReview');
    const span = btn ? btn.querySelector('span') : null;
    if (span && (!state.stoppedTasks || !state.stoppedTasks.review)) {
        if (mode === 'auto') span.textContent = '開始批次校對（自動統一關聯譯名）';
        else if (mode === 'review') span.textContent = '開始批次校對（檢視關聯譯名建議）';
        else span.textContent = '開始批次校對';
    }
}

function onReviewUnifyModeChange(val) {
    const mode = ['review', 'auto', 'off'].includes(val) ? val : 'review';
    localStorage.setItem('ktale_review_unify_mode', mode);
    syncReviewUnifyModeUI();
}

document.addEventListener('DOMContentLoaded', () => {
    syncReviewUnifyModeUI();
});

async function reviewGlossary(options = {}) {
    const onlyNew = Boolean(options && options.onlyNew);
    const settings = loadSettings();

    if (!hasAnyKeyForRole('review')) {
        showToast('請先設定術語校對 API 金鑰');
        openAccessModal('review');
        return;
    }

    if (state.glossary.length === 0) {
        showToast('請先提取術語');
        navigateTo('glossary-extract');
        return;
    }

    const btn = document.getElementById('btnReview');
    const progress = document.getElementById('reviewProgress');
    const result = document.getElementById('reviewResult');

    btn.disabled = true;
    progress.classList.remove('hidden');
    result.classList.add('hidden');
    clearStageResumeState('review');
    if (typeof updateStageFailurePanel === 'function') {
        updateStageFailurePanel('review', { failedCount: 0 });
    }
    const controller = new AbortController();
    state.activeTasks.review = { taskId: null, controller };
    setStageRunningState('review', true);

    const totalTerms = state.glossary.length;
    updateProgressDisplay('review', {
        percent: 0,
        processed: 0,
        total: totalTerms,
        fixed: 0,
        message: '正在校對術語...'
    });

    try {
        const promptSub = typeof getStagePromptSubmission === 'function'
            ? getStagePromptSubmission('review')
            : {
                prompt_id: document.getElementById('reviewPromptSelect')?.value || undefined,
                custom_prompt: document.getElementById('reviewPrompt')?.value || '',
                use_system_default: false
            };
        const inlineKey = getStageSessionKey('review');
        const apiConfigId = inlineKey ? '' : (document.getElementById('reviewApiConfigSelect')?.value || '');
        const stageUrl = document.getElementById('reviewApiUrl')?.value.trim() || settings.review_api_url;
        const stageModel = document.getElementById('reviewApiModel')?.value.trim() || settings.review_api_model;
        const concurrency = Math.max(1, parseInt(document.getElementById('reviewMaxWorkers')?.value, 10) || 5);
        const batchSize = Math.max(1, parseInt(document.getElementById('reviewBatchSize')?.value, 10) || 10);
        const outputLanguage = typeof normalizeOutputLanguage === 'function'
            ? normalizeOutputLanguage(settings.output_language)
            : (settings.output_language || 'zh-HK');
        const response = await apiFetch('/api/review_glossary', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            byokRole: 'review',
            signal: controller.signal,
            body: JSON.stringify({
                project_id: state.currentProjectId,
                project_ids: _getUploadedProjectIds(),
                files: state.files.map(f => f.path || f.fileId).filter(Boolean),
                glossary: state.glossary,
                api_config_id: apiConfigId || undefined,
                prompt_id: promptSub.prompt_id,
                base_url: stageUrl,
                model: stageModel,
                custom_prompt: promptSub.custom_prompt,
                use_system_default: promptSub.use_system_default,
                novel_background: settings.novel_background || '',
                output_language: outputLanguage,
                concurrency,
                batch_size: batchSize,
                only_new: onlyNew,
                unify_mode: getReviewUnifyMode(),
                auto_unify: getReviewUnifyMode() !== 'off'
            })
        });

        const data = await response.json();
        if (data.status !== 'success') {
            throw new Error(data.error || '啟動校對任務失敗');
        }

        state.activeTasks.review = { taskId: data.task_id, controller: null };
        await pollReviewProgress(data.task_id, totalTerms);
    } catch (error) {
        setStageRunningState('review', false);
        if (error && error.name === 'AbortError') {
            showStageStoppedNotice('review', 0, totalTerms);
            progress.classList.add('hidden');
            return;
        }
        showToast('校對失敗: ' + error.message);
        updateProgressDisplay('review', { percent: 0, message: error.message });
        btn.disabled = false;
        setTimeout(() => progress.classList.add('hidden'), 2000);
    }
}

async function pollReviewProgress(taskId, totalTerms) {
    const btn = document.getElementById('btnReview');
    const progress = document.getElementById('reviewProgress');
    const result = document.getElementById('reviewResult');
    const startTime = Date.now();

    return new Promise((resolve) => {
        const interval = setInterval(async () => {
            try {
                const response = await apiFetch(`/api/progress/${encodeURIComponent(taskId)}`);
                const data = await response.json();

                if (data.status === 'processing' || data.status === 'running' || data.status === 'stopping') {
                    const p = data.progress || {};
                    const st = data.stats || {};
                    const failCnt = p.failed ?? st.failed ?? 0;
                    const errLogs = p.error_logs || st.error_logs || [];
                    updateProgressDisplay('review', {
                        percent: p.percent || 0,
                        processed: p.current || 0,
                        total: p.total || totalTerms,
                        fixed: p.fixed,
                        failed: failCnt,
                        elapsed: Date.now() - startTime,
                        message: data.status === 'stopping' ? '正在停止...' : (p.message || '校對中...')
                    });
                    if (failCnt > 0 && typeof updateStageFailurePanel === 'function') {
                        updateStageFailurePanel('review', { failedCount: failCnt, errorLogs: errLogs, taskId, askPrompt: false });
                    }
                } else if (data.status === 'stopped') {
                    clearInterval(interval);
                    const p = data.progress || {};
                    const st = data.stats || {};
                    const partialResult = data.result || {};
                    const failCnt = partialResult.failed_count ?? p.failed ?? st.failed ?? 0;
                    const errLogs = partialResult.error_logs || p.error_logs || st.error_logs || [];
                    if (Array.isArray(partialResult.glossary) && partialResult.glossary.length > 0) {
                        state.glossary = partialResult.glossary;
                        state.glossaryReviewSummary = {
                            kept_count: partialResult.kept_count || 0,
                            modified_count: partialResult.modified_count || 0,
                            drop_suggested_count: partialResult.drop_suggested_count || 0
                        };
                        setGlossaryDirty(false);
                        syncGlossaryReviewState({ showResult: true });
                    }
                    setStageRunningState('review', false);
                    setStageStoppedResumeState('review', {
                        taskId,
                        done: p.current || 0,
                        total: p.total || totalTerms
                    });
                    btn.disabled = false;
                    progress.classList.add('hidden');
                    showStageStoppedNotice('review', p.current || 0, p.total || totalTerms);
                    if (typeof updateStageFailurePanel === 'function') {
                        updateStageFailurePanel('review', { failedCount: failCnt, errorLogs: errLogs, taskId, askPrompt: failCnt > 0 });
                    }
                    resolve();
                } else if (data.status === 'completed') {
                    clearInterval(interval);
                    clearStageResumeState('review');
                    const p = data.progress || {};
                    const st = data.stats || {};
                    const reviewResult = data.result || {};
                    const failCnt = reviewResult.failed_count ?? p.failed ?? st.failed ?? 0;
                    const errLogs = reviewResult.error_logs || p.error_logs || st.error_logs || [];
                    state.glossary = reviewResult.glossary || [];
                    state.glossaryReviewSummary = {
                        kept_count: reviewResult.kept_count ?? state.glossary.filter(t => (t.review_action || 'keep') === 'keep').length,
                        modified_count: reviewResult.modified_count ?? state.glossary.filter(t => t.review_action === 'modify').length,
                        drop_suggested_count: reviewResult.drop_suggested_count ?? state.glossary.filter(t => t.review_action === 'drop').length
                    };
                    state.glossaryUI.selectedIndices = [];

                    updateProgressDisplay('review', {
                        percent: 100,
                        processed: totalTerms,
                        total: totalTerms,
                        fixed: (state.glossaryReviewSummary.modified_count || 0) + (state.glossaryReviewSummary.drop_suggested_count || 0),
                        failed: failCnt,
                        message: failCnt > 0 ? `校對完成（${failCnt} 個失敗）` : '校對完成'
                    });

                    setGlossaryDirty(false);
                    syncGlossaryReviewState({ showResult: true });
                    const revProposals = Array.isArray(reviewResult.unify_proposals) ? reviewResult.unify_proposals : [];
                    if (revProposals.length > 0) {
                        _unifyProposalsState = {
                            clusterCount: reviewResult.unify_cluster_count || revProposals.length,
                            proposals: revProposals,
                            selectedIndices: new Set(revProposals.map((_, i) => i))
                        };
                        renderUnifyProposalsPanel();
                    }
                    if (typeof updateStageFailurePanel === 'function') {
                        updateStageFailurePanel('review', { failedCount: failCnt, errorLogs: errLogs, taskId, askPrompt: failCnt > 0 });
                    }
                    showToast(failCnt > 0
                        ? `校對完成，但有 ${failCnt} 個術語失敗，請查看錯誤日誌並重試`
                        : `校對完成：保留 ${state.glossaryReviewSummary.kept_count}、已優化 ${state.glossaryReviewSummary.modified_count}、建議移除 ${state.glossaryReviewSummary.drop_suggested_count}`);

                    setStageRunningState('review', false);
                    btn.disabled = false;
                    setTimeout(() => progress.classList.add('hidden'), 1500);
                    resolve();
                } else if (data.status === 'error') {
                    clearInterval(interval);
                    const errMsg = data.error || '未知錯誤';
                    showToast('校對失敗: ' + errMsg);
                    updateProgressDisplay('review', { percent: 0, failed: 1, message: errMsg });
                    if (typeof updateStageFailurePanel === 'function') {
                        updateStageFailurePanel('review', {
                            failedCount: 1,
                            errorLogs: [{ index: 0, label: '校對任務', reason: errMsg }],
                            taskId,
                            askPrompt: true
                        });
                    }
                    result.classList.remove('hidden');
                    setStageRunningState('review', false);
                    btn.disabled = false;
                    setTimeout(() => progress.classList.add('hidden'), 2000);
                    resolve();
                }
            } catch (error) {
                clearInterval(interval);
                showToast('獲取進度失敗');
                result.classList.remove('hidden');
                setStageRunningState('review', false);
                btn.disabled = false;
                resolve();
            }
        }, 1500);
    });
}

const _KO_ROLE_SUFFIXES = [
    '팀장', '실장', '본부장', '과장', '대리', '이사', '부장', '차장',
    '사장', '회장', '대표', '원장', '선생', '교수', '박사', '팀'
];

function _normalizeGlossaryCategoryGroup(term) {
    const raw = String(term.category || term.info || '').trim();
    if (/組織|團體|機構|公司|派系|조직/.test(raw)) return 'org';
    if (/職稱|稱謂|頭銜|職位|職業|직책/.test(raw)) return 'title';
    if (/場所|地名|地點|地區|장소|지명/.test(raw)) return 'place';
    if (/人名|男性|女性|性別|角色|人物|主角|配角|反派|인물|사람/.test(raw)) return 'person';
    return 'other';
}

function detectGlossaryConflicts(glossary) {
    const conflicts = new Map();
    const addConflict = (idx, reason) => {
        if (!conflicts.has(idx)) conflicts.set(idx, new Set());
        conflicts.get(idx).add(reason);
    };

    const bySource = new Map();
    const byRole = new Map();
    const byAsciiPrefix = new Map();

    (glossary || []).forEach((term, idx) => {
        const src = String(term.src || '').trim();
        const dst = String(term.dst || '').trim();
        if (!src) return;

        // 1. Duplicate source terms
        const normSrc = src.toLowerCase();
        if (!bySource.has(normSrc)) bySource.set(normSrc, []);
        bySource.get(normSrc).push({ idx, src, dst });

        // 1b. Person/character entries must have ONE unified translation (no '/' alternatives)
        if (_normalizeGlossaryCategoryGroup(term) === 'person' && /[\/／|]/.test(dst)) {
            addConflict(idx, '人名含多個候選譯名（/），請統一為單一譯名');
        }

        // 2. Korean role/title pairs (e.g., "윤 과장" -> "尹課長" vs "과장님" -> "科長")
        const tokens = src.match(/[A-Za-z0-9]+|[가-힣]+/g) || [];
        tokens.forEach(tok => {
            const base = (tok.endsWith('님') && tok.length > 2) ? tok.slice(0, -1) : tok;
            for (const role of _KO_ROLE_SUFFIXES) {
                if (base === role || base.endsWith(role)) {
                    const isStandalone = base === role && tokens.length === 1;
                    if (!byRole.has(role)) byRole.set(role, []);
                    byRole.get(role).push({ idx, src, dst, isStandalone });
                    break;
                }
            }
        });

        // 3. Shared ASCII acronym prefix (e.g., "WS 기업" vs "WS 본사")
        const asciiMatch = src.match(/^([A-Za-z]{2,})/);
        if (asciiMatch) {
            const pfx = asciiMatch[1].toUpperCase();
            if (!byAsciiPrefix.has(pfx)) byAsciiPrefix.set(pfx, []);
            byAsciiPrefix.get(pfx).push({ idx, src, dst });
        }
    });

    // Check duplicates
    bySource.forEach(entries => {
        if (entries.length > 1) {
            entries.forEach(a => {
                const others = entries.filter(b => b.idx !== a.idx);
                if (others.length > 0) {
                    const diffDst = others.some(b => b.dst !== a.dst);
                    addConflict(
                        a.idx,
                        diffDst
                            ? `重複原文且譯名不同（如「${others[0].dst || '空'}」）`
                            : `重複原文：術語表中出現 ${entries.length} 筆相同詞條`
                    );
                }
            });
        }
    });

    // Check Korean role consistency
    byRole.forEach((entries, role) => {
        if (entries.length < 2) return;
        const standalones = entries.filter(e => e.isStandalone && e.dst);
        const compounds = entries.filter(e => !e.isStandalone && e.dst);

        standalones.forEach(st => {
            compounds.forEach(cp => {
                if (!cp.dst.includes(st.dst)) {
                    addConflict(st.idx, `職稱譯名不一致：與「${cp.src}（${cp.dst}）」的「${role}」譯法不同`);
                    addConflict(cp.idx, `職稱譯名不一致：與「${st.src}（${st.dst}）」的「${role}」譯法不同`);
                }
            });
        });

        if (compounds.length >= 2) {
            const tails = new Set(compounds.map(c => c.dst.slice(-2)));
            if (tails.size > 1) {
                const ref = compounds[0];
                compounds.slice(1).forEach(other => {
                    if (other.dst.slice(-2) !== ref.dst.slice(-2)) {
                        addConflict(ref.idx, `職稱尾字不一致：與「${other.src}（${other.dst}）」結尾不同`);
                        addConflict(other.idx, `職稱尾字不一致：與「${ref.src}（${ref.dst}）」結尾不同`);
                    }
                });
            }
        }
    });

    // Check ASCII prefix spacing / retention consistency
    byAsciiPrefix.forEach((entries, pfx) => {
        if (entries.length < 2) return;
        const withPfx = entries.filter(e => e.dst && e.dst.toUpperCase().includes(pfx));
        const withoutPfx = entries.filter(e => e.dst && !e.dst.toUpperCase().includes(pfx));
        if (withPfx.length > 0 && withoutPfx.length > 0) {
            withPfx.forEach(e => addConflict(e.idx, `前綴不一致：部分「${pfx}」詞條未保留英文縮寫`));
            withoutPfx.forEach(e => addConflict(e.idx, `前綴不一致：其他「${pfx}」詞條保留英文縮寫「${pfx}」`));
        }
        if (withPfx.length >= 2) {
            const spacingKinds = new Set(withPfx.map(e => {
                const m = e.dst.match(new RegExp(`${pfx}(\\s*)`, 'i'));
                return (m && m[1].length > 0) ? 'space' : 'tight';
            }));
            if (spacingKinds.size > 1) {
                withPfx.forEach(e => addConflict(e.idx, `前綴空格不一致：「${pfx}」與後方文字空格不統一`));
            }
        }
    });

    // 4. Hangul full-name <-> given-name / vocative divergence (e.g., 김도현=金道賢 vs 도현=道憲, 청=清 vs 청이=晴)
    const hangulMap = new Map();
    const nonPersonRe = /(組織|地名|場所|조직|장소)/;
    const cjkParts = dst => String(dst || '')
        .split(/[|/／]/)
        .map(s => s.replace(/[^\u4e00-\u9fff]/g, ''))
        .filter(Boolean);
    const dstAligned = (shortDst, longDst) => {
        const sList = cjkParts(shortDst);
        const lList = cjkParts(longDst);
        if (sList.length === 0 || lList.length === 0) return true;
        return sList.some(sp => lList.some(lp => lp.includes(sp) || sp.includes(lp)));
    };
    (glossary || []).forEach((term, idx) => {
        const src = String(term.src || '').trim();
        const dst = String(term.dst || '').trim();
        const cat = String(term.category || term.info || '');
        if (!src || !dst || !/^[가-힣]{1,5}$/.test(src) || nonPersonRe.test(cat)) return;
        if (!hangulMap.has(src)) hangulMap.set(src, []);
        hangulMap.get(src).push({ idx, src, dst, locked: Boolean(term.approved) && !Boolean(term.is_new) });
    });
    const compareHangulPair = (shortEntry, longEntry, kindLabel) => {
        if (shortEntry.idx === longEntry.idx) return;
        if (dstAligned(shortEntry.dst, longEntry.dst)) return;
        const lockNoteL = longEntry.locked ? '（已鎖定）' : '';
        const lockNoteS = shortEntry.locked ? '（已鎖定）' : '';
        addConflict(shortEntry.idx, `${kindLabel}不一致：與「${longEntry.src}（${longEntry.dst}）」${lockNoteL}用字不同`);
        addConflict(longEntry.idx, `${kindLabel}不一致：與「${shortEntry.src}（${shortEntry.dst}）」${lockNoteS}用字不同`);
    };
    hangulMap.forEach((entries, src) => {
        entries.forEach(e => {
            if (src.length === 3) {
                const given = src.slice(1);
                (hangulMap.get(given) || []).forEach(ge => compareHangulPair(ge, e, '全名／單名譯字'));
            }
            if (src.length === 2 && (src.endsWith('이') || src.endsWith('아'))) {
                const singleBase = src.slice(0, 1);
                (hangulMap.get(singleBase) || []).forEach(be => compareHangulPair(be, e, '呼稱／暱稱譯字'));
            }
            if (src.length >= 3 && (src.endsWith('이') || src.endsWith('아') || src.endsWith('야'))) {
                const base = src.slice(0, -1);
                (hangulMap.get(base) || []).forEach(be => compareHangulPair(be, e, '呼稱／原名譯字'));
                if (base.length === 2) {
                    hangulMap.forEach((fullList, fullSrc) => {
                        if (fullSrc.length === 3 && fullSrc.endsWith(base)) {
                            fullList.forEach(fe => compareHangulPair(e, fe, '呼稱／全名譯字'));
                        }
                    });
                }
            }
        });
    });

    // 5. General stem & token consistency across non-person & multi-word terms (orgs, places, items, skills, titles)
    const _GENERIC_KO_BRIDGE = new Set([
        '세가', '가문', '문파', '상단', '그룹', '길드', '회사', '주식회사', '기업',
        '왕국', '제국', '공국', '기사단', '협회', '센터', '본부', '본점', '지점',
        '마법탑', '성', '역', '구', '시', '팀', '부', '과', '실',
        '하급', '중급', '상급', '초급', '고급', '최상급', '최고급'
    ]);
    const _hasSharedCjkChar = (aList, bList) => aList.some(a => bList.some(b => [...a].some(ch => b.includes(ch))));
    const termItems = [];
    (glossary || []).forEach((term, idx) => {
        const src = String(term.src || '').trim();
        const dst = String(term.dst || '').trim();
        const compact = src.replace(/\s+/g, '');
        if (!src || !dst || compact.length < 2) return;
        const rawToks = src.match(/[A-Za-z0-9]{2,}|[가-힣]{2,}/g) || [];
        const meaningful = rawToks.filter(t => !_GENERIC_KO_BRIDGE.has(t));
        const cjk = cjkParts(dst);
        if (cjk.length === 0) return;
        termItems.push({
            idx, src, dst, compact,
            rawToks, meaningful, cjk,
            locked: Boolean(term.approved) && !Boolean(term.is_new)
        });
    });

    const _tokenIndex = new Map();
    termItems.forEach((item, pos) => {
        item.meaningful.forEach(tok => {
            const key = tok.toLowerCase();
            if (!_tokenIndex.has(key)) _tokenIndex.set(key, []);
            _tokenIndex.get(key).push(pos);
        });
    });

    const _checkedPairs = new Set();
    _tokenIndex.forEach((positions, tokKey) => {
        if (positions.length < 2 || positions.length > 25) return;
        for (let i = 0; i < positions.length; i++) {
            const a = termItems[positions[i]];
            for (let j = i + 1; j < positions.length; j++) {
                const b = termItems[positions[j]];
                if (a.src === b.src) continue;
                const pairId = a.idx < b.idx ? `${a.idx}:${b.idx}` : `${b.idx}:${a.idx}`;
                if (_checkedPairs.has(pairId)) continue;
                _checkedPairs.add(pairId);

                const sameTrailingTok = a.rawToks.length >= 2 && b.rawToks.length >= 2
                    && a.rawToks[a.rawToks.length - 1] === b.rawToks[b.rawToks.length - 1]
                    && !_GENERIC_KO_BRIDGE.has(a.rawToks[a.rawToks.length - 1]);
                const noSharedCjk = !_hasSharedCjkChar(a.cjk, b.cjk);
                let tailDiverge = false;
                if (sameTrailingTok) {
                    const endCharsA = a.cjk.map(s => s.slice(-1));
                    const endCharsB = b.cjk.map(s => s.slice(-1));
                    if (endCharsA.length && endCharsB.length && !endCharsA.some(c => endCharsB.includes(c))) {
                        tailDiverge = true;
                    }
                }
                let containDiverge = false;
                const shortItem = a.compact.length <= b.compact.length ? a : b;
                const longItem = a.compact.length <= b.compact.length ? b : a;
                if (shortItem.compact.length >= 3 && longItem.compact.includes(shortItem.compact)) {
                    const sLongest = shortItem.cjk.some(sc => sc.length >= 3);
                    if (sLongest && !dstAligned(shortItem.dst, longItem.dst)) {
                        containDiverge = true;
                    }
                }

                if (noSharedCjk || tailDiverge || containDiverge) {
                    const lockA = a.locked ? '（已鎖定）' : '';
                    const lockB = b.locked ? '（已鎖定）' : '';
                    addConflict(a.idx, `共用詞根「${tokKey}」譯字分歧：與「${b.src}（${b.dst}）」${lockB}用字不一致`);
                    addConflict(b.idx, `共用詞根「${tokKey}」譯字分歧：與「${a.src}（${a.dst}）」${lockA}用字不一致`);
                }
            }
        }
    });

    const out = new Map();
    conflicts.forEach((set, idx) => {
        out.set(idx, Array.from(set));
    });
    return out;
}

function populateGlossaryCategoryDropdown() {
    const selectEl = document.getElementById('glossaryCategoryFilter');
    if (!selectEl) return;

    const counts = new Map();
    (state.glossary || []).forEach(term => {
        const cat = String(term.category || term.info || '').trim();
        if (!cat) return;
        counts.set(cat, (counts.get(cat) || 0) + 1);
    });

    if (counts.size === 0) {
        selectEl.style.display = 'none';
        selectEl.innerHTML = `<option value="">全部分類 (${(state.glossary || []).length})</option>`;
        selectEl.value = '';
        if (state.glossaryUI) state.glossaryUI.selectedCategory = '';
        return;
    }

    selectEl.style.display = '';
    const sortedCats = Array.from(counts.keys()).sort((a, b) => a.localeCompare(b, 'zh-Hant'));
    const prevVal = (state.glossaryUI && state.glossaryUI.selectedCategory) || selectEl.value || '';

    selectEl.innerHTML = `<option value="">全部分類 (${(state.glossary || []).length})</option>` +
        sortedCats.map(cat => `<option value="${escapeHtml(cat)}">${escapeHtml(cat)} (${counts.get(cat)})</option>`).join('');

    const nextVal = counts.has(prevVal) ? prevVal : '';
    selectEl.value = nextVal;
    if (state.glossaryUI) {
        state.glossaryUI.selectedCategory = nextVal;
    }
}

function getFilteredSortedGlossaryEntries() {
    const ui = state.glossaryUI || {};
    const search = (ui.search || '').trim().toLowerCase();
    const statusFilter = ui.category || 'all';
    const selectedCategory = (ui.selectedCategory || '').trim();
    const sortMode = ui.sort || 'freq_desc';
    const conflictMap = detectGlossaryConflicts(state.glossary);

    let rows = state.glossary.map((term, idx) => ({
        term,
        idx,
        categoryName: String(term.category || term.info || '').trim(),
        freq: Number(term.frequency != null ? term.frequency : 1),
        reasons: conflictMap.get(idx) || []
    }));

    if (search) {
        rows = rows.filter(r =>
            String(r.term.src || '').toLowerCase().includes(search) ||
            String(r.term.dst || '').toLowerCase().includes(search) ||
            r.categoryName.toLowerCase().includes(search) ||
            String(r.term.sibling_note || '').toLowerCase().includes(search) ||
            String(r.term.review_reason || '').toLowerCase().includes(search)
        );
    }

    if (statusFilter === 'conflict') {
        rows = rows.filter(r => r.reasons.length > 0);
    } else if (statusFilter === 'modified') {
        rows = rows.filter(r => r.term.review_action === 'modify');
    } else if (statusFilter === 'drop') {
        rows = rows.filter(r => r.term.review_action === 'drop');
    } else if (statusFilter === 'is_new') {
        rows = rows.filter(r => Boolean(r.term.is_new) || (!r.term.approved && state.glossary.some(x => x.approved)));
    } else if (statusFilter === 'locked') {
        rows = rows.filter(r => Boolean(r.term.approved) && !Boolean(r.term.is_new));
    }

    if (selectedCategory) {
        rows = rows.filter(r => r.categoryName === selectedCategory);
    }

    rows.sort((a, b) => {
        if (sortMode === 'freq_asc') {
            return (a.freq - b.freq) || (a.idx - b.idx);
        }
        if (sortMode === 'original') {
            return a.idx - b.idx;
        }
        if (sortMode === 'conflict_first') {
            const ac = a.reasons.length > 0 ? 0 : 1;
            const bc = b.reasons.length > 0 ? 0 : 1;
            return (ac - bc) || (b.freq - a.freq) || (a.idx - b.idx);
        }
        // Default: freq_desc
        return (b.freq - a.freq) || (a.idx - b.idx);
    });

    return { rows, conflictMap };
}

function _updateGlossaryReviewSummaryUI() {
    const summaryBar = document.getElementById('reviewSummaryBar');
    const dropBtn = document.getElementById('btnApplyAllDrops');
    const dropCountEl = document.getElementById('reviewDropCount');

    const dropCount = state.glossary.filter(t => t.review_action === 'drop').length;
    const modCount = state.glossary.filter(t => t.review_action === 'modify').length;
    const keptCount = state.glossary.filter(t => t.review_action === 'keep').length;
    const hasReviewMeta = dropCount > 0 || modCount > 0 || keptCount > 0;

    if (dropBtn) {
        dropBtn.classList.toggle('hidden', dropCount === 0);
    }
    if (dropCountEl) {
        dropCountEl.textContent = dropCount;
    }

    if (summaryBar) {
        if (!hasReviewMeta && !state.glossaryReviewSummary) {
            summaryBar.classList.add('hidden');
            summaryBar.innerHTML = '';
        } else {
            const kept = hasReviewMeta ? keptCount : (state.glossaryReviewSummary?.kept_count || 0);
            const mod = hasReviewMeta ? modCount : (state.glossaryReviewSummary?.modified_count || 0);
            const drop = hasReviewMeta ? dropCount : (state.glossaryReviewSummary?.drop_suggested_count || 0);
            summaryBar.classList.remove('hidden');
            summaryBar.innerHTML = `
                <span>批次校對摘要：</span>
                <span class="badge">保留 ${kept}</span>
                <span class="glossary-badge-sage">已優化 ${mod}</span>
                <span class="glossary-badge-amber">建議移除 ${drop}</span>
            `;
        }
    }
}

function _updateBulkSelectionUI(visibleRows = []) {
    const selectedSet = new Set(state.glossaryUI?.selectedIndices || []);
    const countEl = document.getElementById('selectedGlossaryCount');
    const catCountEl = document.getElementById('selectedGlossaryCatCount');
    const delBtn = document.getElementById('btnBulkDeleteGlossary');
    const catBtn = document.getElementById('btnBulkCategoryGlossary');
    const validSelected = Array.from(selectedSet).filter(i => i >= 0 && i < state.glossary.length);
    state.glossaryUI.selectedIndices = validSelected;
    if (countEl) countEl.textContent = validSelected.length;
    if (catCountEl) catCountEl.textContent = validSelected.length;
    if (delBtn) delBtn.disabled = validSelected.length === 0;
    if (catBtn) catBtn.disabled = validSelected.length === 0;

    const selectAllEl = document.getElementById('glossarySelectAll');
    if (selectAllEl) {
        if (visibleRows.length === 0) {
            selectAllEl.checked = false;
        } else {
            selectAllEl.checked = visibleRows.every(r => selectedSet.has(r.idx));
        }
    }
}

function _cleanSiblingNote(raw) {
    let text = String(raw || '').trim();
    while (text.length >= 2 && (
        (text.startsWith('(') && text.endsWith(')'))
        || (text.startsWith('（') && text.endsWith('）'))
    )) {
        text = text.slice(1, -1).trim();
    }
    return text;
}

function renderReviewList() {
    const list = document.getElementById('reviewList');
    if (!list) return;

    _updateGlossaryReviewSummaryUI();
    populateGlossaryCategoryDropdown();
    const { rows } = getFilteredSortedGlossaryEntries();
    const selectedSet = new Set(state.glossaryUI?.selectedIndices || []);
    const expandedCtx = new Set(state.glossaryUI?.expandedContexts || []);
    const showAllCtx = new Set(state.glossaryUI?.showAllContexts || []);
    const editingSibIdx = state.glossaryUI?.editingSiblingIdx;

    const metaEl = document.getElementById('reviewCountMeta');
    if (metaEl) {
        metaEl.textContent = state.glossary.length > 0
            ? `（顯示 ${rows.length} / 共 ${state.glossary.length} 筆）`
            : '（0 筆）';
    }

    if (state.glossary.length === 0) {
        list.innerHTML = `
            <div class="alert alert-info" style="margin-bottom:0;">
                尚未載入術語，請先於「02 術語提取」提取、上傳 JSON 檔案，或在上方直接新增術語。
            </div>
        `;
        _updateBulkSelectionUI([]);
        return;
    }

    if (rows.length === 0) {
        list.innerHTML = `
            <div class="alert alert-info" style="margin-bottom:0;">
                目前搜尋或篩選條件下無符合的術語。
            </div>
        `;
        _updateBulkSelectionUI([]);
        return;
    }

    const bodyHtml = rows.map(({ term, idx, freq, reasons }) => {
        const checkedAttr = selectedSet.has(idx) ? 'checked' : '';
        const catLabel = term.category || term.info || '其他';
        const contexts = Array.isArray(term.contexts) ? term.contexts : [];
        const isCtxOpen = expandedCtx.has(idx);
        const isCtxAll = showAllCtx.has(idx);
        const visibleCtx = isCtxAll ? contexts : contexts.slice(0, 2);

        const conflictBadge = reasons.length > 0
            ? `<span class="glossary-badge-amber" title="${escapeHtml(reasons.join('；'))}">譯名衝突</span>`
            : '';
        const originBadge = term.is_new
            ? `<span class="glossary-badge-amber">新增</span>`
            : (term.approved ? `<span class="glossary-badge-sage">沿用鎖定</span>` : '');

        let reviewBadge = '';
        let reviewNote = '';
        if (term.review_action === 'modify') {
            reviewBadge = `<span class="glossary-badge-sage">已優化</span>`;
            const arrowText = (term.original_translation && term.original_translation !== term.dst)
                ? `${escapeHtml(term.original_translation)} → ${escapeHtml(term.dst || '')}`
                : '';
            const reasonText = term.review_reason ? escapeHtml(term.review_reason) : '';
            if (arrowText || reasonText) {
                reviewNote = `<div class="glossary-review-note">${arrowText}${arrowText && reasonText ? ' · ' : ''}${reasonText}</div>`;
            }
        } else if (term.review_action === 'drop') {
            reviewBadge = `<span class="glossary-badge-amber">建議移除</span>`;
            const reasonText = term.review_reason ? escapeHtml(term.review_reason) : '一般名詞／非專有名詞';
            reviewNote = `
                <div class="glossary-review-note">
                    <span>${reasonText}</span>
                    <span class="glossary-review-actions">
                        <button type="button" class="btn btn-secondary btn-sm" style="padding:1px 6px;font-size:11px;" onclick="keepSuggestedTerm(${idx})">保留</button>
                        <button type="button" class="btn btn-danger-outline btn-sm" style="padding:1px 6px;font-size:11px;" onclick="deleteGlossaryTerm(${idx})">移除</button>
                    </span>
                </div>
            `;
        }
        reviewBadge = `${originBadge}${reviewBadge}`;

        const sibNote = _cleanSiblingNote(term.sibling_note || '');
        const isPerson = _normalizeGlossaryCategoryGroup(term) === 'person';
        let sibInlineHtml = '';
        if (sibNote) {
            sibInlineHtml = `<button type="button" class="glossary-sibling-inline" onclick="editGlossarySiblingNote(${idx})" title="點擊編輯或清除手足關係">(${escapeHtml(sibNote)})</button>`;
        } else if (isPerson) {
            sibInlineHtml = `<button type="button" class="glossary-sibling-add" onclick="editGlossarySiblingNote(${idx})" title="手動新增手足關係（例：有妹妹：姜潤）">+()</button>`;
        }

        const sibEditorHtml = (editingSibIdx === idx)
            ? `
                <div class="glossary-sibling-editor">
                    <input type="text" class="form-input" id="siblingNoteInput-${idx}" value="${escapeHtml(sibNote)}"
                           placeholder="例：有妹妹：姜潤（留空代表清除）"
                           onkeydown="if(event.key==='Enter'){saveGlossarySiblingNote(${idx});}else if(event.key==='Escape'){cancelGlossarySiblingEdit();}">
                    <button type="button" class="btn btn-primary btn-sm" style="padding:3px 8px;font-size:11px;" onclick="saveGlossarySiblingNote(${idx})">套用</button>
                    ${sibNote ? `<button type="button" class="btn btn-secondary btn-sm" style="padding:3px 8px;font-size:11px;" onclick="clearGlossarySiblingNote(${idx})">清空</button>` : ''}
                    <button type="button" class="btn btn-secondary btn-sm" style="padding:3px 8px;font-size:11px;" onclick="cancelGlossarySiblingEdit()">取消</button>
                </div>
            `
            : '';

        const ctxToggle = contexts.length > 0
            ? `<button type="button" class="glossary-ctx-btn" onclick="toggleGlossaryContext(${idx})">語境 (${contexts.length})</button>`
            : '';

        const ctxDrawer = (contexts.length > 0 && isCtxOpen)
            ? `
                <div class="glossary-ctx-drawer" id="glossaryCtx-${idx}">
                    ${visibleCtx.map((c, ci) => `<div class="glossary-ctx-sentence"><strong>[${ci + 1}]</strong> ${escapeHtml(c)}</div>`).join('')}
                    ${contexts.length > 2 ? `
                        <div style="margin-top:4px;">
                            <button type="button" class="glossary-ctx-btn" onclick="toggleShowAllContexts(${idx})">
                                ${isCtxAll ? '收起多餘語境' : `展開全部 ${contexts.length} 句語境`}
                            </button>
                        </div>
                    ` : ''}
                </div>
            `
            : '';

        return `
            <tr data-term-index="${idx}">
                <td style="width:32px;text-align:center;">
                    <input type="checkbox" ${checkedAttr} aria-label="選取 ${escapeHtml(term.src)}" onchange="toggleGlossarySelection(${idx}, this.checked)">
                </td>
                <td class="glossary-src-cell">
                    <div class="glossary-src-main">
                        <span class="glossary-src-head"><span class="glossary-src-word">${escapeHtml(term.src)}</span>${sibInlineHtml}</span>
                        ${conflictBadge}
                        ${reviewBadge}
                        ${ctxToggle}
                    </div>
                    ${sibEditorHtml}
                    ${reviewNote}
                    ${ctxDrawer}
                </td>
                <td>${_buildGlossaryCategorySelectHtml(idx, catLabel)}</td>
                <td class="mono" style="white-space:nowrap;color:var(--text-muted);">${freq}</td>
                <td>
                    <input type="text" class="form-input glossary-dst-input" value="${escapeHtml(term.dst || '')}"
                           oninput="updateGlossaryTranslation(${idx}, this.value, false)"
                           onchange="updateGlossaryTranslation(${idx}, this.value, true)">
                </td>
                <td style="width:64px;">
                    <button type="button" class="btn btn-danger-outline btn-sm" onclick="deleteGlossaryTerm(${idx})">刪除</button>
                </td>
            </tr>
        `;
    }).join('');

    list.innerHTML = `
        <div class="glossary-table-wrap">
            <table class="glossary-table">
                <thead>
                    <tr>
                        <th style="width:32px;text-align:center;">
                            <input type="checkbox" id="glossarySelectAll" aria-label="全選目前顯示術語" onchange="toggleSelectAllGlossary(this.checked)">
                        </th>
                        <th>原文 (+語境)</th>
                        <th>分類</th>
                        <th>次數</th>
                        <th>譯名</th>
                        <th>操作</th>
                    </tr>
                </thead>
                <tbody>${bodyHtml}</tbody>
            </table>
        </div>
    `;

    _updateBulkSelectionUI(rows);
}

function onGlossaryFilterChange() {
    state.glossaryUI.search = document.getElementById('glossarySearchInput')?.value || '';
    state.glossaryUI.sort = document.getElementById('glossarySortSelect')?.value || 'freq_desc';
    state.glossaryUI.selectedCategory = document.getElementById('glossaryCategoryFilter')?.value || '';
    renderReviewList();
}

function setGlossaryCategoryFilter(filter) {
    state.glossaryUI.category = filter || 'all';
    document.querySelectorAll('#glossaryFilterPills .glossary-pill').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.filter === state.glossaryUI.category);
    });
    renderReviewList();
}

function toggleGlossarySelection(index, checked) {
    const set = new Set(state.glossaryUI.selectedIndices || []);
    if (checked) set.add(index);
    else set.delete(index);
    state.glossaryUI.selectedIndices = Array.from(set);
    const { rows } = getFilteredSortedGlossaryEntries();
    _updateBulkSelectionUI(rows);
}

function toggleSelectAllGlossary(checked) {
    const { rows } = getFilteredSortedGlossaryEntries();
    const set = new Set(state.glossaryUI.selectedIndices || []);
    rows.forEach(r => {
        if (checked) set.add(r.idx);
        else set.delete(r.idx);
    });
    state.glossaryUI.selectedIndices = Array.from(set);
    renderReviewList();
}

function selectLowFrequencyTerms() {
    const lowIndices = [];
    state.glossary.forEach((t, idx) => {
        const freq = Number(t.frequency != null ? t.frequency : 1);
        if (freq <= 1) lowIndices.push(idx);
    });
    state.glossaryUI.selectedIndices = lowIndices;
    renderReviewList();
    showToast(lowIndices.length > 0 ? `已選取 ${lowIndices.length} 個低頻詞 (≤1次)` : '沒有出現次數 ≤1 的術語');
}

function _remapIndexSetAfterRemoval(indexArray, removedSet) {
    const kept = [];
    const sortedOld = Array.from(new Set(indexArray || []));
    const oldToNew = new Map();
    let newIdx = 0;
    for (let i = 0; i < state.glossary.length; i++) {
        if (!removedSet.has(i)) {
            oldToNew.set(i, newIdx++);
        }
    }
    sortedOld.forEach(oldIdx => {
        if (oldToNew.has(oldIdx)) kept.push(oldToNew.get(oldIdx));
    });
    return kept;
}

function deleteGlossaryTerm(index) {
    if (index < 0 || index >= state.glossary.length) return;
    const removed = new Set([index]);
    state.glossaryUI.expandedContexts = _remapIndexSetAfterRemoval(state.glossaryUI.expandedContexts, removed);
    state.glossaryUI.showAllContexts = _remapIndexSetAfterRemoval(state.glossaryUI.showAllContexts, removed);
    state.glossaryUI.selectedIndices = _remapIndexSetAfterRemoval(state.glossaryUI.selectedIndices, removed);
    state.glossary.splice(index, 1);
    setGlossaryDirty(true);
    syncGlossaryReviewState({ showResult: true });
}

function deleteSelectedGlossaryTerms() {
    const selected = new Set(state.glossaryUI?.selectedIndices || []);
    if (selected.size === 0) return;
    state.glossaryUI.expandedContexts = _remapIndexSetAfterRemoval(state.glossaryUI.expandedContexts, selected);
    state.glossaryUI.showAllContexts = _remapIndexSetAfterRemoval(state.glossaryUI.showAllContexts, selected);
    state.glossary = state.glossary.filter((_, idx) => !selected.has(idx));
    state.glossaryUI.selectedIndices = [];
    setGlossaryDirty(true);
    syncGlossaryReviewState({ showResult: true });
    showToast(`已刪除 ${selected.size} 個術語，記得點擊「保存至資料庫」`);
}

function addManualGlossaryTerm() {
    const srcInput = document.getElementById('newGlossarySrc');
    const catSelect = document.getElementById('newGlossaryCategory');
    const dstInput = document.getElementById('newGlossaryDst');

    const src = (srcInput?.value || '').trim();
    const category = (catSelect?.value || '人名').trim();
    const dst = (dstInput?.value || '').trim();

    if (!src) {
        showToast('請輸入原文術語');
        srcInput?.focus();
        return;
    }

    state.glossary.unshift({
        src,
        dst,
        info: category,
        category,
        frequency: 1,
        contexts: [],
        review_action: '',
        review_reason: '',
        sibling_note: ''
    });

    if (srcInput) srcInput.value = '';
    if (dstInput) dstInput.value = '';
    setGlossaryDirty(true);
    syncGlossaryReviewState({ showResult: true });
    showToast(`已新增術語「${src}」`);
}

function keepSuggestedTerm(index) {
    const term = state.glossary[index];
    if (!term) return;
    term.review_action = 'keep';
    term.review_reason = '';
    setGlossaryDirty(true);
    renderReviewList();
}

function applyAllSuggestedDrops() {
    const dropSet = new Set();
    state.glossary.forEach((t, idx) => {
        if (t.review_action === 'drop') dropSet.add(idx);
    });
    if (dropSet.size === 0) return;
    state.glossaryUI.expandedContexts = _remapIndexSetAfterRemoval(state.glossaryUI.expandedContexts, dropSet);
    state.glossaryUI.showAllContexts = _remapIndexSetAfterRemoval(state.glossaryUI.showAllContexts, dropSet);
    state.glossary = state.glossary.filter((_, idx) => !dropSet.has(idx));
    state.glossaryUI.selectedIndices = [];
    setGlossaryDirty(true);
    syncGlossaryReviewState({ showResult: true });
    showToast(`已移除 ${dropSet.size} 個建議移除詞條，請點擊「保存至資料庫」`);
}

function toggleGlossaryContext(index) {
    const set = new Set(state.glossaryUI.expandedContexts || []);
    if (set.has(index)) set.delete(index);
    else set.add(index);
    state.glossaryUI.expandedContexts = Array.from(set);
    renderReviewList();
}

function toggleShowAllContexts(index) {
    const set = new Set(state.glossaryUI.showAllContexts || []);
    if (set.has(index)) set.delete(index);
    else set.add(index);
    state.glossaryUI.showAllContexts = Array.from(set);
    renderReviewList();
}

function editGlossarySiblingNote(index) {
    if (!state.glossary[index]) return;
    state.glossaryUI.editingSiblingIdx = (state.glossaryUI.editingSiblingIdx === index) ? null : index;
    renderReviewList();
    if (state.glossaryUI.editingSiblingIdx === index) {
        const inputEl = document.getElementById(`siblingNoteInput-${index}`);
        if (inputEl) {
            inputEl.focus();
            inputEl.select();
        }
    }
}

function saveGlossarySiblingNote(index) {
    const term = state.glossary[index];
    if (!term) return;
    const inputEl = document.getElementById(`siblingNoteInput-${index}`);
    const cleaned = _cleanSiblingNote(inputEl ? inputEl.value : '');
    term.sibling_note = cleaned;
    state.glossaryUI.editingSiblingIdx = null;
    setGlossaryDirty(true);
    renderReviewList();
    showToast(cleaned ? `已更新「${term.src}」手足備註` : `已清除「${term.src}」手足備註`);
}

function clearGlossarySiblingNote(index) {
    const term = state.glossary[index];
    if (!term) return;
    term.sibling_note = '';
    state.glossaryUI.editingSiblingIdx = null;
    setGlossaryDirty(true);
    renderReviewList();
    showToast(`已清除「${term.src}」手足備註`);
}

function cancelGlossarySiblingEdit() {
    state.glossaryUI.editingSiblingIdx = null;
    renderReviewList();
}

let _unifyProposalsState = {
    clusterCount: 0,
    proposals: [],
    selectedIndices: new Set()
};

function closeUnifyProposalsPanel() {
    _unifyProposalsState = { clusterCount: 0, proposals: [], selectedIndices: new Set() };
    const panel = document.getElementById('unifyProposalsPanel');
    if (panel) {
        panel.classList.add('hidden');
        panel.innerHTML = '';
    }
}

function toggleUnifyProposalSelection(pIdx, checked) {
    if (checked) _unifyProposalsState.selectedIndices.add(pIdx);
    else _unifyProposalsState.selectedIndices.delete(pIdx);
    renderUnifyProposalsPanel();
}

function _applyProposalToGlossary(prop) {
    if (!prop || !prop.source) return false;
    const idx = state.glossary.findIndex(t => (t.src || t.source || '').trim() === prop.source.trim());
    if (idx < 0) return false;
    const entry = state.glossary[idx];
    const prevDst = entry.dst || '';
    if (prop.suggested_translation && prop.suggested_translation !== prevDst) {
        entry.original_translation = entry.original_translation || prevDst;
        entry.dst = prop.suggested_translation;
        entry.review_action = 'modify';
        entry.review_reason = prop.reason || '統一關聯譯名';
        return true;
    }
    return false;
}

function applySingleUnifyProposal(pIdx) {
    const prop = _unifyProposalsState.proposals[pIdx];
    if (!prop) return;
    const changed = _applyProposalToGlossary(prop);
    _unifyProposalsState.proposals.splice(pIdx, 1);
    _unifyProposalsState.selectedIndices = new Set(_unifyProposalsState.proposals.map((_, i) => i));
    if (changed) {
        setGlossaryDirty(true);
        syncGlossaryReviewState({ showResult: true });
        showToast(`已套用「${prop.source}」→「${prop.suggested_translation}」`);
    }
    renderUnifyProposalsPanel();
}

function dismissUnifyProposal(pIdx) {
    _unifyProposalsState.proposals.splice(pIdx, 1);
    _unifyProposalsState.selectedIndices = new Set(_unifyProposalsState.proposals.map((_, i) => i));
    renderUnifyProposalsPanel();
}

function applySelectedUnifyProposals() {
    const chosen = _unifyProposalsState.proposals.filter((_, i) => _unifyProposalsState.selectedIndices.has(i));
    if (chosen.length === 0) {
        showToast('請先勾選至少一筆建議');
        return;
    }
    let applied = 0;
    chosen.forEach(p => {
        if (_applyProposalToGlossary(p)) applied++;
    });
    _unifyProposalsState.proposals = _unifyProposalsState.proposals.filter((_, i) => !_unifyProposalsState.selectedIndices.has(i));
    _unifyProposalsState.selectedIndices = new Set(_unifyProposalsState.proposals.map((_, i) => i));
    if (applied > 0) {
        setGlossaryDirty(true);
        syncGlossaryReviewState({ showResult: true });
        showToast(`已套用 ${applied} 筆統一譯名建議，請點擊「保存至資料庫」`);
    }
    renderUnifyProposalsPanel();
}

function renderUnifyProposalsPanel() {
    const panel = document.getElementById('unifyProposalsPanel');
    if (!panel) return;
    const list = _unifyProposalsState.proposals || [];
    if (list.length === 0) {
        panel.classList.add('hidden');
        panel.innerHTML = '';
        return;
    }
    panel.classList.remove('hidden');
    const selectedCount = list.filter((_, i) => _unifyProposalsState.selectedIndices.has(i)).length;
    panel.innerHTML = `
        <div class="glossary-unify-header">
            <div class="glossary-unify-title">
                關聯譯名統一建議（已檢查 ${_unifyProposalsState.clusterCount} 組關聯詞群，共 ${list.length} 筆建議）
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
                <button type="button" class="btn btn-primary btn-sm" onclick="applySelectedUnifyProposals()">全部套用 (${selectedCount})</button>
                <button type="button" class="btn btn-secondary btn-sm" onclick="closeUnifyProposalsPanel()">關閉</button>
            </div>
        </div>
        <div class="glossary-unify-list">
            ${list.map((prop, pIdx) => {
                const checkedAttr = _unifyProposalsState.selectedIndices.has(pIdx) ? 'checked' : '';
                const canonBadge = prop.canonical_source
                    ? `<span class="glossary-badge-cat" style="margin-left:6px;">基準：${escapeHtml(prop.canonical_source)}</span>`
                    : '';
                return `
                    <div class="glossary-unify-item">
                        <div class="glossary-unify-item-main">
                            <input type="checkbox" ${checkedAttr} style="margin-top:3px;" onchange="toggleUnifyProposalSelection(${pIdx}, this.checked)">
                            <div>
                                <div class="glossary-unify-arrow">
                                    <strong class="serif">${escapeHtml(prop.source)}</strong>：
                                    <span style="color:var(--text-muted);">${escapeHtml(prop.current_translation || '（空白）')}</span>
                                    →
                                    <strong style="color:var(--accent-primary);">${escapeHtml(prop.suggested_translation)}</strong>
                                    ${canonBadge}
                                </div>
                                <div class="glossary-unify-reason">${escapeHtml(prop.reason || '')}</div>
                            </div>
                        </div>
                        <div style="display:flex;gap:6px;flex-wrap:wrap;">
                            <button type="button" class="btn btn-primary btn-sm" style="padding:3px 9px;font-size:11px;" onclick="applySingleUnifyProposal(${pIdx})">套用</button>
                            <button type="button" class="btn btn-secondary btn-sm" style="padding:3px 9px;font-size:11px;" onclick="dismissUnifyProposal(${pIdx})">略過</button>
                        </div>
                    </div>
                `;
            }).join('')}
        </div>
    `;
}

let _activeUnifyTaskId = null;
let _unifyStopRequested = false;

function _updateUnifyProgressUI({ percent = 0, current = 0, total = 0, message = '分析關聯譯名中...' } = {}) {
    const box = document.getElementById('unifyProgress');
    const bar = document.getElementById('unifyBar');
    const pctEl = document.getElementById('unifyPercent');
    const statusEl = document.getElementById('unifyStatus');
    const metaEl = document.getElementById('unifyClusterMeta');
    if (box) box.classList.remove('hidden');
    const clamped = Math.max(0, Math.min(100, Number(percent) || 0));
    if (bar) bar.style.width = `${clamped}%`;
    if (pctEl) pctEl.textContent = `${clamped}%`;
    if (statusEl) statusEl.textContent = message;
    if (metaEl) metaEl.textContent = total > 0 ? `${current} / ${total} 組` : '準備中';
}

async function stopUnifyRelatedNames() {
    _unifyStopRequested = true;
    const stopBtn = document.getElementById('btnStopUnify');
    if (stopBtn) stopBtn.disabled = true;
    if (_activeUnifyTaskId) {
        try {
            await apiFetch(`/api/tasks/${encodeURIComponent(_activeUnifyTaskId)}/stop`, { method: 'POST' });
        } catch (e) {
            // ignore
        }
    }
    showToast('正在停止關聯譯名分析...');
}

function _applyUnifyProposalsList(proposals) {
    if (!Array.isArray(proposals) || proposals.length === 0) return 0;
    let applied = 0;
    proposals.forEach(prop => {
        if (_applyProposalToGlossary(prop)) {
            applied += 1;
        }
    });
    if (applied > 0) {
        setGlossaryDirty(true);
        syncGlossaryReviewState({ showResult: true });
    }
    return applied;
}

async function runUnifyRelatedNames() {
    if (state.glossary.length < 2) {
        showToast('至少需要 2 個術語才能執行關聯譯名統一');
        return;
    }
    if (!hasAnyKeyForRole('review')) {
        showToast('請先設定術語校對 API 金鑰');
        openAccessModal('review');
        return;
    }

    const btn = document.getElementById('btnUnifyNames');
    const stopBtn = document.getElementById('btnStopUnify');
    const progBox = document.getElementById('unifyProgress');
    const origText = btn ? btn.textContent : '統一關聯譯名';
    const autoApply = Boolean(document.getElementById('unifyAutoApplyToggle')?.checked);
    _unifyStopRequested = false;
    _activeUnifyTaskId = null;

    if (btn) {
        btn.disabled = true;
        btn.textContent = '分析關聯譯名中...';
    }
    if (stopBtn) stopBtn.disabled = false;
    _updateUnifyProgressUI({ percent: 0, current: 0, total: 0, message: '正在分群並準備分析關聯譯名...' });

    try {
        const settings = loadSettings();
        const inlineKey = getStageSessionKey('review');
        const apiConfigId = inlineKey ? '' : (document.getElementById('reviewApiConfigSelect')?.value || '');
        const stageUrl = document.getElementById('reviewApiUrl')?.value.trim() || settings.review_api_url;
        const stageModel = document.getElementById('reviewApiModel')?.value.trim() || settings.review_api_model;
        const batchSize = Math.max(1, parseInt(document.getElementById('unifyBatchSize')?.value, 10) || 30);
        const concurrency = Math.max(1, parseInt(document.getElementById('reviewMaxWorkers')?.value, 10) || 1);
        const outputLanguage = typeof normalizeOutputLanguage === 'function'
            ? normalizeOutputLanguage(settings.output_language)
            : (settings.output_language || 'zh-HK');

        const response = await apiFetch('/api/glossary/unify-names', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            byokRole: 'review',
            body: JSON.stringify({
                async: true,
                glossary: state.glossary,
                project_id: state.currentProjectId,
                files: state.files.map(f => f.path || f.fileId).filter(Boolean),
                api_config_id: apiConfigId || undefined,
                base_url: stageUrl,
                model: stageModel,
                output_language: outputLanguage,
                batch_size: batchSize,
                concurrency
            })
        });
        const startData = await response.json();
        if (!response.ok || !startData.success) {
            throw new Error(startData.error || '統一關聯譯名分析失敗');
        }

        let finalData = startData;
        if (startData.status === 'processing' && startData.task_id) {
            _activeUnifyTaskId = startData.task_id;
            finalData = await new Promise((resolve, reject) => {
                const timer = setInterval(async () => {
                    try {
                        const prResp = await apiFetch(`/api/progress/${encodeURIComponent(_activeUnifyTaskId)}`);
                        const prData = await prResp.json();
                        const p = prData.progress || {};
                        if (prData.status === 'processing' || prData.status === 'running' || prData.status === 'stopping') {
                            _updateUnifyProgressUI({
                                percent: p.percent || 0,
                                current: p.current || 0,
                                total: p.total || 0,
                                message: prData.status === 'stopping' ? '正在停止關聯譯名分析...' : (p.message || '分析關聯譯名中...')
                            });
                        } else if (prData.status === 'completed' || prData.status === 'stopped') {
                            clearInterval(timer);
                            resolve(prData.result || { cluster_count: p.total || 0, proposals: [], message: prData.status === 'stopped' ? '已停止關聯譯名分析' : '' });
                        } else if (prData.status === 'error') {
                            clearInterval(timer);
                            reject(new Error(prData.error || '統一關聯譯名分析失敗'));
                        }
                    } catch (pollErr) {
                        clearInterval(timer);
                        reject(pollErr);
                    }
                }, 600);
            });
        }

        const clusterCount = finalData.cluster_count || 0;
        const proposals = Array.isArray(finalData.proposals) ? finalData.proposals : [];
        _updateUnifyProgressUI({
            percent: 100,
            current: clusterCount,
            total: clusterCount,
            message: finalData.message || (proposals.length ? `分析完成：找到 ${proposals.length} 筆可統一建議` : '分析完成：所有關聯譯名皆已一致')
        });

        if (autoApply && proposals.length > 0 && !_unifyStopRequested) {
            const appliedCount = _applyUnifyProposalsList(proposals);
            closeUnifyProposalsPanel();
            showToast(`已自動套用 ${appliedCount} 筆關聯譯名統一建議`);
        } else {
            _unifyProposalsState = {
                clusterCount,
                proposals,
                selectedIndices: new Set(proposals.map((_, i) => i))
            };
            renderUnifyProposalsPanel();
            showToast(finalData.message || (proposals.length ? `找到 ${proposals.length} 筆可統一建議，請檢視後套用` : '所有關聯譯名皆已一致'));
        }
        setTimeout(() => { if (progBox) progBox.classList.add('hidden'); }, 1800);
    } catch (error) {
        if (progBox) progBox.classList.add('hidden');
        showToast('統一關聯譯名失敗: ' + error.message);
    } finally {
        _activeUnifyTaskId = null;
        if (stopBtn) stopBtn.disabled = false;
        if (btn) {
            btn.textContent = origText;
            btn.disabled = state.glossary.length < 2 || !hasAnyKeyForRole('review');
        }
    }
}

const GLOSSARY_STANDARD_CATEGORIES = ['人名', '男性人名', '女性人名', '性別不明', '組織', '職稱', '場所', '地名', '專有名詞', '其他'];

function _buildGlossaryCategorySelectHtml(idx, currentCat) {
    const cur = String(currentCat || '其他').trim() || '其他';
    const opts = [...GLOSSARY_STANDARD_CATEGORIES];
    if (!opts.includes(cur)) {
        opts.unshift(cur);
    }
    const optsHtml = opts.map(opt =>
        `<option value="${escapeHtml(opt)}"${opt === cur ? ' selected' : ''}>${escapeHtml(opt)}</option>`
    ).join('');
    return `
        <select class="form-select glossary-cat-select" aria-label="編輯分類"
                onchange="updateGlossaryCategory(${idx}, this.value, this)">
            ${optsHtml}
            <option value="__custom__">＋ 自訂分類...</option>
        </select>
    `;
}

function onBulkGlossaryCategorySelectChange(selectEl) {
    if (!selectEl || selectEl.value !== '__custom__') return;
    const entered = prompt('請輸入要批量套用的自訂分類名稱：', '人名');
    if (entered === null || !entered.trim()) {
        selectEl.value = GLOSSARY_STANDARD_CATEGORIES[0];
        return;
    }
    const customCat = entered.trim();
    if (!Array.from(selectEl.options).some(o => o.value === customCat)) {
        const opt = document.createElement('option');
        opt.value = customCat;
        opt.textContent = customCat;
        selectEl.insertBefore(opt, selectEl.lastElementChild);
    }
    selectEl.value = customCat;
}

function applyBulkGlossaryCategory() {
    const selected = (state.glossaryUI?.selectedIndices || []).filter(i => i >= 0 && i < state.glossary.length);
    if (selected.length === 0) {
        showToast('請先勾選至少一個術語');
        return;
    }
    const selectEl = document.getElementById('bulkGlossaryCategorySelect');
    let nextCat = String(selectEl?.value || '人名').trim();
    if (!nextCat || nextCat === '__custom__') {
        const entered = prompt('請輸入自訂分類名稱：', '人名');
        if (entered === null || !entered.trim()) return;
        nextCat = entered.trim();
    }
    selected.forEach(idx => {
        if (!state.glossary[idx]) return;
        state.glossary[idx].category = nextCat;
        state.glossary[idx].info = nextCat;
    });
    setGlossaryDirty(true);
    populateGlossaryCategoryDropdown();
    renderReviewList();
    if (document.getElementById('glossaryList')) {
        renderGlossaryList();
    }
    showToast(`已將 ${selected.length} 個術語的分類改為「${nextCat}」`);
}

function renameGlossaryCategory() {
    if (!Array.isArray(state.glossary) || state.glossary.length === 0) {
        showToast('目前沒有可修改的術語');
        return;
    }
    const counts = new Map();
    state.glossary.forEach(t => {
        const c = String(t.category || t.info || '其他').trim() || '其他';
        counts.set(c, (counts.get(c) || 0) + 1);
    });
    const filterEl = document.getElementById('glossaryCategoryFilter');
    let sourceCat = String((state.glossaryUI && state.glossaryUI.selectedCategory) || filterEl?.value || '').trim();
    if (!sourceCat) {
        const summary = Array.from(counts.entries())
            .sort((a, b) => b[1] - a[1])
            .map(([c, n]) => `${c} (${n})`)
            .join('、');
        const enteredSrc = prompt(`請輸入要整批修改的現有分類名稱：\n目前分類：${summary}`, Array.from(counts.keys())[0] || '男性人名');
        if (enteredSrc === null || !enteredSrc.trim()) return;
        sourceCat = enteredSrc.trim();
    }
    const matchingCount = counts.get(sourceCat) || 0;
    if (matchingCount === 0) {
        showToast(`找不到分類為「${sourceCat}」的術語`);
        return;
    }
    const enteredDst = prompt(`將全部 ${matchingCount} 個「${sourceCat}」術語改為哪個分類名稱？（例如：人名）`, sourceCat === '人名' ? '男性人名' : '人名');
    if (enteredDst === null || !enteredDst.trim()) return;
    const nextCat = enteredDst.trim();
    if (nextCat === sourceCat) return;

    state.glossary.forEach(t => {
        const cur = String(t.category || t.info || '其他').trim() || '其他';
        if (cur === sourceCat) {
            t.category = nextCat;
            t.info = nextCat;
        }
    });
    if (state.glossaryUI && state.glossaryUI.selectedCategory === sourceCat) {
        state.glossaryUI.selectedCategory = nextCat;
    }
    setGlossaryDirty(true);
    populateGlossaryCategoryDropdown();
    if (filterEl && state.glossaryUI?.selectedCategory === nextCat) {
        filterEl.value = nextCat;
    }
    renderReviewList();
    if (document.getElementById('glossaryList')) {
        renderGlossaryList();
    }
    showToast(`已將 ${matchingCount} 個術語從「${sourceCat}」改為「${nextCat}」`);
}

function updateGlossaryCategory(index, newValue, selectEl = null) {
    if (!state.glossary[index]) return;
    const prev = String(state.glossary[index].category || state.glossary[index].info || '其他').trim() || '其他';
    let nextCat = String(newValue || '').trim();
    if (nextCat === '__custom__') {
        const entered = prompt('請輸入自訂分類名稱：', prev);
        if (entered === null || !entered.trim()) {
            if (selectEl) selectEl.value = prev;
            return;
        }
        nextCat = entered.trim();
    }
    if (!nextCat) nextCat = '其他';
    state.glossary[index].category = nextCat;
    state.glossary[index].info = nextCat;
    setGlossaryDirty(true);
    populateGlossaryCategoryDropdown();
    renderReviewList();
    if (document.getElementById('glossaryList') && !document.getElementById('glossaryResult')?.classList.contains('hidden')) {
        renderGlossaryList();
    }
}

function updateGlossaryTranslation(index, value, refreshBadges = true) {
    if (!state.glossary[index]) return;
    state.glossary[index].dst = value;
    setGlossaryDirty(true);
    if (refreshBadges) {
        renderReviewList();
    }
}

async function saveGlossary() {
    if (!state.authStatus.authenticated) {
        showToast('目前為訪客模式，修改已暫存於頁面（登入後可保存至資料庫）');
        return;
    }
    try {
        await syncGlossaryToServer();
        setGlossaryDirty(false);
        showToast('術語表已保存至資料庫');
    } catch (e) {
        showToast('保存失敗: ' + e.message);
    }
}

async function recountCurrentProjectGlossary() {
    if (state.glossary.length === 0) return;
    try {
        const response = await apiFetch('/api/glossary/recount', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                project_id: state.currentProjectId,
                project_ids: _getUploadedProjectIds(),
                files: state.files.map(f => f.path || f.fileId).filter(Boolean),
                glossary: state.glossary
            })
        });
        const data = await response.json();
        if (!response.ok || data.status !== 'success') {
            throw new Error(data.error || '重算失敗');
        }
        state.glossary = data.glossary || state.glossary;
        setGlossaryDirty(false);
        syncGlossaryReviewState({ showResult: true });
        showToast('已更新全部術語的出現次數與語境');
    } catch (e) {
        showToast('重算失敗: ' + e.message);
    }
}

function exportReviewedGlossary() {
    const dataStr = JSON.stringify(state.glossary, null, 2);
    const dataBlob = new Blob([dataStr], { type: 'application/json' });
    const url = URL.createObjectURL(dataBlob);
    const link = document.createElement('a');
    link.href = url;
    link.download = 'glossary_reviewed.json';
    link.click();
    URL.revokeObjectURL(url);
    showToast('已校對術語表已匯出');
}

function goToTranslateWithGlossary() {
    if (state.glossary.length === 0) {
        showToast('沒有可用的術語表');
        return;
    }
    navigateTo('translate');
    showToast(`已載入 ${state.glossary.length} 個術語`);
}

function useReviewedGlossary() {
    if (state.glossary.length === 0) {
        showToast('沒有已校對的術語，請先進行術語校對');
        navigateTo('glossary-review');
        return;
    }
    updateTermCount();
    const statusEl = document.getElementById('translateGlossaryStatus');
    if (statusEl) statusEl.textContent = `已載入 ${state.glossary.length} 個術語`;
    showToast(`已載入 ${state.glossary.length} 個術語`);
    updateUI();
}

function handleTranslateGlossaryUpload(event) {
    const file = event.target.files[0];
    if (!file) return;

    const reader = new FileReader();
    reader.onload = async function (e) {
        try {
            const json = JSON.parse(e.target.result);
            if (!Array.isArray(json)) {
                showToast('JSON 格式錯誤：必須是陣列');
                return;
            }

            const validGlossary = json.filter(term => term.src && typeof term.src === 'string')
                .map(term => ({
                    src: term.src,
                    dst: term.dst || '',
                    info: term.category || term.info || term.type || '其他',
                    category: term.category || term.info || term.type || '其他',
                    frequency: term.frequency || 1,
                    contexts: term.contexts || [],
                    sibling_note: _cleanSiblingNote(term.sibling_note || '')
                }));

            if (validGlossary.length === 0) {
                showToast('JSON 中沒有有效的術語');
                return;
            }

            state.glossary = validGlossary;
            state.glossaryReviewSummary = null;
            if (state.authStatus.authenticated) {
                try {
                    await syncGlossaryToServer();
                    setGlossaryDirty(false);
                } catch (err) {
                    setGlossaryDirty(true);
                }
            }
            const statusEl = document.getElementById('translateGlossaryStatus');
            if (statusEl) statusEl.textContent = `已上傳 ${validGlossary.length} 個術語`;
            showToast(`成功載入 ${validGlossary.length} 個術語`);
            syncGlossaryReviewState({ showResult: true });
            event.target.value = '';
        } catch (error) {
            showToast('JSON 解析失敗: ' + error.message);
        }
    };
    reader.readAsText(file);
}

const _STAGE_BUTTON_META = {
    extract: {
        startId: 'btnExtract',
        resumeId: 'btnResumeExtract',
        startLabel: '開始提取術語',
        resumeLabel: '繼續提取'
    },
    review: {
        startId: 'btnReview',
        resumeId: 'btnResumeReview',
        startLabel: '開始批次校對',
        resumeLabel: '繼續校對'
    },
    translate: {
        startId: 'btnTranslate',
        resumeId: 'btnResumeTranslate',
        startLabel: '開始翻譯',
        resumeLabel: '繼續翻譯'
    }
};

const _STAGE_PLAY_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="6 4 20 12 6 20 6 4"/></svg>';
const _STAGE_RESET_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/></svg>';

function _setStageBtnContent(btn, iconSvg, text) {
    if (!btn) return;
    btn.textContent = '';
    if (iconSvg) {
        btn.insertAdjacentHTML('beforeend', iconSvg);
    }
    const span = document.createElement('span');
    span.textContent = text;
    btn.appendChild(span);
}

function syncStageActionRowState(stage, isPaused) {
    const meta = _STAGE_BUTTON_META[stage];
    if (!meta) return;
    const startBtn = document.getElementById(meta.startId);
    const resumeBtn = document.getElementById(meta.resumeId);
    const row = startBtn?.closest('.stage-action-row') || resumeBtn?.closest('.stage-action-row');
    if (row) {
        row.classList.toggle('is-paused', Boolean(isPaused));
    }
    if (isPaused) {
        if (startBtn) {
            startBtn.classList.remove('btn-block', 'btn-primary');
            startBtn.classList.add('btn-secondary');
            _setStageBtnContent(startBtn, _STAGE_RESET_SVG, '重新開始');
        }
        if (resumeBtn) {
            const label = (resumeBtn.textContent || '').trim() || meta.resumeLabel;
            resumeBtn.classList.remove('hidden', 'btn-block');
            _setStageBtnContent(resumeBtn, _STAGE_PLAY_SVG, label);
        }
    } else {
        if (startBtn) {
            startBtn.classList.remove('btn-secondary');
            startBtn.classList.add('btn-primary', 'btn-block');
            _setStageBtnContent(startBtn, '', meta.startLabel);
        }
        if (resumeBtn) {
            _setStageBtnContent(resumeBtn, _STAGE_PLAY_SVG, meta.resumeLabel);
        }
    }
}

(function _installStageActionRowSync() {
    if (typeof window === 'undefined' || window._ktaleStageActionRowSyncInstalled) return;
    window._ktaleStageActionRowSyncInstalled = true;

    const origSetStopped = window.setStageStoppedResumeState;
    if (typeof origSetStopped === 'function') {
        window.setStageStoppedResumeState = function (stage, info) {
            const res = origSetStopped.apply(this, arguments);
            syncStageActionRowState(stage, Boolean(info));
            return res;
        };
    }

    const origClearResume = window.clearStageResumeState;
    if (typeof origClearResume === 'function') {
        window.clearStageResumeState = function (stage) {
            const res = origClearResume.apply(this, arguments);
            if (!stage) {
                Object.keys(_STAGE_BUTTON_META).forEach(s => syncStageActionRowState(s, false));
            } else {
                syncStageActionRowState(stage, false);
            }
            return res;
        };
    }

    const origSetRunning = window.setStageRunningState;
    if (typeof origSetRunning === 'function') {
        window.setStageRunningState = function (stage, isRunning) {
            const res = origSetRunning.apply(this, arguments);
            if (isRunning) {
                syncStageActionRowState(stage, false);
            } else {
                const paused = Boolean(typeof state !== 'undefined' && state?.stoppedTasks?.[stage]);
                syncStageActionRowState(stage, paused);
            }
            return res;
        };
    }
})();



