/* ============================================================================
 * frontend/assets/js/catalog-map.js — Карта каталога (3 режима):
 *   columns (основной) | table | list
 * ============================================================================ */

window.MAP_MODES = [
    { id: 'columns', label: '3 колонки', icon: 'i-columns', title: 'Навигатор: Раздел → Описание → Серии' },
    { id: 'table',   label: 'Таблица',   icon: 'i-table',   title: 'Компактная матрица-справочник с фильтром разделов' },
    { id: 'list',    label: 'Список',    icon: 'i-list',    title: 'Оглавление с выделенными разделами и чередованием строк' }
];

window.splitMapDescription = function (raw) {
    const s = String(raw || '').trim();
    if (!s || !s.endsWith(')')) return { main: s, note: '' };

    let depth = 0;
    let openIdx = -1;
    for (let i = s.length - 1; i >= 0; i--) {
        const ch = s[i];
        if (ch === ')') depth++;
        else if (ch === '(') {
            depth--;
            if (depth === 0) {
                openIdx = i;
                break;
            }
        }
    }
    if (openIdx <= 0) return { main: s, note: '' };
    const main = s.slice(0, openIdx).trim().replace(/[—–,-]\s*$/, '').trim();
    const note = s.slice(openIdx + 1, -1).trim();
    if (!main || !note) return { main: s, note: '' };
    return { main, note };
};

window.pluralizeRu = function (count, one, few, many) {
    const n = Math.abs(Math.trunc(Number(count) || 0));
    const mod100 = n % 100;
    const mod10 = n % 10;
    if (mod100 >= 11 && mod100 <= 14) return many;
    if (mod10 === 1) return one;
    if (mod10 >= 2 && mod10 <= 4) return few;
    return many;
};

window.createCatalogMapSlice = function () {
    const validModes = window.MAP_MODES.map(m => m.id);
    const savedMode = localStorage.getItem('catalog_map_view');
    const initialMode = validModes.includes(savedMode) ? savedMode : 'columns';

    return {
        mapModes: window.MAP_MODES,
        catalogMapView: initialMode,
        catalogMapOpen: false,
        catalogMapLoading: false,
        catalogMapError: '',
        catalogMapSections: [],
        catalogMapStats: { total_sections: 0, total_groups: 0, total_catalogs: 0 },
        catalogMapQuery: '',
        catalogMapUpdatedOnly: false,
        catalogMapExpanded: {},

        // 3 колонки (основной режим)
        mapSelectedSection: '',
        mapSelectedGroupKey: '',

        // Таблица (фильтр раздела + горизонтальная прокрутка + сортировка)
        mapTableSelectedSection: '',
        mapTableSort: 'section', // 'section' | 'description' | 'count' | 'pages' | 'size'
        mapTableDir: 'asc',
        tableSecDragging: false,
        tableSecOverflow: false,
        tableSecCanLeft: false,
        tableSecCanRight: false,
        _tableSecStartX: 0,
        _tableSecStartScroll: 0,
        _tableSecMoved: false,
        _tableSecListenersBound: false,

        resetCatalogMapOnLogout() {
            this.catalogMapOpen = false;
            this.catalogMapSections = [];
            this.catalogMapStats = { total_sections: 0, total_groups: 0, total_catalogs: 0 };
            this.catalogMapQuery = '';
            this.catalogMapUpdatedOnly = false;
            this.catalogMapExpanded = {};
            this.mapSelectedSection = '';
            this.mapSelectedGroupKey = '';
            this.mapTableSelectedSection = '';
        },

        async openCatalogMap() {
            this.hidePdfTooltip();
            this.catalogMapOpen = true;
            this.trackEvent('catalog_map_open', 'catalog_map', null, 'Карта каталога', { view: this.catalogMapView || 'columns' });
            this.bindTableSecListeners();
            await this.fetchCatalogMap();
            this.$nextTick(() => {
                this.syncFinderSelection();
                this.updateTableSecScroll();
            });
        },

        setMapView(modeId) {
            if (!this.mapModes.some(m => m.id === modeId)) return;
            this.catalogMapView = modeId;
            localStorage.setItem('catalog_map_view', modeId);
            this.$nextTick(() => {
                if (modeId === 'columns') this.syncFinderSelection();
                if (modeId === 'table') this.updateTableSecScroll();
            });
        },

        async fetchCatalogMap() {
            this.catalogMapLoading = true;
            this.catalogMapError = '';
            try {
                const res = await fetch('/api/catalogs/map');
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (res.status === 403) {
                    this.catalogMapError = data.detail || 'Недостаточно прав для просмотра карты каталога';
                    this.handleForbidden(this.catalogMapError);
                    return;
                }
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this.catalogMapSections = data.sections || [];
                this.catalogMapStats = data.stats || {
                    total_sections: this.catalogMapSections.length,
                    total_groups: 0,
                    total_catalogs: 0
                };

                if (Object.keys(this.catalogMapExpanded).length === 0) {
                    const next = {};
                    for (const s of this.catalogMapSections) next[s.name] = true;
                    this.catalogMapExpanded = next;
                }
                this.syncFinderSelection();
                this.$nextTick(() => this.updateTableSecScroll());
            } catch (e) {
                this.catalogMapError = e.message;
            } finally {
                this.catalogMapLoading = false;
            }
        },

        // ---- Общие хелперы описаний, склонений и счётчиков ----
        splitMapDesc(raw) {
            return window.splitMapDescription(raw);
        },

        formatGroupsFull(count) {
            const n = Number(count || 0);
            return `${n} ${window.pluralizeRu(n, 'группа', 'группы', 'групп')}`;
        },

        formatSeriesFull(count) {
            const n = Number(count || 0);
            return `${n} ${window.pluralizeRu(n, 'серия', 'серии', 'серий')}`;
        },

        formatPagesFull(pages) {
            if (pages === null || pages === undefined) return '— страниц';
            const n = Number(pages);
            return `${n} ${window.pluralizeRu(n, 'страница', 'страницы', 'страниц')}`;
        },

        mapGroupKey(secName, grp) {
            return `${secName}::${grp ? grp.description : ''}`;
        },

        mapSectionColorIdx(secName) {
            const idx = this.catalogMapSections.findIndex(s => s.name === secName);
            return ((idx >= 0 ? idx : 0) % 6);
        },

        groupTotalPages(grp) {
            if (!grp || !grp.items) return 0;
            return grp.items.reduce((acc, it) => acc + Number(it.page_count || 0), 0);
        },

        groupTotalSize(grp) {
            if (!grp || !grp.items) return 0;
            return grp.items.reduce((acc, it) => acc + Number(it.file_size || 0), 0);
        },

        groupUpdatedCount(grp) {
            if (!grp || !grp.items) return 0;
            return grp.items.reduce((acc, it) => acc + (it.change_type === 'updated' ? 1 : 0), 0);
        },

        sectionUpdatedCount(sec) {
            if (!sec || !sec.groups) return 0;
            return sec.groups.reduce((acc, g) => acc + this.groupUpdatedCount(g), 0);
        },

        get catalogMapUpdatedTotal() {
            return this.catalogMapSections.reduce((acc, s) => acc + this.sectionUpdatedCount(s), 0);
        },

        get catalogMapFilteredPages() {
            return this.filteredCatalogMapSections.reduce((acc, s) => acc + Number(s.total_pages || 0), 0);
        },

        get catalogMapFilteredCount() {
            return this.filteredCatalogMapSections.reduce((acc, s) => acc + Number(s.count || 0), 0);
        },

        get catalogMapFilteredGroups() {
            return this.filteredCatalogMapSections.reduce((acc, s) => acc + ((s.groups && s.groups.length) || 0), 0);
        },

        isGroupAllInCart(grp) {
            if (!grp || !grp.items || !grp.items.length) return false;
            return grp.items.every(it => this.isCatalogInCart(it.id));
        },

        toggleGroupInCart(grp) {
            if (!grp || !grp.items || !grp.items.length) return;
            if (this.isGroupAllInCart(grp)) {
                const ids = new Set(grp.items.map(it => it.id));
                this.catalogCart = this.catalogCart.filter(i => !ids.has(i.catalog_id));
            } else {
                for (const cat of grp.items) {
                    if (!this.isCatalogInCart(cat.id)) {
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
                }
            }
            this.saveCatalogCart();
        },

        // ---- Общая фильтрация (поиск + «Обновлённые») ----
        get filteredCatalogMapSections() {
            const rawQ = (this.catalogMapQuery || '').trim().toUpperCase();
            const onlyUpd = !!this.catalogMapUpdatedOnly;
            if (!rawQ && !onlyUpd) return this.catalogMapSections;

            const out = [];
            for (const sec of this.catalogMapSections) {
                const secMatch = !rawQ || (sec.name || '').toUpperCase().includes(rawQ);
                const groups = [];
                for (const grp of (sec.groups || [])) {
                    const descMatch = !rawQ || secMatch || (grp.description || '').toUpperCase().includes(rawQ);
                    const items = (grp.items || []).filter(item => {
                        if (onlyUpd && item.change_type !== 'updated') return false;
                        if (descMatch) return true;
                        return (
                            (item.series || '').toUpperCase().includes(rawQ) ||
                            (item.display_title || '').toUpperCase().includes(rawQ)
                        );
                    });
                    if (items.length > 0) {
                        groups.push({ ...grp, count: items.length, items });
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

        // ---- Список ----
        toggleMapSection(name) {
            this.catalogMapExpanded = {
                ...this.catalogMapExpanded,
                [name]: !this.isMapSectionExpanded(name)
            };
        },

        isMapSectionExpanded(name) {
            if ((this.catalogMapQuery || '').trim() || this.catalogMapUpdatedOnly) return true;
            return !!this.catalogMapExpanded[name];
        },

        expandAllMapSections(expand) {
            const next = {};
            for (const s of this.catalogMapSections) next[s.name] = !!expand;
            this.catalogMapExpanded = next;
        },

        // ---- 3 колонки (основной навигатор) ----
        syncFinderSelection() {
            const secs = this.filteredCatalogMapSections;
            if (!secs.length) {
                this.mapSelectedSection = '';
                this.mapSelectedGroupKey = '';
                return;
            }
            let sec = secs.find(s => s.name === this.mapSelectedSection);
            if (!sec) {
                sec = secs[0];
                this.mapSelectedSection = sec.name;
            }
            const grps = sec.groups || [];
            if (!grps.length) {
                this.mapSelectedGroupKey = '';
                return;
            }
            if (!grps.some(g => this.mapGroupKey(sec.name, g) === this.mapSelectedGroupKey)) {
                this.mapSelectedGroupKey = this.mapGroupKey(sec.name, grps[0]);
            }
        },

        selectFinderSection(secName) {
            this.mapSelectedSection = secName;
            const sec = this.filteredCatalogMapSections.find(s => s.name === secName);
            if (sec && sec.groups && sec.groups.length) {
                this.mapSelectedGroupKey = this.mapGroupKey(sec.name, sec.groups[0]);
            } else {
                this.mapSelectedGroupKey = '';
            }
        },

        selectFinderGroup(secName, grp) {
            this.mapSelectedSection = secName;
            this.mapSelectedGroupKey = this.mapGroupKey(secName, grp);
        },

        get selectedFinderSection() {
            const secs = this.filteredCatalogMapSections;
            if (!secs.length) return null;
            return secs.find(s => s.name === this.mapSelectedSection) || secs[0];
        },

        get selectedFinderGroups() {
            const sec = this.selectedFinderSection;
            return (sec && sec.groups) ? sec.groups : [];
        },

        get selectedFinderGroup() {
            const sec = this.selectedFinderSection;
            const grps = this.selectedFinderGroups;
            if (!sec || !grps.length) return null;
            return grps.find(g => this.mapGroupKey(sec.name, g) === this.mapSelectedGroupKey) || grps[0];
        },

        // ---- Горизонтальная прокрутка полосы разделов в таблице ----
        bindTableSecListeners() {
            if (this._tableSecListenersBound) return;
            this._tableSecListenersBound = true;
            window.addEventListener('mousemove', (e) => {
                if (!this.tableSecDragging) return;
                const el = this.$refs.mapTableSecBar;
                if (!el) return;
                const dx = e.clientX - this._tableSecStartX;
                if (Math.abs(dx) > 5) this._tableSecMoved = true;
                el.scrollLeft = this._tableSecStartScroll - dx;
                this.updateTableSecScroll();
            });
            window.addEventListener('mouseup', () => {
                if (!this.tableSecDragging) return;
                this.tableSecDragging = false;
                if (this._tableSecMoved) {
                    setTimeout(() => { this._tableSecMoved = false; }, 0);
                }
            });
            window.addEventListener('resize', () => {
                if (this.catalogMapOpen && this.catalogMapView === 'table') {
                    this.updateTableSecScroll();
                }
            }, { passive: true });
        },

        updateTableSecScroll() {
            const el = this.$refs.mapTableSecBar;
            if (!el) {
                this.tableSecOverflow = false;
                this.tableSecCanLeft = false;
                this.tableSecCanRight = false;
                return;
            }
            const maxScroll = el.scrollWidth - el.clientWidth;
            this.tableSecOverflow = maxScroll > 2;
            this.tableSecCanLeft = el.scrollLeft > 1;
            this.tableSecCanRight = el.scrollLeft < maxScroll - 1;
        },

        onTableSecWheel(e) {
            const el = this.$refs.mapTableSecBar;
            if (!el || el.scrollWidth <= el.clientWidth) return;
            if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) {
                e.preventDefault();
                let delta = e.deltaY;
                if (e.deltaMode === 1) delta *= 32;
                else if (e.deltaMode === 2) delta *= el.clientWidth;
                el.scrollLeft += delta;
                this.updateTableSecScroll();
            }
        },

        onTableSecMouseDown(e) {
            if (e.button !== 0) return;
            const el = this.$refs.mapTableSecBar;
            if (!el || el.scrollWidth <= el.clientWidth) return;
            this.tableSecDragging = true;
            this._tableSecMoved = false;
            this._tableSecStartX = e.clientX;
            this._tableSecStartScroll = el.scrollLeft;
        },

        scrollTableSecBar(dir) {
            const el = this.$refs.mapTableSecBar;
            if (!el) return;
            const step = Math.max(220, Math.round(el.clientWidth * 0.6));
            el.scrollBy({ left: dir * step, behavior: 'smooth' });
        },

        onTableSecBtnClick(secName) {
            if (this._tableSecMoved) {
                this._tableSecMoved = false;
                return;
            }
            this.setTableSection(secName);
        },

        // ---- Таблица (с жёстким фильтром по разделу) ----
        setTableSection(secName) {
            if (!secName) {
                this.mapTableSelectedSection = '';
                return;
            }
            this.mapTableSelectedSection = (this.mapTableSelectedSection === secName) ? '' : secName;
            if (this.$refs.mapTableWrap) {
                this.$refs.mapTableWrap.scrollTo({ top: 0, behavior: 'auto' });
            }
        },

        get tableActiveSection() {
            if (!this.mapTableSelectedSection) return '';
            const exists = this.filteredCatalogMapSections.some(s => s.name === this.mapTableSelectedSection);
            return exists ? this.mapTableSelectedSection : '';
        },

        setTableSort(col) {
            if (this.mapTableSort === col) {
                this.mapTableDir = this.mapTableDir === 'asc' ? 'desc' : 'asc';
            } else {
                this.mapTableSort = col;
                this.mapTableDir = (col === 'section' || col === 'description') ? 'asc' : 'desc';
            }
        },

        get tableRows() {
            const activeSec = this.tableActiveSection;
            const rows = [];
            for (const sec of this.filteredCatalogMapSections) {
                if (activeSec && sec.name !== activeSec) continue;
                const cIdx = this.mapSectionColorIdx(sec.name);
                for (const grp of (sec.groups || [])) {
                    rows.push({
                        key: this.mapGroupKey(sec.name, grp),
                        section: sec.name,
                        colorIdx: cIdx,
                        description: grp.description,
                        hasDescription: grp.has_description,
                        count: grp.count,
                        pages: this.groupTotalPages(grp),
                        sizeBytes: this.groupTotalSize(grp),
                        updated: this.groupUpdatedCount(grp),
                        items: grp.items,
                        grp
                    });
                }
            }
            const col = this.mapTableSort;
            const dir = this.mapTableDir === 'desc' ? -1 : 1;
            rows.sort((a, b) => {
                let cmp = 0;
                if (col === 'section') {
                    cmp = a.section.localeCompare(b.section, 'ru') || a.description.localeCompare(b.description, 'ru');
                } else if (col === 'description') {
                    cmp = a.description.localeCompare(b.description, 'ru');
                } else if (col === 'count') {
                    cmp = a.count - b.count;
                } else if (col === 'pages') {
                    cmp = a.pages - b.pages;
                } else if (col === 'size') {
                    cmp = a.sizeBytes - b.sizeBytes;
                }
                return cmp * dir;
            });
            return rows;
        },

        get tableFooterStats() {
            const rows = this.tableRows;
            const secSet = new Set();
            let count = 0;
            let pages = 0;
            let sizeBytes = 0;
            for (const r of rows) {
                secSet.add(r.section);
                count += r.count;
                pages += r.pages;
                sizeBytes += r.sizeBytes;
            }
            return {
                sections: secSet.size,
                groups: rows.length,
                count,
                pages,
                sizeHuman: this.formatBytes(sizeBytes)
            };
        }
    };
};
