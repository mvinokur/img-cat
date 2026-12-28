/* ============================================================================
 * frontend/assets/js/catalogs.js — Вкладка «Каталог» (PDF), предпросмотр,
 * отдельная корзина PDF, синхронизация, полный каталог и тултип описания.
 * ============================================================================ */

window.createCatalogsSlice = function () {
    const savedCatSidebar = localStorage.getItem('catalog_sidebar_open');
    const defaultCatSidebar = savedCatSidebar === null ? (window.innerWidth >= 768) : (savedCatSidebar === 'true');
    const savedPdfLimit = parseInt(localStorage.getItem('pdf_catalog_limit') || '48', 10);

    return {
        catalogItems: [],
        totalCatalogs: 0,
        catalogPage: 1,
        catalogLimit: (savedPdfLimit === 96 ? 96 : 48),
        catalogSort: 'name',
        catalogSearchQuery: '',
        _catalogSearchTrackTimer: null,
        _lastTrackedCatalogQuery: '',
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

        catalogCart: JSON.parse(localStorage.getItem('catalog_cart') || '[]'),
        catalogCartOpen: false,
        groupCatalogBySection: true,
        catalogExporting: false,

        _clearCatalogSearchTrack() {
            if (this._catalogSearchTrackTimer) {
                clearTimeout(this._catalogSearchTrackTimer);
                this._catalogSearchTrackTimer = null;
            }
            this._lastTrackedCatalogQuery = '';
        },

        _scheduleCatalogSearchTrack(rawQuery, resultsCount) {
            if (this._catalogSearchTrackTimer) {
                clearTimeout(this._catalogSearchTrackTimer);
                this._catalogSearchTrackTimer = null;
            }
            const q = (rawQuery || '').trim();
            if (q.length < 2) {
                if (!q) this._lastTrackedCatalogQuery = '';
                return;
            }
            this._catalogSearchTrackTimer = setTimeout(() => {
                this._catalogSearchTrackTimer = null;
                if ((this.catalogSearchQuery || '').trim() !== q) return;
                if (q.toUpperCase() === this._lastTrackedCatalogQuery) return;
                this._lastTrackedCatalogQuery = q.toUpperCase();
                this.trackEvent('catalog_search', 'query', null, q, { results_count: resultsCount });
            }, 900);
        },

        resetCatalogsOnLogout() {
            this._clearCatalogSearchTrack();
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
            this.hidePdfTooltip();
        },

        async loadPdfCatalogData() {
            if (!this.can('tab.catalog')) return;
            this._catalogsLoaded = true;
            const tasks = [
                this.fetchCatalogSections(),
                this.fetchCatalogs(),
                this.fetchRecentCatalogs(),
                this.fetchActivityLog()
            ];
            if (this.can('catalog.download')) tasks.push(this.validateCatalogCart());
            await Promise.all(tasks);
        },

        toggleCatalogSidebar() {
            this.catalogSidebarOpen = !this.catalogSidebarOpen;
            localStorage.setItem('catalog_sidebar_open', String(this.catalogSidebarOpen));
        },

        catalogFileUrl(cat) {
            if (!cat || !cat.filename) return '';
            return '/storage/catalogs/' + encodeURIComponent(cat.filename) + '?v=' + (cat.version || 0);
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
                // игнорируем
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
                if (res.status === 403) {
                    const err = await res.json().catch(() => ({}));
                    this.handleForbidden(err.detail);
                    return;
                }
                if (!res.ok) throw new Error('HTTP ' + res.status);
                const data = await res.json();
                this.catalogItems = data.items || [];
                this.totalCatalogs = data.total || 0;
                if (this.catalogPage === 1) {
                    this._scheduleCatalogSearchTrack(this.catalogSearchQuery, this.totalCatalogs);
                }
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

        onRecentCatalogClick(cat) {
            if (this._carouselMoved) {
                this._carouselMoved = false;
                return;
            }
            this.openCatalogPreview(cat);
        },

        selectSection(name) {
            this.selectedSection = name;
            this.catalogPage = 1;
            this.fetchCatalogs();
        },

        resetCatalogFilters() {
            this._clearCatalogSearchTrack();
            this.catalogSearchQuery = '';
            this.selectedSection = '';
            this.catalogPage = 1;
            this.fetchCatalogs();
        },

        setCatalogSort(mode) {
            const safeMode = mode === 'mtime' ? 'mtime' : 'name';
            if (this.catalogSort === safeMode) return;
            this.catalogSort = safeMode;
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

        openCatalogPreview(cat) {
            this.hidePdfTooltip();
            this.activeCatalog = cat;
            if (cat && cat.series) {
                this.trackEvent('catalog_view', 'catalog', cat.id || null, cat.series, { section: cat.section || '' });
            }
        },

        closeCatalogPreview() {
            this.activeCatalog = null;
        },

        async openCatalogById(catalogId) {
            try {
                const res = await fetch(`/api/catalogs/${catalogId}`);
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (res.status === 403) {
                    const err = await res.json().catch(() => ({}));
                    this.handleForbidden(err.detail);
                    return;
                }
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
                if (res.status === 403) {
                    this.handleForbidden(data.detail);
                    return;
                }
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                if (this.settingsModalOpen && typeof this.closeSettingsModal === 'function') {
                    this.closeSettingsModal();
                }
                this.catalogSyncReport = data;
                if (data.full_catalog) this.fullCatalog = data.full_catalog;
                const tasks = [];
                if (this.can('tab.catalog') && (this._catalogsLoaded || this.activeTab === 'catalog')) {
                    tasks.push(
                        this.fetchCatalogSections(),
                        this.fetchCatalogs(),
                        this.fetchRecentCatalogs()
                    );
                    if (this.can('catalog.download')) tasks.push(this.validateCatalogCart());
                }
                if (this.can('tab.photos') || this.can('tab.catalog')) {
                    tasks.push(this.fetchActivityLog());
                }
                if (this.catalogMapOpen) tasks.push(this.fetchCatalogMap());
                if (tasks.length) await Promise.all(tasks);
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
                if (res.status === 403) {
                    const err = await res.json().catch(() => ({}));
                    this.catalogToDelete = null;
                    this.handleForbidden(err.detail);
                    return;
                }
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

        // Полный каталог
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

        // Контрастный плавающий тултип описания PDF (с задержкой 280 мс)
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

        // Корзина PDF
        saveCatalogCart() {
            localStorage.setItem('catalog_cart', JSON.stringify(this.catalogCart));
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
            if (!this.can('catalog.download')) {
                this.handleForbidden('Нет прав на скачивание PDF-каталогов');
                return;
            }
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
        }
    };
};
