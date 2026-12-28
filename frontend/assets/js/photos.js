/* ============================================================================
 * frontend/assets/js/photos.js — Вкладка «Фото», карточка товара, корзина,
 * загрузка (/upload-items) и словарь категорий.
 * ============================================================================ */

window.createPhotosSlice = function () {
    const savedSidebar = localStorage.getItem('sidebar_open');
    const defaultSidebar = savedSidebar === null ? (window.innerWidth >= 768) : (savedSidebar === 'true');
    const savedLimit = parseInt(localStorage.getItem('catalog_limit') || '48', 10);
    const savedModalBg = localStorage.getItem('modal_bg_mode');

    return {
        products: [],
        totalProducts: 0,
        page: 1,
        limit: (savedLimit === 96 ? 96 : 48),
        sortBy: 'sku',
        searchQuery: '',
        _photoSearchTrackTimer: null,
        _lastTrackedPhotoQuery: '',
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
        sidebarOpen: defaultSidebar,
        recentMedia: [],

        activeProduct: null,
        preferPng: true,
        modalBgMode: ['glass', 'checker', 'light'].includes(savedModalBg) ? savedModalBg : 'glass',
        modalFormat: 'png',
        imgFallback: {},

        cart: JSON.parse(localStorage.getItem('media_cart') || '[]'),
        cartOpen: false,
        exportFormat: 'both',
        groupBySku: true,
        exporting: false,
        addingAllFound: false,

        dragOver: false,
        uploading: false,
        uploadReport: null,
        dictPrefix: '',
        dictTitle: '',

        renameOpen: false,
        renameValue: '',
        renameError: '',
        renaming: false,
        reordering: false,

        productToDelete: null,
        deleting: false,
        angleToDelete: null,
        deletingAngle: false,

        listModalOpen: false,
        skuListText: '',
        activeSkuList: '',
        unmatchedSkus: [],

        _clearPhotoSearchTrack() {
            if (this._photoSearchTrackTimer) {
                clearTimeout(this._photoSearchTrackTimer);
                this._photoSearchTrackTimer = null;
            }
            this._lastTrackedPhotoQuery = '';
        },

        _schedulePhotoSearchTrack(rawQuery, resultsCount) {
            if (this._photoSearchTrackTimer) {
                clearTimeout(this._photoSearchTrackTimer);
                this._photoSearchTrackTimer = null;
            }
            const q = (rawQuery || '').trim();
            if (q.length < 2) {
                if (!q) this._lastTrackedPhotoQuery = '';
                return;
            }
            this._photoSearchTrackTimer = setTimeout(() => {
                this._photoSearchTrackTimer = null;
                if ((this.searchQuery || '').trim() !== q || this.activeSkuList.trim()) return;
                if (q.toUpperCase() === this._lastTrackedPhotoQuery) return;
                this._lastTrackedPhotoQuery = q.toUpperCase();
                this.trackEvent('photo_search', 'query', null, q, { mode: 'q', results_count: resultsCount });
            }, 900);
        },

        resetPhotosOnLogout() {
            this._clearPhotoSearchTrack();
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
            this.activeProduct = null;
            this.productToDelete = null;
            this.angleToDelete = null;
            this.renameOpen = false;
        },

        async loadPhotosData() {
            if (!this.can('tab.photos')) return;
            this._photosLoaded = true;
            const tasks = [
                this.fetchCategories(),
                this.fetchProducts(),
                this.fetchRecentMedia(),
                this.fetchActivityLog()
            ];
            if (this.can('photos.download')) tasks.push(this.validateCart());
            await Promise.all(tasks);
        },

        toggleSidebar() {
            this.sidebarOpen = !this.sidebarOpen;
            localStorage.setItem('sidebar_open', String(this.sidebarOpen));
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

        setPreferPng(val) {
            this.preferPng = true;
            this.imgFallback = {};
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

        async fetchCategories() {
            const res = await fetch('/api/categories');
            if (res.status === 401) { this.handleUnauthorized(); return; }
            if (res.status === 403) {
                const err = await res.json().catch(() => ({}));
                this.handleForbidden(err.detail);
                return;
            }
            if (!res.ok) return;
            const data = await res.json();
            this.categoryTree = data.tree;
            this.dictionary = data.dictionary;
            if (data.stats) this.catalogStats = data.stats;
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
                if (res.status === 403) {
                    const err = await res.json().catch(() => ({}));
                    this.handleForbidden(err.detail);
                    return;
                }
                if (!res.ok) throw new Error('HTTP ' + res.status);
                const data = await res.json();
                this.products = data.items || [];
                this.totalProducts = data.total || 0;
                this.unmatchedSkus = Array.isArray(data.unmatched_skus) ? data.unmatched_skus : [];
                if (this.page === 1 && !this.activeSkuList.trim()) {
                    this._schedulePhotoSearchTrack(this.searchQuery, this.totalProducts);
                } else {
                    if (this._photoSearchTrackTimer) {
                        clearTimeout(this._photoSearchTrackTimer);
                        this._photoSearchTrackTimer = null;
                    }
                }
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
                // не мешаем работе при кратковременном сбое
            }
        },

        async refreshTopPanel() {
            await Promise.all([this.fetchRecentMedia(), this.fetchActivityLog()]);
        },

        onRecentCardClick(item) {
            if (this._carouselMoved) {
                this._carouselMoved = false;
                return;
            }
            this.openModal(item);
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
            this._clearPhotoSearchTrack();
            this.searchQuery = '';
            this.incompleteOnly = false;
            this.activeSkuList = '';
            this.skuListText = '';
            this.unmatchedSkus = [];
            this.selectCategory('', '', '');
        },

        applySkuList() {
            this._clearPhotoSearchTrack();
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

        async copyUnmatched() {
            const ok = await this.copyText(this.unmatchedSkus.join('\n'));
            if (ok) this.showToast(`Скопировано строк: ${this.unmatchedSkus.length}`);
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

        recentBadgeLabel(badge) {
            return badge === 'new' ? 'Новое' : 'Ранее';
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

        openModal(prod) {
            this.activeProduct = prod;
            this.renameOpen = false;
            this.renameError = '';
            this.renameValue = prod.sku;
            const hasPng = (prod.angles || []).some(a => !!a.png_path);
            this.modalFormat = hasPng ? 'png' : 'jpg';
            if (prod && prod.sku) {
                this.trackEvent('photo_view', 'product', prod.id || null, prod.sku);
            }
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
                if (res.status === 403) {
                    const err = await res.json().catch(() => ({}));
                    this.handleForbidden(err.detail);
                    return;
                }
                if (!res.ok) throw new Error('Товар не найден');
                const prod = await res.json();
                this.openModal(prod);
            } catch (e) {
                alert(e.message);
            }
        },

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
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                const updated = data.product;
                this.activeProduct = updated;
                this.renameOpen = false;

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
                if (res.status === 403) {
                    const err = await res.json().catch(() => ({}));
                    this.productToDelete = null;
                    this.handleForbidden(err.detail);
                    return;
                }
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
                if (res.status === 403) {
                    this.angleToDelete = null;
                    this.handleForbidden(data.detail);
                    return;
                }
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

        saveCart() {
            localStorage.setItem('media_cart', JSON.stringify(this.cart));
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
                // игнорируем
            }
        },

        async downloadCart() {
            if (!this.can('photos.download')) {
                this.handleForbidden('Нет прав на скачивание фото');
                return;
            }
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

        // Загрузка (/upload-items) и словарь категорий
        handleDrop(e) {
            this.dragOver = false;
            if (e.dataTransfer.files.length) this.uploadFiles(e.dataTransfer.files);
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
                const res = await fetch('/api/upload', { method: 'POST', body: formData });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (res.status === 403) {
                    const err = await res.json().catch(() => ({}));
                    this.handleForbidden(err.detail);
                    return;
                }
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
                if (res.status === 403) {
                    const err = await res.json().catch(() => ({}));
                    this.handleForbidden(err.detail);
                    return;
                }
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
};
