// ==================== 設置 (SQLite 持久化非機密偏好) ====================

function normalizeOutputLanguage(lang) {
    const raw = String(lang || '').trim().toLowerCase().replace(/_/g, '-');
    if (raw === 'simplified' || raw === 'zh-cn' || raw === 'zh-hans' || raw === 'sc') {
        return 'simplified';
    }
    if (raw === 'zh-tw' || raw === 'traditional-tw' || raw === 'tw') {
        return 'zh-TW';
    }
    return 'zh-HK';
}

function loadSettings() {
    const defaultPrompts = window.DEFAULT_PROMPTS || {};
    const defaults = {
        extract_api_url: 'https://api.deepseek.com',
        extract_api_model: 'deepseek-chat',
        review_api_url: 'https://api.deepseek.com',
        review_api_model: 'deepseek-chat',
        review_prompt: defaultPrompts.review || '',
        novel_background: '',
        output_language: 'zh-HK',
        translate_api_url: 'https://api.deepseek.com',
        translate_api_model: 'deepseek-chat',
        extract_prompt: defaultPrompts.extract || '',
        translate_prompt: defaultPrompts.translate || '',
        extract_max_workers: 16,
        extract_batch_size: 5000,
        review_max_workers: 16,
        review_batch_size: 10,
        translate_max_workers: 10,
        translate_batch_size: 15,
        epub_merge_auto_translate_title: true,
        epub_merge_strip_fonts: true
    };
    const merged = { ...defaults, ...state.settings };
    merged.output_language = normalizeOutputLanguage(merged.output_language);
    return merged;
}

function applySettingsToForm(settings) {
    if (!document.getElementById('extractApiUrl')) return;
    document.getElementById('extractApiUrl').value = settings.extract_api_url || 'https://api.deepseek.com';
    document.getElementById('extractApiModel').value = settings.extract_api_model || 'deepseek-chat';
    document.getElementById('reviewApiUrl').value = settings.review_api_url || 'https://api.deepseek.com';
    document.getElementById('reviewApiModel').value = settings.review_api_model || 'deepseek-chat';
    const reviewPromptEl = document.getElementById('reviewPrompt');
    if (reviewPromptEl) {
        reviewPromptEl.value = settings.review_prompt || '';
    }
    document.getElementById('novelBackground').value = settings.novel_background || '';
    document.getElementById('outputLanguage').value = normalizeOutputLanguage(settings.output_language);
    document.getElementById('translateApiUrl').value = settings.translate_api_url || 'https://api.deepseek.com';
    document.getElementById('translateApiModel').value = settings.translate_api_model || 'deepseek-chat';

    ['extract', 'review', 'translate'].forEach(stage => onStageUrlInput(stage));

    if (document.getElementById('extractPrompt') && !document.getElementById('extractPrompt').value) {
        document.getElementById('extractPrompt').value = settings.extract_prompt || '';
    }
    if (document.getElementById('translatePrompt') && !document.getElementById('translatePrompt').value) {
        document.getElementById('translatePrompt').value = settings.translate_prompt || '';
    }

    const numericBindings = [
        ['extractMaxWorkers', settings.extract_max_workers, 16],
        ['extractBatchSize', settings.extract_batch_size, 5000],
        ['reviewMaxWorkers', settings.review_max_workers, 16],
        ['reviewBatchSize', settings.review_batch_size, 10],
        ['maxWorkers', settings.translate_max_workers, 10],
        ['batchSize', settings.translate_batch_size, 15],
    ];
    numericBindings.forEach(([id, val, fallback]) => {
        const el = document.getElementById(id);
        if (el) {
            const n = parseInt(val, 10);
            el.value = String(Number.isFinite(n) && n >= 1 ? n : fallback);
        }
    });

    const autoTransEl = document.getElementById('epubMergeAutoTranslateTitle');
    if (autoTransEl) {
        autoTransEl.checked = settings.epub_merge_auto_translate_title !== false;
    }
    const stripFontsEl = document.getElementById('epubMergeStripFonts');
    if (stripFontsEl) {
        stripFontsEl.checked = settings.epub_merge_strip_fonts !== false;
    }
    if (typeof syncPostReplaceLanguageUI === 'function') {
        syncPostReplaceLanguageUI(settings.output_language);
    }
}

let _numericSettingSaveTimers = {};
function onNumericSettingChange(key, rawValue, minVal = 1, maxVal = 900, commit = false, fallbackVal = 5) {
    const parsed = parseInt(rawValue, 10);
    if (!Number.isFinite(parsed) || parsed < minVal) {
        return;
    }
    const clamped = Math.max(minVal, Math.min(maxVal, parsed));
    state.settings = { ...(state.settings || {}), [key]: clamped };
    try {
        const guestRaw = localStorage.getItem('ktale_guest_settings');
        const g = guestRaw ? JSON.parse(guestRaw) : {};
        g[key] = clamped;
        localStorage.setItem('ktale_guest_settings', JSON.stringify(g));
    } catch (e) {}

    if (_numericSettingSaveTimers[key]) clearTimeout(_numericSettingSaveTimers[key]);
    _numericSettingSaveTimers[key] = setTimeout(async () => {
        if (!state.authStatus || !state.authStatus.authenticated) return;
        try {
            await apiFetch('/api/settings', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ settings: { [key]: clamped } })
            });
        } catch (e) {}
    }, commit ? 0 : 250);
}

async function loadSettingsFromServer() {
    try {
        const response = await apiFetch('/api/settings');
        if (!response.ok) return;
        const data = await response.json();
        if (data.status === 'success' && data.settings) {
            state.settings = { ...loadSettings(), ...data.settings };
            applySettingsToForm(state.settings);
            if (typeof loadPostReplaceConfig === 'function') {
                loadPostReplaceConfig();
            }
        }
    } catch (e) {
        console.error('Failed to load settings from SQLite:', e);
    }
}

async function saveSettings() {
    const settings = {
        ...loadSettings(),
        extract_api_url: document.getElementById('extractApiUrl').value.trim(),
        extract_api_model: document.getElementById('extractApiModel').value.trim(),
        review_api_url: document.getElementById('reviewApiUrl').value.trim(),
        review_api_model: document.getElementById('reviewApiModel').value.trim(),
        review_prompt: document.getElementById('reviewPrompt')?.value || '',
        novel_background: document.getElementById('novelBackground').value,
        output_language: normalizeOutputLanguage(document.getElementById('outputLanguage').value),
        translate_api_url: document.getElementById('translateApiUrl').value.trim(),
        translate_api_model: document.getElementById('translateApiModel').value.trim(),
        extract_prompt: document.getElementById('extractPrompt')?.value || '',
        translate_prompt: document.getElementById('translatePrompt')?.value || '',
        extract_max_workers: Math.max(1, parseInt(document.getElementById('extractMaxWorkers')?.value, 10) || 5),
        extract_batch_size: Math.max(500, parseInt(document.getElementById('extractBatchSize')?.value, 10) || 5000),
        review_max_workers: Math.max(1, parseInt(document.getElementById('reviewMaxWorkers')?.value, 10) || 5),
        review_batch_size: Math.max(1, parseInt(document.getElementById('reviewBatchSize')?.value, 10) || 10),
        translate_max_workers: Math.max(1, parseInt(document.getElementById('maxWorkers')?.value, 10) || 10),
        translate_batch_size: Math.max(1, parseInt(document.getElementById('batchSize')?.value, 10) || 15),
        ..._collectStageSelectionSettings()
    };

    state.settings = settings;
    if (!state.authStatus.authenticated) {
        const guestSettings = { ...settings };
        delete guestSettings.extract_api_config_id;
        delete guestSettings.review_api_config_id;
        delete guestSettings.translate_api_config_id;
        delete guestSettings.assistant_api_config_id;
        delete guestSettings.extract_prompt_id;
        delete guestSettings.review_prompt_id;
        delete guestSettings.translate_prompt_id;
        localStorage.setItem('ktale_guest_settings', JSON.stringify(guestSettings));
        showToast('訪客偏好設定已保存至本機瀏覽器');
        return;
    }
    try {
        const response = await apiFetch('/api/settings', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ settings })
        });
        const data = await response.json();
        if (data.status === 'success') {
            showToast('偏好設定已保存至後端資料庫');
        } else {
            throw new Error(data.error || '保存失敗');
        }
    } catch (e) {
        showToast('保存失敗: ' + e.message);
    }
}

// ==================== 已保存加密 API 配置 CRUD ====================

async function loadApiConfigs() {
    try {
        const response = await apiFetch('/api/api-configs');
        if (!response.ok) return;
        const data = await response.json();
        if (data.status === 'success') {
            state.apiConfigs = data.configs || [];
            state.authStatus.has_saved_api_config = state.apiConfigs.some(c => c.has_api_key);
            renderApiConfigs();
            if (!state.isRestoringWorkspace) {
                populateApiConfigSelectors();
                updateKeyStatusBadge();
            }
            updateUI();
        }
    } catch (e) {
        console.error('Failed to load API configs:', e);
    }
}

function renderApiConfigs() {
    const container = document.getElementById('savedApiConfigsList');
    if (!container) return;

    if (!state.apiConfigs.length) {
        container.innerHTML = '<div style="font-size:13px;color:var(--text-muted);line-height:1.5;">尚未保存加密配置 — 點擊上方「＋ 新增加密配置」，或在下方任一階段輸入金鑰後點「儲存至我的配置」即可加密保存（後端 Fernet 加密，介面僅顯示末四碼）。</div>';
        return;
    }

    container.innerHTML = state.apiConfigs.map(cfg => {
        const safeId = escapeHtml(cfg.id);
        const safeUrl = escapeHtml(cfg.base_url || '');
        const safeModel = escapeHtml(cfg.model_name || '');
        const cachedModels = state.modelCache[_normalizeUrlKey(cfg.base_url)] || [];
        return `
        <div class="saved-config-row" data-config-id="${safeId}">
            <div class="saved-config-main">
                <div class="saved-config-info">
                    <strong>${escapeHtml(cfg.label)}</strong>
                    ${cfg.is_default ? '<span class="badge badge-completed">預設</span>' : ''}
                    ${safeModel ? `<span class="saved-config-meta" title="模型">${safeModel}</span>` : ''}
                    ${safeUrl ? `<span class="saved-config-meta" title="端點 URL">${safeUrl}</span>` : ''}
                    <span class="mono" style="font-size:12px;color:var(--text-muted);">${escapeHtml(cfg.masked_key || '無金鑰')}</span>
                </div>
                <div class="saved-config-actions">
                    <button type="button" class="btn btn-primary btn-sm" onclick="applySavedConfigToAllStages('${safeId}')">套用全部</button>
                    <button type="button" class="btn btn-secondary btn-sm" onclick="toggleSavedConfigInlineForm('${safeId}', 'clone')">同金鑰新增模型</button>
                    <button type="button" class="btn btn-secondary btn-sm" onclick="toggleSavedConfigInlineForm('${safeId}', 'edit')">編輯</button>
                    ${!cfg.is_default ? `<button type="button" class="btn btn-secondary btn-sm" onclick="setDefaultApiConfig('${safeId}')">設為預設</button>` : ''}
                    <button type="button" class="btn btn-danger-outline btn-sm" onclick="deleteApiConfig('${safeId}')">刪除</button>
                </div>
            </div>
            <div class="saved-config-inline-form hidden" id="cloneConfigForm_${safeId}">
                <div style="width:100%;font-size:12px;color:var(--text-muted);">
                    沿用金鑰 <span class="mono">${escapeHtml(cfg.masked_key || '')}</span> 與端點 <span class="mono">${safeUrl}</span>，只需選擇或輸入新模型即可另存為新配置：
                </div>
                <input type="text" class="form-input" id="cloneConfigModel_${safeId}" value="${safeModel}" placeholder="輸入新模型 ID（例如 deepseek-reasoner）" oninput="onCloneConfigModelInput('${safeId}')">
                <button type="button" class="btn btn-secondary btn-sm" id="cloneFetchModelsBtn_${safeId}" onclick="fetchModelsForSavedConfig('${safeId}')">取得模型</button>
                <select class="form-select ${cachedModels.length ? '' : 'hidden'}" id="cloneConfigModelSelect_${safeId}" style="max-width:260px;padding:6px 10px;font-size:13px;" onchange="selectCloneConfigModel('${safeId}', this.value)">
                    <option value="">選擇已取得模型...</option>
                    ${cachedModels.map(m => `<option value="${escapeHtml(m.id)}">${escapeHtml(m.id)}</option>`).join('')}
                </select>
                <input type="text" class="form-input" id="cloneConfigLabel_${safeId}" placeholder="新配置名稱（留空自動以模型命名）" oninput="this.dataset.userEdited='1'">
                <button type="button" class="btn btn-primary btn-sm" onclick="submitCloneApiConfig('${safeId}')">儲存為新配置</button>
                <button type="button" class="btn btn-secondary btn-sm" onclick="toggleSavedConfigInlineForm('${safeId}', 'clone', false)">取消</button>
            </div>
            <div class="saved-config-inline-form hidden" id="editConfigForm_${safeId}">
                <input type="text" class="form-input" id="editConfigLabel_${safeId}" value="${escapeHtml(cfg.label)}" placeholder="配置名稱">
                <input type="text" class="form-input" id="editConfigUrl_${safeId}" value="${safeUrl}" placeholder="端點 URL">
                <input type="text" class="form-input" id="editConfigModel_${safeId}" value="${safeModel}" placeholder="模型 ID">
                <input type="password" class="form-input" id="editConfigKey_${safeId}" placeholder="新 API 金鑰（留空保留原金鑰）" autocomplete="off">
                <button type="button" class="btn btn-primary btn-sm" onclick="submitEditApiConfig('${safeId}')">儲存修改</button>
                <button type="button" class="btn btn-secondary btn-sm" onclick="toggleSavedConfigInlineForm('${safeId}', 'edit', false)">取消</button>
            </div>
        </div>
        `;
    }).join('');
}

function toggleNewApiConfigPanel(forceOpen = null) {
    if (!state.authStatus.authenticated) {
        openAuthModal('login', '請先登入以加密儲存 API 配置');
        return;
    }
    const panel = document.getElementById('newApiConfigPanel');
    if (!panel) return;
    const shouldOpen = forceOpen !== null ? forceOpen : panel.classList.contains('hidden');
    panel.classList.toggle('hidden', !shouldOpen);
    if (shouldOpen) {
        const defBox = document.getElementById('newConfigDefault');
        if (defBox) defBox.checked = state.apiConfigs.length === 0;
        document.getElementById('newConfigLabel')?.focus();
    }
}

function onNewConfigProviderChange(preset) {
    const urlEl = document.getElementById('newConfigUrl');
    if (!urlEl) return;
    if (PROVIDER_PRESETS[preset]) {
        urlEl.value = PROVIDER_PRESETS[preset];
    } else {
        const currentNorm = _normalizeUrlKey(urlEl.value).toLowerCase();
        const isKnownPreset = Object.values(PROVIDER_PRESETS).some(u => u.toLowerCase() === currentNorm);
        if (isKnownPreset) urlEl.value = '';
        urlEl.focus();
    }
}

async function createNewApiConfigFromPanel() {
    if (!state.authStatus.authenticated) {
        openAuthModal('login', '請先登入以加密儲存 API 配置');
        return;
    }
    const provider = document.getElementById('newConfigProvider')?.value || 'deepseek';
    const baseUrl = _normalizeUrlKey(document.getElementById('newConfigUrl')?.value) || 'https://api.deepseek.com';
    const modelName = document.getElementById('newConfigModel')?.value.trim() || 'deepseek-chat';
    const rawKey = document.getElementById('newConfigKey')?.value.trim() || '';
    const label = document.getElementById('newConfigLabel')?.value.trim() || `${provider} - ${modelName}`;
    const isDefault = Boolean(document.getElementById('newConfigDefault')?.checked);

    if (!rawKey) {
        showToast('請輸入 API 金鑰');
        document.getElementById('newConfigKey')?.focus();
        return;
    }

    try {
        const response = await apiFetch('/api/api-configs', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                label,
                provider: _detectProviderPreset(baseUrl) !== 'custom' ? _detectProviderPreset(baseUrl) : provider,
                base_url: baseUrl,
                model_name: modelName,
                api_key: rawKey,
                is_default: isDefault
            })
        });
        const data = await response.json();
        if (!response.ok || data.status !== 'success') {
            throw new Error(data.error || '建立失敗');
        }
        const keyEl = document.getElementById('newConfigKey');
        const labelEl = document.getElementById('newConfigLabel');
        if (keyEl) keyEl.value = '';
        if (labelEl) labelEl.value = '';
        toggleNewApiConfigPanel(false);
        await loadApiConfigs();
        showToast(`已加密保存「${data.config?.label || label}」`);
    } catch (e) {
        showToast('建立失敗: ' + e.message);
    }
}

function toggleSavedConfigInlineForm(configId, mode, forceOpen = null) {
    const cloneForm = document.getElementById(`cloneConfigForm_${configId}`);
    const editForm = document.getElementById(`editConfigForm_${configId}`);
    const targetForm = mode === 'clone' ? cloneForm : editForm;
    const otherForm = mode === 'clone' ? editForm : cloneForm;
    if (!targetForm) return;
    if (otherForm) otherForm.classList.add('hidden');
    const shouldOpen = forceOpen !== null ? forceOpen : targetForm.classList.contains('hidden');
    targetForm.classList.toggle('hidden', !shouldOpen);
    if (shouldOpen) {
        if (mode === 'clone') {
            const cfg = state.apiConfigs.find(c => c.id === configId);
            const labelEl = document.getElementById(`cloneConfigLabel_${configId}`);
            if (labelEl && cfg && !labelEl.value.trim()) {
                labelEl.placeholder = `${cfg.provider || 'custom'} - 新模型名稱`;
            }
            document.getElementById(`cloneConfigModel_${configId}`)?.focus();
        } else {
            document.getElementById(`editConfigModel_${configId}`)?.focus();
        }
    }
}

function onCloneConfigModelInput(configId) {
    const cfg = state.apiConfigs.find(c => c.id === configId);
    const model = document.getElementById(`cloneConfigModel_${configId}`)?.value.trim() || '';
    const labelEl = document.getElementById(`cloneConfigLabel_${configId}`);
    if (labelEl && cfg && !labelEl.dataset.userEdited) {
        labelEl.value = model ? `${cfg.provider || 'custom'} - ${model}` : '';
    }
}

function selectCloneConfigModel(configId, modelId) {
    if (!modelId) return;
    const modelInput = document.getElementById(`cloneConfigModel_${configId}`);
    if (modelInput) modelInput.value = modelId;
    onCloneConfigModelInput(configId);
}

async function fetchModelsForSavedConfig(configId) {
    const cfg = state.apiConfigs.find(c => c.id === configId);
    if (!cfg) return;
    const btn = document.getElementById(`cloneFetchModelsBtn_${configId}`);
    const selectEl = document.getElementById(`cloneConfigModelSelect_${configId}`);
    const baseUrl = _normalizeUrlKey(cfg.base_url);
    if (btn) {
        btn.disabled = true;
        btn.textContent = '取得中...';
    }
    try {
        const response = await apiFetch('/api/models/list', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ base_url: baseUrl, api_config_id: cfg.id })
        });
        const data = await response.json();
        if (!response.ok || data.status !== 'success') {
            throw new Error(data.error || `取得失敗 (${response.status})`);
        }
        const models = data.models || [];
        const resolvedBase = _normalizeUrlKey(data.base_url || baseUrl);
        state.modelCache[resolvedBase] = models;
        if (resolvedBase !== baseUrl) state.modelCache[baseUrl] = models;
        if (selectEl) {
            selectEl.innerHTML = '<option value="">選擇已取得模型...</option>' +
                models.map(m => `<option value="${escapeHtml(m.id)}">${escapeHtml(m.id)}</option>`).join('');
            selectEl.classList.remove('hidden');
        }
        showToast(`已載入 ${models.length} 個可用模型`);
    } catch (e) {
        showToast('取得模型失敗: ' + e.message);
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = '取得模型';
        }
    }
}

async function submitCloneApiConfig(configId) {
    const cfg = state.apiConfigs.find(c => c.id === configId);
    if (!cfg) return;
    const modelName = document.getElementById(`cloneConfigModel_${configId}`)?.value.trim() || '';
    if (!modelName) {
        showToast('請輸入或選擇新模型 ID');
        document.getElementById(`cloneConfigModel_${configId}`)?.focus();
        return;
    }
    const rawLabel = document.getElementById(`cloneConfigLabel_${configId}`)?.value.trim() || '';
    const label = rawLabel || `${cfg.provider || 'custom'} - ${modelName}`;
    try {
        const response = await apiFetch('/api/api-configs', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                source_config_id: cfg.id,
                label,
                provider: cfg.provider,
                base_url: cfg.base_url,
                model_name: modelName,
                is_default: false
            })
        });
        const data = await response.json();
        if (!response.ok || data.status !== 'success') {
            throw new Error(data.error || '儲存失敗');
        }
        await loadApiConfigs();
        showToast(`已沿用金鑰並新增配置「${data.config?.label || label}」`);
    } catch (e) {
        showToast('新增配置失敗: ' + e.message);
    }
}

async function submitEditApiConfig(configId) {
    const label = document.getElementById(`editConfigLabel_${configId}`)?.value.trim() || '';
    const baseUrl = _normalizeUrlKey(document.getElementById(`editConfigUrl_${configId}`)?.value);
    const modelName = document.getElementById(`editConfigModel_${configId}`)?.value.trim() || '';
    const newKey = document.getElementById(`editConfigKey_${configId}`)?.value.trim() || '';
    if (!label) {
        showToast('請輸入配置名稱');
        return;
    }
    if (!baseUrl) {
        showToast('請輸入端點 URL');
        return;
    }
    const payload = {
        label,
        provider: _detectProviderPreset(baseUrl),
        base_url: baseUrl,
        model_name: modelName || 'deepseek-chat'
    };
    if (newKey) payload.api_key = newKey;
    try {
        const response = await apiFetch(`/api/api-configs/${encodeURIComponent(configId)}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        const data = await response.json();
        if (!response.ok || data.status !== 'success') {
            throw new Error(data.error || '更新失敗');
        }
        await loadApiConfigs();
        ['extract', 'review', 'translate'].forEach(stage => {
            const sel = document.getElementById(`${stage}SettingsApiConfigSelect`)?.value;
            if (sel === configId) _syncStageProfileSelection(stage, configId);
        });
        showToast(`已更新配置「${label}」`);
    } catch (e) {
        showToast('更新失敗: ' + e.message);
    }
}

function switchSettingsStageTab(tab) {
    const valid = ['extract', 'review', 'translate', 'all'].includes(tab) ? tab : 'extract';
    state.settingsStageTab = valid;
    document.querySelectorAll('#settingsStageTabs .settings-stage-tab').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.stageTab === valid);
    });
    document.querySelectorAll('#apiEndpointsAndModelsCard .stage-provider-card[data-settings-stage]').forEach(card => {
        const st = card.dataset.settingsStage;
        const visible = valid === 'all' || st === valid;
        card.classList.toggle('stage-tab-hidden', !visible);
    });
}

function updateSettingsStageTabPills() {
    ['extract', 'review', 'translate'].forEach(stage => {
        const pill = document.getElementById(`${stage}TabModelPill`);
        if (!pill) return;
        const model = document.getElementById(`${stage}ApiModel`)?.value.trim() || '';
        const cfgId = document.getElementById(`${stage}SettingsApiConfigSelect`)?.value || document.getElementById(`${stage}ApiConfigSelect`)?.value || '';
        const inlineKey = typeof getStageSessionKey === 'function' ? getStageSessionKey(stage) : '';
        const prefix = (!inlineKey && cfgId) ? '' : (inlineKey ? '手動 · ' : '');
        pill.textContent = model ? `${prefix}${model}` : '';
    });
}

function applySavedConfigToAllStages(configId) {
    const cfg = state.apiConfigs.find(c => c.id === configId);
    if (!cfg) return;
    ['extract', 'review', 'translate'].forEach(stage => {
        const keyInput = document.getElementById(`${stage}ApiKey`);
        if (keyInput) keyInput.value = '';
        setStageSessionKey(stage, '');
        _syncStageProfileSelection(stage, configId);
        updateStageKeyNote(stage);
        clearStageTestStatus(stage);
    });
    updateKeyStatusBadge();
    updateUI();
    schedulePersistStageSelections();
    showToast(`已套用「${cfg.label}」至全部階段`);
}

function populateApiConfigSelectors(preferSettings = false) {
    const stagePairs = [
        ['extract', 'extractApiConfigSelect', 'extractSettingsApiConfigSelect'],
        ['review', 'reviewApiConfigSelect', 'reviewSettingsApiConfigSelect'],
        ['translate', 'translateApiConfigSelect', 'translateSettingsApiConfigSelect']
    ];
    const defaultCfg = state.apiConfigs.find(c => c.is_default) || state.apiConfigs[0];
    const isAuth = Boolean(state.authStatus.authenticated);
    const hasConfigs = isAuth && state.apiConfigs.length > 0;
    const prevRestore = state.isRestoringWorkspace;
    state.isRestoringWorkspace = true;

    try {
        stagePairs.forEach(([stage, pageSelectId, settingsSelectId]) => {
            const cfgLabel = document.getElementById(`${stage}ConfigLabel`);
            if (cfgLabel) cfgLabel.classList.toggle('hidden', !hasConfigs);

            const settingKey = `${stage}_api_config_id`;
            const hasSavedKey = Object.prototype.hasOwnProperty.call(state.settings || {}, settingKey);
            const savedSettingId = hasSavedKey ? (state.settings[settingKey] || '') : undefined;

            let boundId = '';
            [pageSelectId, settingsSelectId].forEach((selectId, idx) => {
                const el = document.getElementById(selectId);
                if (!el) return;
                const prev = el.value;
                if (idx === 1) {
                    el.classList.toggle('hidden', !hasConfigs);
                }
                const defaultLabel = idx === 1
                    ? '手動輸入'
                    : '預設（自動選用預設配置 / 行內金鑰 / 伺服器）';
                el.innerHTML = `<option value="">${defaultLabel}</option>` +
                    state.apiConfigs.map(cfg => (
                        `<option value="${escapeHtml(cfg.id)}">${escapeHtml(cfg.label)} (${escapeHtml(cfg.masked_key)})</option>`
                    )).join('');

                if (idx === 0) {
                    if (preferSettings) {
                        if (savedSettingId && state.apiConfigs.some(c => c.id === savedSettingId) && !getStageSessionKey(stage)) {
                            boundId = savedSettingId;
                        } else if (hasSavedKey && savedSettingId === '') {
                            boundId = '';
                        } else if (defaultCfg && !getStageSessionKey(stage)) {
                            boundId = defaultCfg.id;
                        }
                    } else if (prev && state.apiConfigs.some(c => c.id === prev)) {
                        boundId = prev;
                    } else if (savedSettingId && state.apiConfigs.some(c => c.id === savedSettingId) && !getStageSessionKey(stage)) {
                        boundId = savedSettingId;
                    } else if (hasSavedKey && savedSettingId === '' && (!prev || !state.apiConfigs.some(c => c.id === prev))) {
                        boundId = '';
                    } else if (defaultCfg && !getStageSessionKey(stage)) {
                        boundId = defaultCfg.id;
                    }
                }
                el.value = boundId;
            });

            if (boundId) {
                _syncStageProfileSelection(stage, boundId);
            } else {
                updateStageKeyNote(stage);
            }
        });
        updateKeyStatusBadge();
        updateSettingsStageTabPills();
        if (typeof renderAssistantApiSelector === 'function') {
            renderAssistantApiSelector(preferSettings);
        }
    } finally {
        state.isRestoringWorkspace = prevRestore;
    }
}

// ==================== 服務商預設與模型探索 ====================

const PROVIDER_PRESETS = {
    deepseek: 'https://api.deepseek.com',
    openrouter: 'https://openrouter.ai/api/v1',
    deepinfra: 'https://api.deepinfra.com/v1/openai'
};

function _normalizeUrlKey(url) {
    return String(url || '').trim().replace(/\/+$/, '');
}

function _detectProviderPreset(url) {
    const normalized = _normalizeUrlKey(url).toLowerCase();
    for (const [key, presetUrl] of Object.entries(PROVIDER_PRESETS)) {
        if (normalized === presetUrl.toLowerCase()) return key;
    }
    return 'custom';
}

function _getModelTargetMeta(target) {
    const map = {
        extract: {
            presetId: 'extractProviderPreset',
            urlId: 'extractApiUrl',
            modelId: 'extractApiModel',
            searchId: 'extractModelSearch',
            selectId: 'extractModelSelect',
            pickerId: 'extractModelPicker',
            statusId: 'extractModelStatus',
            role: 'extract',
            apiConfigSelectId: 'extractApiConfigSelect'
        },
        review: {
            presetId: 'reviewProviderPreset',
            urlId: 'reviewApiUrl',
            modelId: 'reviewApiModel',
            searchId: 'reviewModelSearch',
            selectId: 'reviewModelSelect',
            pickerId: 'reviewModelPicker',
            statusId: 'reviewModelStatus',
            role: 'review',
            apiConfigSelectId: 'reviewApiConfigSelect'
        },
        translate: {
            presetId: 'translateProviderPreset',
            urlId: 'translateApiUrl',
            modelId: 'translateApiModel',
            searchId: 'translateModelSearch',
            selectId: 'translateModelSelect',
            pickerId: 'translateModelPicker',
            statusId: 'translateModelStatus',
            role: 'translate',
            apiConfigSelectId: 'translateApiConfigSelect'
        }
    };
    return map[target];
}

function _setModelStatus(target, text, isError = false) {
    const meta = _getModelTargetMeta(target);
    const el = meta ? document.getElementById(meta.statusId) : null;
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('error', Boolean(isError));
}

function _applyModelCacheForTarget(target) {
    const meta = _getModelTargetMeta(target);
    if (!meta) return;
    const url = _normalizeUrlKey(document.getElementById(meta.urlId)?.value);
    const picker = document.getElementById(meta.pickerId);
    const cached = url ? state.modelCache[url] : null;
    if (cached && cached.length > 0) {
        picker?.classList.remove('hidden');
        filterModelDropdown(target);
        _setModelStatus(target, `已載入 ${cached.length} 個模型（工作階段快取）`, false);
    } else {
        picker?.classList.add('hidden');
        _setModelStatus(target, '', false);
    }
}

function onProviderPresetChange(target) {
    const meta = _getModelTargetMeta(target);
    if (!meta) return;
    const preset = document.getElementById(meta.presetId)?.value || 'custom';
    const urlInput = document.getElementById(meta.urlId);
    if (!urlInput) return;

    if (PROVIDER_PRESETS[preset]) {
        urlInput.value = PROVIDER_PRESETS[preset];
    } else {
        const currentNorm = _normalizeUrlKey(urlInput.value).toLowerCase();
        const isKnownPreset = Object.values(PROVIDER_PRESETS).some(u => u.toLowerCase() === currentNorm);
        if (isKnownPreset) {
            urlInput.value = '';
        }
        urlInput.focus();
    }
    _applyModelCacheForTarget(target);
    clearStageTestStatus(target);
}

function onStageUrlInput(target) {
    const meta = _getModelTargetMeta(target);
    if (!meta) return;
    const urlVal = document.getElementById(meta.urlId)?.value || '';
    const presetEl = document.getElementById(meta.presetId);
    if (presetEl) {
        presetEl.value = _detectProviderPreset(urlVal);
    }
    _applyModelCacheForTarget(target);
    clearStageTestStatus(target);
}

function _syncStageProfileSelection(stage, configId) {
    const pageEl = document.getElementById(`${stage}ApiConfigSelect`);
    const settingsEl = document.getElementById(`${stage}SettingsApiConfigSelect`);
    if (pageEl && pageEl.value !== configId) pageEl.value = configId;
    if (settingsEl && settingsEl.value !== configId) settingsEl.value = configId;

    if (!configId) {
        updateStageKeyNote(stage);
        clearStageTestStatus(stage);
        updateKeyStatusBadge();
        return;
    }
    const cfg = state.apiConfigs.find(c => c.id === configId);
    if (!cfg) return;
    const meta = _getModelTargetMeta(stage);
    if (!meta) return;
    const urlEl = document.getElementById(meta.urlId);
    const modelEl = document.getElementById(meta.modelId);
    if (urlEl && cfg.base_url) urlEl.value = cfg.base_url;
    if (modelEl && cfg.model_name) modelEl.value = cfg.model_name;
    onStageUrlInput(stage);
    updateStageKeyNote(stage);
    updateKeyStatusBadge();
    updateSettingsStageTabPills();
}

function onStageApiConfigChange(stage, configId) {
    _syncStageProfileSelection(stage, configId);
    updateStageKeyNote(stage);
    schedulePersistStageSelections();
    if (typeof _updateAssistantApiBadge === 'function') {
        _updateAssistantApiBadge();
    }
}

function onSettingsStageApiConfigChange(stage, configId) {
    _syncStageProfileSelection(stage, configId);
    updateStageKeyNote(stage);
    schedulePersistStageSelections();
    if (typeof _updateAssistantApiBadge === 'function') {
        _updateAssistantApiBadge();
    }
}

async function fetchModelsForTarget(target) {
    const meta = _getModelTargetMeta(target);
    if (!meta) return;

    const baseUrl = _normalizeUrlKey(document.getElementById(meta.urlId)?.value);
    if (!baseUrl) {
        _setModelStatus(target, '請先輸入 API 端點 URL', true);
        return;
    }

    const inlineKey = getStageSessionKey(meta.role);
    const apiConfigId = inlineKey ? '' : (document.getElementById(meta.apiConfigSelectId)?.value.trim() || '');

    _setModelStatus(target, '正在取得可用模型列表...', false);

    try {
        const headers = { 'Content-Type': 'application/json' };
        if (inlineKey) {
            headers['X-User-API-Key'] = typeof _encodeApiKeysForHeader === 'function'
                ? _encodeApiKeysForHeader(inlineKey)
                : inlineKey;
        }
        const fetchOpts = {
            method: 'POST',
            headers,
            body: JSON.stringify({
                base_url: baseUrl,
                api_config_id: apiConfigId || undefined
            })
        };
        if (!inlineKey && !apiConfigId) {
            fetchOpts.byokRole = meta.role;
        }

        const response = await apiFetch('/api/models/list', fetchOpts);
        const data = await response.json();
        if (!response.ok || data.status !== 'success') {
            throw new Error(data.error || `取得失敗 (${response.status})`);
        }

        const models = data.models || [];
        const resolvedBase = _normalizeUrlKey(data.base_url || baseUrl);
        state.modelCache[resolvedBase] = models;
        if (resolvedBase !== baseUrl) {
            state.modelCache[baseUrl] = models;
        }

        document.getElementById(meta.pickerId)?.classList.remove('hidden');
        const searchEl = document.getElementById(meta.searchId);
        if (searchEl) searchEl.value = '';
        filterModelDropdown(target);
        _setModelStatus(target, `已載入 ${models.length} 個模型`, false);
    } catch (e) {
        _setModelStatus(target, e.message || '無法取得模型列表', true);
    }
}

function filterModelDropdown(target) {
    const meta = _getModelTargetMeta(target);
    if (!meta) return;
    const url = _normalizeUrlKey(document.getElementById(meta.urlId)?.value);
    const models = state.modelCache[url] || [];
    const query = (document.getElementById(meta.searchId)?.value || '').trim().toLowerCase();
    const selectEl = document.getElementById(meta.selectId);
    const modelInput = document.getElementById(meta.modelId);
    if (!selectEl) return;

    const filtered = query
        ? models.filter(m => m.id.toLowerCase().includes(query) || (m.name || '').toLowerCase().includes(query))
        : models;

    if (filtered.length === 0) {
        selectEl.innerHTML = '<option value="">（無符合關鍵字的模型，可直接手動輸入模型 ID）</option>';
        return;
    }

    const currentVal = modelInput ? modelInput.value.trim() : '';
    selectEl.innerHTML = '<option value="">— 請從列表選擇模型 —</option>' +
        filtered.map(m => {
            const ctxText = m.context_length ? ` (${Math.round(m.context_length / 1000)}K)` : '';
            const labelText = (m.name && m.name !== m.id) ? `${m.id} — ${m.name}${ctxText}` : `${m.id}${ctxText}`;
            const selected = m.id === currentVal ? ' selected' : '';
            return `<option value="${escapeHtml(m.id)}"${selected}>${escapeHtml(labelText)}</option>`;
        }).join('');
}

function selectRetrievedModel(target) {
    const meta = _getModelTargetMeta(target);
    if (!meta) return;
    const selectEl = document.getElementById(meta.selectId);
    const modelEl = document.getElementById(meta.modelId);
    if (selectEl && modelEl && selectEl.value) {
        modelEl.value = selectEl.value;
    }
    clearStageTestStatus(target);
}

async function setDefaultApiConfig(configId) {
    try {
        const response = await apiFetch(`/api/api-configs/${encodeURIComponent(configId)}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ is_default: true })
        });
        const data = await response.json();
        if (data.status === 'success') {
            await loadApiConfigs();
            showToast('已更新預設 API 配置');
        }
    } catch (e) {
        showToast('設定失敗: ' + e.message);
    }
}

async function deleteApiConfig(configId) {
    if (!confirm('確定刪除此 API 配置？')) return;
    try {
        const response = await apiFetch(`/api/api-configs/${encodeURIComponent(configId)}`, {
            method: 'DELETE'
        });
        const data = await response.json();
        if (data.status === 'success') {
            ['extract', 'review', 'translate'].forEach(stage => {
                const key = `${stage}_api_config_id`;
                if (state.settings[key] === configId) {
                    delete state.settings[key];
                }
                const pageEl = document.getElementById(`${stage}ApiConfigSelect`);
                const settingsEl = document.getElementById(`${stage}SettingsApiConfigSelect`);
                if (pageEl && pageEl.value === configId) pageEl.value = '';
                if (settingsEl && settingsEl.value === configId) settingsEl.value = '';
            });
            await loadApiConfigs();
            schedulePersistStageSelections();
            showToast('API 配置已刪除');
        }
    } catch (e) {
        showToast('刪除失敗: ' + e.message);
    }
}

// ==================== 提示詞庫 CRUD ====================

async function loadPrompts() {
    if (!state.authStatus.authenticated) {
        loadGuestWorkspaceData();
        return;
    }
    try {
        const response = await apiFetch('/api/prompts');
        if (!response.ok) return;
        const data = await response.json();
        if (data.status === 'success') {
            state.prompts = data.prompts || [];
            renderPrompts();
            if (!state.isRestoringWorkspace) {
                populatePromptSelectors();
            }
        }
    } catch (e) {
        console.error('Failed to load prompts:', e);
    }
}

function _promptCategoryLabel(cat) {
    return ({ translation: '翻譯', glossary: '術語', quality: '校對' })[cat] || cat;
}

const _BUILTIN_PROMPT_PRESETS = [
    {
        key: 'extract',
        category: 'glossary',
        title: '術語提取預設',
        desc: '世界觀實體、角色姓名性別與繁體中文書面語命名規範'
    },
    {
        key: 'review',
        category: 'quality',
        title: '術語校對預設',
        desc: '人名與組織一致性、外來語還原與香港讀者本地化規範'
    },
    {
        key: 'translate',
        category: 'translation',
        title: '正文翻譯預設',
        desc: '現代文學繁體中文書面語、零主語視角與敬稱細節準則'
    }
];

function getBuiltinPromptText(categoryOrStage) {
    const dp = window.DEFAULT_PROMPTS || {};
    const map = {
        extract: dp.extract || '',
        glossary: dp.extract || '',
        review: dp.review || '',
        quality: dp.review || '',
        translate: dp.translate || '',
        translation: dp.translate || ''
    };
    return map[categoryOrStage] || dp.translate || '';
}

function getPromptUnifiedContent(promptObj) {
    if (!promptObj) return '';
    if (typeof promptObj.content === 'string') return promptObj.content;
    const sys = (promptObj.system_prompt || '').trim();
    const usr = (promptObj.user_prompt || '').trim();
    if (sys && usr) return `${sys}\n\n${usr}`;
    return promptObj.user_prompt || promptObj.system_prompt || '';
}

function renderBuiltinPrompts() {
    const container = document.getElementById('builtinPromptsList');
    if (!container) return;
    container.innerHTML = _BUILTIN_PROMPT_PRESETS.map(preset => {
        const text = getBuiltinPromptText(preset.key);
        const preview = text.slice(0, 140) + (text.length > 140 ? '…' : '');
        return `
            <div class="builtin-prompt-item">
                <div class="file-item-info" style="min-width:220px;">
                    <div class="file-item-name">
                        ${escapeHtml(preset.title)}
                        <span class="badge" style="margin-left:6px;">${_promptCategoryLabel(preset.category)}</span>
                    </div>
                    <div style="font-size:12px;color:var(--text-muted);margin-top:2px;">${escapeHtml(preset.desc)}</div>
                    <div class="builtin-prompt-preview">${escapeHtml(preview)}</div>
                </div>
                <button type="button" class="btn btn-secondary btn-sm" onclick="copyBuiltinPromptToEditor('${escapeHtml(preset.key)}')">複製並編輯</button>
            </div>
        `;
    }).join('');
}

function loadDefaultTemplateIntoPromptForm() {
    const category = document.getElementById('promptFormCategory')?.value || 'translation';
    const contentEl = document.getElementById('promptFormContent');
    if (!contentEl) return;
    contentEl.value = getBuiltinPromptText(category);
    contentEl.focus();
    showToast(`已載入「${_promptCategoryLabel(category)}」預設範本`);
}

function copyBuiltinPromptToEditor(presetKey) {
    const preset = _BUILTIN_PROMPT_PRESETS.find(p => p.key === presetKey);
    if (!preset) return;
    const editingEl = document.getElementById('editingPromptId');
    const nameEl = document.getElementById('promptFormName');
    const catEl = document.getElementById('promptFormCategory');
    const contentEl = document.getElementById('promptFormContent');
    const defEl = document.getElementById('promptFormDefault');
    if (editingEl) editingEl.value = '';
    if (nameEl) nameEl.value = `自訂 · ${preset.title}`;
    if (catEl) catEl.value = preset.category;
    if (contentEl) contentEl.value = getBuiltinPromptText(preset.key);
    if (defEl) defEl.checked = false;
    const editorCard = document.getElementById('promptEditorCard');
    if (editorCard && typeof editorCard.scrollIntoView === 'function') {
        editorCard.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
    if (contentEl) contentEl.focus();
    showToast(`已複製「${preset.title}」至編輯區`);
}

function applyStagePromptOverride(stage, value, toastMsg) {
    const textareaEl = document.getElementById(`${stage}Prompt`);
    const selectEl = document.getElementById(`${stage}PromptSelect`);
    if (selectEl) {
        selectEl.value = '';
    }
    if (textareaEl) {
        textareaEl.value = value;
    }
    state.settings = {
        ...state.settings,
        [`${stage}_prompt`]: value,
        [`${stage}_prompt_id`]: ''
    };
    schedulePersistStageSelections();
    if (toastMsg) {
        showToast(toastMsg);
    }
}

function renderPrompts() {
    renderBuiltinPrompts();
    const container = document.getElementById('savedPromptsList');
    if (!container) return;

    if (!state.prompts.length) {
        container.innerHTML = '<div style="font-size:13px;color:var(--text-muted);">尚未建立自訂提示詞，系統將使用預設提示詞。</div>';
        return;
    }

    container.innerHTML = state.prompts.map(p => `
        <div class="file-item" style="flex-wrap:wrap;align-items:flex-start;">
            <div class="file-item-info">
                <div class="file-item-name">
                    ${escapeHtml(p.name)}
                    <span class="badge" style="margin-left:6px;">${_promptCategoryLabel(p.category)}</span>
                    ${p.is_default ? '<span class="badge badge-completed" style="margin-left:6px;">預設</span>' : ''}
                </div>
                <div class="file-item-size" style="white-space:normal;margin-top:4px;">
                    ${escapeHtml(getPromptUnifiedContent(p).slice(0, 100))}
                </div>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
                ${!p.is_default ? `<button class="btn btn-secondary btn-sm" onclick="setDefaultPromptItem('${escapeHtml(p.id)}')">設為預設</button>` : ''}
                <button class="btn btn-secondary btn-sm" onclick="editPrompt('${escapeHtml(p.id)}')">編輯</button>
                <button class="btn btn-danger-outline btn-sm" onclick="deletePrompt('${escapeHtml(p.id)}')">刪除</button>
            </div>
        </div>
    `).join('');
}

function populatePromptSelectors(preferSettings = false) {
    const mapping = [
        { stage: 'extract', selectId: 'extractPromptSelect', textareaId: 'extractPrompt', categories: ['glossary'] },
        { stage: 'review', selectId: 'reviewPromptSelect', textareaId: 'reviewPrompt', categories: ['quality', 'glossary'] },
        { stage: 'translate', selectId: 'translatePromptSelect', textareaId: 'translatePrompt', categories: ['translation'] }
    ];
    const prevRestore = state.isRestoringWorkspace;
    state.isRestoringWorkspace = true;

    try {
        mapping.forEach(({ stage, selectId, textareaId, categories }) => {
            const el = document.getElementById(selectId);
            if (!el) return;
            const filtered = state.prompts
                .filter(p => categories.includes(p.category))
                .sort((a, b) => categories.indexOf(a.category) - categories.indexOf(b.category));
            const prev = el.value;
            const settingKey = `${stage}_prompt_id`;
            const hasSavedKey = Object.prototype.hasOwnProperty.call(state.settings || {}, settingKey);
            const savedSettingId = hasSavedKey ? (state.settings[settingKey] || '') : undefined;

            el.innerHTML = '<option value="">自訂 / 預設提示詞</option>' +
                filtered.map(p => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}${p.is_default ? ' (預設)' : ''}</option>`).join('');

            let nextId = '';
            if (preferSettings) {
                if (savedSettingId && filtered.some(p => p.id === savedSettingId)) {
                    nextId = savedSettingId;
                } else if (hasSavedKey && savedSettingId === '') {
                    nextId = '';
                } else {
                    const def = filtered.find(p => p.is_default);
                    if (def) nextId = def.id;
                }
            } else if (prev && filtered.some(p => p.id === prev)) {
                nextId = prev;
            } else if (savedSettingId && filtered.some(p => p.id === savedSettingId)) {
                nextId = savedSettingId;
            } else if (hasSavedKey && savedSettingId === '' && (!prev || !filtered.some(p => p.id === prev))) {
                nextId = '';
            } else {
                const def = filtered.find(p => p.is_default);
                if (def) nextId = def.id;
            }

            el.value = nextId;
            if (nextId) {
                const promptObj = filtered.find(p => p.id === nextId);
                const textareaEl = document.getElementById(textareaId);
                if (promptObj && textareaEl) {
                    textareaEl.value = getPromptUnifiedContent(promptObj);
                }
            }
        });
    } finally {
        state.isRestoringWorkspace = prevRestore;
    }
}

function applySelectedPrompt(selectId, textareaId) {
    const selectEl = document.getElementById(selectId);
    const textareaEl = document.getElementById(textareaId);
    if (!selectEl || !textareaEl) return;
    const promptObj = state.prompts.find(p => p.id === selectEl.value);
    if (promptObj) {
        textareaEl.value = getPromptUnifiedContent(promptObj);
    }
    schedulePersistStageSelections();
}

function getStagePromptSubmission(stage) {
    const selectEl = document.getElementById(`${stage}PromptSelect`);
    const textareaEl = document.getElementById(`${stage}Prompt`);
    const rawText = textareaEl ? textareaEl.value : '';
    const trimmed = rawText.trim();
    const selId = (selectEl && selectEl.value) ? String(selectEl.value).trim() : '';
    if (selId) {
        const matched = (state.prompts || []).find(p => String(p.id) === selId);
        if (matched && getPromptUnifiedContent(matched).trim() === trimmed) {
            return { prompt_id: selId, custom_prompt: rawText, use_system_default: false };
        }
    }
    if (!trimmed && !selId) {
        return { prompt_id: undefined, custom_prompt: '', use_system_default: true };
    }
    return { prompt_id: undefined, custom_prompt: rawText, use_system_default: false };
}

function resetPromptForm() {
    document.getElementById('editingPromptId').value = '';
    document.getElementById('promptFormName').value = '';
    document.getElementById('promptFormCategory').value = 'translation';
    document.getElementById('promptFormContent').value = '';
    document.getElementById('promptFormDefault').checked = false;
}

function editPrompt(promptId) {
    const p = state.prompts.find(x => x.id === promptId);
    if (!p) return;
    document.getElementById('editingPromptId').value = p.id;
    document.getElementById('promptFormName').value = p.name || '';
    document.getElementById('promptFormCategory').value = p.category || 'translation';
    document.getElementById('promptFormContent').value = getPromptUnifiedContent(p);
    document.getElementById('promptFormDefault').checked = Boolean(p.is_default);
    const editorCard = document.getElementById('promptEditorCard');
    if (editorCard && typeof editorCard.scrollIntoView === 'function') {
        editorCard.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
}

async function savePromptItem() {
    const editingId = document.getElementById('editingPromptId').value.trim();
    const name = document.getElementById('promptFormName').value.trim();
    const category = document.getElementById('promptFormCategory').value;
    const content = document.getElementById('promptFormContent').value;
    const is_default = document.getElementById('promptFormDefault').checked;

    if (!name) {
        showToast('請輸入提示詞名稱');
        return;
    }

    if (!state.authStatus.authenticated) {
        const list = [...state.prompts];
        if (is_default) {
            list.forEach(item => { if (item.category === category) item.is_default = false; });
        }
        if (editingId) {
            const idx = list.findIndex(x => x.id === editingId);
            if (idx >= 0) {
                list[idx] = { ...list[idx], name, category, content, system_prompt: '', user_prompt: content, is_default };
            }
        } else {
            list.push({
                id: 'guest_prm_' + Date.now(),
                name,
                category,
                content,
                system_prompt: '',
                user_prompt: content,
                is_default
            });
        }
        state.prompts = list;
        localStorage.setItem('ktale_guest_prompts', JSON.stringify(list));
        resetPromptForm();
        renderPrompts();
        populatePromptSelectors();
        showToast('提示詞已保存至本機瀏覽器');
        return;
    }

    try {
        const response = await apiFetch(editingId ? `/api/prompts/${encodeURIComponent(editingId)}` : '/api/prompts', {
            method: editingId ? 'PUT' : 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name, category, content, is_default })
        });
        const data = await response.json();
        if (!response.ok || data.status !== 'success') {
            throw new Error(data.error || '保存失敗');
        }
        resetPromptForm();
        await loadPrompts();
        showToast('提示詞已保存');
    } catch (e) {
        showToast('保存失敗: ' + e.message);
    }
}

async function setDefaultPromptItem(promptId) {
    if (!state.authStatus.authenticated) {
        const target = state.prompts.find(p => p.id === promptId);
        if (!target) return;
        state.prompts.forEach(p => {
            if (p.category === target.category) p.is_default = (p.id === promptId);
        });
        localStorage.setItem('ktale_guest_prompts', JSON.stringify(state.prompts));
        renderPrompts();
        populatePromptSelectors();
        showToast('已設為預設提示詞');
        return;
    }
    try {
        const response = await apiFetch(`/api/prompts/${encodeURIComponent(promptId)}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ is_default: true })
        });
        const data = await response.json();
        if (data.status === 'success') {
            await loadPrompts();
            showToast('已設為預設提示詞');
        }
    } catch (e) {
        showToast('設定失敗: ' + e.message);
    }
}

async function deletePrompt(promptId) {
    if (!confirm('確定刪除此提示詞？')) return;
    if (!state.authStatus.authenticated) {
        state.prompts = state.prompts.filter(p => p.id !== promptId);
        localStorage.setItem('ktale_guest_prompts', JSON.stringify(state.prompts));
        renderPrompts();
        populatePromptSelectors();
        showToast('提示詞已刪除');
        return;
    }
    try {
        const response = await apiFetch(`/api/prompts/${encodeURIComponent(promptId)}`, {
            method: 'DELETE'
        });
        const data = await response.json();
        if (data.status === 'success') {
            ['extract', 'review', 'translate'].forEach(stage => {
                const key = `${stage}_prompt_id`;
                if (state.settings[key] === promptId) {
                    delete state.settings[key];
                }
                const el = document.getElementById(`${stage}PromptSelect`);
                if (el && el.value === promptId) el.value = '';
            });
            await loadPrompts();
            schedulePersistStageSelections();
            showToast('提示詞已刪除');
        }
    } catch (e) {
        showToast('刪除失敗: ' + e.message);
    }
}

// ==================== UI 更新 ====================

function updateUI() {
    const hasFiles = state.files.length > 0;
    const hasGlossary = state.glossary.length > 0;

    const btnExtract = document.getElementById('btnExtract');
    if (btnExtract) {
        btnExtract.disabled = !hasFiles || !hasAnyKeyForRole('extract');
    }

    const btnReview = document.getElementById('btnReview');
    if (btnReview) {
        btnReview.disabled = !hasGlossary || !hasAnyKeyForRole('review');
    }

    const btnTranslate = document.getElementById('btnTranslate');
    if (btnTranslate) {
        btnTranslate.disabled = !hasFiles || !hasAnyKeyForRole('translate');
    }
    if (typeof renderTranslateQueue === 'function') {
        renderTranslateQueue();
    }
}

// ==================== Toast ====================

function showToast(message) {
    const toast = document.getElementById('toast');
    toast.textContent = message;
    toast.classList.add('show');

    setTimeout(() => {
        toast.classList.remove('show');
    }, 3000);
}

if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', () => {
        renderBuiltinPrompts();
        ['extract', 'review', 'translate'].forEach(stage => {
            const ta = document.getElementById(`${stage}Prompt`);
            const sel = document.getElementById(`${stage}PromptSelect`);
            if (!ta) return;
            ta.addEventListener('input', () => {
                if (sel && sel.value) {
                    const matched = (state.prompts || []).find(p => String(p.id) === String(sel.value));
                    if (!matched || getPromptUnifiedContent(matched).trim() !== ta.value.trim()) {
                        sel.value = '';
                    }
                }
                schedulePersistStageSelections();
            });
        });
    });
}

