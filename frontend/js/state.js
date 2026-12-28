// API 配置
const API_BASE_URL = window.location.protocol === 'file:'
    ? 'http://localhost:5000'
    : window.location.origin;

const BYOK_STORAGE_KEY = 'ktale_byok_keys';
const STAGE_KEY_STORAGE = {
    extract: 'ktale_stage_key_extract',
    review: 'ktale_stage_key_review',
    translate: 'ktale_stage_key_translate',
    assistant: 'ktale_stage_key_assistant'
};

// 全局狀態
const state = {
    files: [],
    glossary: [],
    glossaryDirty: false,
    glossaryReviewSummary: null,
    glossaryUI: {
        search: '',
        category: 'all',
        sort: 'freq_desc',
        selectedIndices: [],
        expandedContexts: [],
        showAllContexts: []
    },
    currentFileType: 'epub',
    currentPage: 'files',
    currentProjectId: null,
    currentSeriesId: null,
    selectedProjectIdsToGroup: [],
    expandedSeriesIds: [],
    taskId: null,
    lastTranslateTaskId: null,
    translatedFilePath: null,
    translateQueue: [],
    translateBatchActive: false,
    translateBatchStopRequested: false,
    completedBatchTasks: [],
    stageFailures: { extract: null, review: null, translate: null },
    authStatus: {
        authenticated: false,
        auth_enabled: false,
        user: null,
        server_key_configured: false,
        has_saved_api_config: false,
        byok_supported: true
    },
    apiConfigs: [],
    prompts: [],
    settings: {
        extract_api_url: 'https://api.deepseek.com',
        extract_api_model: 'deepseek-chat',
        review_api_url: 'https://api.deepseek.com',
        review_api_model: 'deepseek-chat',
        review_prompt: '',
        novel_background: '',
        output_language: 'traditional',
        translate_api_url: 'https://api.deepseek.com',
        translate_api_model: 'deepseek-chat',
        extract_prompt: '',
        translate_prompt: ''
    },
    projects: [],
    modelCache: {},
    isRestoringWorkspace: false,
    activeTasks: {
        extract: { taskId: null, controller: null },
        review: { taskId: null, controller: null },
        translate: { taskId: null, controller: null }
    },
    stoppedTasks: {
        extract: null,
        review: null,
        translate: null
    }
};

let _stageSelectionsSaveTimer = null;

function _collectStageSelectionSettings() {
    return {
        extract_api_config_id: document.getElementById('extractApiConfigSelect')?.value || '',
        review_api_config_id: document.getElementById('reviewApiConfigSelect')?.value || '',
        translate_api_config_id: document.getElementById('translateApiConfigSelect')?.value || '',
        assistant_api_config_id: document.getElementById('assistantApiConfigSelect')?.value || '',
        assistant_api_url: document.getElementById('assistantApiUrl')?.value.trim() || '',
        assistant_api_model: document.getElementById('assistantApiModel')?.value.trim() || '',
        extract_prompt_id: document.getElementById('extractPromptSelect')?.value || '',
        review_prompt_id: document.getElementById('reviewPromptSelect')?.value || '',
        translate_prompt_id: document.getElementById('translatePromptSelect')?.value || ''
    };
}

async function persistStageSelectionsNow() {
    if (!state.authStatus.authenticated || state.isRestoringWorkspace) return;
    const patch = _collectStageSelectionSettings();
    state.settings = { ...state.settings, ...patch };
    try {
        await apiFetch('/api/settings', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ settings: patch })
        });
    } catch (e) {
        console.warn('Auto-save stage selections failed:', e);
    }
}

function schedulePersistStageSelections(immediate = false) {
    if (!state.authStatus.authenticated || state.isRestoringWorkspace) return;
    const patch = _collectStageSelectionSettings();
    state.settings = { ...state.settings, ...patch };
    if (_stageSelectionsSaveTimer) {
        clearTimeout(_stageSelectionsSaveTimer);
        _stageSelectionsSaveTimer = null;
    }
    if (immediate) {
        persistStageSelectionsNow();
        return;
    }
    _stageSelectionsSaveTimer = setTimeout(() => {
        _stageSelectionsSaveTimer = null;
        persistStageSelectionsNow();
    }, 300);
}

