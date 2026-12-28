/* ============================================================================
 * frontend/assets/js/admin.js — Вкладка «Админка» (Этап 2):
 * управление пользователями, правами, сбросом паролей, сессиями,
 * аудит-логом и инструментами обслуживания PDF.
 * ============================================================================ */

window.createAdminSlice = function () {
    return {
        adminSection: 'users', // 'users' | 'tools' | 'audit'
        adminRegistry: { groups: [], presets: [], min_password_length: 6, all_permissions_count: 0 },
        adminUsers: [],
        adminStats: { total: 0, active: 0, disabled: 0, designers: 0, admins: 0, superadmins: 0 },
        adminSearch: '',
        adminStatusFilter: 'all', // 'all' | 'active' | 'disabled'
        adminLoading: false,
        adminError: '',

        adminAudit: [],
        adminAuditLoading: false,

        adminSystem: null,
        adminSystemLoading: false,
        adminRecounting: false,
        adminRecountReport: null,

        // Модалка создания / редактирования пользователя
        adminUserModalOpen: false,
        adminUserFormMode: 'create', // 'create' | 'edit'
        adminUserEditId: null,
        adminUserForm: {
            username: '',
            display_name: '',
            password: '',
            generate_password: true,
            is_active: true,
            is_designer: false,
            is_superadmin: false,
            permissions: []
        },
        adminUserFormError: '',
        adminUserSaving: false,

        // Модалка сброса пароля
        adminResetModalOpen: false,
        adminResetTarget: null,
        adminResetGenerate: true,
        adminResetPassword: '',
        adminResetError: '',
        adminResetSaving: false,

        // Модалка показа одноразового пароля
        adminSecretModalOpen: false,
        adminSecretTitle: '',
        adminSecretUsername: '',
        adminSecretPassword: '',

        // Резервная копия прав перед включением галочки Superadmin
        _adminSinglePermsBackup: null,
        _adminBulkPermsBackup: null,

        // Модалка массового создания пользователей
        adminBulkModalOpen: false,
        adminBulkStep: 'input', // 'input' | 'review'
        adminBulkNamesText: '',
        adminBulkRows: [],
        adminBulkExistingMap: {},
        adminBulkForm: {
            is_active: true,
            is_designer: false,
            is_superadmin: false,
            permissions: []
        },
        adminBulkPreviewing: false,
        adminBulkSaving: false,
        adminBulkError: '',
        _bulkRowSeq: 1,

        // Модалка показа одноразовых паролей после массового создания
        adminBulkResultOpen: false,
        adminBulkCreated: [],

        // Модалка подтверждения (удаление / сброс сессий)
        adminConfirmModal: null,
        adminConfirmBusy: false,

        resetAdminOnLogout() {
            this.adminUsers = [];
            this.adminStats = { total: 0, active: 0, disabled: 0, designers: 0, admins: 0, superadmins: 0 };
            this.adminAudit = [];
            this.adminSystem = null;
            this.adminError = '';
            this.adminRecountReport = null;
            this.adminUserModalOpen = false;
            this.adminResetModalOpen = false;
            this.adminResetTarget = null;
            this.adminSecretModalOpen = false;
            this.adminSecretPassword = '';
            this.adminBulkModalOpen = false;
            this.adminBulkRows = [];
            this.adminBulkExistingMap = {};
            this.adminBulkNamesText = '';
            this.adminBulkError = '';
            this.adminBulkResultOpen = false;
            this.adminBulkCreated = [];
            this._adminSinglePermsBackup = null;
            this._adminBulkPermsBackup = null;
            this.adminConfirmModal = null;
        },

        async loadAdminData() {
            if (!this.can('tab.admin')) return;
            this._adminLoaded = true;
            this.adminError = '';
            await Promise.all([
                this.fetchAdminRegistry(),
                this.fetchAdminUsers(),
                this.fetchAdminSystem(),
                this.fetchAdminAudit()
            ]);
        },

        setAdminSection(sec) {
            if (!['users', 'tools', 'audit'].includes(sec)) return;
            this.adminSection = sec;
            if (sec === 'users' && this.adminUsers.length === 0) this.fetchAdminUsers();
            if (sec === 'tools') this.fetchAdminSystem();
            if (sec === 'audit') this.fetchAdminAudit();
        },

        setAdminStatusFilter(val) {
            if (this.adminStatusFilter === val) return;
            this.adminStatusFilter = val;
            this.fetchAdminUsers();
        },

        resetAdminFilters() {
            this.adminSearch = '';
            this.adminStatusFilter = 'all';
            this.fetchAdminUsers();
        },

        async refreshAdminCurrent() {
            if (this.adminSection === 'tools') {
                await this.fetchAdminSystem();
            } else if (this.adminSection === 'audit') {
                await this.fetchAdminAudit();
            } else {
                await this.fetchAdminUsers();
            }
        },

        isAdminSelf(userObj) {
            if (!userObj || !this.currentUser) return false;
            return String(userObj.username || '').toLowerCase() === String(this.currentUser).toLowerCase();
        },

        canManageAdminUser(userObj) {
            if (!userObj) return false;
            if (userObj.is_superadmin && !this.isSuperadmin) return false;
            return true;
        },

        isEditingSelfAdmin() {
            if (this.adminUserFormMode !== 'edit') return false;
            return String(this.adminUserForm.username || '').toLowerCase() === String(this.currentUser || '').toLowerCase();
        },

        isPermLockedForSelf(permKey) {
            return permKey === 'tab.admin' && this.isEditingSelfAdmin();
        },

        isPermLockedForForm(permKey) {
            return !!this.adminUserForm.is_superadmin || this.isPermLockedForSelf(permKey);
        },

        _allRegistryPermKeys() {
            const keys = [];
            for (const g of (this.adminRegistry?.groups || [])) {
                for (const p of (g.permissions || [])) {
                    if (p && p.key) keys.push(p.key);
                }
            }
            return keys;
        },

        allRegistryPermCount() {
            return this._allRegistryPermKeys().length || (this.adminRegistry?.all_permissions_count || 0);
        },

        onAdminUserSuperToggle(checked) {
            if (checked && !this.isSuperadmin) return;
            if (!checked && this.isEditingSelfAdmin() && this.adminUserForm.is_superadmin) return;
            this.adminUserForm.is_superadmin = !!checked;
            if (checked) {
                this._adminSinglePermsBackup = [...this.adminUserForm.permissions];
                this.adminUserForm.permissions = this._allRegistryPermKeys();
            } else if (Array.isArray(this._adminSinglePermsBackup)) {
                this.adminUserForm.permissions = [...this._adminSinglePermsBackup];
                this._adminSinglePermsBackup = null;
            }
        },

        async fetchAdminRegistry() {
            try {
                const res = await fetch('/api/admin/registry');
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (res.status === 403) {
                    const err = await res.json().catch(() => ({}));
                    this.handleForbidden(err.detail);
                    return;
                }
                if (!res.ok) return;
                this.adminRegistry = await res.json();
            } catch {
                // не блокируем вкладку
            }
        },

        async fetchAdminUsers() {
            this.adminLoading = true;
            this.adminError = '';
            try {
                const params = new URLSearchParams({
                    q: this.adminSearch || '',
                    status: this.adminStatusFilter || 'all'
                });
                const res = await fetch('/api/admin/users?' + params.toString());
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (res.status === 403) {
                    this.handleForbidden(data.detail);
                    return;
                }
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this.adminUsers = data.items || [];
                if (data.stats) this.adminStats = data.stats;
            } catch (e) {
                this.adminError = 'Не удалось загрузить пользователей: ' + e.message;
            } finally {
                this.adminLoading = false;
            }
        },

        async fetchAdminAudit() {
            this.adminAuditLoading = true;
            try {
                const res = await fetch('/api/admin/audit?limit=150');
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) return;
                const data = await res.json();
                this.adminAudit = data.items || [];
            } catch {
                // игнорируем
            } finally {
                this.adminAuditLoading = false;
            }
        },

        async fetchAdminSystem() {
            this.adminSystemLoading = true;
            try {
                const res = await fetch('/api/admin/system');
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (!res.ok) return;
                this.adminSystem = await res.json();
            } catch {
                // игнорируем
            } finally {
                this.adminSystemLoading = false;
            }
        },

        // ---- Сопоставление с пресетами и пилюли прав в таблице ----
        _samePermSet(a, b) {
            if (!Array.isArray(a) || !Array.isArray(b)) return false;
            if (a.length !== b.length) return false;
            const s = new Set(a);
            return b.every(k => s.has(k));
        },

        matchPresetObj(userObj) {
            const perms = (userObj && userObj.permissions) || [];
            const presets = (this.adminRegistry && this.adminRegistry.presets) || [];
            return presets.find(p => this._samePermSet(perms, p.permissions)) || null;
        },

        matchPresetLabel(userObj) {
            if (userObj && userObj.is_superadmin) return 'Все права';
            const found = this.matchPresetObj(userObj);
            return found ? found.label : 'Кастом';
        },

        matchPresetBadgeClass(userObj) {
            if (userObj && userObj.is_superadmin) return 'pill-amber';
            const found = this.matchPresetObj(userObj);
            if (!found) return 'pill-slate';
            const map = {
                admin: 'pill-amber',
                designer: 'pill-violet',
                director: 'pill-cyan',
                manager: 'pill-sky',
                engraver: 'pill-emerald'
            };
            return map[found.id] || 'pill-slate';
        },

        userGroupPills(userObj) {
            const pset = new Set((userObj && userObj.permissions) || []);
            const pills = [];
            if (pset.has('tab.photos')) {
                pills.push({ id: 'photos', label: 'Фото', cls: 'pill-sky' });
            }
            if (pset.has('tab.catalog')) {
                pills.push({ id: 'catalog', label: 'Каталог', cls: 'pill-rose' });
            }
            if (pset.has('tab.decoder')) {
                pills.push({ id: 'decoder', label: 'Декодер', cls: 'pill-violet' });
            }
            if (pset.has('tab.admin')) {
                pills.push({ id: 'admin', label: 'Админка', cls: 'pill-amber' });
            }
            if (pset.has('tab.analytics')) {
                pills.push({ id: 'analytics', label: 'Анализ', cls: 'pill-cyan' });
            }
            if (pset.has('tab.engraving')) {
                pills.push({ id: 'engraving', label: 'Гравировка', cls: 'pill-emerald' });
            }
            return pills;
        },

        // ---- Создание / редактирование пользователя ----
        openCreateUserModal() {
            const mgr = (this.adminRegistry.presets || []).find(p => p.id === 'manager');
            this.adminUserFormMode = 'create';
            this.adminUserEditId = null;
            this.adminUserForm = {
                username: '',
                display_name: '',
                password: '',
                generate_password: true,
                is_active: true,
                is_designer: false,
                is_superadmin: false,
                permissions: mgr ? [...mgr.permissions] : []
            };
            this._adminSinglePermsBackup = null;
            this.adminUserFormError = '';
            this.adminUserModalOpen = true;
        },

        openEditUserModal(userObj) {
            if (!this.canManageAdminUser(userObj)) {
                this.handleForbidden('Изменять аккаунт superadmin может только другой superadmin');
                return;
            }
            this.adminUserFormMode = 'edit';
            this.adminUserEditId = userObj.id;
            this.adminUserForm = {
                username: userObj.username,
                display_name: userObj.display_name || '',
                password: '',
                generate_password: false,
                is_active: !!userObj.is_active,
                is_designer: !!userObj.is_designer,
                is_superadmin: !!userObj.is_superadmin,
                permissions: userObj.is_superadmin ? this._allRegistryPermKeys() : [...(userObj.permissions || [])]
            };
            this._adminSinglePermsBackup = null;
            this.adminUserFormError = '';
            this.adminUserModalOpen = true;
        },

        closeAdminUserModal() {
            this.adminUserModalOpen = false;
            this.adminUserFormError = '';
        },

        hasFormPerm(permKey) {
            return this.adminUserForm.permissions.includes(permKey);
        },

        toggleFormPerm(permKey) {
            if (this.isPermLockedForForm(permKey)) return;
            const cur = this.adminUserForm.permissions;
            if (cur.includes(permKey)) {
                this.adminUserForm.permissions = cur.filter(k => k !== permKey);
            } else {
                this.adminUserForm.permissions = [...cur, permKey];
            }
        },

        isAdminGroupAllSelected(group) {
            const keys = (group.permissions || []).map(p => p.key);
            return keys.length > 0 && keys.every(k => this.adminUserForm.permissions.includes(k));
        },

        toggleAdminPermGroup(group) {
            if (this.adminUserForm.is_superadmin) return;
            const keys = (group.permissions || []).map(p => p.key);
            const allSelected = this.isAdminGroupAllSelected(group);
            const next = new Set(this.adminUserForm.permissions);
            if (allSelected) {
                for (const k of keys) {
                    if (!this.isPermLockedForSelf(k)) next.delete(k);
                }
            } else {
                for (const k of keys) next.add(k);
            }
            this.adminUserForm.permissions = Array.from(next);
        },

        applyAdminPreset(preset) {
            if (this.adminUserForm.is_superadmin) return;
            const next = new Set(preset.permissions || []);
            if (this.isEditingSelfAdmin()) next.add('tab.admin');
            this.adminUserForm.permissions = Array.from(next);
            if (preset.is_designer) {
                this.adminUserForm.is_designer = true;
            }
        },

        isAdminPresetActive(preset) {
            return this._samePermSet(this.adminUserForm.permissions, preset.permissions || []);
        },

        clearAdminPermissions() {
            if (this.adminUserForm.is_superadmin) return;
            this.adminUserForm.permissions = this.isEditingSelfAdmin() ? ['tab.admin'] : [];
        },

        async submitAdminUser() {
            this.adminUserFormError = '';
            const f = this.adminUserForm;

            if (this.adminUserFormMode === 'create' && !f.generate_password) {
                if (!f.password || f.password.length < (this.adminRegistry.min_password_length || 6)) {
                    this.adminUserFormError = `Пароль должен быть не короче ${this.adminRegistry.min_password_length || 6} символов`;
                    return;
                }
            }

            this.adminUserSaving = true;
            try {
                let res;
                if (this.adminUserFormMode === 'create') {
                    res = await fetch('/api/admin/users', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            username: f.username.trim(),
                            display_name: f.display_name.trim(),
                            password: f.generate_password ? '' : f.password,
                            generate_password: !!f.generate_password,
                            is_active: !!f.is_active,
                            is_designer: !!f.is_designer,
                            is_superadmin: !!f.is_superadmin,
                            permissions: f.permissions
                        })
                    });
                } else {
                    res = await fetch(`/api/admin/users/${this.adminUserEditId}`, {
                        method: 'PATCH',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            display_name: f.display_name.trim(),
                            is_active: !!f.is_active,
                            is_designer: !!f.is_designer,
                            is_superadmin: !!f.is_superadmin,
                            permissions: f.permissions
                        })
                    });
                }

                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));

                this.closeAdminUserModal();

                if (data.is_self && data.user) {
                    this.applyUserPayload(data.user);
                    this.ensureAllowedTab();
                }

                if (data.generated_password) {
                    this.openAdminSecretModal(
                        'Пользователь создан',
                        data.user.username,
                        data.generated_password
                    );
                } else {
                    this.showToast(
                        this.adminUserFormMode === 'create'
                            ? `Создан пользователь: ${data.user.username}`
                            : `Сохранено: ${data.user.username}`
                    );
                }

                await Promise.all([
                    this.fetchAdminUsers(),
                    this.fetchAdminAudit(),
                    this.fetchAdminSystem()
                ]);
            } catch (e) {
                this.adminUserFormError = e.message;
            } finally {
                this.adminUserSaving = false;
            }
        },

        // ---- Быстрое включение / отключение ----
        async toggleUserActiveQuick(userObj) {
            if (!this.canManageAdminUser(userObj) || this.isAdminSelf(userObj)) return;
            try {
                const res = await fetch(`/api/admin/users/${userObj.id}`, {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ is_active: !userObj.is_active })
                });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this.showToast(data.user.is_active ? `Активирован: ${userObj.username}` : `Отключён: ${userObj.username}`);
                await Promise.all([
                    this.fetchAdminUsers(),
                    this.fetchAdminAudit(),
                    this.fetchAdminSystem()
                ]);
            } catch (e) {
                this.showToast(e.message);
            }
        },

        // ---- Сброс пароля ----
        openResetPasswordModal(userObj) {
            if (!this.canManageAdminUser(userObj)) return;
            this.adminResetTarget = userObj;
            this.adminResetGenerate = true;
            this.adminResetPassword = '';
            this.adminResetError = '';
            this.adminResetModalOpen = true;
        },

        closeAdminResetModal() {
            this.adminResetModalOpen = false;
            this.adminResetTarget = null;
            this.adminResetPassword = '';
            this.adminResetError = '';
        },

        async submitAdminResetPassword() {
            if (!this.adminResetTarget) return;
            this.adminResetError = '';
            if (!this.adminResetGenerate && (!this.adminResetPassword || this.adminResetPassword.length < 6)) {
                this.adminResetError = 'Новый пароль должен содержать не менее 6 символов';
                return;
            }
            this.adminResetSaving = true;
            const target = this.adminResetTarget;
            try {
                const res = await fetch(`/api/admin/users/${target.id}/reset-password`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        generate_password: !!this.adminResetGenerate,
                        new_password: this.adminResetGenerate ? '' : this.adminResetPassword
                    })
                });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this.closeAdminResetModal();
                if (data.generated_password) {
                    this.openAdminSecretModal(
                        'Пароль сброшен',
                        data.username,
                        data.generated_password
                    );
                } else {
                    this.showToast(`Пароль пользователя ${data.username} обновлён`);
                }
                this.fetchAdminAudit();
            } catch (e) {
                this.adminResetError = e.message;
            } finally {
                this.adminResetSaving = false;
            }
        },

        // ---- Модалка показа временного пароля ----
        openAdminSecretModal(title, username, password) {
            this.adminSecretTitle = title;
            this.adminSecretUsername = username;
            this.adminSecretPassword = password;
            this.adminSecretModalOpen = true;
        },

        closeAdminSecretModal() {
            this.adminSecretModalOpen = false;
            this.adminSecretPassword = '';
            this.adminSecretUsername = '';
        },

        async copyAdminCredentials() {
            const text = `Логин: ${this.adminSecretUsername}
Пароль: ${this.adminSecretPassword}`;
            const ok = await this.copyText(text);
            if (ok) this.showToast('Логин и пароль скопированы');
        },

        // ---- Подтверждение удаления / сброса сессий ----
        openRevokeSessionsConfirm(userObj) {
            if (!this.canManageAdminUser(userObj)) return;
            const self = this.isAdminSelf(userObj);
            this.adminConfirmModal = {
                type: 'revoke',
                user: userObj,
                title: self ? 'Завершить другие сессии?' : 'Сбросить все сессии?',
                message: self
                    ? 'Все остальные открытые окна и устройства вашего аккаунта выйдут из системы. Текущее окно останется.'
                    : `Пользователь ${userObj.username} будет немедленно разлогинен на всех устройствах.`,
                confirmLabel: 'Сбросить сессии'
            };
        },

        openDeleteUserConfirm(userObj) {
            if (!this.canManageAdminUser(userObj) || this.isAdminSelf(userObj)) return;
            this.adminConfirmModal = {
                type: 'delete',
                user: userObj,
                title: 'Удалить пользователя?',
                message: `Аккаунт ${userObj.username}${userObj.display_name ? ' (' + userObj.display_name + ')' : ''} и все его права будут удалены без возможности восстановления.`,
                confirmLabel: 'Да, удалить'
            };
        },

        closeAdminConfirmModal() {
            if (this.adminConfirmBusy) return;
            this.adminConfirmModal = null;
        },

        async executeAdminConfirm() {
            const modal = this.adminConfirmModal;
            if (!modal || !modal.user) return;
            this.adminConfirmBusy = true;
            try {
                if (modal.type === 'revoke') {
                    const res = await fetch(`/api/admin/users/${modal.user.id}/revoke-sessions`, { method: 'POST' });
                    if (res.status === 401) { this.handleUnauthorized(); return; }
                    const data = await res.json().catch(() => ({}));
                    if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                    this.showToast(data.is_self ? 'Другие сессии завершены' : `Сессии ${data.username} сброшены`);
                } else {
                    const res = await fetch(`/api/admin/users/${modal.user.id}`, { method: 'DELETE' });
                    if (res.status === 401) { this.handleUnauthorized(); return; }
                    const data = await res.json().catch(() => ({}));
                    if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                    this.showToast(`Удалён пользователь: ${data.username}`);
                }
                this.adminConfirmModal = null;
                await Promise.all([
                    this.fetchAdminUsers(),
                    this.fetchAdminAudit(),
                    this.fetchAdminSystem()
                ]);
            } catch (e) {
                this.showToast(e.message);
            } finally {
                this.adminConfirmBusy = false;
            }
        },

        // ---- Инструменты PDF ----
        async syncCatalogsFromAdmin() {
            await this.syncCatalogsNow();
            await Promise.all([this.fetchAdminSystem(), this.fetchAdminAudit()]);
        },

        async recountCatalogPagesAdmin() {
            this.adminRecounting = true;
            this.adminRecountReport = null;
            try {
                const res = await fetch('/api/admin/catalogs/recount-pages', { method: 'POST' });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (res.status === 403) {
                    this.handleForbidden(data.detail);
                    return;
                }
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this.adminRecountReport = data;
                this.showToast(`Пересчитано: изменено ${data.updated || 0} из ${data.total || 0}`);
                const tasks = [this.fetchAdminSystem(), this.fetchAdminAudit()];
                if (this.can('tab.catalog') && this._catalogsLoaded) {
                    tasks.push(this.fetchCatalogSections(), this.fetchCatalogs());
                }
                await Promise.all(tasks);
            } catch (e) {
                this.showToast('Ошибка пересчёта: ' + e.message);
            } finally {
                this.adminRecounting = false;
            }
        },

        // ---- Массовое создание пользователей списком ----
        openBulkUsersModal() {
            const mgr = (this.adminRegistry.presets || []).find(p => p.id === 'manager');
            this.adminBulkStep = 'input';
            this.adminBulkNamesText = '';
            this.adminBulkRows = [];
            this.adminBulkExistingMap = {};
            this.adminBulkForm = {
                is_active: true,
                is_designer: false,
                is_superadmin: false,
                permissions: mgr ? [...mgr.permissions] : []
            };
            this._adminBulkPermsBackup = null;
            this.adminBulkError = '';
            this.adminBulkModalOpen = true;
        },

        closeBulkUsersModal() {
            if (this.adminBulkSaving) return;
            this.adminBulkModalOpen = false;
            this.adminBulkError = '';
        },

        bulkInputLineCount() {
            return String(this.adminBulkNamesText || '')
                .split(/[\r\n]+/)
                .map(s => s.trim())
                .filter(Boolean).length;
        },

        onAdminBulkSuperToggle(checked) {
            if (checked && !this.isSuperadmin) return;
            this.adminBulkForm.is_superadmin = !!checked;
            if (checked) {
                this._adminBulkPermsBackup = [...this.adminBulkForm.permissions];
                this.adminBulkForm.permissions = this._allRegistryPermKeys();
            } else if (Array.isArray(this._adminBulkPermsBackup)) {
                this.adminBulkForm.permissions = [...this._adminBulkPermsBackup];
                this._adminBulkPermsBackup = null;
            }
        },

        hasBulkPerm(permKey) {
            return this.adminBulkForm.permissions.includes(permKey);
        },

        toggleBulkPerm(permKey) {
            if (this.adminBulkForm.is_superadmin) return;
            const cur = this.adminBulkForm.permissions;
            if (cur.includes(permKey)) {
                this.adminBulkForm.permissions = cur.filter(k => k !== permKey);
            } else {
                this.adminBulkForm.permissions = [...cur, permKey];
            }
        },

        isBulkGroupAllSelected(group) {
            const keys = (group.permissions || []).map(p => p.key);
            return keys.length > 0 && keys.every(k => this.adminBulkForm.permissions.includes(k));
        },

        toggleBulkPermGroup(group) {
            if (this.adminBulkForm.is_superadmin) return;
            const keys = (group.permissions || []).map(p => p.key);
            const allSelected = this.isBulkGroupAllSelected(group);
            const next = new Set(this.adminBulkForm.permissions);
            if (allSelected) {
                for (const k of keys) next.delete(k);
            } else {
                for (const k of keys) next.add(k);
            }
            this.adminBulkForm.permissions = Array.from(next);
        },

        applyBulkPreset(preset) {
            if (this.adminBulkForm.is_superadmin) return;
            this.adminBulkForm.permissions = [...(preset.permissions || [])];
            if (preset.is_designer) this.adminBulkForm.is_designer = true;
        },

        isBulkPresetActive(preset) {
            return this._samePermSet(this.adminBulkForm.permissions, preset.permissions || []);
        },

        clearBulkPermissions() {
            if (this.adminBulkForm.is_superadmin) return;
            this.adminBulkForm.permissions = [];
        },

        bulkSelectedRoleSummary() {
            if (this.adminBulkForm.is_superadmin) {
                return `Все права (${this.allRegistryPermCount()})`;
            }
            const presets = (this.adminRegistry && this.adminRegistry.presets) || [];
            const found = presets.find(p => this._samePermSet(this.adminBulkForm.permissions, p.permissions || []));
            if (found) return `${found.label} (${this.adminBulkForm.permissions.length} прав)`;
            return `Кастом (${this.adminBulkForm.permissions.length} прав)`;
        },

        _indexExistingUsers(list) {
            const map = {};
            for (const u of (list || [])) {
                if (u && u.username) {
                    map[String(u.username).toLowerCase()] = u;
                }
            }
            this.adminBulkExistingMap = map;
        },

        async previewBulkUsers() {
            this.adminBulkError = '';
            if (this.bulkInputLineCount() === 0) {
                this.adminBulkError = 'Введите хотя бы одно имя';
                return;
            }
            this.adminBulkPreviewing = true;
            try {
                const res = await fetch('/api/admin/users/bulk-preview', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ names_text: this.adminBulkNamesText })
                });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (res.status === 403) {
                    this.handleForbidden(data.detail);
                    return;
                }
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                this._indexExistingUsers(data.existing_users || []);
                this.adminBulkRows = (data.rows || []).map(r => ({
                    _key: 'br-' + (this._bulkRowSeq++),
                    display_name: r.display_name || '',
                    username: r.username || ''
                }));
                this.adminBulkStep = 'review';
            } catch (e) {
                this.adminBulkError = e.message;
            } finally {
                this.adminBulkPreviewing = false;
            }
        },

        removeBulkRow(idx) {
            this.adminBulkRows.splice(idx, 1);
            this.adminBulkError = '';
        },

        get adminBulkStatuses() {
            const re = /^[A-Za-zА-Яа-яЁё0-9._-]{2,64}$/;
            const counts = {};
            const firstIdx = {};
            for (let i = 0; i < this.adminBulkRows.length; i++) {
                const low = String(this.adminBulkRows[i].username || '').trim().toLowerCase();
                if (!low) continue;
                counts[low] = (counts[low] || 0) + 1;
                if (firstIdx[low] === undefined) firstIdx[low] = i;
            }
            return this.adminBulkRows.map((row, idx) => {
                const uname = String(row.username || '').trim();
                const low = uname.toLowerCase();
                if (!uname || !re.test(uname)) {
                    return {
                        code: 'invalid',
                        label: 'Неверный формат',
                        note: '2–64 символа: буквы, цифры, . _ -',
                        cls: 'pill-rose'
                    };
                }
                if (Object.prototype.hasOwnProperty.call(this.adminBulkExistingMap, low)) {
                    const ex = this.adminBulkExistingMap[low];
                    return {
                        code: 'exists',
                        label: 'Уже есть в базе',
                        note: ex.display_name ? `${ex.username} (${ex.display_name})` : ex.username,
                        cls: 'pill-rose'
                    };
                }
                if ((counts[low] || 0) > 1) {
                    const other = firstIdx[low] === idx ? 'повторяется ниже' : `совпадает со стр. #${firstIdx[low] + 1}`;
                    return {
                        code: 'duplicate',
                        label: 'Дубль в списке',
                        note: other,
                        cls: 'pill-amber'
                    };
                }
                return {
                    code: 'ok',
                    label: 'Свободен',
                    note: '',
                    cls: 'pill-emerald'
                };
            });
        },

        get adminBulkErrorCount() {
            return this.adminBulkStatuses.filter(s => s.code !== 'ok').length;
        },

        bulkRowStatusObj(idx) {
            return this.adminBulkStatuses[idx] || { code: 'invalid', label: 'Ошибка', note: '', cls: 'pill-rose' };
        },

        bulkRowTrClass(row, idx) {
            const st = this.bulkRowStatusObj(idx);
            if (st.code === 'exists' || st.code === 'invalid') return 'is-error';
            if (st.code === 'duplicate') return 'is-dup';
            return idx % 2 === 1 ? 'is-alt' : '';
        },

        bulkRowInputClass(idx) {
            const st = this.bulkRowStatusObj(idx);
            if (st.code === 'exists' || st.code === 'invalid') return 'adm-input-error';
            if (st.code === 'duplicate') return 'adm-input-warn';
            return '';
        },

        async submitBulkUsers() {
            this.adminBulkError = '';
            if (this.adminBulkRows.length === 0) return;
            if (this.adminBulkErrorCount > 0) {
                this.adminBulkError = 'Исправьте все конфликтующие логины перед созданием списка.';
                return;
            }
            this.adminBulkSaving = true;
            try {
                const payload = {
                    users: this.adminBulkRows.map(r => ({
                        username: String(r.username || '').trim(),
                        display_name: String(r.display_name || '').trim()
                    })),
                    permissions: this.adminBulkForm.is_superadmin ? this._allRegistryPermKeys() : this.adminBulkForm.permissions,
                    is_active: !!this.adminBulkForm.is_active,
                    is_designer: !!this.adminBulkForm.is_designer,
                    is_superadmin: !!this.adminBulkForm.is_superadmin
                };
                const res = await fetch('/api/admin/users/bulk', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (res.status === 403) {
                    this.handleForbidden(data.detail);
                    return;
                }
                if (res.status === 409) {
                    if (Array.isArray(data.existing_users)) {
                        this._indexExistingUsers(data.existing_users);
                    }
                    this.adminBulkError = data.detail || 'Обнаружены занятые или повторяющиеся логины — исправьте их.';
                    return;
                }
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));

                this.adminBulkModalOpen = false;
                this.adminBulkCreated = data.created || [];
                this.adminBulkResultOpen = true;
                this.showToast(`Создано аккаунтов: ${this.adminBulkCreated.length}`);
                await Promise.all([
                    this.fetchAdminUsers(),
                    this.fetchAdminAudit(),
                    this.fetchAdminSystem()
                ]);
            } catch (e) {
                this.adminBulkError = e.message;
            } finally {
                this.adminBulkSaving = false;
            }
        },

        closeBulkResultModal() {
            this.adminBulkResultOpen = false;
            this.adminBulkCreated = [];
        },

        async copyBulkRowCreds(u) {
            const text = `Логин: ${u.username}\nПароль: ${u.password}`;
            const ok = await this.copyText(text);
            if (ok) {
                this.copiedSku = u.password;
                this.showToast(`Скопировано: ${u.username}`);
                setTimeout(() => {
                    if (this.copiedSku === u.password) this.copiedSku = '';
                }, 1500);
            }
        },

        async copyAllBulkCredentials() {
            const lines = this.adminBulkCreated.map(u => {
                const name = u.display_name ? `${u.display_name} — ` : '';
                return `${name}логин: ${u.username}, пароль: ${u.password}`;
            });
            const ok = await this.copyText(lines.join('\n'));
            if (ok) this.showToast(`Скопировано аккаунтов: ${lines.length}`);
        },

        downloadBulkCredentialsCsv() {
            const esc = (v) => {
                let s = String(v ?? '');
                if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;
                return '"' + s.replace(/"/g, '""') + '"';
            };
            const header = ['Имя', 'Логин', 'Пароль'].map(esc).join(';');
            const body = this.adminBulkCreated.map(u => [u.display_name || '', u.username, u.password].map(esc).join(';'));
            const csv = '\uFEFF' + [header, ...body].join('\r\n');
            const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            const now = new Date();
            const pad = n => String(n).padStart(2, '0');
            a.href = url;
            a.download = `new_users_${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}.csv`;
            document.body.appendChild(a);
            a.click();
            a.remove();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
        },

        adminActionLabel(action) {
            const map = {
                user_created: 'Создан',
                users_bulk_created: 'Создано списком',
                user_updated: 'Изменён',
                password_reset: 'Сброс пароля',
                sessions_revoked: 'Сброс сессий',
                user_deleted: 'Удалён',
                catalogs_recounted: 'Пересчёт PDF',
                analytics_archived: 'Архив аналитики'
            };
            return map[action] || action;
        },

        adminActionBadgeClass(action) {
            const map = {
                user_created: 'pill-emerald',
                users_bulk_created: 'pill-emerald',
                user_updated: 'pill-sky',
                password_reset: 'pill-amber',
                sessions_revoked: 'pill-violet',
                user_deleted: 'pill-rose',
                catalogs_recounted: 'pill-cyan',
                analytics_archived: 'pill-cyan'
            };
            return map[action] || 'pill-slate';
        }
    };
};
