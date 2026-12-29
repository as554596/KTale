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

