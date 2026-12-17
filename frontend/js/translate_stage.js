// ==================== 翻譯與斷點 ====================

function loadTranslateDefaultPrompt() {
    const text = getBuiltinPromptText('translate');
    applyStagePromptOverride('translate', text, '已載入「正文翻譯」預設範本');
}

function clearTranslatePrompt() {
    applyStagePromptOverride('translate', '', '已清空自訂提示詞，將使用系統預設');
}

async function startTranslation() {
    const settings = loadSettings();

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

    btn.disabled = true;
    state.translatedFilePath = null;
    progress.classList.remove('hidden');
    result.classList.add('hidden');
    clearStageResumeState('translate');
    updateProgressDisplay('translate', {
        percent: 0,
        processed: 0,
        total: 0,
        speed: 0,
        message: isRestartAfterStopOrComplete ? '正在重置並重新開始翻譯...' : '準備中...'
    });
    const statsContainer = document.getElementById('translateStatsContainer');
    if (statsContainer) statsContainer.innerHTML = '';

    const controller = new AbortController();
    state.activeTasks.translate = { taskId: null, controller };
    setStageRunningState('translate', true);

    const useGlossary = document.getElementById('useGlossary').checked;
    const customPrompt = document.getElementById('translatePrompt').value;
    const maxWorkers = Math.max(1, parseInt(document.getElementById('maxWorkers').value, 10) || 10);
    const batchSize = Math.max(1, parseInt(document.getElementById('batchSize').value, 10) || 15);

    const activeFile = state.files[0];
    state.taskId = activeFile.projectId || state.currentProjectId || ('task_' + Date.now());
    state.currentProjectId = state.taskId;

    try {
        const inlineKey = getStageSessionKey('translate');
        const apiConfigId = inlineKey ? '' : (document.getElementById('translateApiConfigSelect')?.value || '');
        const promptId = document.getElementById('translatePromptSelect')?.value || '';
        const stageUrl = document.getElementById('translateApiUrl')?.value.trim() || settings.translate_api_url;
        const stageModel = document.getElementById('translateApiModel')?.value.trim() || settings.translate_api_model;
        const outputLanguage = typeof normalizeOutputLanguage === 'function'
            ? normalizeOutputLanguage(settings.output_language)
            : (settings.output_language || 'zh-HK');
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
                glossary: useGlossary ? state.glossary : [],
                api_config_id: apiConfigId || undefined,
                prompt_id: promptId || undefined,
                base_url: stageUrl,
                model: stageModel,
                custom_prompt: customPrompt,
                max_workers: maxWorkers,
                batch_size: batchSize,
                delay: 0.5,
                use_glossary: useGlossary,
                output_language: outputLanguage,
                target_lang: outputLanguage,
                restart: isRestartAfterStopOrComplete
            })
        });

        const data = await response.json();
        if (data.status === 'success') {
            state.taskId = data.task_id;
            state.currentProjectId = data.project_id || data.task_id;
            state.activeTasks.translate = { taskId: data.task_id, controller: null };
            pollTranslationProgress();
            loadSavedProjects();
        } else {
            showToast('翻譯失敗: ' + data.error);
            setStageRunningState('translate', false);
            btn.disabled = false;
            progress.classList.add('hidden');
        }
    } catch (error) {
        setStageRunningState('translate', false);
        if (error && error.name === 'AbortError') {
            showStageStoppedNotice('translate', 0, 0);
            progress.classList.add('hidden');
            return;
        }
        showToast('翻譯失敗: ' + error.message);
        btn.disabled = false;
        progress.classList.add('hidden');
    }
}

async function pollTranslationProgress() {
    const startTime = Date.now();
    let lastProcessed = 0;
    let lastTime = startTime;

    const interval = setInterval(async () => {
        try {
            const response = await apiFetch(`/api/progress/${encodeURIComponent(state.taskId)}`);
            const data = await response.json();

            if (data.status === 'processing' || data.status === 'running' || data.status === 'stopping') {
                const progressData = data.progress || {};
                const percent = progressData.percent || 0;
                const processed = progressData.processed || progressData.current || 0;
                const total = progressData.total || 0;
                const message = data.status === 'stopping' ? '正在停止...' : (progressData.message || '翻譯中...');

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
                    message
                });
            } else if (data.status === 'stopped') {
                clearInterval(interval);
                const p = data.progress || {};
                const done = p.processed || p.current || 0;
                const total = p.total || 0;
                if (data.result_file) {
                    state.translatedFilePath = data.result_file;
                }
                document.getElementById('translateProgress').classList.add('hidden');
                setStageRunningState('translate', false);
                setStageStoppedResumeState('translate', {
                    taskId: state.taskId,
                    done,
                    total
                });
                document.getElementById('btnTranslate').disabled = false;
                showStageStoppedNotice('translate', done, total);
                await loadSavedProjects();
            } else if (data.status === 'completed') {
                clearInterval(interval);
                clearStageResumeState('translate');
                const progTotal = (data.progress && data.progress.total) || 0;
                updateProgressDisplay('translate', {
                    percent: 100,
                    processed: progTotal,
                    total: progTotal,
                    speed: 0,
                    message: '翻譯完成'
                });

                state.translatedFilePath = data.result_file;
                state.lastTranslateTaskId = state.taskId;
                localStorage.setItem('last_translate_task_id', state.taskId);

                document.getElementById('translateProgress').classList.add('hidden');
                document.getElementById('translateResult').classList.remove('hidden');
                setStageRunningState('translate', false);
                document.getElementById('btnTranslate').disabled = false;

                if (data.stats) {
                    const statsContainer = document.getElementById('translateStatsContainer');
                    if (statsContainer) {
                        statsContainer.innerHTML = `
                            <div class="stats-summary-card">
                                <h4>翻譯質量摘要</h4>
                                <div class="stats-summary-grid">
                                    <div class="stats-summary-cell">
                                        <div class="num">${data.stats.translated || 0}</div>
                                        <div class="lbl">已處理段落</div>
                                    </div>
                                    <div class="stats-summary-cell">
                                        <div class="num">${data.stats.retried || 0}</div>
                                        <div class="lbl">自動重試</div>
                                    </div>
                                    <div class="stats-summary-cell">
                                        <div class="num">${data.stats.failed || 0}</div>
                                        <div class="lbl">待複查段落</div>
                                    </div>
                                </div>
                            </div>
                        `;
                    }
                }

                await loadSavedProjects();
                showToast('翻譯完成');
            } else if (data.status === 'error') {
                clearInterval(interval);
                showToast('翻譯失敗: ' + data.error);
                document.getElementById('translateProgress').classList.add('hidden');
                setStageRunningState('translate', false);
                document.getElementById('btnTranslate').disabled = false;
                await loadSavedProjects();
            }
        } catch (error) {
            clearInterval(interval);
            showToast('獲取進度失敗');
            setStageRunningState('translate', false);
            document.getElementById('btnTranslate').disabled = false;
        }
    }, 2000);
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

function goToQualityCheck() {
    const taskId = state.lastTranslateTaskId || state.taskId || localStorage.getItem('last_translate_task_id');
    if (taskId) {
        window.open(`quality_checker.html?task_id=${encodeURIComponent(taskId)}`, '_blank');
    } else {
        showToast('無法找到翻譯任務 ID');
    }
}

