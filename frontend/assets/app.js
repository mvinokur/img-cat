/* ============================================================================
 * frontend/assets/app.js — Логика интерфейса (Alpine.js)
 * Чтобы добавить новую вкладку:
 *   1) Добавь запись в TABS ниже (и в validTabs в <head> index.html).
 *   2) Добавь блок <div x-show="activeTab === 'my_tab'"> в index.html.
 *   Слайдер .tab-rail подстроится автоматически (--tab-count / --tab-index).
 * Чтобы добавить/скрыть тему: отредактируй THEME_LIST ниже и validThemes в <head>.
 * ============================================================================ */

const DEFAULT_THEME = 'lite';

const THEME_LIST = [
    { id: 'lite',     label: 'Лёгкая',    title: 'Лёгкая — без блюра и анимаций, для слабых ПК' },
    { id: 'obsidian', label: 'Обсидиан',  title: 'Обсидиан — глубокое ночное стекло', dividerBefore: true },
    { id: 'pearl',    label: 'Жемчуг',    title: 'Жемчуг — светлое стекло с отливами' },
    { id: 'aurora',   label: 'Аврора',    title: 'Аврора — северное сияние' },
    { id: 'graphite', label: 'Графит',    title: 'Графит — мягкий дымчатый для глаз' },
    { id: 'press',    label: 'Газета ЧБ', title: 'Газета — строгое типографическое ЧБ, шум и глитч', dividerBefore: true }
];

const TABS = [
    { id: 'photos',  label: 'Фото',    accent: 'photo', icon: 'photos' },
    { id: 'catalog', label: 'Каталог', accent: 'pdf',   icon: 'catalog' }
];

function catalogApp() {
    const validTabs = TABS.map(t => t.id);
    const urlTab = new URLSearchParams(window.location.search).get('tab');
    const savedTab = localStorage.getItem('active_tab');
    const initialTab = validTabs.includes(urlTab)
        ? urlTab
        : (validTabs.includes(savedTab) ? savedTab : validTabs[0]);

    const savedSidebar = localStorage.getItem('sidebar_open');
    const defaultSidebar = savedSidebar === null ? (window.innerWidth >= 768) : (savedSidebar === 'true');
    const savedCatSidebar = localStorage.getItem('catalog_sidebar_open');
    const defaultCatSidebar = savedCatSidebar === null ? (window.innerWidth >= 768) : (savedCatSidebar === 'true');
    const savedLimit = parseInt(localStorage.getItem('catalog_limit') || '48', 10);
    const savedPdfLimit = parseInt(localStorage.getItem('pdf_catalog_limit') || '48', 10);
    const savedTopMode = localStorage.getItem('top_panel_mode');
    const savedPreferPng = localStorage.getItem('prefer_png');
    const savedModalBg = localStorage.getItem('modal_bg_mode');
    const validThemes = THEME_LIST.map(t => t.id);
    const savedTheme = localStorage.getItem('ui_theme') || DEFAULT_THEME;
    const initialTheme = validThemes.includes(savedTheme) ? savedTheme : DEFAULT_THEME;
    document.documentElement.dataset.tab = initialTab;
    document.documentElement.dataset.theme = initialTheme;

    return {
        tabs: TABS,
        themeList: THEME_LIST,
        activeTab: initialTab,
        get activeTabIndex() {
            const idx = this.tabs.findIndex(t => t.id === this.activeTab);
            return idx >= 0 ? idx : 0;
        },
        get activeTabAccent() {
            const found = this.tabs.find(t => t.id === this.activeTab);
            return found ? found.accent : 'neutral';
        },
        journalFilter: initialTab === 'catalog' ? 'catalog' : 'photo',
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
        products: [],
        totalProducts: 0,
        page: 1,
        limit: (savedLimit === 96 ? 96 : 48),
        sortBy: 'sku',
        searchQuery: '',
        selectedCat1: '',
        selectedCat2: '',
        selectedCat3: '',
        incompleteOnly: false,
        categoryTree: {},
        dictionary: {},
        catalogStats: {
            total_products: 0,
            total_angles: 0,
            total_jpg: 0,
            total_png: 0,
            total_photos: 0
        },
        loading: false,
        activeProduct: null,
        uiTheme: initialTheme,
        preferPng: savedPreferPng === null ? true : (savedPreferPng === 'true'),
        modalBgMode: ['glass', 'checker', 'light'].includes(savedModalBg) ? savedModalBg : 'glass',
        modalFormat: 'png',
        imgFallback: {},
        scrolledDown: false,
        cartBump: false,
        catalogCartBump: false,
        _cartBumpTimer: null,
        _catalogCartBumpTimer: null,
        _glassBound: false,
        _scrollLocked: false,
        _savedBodyPaddingRight: '',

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

        // Интерфейс: сайдбар и верхняя панель
        sidebarOpen: defaultSidebar,
        topPanelMode: ['recent', 'log', 'hidden'].includes(savedTopMode) ? savedTopMode : 'recent',
        recentMedia: [],
        activityLog: [],
        carouselDragging: false,
        _carouselRef: 'recentCarousel',
        _carouselStartX: 0,
        _carouselStartScroll: 0,
        _carouselMoved: false,
        _carouselListenersBound: false,

        // Состояние вкладки Каталог (PDF)
        catalogItems: [],
        totalCatalogs: 0,
        catalogPage: 1,
        catalogLimit: (savedPdfLimit === 96 ? 96 : 48),
        catalogSort: 'name',
        catalogSearchQuery: '',
        selectedSection: '',
        catalogSections: [],
        catalogPdfStats: {
            total_catalogs: 0,
            total_pages: 0,
            total_size: 0,
            size_human: '0 Б',
            unknown_pages_count: 0,
            pypdf_available: true
        },
        catalogLoading: false,
        catalogSidebarOpen: defaultCatSidebar,
        recentCatalogs: [],
        activeCatalog: null,
        catalogToDelete: null,
        deletingCatalog: false,
        catalogSyncing: false,
        catalogSyncReport: null,
        fullCatalogModalOpen: false,
        fullCatalogLoading: false,
        fullCatalogError: '',
        fullCatalog: null,
        generatorModalOpen: false,

        // Карта каталога (Раздел → Описание → Серии)
        catalogMapOpen: false,
        catalogMapLoading: false,
        catalogMapError: '',
        catalogMapSections: [],
        catalogMapStats: { total_sections: 0, total_groups: 0, total_catalogs: 0 },
        catalogMapQuery: '',
        catalogMapExpanded: {},

        // Плавный тултип описания PDF (единый плавающий слой)
        pdfTooltip: {
            visible: false,
            title: '',
            text: '',
            section: '',
            left: 0,
            top: 0,
            arrowX: 24,
            placement: 'top'
        },
        _pdfTooltipTimer: null,

        // Отдельная корзина PDF
        catalogCart: JSON.parse(localStorage.getItem('catalog_cart') || '[]'),
        catalogCartOpen: false,
        groupCatalogBySection: true,
        catalogExporting: false,

        // Корзина
        cart: JSON.parse(localStorage.getItem('media_cart') || '[]'),
        cartOpen: false,
        exportFormat: 'both',
        groupBySku: true,
        exporting: false,
        addingAllFound: false,

        // Загрузка и словарь
        dragOver: false,
        uploading: false,
        uploadReport: null,
        dictPrefix: '',
        dictTitle: '',

        // Переименование серии
        renameOpen: false,
        renameValue: '',
        renameError: '',
        renaming: false,

        // Перестановка ракурсов
        reordering: false,

        // Удаление серии и отдельного фото
        productToDelete: null,
        deleting: false,
        angleToDelete: null,
        deletingAngle: false,

        // Поиск по списку
        listModalOpen: false,
        skuListText: '',
        activeSkuList: '',
        unmatchedSkus: [],

        // Уведомления / копирование
        copiedSku: '',
        toastMessage: '',
        _toastTimer: null,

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
                    // fallback ниже
                }
            }
            const ta = document.createElement('textarea');
            ta.value = text;
            ta.style.position = 'fixed';
            ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.select();
            let ok = false;
            try {
                ok = document.execCommand('copy');
            } catch {
                ok = false;
            }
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

        async copyUnmatched() {
            const ok = await this.copyText(this.unmatchedSkus.join('\n'));
            if (ok) this.showToast(`Скопировано строк: ${this.unmatchedSkus.length}`);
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
            if (document.activeElement && ['input', 'textarea'].includes(document.activeElement.tagName.toLowerCase())) {
                document.activeElement.blur();
            }
        },

        async switchTab(tab) {
            if (!this.tabs.some(t => t.id === tab)) return;
            if (this.activeTab === tab) return;
            this.hidePdfTooltip();
            this.activeTab = tab;
            document.documentElement.dataset.tab = tab;
            localStorage.setItem('active_tab', tab);
            const url = new URL(window.location.href);
            if (tab === this.tabs[0].id) url.searchParams.delete('tab');
            else url.searchParams.set('tab', tab);
            window.history.replaceState({}, '', url);

            this.journalFilter = tab === 'catalog' ? 'catalog' : 'photo';
            if (this.currentUser && !this.isUploadPage) {
                if (tab === 'catalog' && !this._catalogsLoaded) {
                    await this.loadPdfCatalogData();
                } else if (tab === 'photos' && !this._photosLoaded) {
                    await this.loadPhotosData();
                } else {
                    this.fetchActivityLog();
                }
            }
        },

        toggleCatalogSidebar() {
            this.catalogSidebarOpen = !this.catalogSidebarOpen;
            localStorage.setItem('catalog_sidebar_open', String(this.catalogSidebarOpen));
        },

        setJournalFilter(mode) {
            if (this.journalFilter === mode) return;
            this.journalFilter = mode;
            this.fetchActivityLog();
        },

        toggleSidebar() {
            this.sidebarOpen = !this.sidebarOpen;
            localStorage.setItem('sidebar_open', String(this.sidebarOpen));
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

        setSort(mode) {
            if (this.sortBy === mode) return;
            this.sortBy = mode;
            this.page = 1;
            this.fetchProducts();
        },

        setLimit(val) {
            if (this.limit === val) return;
            this.limit = val;
            localStorage.setItem('catalog_limit', String(val));
            this.page = 1;
            this.fetchProducts();
        },

        handleUnauthorized() {
            this.currentUser = null;
            this.canUpload = false;
            this.canDelete = false;
            this.products = [];
            this.totalProducts = 0;
            this.categoryTree = {};
            this.dictionary = {};
            this.catalogStats = {
                total_products: 0,
                total_angles: 0,
                total_jpg: 0,
                total_png: 0,
                total_photos: 0
            };
            this.recentMedia = [];
            this.activityLog = [];
            this.activeProduct = null;
            this.productToDelete = null;
            this.angleToDelete = null;
            this.renameOpen = false;
            this.catalogItems = [];
            this.totalCatalogs = 0;
            this.catalogSections = [];
            this.recentCatalogs = [];
            this.activeCatalog = null;
            this.catalogToDelete = null;
            this.catalogSyncReport = null;
            this.fullCatalog = null;
            this.fullCatalogError = '';
            this.fullCatalogModalOpen = false;
            this.catalogMapOpen = false;
            this.catalogMapSections = [];
            this.catalogMapStats = { total_sections: 0, total_groups: 0, total_catalogs: 0 };
            this.catalogMapQuery = '';
            this.catalogMapExpanded = {};
            this.hidePdfTooltip();
            this._photosLoaded = false;
            this._catalogsLoaded = false;
        },

        async loadPhotosData() {
            this._photosLoaded = true;
            await Promise.all([
                this.fetchCategories(),
                this.fetchProducts(),
                this.fetchRecentMedia(),
                this.fetchActivityLog(),
                this.validateCart()
            ]);
        },

        async loadPdfCatalogData() {
            this._catalogsLoaded = true;
            await Promise.all([
                this.fetchCatalogSections(),
                this.fetchCatalogs(),
                this.fetchRecentCatalogs(),
                this.fetchActivityLog(),
                this.validateCatalogCart()
            ]);
        },

        async loadCatalogData() {
            if (this.isUploadPage) {
                await this.fetchCategories();
                return;
            }
            if (this.activeTab === 'catalog') {
                await this.loadPdfCatalogData();
            } else {
                await this.loadPhotosData();
            }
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

        onRecentCardClick(item) {
            if (this._carouselMoved) {
                this._carouselMoved = false;
                return;
            }
            this.openModal(item);
        },

        onRecentCatalogClick(cat) {
            if (this._carouselMoved) {
                this._carouselMoved = false;
                return;
            }
            this.openCatalogPreview(cat);
        },

        bindGlassEffects() {
            if (this._glassBound) return;
            this._glassBound = true;

            let rafId = null;
            let lastEvt = null;
            const root = document.documentElement;
            const canHover = window.matchMedia && window.matchMedia('(hover: hover)').matches;

            if (canHover) {
                window.addEventListener('pointermove', (e) => {
                    const activeTheme = root.dataset.theme;
                    if (activeTheme === 'lite' || activeTheme === 'press' || this.hasOpenOverlay) return;
                    lastEvt = e;
                    if (rafId !== null) return;
                    rafId = requestAnimationFrame(() => {
                        rafId = null;
                        if (!lastEvt || this.hasOpenOverlay) return;
                        const x = lastEvt.clientX;
                        const y = lastEvt.clientY;
                        const nx = (x / Math.max(window.innerWidth, 1)) - 0.5;
                        const ny = (y / Math.max(window.innerHeight, 1)) - 0.5;
                        root.style.setProperty('--px', (nx * 36).toFixed(1) + 'px');
                        root.style.setProperty('--py', (ny * 28).toFixed(1) + 'px');

                        const card = lastEvt.target && lastEvt.target.closest ? lastEvt.target.closest('.glass-spot') : null;
                        if (card) {
                            const rect = card.getBoundingClientRect();
                            card.style.setProperty('--mx', (x - rect.left).toFixed(0) + 'px');
                            card.style.setProperty('--my', (y - rect.top).toFixed(0) + 'px');
                        }
                    });
                }, { passive: true });
            }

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
            const ref = this.activeTab === 'catalog' ? this.$refs.catalogSearch : this.$refs.photoSearch;
            if (ref) {
                ref.focus();
                if (typeof ref.select === 'function') ref.select();
            }
        },

        scrollToTop() {
            window.scrollTo({ top: 0, behavior: 'smooth' });
        },

        setPreferPng(val) {
            this.preferPng = !!val;
            localStorage.setItem('prefer_png', String(this.preferPng));
            this.imgFallback = {};
        },

        themeLabel(theme) {
            const found = THEME_LIST.find(t => t.id === theme);
            return found ? found.label : this.themeLabelFallback();
        },

        themeLabelFallback() {
            const found = THEME_LIST.find(t => t.id === DEFAULT_THEME);
            return found ? found.label : DEFAULT_THEME;
        },

        setTheme(theme) {
            if (!THEME_LIST.some(t => t.id === theme) || this.uiTheme === theme) return;
            const prev = this.uiTheme;
            this.uiTheme = theme;
            localStorage.setItem('ui_theme', theme);
            const root = document.documentElement;
            if (theme === 'lite' || prev === 'lite') {
                root.classList.remove('theme-switching');
                root.dataset.theme = theme;
                root.style.setProperty('--px', '0px');
                root.style.setProperty('--py', '0px');
            } else {
                root.classList.add('theme-switching');
                root.dataset.theme = theme;
                setTimeout(() => root.classList.remove('theme-switching'), 420);
            }
            this.showToast(`Тема: ${this.themeLabel(theme)}`);
        },

        cycleTheme() {
            const order = THEME_LIST.map(t => t.id);
            const idx = order.indexOf(this.uiTheme);
            this.setTheme(order[(idx + 1) % order.length]);
        },

        setModalBgMode(mode) {
            if (!['glass', 'checker', 'light'].includes(mode)) return;
            this.modalBgMode = mode;
            localStorage.setItem('modal_bg_mode', mode);
        },

        _angleOrder(angle, scope) {
            if (!angle) return [];
            const ver = angle.version || 0;
            const webp = angle.thumb_webp_path ? { kind: 'webp', url: '/storage/thumbs/' + angle.thumb_webp_path + '?v=' + ver } : null;
            const png = angle.png_path ? { kind: 'png', url: '/storage/originals/' + angle.png_path + '?v=' + ver } : null;
            const thumb = angle.thumb_path ? { kind: 'thumb', url: '/storage/thumbs/' + angle.thumb_path + '?v=' + ver } : null;
            const jpg = angle.jpg_path ? { kind: 'jpg', url: '/storage/originals/' + angle.jpg_path + '?v=' + ver } : null;

            if (scope === 'modal') {
                if (this.modalFormat === 'png') return [png, webp, thumb, jpg].filter(Boolean);
                return [jpg, thumb, png, webp].filter(Boolean);
            }
            if (this.preferPng) return [webp, png, thumb, jpg].filter(Boolean);
            return [thumb, webp, png, jpg].filter(Boolean);
        },

        _activeAngleAsset(angle, scope = 'grid') {
            const list = this._angleOrder(angle, scope);
            if (!list.length) return null;
            const key = scope + ':' + angle.id + ':' + (scope === 'modal' ? this.modalFormat : (this.preferPng ? 'p' : 't'));
            const idx = this.imgFallback[key] || 0;
            if (idx >= list.length) return null;
            return list[idx];
        },

        getAngleSrc(angle, scope = 'grid') {
            const asset = this._activeAngleAsset(angle, scope);
            return asset ? asset.url : '';
        },

        isAngleCutout(angle, scope = 'grid') {
            const asset = this._activeAngleAsset(angle, scope);
            return !!asset && (asset.kind === 'png' || asset.kind === 'webp');
        },

        onAngleImgError(angle, scope = 'grid') {
            if (!angle) return;
            const list = this._angleOrder(angle, scope);
            const key = scope + ':' + angle.id + ':' + (scope === 'modal' ? this.modalFormat : (this.preferPng ? 'p' : 't'));
            const nextIdx = (this.imgFallback[key] || 0) + 1;
            if (nextIdx <= list.length) {
                this.imgFallback = { ...this.imgFallback, [key]: nextIdx };
            }
        },

        hasAnyAngleAsset(prod) {
            return !!(prod && prod.angles && prod.angles.length > 0 && this.getAngleSrc(prod.angles[0], 'grid'));
        },

        triggerCartBump(kind = 'photo') {
            if (kind === 'catalog') {
                this.catalogCartBump = false;
                if (this._catalogCartBumpTimer) clearTimeout(this._catalogCartBumpTimer);
                requestAnimationFrame(() => {
                    this.catalogCartBump = true;
                    this._catalogCartBumpTimer = setTimeout(() => { this.catalogCartBump = false; }, 380);
                });
            } else {
                this.cartBump = false;
                if (this._cartBumpTimer) clearTimeout(this._cartBumpTimer);
                requestAnimationFrame(() => {
                    this.cartBump = true;
                    this._cartBumpTimer = setTimeout(() => { this.cartBump = false; }, 380);
                });
            }
        },

        async init() {
            this.bindCarouselDragListeners();
            this.bindGlassEffects();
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
                if (!res.ok) {
                    throw new Error(data.detail || 'Ошибка входа');
                }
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

        async fetchCategories() {
            const res = await fetch('/api/categories');
            if (res.status === 401) { this.handleUnauthorized(); return; }
            if (!res.ok) return;
            const data = await res.json();
            this.categoryTree = data.tree;
            this.dictionary = data.dictionary;
            if (data.stats) {
                this.catalogStats = data.stats;
            }
        },

        async fetchProducts() {
            this.loading = true;
            try {
                const params = new URLSearchParams({
                    q: this.searchQuery,
                    skus: this.activeSkuList,
                    cat1: this.selectedCat1,
                    cat2: this.selectedCat2,
                    cat3: this.selectedCat3,
                    incomplete_only: this.incompleteOnly,
                    sort: this.sortBy,
                    page: this.page,
                    limit: this.limit
                });
                const res = await fetch('/api/products?' + params.toString());
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) throw new Error('HTTP ' + res.status);
                const data = await res.json();
                this.products = data.items || [];
                this.totalProducts = data.total || 0;
                this.unmatchedSkus = Array.isArray(data.unmatched_skus) ? data.unmatched_skus : [];
            } catch (e) {
                alert('Ошибка загрузки каталога: ' + e.message);
            } finally {
                this.loading = false;
            }
        },

        async fetchRecentMedia() {
            try {
                const res = await fetch('/api/recent-media?limit=50');
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (res.ok) {
                    const data = await res.json();
                    this.recentMedia = data.items || [];
                }
            } catch {
                // не мешаем работе каталога при кратковременном сбое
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
                // не мешаем работе каталога при кратковременном сбое
            }
        },

        // ---- Методы вкладки Каталог (PDF) ----
        catalogFileUrl(cat) {
            if (!cat || !cat.filename) return '';
            return '/storage/catalogs/' + encodeURIComponent(cat.filename) + '?v=' + (cat.version || 0);
        },

        formatDateOnly(ts) {
            if (!ts) return '';
            const d = new Date(ts * 1000);
            const pad = n => String(n).padStart(2, '0');
            return `${pad(d.getDate())}.${pad(d.getMonth() + 1)}.${d.getFullYear()}`;
        },

        formatPagesShort(pages) {
            return (pages === null || pages === undefined) ? '— стр.' : `${pages} стр.`;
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

        catalogCardCodeClass(series) {
            const len = String(series || '').length;
            if (len <= 3) return 'text-xl';
            if (len <= 5) return 'text-base';
            if (len <= 8) return 'text-sm';
            if (len <= 12) return 'text-xs';
            return 'text-[10px]';
        },

        catalogMiniCodeClass(series) {
            const len = String(series || '').length;
            if (len <= 3) return 'text-xs';
            if (len <= 6) return 'text-[10px]';
            return 'text-[8px]';
        },

        async fetchCatalogSections() {
            try {
                const res = await fetch('/api/catalogs/sections');
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) return;
                const data = await res.json();
                this.catalogSections = data.sections || [];
                if (data.stats) this.catalogPdfStats = data.stats;
            } catch {
                // игнорируем кратковременный сбой
            }
        },

        async fetchCatalogs() {
            this.catalogLoading = true;
            try {
                const params = new URLSearchParams({
                    q: this.catalogSearchQuery,
                    section: this.selectedSection,
                    sort: this.catalogSort,
                    page: this.catalogPage,
                    limit: this.catalogLimit
                });
                const res = await fetch('/api/catalogs?' + params.toString());
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) throw new Error('HTTP ' + res.status);
                const data = await res.json();
                this.catalogItems = data.items || [];
                this.totalCatalogs = data.total || 0;
            } catch (e) {
                alert('Ошибка загрузки PDF-каталогов: ' + e.message);
            } finally {
                this.catalogLoading = false;
            }
        },

        async fetchRecentCatalogs() {
            try {
                const res = await fetch('/api/catalogs/recent?limit=50');
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (res.ok) {
                    const data = await res.json();
                    this.recentCatalogs = data.items || [];
                }
            } catch {
                // игнорируем
            }
        },

        async refreshCatalogTopPanel() {
            await Promise.all([
                this.fetchCatalogSections(),
                this.fetchRecentCatalogs(),
                this.fetchCatalogs(),
                this.fetchActivityLog()
            ]);
        },

        selectSection(name) {
            this.selectedSection = name;
            this.catalogPage = 1;
            this.fetchCatalogs();
        },

        resetCatalogFilters() {
            this.catalogSearchQuery = '';
            this.selectedSection = '';
            this.catalogPage = 1;
            this.fetchCatalogs();
        },

        setCatalogSort(mode) {
            if (this.catalogSort === mode) return;
            this.catalogSort = mode;
            this.catalogPage = 1;
            this.fetchCatalogs();
        },

        setCatalogLimit(val) {
            if (this.catalogLimit === val) return;
            this.catalogLimit = val;
            localStorage.setItem('pdf_catalog_limit', String(val));
            this.catalogPage = 1;
            this.fetchCatalogs();
        },

        async openFullCatalogModal() {
            this.fullCatalogModalOpen = true;
            await this.fetchFullCatalog();
        },

        async fetchFullCatalog() {
            this.fullCatalogLoading = true;
            this.fullCatalogError = '';
            try {
                const res = await fetch('/api/catalogs/full');
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this.fullCatalog = data;
                if (data.error) this.fullCatalogError = data.error;
            } catch (e) {
                this.fullCatalogError = 'Не удалось получить сведения о файле: ' + e.message;
            } finally {
                this.fullCatalogLoading = false;
            }
        },

        fullCatalogDownloadUrl() {
            if (!this.fullCatalog || !this.fullCatalog.exists || !this.fullCatalog.filename) return '';
            return '/storage/full-catalog/' + encodeURIComponent(this.fullCatalog.filename) + '?v=' + (this.fullCatalog.version || 0);
        },

        fullCatalogSegments() {
            const p = this.fullCatalog && this.fullCatalog.version_parts;
            if (p) {
                return [
                    { key: 'designer',  cls: 'ver-seg-1', value: p.designer,  title: 'Дизайнер',  note: p.designer_name },
                    { key: 'brandbook', cls: 'ver-seg-2', value: p.brandbook, title: 'Брендбук',  note: 'версия ' + p.brandbook },
                    { key: 'year',      cls: 'ver-seg-3', value: p.year,      title: 'Год',       note: p.year_full + ' г.' },
                    { key: 'reserve',   cls: 'ver-seg-4', value: p.reserve,   title: 'Резерв',    note: 'служебный' },
                    { key: 'month',     cls: 'ver-seg-5', value: p.month,     title: 'Месяц',     note: p.month_name },
                    { key: 'day',       cls: 'ver-seg-6', value: p.day,       title: 'День',      note: p.day + '-е число' }
                ];
            }
            return [
                { key: 'designer',  cls: 'ver-seg-1', value: 'M',  title: 'Дизайнер',  note: 'Максим' },
                { key: 'brandbook', cls: 'ver-seg-2', value: '03', title: 'Брендбук',  note: 'версия 03' },
                { key: 'year',      cls: 'ver-seg-3', value: '26', title: 'Год',       note: '2026 г.' },
                { key: 'reserve',   cls: 'ver-seg-4', value: '00', title: 'Резерв',    note: 'служебный' },
                { key: 'month',     cls: 'ver-seg-5', value: '12', title: 'Месяц',     note: 'декабрь' },
                { key: 'day',       cls: 'ver-seg-6', value: '21', title: 'День',      note: '21-е число' }
            ];
        },

        formatTimeOnly(ts) {
            if (!ts) return '';
            const d = new Date(ts * 1000);
            const pad = n => String(n).padStart(2, '0');
            return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
        },

        // ---- Плавный тултип описания PDF ----
        showPdfTooltip(cat, event) {
            if (!cat || !cat.description || this.carouselDragging || this.hasOpenOverlay) {
                this.hidePdfTooltip();
                return;
            }
            const target = event && event.currentTarget;
            if (!target) return;
            if (this._pdfTooltipTimer) {
                clearTimeout(this._pdfTooltipTimer);
                this._pdfTooltipTimer = null;
            }
            this._pdfTooltipTimer = setTimeout(() => {
                this._pdfTooltipTimer = null;
                if (this.carouselDragging || this.hasOpenOverlay || !target.isConnected) return;
                const rect = target.getBoundingClientRect();
                if (rect.width === 0 && rect.height === 0) return;

                const margin = 12;
                const gap = 12;
                const cardCenterX = rect.left + rect.width / 2;
                const estW = Math.min(460, Math.max(260, window.innerWidth - margin * 2));
                let left = cardCenterX - estW / 2;
                left = Math.max(margin, Math.min(left, window.innerWidth - estW - margin));

                const placeBelow = rect.top < 170;
                const top = placeBelow ? (rect.bottom + gap) : (rect.top - gap);
                const initArrowX = Math.max(22, Math.min(cardCenterX - left, estW - 22));

                this.pdfTooltip = {
                    visible: true,
                    title: cat.display_title || ('Серия ' + cat.series),
                    section: cat.section || '',
                    text: cat.description,
                    left: Math.round(left),
                    top: Math.round(top),
                    arrowX: Math.round(initArrowX),
                    placement: placeBelow ? 'bottom' : 'top'
                };

                this.$nextTick(() => {
                    const tip = this.$refs.pdfTooltipEl;
                    if (!tip || !this.pdfTooltip.visible) return;
                    const tipRect = tip.getBoundingClientRect();
                    let adjLeft = cardCenterX - tipRect.width / 2;
                    adjLeft = Math.max(margin, Math.min(adjLeft, window.innerWidth - tipRect.width - margin));
                    let adjTop;
                    let placement = 'top';
                    if (rect.top >= tipRect.height + margin + gap) {
                        adjTop = rect.top - tipRect.height - gap;
                        placement = 'top';
                    } else if (window.innerHeight - rect.bottom >= tipRect.height + margin + gap) {
                        adjTop = rect.bottom + gap;
                        placement = 'bottom';
                    } else {
                        adjTop = Math.max(margin, Math.min(rect.top + 8, window.innerHeight - tipRect.height - margin));
                        placement = 'top';
                    }
                    const arrowX = Math.max(22, Math.min(cardCenterX - adjLeft, tipRect.width - 22));
                    this.pdfTooltip.left = Math.round(adjLeft);
                    this.pdfTooltip.top = Math.round(adjTop);
                    this.pdfTooltip.arrowX = Math.round(arrowX);
                    this.pdfTooltip.placement = placement;
                });
            }, 280);
        },

        hidePdfTooltip() {
            if (this._pdfTooltipTimer) {
                clearTimeout(this._pdfTooltipTimer);
                this._pdfTooltipTimer = null;
            }
            if (this.pdfTooltip && this.pdfTooltip.visible) {
                this.pdfTooltip.visible = false;
            }
        },

        // ---- Интерактивная карта каталога (Раздел → Описание → Серии) ----
        async openCatalogMap() {
            this.hidePdfTooltip();
            this.catalogMapOpen = true;
            await this.fetchCatalogMap();
        },

        async fetchCatalogMap() {
            this.catalogMapLoading = true;
            this.catalogMapError = '';
            try {
                const res = await fetch('/api/catalogs/map');
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this.catalogMapSections = data.sections || [];
                this.catalogMapStats = data.stats || {
                    total_sections: this.catalogMapSections.length,
                    total_groups: 0,
                    total_catalogs: 0
                };
                // При первом открытии разворачиваем все разделы (если их не слишком много)
                if (Object.keys(this.catalogMapExpanded).length === 0 && this.catalogMapSections.length <= 12) {
                    const next = {};
                    for (const s of this.catalogMapSections) next[s.name] = true;
                    this.catalogMapExpanded = next;
                }
            } catch (e) {
                this.catalogMapError = e.message;
            } finally {
                this.catalogMapLoading = false;
            }
        },

        toggleMapSection(name) {
            this.catalogMapExpanded = {
                ...this.catalogMapExpanded,
                [name]: !this.isMapSectionExpanded(name)
            };
        },

        isMapSectionExpanded(name) {
            if ((this.catalogMapQuery || '').trim()) return true;
            return !!this.catalogMapExpanded[name];
        },

        expandAllMapSections(expand) {
            const next = {};
            for (const s of this.catalogMapSections) next[s.name] = !!expand;
            this.catalogMapExpanded = next;
        },

        get filteredCatalogMapSections() {
            const rawQ = (this.catalogMapQuery || '').trim().toUpperCase();
            if (!rawQ) return this.catalogMapSections;
            const out = [];
            for (const sec of this.catalogMapSections) {
                const secMatch = (sec.name || '').toUpperCase().includes(rawQ);
                const groups = [];
                for (const grp of (sec.groups || [])) {
                    const descMatch = (grp.description || '').toUpperCase().includes(rawQ);
                    if (secMatch || descMatch) {
                        groups.push(grp);
                    } else {
                        const matchedItems = (grp.items || []).filter(item =>
                            (item.series || '').toUpperCase().includes(rawQ) ||
                            (item.display_title || '').toUpperCase().includes(rawQ)
                        );
                        if (matchedItems.length > 0) {
                            groups.push({ ...grp, count: matchedItems.length, items: matchedItems });
                        }
                    }
                }
                if (groups.length > 0) {
                    const count = groups.reduce((acc, g) => acc + g.items.length, 0);
                    const total_pages = groups.reduce(
                        (acc, g) => acc + g.items.reduce((a, it) => a + Number(it.page_count || 0), 0),
                        0
                    );
                    out.push({ ...sec, count, total_pages, groups });
                }
            }
            return out;
        },

        openCatalogPreview(cat) {
            this.hidePdfTooltip();
            this.activeCatalog = cat;
        },

        closeCatalogPreview() {
            this.activeCatalog = null;
        },

        async openCatalogById(catalogId) {
            try {
                const res = await fetch(`/api/catalogs/${catalogId}`);
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) throw new Error('PDF-каталог не найден');
                const cat = await res.json();
                this.openCatalogPreview(cat);
            } catch (e) {
                alert(e.message);
            }
        },

        async syncCatalogsNow() {
            this.catalogSyncing = true;
            try {
                const res = await fetch('/api/catalogs/sync', { method: 'POST' });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this.catalogSyncReport = data;
                if (data.full_catalog) {
                    this.fullCatalog = data.full_catalog;
                }
                const tasks = [
                    this.fetchCatalogSections(),
                    this.fetchCatalogs(),
                    this.fetchRecentCatalogs(),
                    this.fetchActivityLog(),
                    this.validateCatalogCart()
                ];
                if (this.catalogMapOpen) tasks.push(this.fetchCatalogMap());
                await Promise.all(tasks);
            } catch (e) {
                alert('Ошибка синхронизации PDF: ' + e.message);
            } finally {
                this.catalogSyncing = false;
            }
        },

        confirmDeleteCatalog(cat) {
            this.catalogToDelete = cat;
        },

        async deleteCatalog() {
            if (!this.catalogToDelete) return;
            this.deletingCatalog = true;
            const target = this.catalogToDelete;
            try {
                const res = await fetch(`/api/catalogs/${target.id}`, { method: 'DELETE' });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) {
                    const err = await res.json().catch(() => ({}));
                    throw new Error(err.detail || 'Ошибка удаления PDF');
                }
                this.catalogCart = this.catalogCart.filter(i => i.catalog_id !== target.id);
                this.saveCatalogCart();
                if (this.activeCatalog && this.activeCatalog.id === target.id) {
                    this.closeCatalogPreview();
                }
                this.catalogToDelete = null;
                this.showToast(`Удалён: ${target.display_title}`);
                const tasks = [
                    this.fetchCatalogSections(),
                    this.fetchCatalogs(),
                    this.fetchRecentCatalogs(),
                    this.fetchActivityLog()
                ];
                if (this.catalogMapOpen) tasks.push(this.fetchCatalogMap());
                await Promise.all(tasks);
            } catch (e) {
                alert('Не удалось удалить PDF: ' + e.message);
            } finally {
                this.deletingCatalog = false;
            }
        },

        // Отдельная корзина PDF
        saveCatalogCart() {
            localStorage.setItem('catalog_cart', JSON.stringify(this.catalogCart));
            this.triggerCartBump('catalog');
        },
        isCatalogInCart(catalogId) {
            return this.catalogCart.some(i => i.catalog_id === catalogId);
        },
        toggleCatalogInCart(cat) {
            if (this.isCatalogInCart(cat.id)) {
                this.catalogCart = this.catalogCart.filter(i => i.catalog_id !== cat.id);
            } else {
                this.catalogCart.push({
                    catalog_id: cat.id,
                    series: cat.series,
                    section: cat.section,
                    description: cat.description || '',
                    display_title: cat.display_title,
                    download_name: cat.download_name,
                    file_size: cat.file_size,
                    size_human: cat.size_human,
                    page_count: cat.page_count,
                    file_mtime: cat.file_mtime
                });
            }
            this.saveCatalogCart();
        },
        removeFromCatalogCart(catalogId) {
            this.catalogCart = this.catalogCart.filter(i => i.catalog_id !== catalogId);
            this.saveCatalogCart();
        },
        clearCatalogCart() {
            this.catalogCart = [];
            this.saveCatalogCart();
        },
        catalogCartTotalPages() {
            return this.catalogCart.reduce((acc, i) => acc + Number(i.page_count || 0), 0);
        },
        catalogCartTotalSize() {
            return this.catalogCart.reduce((acc, i) => acc + Number(i.file_size || 0), 0);
        },
        async validateCatalogCart() {
            if (!this.catalogCart.length) return;
            try {
                const res = await fetch('/api/catalogs/cart/validate', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ catalog_ids: this.catalogCart.map(i => i.catalog_id) })
                });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) return;
                const data = await res.json();
                if (Array.isArray(data.items)) {
                    const prevLen = this.catalogCart.length;
                    this.catalogCart = data.items;
                    this.saveCatalogCart();
                    if (data.items.length < prevLen) {
                        this.showToast(`Корзина PDF очищена от удалённых файлов (${prevLen - data.items.length})`);
                    }
                }
            } catch {
                // игнорируем
            }
        },
        async downloadCatalogCart() {
            this.catalogExporting = true;
            try {
                const check = await fetch('/api/me');
                if (check.status === 401) { this.handleUnauthorized(); return; }
                if (!check.ok) throw new Error('HTTP ' + check.status);

                const form = document.createElement('form');
                form.method = 'POST';
                form.action = '/api/catalogs/export/download';
                form.style.display = 'none';
                const fields = {
                    catalog_ids: JSON.stringify(this.catalogCart.map(i => i.catalog_id)),
                    group_by_section: this.groupCatalogBySection ? 'true' : 'false'
                };
                for (const [k, v] of Object.entries(fields)) {
                    const input = document.createElement('input');
                    input.type = 'hidden';
                    input.name = k;
                    input.value = v;
                    form.appendChild(input);
                }
                document.body.appendChild(form);
                form.submit();
                form.remove();
            } catch (e) {
                alert('Не удалось скачать архив PDF: ' + e.message);
            } finally {
                setTimeout(() => { this.catalogExporting = false; }, 1200);
            }
        },

        async refreshTopPanel() {
            await Promise.all([this.fetchRecentMedia(), this.fetchActivityLog()]);
        },

        async validateCart() {
            if (!this.cart.length) return;
            try {
                const res = await fetch('/api/cart/validate', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ angle_ids: this.cart.map(i => i.angle_id) })
                });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) return;
                const data = await res.json();
                if (Array.isArray(data.items)) {
                    const prevLen = this.cart.length;
                    this.cart = data.items;
                    this.saveCart();
                    if (data.items.length < prevLen) {
                        this.showToast(`Корзина очищена от удалённых фото (${prevLen - data.items.length})`);
                    }
                }
            } catch {
                // игнорируем сетевую ошибку при тихой проверке
            }
        },

        onSearchInput() {
            if (this.activeSkuList.trim()) {
                this.activeSkuList = '';
                this.unmatchedSkus = [];
            }
            this.page = 1;
            this.fetchProducts();
        },

        selectCategory(c1, c2, c3) {
            this.selectedCat1 = c1;
            this.selectedCat2 = c2;
            this.selectedCat3 = c3;
            this.page = 1;
            this.fetchProducts();
        },

        resetFilters() {
            this.searchQuery = '';
            this.incompleteOnly = false;
            this.activeSkuList = '';
            this.skuListText = '';
            this.unmatchedSkus = [];
            this.selectCategory('', '', '');
        },

        applySkuList() {
            this.activeSkuList = this.skuListText;
            this.searchQuery = '';
            this.page = 1;
            this.listModalOpen = false;
            this.fetchProducts();
        },

        clearSkuList() {
            this.skuListText = '';
            this.activeSkuList = '';
            this.unmatchedSkus = [];
            this.page = 1;
            this.listModalOpen = false;
            this.fetchProducts();
        },

        async addAllFoundToCart() {
            if (!this.activeSkuList.trim()) return;
            this.addingAllFound = true;
            try {
                let p = 1;
                let added = 0;
                let total = Infinity;
                while ((p - 1) * 200 < total) {
                    const params = new URLSearchParams({
                        skus: this.activeSkuList,
                        cat1: this.selectedCat1,
                        cat2: this.selectedCat2,
                        cat3: this.selectedCat3,
                        incomplete_only: this.incompleteOnly,
                        sort: this.sortBy,
                        page: p,
                        limit: 200
                    });
                    const res = await fetch('/api/products?' + params.toString());
                    if (res.status === 401) { this.handleUnauthorized(); return; }
                    if (!res.ok) throw new Error('HTTP ' + res.status);
                    const data = await res.json();
                    total = data.total || 0;
                    const items = data.items || [];
                    if (!items.length) break;
                    for (const prod of items) {
                        for (const a of (prod.angles || [])) {
                            if (!this.isAngleInCart(a.id)) {
                                this.cart.push({
                                    angle_id: a.id,
                                    sku: prod.sku,
                                    angle_num: a.angle_num,
                                    has_jpg: !!a.jpg_path,
                                    has_png: !!a.png_path
                                });
                                added++;
                            }
                        }
                    }
                    p++;
                }
                this.saveCart();
                this.showToast(added > 0 ? `Добавлено ракурсов: ${added}` : 'Все найденные уже в корзине');
            } catch (e) {
                alert('Не удалось добавить выборку: ' + e.message);
            } finally {
                this.addingAllFound = false;
            }
        },

        isProductIncomplete(prod) {
            return (prod.angles || []).some(a => !a.jpg_path || !a.png_path);
        },

        categoryBreadcrumb(prod) {
            const parts = [prod.cat_level1, prod.cat_level2, prod.cat_level3].filter(Boolean);
            return parts.map(code => this.dictionary[code] || code).join(' / ');
        },

        openModal(prod) {
            this.activeProduct = prod;
            this.renameOpen = false;
            this.renameError = '';
            this.renameValue = prod.sku;
            const hasPng = (prod.angles || []).some(a => !!a.png_path);
            this.modalFormat = hasPng ? 'png' : 'jpg';
        },

        closeModal() {
            this.activeProduct = null;
            this.renameOpen = false;
            this.renameError = '';
        },

        async openProductById(productId) {
            try {
                const res = await fetch(`/api/products/${productId}`);
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) throw new Error('Товар не найден');
                const prod = await res.json();
                this.openModal(prod);
            } catch (e) {
                alert(e.message);
            }
        },

        // Переименование серии
        openRename() {
            if (!this.activeProduct) return;
            this.renameValue = this.activeProduct.sku;
            this.renameError = '';
            this.renameOpen = true;
        },

        async submitRename() {
            if (!this.activeProduct) return;
            this.renaming = true;
            this.renameError = '';
            const targetId = this.activeProduct.id;
            try {
                const res = await fetch(`/api/products/${targetId}/rename`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ new_sku: this.renameValue })
                });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    throw new Error(data.detail || ('HTTP ' + res.status));
                }
                const updated = data.product;
                this.activeProduct = updated;
                this.renameOpen = false;

                // Обновляем SKU в корзине
                const updatedIds = new Set((updated.angles || []).map(a => a.id));
                this.cart = this.cart.map(item =>
                    updatedIds.has(item.angle_id) ? { ...item, sku: updated.sku } : item
                );
                this.saveCart();

                this.showToast(`Переименовано: ${updated.sku}`);
                await Promise.all([
                    this.fetchProducts(),
                    this.fetchCategories(),
                    this.refreshTopPanel()
                ]);
            } catch (e) {
                this.renameError = e.message;
            } finally {
                this.renaming = false;
            }
        },

        // Перестановка ракурсов
        async moveAngle(idx, delta) {
            if (!this.activeProduct) return;
            const newIdx = idx + delta;
            const list = [...this.activeProduct.angles];
            if (newIdx < 0 || newIdx >= list.length) return;
            const [moved] = list.splice(idx, 1);
            list.splice(newIdx, 0, moved);
            await this.persistAngleOrder(list.map(a => a.id));
        },

        async makeAngleFirst(idx) {
            if (!this.activeProduct || idx <= 0) return;
            const list = [...this.activeProduct.angles];
            const [moved] = list.splice(idx, 1);
            list.unshift(moved);
            await this.persistAngleOrder(list.map(a => a.id));
        },

        async persistAngleOrder(angleIds) {
            if (!this.activeProduct) return;
            this.reordering = true;
            const targetId = this.activeProduct.id;
            try {
                const res = await fetch(`/api/products/${targetId}/reorder`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ angle_ids: angleIds })
                });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));

                const updated = data.product;
                this.activeProduct = updated;
                // Мгновенно обновляем карточку в сетке и в ленте новинок
                this.products = this.products.map(p => p.id === targetId ? updated : p);
                this.recentMedia = this.recentMedia.map(p =>
                    p.id === targetId ? { ...updated, recent_meta: p.recent_meta } : p
                );
                this.showToast('Порядок ракурсов сохранён');
                this.fetchActivityLog();
            } catch (e) {
                alert('Не удалось изменить порядок: ' + e.message);
            } finally {
                this.reordering = false;
            }
        },

        // Удаление серии
        confirmDeleteSeries(prod) {
            this.productToDelete = prod;
        },

        async deleteSeries() {
            if (!this.productToDelete) return;
            this.deleting = true;
            const target = this.productToDelete;
            try {
                const res = await fetch(`/api/products/${target.id}`, { method: 'DELETE' });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) {
                    const err = await res.json().catch(() => ({}));
                    throw new Error(err.detail || 'Ошибка удаления');
                }

                const removedAngleIds = new Set((target.angles || []).map(a => a.id));
                this.cart = this.cart.filter(item => !removedAngleIds.has(item.angle_id));
                this.saveCart();

                if (this.activeProduct && this.activeProduct.id === target.id) {
                    this.closeModal();
                }

                this.productToDelete = null;
                this.showToast(`Удалена серия: ${target.sku}`);
                await Promise.all([
                    this.fetchProducts(),
                    this.fetchCategories(),
                    this.refreshTopPanel()
                ]);
            } catch (e) {
                alert('Не удалось удалить серию: ' + e.message);
            } finally {
                this.deleting = false;
            }
        },

        // Удаление одного фото/ракурса
        confirmDeleteAngle(prod, angle) {
            this.angleToDelete = { product: prod, angle: angle };
        },

        async deleteSingleAngle() {
            if (!this.angleToDelete) return;
            this.deletingAngle = true;
            const { product, angle } = this.angleToDelete;
            try {
                const res = await fetch(`/api/angles/${angle.id}`, { method: 'DELETE' });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || 'Ошибка удаления фото');

                this.cart = this.cart.filter(item => item.angle_id !== angle.id);
                this.saveCart();
                this.angleToDelete = null;

                if (data.product_deleted) {
                    if (this.activeProduct && this.activeProduct.id === product.id) {
                        this.closeModal();
                    }
                    this.showToast(`Карточка ${product.sku} удалена`);
                } else if (data.product) {
                    this.activeProduct = data.product;
                    this.showToast('Фото удалено');
                }

                await Promise.all([
                    this.fetchProducts(),
                    this.fetchCategories(),
                    this.refreshTopPanel()
                ]);
            } catch (e) {
                alert('Не удалось удалить фото: ' + e.message);
            } finally {
                this.deletingAngle = false;
            }
        },

        // Форматирование дат и бейджей
        formatDateTime(ts) {
            if (!ts) return '';
            const d = new Date(ts * 1000);
            const pad = n => String(n).padStart(2, '0');
            return `${pad(d.getDate())}.${pad(d.getMonth() + 1)}.${d.getFullYear()} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
        },
        formatShortDate(ts) {
            if (!ts) return '';
            const d = new Date(ts * 1000);
            const pad = n => String(n).padStart(2, '0');
            return `${pad(d.getDate())}.${pad(d.getMonth() + 1)} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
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
        },
        recentBadgeLabel(badge) {
            const map = {
                new: 'Новое',
                recent: 'Ранее'
            };
            return map[badge] || 'Ранее';
        },
        recentBadgeClass(badge) {
            const map = {
                new: 'pill-emerald-solid',
                updated: 'pill-sky-solid',
                mixed: 'pill-violet-solid',
                recent: 'pill-slate-solid'
            };
            return map[badge] || 'pill-slate-solid';
        },

        // Логика корзины
        saveCart() {
            localStorage.setItem('media_cart', JSON.stringify(this.cart));
            this.triggerCartBump('photo');
        },
        isAngleInCart(angleId) {
            return this.cart.some(i => i.angle_id === angleId);
        },
        isSeriesInCart(prod) {
            return prod.angles.length > 0 && prod.angles.every(a => this.isAngleInCart(a.id));
        },
        toggleAngleInCart(prod, angle) {
            if (this.isAngleInCart(angle.id)) {
                this.cart = this.cart.filter(i => i.angle_id !== angle.id);
            } else {
                this.cart.push({
                    angle_id: angle.id,
                    sku: prod.sku,
                    angle_num: angle.angle_num,
                    has_jpg: !!angle.jpg_path,
                    has_png: !!angle.png_path
                });
            }
            this.saveCart();
        },
        toggleSeriesInCart(prod) {
            if (this.isSeriesInCart(prod)) {
                const ids = new Set(prod.angles.map(a => a.id));
                this.cart = this.cart.filter(i => !ids.has(i.angle_id));
            } else {
                prod.angles.forEach(a => {
                    if (!this.isAngleInCart(a.id)) {
                        this.cart.push({
                            angle_id: a.id,
                            sku: prod.sku,
                            angle_num: a.angle_num,
                            has_jpg: !!a.jpg_path,
                            has_png: !!a.png_path
                        });
                    }
                });
            }
            this.saveCart();
        },
        removeFromCart(angleId) {
            this.cart = this.cart.filter(i => i.angle_id !== angleId);
            this.saveCart();
        },
        clearCart() {
            this.cart = [];
            this.saveCart();
        },

        async downloadCart() {
            this.exporting = true;
            try {
                const check = await fetch('/api/me');
                if (check.status === 401) { this.handleUnauthorized(); return; }
                if (!check.ok) throw new Error('HTTP ' + check.status);

                const form = document.createElement('form');
                form.method = 'POST';
                form.action = '/api/export/download';
                form.style.display = 'none';
                const fields = {
                    angle_ids: JSON.stringify(this.cart.map(i => i.angle_id)),
                    format_choice: this.exportFormat,
                    group_by_sku: this.groupBySku ? 'true' : 'false'
                };
                for (const [k, v] of Object.entries(fields)) {
                    const input = document.createElement('input');
                    input.type = 'hidden';
                    input.name = k;
                    input.value = v;
                    form.appendChild(input);
                }
                document.body.appendChild(form);
                form.submit();
                form.remove();
            } catch (e) {
                alert('Не удалось скачать архив: ' + e.message);
            } finally {
                setTimeout(() => { this.exporting = false; }, 1200);
            }
        },

        // Загрузка файлов (/upload-items)
        handleDrop(e) {
            this.dragOver = false;
            if (e.dataTransfer.files.length) {
                this.uploadFiles(e.dataTransfer.files);
            }
        },
        handleFileSelect(e) {
            if (e.target.files.length) {
                this.uploadFiles(e.target.files);
                e.target.value = '';
            }
        },
        async uploadFiles(fileList) {
            this.uploading = true;
            this.uploadReport = null;
            const formData = new FormData();
            const mtimes = [];

            for (let i = 0; i < fileList.length; i++) {
                formData.append('files', fileList[i]);
                mtimes.push(fileList[i].lastModified);
            }
            formData.append('mtimes', JSON.stringify(mtimes));

            try {
                const res = await fetch('/api/upload', {
                    method: 'POST',
                    body: formData
                });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) {
                    const err = await res.json().catch(() => ({}));
                    throw new Error(err.detail || ('HTTP ' + res.status));
                }
                this.uploadReport = await res.json();
                await this.fetchCategories();
            } catch (e) {
                alert('Ошибка загрузки: ' + e.message);
            } finally {
                this.uploading = false;
            }
        },

        async saveDictionary() {
            if (!this.dictPrefix.trim()) return;
            try {
                const res = await fetch('/api/dictionary', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ prefix: this.dictPrefix, title: this.dictTitle })
                });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) {
                    const err = await res.json().catch(() => ({}));
                    throw new Error(err.detail || ('HTTP ' + res.status));
                }
                this.dictPrefix = '';
                this.dictTitle = '';
                await this.fetchCategories();
            } catch (e) {
                alert('Ошибка сохранения словаря: ' + e.message);
            }
        }
    };
}
