/* ============================================================================
 * frontend/assets/js/core.js — Общая логика: вкладки, тема Light/Dark,
 * авторизация, журнал, буфер обмена, скролл-лок, карусель, уведомления.
 * ============================================================================ */

window.APP_TABS = [
    { id: 'photos',  label: 'Фото',    accent: 'photo',   icon: 'i-image' },
    { id: 'catalog', label: 'Каталог', accent: 'pdf',     icon: 'i-doc' },
    { id: 'decoder', label: 'Декодер', accent: 'decoder', icon: 'i-terminal' }
];

window.normalizeTheme = function (raw) {
    if (raw === 'dark' || raw === 'obsidian' || raw === 'aurora' || raw === 'graphite') {
        return 'dark';
    }
    return 'light';
};

window.createCoreSlice = function () {
    const validTabs = window.APP_TABS.map(t => t.id);
    const urlTab = new URLSearchParams(window.location.search).get('tab');
    const savedTab = localStorage.getItem('active_tab');
    const initialTab = validTabs.includes(urlTab)
        ? urlTab
        : (validTabs.includes(savedTab) ? savedTab : validTabs[0]);

    const savedTopMode = localStorage.getItem('top_panel_mode');
    const initialTheme = window.normalizeTheme(localStorage.getItem('ui_theme'));

    document.documentElement.dataset.tab = initialTab;
    document.documentElement.dataset.theme = initialTheme;

    return {
        tabs: window.APP_TABS,
        activeTab: initialTab,
        uiTheme: initialTheme,
        journalFilter: initialTab === 'catalog' ? 'catalog' : 'photo',
        _decoderLoaded: false,
        _photosLoaded: false,
        _catalogsLoaded: false,

        authChecked: false,
        currentUser: null,
        canUpload: false,
        canDelete: false,
        loginUsername: '',
        loginPassword: '',
        loginError: '',
        loggingIn: false,

        isUploadPage: window.location.pathname === '/upload-items',
        topPanelMode: ['recent', 'log', 'hidden'].includes(savedTopMode) ? savedTopMode : 'recent',
        activityLog: [],
        scrolledDown: false,

        carouselDragging: false,
        _carouselRef: 'recentCarousel',
        _carouselStartX: 0,
        _carouselStartScroll: 0,
        _carouselMoved: false,
        _carouselListenersBound: false,
        _globalBound: false,
        _scrollLocked: false,
        _savedBodyPaddingRight: '',

        copiedSku: '',
        toastMessage: '',
        _toastTimer: null,

        get hasOpenOverlay() {
            return [
                this.activeCatalog,
                this.activeProduct,
                this.cartOpen,
                this.catalogCartOpen,
                this.productToDelete,
                this.angleToDelete,
                this.catalogToDelete,
                this.listModalOpen,
                this.catalogMapOpen,
                this.catalogSyncReport,
                this.fullCatalogModalOpen,
                this.generatorModalOpen,
                this.authChecked && !this.currentUser
            ].some(Boolean);
        },

        syncBodyScrollLock() {
            const shouldLock = this.hasOpenOverlay;
            if (shouldLock === this._scrollLocked) return;
            this._scrollLocked = shouldLock;
            const html = document.documentElement;
            const body = document.body;
            if (shouldLock) {
                const sbWidth = Math.max(0, window.innerWidth - html.clientWidth);
                this._savedBodyPaddingRight = body.style.paddingRight || '';
                if (sbWidth > 0) {
                    const currentPad = parseFloat(window.getComputedStyle(body).paddingRight) || 0;
                    body.style.paddingRight = `${currentPad + sbWidth}px`;
                }
                html.classList.add('modal-scroll-lock');
            } else {
                html.classList.remove('modal-scroll-lock');
                body.style.paddingRight = this._savedBodyPaddingRight;
            }
        },

        toggleTheme() {
            const next = this.uiTheme === 'dark' ? 'light' : 'dark';
            this.uiTheme = next;
            localStorage.setItem('ui_theme', next);
            document.documentElement.dataset.theme = next;
            this.showToast(next === 'dark' ? 'Тёмная тема' : 'Светлая тема');
        },

        showToast(msg) {
            this.toastMessage = msg;
            if (this._toastTimer) clearTimeout(this._toastTimer);
            this._toastTimer = setTimeout(() => { this.toastMessage = ''; }, 2000);
        },

        async copyText(text) {
            if (navigator.clipboard && window.isSecureContext) {
                try {
                    await navigator.clipboard.writeText(text);
                    return true;
                } catch {
                    // fallback below
                }
            }
            const ta = document.createElement('textarea');
            ta.value = text;
            ta.style.position = 'fixed';
            ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.select();
            let ok = false;
            try { ok = document.execCommand('copy'); } catch { ok = false; }
            ta.remove();
            return ok;
        },

        async copySku(sku) {
            const ok = await this.copyText(sku);
            if (ok) {
                this.copiedSku = sku;
                this.showToast(`Скопировано: ${sku}`);
                setTimeout(() => {
                    if (this.copiedSku === sku) this.copiedSku = '';
                }, 1500);
            }
        },

        handleEscape() {
            this.hidePdfTooltip();
            if (this.catalogSyncReport) { this.catalogSyncReport = null; return; }
            if (this.fullCatalogModalOpen) { this.fullCatalogModalOpen = false; return; }
            if (this.generatorModalOpen) { this.generatorModalOpen = false; return; }
            if (this.catalogToDelete) { this.catalogToDelete = null; return; }
            if (this.angleToDelete) { this.angleToDelete = null; return; }
            if (this.productToDelete) { this.productToDelete = null; return; }
            if (this.listModalOpen) { this.listModalOpen = false; return; }
            if (this.renameOpen) { this.renameOpen = false; this.renameError = ''; return; }
            if (this.activeCatalog) { this.closeCatalogPreview(); return; }
            if (this.catalogMapOpen) { this.catalogMapOpen = false; return; }
            if (this.activeProduct) { this.closeModal(); return; }
            if (this.catalogCartOpen) { this.catalogCartOpen = false; return; }
            if (this.cartOpen) { this.cartOpen = false; return; }
            if (this.activeTab === 'decoder' && (this.decoderRaw || this.decoderLocked)) {
                this.resetDecoder();
                return;
            }
            if (document.activeElement && ['input', 'textarea'].includes(document.activeElement.tagName.toLowerCase())) {
                document.activeElement.blur();
            }
        },

        async switchTab(tab) {
            if (!this.tabs.some(t => t.id === tab) || this.activeTab === tab) return;
            this.hidePdfTooltip();
            this.activeTab = tab;
            document.documentElement.dataset.tab = tab;
            localStorage.setItem('active_tab', tab);

            const url = new URL(window.location.href);
            if (tab === this.tabs[0].id) url.searchParams.delete('tab');
            else url.searchParams.set('tab', tab);
            window.history.replaceState({}, '', url);

            if (tab === 'catalog' || tab === 'photos') {
                this.journalFilter = tab === 'catalog' ? 'catalog' : 'photo';
            }
            if (this.currentUser && !this.isUploadPage) {
                if (tab === 'decoder') {
                    if (!this._decoderLoaded) await this.loadDecoderData();
                    else this.refreshDecoderTagline();
                    this.$nextTick(() => this.focusDecoderInput());
                } else if (tab === 'catalog' && !this._catalogsLoaded) {
                    await this.loadPdfCatalogData();
                } else if (tab === 'photos' && !this._photosLoaded) {
                    await this.loadPhotosData();
                } else {
                    this.fetchActivityLog();
                }
            }
        },

        setTopPanelMode(mode) {
            this.topPanelMode = mode;
            localStorage.setItem('top_panel_mode', mode);
            if (mode === 'recent') {
                if (this.activeTab === 'catalog') this.fetchRecentCatalogs();
                else this.fetchRecentMedia();
            }
            if (mode === 'log') this.fetchActivityLog();
        },

        setJournalFilter(mode) {
            if (this.journalFilter === mode) return;
            this.journalFilter = mode;
            this.fetchActivityLog();
        },

        async refreshTopShowcase() {
            if (this.activeTab === 'catalog') {
                await this.refreshCatalogTopPanel();
            } else {
                await this.refreshTopPanel();
            }
        },

        async fetchActivityLog() {
            try {
                const et = this.journalFilter || 'all';
                const res = await fetch(`/api/activity-log?limit=150&entity_type=${encodeURIComponent(et)}`);
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (res.ok) {
                    const data = await res.json();
                    this.activityLog = data.items || [];
                }
            } catch {
                // не мешаем работе при кратковременном сбое
            }
        },

        handleUnauthorized() {
            this.currentUser = null;
            this.canUpload = false;
            this.canDelete = false;
            this.activityLog = [];
            this.resetPhotosOnLogout();
            this.resetCatalogsOnLogout();
            this.resetCatalogMapOnLogout();
            this.resetDecoderOnLogout();
            this._photosLoaded = false;
            this._catalogsLoaded = false;
            this._decoderLoaded = false;
        },

        async loadCatalogData() {
            if (this.isUploadPage) {
                await this.fetchCategories();
                return;
            }
            if (this.activeTab === 'decoder') {
                await this.loadDecoderData();
            } else if (this.activeTab === 'catalog') {
                await this.loadPdfCatalogData();
            } else {
                await this.loadPhotosData();
            }
        },

        async init() {
            this.bindCarouselDragListeners();
            this.bindGlobalEvents();
            await this.checkAuth();
            if (this.currentUser) {
                await this.loadCatalogData();
            }
        },

        async checkAuth() {
            try {
                const res = await fetch('/api/me');
                if (res.ok) {
                    const data = await res.json();
                    this.currentUser = data.username;
                    this.canUpload = !!data.can_upload;
                    this.canDelete = !!data.can_delete;
                } else {
                    this.handleUnauthorized();
                }
            } catch {
                this.handleUnauthorized();
            } finally {
                this.authChecked = true;
            }
        },

        async submitLogin() {
            this.loginError = '';
            this.loggingIn = true;
            try {
                const res = await fetch('/api/login', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        username: this.loginUsername,
                        password: this.loginPassword
                    })
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || 'Ошибка входа');
                this.currentUser = data.username;
                this.canUpload = !!data.can_upload;
                this.canDelete = !!data.can_delete;
                this.loginPassword = '';
                await this.loadCatalogData();
            } catch (e) {
                this.loginError = e.message;
            } finally {
                this.loggingIn = false;
            }
        },

        async logout() {
            await fetch('/api/logout', { method: 'POST' }).catch(() => {});
            this.handleUnauthorized();
        },

        bindCarouselDragListeners() {
            if (this._carouselListenersBound) return;
            this._carouselListenersBound = true;
            window.addEventListener('mousemove', (e) => {
                if (!this.carouselDragging) return;
                const el = this.$refs[this._carouselRef];
                if (!el) return;
                const dx = e.clientX - this._carouselStartX;
                if (Math.abs(dx) > 5) this._carouselMoved = true;
                el.scrollLeft = this._carouselStartScroll - dx;
            });
            window.addEventListener('mouseup', () => {
                if (!this.carouselDragging) return;
                this.carouselDragging = false;
                if (this._carouselMoved) {
                    setTimeout(() => { this._carouselMoved = false; }, 0);
                }
            });
        },

        onCarouselMouseDown(e, refName = 'recentCarousel') {
            if (e.button !== 0) return;
            this.hidePdfTooltip();
            const el = this.$refs[refName];
            if (!el || el.scrollWidth <= el.clientWidth) return;
            this._carouselRef = refName;
            this.carouselDragging = true;
            this._carouselMoved = false;
            this._carouselStartX = e.clientX;
            this._carouselStartScroll = el.scrollLeft;
        },

        onCarouselWheel(e, refName = 'recentCarousel') {
            this.hidePdfTooltip();
            const el = this.$refs[refName];
            if (!el || el.scrollWidth <= el.clientWidth) return;
            if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) {
                e.preventDefault();
                let delta = e.deltaY;
                if (e.deltaMode === 1) delta *= 32;
                else if (e.deltaMode === 2) delta *= el.clientWidth;
                el.scrollLeft += delta;
            }
        },

        scrollCarousel(dir, refName = 'recentCarousel') {
            const el = this.$refs[refName];
            if (!el) return;
            const step = Math.max(320, Math.round(el.clientWidth * 0.7));
            el.scrollBy({ left: dir * step, behavior: 'smooth' });
        },

        bindGlobalEvents() {
            if (this._globalBound) return;
            this._globalBound = true;

            window.addEventListener('scroll', () => {
                this.scrolledDown = window.scrollY > 420;
                this.hidePdfTooltip();
            }, { passive: true });

            window.addEventListener('keydown', (e) => {
                if (this.isUploadPage || !this.currentUser) return;
                const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : '';
                const isTyping = tag === 'input' || tag === 'textarea' || tag === 'select' || (e.target && e.target.isContentEditable);
                if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
                    e.preventDefault();
                    this.focusSearch();
                } else if (e.key === '/' && !isTyping && !this.activeProduct && !this.activeCatalog && !this.catalogMapOpen && !this.listModalOpen) {
                    e.preventDefault();
                    this.focusSearch();
                }
            });
        },

        focusSearch() {
            if (this.activeTab === 'decoder') {
                this.focusDecoderInput();
                return;
            }
            const ref = this.activeTab === 'catalog' ? this.$refs.catalogSearch : this.$refs.photoSearch;
            if (ref) {
                ref.focus();
                if (typeof ref.select === 'function') ref.select();
            }
        },

        scrollToTop() {
            window.scrollTo({ top: 0, behavior: 'smooth' });
        },

        formatDateTime(ts) {
            if (!ts) return '';
            const d = new Date(ts * 1000);
            const pad = n => String(n).padStart(2, '0');
            return `${pad(d.getDate())}.${pad(d.getMonth() + 1)}.${d.getFullYear()} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
        },

        formatDateOnly(ts) {
            if (!ts) return '';
            const d = new Date(ts * 1000);
            const pad = n => String(n).padStart(2, '0');
            return `${pad(d.getDate())}.${pad(d.getMonth() + 1)}.${d.getFullYear()}`;
        },

        formatShortDate(ts) {
            if (!ts) return '';
            const d = new Date(ts * 1000);
            const pad = n => String(n).padStart(2, '0');
            return `${pad(d.getDate())}.${pad(d.getMonth() + 1)} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
        },

        formatTimeOnly(ts) {
            if (!ts) return '';
            const d = new Date(ts * 1000);
            const pad = n => String(n).padStart(2, '0');
            return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
        },

        formatBytes(numBytes) {
            const size = Number(numBytes || 0);
            if (size < 1024) return `${size} Б`;
            if (size < 1024 * 1024) {
                const kb = size / 1024;
                return kb >= 100 ? `${kb.toFixed(0)} КБ` : `${kb.toFixed(1)} КБ`;
            }
            const mb = size / (1024 * 1024);
            if (mb < 1024) return mb < 100 ? `${mb.toFixed(1)} МБ` : `${mb.toFixed(0)} МБ`;
            return `${(mb / 1024).toFixed(2)} ГБ`;
        },

        formatPagesShort(pages) {
            return (pages === null || pages === undefined) ? '— стр.' : `${pages} стр.`;
        },

        actionLabel(action) {
            const map = {
                added: 'Добавлено',
                updated: 'Обновлено',
                renamed: 'Переименовано',
                reordered: 'Порядок',
                angle_deleted: 'Удалён ракурс',
                deleted: 'Удалена серия',
                catalog_added: 'Добавлен PDF',
                catalog_updated: 'Обновлён PDF',
                catalog_renamed: 'Имя PDF',
                catalog_deleted: 'Удалён PDF',
                full_catalog_added: 'Полный каталог',
                full_catalog_updated: 'Обновлён полный',
                full_catalog_deleted: 'Удалён полный'
            };
            return map[action] || action;
        },

        actionBadgeClass(action) {
            const map = {
                added: 'pill-emerald',
                updated: 'pill-sky',
                renamed: 'pill-violet',
                reordered: 'pill-slate',
                angle_deleted: 'pill-amber',
                deleted: 'pill-rose',
                catalog_added: 'pill-emerald',
                catalog_updated: 'pill-cyan',
                catalog_renamed: 'pill-violet',
                catalog_deleted: 'pill-rose',
                full_catalog_added: 'pill-emerald',
                full_catalog_updated: 'pill-cyan',
                full_catalog_deleted: 'pill-rose'
            };
            return map[action] || 'pill-slate';
        }
    };
};
