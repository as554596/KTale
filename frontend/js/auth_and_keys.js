// ==================== 安全認證與金鑰輔助 ====================

function _migrateLegacySessionKeys() {
    try {
        const legacy = sessionStorage.getItem(BYOK_STORAGE_KEY);
        if (!legacy) return;
        const parsed = JSON.parse(legacy);
        ['extract', 'review', 'translate'].forEach(stage => {
            if (parsed[stage] && !sessionStorage.getItem(STAGE_KEY_STORAGE[stage])) {
                sessionStorage.setItem(STAGE_KEY_STORAGE[stage], String(parsed[stage]).trim());
            }
        });
        sessionStorage.removeItem(BYOK_STORAGE_KEY);
    } catch (e) {
        // ignore
    }
}

function getStageSessionKey(role) {
    _migrateLegacySessionKeys();
    const storageKey = STAGE_KEY_STORAGE[role];
    if (!storageKey) return '';
    try {
        return (sessionStorage.getItem(storageKey) || '').trim();
    } catch (e) {
        return '';
    }
}

function setStageSessionKey(role, value) {
    const storageKey = STAGE_KEY_STORAGE[role];
    if (!storageKey) return;
    const trimmed = String(value || '').trim();
    try {
        if (trimmed) {
            sessionStorage.setItem(storageKey, trimmed);
        } else {
            sessionStorage.removeItem(storageKey);
        }
    } catch (e) {
        // ignore
    }
}

function _parseApiKeyList(raw) {
    return Array.from(new Set(
        String(raw || '').split(/[\r\n,;]+/).map(s => s.trim()).filter(Boolean)
    ));
}

function _encodeApiKeysForHeader(raw) {
    return _parseApiKeyList(raw).join(',');
}

function getByokKeyForRole(role) {
    return getStageSessionKey(role);
}

function hasAnyKeyForRole(role) {
    if (!state.authStatus.authenticated) {
        // Guest Mode MUST provide X-User-API-Key via sessionStorage
        return Boolean(getStageSessionKey(role));
    }
    const hasSaved = state.apiConfigs.some(c => c.has_api_key) || Boolean(state.authStatus.has_saved_api_config);
    return Boolean(hasSaved || state.authStatus.server_key_configured || getStageSessionKey(role));
}

async function apiFetch(path, options = {}) {
    const headers = new Headers(options.headers || {});
    const byokRole = options.byokRole;
    if (byokRole) {
        const userKey = _encodeApiKeysForHeader(getByokKeyForRole(byokRole));
        if (userKey) {
            headers.set('X-User-API-Key', userKey);
        }
        delete options.byokRole;
    }

    if (window.ktaleFirebase) {
        const token = await window.ktaleFirebase.getIdToken();
        if (token && !headers.has('Authorization')) {
            headers.set('Authorization', `Bearer ${token}`);
        }
    }

    const response = await fetch(`${API_BASE_URL}${path}`, {
        ...options,
        headers,
        credentials: 'include'
    });

    if (response.status === 401 && !path.startsWith('/api/auth/')) {
        state.authStatus.authenticated = false;
        state.authStatus.user = null;
        updateAuthUI();
        openAuthModal('login', '請先登入帳號以存取此雲端功能');
        throw new Error('需要登入帳號 (401)');
    }

    return response;
}

function _setAuthBanner(errorMsg = '', infoMsg = '') {
    const errBox = document.getElementById('authErrorBox');
    const infoBox = document.getElementById('authInfoBox');
    if (errBox) {
        if (errorMsg) {
            errBox.textContent = errorMsg;
            errBox.classList.remove('hidden');
        } else {
            errBox.textContent = '';
            errBox.classList.add('hidden');
        }
    }
    if (infoBox) {
        if (infoMsg) {
            infoBox.textContent = infoMsg;
            infoBox.classList.remove('hidden');
        } else {
            infoBox.textContent = '';
            infoBox.classList.add('hidden');
        }
    }
}

function _friendlyFirebaseError(e) {
    const code = e?.code || '';
    if (code === 'auth/invalid-credential' || code === 'auth/wrong-password' || code === 'auth/user-not-found') {
        return '電子郵件或密碼不正確';
    }
    if (code === 'auth/email-already-in-use') {
        return '此電子郵件已註冊，請直接登入';
    }
    if (code === 'auth/weak-password') {
        return '密碼強度不足，請輸入至少 8 個字元的密碼';
    }
    if (code === 'auth/invalid-email') {
        return '電子郵件格式不正確';
    }
    if (code === 'auth/popup-closed-by-user') {
        return '已取消 Google 登入視窗';
    }
    if (code === 'auth/too-many-requests') {
        return '嘗試次數過多，請稍後再試';
    }
    return e?.message || '驗證失敗，請稍後再試';
}

function openAuthModal(mode = 'login', errorMsg = '') {
    const modal = document.getElementById('authModal');
    const configNotice = document.getElementById('authConfigNotice');
    const googleBtn = document.getElementById('btnGoogleSignIn');
    const loginBtn = document.getElementById('btnLoginSubmit');
    const signupBtn = document.getElementById('btnSignupSubmit');
    const enabled = Boolean(state.authStatus.auth_enabled);

    configNotice?.classList.toggle('hidden', enabled);
    if (googleBtn) googleBtn.disabled = !enabled;
    if (loginBtn) loginBtn.disabled = !enabled;
    if (signupBtn) signupBtn.disabled = !enabled;

    switchAuthTab(mode);
    _setAuthBanner(errorMsg, '');
    if (modal) modal.classList.add('open');
}

function closeAuthModal() {
    const modal = document.getElementById('authModal');
    if (modal) modal.classList.remove('open');
}

function updateAuthUI() {
    const isAuth = Boolean(state.authStatus.authenticated && state.authStatus.user);
    const userBadge = document.getElementById('currentUserBadge');
    const btnSignIn = document.getElementById('btnTopSignIn');
    const btnSignOut = document.getElementById('btnTopSignOut');
    const guestStripNote = document.getElementById('savedConfigsGuestNote');
    const authStripBlock = document.getElementById('savedConfigsAuthBlock');

    if (userBadge) {
        if (isAuth) {
            userBadge.textContent = state.authStatus.user.display_name || state.authStatus.user.username || state.authStatus.user.email;
            userBadge.title = state.authStatus.user.email || '';
            userBadge.className = 'badge badge-completed';
        } else {
            userBadge.textContent = '訪客模式';
            userBadge.title = '使用 Google 或電子郵件登入即可保存專案與加密 API';
            userBadge.className = 'badge';
        }
    }

    btnSignIn?.classList.toggle('hidden', isAuth);
    btnSignOut?.classList.toggle('hidden', !isAuth);
    guestStripNote?.classList.toggle('hidden', isAuth);
    authStripBlock?.classList.toggle('hidden', !isAuth);

    updateKeyStatusBadge();
    renderSavedProjects();
    renderApiConfigs();
    populateApiConfigSelectors();
    updateAllStageKeyNotes();
    updateUI();
}

function switchAuthTab(mode) {
    const loginForm = document.getElementById('loginForm');
    const signupForm = document.getElementById('signupForm');
    const tabIn = document.getElementById('tabSignIn');
    const tabUp = document.getElementById('tabSignUp');
    _setAuthBanner('', '');

    if (mode === 'signup') {
        loginForm.classList.add('hidden');
        signupForm.classList.remove('hidden');
        tabIn.classList.remove('active');
        tabUp.classList.add('active');
    } else {
        signupForm.classList.add('hidden');
        loginForm.classList.remove('hidden');
        tabUp.classList.remove('active');
        tabIn.classList.add('active');
    }
}

async function _completeFirebaseSignIn() {
    await syncUserProfileWithBackend();
    if (state.authStatus.authenticated) {
        closeAuthModal();
        await loadAllUserWorkspaceData();
        updateAuthUI();
    }
}

async function handleGoogleSignIn() {
    const btn = document.getElementById('btnGoogleSignIn');
    _setAuthBanner('', '');
    btn.disabled = true;
    try {
        await window.ktaleFirebase.signInWithGoogle();
        await _completeFirebaseSignIn();
        showToast('已透過 Google 帳號登入');
    } catch (e) {
        _setAuthBanner(_friendlyFirebaseError(e), '');
    } finally {
        btn.disabled = !state.authStatus.auth_enabled;
    }
}

async function handleLoginSubmit(event) {
    event.preventDefault();
    const email = document.getElementById('loginEmail').value.trim();
    const password = document.getElementById('loginPassword').value;
    const btn = document.getElementById('btnLoginSubmit');

    if (!email || !password) {
        _setAuthBanner('請輸入電子郵件與密碼', '');
        return;
    }

    _setAuthBanner('', '');
    btn.disabled = true;
    try {
        await window.ktaleFirebase.signInWithEmail(email, password);
        document.getElementById('loginPassword').value = '';
        await _completeFirebaseSignIn();
        showToast('歡迎回來');
    } catch (e) {
        _setAuthBanner(_friendlyFirebaseError(e), '');
    } finally {
        btn.disabled = !state.authStatus.auth_enabled;
    }
}

async function handleSignupSubmit(event) {
    event.preventDefault();
    const email = document.getElementById('signupEmail').value.trim();
    const username = document.getElementById('signupUsername').value.trim();
    const password = document.getElementById('signupPassword').value;
    const btn = document.getElementById('btnSignupSubmit');

    if (password.length < 8) {
        _setAuthBanner('密碼長度至少需要 8 個字元', '');
        return;
    }

    _setAuthBanner('', '');
    btn.disabled = true;
    try {
        await window.ktaleFirebase.signUpWithEmail(email, password, username);
        document.getElementById('signupPassword').value = '';
        await _completeFirebaseSignIn();
        showToast('帳號建立完成');
    } catch (e) {
        _setAuthBanner(_friendlyFirebaseError(e), '');
    } finally {
        btn.disabled = !state.authStatus.auth_enabled;
    }
}

async function handleForgotPassword() {
    const email = document.getElementById('loginEmail').value.trim();
    if (!email) {
        _setAuthBanner('請先在上方輸入您的電子郵件，再點擊忘記密碼', '');
        return;
    }
    _setAuthBanner('', '');
    try {
        await window.ktaleFirebase.sendPasswordReset(email);
        _setAuthBanner('', `已發送密碼重設信至 ${email}，請檢查您的收件匣。`);
    } catch (e) {
        _setAuthBanner(_friendlyFirebaseError(e), '');
    }
}

async function handleLogout() {
    try {
        await window.ktaleFirebase?.signOutUser();
    } catch (e) {
        // ignore
    }
    state.authStatus.authenticated = false;
    state.authStatus.user = null;
    state.authStatus.has_saved_api_config = false;
    state.projects = [];
    state.apiConfigs = [];
    state.prompts = [];
    state.files = [];
    state.glossary = [];
    state.currentProjectId = null;
    loadGuestWorkspaceData();
    loadStageKeysIntoInputs();
    updateAuthUI();
    showToast('已登出，切換回訪客模式');
}

function loadGuestWorkspaceData() {
    try {
        const rawPrompts = localStorage.getItem('ktale_guest_prompts');
        state.prompts = rawPrompts ? JSON.parse(rawPrompts) : [];
    } catch (e) {
        state.prompts = [];
    }
    try {
        const rawSettings = localStorage.getItem('ktale_guest_settings');
        if (rawSettings) {
            const parsed = JSON.parse(rawSettings);
            delete parsed.extract_api_key;
            delete parsed.review_api_key;
            delete parsed.translate_api_key;
            state.settings = { ...loadSettings(), ...parsed };
            applySettingsToForm(state.settings);
        }
    } catch (e) {
        // ignore
    }
    renderPrompts();
    populatePromptSelectors();
}

async function loadAllUserWorkspaceData() {
    state.isRestoringWorkspace = true;
    try {
        await Promise.all([
            loadSettingsFromServer(),
            loadSavedProjects(),
            loadGlobalGlossary(),
            loadApiConfigs(),
            loadPrompts()
        ]);
        populateApiConfigSelectors(true);
        populatePromptSelectors(true);
        updateAuthUI();
    } finally {
        state.isRestoringWorkspace = false;
    }
}

async function syncUserProfileWithBackend() {
    const token = window.ktaleFirebase ? await window.ktaleFirebase.getIdToken() : null;
    if (!token) {
        state.authStatus.authenticated = false;
        state.authStatus.user = null;
        return false;
    }
    const meResp = await fetch(`${API_BASE_URL}/api/auth/me`, {
        headers: { 'Authorization': `Bearer ${token}` },
        credentials: 'include'
    });
    if (meResp.ok) {
        const data = await meResp.json();
        state.authStatus.authenticated = true;
        state.authStatus.user = data.user;
        state.authStatus.server_key_configured = Boolean(data.server_key_configured);
        state.authStatus.has_saved_api_config = Boolean(data.has_saved_api_config);
        return true;
    }
    state.authStatus.authenticated = false;
    state.authStatus.user = null;
    return false;
}

async function checkAuthStatus() {
    try {
        const [healthResp, cfgResp] = await Promise.all([
            fetch(`${API_BASE_URL}/api/health`, { credentials: 'include' }),
            fetch(`${API_BASE_URL}/api/auth/config`, { credentials: 'include' })
        ]);
        if (healthResp.ok) {
            const healthData = await healthResp.json();
            state.authStatus.server_key_configured = Boolean(healthData.allow_server_key_for_auth_users);
            state.authStatus.auth_enabled = Boolean(healthData.auth_enabled);
        }
        if (cfgResp.ok) {
            const cfgData = await cfgResp.json();
            state.authStatus.auth_enabled = Boolean(cfgData.authEnabled);
            if (window.ktaleFirebase) {
                window.ktaleFirebase.init(cfgData);
                await window.ktaleFirebase.waitUntilReady();
                await syncUserProfileWithBackend();
            }
        }
    } catch (e) {
        console.error('Auth status check failed:', e);
        state.authStatus.authenticated = false;
        state.authStatus.user = null;
    }
    updateAuthUI();
}

function updateKeyStatusBadge() {
    const badge = document.getElementById('keyStatusBadge');
    if (!badge) return;

    const hasInlineAny = Boolean(
        getStageSessionKey('extract') || getStageSessionKey('review') || getStageSessionKey('translate')
    );
    const isAuth = Boolean(state.authStatus.authenticated);
    const boundCfg = isAuth
        ? ['translate', 'extract', 'review']
            .map(s => document.getElementById(`${s}ApiConfigSelect`)?.value || '')
            .map(id => id ? state.apiConfigs.find(c => c.id === id) : null)
            .find(Boolean)
        : null;

    badge.className = 'badge';

    if (isAuth && boundCfg) {
        badge.classList.add('badge-completed');
        badge.textContent = '已套用加密 API 配置';
        return;
    }

    if (hasInlineAny) {
        badge.classList.add('badge-completed');
        badge.textContent = '訪客 BYOK 金鑰已就緒';
        return;
    }

    if (isAuth && state.authStatus.server_key_configured) {
        badge.classList.add('badge-completed');
        badge.textContent = '伺服器金鑰已就緒';
        return;
    }

    badge.classList.add('badge-pending');
    badge.textContent = '請輸入 API 金鑰';
}

function updateStageKeyNote(stage) {
    const noteEl = document.getElementById(`${stage}KeyNote`);
    const saveLink = document.getElementById(`${stage}SaveConfigLink`);
    const keyInput = document.getElementById(`${stage}ApiKey`);
    const isAuth = Boolean(state.authStatus.authenticated);
    if (saveLink) {
        saveLink.classList.toggle('hidden', !isAuth);
    }

    const selectedId = document.getElementById(`${stage}ApiConfigSelect`)?.value || '';
    const selectedCfg = (isAuth && selectedId) ? state.apiConfigs.find(c => c.id === selectedId) : null;
    const inlineKey = getStageSessionKey(stage);
    const keyCount = _parseApiKeyList(inlineKey).length;

    if (inlineKey) {
        if (keyInput) keyInput.placeholder = '貼上 API Key（支援一行一個 Key 自動輪詢）';
        if (noteEl) {
            noteEl.classList.remove('saved-active');
            const poolNote = keyCount > 1 ? `（共 ${keyCount} 把金鑰自動輪詢）` : '';
            noteEl.textContent = selectedCfg
                ? `已輸入工作階段金鑰${poolNote}（僅存於目前分頁 sessionStorage，將暫時覆寫「${selectedCfg.label}」）。`
                : `已載入金鑰${poolNote}，僅暫存於目前分頁 sessionStorage，不會寫入資料庫。`;
        }
        return;
    }

    if (selectedCfg && selectedCfg.masked_key) {
        if (saveLink) saveLink.textContent = '同金鑰另存 / 更新配置';
        if (keyInput) {
            keyInput.placeholder = `已套用已保存金鑰（${selectedCfg.masked_key}），留空即可使用`;
        }
        if (noteEl) {
            noteEl.classList.add('saved-active');
            noteEl.textContent = `已套用加密配置「${selectedCfg.label}」（${selectedCfg.masked_key}），留空即使用已保存金鑰。可直接改模型後點「同金鑰另存 / 更新配置」。`;
        }
        if (typeof updateSettingsStageTabPills === 'function') updateSettingsStageTabPills();
        return;
    }

    if (saveLink) saveLink.textContent = '儲存至我的配置';
    if (keyInput) keyInput.placeholder = '貼上 API Key（例如 sk-...）';
    if (noteEl) {
        noteEl.classList.remove('saved-active');
        noteEl.textContent = '僅暫存於目前分頁 sessionStorage，不會寫入資料庫。';
    }
    if (typeof updateSettingsStageTabPills === 'function') updateSettingsStageTabPills();
}

function updateAllStageKeyNotes() {
    ['extract', 'review', 'translate'].forEach(updateStageKeyNote);
}

function clearStageTestStatus(stage) {
    const el = document.getElementById(`${stage}TestStatus`);
    if (!el) return;
    el.textContent = '';
    el.className = 'stage-test-badge hidden';
}

function onStageModelInput(stage) {
    clearStageTestStatus(stage);
    if (typeof updateSettingsStageTabPills === 'function') {
        updateSettingsStageTabPills();
    }
}

function loadStageKeysIntoInputs() {
    ['extract', 'review', 'translate'].forEach(stage => {
        const input = document.getElementById(`${stage}ApiKey`);
        if (input) {
            input.value = getStageSessionKey(stage);
        }
        updateStageKeyNote(stage);
        clearStageTestStatus(stage);
    });
    updateKeyStatusBadge();
}

function onStageKeyInput(stage) {
    const input = document.getElementById(`${stage}ApiKey`);
    setStageSessionKey(stage, input ? input.value : '');
    clearStageTestStatus(stage);
    updateStageKeyNote(stage);
    updateKeyStatusBadge();
    updateUI();
    if (typeof _updateAssistantApiBadge === 'function') {
        _updateAssistantApiBadge();
    }
}

function toggleStageKeyVisibility(stage, btn) {
    const input = document.getElementById(`${stage}ApiKey`);
    if (!input) return;
    if (input.tagName === 'TEXTAREA') {
        const isHidden = input.classList.contains('api-key-masked');
        input.classList.toggle('api-key-masked', !isHidden);
        if (btn) btn.textContent = isHidden ? '隱藏' : '顯示';
        return;
    }
    const isHidden = input.type === 'password';
    input.type = isHidden ? 'text' : 'password';
    if (btn) btn.textContent = isHidden ? '隱藏' : '顯示';
}

function applyStageKeyToAll(sourceStage) {
    const srcPreset = document.getElementById(`${sourceStage}ProviderPreset`)?.value || '';
    const srcKey = document.getElementById(`${sourceStage}ApiKey`)?.value.trim() || '';
    const srcUrl = document.getElementById(`${sourceStage}ApiUrl`)?.value.trim() || '';
    const srcModel = document.getElementById(`${sourceStage}ApiModel`)?.value.trim() || '';
    const srcSearch = document.getElementById(`${sourceStage}ModelSearch`)?.value || '';
    const srcConfigId = document.getElementById(`${sourceStage}SettingsApiConfigSelect`)?.value
        || document.getElementById(`${sourceStage}ApiConfigSelect`)?.value
        || '';
    const srcUrlNorm = _normalizeUrlKey(srcUrl);

    if (srcUrlNorm && !state.modelCache[srcUrlNorm]) {
        const srcSelect = document.getElementById(`${sourceStage}ModelSelect`);
        if (srcSelect && srcSelect.options.length > 1) {
            state.modelCache[srcUrlNorm] = Array.from(srcSelect.options)
                .filter(opt => opt.value)
                .map(opt => ({ id: opt.value, name: opt.textContent || opt.value, context_length: null }));
        }
    }

    const useSavedCfg = Boolean(!srcKey && srcConfigId && state.authStatus.authenticated);
    ['extract', 'review', 'translate'].forEach(stage => {
        const pageCfg = document.getElementById(`${stage}ApiConfigSelect`);
        const settingsCfg = document.getElementById(`${stage}SettingsApiConfigSelect`);
        if (state.authStatus.authenticated) {
            const targetCfgVal = useSavedCfg ? srcConfigId : '';
            if (pageCfg) pageCfg.value = targetCfgVal;
            if (settingsCfg) settingsCfg.value = targetCfgVal;
        }

        const keyInput = document.getElementById(`${stage}ApiKey`);
        if (keyInput) {
            keyInput.value = useSavedCfg ? '' : srcKey;
            setStageSessionKey(stage, useSavedCfg ? '' : srcKey);
        }

        const presetEl = document.getElementById(`${stage}ProviderPreset`);
        const urlInput = document.getElementById(`${stage}ApiUrl`);
        if (urlInput && srcUrl) {
            urlInput.value = srcUrl;
        }
        if (presetEl && srcPreset) {
            presetEl.value = srcPreset;
        }

        const modelInput = document.getElementById(`${stage}ApiModel`);
        if (modelInput && srcModel) {
            modelInput.value = srcModel;
        }

        const searchEl = document.getElementById(`${stage}ModelSearch`);
        if (searchEl) {
            searchEl.value = srcSearch;
        }

        onStageUrlInput(stage);
        updateStageKeyNote(stage);
        clearStageTestStatus(stage);
    });

    updateKeyStatusBadge();
    if (typeof updateSettingsStageTabPills === 'function') updateSettingsStageTabPills();
    updateUI();
    schedulePersistStageSelections();
    const cfgLabel = useSavedCfg ? (state.apiConfigs.find(c => c.id === srcConfigId)?.label || '') : '';
    showToast(useSavedCfg && cfgLabel
        ? `已將已保存配置「${cfgLabel}」與目前端點/模型套用至全部階段`
        : '已將服務商、端點、金鑰與模型套用至全部階段');
}

function toggleStageSaveBar(stage, forceOpen = null) {
    if (!state.authStatus.authenticated) {
        openAuthModal('login', '請先登入以加密儲存 API 配置');
        return;
    }
    const bar = document.getElementById(`${stage}SaveInlineBar`);
    if (!bar) return;
    const shouldOpen = forceOpen !== null ? forceOpen : bar.classList.contains('hidden');
    if (shouldOpen) {
        const apiKey = document.getElementById(`${stage}ApiKey`)?.value.trim() || '';
        const selectedId = document.getElementById(`${stage}SettingsApiConfigSelect`)?.value
            || document.getElementById(`${stage}ApiConfigSelect`)?.value
            || '';
        const selectedCfg = selectedId ? state.apiConfigs.find(c => c.id === selectedId) : null;
        if (!apiKey && !selectedCfg) {
            showToast('請先輸入 API 金鑰，或先選擇一個已保存加密配置');
            document.getElementById(`${stage}ApiKey`)?.focus();
            return;
        }
        const provider = document.getElementById(`${stage}ProviderPreset`)?.value || 'deepseek';
        const model = document.getElementById(`${stage}ApiModel`)?.value.trim() || 'deepseek-chat';
        const labelInput = document.getElementById(`${stage}SaveLabel`);
        const defCheckbox = document.getElementById(`${stage}SaveDefault`);
        const updateBtn = document.getElementById(`${stage}UpdateExistingBtn`);
        if (labelInput) labelInput.value = `${provider} - ${model}`;
        if (defCheckbox) defCheckbox.checked = state.apiConfigs.length === 0;
        if (updateBtn) updateBtn.classList.toggle('hidden', !selectedCfg);
        bar.classList.remove('hidden');
        labelInput?.focus();
    } else {
        bar.classList.add('hidden');
    }
}

async function submitStageInlineConfig(stage, updateExisting = false) {
    if (!state.authStatus.authenticated) {
        openAuthModal('login', '請先登入以加密儲存 API 配置');
        return;
    }
    const apiKey = document.getElementById(`${stage}ApiKey`)?.value.trim() || '';
    const selectedId = document.getElementById(`${stage}SettingsApiConfigSelect`)?.value
        || document.getElementById(`${stage}ApiConfigSelect`)?.value
        || '';
    const selectedCfg = selectedId ? state.apiConfigs.find(c => c.id === selectedId) : null;
    const baseUrl = _normalizeUrlKey(document.getElementById(`${stage}ApiUrl`)?.value) || 'https://api.deepseek.com';
    const provider = document.getElementById(`${stage}ProviderPreset`)?.value || _detectProviderPreset(baseUrl);
    const modelName = document.getElementById(`${stage}ApiModel`)?.value.trim() || 'deepseek-chat';
    const label = document.getElementById(`${stage}SaveLabel`)?.value.trim() || `${provider} - ${modelName}`;
    const isDefault = Boolean(document.getElementById(`${stage}SaveDefault`)?.checked);

    if (updateExisting && selectedCfg) {
        try {
            const payload = {
                label,
                provider,
                base_url: baseUrl,
                model_name: modelName,
                is_default: isDefault
            };
            if (apiKey) payload.api_key = apiKey;
            const response = await apiFetch(`/api/api-configs/${encodeURIComponent(selectedCfg.id)}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });
            const data = await response.json();
            if (!response.ok || data.status !== 'success') {
                throw new Error(data.error || '更新失敗');
            }
            const keyInput = document.getElementById(`${stage}ApiKey`);
            if (keyInput) keyInput.value = '';
            setStageSessionKey(stage, '');
            toggleStageSaveBar(stage, false);
            await loadApiConfigs();
            _syncStageProfileSelection(stage, selectedCfg.id);
            updateStageKeyNote(stage);
            updateKeyStatusBadge();
            updateUI();
            schedulePersistStageSelections();
            showToast(`已更新配置「${label}」`);
        } catch (e) {
            showToast('更新失敗: ' + e.message);
        }
        return;
    }

    if (!apiKey && !selectedCfg) {
        showToast('請先在該階段輸入 API 金鑰，或先選擇一個已保存配置');
        return;
    }

    try {
        const payload = {
            label,
            provider,
            base_url: baseUrl,
            model_name: modelName,
            is_default: isDefault
        };
        if (apiKey) {
            payload.api_key = apiKey;
        } else if (selectedCfg) {
            payload.source_config_id = selectedCfg.id;
        }
        const response = await apiFetch('/api/api-configs', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        const data = await response.json();
        if (!response.ok || data.status !== 'success') {
            throw new Error(data.error || '儲存失敗');
        }

        const keyInput = document.getElementById(`${stage}ApiKey`);
        if (keyInput) keyInput.value = '';
        setStageSessionKey(stage, '');
        toggleStageSaveBar(stage, false);

        await loadApiConfigs();
        if (data.config?.id) {
            _syncStageProfileSelection(stage, data.config.id);
        }
        updateStageKeyNote(stage);
        updateKeyStatusBadge();
        updateUI();
        schedulePersistStageSelections();
        showToast(apiKey ? '已加密保存並套用配置' : `已沿用金鑰並另存新配置「${label}」`);
    } catch (e) {
        showToast('保存失敗: ' + e.message);
    }
}

async function testModelConnection(stage) {
    const baseUrl = _normalizeUrlKey(document.getElementById(`${stage}ApiUrl`)?.value);
    const model = document.getElementById(`${stage}ApiModel`)?.value.trim() || '';
    const btn = document.getElementById(`${stage}TestBtn`);
    const badge = document.getElementById(`${stage}TestStatus`);
    if (!badge) return;

    if (!baseUrl) {
        badge.className = 'stage-test-badge error';
        badge.textContent = '測試失敗：請先輸入端點 URL';
        return;
    }
    if (!model) {
        badge.className = 'stage-test-badge error';
        badge.textContent = '測試失敗：請先輸入或選擇模型';
        return;
    }

    const inlineKey = getStageSessionKey(stage);
    const apiConfigId = inlineKey ? '' : (document.getElementById(`${stage}ApiConfigSelect`)?.value.trim() || '');

    if (btn) {
        btn.disabled = true;
        btn.textContent = '測試中...';
    }
    badge.className = 'stage-test-badge hidden';
    badge.textContent = '';

    try {
        const headers = { 'Content-Type': 'application/json' };
        if (inlineKey) {
            headers['X-User-API-Key'] = _encodeApiKeysForHeader(inlineKey);
        }
        const response = await apiFetch('/api/models/test', {
            method: 'POST',
            headers,
            body: JSON.stringify({
                base_url: baseUrl,
                model,
                api_config_id: apiConfigId || undefined
            })
        });
        const data = await response.json().catch(() => ({}));
        if (response.ok && data.ok) {
            badge.className = 'stage-test-badge ok';
            badge.textContent = `連線成功（${data.latency_ms} ms）`;
        } else {
            const code = data.status_code || response.status;
            const errMsg = data.error || `連線失敗`;
            const suffix = String(errMsg).includes(String(code)) ? '' : ` (${code})`;
            badge.className = 'stage-test-badge error';
            badge.textContent = `測試失敗：${errMsg}${suffix}`;
        }
    } catch (e) {
        badge.className = 'stage-test-badge error';
        badge.textContent = `測試失敗：${e.message || '無法連線'}`;
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = '測試 API';
        }
    }
}

function openAccessModal(role = 'translate') {
    navigateTo('settings');
    if (typeof switchSettingsStageTab === 'function') {
        switchSettingsStageTab(role);
    }
    setTimeout(() => {
        const card = document.getElementById('apiEndpointsAndModelsCard');
        const keyInput = document.getElementById(`${role}ApiKey`) || document.getElementById('translateApiKey');
        card?.scrollIntoView({ behavior: 'smooth', block: 'start' });
        keyInput?.focus();
    }, 60);
}

// ==================== 輔助函數 ====================

function formatTime(seconds) {
    if (seconds < 60) return `${Math.round(seconds)} 秒`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)} 分 ${Math.round(seconds % 60)} 秒`;
    return `${Math.floor(seconds / 3600)} 小時 ${Math.floor((seconds % 3600) / 60)} 分`;
}

function escapeHtml(str) {
    return String(str || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function updateProgressDisplay(type, data) {
    const percent = data.percent || 0;
    const processed = data.processed || 0;
    const total = data.total || 0;
    const message = data.message || '';

    document.getElementById(`${type}Percent`).textContent = `${Math.round(percent)}%`;
    document.getElementById(`${type}Bar`).style.width = `${percent}%`;
    document.getElementById(`${type}Status`).textContent = message;

    if (document.getElementById(`${type}Processed`)) {
        document.getElementById(`${type}Processed`).textContent = processed;
    }
    if (document.getElementById(`${type}Total`)) {
        document.getElementById(`${type}Total`).textContent = total;
    }

    if (data.eta !== undefined && document.getElementById(`${type}ETA`)) {
        document.getElementById(`${type}ETA`).textContent = formatTime(data.eta);
    } else if (percent > 0 && percent < 100 && data.elapsed) {
        const remaining = (data.elapsed / percent) * (100 - percent);
        if (document.getElementById(`${type}ETA`)) {
            document.getElementById(`${type}ETA`).textContent = formatTime(remaining / 1000);
        }
    }

    if (type === 'extract' && data.found !== undefined && document.getElementById('extractFound')) {
        document.getElementById('extractFound').textContent = data.found;
    }
    if (type === 'review' && data.fixed !== undefined && document.getElementById('reviewFixed')) {
        document.getElementById('reviewFixed').textContent = data.fixed;
    }
    if (type === 'translate' && data.speed !== undefined && document.getElementById('translateSpeed')) {
        document.getElementById('translateSpeed').textContent = `${data.speed.toFixed(1)} 段/秒`;
    }
    if (data.failed !== undefined && document.getElementById(`${type}Failed`)) {
        document.getElementById(`${type}Failed`).textContent = data.failed;
    }
}

