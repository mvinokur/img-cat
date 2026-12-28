/* ============================================================================
 * frontend/assets/js/decoder.js — Вкладка «Декодер» (v0.0.2).
 * Все схемы остаются на сервере (backend/decoder.py); фронт получает только
 * текущие подсказки, разбор, допустимые замены и ambient-конфиг из /mnt/...
 * ============================================================================ */

window.DECODER_FALLBACK_HINTS = [
    'SV-A-ES-32NC-M5-02-AC220',
    'SA-AR8000-40',
    'SC-ADN-50x100-S-B-V-10C2-Y-LB',
    'SVV-ABF-10',
    'SA-AF8000-40D-5',
    'SF-NPC6/4-G01'
];

/**
 * Приводит артикул к ВЕРХНЕМУ регистру, сохраняя строчную 'x' между цифрами
 * (например, 'sc-sdaa-25x50' -> 'SC-SDAA-25x50', 'sv-dk702lla31s1x' -> 'SV-DK702LLA31S1X').
 */
window.formatDecoderSkuInput = function (raw) {
    let s = String(raw || '').toUpperCase();
    s = s.replace(/(\d)X(?=\d)/g, '$1x');
    return s;
};

window.splitDecoderCubes = function (raw) {
    const s = String(raw || '');
    const tokens = []; // { kind: 'cube'|'sep', text, display, start, end }

    function isDigitChar(ch) {
        return ch >= '0' && ch <= '9';
    }

    function sepDisplayFor(ch, prevChar) {
        if (ch === '-' || ch === '–' || ch === '—' || ch === '−' || ch === '_') return '-';
        if (ch === ' ' || ch === '\t') return '·';
        if ((ch === 'x' || ch === 'X' || ch === 'х' || ch === 'Х' || ch === '×') && isDigitChar(prevChar)) return '×';
        return null;
    }

    let buf = '';
    let bufStart = 0;

    for (let i = 0; i < s.length; i++) {
        const ch = s[i];
        const prev = i > 0 ? s[i - 1] : '';
        const sepDisp = sepDisplayFor(ch, prev);
        if (sepDisp !== null) {
            if (buf.length > 0) {
                tokens.push({ kind: 'cube', text: buf, display: buf, start: bufStart, end: i });
                buf = '';
            } else if (tokens.length > 0 && tokens[tokens.length - 1].kind === 'sep' && sepDisp === '-' && tokens[tokens.length - 1].display === '-') {
                // Два дефиса подряд ("--") -> отображаем пустой пунктирный кубик пропуска между ними
                tokens.push({ kind: 'cube', text: '', display: '', isEmptyBetweenSeps: true, start: i, end: i });
            }
            tokens.push({ kind: 'sep', text: ch, display: sepDisp, start: i, end: i + 1 });
            bufStart = i + 1;
        } else {
            if (buf.length === 0) bufStart = i;
            buf += ch;
        }
    }

    if (buf.length > 0) {
        tokens.push({ kind: 'cube', text: buf, display: buf, start: bufStart, end: s.length });
    }

    // Если пусто или заканчивается разделителем — добавляем пустой активный кубик
    if (tokens.length === 0 || tokens[tokens.length - 1].kind === 'sep') {
        tokens.push({ kind: 'cube', text: '', display: '', start: s.length, end: s.length });
    }

    return tokens;
};

window.createDecoderSlice = function () {
    return {
        decoderAvailable: true,
        decoderReleaseVersion: '',
        decoderLoading: false,
        decoderRaw: '',
        decoderCaretPos: 0,
        decoderInputFocused: false,
        decoderLocked: false,
        decoderStatus: 'empty', // empty | typing | complete_can_continue | complete_terminal | invalid | unavailable
        decoderShake: false,

        decoderHintsPool: [...window.DECODER_FALLBACK_HINTS],
        decoderHintIdx: 0,
        _decoderHintTimer: null,

        decoderEmojis: [],
        decoderTaglinesPool: [],
        decoderCurrentTagline: '',

        decoderAutoLockPending: false,
        decoderSuggest: {
            matched_series_count: 0,
            preview_series: [],
            segments: [],
            next_hints: [],
            hint_groups: [],
            active_slot_prompt: '',
            expected_sep: '',
            auto_sep: '',
            sep_fix: null,
            invalid_reason: '',
            can_finalize: false,
            has_lookup_hit: false,
            normalized: ''
        },
        decoderResult: null,
        decoderError: '',
        decoderActiveEncoderId: '',
        decoderAltFilters: {},
        decoderAltDrafts: {},

        _decoderLastRawLen: 0,
        _decoderSuggestTimer: null,
        _decoderAutoLockTimer: null,
        _decoderInvalidTimer: null,
        _decoderSuggestSeq: 0,
        _decoderDecodeSeq: 0,

        // ---- Жизненный цикл и сброс ----
        async loadDecoderData() {
            if (!this.can('tab.decoder')) return;
            this._decoderLoaded = true;
            this._startHintRotation();
            try {
                const metaRes = await fetch('/api/decoder/meta');
                if (metaRes.status === 401) {
                    this.handleUnauthorized();
                    return;
                }
                if (metaRes.status === 403) {
                    const err = await metaRes.json().catch(() => ({}));
                    this.handleForbidden(err.detail);
                    return;
                }
                if (metaRes.ok) {
                    const meta = await metaRes.json();
                    this.decoderAvailable = meta.available !== false;
                    this.decoderReleaseVersion = meta.version || '';
                    if (!this.decoderAvailable) {
                        this.decoderStatus = 'unavailable';
                    }
                    const serverHints = (meta.hints || [])
                        .map(h => h && h.sku ? window.formatDecoderSkuInput(h.sku) : '')
                        .filter(Boolean);
                    if (serverHints.length > 0) {
                        this.decoderHintsPool = serverHints;
                        this.decoderHintIdx = Math.floor(Math.random() * serverHints.length);
                    }
                    const amb = meta.ambient || {};
                    this._buildAmbientStream(amb);
                    this.decoderTaglinesPool = Array.isArray(amb.taglines) ? amb.taglines.filter(Boolean) : [];
                    this._pickRandomTagline();
                }
            } catch {
                // оставляем фон и tagline пустыми при ошибке сети
                this.decoderEmojis = [];
                this.decoderTaglinesPool = [];
                this.decoderCurrentTagline = '';
            }
            this.$nextTick(() => this.focusDecoderInput());
        },

        resetDecoderOnLogout() {
            this._clearDecoderTimers();
            this._stopHintRotation();
            this.decoderRaw = '';
            this._decoderLastRawLen = 0;
            this.decoderCaretPos = 0;
            this.decoderLocked = false;
            this.decoderStatus = 'empty';
            this.decoderResult = null;
            this.decoderError = '';
            this.decoderActiveEncoderId = '';
            this.decoderAltFilters = {};
            this.decoderAltDrafts = {};
            this.decoderEmojis = [];
            this.decoderTaglinesPool = [];
            this.decoderCurrentTagline = '';
            this.decoderSuggest = this._emptySuggest();
        },

        resetDecoder() {
            this._clearDecoderTimers();
            this.decoderRaw = '';
            this._decoderLastRawLen = 0;
            this.decoderCaretPos = 0;
            this.decoderLocked = false;
            this.decoderStatus = this.decoderAvailable ? 'empty' : 'unavailable';
            this.decoderShake = false;
            this.decoderResult = null;
            this.decoderError = '';
            this.decoderActiveEncoderId = '';
            this.decoderAltFilters = {};
            this.decoderAltDrafts = {};
            this.decoderSuggest = this._emptySuggest();
            if (this.decoderHintsPool.length > 1) {
                this.decoderHintIdx = (this.decoderHintIdx + 1) % this.decoderHintsPool.length;
            }
            this._pickRandomTagline();
            this.$nextTick(() => this.focusDecoderInput());
        },

        _emptySuggest() {
            return {
                matched_series_count: 0,
                preview_series: [],
                segments: [],
                next_hints: [],
                hint_groups: [],
                active_slot_prompt: '',
                expected_sep: '',
                auto_sep: '',
                sep_fix: null,
                invalid_reason: '',
                can_finalize: false,
                has_lookup_hit: false,
                normalized: ''
            };
        },

        _clearDecoderTimers() {
            if (this._decoderSuggestTimer) { clearTimeout(this._decoderSuggestTimer); this._decoderSuggestTimer = null; }
            if (this._decoderAutoLockTimer) { clearTimeout(this._decoderAutoLockTimer); this._decoderAutoLockTimer = null; }
            if (this._decoderInvalidTimer) { clearTimeout(this._decoderInvalidTimer); this._decoderInvalidTimer = null; }
            this.decoderAutoLockPending = false;
        },

        _startHintRotation() {
            if (this._decoderHintTimer) return;
            this._decoderHintTimer = setInterval(() => {
                if (this.activeTab === 'decoder' && !this.decoderRaw && !this.decoderLocked && this.decoderHintsPool.length > 1) {
                    this.decoderHintIdx = (this.decoderHintIdx + 1) % this.decoderHintsPool.length;
                }
            }, 4600);
        },

        _stopHintRotation() {
            if (this._decoderHintTimer) {
                clearInterval(this._decoderHintTimer);
                this._decoderHintTimer = null;
            }
        },

        refreshDecoderTagline() {
            if (!this.decoderTaglinesPool || this.decoderTaglinesPool.length === 0) return;
            this._pickRandomTagline();
        },

        _pickRandomTagline() {
            const pool = this.decoderTaglinesPool;
            if (!Array.isArray(pool) || pool.length === 0) {
                this.decoderCurrentTagline = '';
                return;
            }
            if (pool.length === 1) {
                this.decoderCurrentTagline = pool[0];
                return;
            }
            let next = pool[Math.floor(Math.random() * pool.length)];
            if (next === this.decoderCurrentTagline) {
                next = pool[(pool.indexOf(next) + 1) % pool.length];
            }
            this.decoderCurrentTagline = next;
        },

        /**
         * Собирает фоновый поток строго из файлов/списков на сервере (/mnt/.../decoder-emoji/).
         * Если всё пусто — ничего не показывает.
         */
        _buildAmbientStream(ambient) {
            const pool = [];
            const imgs = Array.isArray(ambient.emojis) ? ambient.emojis : [];
            const entries = Array.isArray(ambient.emoji_entries) ? ambient.emoji_entries : null;
            const textEmo = Array.isArray(ambient.text_emojis) ? ambient.text_emojis : [];
            const phrases = Array.isArray(ambient.phrases) ? ambient.phrases : [];

            for (const url of imgs) {
                if (url) pool.push({ kind: 'img', src: url });
            }
            if (entries) {
                for (const ent of entries) {
                    if (!ent || !ent.kind) continue;
                    if (ent.kind === 'img' && ent.src) {
                        pool.push({ kind: 'img', src: ent.src });
                    } else if (ent.kind === 'char' && ent.text) {
                        pool.push({ kind: 'char', char: ent.text });
                    } else if (ent.kind === 'seq' && Array.isArray(ent.parts) && ent.parts.length > 0) {
                        pool.push({ kind: 'seq', parts: ent.parts });
                    }
                }
            } else {
                for (const ch of textEmo) {
                    if (ch) pool.push({ kind: 'char', char: ch });
                }
            }
            for (const ph of phrases) {
                if (ph) pool.push({ kind: 'phrase', text: ph });
            }

            if (pool.length === 0) {
                this.decoderEmojis = [];
                return;
            }

            // Равномерно заполняем ~20–26 плавающих элементов в перемешанном порядке
            const targetCount = Math.min(26, Math.max(pool.length, 20));
            const expanded = [];
            while (expanded.length < targetCount) {
                const copy = [...pool];
                for (let i = copy.length - 1; i > 0; i--) {
                    const j = Math.floor(Math.random() * (i + 1));
                    const tmp = copy[i]; copy[i] = copy[j]; copy[j] = tmp;
                }
                expanded.push(...copy);
            }

            this.decoderEmojis = expanded.slice(0, targetCount).map((item, idx) => {
                const isPhrase = item.kind === 'phrase';
                const lane = (idx / targetCount) * 88 + (isPhrase ? 4 : 2);
                const jitter = (Math.random() - 0.5) * 6;
                const left = Math.max(2, Math.min(isPhrase ? 70 : (item.kind === 'seq' ? 84 : 92), lane + jitter));
                const dur = (isPhrase ? 20 + Math.random() * 14 : 15 + Math.random() * 14).toFixed(2);
                const delay = (-Math.random() * 26).toFixed(2);
                const drift = Math.round((Math.random() - 0.5) * (isPhrase ? 54 : 80));
                const rot0 = Math.round((Math.random() - 0.5) * (isPhrase ? 10 : 30));
                const rot1 = rot0 + Math.round((Math.random() - 0.5) * (isPhrase ? 12 : 34));
                const opacity = (isPhrase ? 0.17 + Math.random() * 0.15 : 0.15 + Math.random() * 0.22).toFixed(2);
                const hasLetters = item.kind === 'seq' && Array.isArray(item.parts)
                    && item.parts.some(p => p.kind !== 'img' && /\p{L}/u.test(String(p.text || '')));
                const flip = (isPhrase || hasLetters) ? 1 : (Math.random() < 0.5 ? -1 : 1);

                const vars = [
                    `left:${left.toFixed(1)}%`,
                    `--emo-dur:${dur}s`,
                    `--emo-delay:${delay}s`,
                    `--emo-drift:${drift}px`,
                    `--emo-rot0:${rot0}deg`,
                    `--emo-rot1:${rot1}deg`,
                    `--emo-op:${opacity}`,
                    `--emo-flip:${flip}`
                ];
                if (isPhrase) {
                    const fSize = Math.round(11 + Math.random() * 4);
                    vars.push(`--emo-font:${fSize}px`);
                } else {
                    const size = Math.round(48 + Math.random() * 48);
                    vars.push(`--emo-size:${size}px`);
                }

                return {
                    id: 'amb-' + idx + '-' + item.kind,
                    kind: item.kind,
                    src: item.src || '',
                    char: item.char || '',
                    text: item.text || '',
                    parts: item.parts || [],
                    style: vars.join(';')
                };
            });
        },

        // ---- Вычисляемые свойства для рендера ----
        get decoderHasInput() {
            return String(this.decoderRaw || '').trim().length > 0 || this.decoderLocked;
        },

        get decoderInputCubes() {
            return window.splitDecoderCubes(this.decoderRaw);
        },

        get decoderGhostHintCubes() {
            const sku = this.decoderHintsPool[this.decoderHintIdx] || window.DECODER_FALLBACK_HINTS[0];
            return window.splitDecoderCubes(sku).slice(0, 7);
        },

        get decoderCopyValue() {
            if (this.decoderLocked && this.decoderResult && this.decoderResult.canonical_sku) {
                return String(this.decoderResult.canonical_sku).replace(/-{2,}/g, '-');
            }
            const raw = (this.decoderSuggest && this.decoderSuggest.normalized) || window.formatDecoderSkuInput(String(this.decoderRaw || '').trim());
            return String(raw || '').replace(/-{2,}/g, '-').replace(/^-+|-+$/g, '');
        },

        get decoderBarStateClass() {
            if (this.decoderLocked) {
                if (this.decoderResult && this.decoderResult.ok) return 'is-complete';
                return 'is-invalid';
            }
            if (this.decoderStatus === 'invalid') return this.decoderShake ? 'is-invalid is-shake' : 'is-invalid';
            if (this.decoderStatus === 'complete_terminal' || this.decoderStatus === 'complete_can_continue') {
                return 'is-complete';
            }
            if (this.decoderInputFocused && this.decoderStatus === 'typing') return 'is-typing';
            return '';
        },

        get decoderLiveSegments() {
            const segs = (this.decoderSuggest && Array.isArray(this.decoderSuggest.segments))
                ? this.decoderSuggest.segments
                : [];
            return segs.filter(s => s && ((s.text && s.status !== 'skipped') || s.explicit_empty));
        },

        get decoderHintGroups() {
            return (this.decoderSuggest && Array.isArray(this.decoderSuggest.hint_groups))
                ? this.decoderSuggest.hint_groups
                : [];
        },

        get decoderHasOptionalCascade() {
            const gs = this.decoderHintGroups;
            return gs.length > 0 && gs.some(g => g && g.optional);
        },

        hintGroupCalloutText(groups, gIdx) {
            if (!Array.isArray(groups) || gIdx <= 0) return '';
            const cur = groups[gIdx];
            const skippedLabels = groups
                .slice(0, gIdx)
                .map(g => g && g.slot_pos != null ? ('#' + g.slot_pos) : (g && g.slot_name ? g.slot_name : 'предыдущий'))
                .filter(Boolean);
            const curLbl = cur && cur.slot_pos != null ? ('#' + cur.slot_pos) : '';
            const verb = skippedLabels.length > 1 ? 'можно оставить пустыми' : 'можно оставить пустым';
            const noun = skippedLabels.length > 1 ? 'шаги ' : 'шаг ';
            const target = cur && cur.optional
                ? (curLbl ? ('тогда переходите к ' + curLbl + ' (тоже необязательный):') : 'ниже следующий необязательный шаг:')
                : (curLbl ? ('ниже варианты обязательного шага ' + curLbl + ':') : 'ниже варианты обязательного шага:');
            return noun + skippedLabels.join(' и ') + ' ' + verb + ' — ' + target;
        },

        get decoderNextHints() {
            return (this.decoderSuggest && Array.isArray(this.decoderSuggest.next_hints))
                ? this.decoderSuggest.next_hints
                : [];
        },

        // ---- Управление фокусом и кареткой внутри кубиков ----
        focusDecoderInput() {
            const el = this.$refs.decoderInputEl;
            if (!el) return;
            el.focus();
            try {
                const len = el.value.length;
                el.setSelectionRange(len, len);
                this.decoderCaretPos = len;
            } catch {}
        },

        syncDecoderCaret() {
            const el = this.$refs.decoderInputEl;
            if (!el) return;
            this.decoderCaretPos = typeof el.selectionStart === 'number' ? el.selectionStart : this.decoderRaw.length;
        },

        cubeTextBeforeCaret(tok) {
            const p = this.decoderCaretPos;
            if (p <= tok.start) return '';
            if (p >= tok.end) return tok.display;
            return tok.display.slice(0, p - tok.start);
        },

        cubeTextAfterCaret(tok) {
            const p = this.decoderCaretPos;
            if (p <= tok.start) return tok.display;
            if (p >= tok.end) return '';
            return tok.display.slice(p - tok.start);
        },

        cubeHasCaret(tok, idx) {
            if (!this.decoderInputFocused || this.decoderLocked) return false;
            const p = this.decoderCaretPos;
            if (tok.text === '') {
                if (tok.isEmptyBetweenSeps) return p === tok.start;
                return p === tok.start && idx === this.decoderInputCubes.length - 1;
            }
            return p >= tok.start && p <= tok.end;
        },

        isCaretInsideFirstEmpty() {
            return !this.decoderRaw && !this.decoderLocked;
        },

        // ---- Ввод текста (авто-верхний регистр, строчная 'x' между цифрами) + живые подсказки ----
        onDecoderInput(evt) {
            const el = this.$refs.decoderInputEl;
            const inputType = evt && evt.inputType ? String(evt.inputType) : '';
            const isDeletion = inputType.startsWith('delete');
            const isComposing = Boolean(evt && evt.isComposing);

            let raw = String(this.decoderRaw || '');
            let caretBefore = el && typeof el.selectionStart === 'number' ? el.selectionStart : raw.length;
            let caretEndBefore = el && typeof el.selectionEnd === 'number' ? el.selectionEnd : caretBefore;

            // Приводим буквы к заглавным, сохраняя строчную 'x' между цифрами (и не теряя курсор)
            const formatted = window.formatDecoderSkuInput(raw);
            if (formatted !== raw) {
                const delta = formatted.length - raw.length;
                this.decoderRaw = formatted;
                raw = formatted;
                if (el) {
                    el.value = formatted;
                    try {
                        const pos = Math.max(0, Math.min(formatted.length, caretBefore + delta));
                        const posEnd = Math.max(pos, Math.min(formatted.length, caretEndBefore + delta));
                        el.setSelectionRange(pos, posEnd);
                        caretBefore = pos;
                    } catch {}
                }
            }

            const prevLen = this._decoderLastRawLen;
            this._decoderLastRawLen = raw.length;
            const isForwardTyping = !isDeletion && !isComposing && raw.length > prevLen && caretBefore === raw.length;

            this.decoderCaretPos = caretBefore;

            if (this.decoderLocked) {
                this.decoderLocked = false;
                this.decoderResult = null;
                this.decoderActiveEncoderId = '';
            }
            this.decoderError = '';
            this.decoderShake = false;
            this._clearDecoderTimers();

            if (!raw.trim()) {
                this.decoderStatus = this.decoderAvailable ? 'empty' : 'unavailable';
                this.decoderSuggest = this._emptySuggest();
                this._pickRandomTagline();
                return;
            }

            // Мягкое ожидание во время быстрого набора (115 мс)
            const seq = ++this._decoderSuggestSeq;
            const allowAutoLock = isForwardTyping;
            const silent = !isForwardTyping;
            this._decoderSuggestTimer = setTimeout(() => this._fetchDecoderSuggest(raw, seq, isForwardTyping, allowAutoLock, silent), 115);
        },

        async _fetchDecoderSuggest(raw, seq, allowAutoSep = false, allowAutoLock = false, silent = false) {
            if (!this.decoderAvailable) return;
            try {
                const qs = new URLSearchParams({ q: raw });
                if (silent) qs.set('silent', 'true');
                const res = await fetch('/api/decoder/suggest?' + qs.toString());
                if (res.status === 401) { this.handleUnauthorized(); return; }
                if (res.status === 403) return;
                if (!res.ok) return;
                const data = await res.json();
                if (seq !== this._decoderSuggestSeq || this.decoderLocked) return;

                if (data.available === false) {
                    this.decoderAvailable = false;
                    this.decoderStatus = 'unavailable';
                    return;
                }

                // Автопереход на следующий кубик (напр. SCC -> SCC-, SC-SDAA-25 -> SC-SDAA-25x),
                // только при движении вперёд и если курсор в самом конце
                if (
                    allowAutoSep &&
                    (data.auto_sep === '-' || data.auto_sep === 'x') &&
                    this.decoderRaw === raw &&
                    !raw.endsWith('-') &&
                    !raw.endsWith('_') &&
                    !raw.endsWith('x') &&
                    !raw.endsWith('X')
                ) {
                    const el = this.$refs.decoderInputEl;
                    const atEnd = !el || el.selectionStart === raw.length;
                    if (atEnd) {
                        const nextRaw = (data.normalized || raw) + data.auto_sep;
                        this.decoderRaw = nextRaw;
                        this._decoderLastRawLen = nextRaw.length;
                        this.decoderCaretPos = nextRaw.length;
                        if (el) {
                            this.$nextTick(() => {
                                try {
                                    el.setSelectionRange(nextRaw.length, nextRaw.length);
                                } catch {}
                            });
                        }
                        const nextSeq = ++this._decoderSuggestSeq;
                        this._fetchDecoderSuggest(nextRaw, nextSeq, false, allowAutoLock, silent);
                        return;
                    }
                }

                this.decoderSuggest = {
                    matched_series_count: data.matched_series_count || 0,
                    preview_series: data.preview_series || [],
                    segments: data.segments || [],
                    next_hints: data.next_hints || [],
                    hint_groups: data.hint_groups || [],
                    active_slot_prompt: data.active_slot_prompt || '',
                    expected_sep: data.expected_sep || '',
                    auto_sep: data.auto_sep || '',
                    sep_fix: data.sep_fix || null,
                    invalid_reason: data.invalid_reason || '',
                    can_finalize: !!data.can_finalize,
                    has_lookup_hit: !!data.has_lookup_hit,
                    normalized: data.normalized || ''
                };

                if (data.status === 'invalid') {
                    this._decoderInvalidTimer = setTimeout(() => {
                        if (seq !== this._decoderSuggestSeq || this.decoderLocked) return;
                        const wasInvalid = this.decoderStatus === 'invalid';
                        this.decoderStatus = 'invalid';
                        if (!wasInvalid) this._triggerDecoderShake();
                    }, 85);
                } else {
                    this.decoderStatus = data.status || 'typing';
                    if (allowAutoLock && data.status === 'complete_terminal' && data.decode && data.decode.ok) {
                        this.decoderAutoLockPending = true;
                        this._decoderAutoLockTimer = setTimeout(() => {
                            if (seq !== this._decoderSuggestSeq || this.decoderLocked) return;
                            this.decoderAutoLockPending = false;
                            this._applyDecodedPayload(data.decode, false);
                        }, 350);
                    } else {
                        this.decoderAutoLockPending = false;
                    }
                }
            } catch {
                // не роняем ввод при кратковременной ошибке сети
            }
        },

        _triggerDecoderShake() {
            this.decoderShake = false;
            this.$nextTick(() => {
                this.decoderShake = true;
                setTimeout(() => { this.decoderShake = false; }, 380);
            });
        },

        // ---- Фиксация разбора (Enter или авто-финал) ----
        async submitDecoder(preferredEncoderId = '') {
            this._clearDecoderTimers();
            const raw = String(this.decoderRaw || '').trim();
            if (!raw) return;
            await this.decodeSkuLocked(raw, preferredEncoderId);
        },

        async decodeSkuLocked(rawSku, preferredEncoderId = '') {
            const seq = ++this._decoderDecodeSeq;
            this.decoderLoading = true;
            this.decoderError = '';
            try {
                const params = new URLSearchParams({ q: rawSku });
                if (preferredEncoderId) params.set('encoder_id', preferredEncoderId);
                const res = await fetch('/api/decoder/decode?' + params.toString());
                if (res.status === 401) { this.handleUnauthorized(); return; }
                const data = await res.json().catch(() => ({}));
                if (res.status === 403) {
                    this.handleForbidden(data.detail);
                    this.decoderError = data.detail || 'Нет доступа к декодеру';
                    this.decoderLocked = true;
                    this.decoderStatus = 'invalid';
                    return;
                }
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                if (seq !== this._decoderDecodeSeq) return;
                if (data.available === false) {
                    this.decoderAvailable = false;
                    this.decoderStatus = 'unavailable';
                    return;
                }
                this._applyDecodedPayload(data, true);
            } catch (e) {
                this.decoderError = e.message || 'Ошибка разбора артикула';
                this.decoderLocked = true;
                this.decoderStatus = 'invalid';
            } finally {
                this.decoderLoading = false;
            }
        },

        _applyDecodedPayload(payload, syncInputText) {
            this._clearDecoderTimers();
            this.decoderResult = payload;
            this.decoderLocked = true;
            this.decoderAltFilters = {};
            this._seedAltDrafts(payload);
            if (payload && payload.match) {
                this.decoderActiveEncoderId = payload.match.encoder_id || '';
                if (syncInputText && payload.canonical_sku) {
                    this.decoderRaw = payload.canonical_sku;
                    this._decoderLastRawLen = this.decoderRaw.length;
                }
                this.decoderStatus = 'complete_terminal';
            } else if (payload && payload.ok) {
                this.decoderActiveEncoderId = '';
                if (syncInputText && payload.canonical_sku) {
                    this.decoderRaw = payload.canonical_sku;
                    this._decoderLastRawLen = this.decoderRaw.length;
                }
                this.decoderStatus = 'complete_terminal';
            } else {
                this.decoderActiveEncoderId = '';
                if (syncInputText && payload && payload.normalized) {
                    this.decoderRaw = payload.normalized;
                    this._decoderLastRawLen = this.decoderRaw.length;
                }
                this.decoderStatus = 'invalid';
                this._triggerDecoderShake();
            }
        },

        _seedAltDrafts(payload) {
            const drafts = {};
            const tokens = (payload && payload.match && payload.match.tokens) || [];
            for (const t of tokens) {
                const alt = t.alternatives;
                if (!alt) continue;
                if (alt.kind === 'number' || alt.kind === 'text') {
                    drafts[t.index] = { value: alt.current || '' };
                } else if (alt.kind === 'compound_pair') {
                    drafts[t.index] = { outer: alt.current_outer || '', inner: alt.current_inner || '' };
                }
            }
            this.decoderAltDrafts = drafts;
        },

        // ---- Интерактивные действия ----
        insertDecoderSep(sep) {
            if (!sep) return;
            const cur = String(this.decoderRaw || '');
            const base = (this.decoderSuggest && this.decoderSuggest.normalized) || cur;
            const trimmed = base.replace(/[-_xX\s]+$/, '');
            const nextRaw = trimmed + sep;
            this._applyLiveReplacement(nextRaw);
        },

        insertDecoderHint(hint) {
            if (!hint) return;
            if (hint.kind === 'empty_finalize') {
                this.submitDecoder();
                return;
            }
            let add = hint.insert !== undefined ? String(hint.insert) : '';
            if (!add && hint.token && hint.kind === 'lookup') {
                this.decoderRaw = window.formatDecoderSkuInput(hint.token);
                this._decoderLastRawLen = this.decoderRaw.length;
                this.submitDecoder();
                return;
            }
            if (!add) {
                // Подсказка диапазона/шаблона без готового значения (или пустой слот перед слитным слотом) — возвращаем фокус
                this.$nextTick(() => this.focusDecoderInput());
                return;
            }
            const base = (this.decoderSuggest && this.decoderSuggest.normalized) || String(this.decoderRaw || '');
            const preserveSep = Boolean(hint.preserve_leading_sep || hint.kind === 'empty');
            if (!preserveSep && (base.endsWith('-') || base.endsWith('_') || base.endsWith('x') || base.endsWith('X')) && (add.startsWith('-') || add.startsWith('x'))) {
                add = add.slice(1);
            }
            const isValueStep = hint.kind === 'value' || hint.kind === 'lookup';
            this._applyLiveReplacement(base + add, { allowAutoLock: isValueStep, silent: !isValueStep });
        },

        applySepFix(fix) {
            if (!fix || !fix.suggested_sku) return;
            if (fix.is_complete) {
                this.decoderRaw = fix.suggested_sku;
                this._decoderLastRawLen = this.decoderRaw.length;
                this.submitDecoder();
            } else {
                this._applyLiveReplacement(fix.suggested_sku);
            }
        },

        applyPartialHint(hint) {
            if (!hint) return;
            const target = hint.insert_sku || '';
            if (!target) return;
            this._applyLiveReplacement(target);
        },

        trimPartialToBase(partial) {
            if (!partial) return;
            const target = partial.trim_to_sku || partial.base_prefix || '';
            if (!target) return;
            this._applyLiveReplacement(target);
        },

        _applyLiveReplacement(nextSku, opts = {}) {
            const allowAutoLock = Boolean(opts.allowAutoLock);
            const silent = opts.silent !== undefined ? Boolean(opts.silent) : !allowAutoLock;
            this._clearDecoderTimers();
            this.decoderLocked = false;
            this.decoderResult = null;
            this.decoderError = '';
            this.decoderShake = false;
            this.decoderActiveEncoderId = '';
            this.decoderRaw = nextSku;
            this._decoderLastRawLen = nextSku.length;
            this.decoderCaretPos = nextSku.length;
            this.decoderStatus = 'typing';
            const seq = ++this._decoderSuggestSeq;
            this.$nextTick(() => {
                this.focusDecoderInput();
                if (nextSku.trim()) this._fetchDecoderSuggest(nextSku, seq, false, allowAutoLock, silent);
            });
        },

        editDecoderManually() {
            this._clearDecoderTimers();
            this.decoderLocked = false;
            this.decoderResult = null;
            this.decoderActiveEncoderId = '';
            const raw = this.decoderRaw;
            this._decoderLastRawLen = raw.length;
            const seq = ++this._decoderSuggestSeq;
            this.$nextTick(() => {
                this.focusDecoderInput();
                // Никакой авто-фиксации и аналитического шума при нажатии «Изменить»!
                if (raw.trim()) this._fetchDecoderSuggest(raw, seq, false, false, true);
            });
        },

        useDecoderExample(sku) {
            if (!sku) return;
            this.decoderRaw = window.formatDecoderSkuInput(sku);
            this._decoderLastRawLen = this.decoderRaw.length;
            this.decoderCaretPos = this.decoderRaw.length;
            this.submitDecoder();
        },

        copyDecoderSku() {
            const val = this.decoderCopyValue;
            if (!val) return;
            this.copySku(val);
        },

        openDecoderPdf(catalogPdfId) {
            if (!catalogPdfId) return;
            this.openCatalogById(catalogPdfId);
        },

        switchDecoderEncoder(encoderId) {
            if (!encoderId) return;
            this.decodeSkuLocked(this.decoderCopyValue || this.decoderRaw, encoderId);
        },

        // ---- Сборка нового артикула при клике по «Что можно поменять» ----
        _rebuildSkuWithReplacement(tokIdx, replacementValue) {
            const match = this.decoderResult && this.decoderResult.match;
            if (!match || !Array.isArray(match.tokens)) return '';
            let out = '';
            let carriedSep = '';
            for (const t of match.tokens) {
                const rawSep = (t.grammar_sep !== undefined) ? t.grammar_sep : (t.sep_before || '');
                const effSep = rawSep || carriedSep || '';
                if (t.index === tokIdx) {
                    if (replacementValue) {
                        out += effSep + replacementValue;
                        carriedSep = '';
                    } else {
                        carriedSep = effSep;
                    }
                } else if (t.skipped) {
                    carriedSep = effSep;
                } else if (t.value) {
                    out += effSep + t.value;
                    carriedSep = '';
                }
            }
            return out;
        },

        applyAltChoice(tokIdx, insertValue) {
            const nextSku = this._rebuildSkuWithReplacement(tokIdx, insertValue);
            if (!nextSku) return;
            this.decoderRaw = nextSku;
            this._decoderLastRawLen = nextSku.length;
            this.decodeSkuLocked(nextSku, this.decoderActiveEncoderId);
        },

        applyAltWildcard(tok, posIdx, newChar) {
            const alt = tok.alternatives;
            if (!alt || alt.kind !== 'wildcard_mask') return;
            const chars = String(alt.current || '').split('');
            while (chars.length <= posIdx) chars.push('1');
            chars[posIdx] = newChar;
            const nextVal = (alt.prefix || '') + chars.join('');
            const nextSku = this._rebuildSkuWithReplacement(tok.index, nextVal);
            if (!nextSku) return;
            this.decoderRaw = nextSku;
            this._decoderLastRawLen = nextSku.length;
            this.decodeSkuLocked(nextSku, this.decoderActiveEncoderId);
        },

        applyAltDraft(tok, mode) {
            const d = this.decoderAltDrafts[tok.index];
            const alt = tok.alternatives;
            if (!d || !alt) return;
            const prefix = alt.prefix || '';
            let nextVal = '';
            if (mode === 'compound_pair') {
                const o = String(d.outer || '').trim();
                const inn = String(d.inner || '').trim();
                if (!o || !inn) return;
                nextVal = `${prefix}${o}/${inn}`;
            } else {
                const v = String(d.value || '').trim().toUpperCase();
                if (!v && alt.optional) nextVal = '';
                else if (!v) return;
                else nextVal = `${prefix}${v}`;
            }
            const nextSku = this._rebuildSkuWithReplacement(tok.index, nextVal);
            if (!nextSku) return;
            this.decoderRaw = nextSku;
            this._decoderLastRawLen = nextSku.length;
            this.decodeSkuLocked(nextSku, this.decoderActiveEncoderId);
        },

        filteredAltItems(tok) {
            const alt = tok && tok.alternatives;
            if (!alt || !Array.isArray(alt.items)) return [];
            const q = String(this.decoderAltFilters[tok.index] || '').trim().toLowerCase();
            if (!q) return alt.items;
            return alt.items.filter(it =>
                String(it.code || '').toLowerCase().includes(q) ||
                String(it.desc || '').toLowerCase().includes(q)
            );
        },

        hasAnyAlternatives(tok) {
            const alt = tok && tok.alternatives;
            if (!alt) return false;
            if (alt.kind === 'choices') {
                return (alt.items && alt.items.length > 1) ||
                       (alt.patterns && alt.patterns.length > 0) ||
                       (alt.ranges && alt.ranges.length > 0);
            }
            return true;
        },

        decoderTokenColorClass(idx) {
            return 'dec-tok-c' + (idx % 4);
        }
    };
};
