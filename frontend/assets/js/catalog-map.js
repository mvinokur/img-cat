/* ============================================================================
 * frontend/assets/js/catalog-map.js — Карта каталога (Раздел → Описание → Серии)
 * Вынесена в отдельный модуль, чтобы легко менять вид отображения без правок остального кода.
 * ============================================================================ */

window.createCatalogMapSlice = function () {
    return {
        catalogMapOpen: false,
        catalogMapLoading: false,
        catalogMapError: '',
        catalogMapSections: [],
        catalogMapStats: { total_sections: 0, total_groups: 0, total_catalogs: 0 },
        catalogMapQuery: '',
        catalogMapExpanded: {},

        resetCatalogMapOnLogout() {
            this.catalogMapOpen = false;
            this.catalogMapSections = [];
            this.catalogMapStats = { total_sections: 0, total_groups: 0, total_catalogs: 0 };
            this.catalogMapQuery = '';
            this.catalogMapExpanded = {};
        },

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
        }
    };
};
