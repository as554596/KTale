/* KTale Theme & UI Style Manager — Synchronous boot to prevent flash of wrong theme */
(function () {
    const THEME_KEY = 'ktale_theme';
    const STYLE_KEY = 'ktale_ui_style';
    const DEFAULT_THEME = 'paper';
    const DEFAULT_STYLE = 'classic';

    const THEMES = [
        // Light — Classic + Macaron / Ice Cream / Dessert
        { id: 'paper', label: '典藏紙本', mode: 'light', dots: ['#F7F4EF', '#2F5241', '#A34A28'] },
        { id: 'strawberry-milk', label: '草莓牛奶', mode: 'light', dots: ['#FDF3F5', '#B8526D', '#E6B8C4'] },
        { id: 'sakura-latte', label: '櫻花歐蕾', mode: 'light', dots: ['#FCF5F8', '#AD5C7C', '#E8C5D4'] },
        { id: 'peach-butter', label: '蜜桃奶油', mode: 'light', dots: ['#FDF5ED', '#B8603B', '#ECC9B2'] },
        { id: 'caramel-pudding', label: '焦糖布丁', mode: 'light', dots: ['#FCF6EB', '#A6602A', '#E6CCA8'] },
        { id: 'lemon-sorbet', label: '檸檬雪酪', mode: 'light', dots: ['#FCFBF0', '#99791D', '#E8E0A8'] },
        { id: 'matcha-cream', label: '抹茶奶霜', mode: 'light', dots: ['#F1F6F0', '#457754', '#C3D9C4'] },
        { id: 'pistachio-milk', label: '開心果牛奶', mode: 'light', dots: ['#F3F7F0', '#5A7B48', '#CFE0C1'] },
        { id: 'mint-choco', label: '薄荷巧克力', mode: 'light', dots: ['#EFF8F5', '#2F7D6A', '#9D735D'] },
        { id: 'sea-salt-soda', label: '海鹽蘇打', mode: 'light', dots: ['#EFF6F9', '#2F718F', '#B6D7E6'] },
        { id: 'soda-ramune', label: '彈珠汽水', mode: 'light', dots: ['#F0F6FC', '#3B6FA6', '#E5A8B6'] },
        { id: 'taro-gelato', label: '芋泥雪糕', mode: 'light', dots: ['#F5F2FA', '#6D5299', '#CFC0E6'] },
        { id: 'mango-mousse', label: '芒果慕斯', mode: 'light', dots: ['#FDF8EC', '#B57317', '#F0D59D'] },
        { id: 'rose-lychee', label: '玫瑰荔枝', mode: 'light', dots: ['#FCF4F6', '#B04A68', '#E8C2CE'] },
        { id: 'honey-oolong', label: '蜂蜜烏龍', mode: 'light', dots: ['#F8F4EE', '#8A603B', '#DFC6A8'] },
        { id: 'vanilla-fig', label: '香草無花果', mode: 'light', dots: ['#FBF5F3', '#8E5266', '#E6CDD3'] },
        { id: 'blueberry-yogurt', label: '藍莓優格', mode: 'light', dots: ['#F2F4FA', '#4D62A3', '#C4CEE8'] },
        { id: 'watermelon-sorbet', label: '西瓜冰沙', mode: 'light', dots: ['#FCF4F3', '#BA5050', '#9DC9A6'] },
        // Dark Mode — Soft Eye-Friendly Palettes
        { id: 'night-cocoa', label: '柔霧可可', mode: 'dark', dots: ['#1B181D', '#93C5AC', '#E39F82'] },
        { id: 'blueberry-night', label: '藍莓夜霜', mode: 'dark', dots: ['#151A23', '#82B6E3', '#E09CB6'] },
        { id: 'matcha-night', label: '抹茶可可', mode: 'dark', dots: ['#171C19', '#9CC79E', '#DFB086'] },
        { id: 'taro-night', label: '芋泥暮色', mode: 'dark', dots: ['#1C1723', '#C4A8E6', '#E6A4BE'] },
        { id: 'peach-mocha', label: '蜜桃摩卡', mode: 'dark', dots: ['#1E1818', '#E6A287', '#DDA2B2'] },
        { id: 'mint-midnight', label: '薄荷午夜', mode: 'dark', dots: ['#141D1B', '#84D1BE', '#DAB192'] },
    ];

    const UI_STYLES = [
        { id: 'classic', label: '典藏簡約', desc: '原版抽屜＋置中閱讀流' },
        { id: 'cute', label: '可愛圓潤', desc: '膠囊按鈕＋馬卡龍手帳感' },
        { id: 'workspace', label: '雙欄工作台', desc: '常駐側欄＋寬版 Notion 風' },
        { id: 'bento', label: '浮島儀表板', desc: '懸浮側欄島＋Bento 格紋' },
        { id: 'glass', label: '底部 Dock 玻璃', desc: '底部懸浮導覽＋置中按鈕' },
        { id: 'magazine', label: '韓雜編輯風', desc: '銳利直角＋高對比墨線' },
        { id: 'terminal', label: '極客終端風', desc: '左常駐終端欄＋靠左按鈕' },
        { id: 'washi', label: '日系和紙手帳', desc: '單一左書籤欄＋靠右按鈕' },
        { id: 'neomorphic', label: '柔霧浮雕風', desc: '底部浮雕 Dock＋置中按鈕' },
        { id: 'minimal', label: '極簡留白風', desc: '置中標題＋無框靠左按鈕' },
    ];

    const THEME_MAP = Object.fromEntries(THEMES.map((t) => [t.id, t]));
    const STYLE_MAP = Object.fromEntries(UI_STYLES.map((s) => [s.id, s]));

    function getSavedTheme() {
        try {
            const raw = localStorage.getItem(THEME_KEY);
            return THEME_MAP[raw] ? raw : DEFAULT_THEME;
        } catch (_e) {
            return DEFAULT_THEME;
        }
    }

    function getSavedStyle() {
        try {
            const raw = localStorage.getItem(STYLE_KEY);
            return STYLE_MAP[raw] ? raw : DEFAULT_STYLE;
        } catch (_e) {
            return DEFAULT_STYLE;
        }
    }

    function applyTheme(themeId, persist = false) {
        const theme = THEME_MAP[themeId] || THEME_MAP[DEFAULT_THEME];
        document.documentElement.setAttribute('data-theme', theme.id);
        document.documentElement.setAttribute('data-theme-mode', theme.mode);
        if (persist) {
            try {
                localStorage.setItem(THEME_KEY, theme.id);
            } catch (_e) {
                /* ignore quota / privacy mode */
            }
        }
        syncThemeUI(theme.id, getSavedStyle());
        return theme.id;
    }

    function applyStyle(styleId, persist = false) {
        const style = STYLE_MAP[styleId] || STYLE_MAP[DEFAULT_STYLE];
        document.documentElement.setAttribute('data-ui-style', style.id);
        if (persist) {
            try {
                localStorage.setItem(STYLE_KEY, style.id);
            } catch (_e) {
                /* ignore quota / privacy mode */
            }
        }
        syncThemeUI(getSavedTheme(), style.id);
        return style.id;
    }

    function dotsHtml(dots) {
        return '<span class="ktale-theme-dots" aria-hidden="true">' +
            dots.map((c) => `<span class="ktale-theme-dot" style="background:${c};"></span>`).join('') +
            '</span>';
    }

    function styleToggleHtml(activeStyle, inline = false) {
        return `<div class="ktale-style-seg${inline ? ' ktale-style-seg--inline' : ''}" role="group" aria-label="介面風格">` +
            UI_STYLES.map((s) =>
                `<button type="button" class="ktale-style-btn${s.id === activeStyle ? ' active' : ''}" data-ui-style-pick="${s.id}">` +
                `<span>${s.label}</span>` +
                (s.desc ? `<span class="ktale-style-desc">${s.desc}</span>` : '') +
                `</button>`
            ).join('') +
            '</div>';
    }

    function renderPopover(popoverEl, activeId, activeStyle) {
        const lights = THEMES.filter((t) => t.mode === 'light');
        const darks = THEMES.filter((t) => t.mode === 'dark');
        const makeBtn = (t) => `
            <button type="button" class="ktale-theme-option${t.id === activeId ? ' active' : ''}" data-theme-pick="${t.id}" title="${t.label}">
                ${dotsHtml(t.dots)}
                <span class="ktale-theme-name">${t.label}</span>
            </button>`;
        popoverEl.innerHTML =
            '<div class="ktale-theme-group-label">介面造型（可隨時切回原版）</div>' +
            styleToggleHtml(activeStyle, false) +
            '<div class="ktale-theme-group-label">淺色 · 馬卡龍／冰淇淋</div>' +
            `<div class="ktale-theme-grid">${lights.map(makeBtn).join('')}</div>` +
            '<div class="ktale-theme-group-label">深色 · Dark Mode</div>' +
            `<div class="ktale-theme-grid">${darks.map(makeBtn).join('')}</div>`;
    }

    function renderGallery(galleryEl, activeId) {
        galleryEl.innerHTML = THEMES.map((t) => `
            <button type="button" class="ktale-theme-card${t.id === activeId ? ' active' : ''}" data-theme-pick="${t.id}">
                <div class="ktale-theme-preview" aria-hidden="true">
                    <span style="background:${t.dots[0]};"></span>
                    <span style="background:${t.dots[2]};"></span>
                    <span style="background:${t.dots[1]};"></span>
                </div>
                <div class="ktale-theme-card-meta">
                    <span>${t.label}</span>
                    <span class="ktale-theme-card-mode">${t.mode === 'dark' ? '深色' : '淺色'}</span>
                </div>
            </button>
        `).join('');
    }

    function syncThemeUI(activeId, activeStyle) {
        const activeTheme = THEME_MAP[activeId] || THEME_MAP[DEFAULT_THEME];
        const curStyle = STYLE_MAP[activeStyle] ? activeStyle : DEFAULT_STYLE;
        document.querySelectorAll('.ktale-theme-btn').forEach((btn) => {
            btn.innerHTML = `${dotsHtml(activeTheme.dots)}<span class="ktale-theme-btn-label">${activeTheme.label}</span>`;
        });
        document.querySelectorAll('[data-theme-pick]').forEach((el) => {
            el.classList.toggle('active', el.getAttribute('data-theme-pick') === activeTheme.id);
        });
        document.querySelectorAll('[data-ui-style-pick]').forEach((el) => {
            el.classList.toggle('active', el.getAttribute('data-ui-style-pick') === curStyle);
        });
    }

    function closeAllPopovers() {
        document.querySelectorAll('.ktale-theme-popover').forEach((p) => p.classList.add('hidden'));
    }

    function initThemeControls() {
        const activeId = getSavedTheme();
        const activeStyle = getSavedStyle();
        document.querySelectorAll('.ktale-theme-popover').forEach((pop) => {
            renderPopover(pop, activeId, activeStyle);
        });
        document.querySelectorAll('.ktale-style-switch').forEach((slot) => {
            slot.innerHTML = styleToggleHtml(activeStyle, true);
        });
        document.querySelectorAll('.ktale-theme-gallery').forEach((gal) => {
            renderGallery(gal, activeId);
        });
        syncThemeUI(activeId, activeStyle);

        document.addEventListener('click', (e) => {
            const stylePick = e.target.closest('[data-ui-style-pick]');
            if (stylePick) {
                const chosenStyle = stylePick.getAttribute('data-ui-style-pick');
                applyStyle(chosenStyle, true);
                if (typeof window.showToast === 'function' && STYLE_MAP[chosenStyle]) {
                    window.showToast(`已切換介面風格：${STYLE_MAP[chosenStyle].label}`);
                }
                return;
            }
            const pick = e.target.closest('[data-theme-pick]');
            if (pick) {
                const chosen = pick.getAttribute('data-theme-pick');
                applyTheme(chosen, true);
                closeAllPopovers();
                if (typeof window.showToast === 'function' && THEME_MAP[chosen]) {
                    window.showToast(`已切換主題：${THEME_MAP[chosen].label}`);
                }
                return;
            }
            const toggleBtn = e.target.closest('.ktale-theme-btn');
            if (toggleBtn) {
                const wrap = toggleBtn.closest('.ktale-theme-wrap');
                const pop = wrap ? wrap.querySelector('.ktale-theme-popover') : null;
                if (pop) {
                    const willOpen = pop.classList.contains('hidden');
                    closeAllPopovers();
                    if (willOpen) pop.classList.remove('hidden');
                }
                return;
            }
            if (!e.target.closest('.ktale-theme-wrap')) {
                closeAllPopovers();
            }
        });

        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') closeAllPopovers();
        });

        window.addEventListener('storage', (e) => {
            if (e.key === THEME_KEY) {
                applyTheme(getSavedTheme(), false);
            } else if (e.key === STYLE_KEY) {
                applyStyle(getSavedStyle(), false);
            }
        });
    }

    // Apply immediately in <head> before paint
    applyTheme(getSavedTheme(), false);
    applyStyle(getSavedStyle(), false);

    window.KTaleThemes = {
        THEMES,
        UI_STYLES,
        getTheme: getSavedTheme,
        setTheme: (id) => applyTheme(id, true),
        getStyle: getSavedStyle,
        setStyle: (id) => applyStyle(id, true),
    };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initThemeControls);
    } else {
        initThemeControls();
    }
})();
