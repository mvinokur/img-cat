/* ============================================================================
 * frontend/assets/js/analytics.js — Вкладка «Анализ» (Этап 3):
 * обзор с SVG-графиками, активность пользователей, спрос/промахи,
 * журнал событий, экспорт CSV/Excel и ежегодные архивы (30 декабря).
 * ============================================================================ */

window.createAnalyticsSlice = function () {
    return {
        analyticsSection: 'overview', // 'overview' | 'users' | 'content' | 'log'
        analyticsPeriod: '30d',       // 'today' | '7d' | '30d' | '90d' | 'all' | 'custom'
        analyticsDateFrom: '',
        analyticsDateTo: '',
        analyticsExcludeStaff: true,  // По умолчанию скрываем дизайнеров и superadmin

        analyticsLoading: false,
        analyticsError: '',

        analyticsOverview: null,
        analyticsUsers: [],
        analyticsContent: null,

        analyticsEvents: [],
        analyticsEventsTotal: 0,
        analyticsEventsOffset: 0,
        analyticsEventsLimit: 100,
        analyticsEventTypes: [],
        analyticsEventTypeFilter: '',
        analyticsUserFilter: '',
        analyticsEventQuery: '',

        analyticsArchives: null,
        analyticsArchiveRunning: false,
        analyticsExporting: false,

        resetAnalyticsOnLogout() {
            this.analyticsSection = 'overview';
            this.analyticsPeriod = '30d';
            this.analyticsDateFrom = '';
            this.analyticsDateTo = '';
            this.analyticsExcludeStaff = true;
            this.analyticsOverview = null;
            this.analyticsUsers = [];
            this.analyticsContent = null;
            this.analyticsEvents = [];
            this.analyticsEventsTotal = 0;
            this.analyticsEventsOffset = 0;
            this.analyticsArchives = null;
            this.analyticsError = '';
            this.analyticsEventTypeFilter = '';
            this.analyticsUserFilter = '';
            this.analyticsEventQuery = '';
        },

        async loadAnalyticsData() {
            if (!this.can('tab.analytics')) return;
            this._analyticsLoaded = true;
            await this.refreshAnalyticsCurrent();
        },

        _analyticsBaseParams() {
            const params = new URLSearchParams({
                period: this.analyticsPeriod || '30d',
                exclude_staff: this.analyticsExcludeStaff ? 'true' : 'false'
            });
            if (this.analyticsPeriod === 'custom') {
                if (this.analyticsDateFrom) params.set('date_from', this.analyticsDateFrom);
                if (this.analyticsDateTo) params.set('date_to', this.analyticsDateTo);
            }
            return params;
        },

        async setAnalyticsSection(sec) {
            if (!['overview', 'users', 'content', 'log'].includes(sec)) return;
            this.analyticsSection = sec;
            await this.refreshAnalyticsCurrent();
        },

        async setAnalyticsPeriod(p) {
            if (!['today', '7d', '30d', '90d', 'all', 'custom'].includes(p)) return;
            if (this.analyticsPeriod === p && p !== 'custom') return;
            this.analyticsPeriod = p;
            if (p === 'custom' && !this.analyticsDateFrom && !this.analyticsDateTo) {
                const now = new Date();
                const past = new Date(now);
                past.setDate(now.getDate() - 29);
                const iso = (d) => d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
                this.analyticsDateFrom = iso(past);
                this.analyticsDateTo = iso(now);
            }
            this.analyticsEventsOffset = 0;
            await this.refreshAnalyticsCurrent();
        },

        async applyAnalyticsCustomDates() {
            if (this.analyticsPeriod !== 'custom') return;
            if (!this.analyticsDateFrom && !this.analyticsDateTo) return;
            this.analyticsEventsOffset = 0;
            await this.refreshAnalyticsCurrent();
        },

        async toggleAnalyticsExcludeStaff() {
            this.analyticsExcludeStaff = !this.analyticsExcludeStaff;
            this.analyticsEventsOffset = 0;
            await this.refreshAnalyticsCurrent();
        },

        async refreshAnalyticsCurrent() {
            if (!this.can('tab.analytics')) return;
            this.analyticsError = '';
            if (this.analyticsSection === 'users') {
                await this.fetchAnalyticsUsers();
            } else if (this.analyticsSection === 'content') {
                await this.fetchAnalyticsContent();
            } else if (this.analyticsSection === 'log') {
                await Promise.all([
                    this.fetchAnalyticsArchives(),
                    this.fetchAnalyticsEvents()
                ]);
            } else {
                await this.fetchAnalyticsOverview();
            }
        },

        async fetchAnalyticsOverview() {
            this.analyticsLoading = true;
            try {
                const res = await fetch('/api/analytics/overview?' + this._analyticsBaseParams().toString());
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (res.status === 403) { this.handleForbidden(data.detail); return; }
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this.analyticsOverview = data;
            } catch (e) {
                this.analyticsError = 'Не удалось загрузить обзор аналитики: ' + e.message;
            } finally {
                this.analyticsLoading = false;
            }
        },

        async fetchAnalyticsUsers() {
            this.analyticsLoading = true;
            try {
                const res = await fetch('/api/analytics/users?' + this._analyticsBaseParams().toString());
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (res.status === 403) { this.handleForbidden(data.detail); return; }
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this.analyticsUsers = data.items || [];
            } catch (e) {
                this.analyticsError = 'Не удалось загрузить статистику пользователей: ' + e.message;
            } finally {
                this.analyticsLoading = false;
            }
        },

        async fetchAnalyticsContent() {
            this.analyticsLoading = true;
            try {
                const res = await fetch('/api/analytics/content?' + this._analyticsBaseParams().toString());
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (res.status === 403) { this.handleForbidden(data.detail); return; }
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this.analyticsContent = data;
            } catch (e) {
                this.analyticsError = 'Не удалось загрузить анализ спроса: ' + e.message;
            } finally {
                this.analyticsLoading = false;
            }
        },

        async fetchAnalyticsEvents() {
            this.analyticsLoading = true;
            try {
                const params = this._analyticsBaseParams();
                if (this.analyticsEventTypeFilter) params.set('event_type', this.analyticsEventTypeFilter);
                if (this.analyticsUserFilter) params.set('username', this.analyticsUserFilter);
                if (this.analyticsEventQuery.trim()) params.set('q', this.analyticsEventQuery.trim());
                params.set('limit', String(this.analyticsEventsLimit));
                params.set('offset', String(this.analyticsEventsOffset));

                const res = await fetch('/api/analytics/events?' + params.toString());
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (res.status === 403) { this.handleForbidden(data.detail); return; }
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this.analyticsEvents = data.items || [];
                this.analyticsEventsTotal = data.total || 0;
                if (Array.isArray(data.event_types) && data.event_types.length > 0) {
                    this.analyticsEventTypes = data.event_types;
                }
            } catch (e) {
                this.analyticsError = 'Не удалось загрузить журнал событий: ' + e.message;
            } finally {
                this.analyticsLoading = false;
            }
        },

        async fetchAnalyticsArchives() {
            try {
                const res = await fetch('/api/analytics/archives');
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) return;
                this.analyticsArchives = await res.json();
            } catch {
                // не блокируем вкладку
            }
        },

        async filterAnalyticsByUser(username) {
            this.analyticsUserFilter = username || '';
            this.analyticsEventsOffset = 0;
            this.analyticsSection = 'log';
            await Promise.all([
                this.fetchAnalyticsArchives(),
                this.fetchAnalyticsEvents()
            ]);
        },

        clearAnalyticsEventFilters() {
            this.analyticsEventTypeFilter = '';
            this.analyticsUserFilter = '';
            this.analyticsEventQuery = '';
            this.analyticsEventsOffset = 0;
            this.fetchAnalyticsEvents();
        },

        analyticsEventsPagePrev() {
            if (this.analyticsEventsOffset <= 0) return;
            this.analyticsEventsOffset = Math.max(0, this.analyticsEventsOffset - this.analyticsEventsLimit);
            this.fetchAnalyticsEvents();
        },

        analyticsEventsPageNext() {
            if (this.analyticsEventsOffset + this.analyticsEventsLimit >= this.analyticsEventsTotal) return;
            this.analyticsEventsOffset += this.analyticsEventsLimit;
            this.fetchAnalyticsEvents();
        },

        async exportAnalytics(fmt) {
            if (!this.can('analytics.export')) {
                this.handleForbidden('Нет прав на выгрузку отчётов');
                return;
            }
            this.analyticsExporting = true;
            try {
                const params = this._analyticsBaseParams();
                params.set('fmt', fmt === 'csv' ? 'csv' : 'xlsx');
                const url = '/api/analytics/export?' + params.toString();
                const res = await fetch(url);
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) {
                    const err = await res.json().catch(() => ({}));
                    throw new Error(err.detail || ('HTTP ' + res.status));
                }
                const blob = await res.blob();
                const cd = res.headers.get('content-disposition') || '';
                const m = cd.match(/filename="([^"]+)"/);
                const fname = m ? m[1] : `analytics.${fmt === 'csv' ? 'csv' : 'xlsx'}`;
                const objUrl = URL.createObjectURL(blob);
                const a = document.createElement('a');
                a.href = objUrl;
                a.download = fname;
                document.body.appendChild(a);
                a.click();
                a.remove();
                setTimeout(() => URL.revokeObjectURL(objUrl), 1500);
                this.showToast(`Отчёт скачан: ${fname}`);
            } catch (e) {
                this.showToast('Ошибка выгрузки: ' + e.message);
            } finally {
                this.analyticsExporting = false;
            }
        },

        async runManualAnalyticsArchive() {
            if (!this.can('analytics.export')) {
                this.handleForbidden('Нет прав на создание архива');
                return;
            }
            this.analyticsArchiveRunning = true;
            try {
                const res = await fetch('/api/analytics/archives/run', { method: 'POST' });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (res.status === 403) { this.handleForbidden(data.detail); return; }
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this.showToast(`Снимок сохранён: ${data.exported_count || 0} событий (${data.size_human || ''})`);
                await this.fetchAnalyticsArchives();
            } catch (e) {
                this.showToast('Ошибка архивации: ' + e.message);
            } finally {
                this.analyticsArchiveRunning = false;
            }
        },

        analyticsArchiveDownloadUrl(filename) {
            return '/api/analytics/archives/' + encodeURIComponent(filename || '');
        },

        // ---- Геометрия чистого SVG-графика по дням ----
        get analyticsChartData() {
            const daily = (this.analyticsOverview && this.analyticsOverview.daily) || [];
            const W = 820;
            const H = 220;
            const padL = 36;
            const padR = 12;
            const padT = 14;
            const padB = 30;
            const plotW = W - padL - padR;
            const plotH = H - padT - padB;

            let maxVal = 0;
            for (const d of daily) {
                if ((d.total || 0) > maxVal) maxVal = d.total;
            }
            const yMax = Math.max(4, Math.ceil(maxVal * 1.15 / 4) * 4);
            const ticks = [0, 0.25, 0.5, 0.75, 1].map(f => ({
                val: Math.round(yMax * f),
                y: Math.round(padT + plotH * (1 - f))
            }));

            const n = Math.max(1, daily.length);
            const slotW = plotW / n;
            const barW = Math.max(3, Math.min(28, slotW * 0.68));
            const labelStep = n <= 14 ? 1 : (n <= 32 ? 3 : (n <= 60 ? 6 : 10));

            const bars = daily.map((d, idx) => {
                const cx = padL + slotW * idx + slotW / 2;
                const x = cx - barW / 2;
                const views = Number(d.views || 0);
                const dl = Number(d.downloads || 0);
                const dec = Number(d.decoder || 0);
                const other = Math.max(0, Number(d.total || 0) - views - dl - dec);

                const scale = (v) => (v / yMax) * plotH;
                let yCur = padT + plotH;

                const segs = [];
                const pushSeg = (cls, val) => {
                    if (val <= 0) return;
                    const h = Math.max(1.5, scale(val));
                    yCur -= h;
                    segs.push({ cls, x: Number(x.toFixed(1)), y: Number(yCur.toFixed(1)), w: Number(barW.toFixed(1)), h: Number(h.toFixed(1)) });
                };
                pushSeg('anl-bar-views', views);
                pushSeg('anl-bar-dl', dl);
                pushSeg('anl-bar-dec', dec);
                pushSeg('anl-bar-other', other);

                const showLabel = (idx === 0 || idx === n - 1 || idx % labelStep === 0);
                const tooltip = `${d.label}: всего ${d.total} (просм. ${views}, скач./ZIP ${dl}, декодер ${dec}, вход/поиск ${other})`;
                return {
                    key: d.date,
                    hitX: Number((padL + slotW * idx).toFixed(1)),
                    hitW: Number(slotW.toFixed(1)),
                    padT,
                    plotH,
                    segs,
                    label: showLabel ? d.label : '',
                    labelX: Number(cx.toFixed(1)),
                    labelY: H - 10,
                    tooltip
                };
            });

            return { W, H, padL, padR, padT, padB, plotH, ticks, bars, hasData: maxVal > 0 };
        },

        analyticsEventBadgeClass(et) {
            const map = {
                login: 'pill-slate',
                photo_view: 'pill-sky',
                photo_download: 'pill-emerald',
                photo_zip: 'pill-emerald',
                photo_search: 'pill-sky',
                search_miss: 'pill-amber',
                catalog_view: 'pill-rose',
                catalog_download: 'pill-emerald',
                full_catalog_download: 'pill-cyan',
                catalog_zip: 'pill-emerald',
                catalog_search: 'pill-rose',
                catalog_map_open: 'pill-slate',
                decoder_ok: 'pill-violet',
                decoder_miss: 'pill-amber'
            };
            return map[et] || 'pill-slate';
        }
    };
};
