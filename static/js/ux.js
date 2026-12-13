(function () {
    function round2(value) {
        return Math.round(Number(value) * 100 + 1e-9) / 100;
    }

    function parseBrl(raw) {
        if (raw === null || raw === undefined) return 0;
        if (typeof raw === 'number') return Number.isFinite(raw) ? raw : 0;
        const cleaned = String(raw).trim().replace(/R\$/g, '').replace(/\s+/g, '');
        if (!cleaned) return 0;
        const normalized = cleaned.includes(',')
            ? cleaned.replace(/\./g, '').replace(',', '.')
            : cleaned;
        const num = Number.parseFloat(normalized);
        return Number.isFinite(num) ? Math.max(0, num) : 0;
    }

    function formatBrl(value) {
        const safe = Math.max(0, round2(value));
        const [intPart, decPart] = safe.toFixed(2).split('.');
        return `${intPart.replace(/\B(?=(\d{3})+(?!\d))/g, '.')},${decPart}`;
    }

    function parseIsoUtc(isoStr) {
        if (!isoStr || typeof isoStr !== 'string') return null;
        const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(isoStr.trim());
        if (!match) return null;
        const y = Number(match[1]);
        const m = Number(match[2]);
        const d = Number(match[3]);
        return Date.UTC(y, m - 1, d);
    }

    function formatIsoToBr(isoStr) {
        const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(isoStr || '').trim());
        if (!match) return isoStr || '';
        return `${match[3]}/${match[2]}/${match[1]}`;
    }

    function computeDaysOverdue(dueDateIso, paidDateIso) {
        const dueUtc = parseIsoUtc(dueDateIso);
        const paidUtc = parseIsoUtc(paidDateIso);
        if (dueUtc === null || paidUtc === null) return 0;
        return Math.max(0, Math.round((paidUtc - dueUtc) / 86400000));
    }

    function computePendingSuggestedFee({
        amount,
        alreadyPaid,
        recordedFee,
        dueDateIso,
        paidDateIso,
        lateFeePercent,
        dailyInterestPercent,
    }) {
        if (recordedFee > 0) return 0;
        const days = computeDaysOverdue(dueDateIso, paidDateIso);
        if (days <= 0) return 0;
        const base = Math.max(0, round2(amount - alreadyPaid));
        const fine = base * (lateFeePercent / 100);
        const mora = base * (dailyInterestPercent / 100) * days;
        return round2(fine + mora);
    }

    function normalizeSearch(value) {
        return String(value || '')
            .normalize('NFD')
            .replace(/[\u0300-\u036f]/g, '')
            .toLowerCase()
            .trim();
    }

    function onlyDigits(value) {
        return String(value || '').replace(/\D/g, '');
    }

    function readJsonScript(id, fallback) {
        const el = document.getElementById(id);
        if (!el) return fallback;
        try {
            return JSON.parse(el.textContent || '');
        } catch {
            return fallback;
        }
    }

    function getCookieCsrf(root) {
        const formInput = root && root.closest && root.closest('form')
            ? root.closest('form').querySelector('input[name="csrfmiddlewaretoken"]')
            : null;
        if (formInput && formInput.value) return formInput.value;
        const scopedInput = (root || document).querySelector('input[name="csrfmiddlewaretoken"]');
        if (scopedInput && scopedInput.value) return scopedInput.value;
        const docInput = document.querySelector('input[name="csrfmiddlewaretoken"]');
        if (docInput && docInput.value) return docInput.value;
        const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : '';
    }

    function trapTabInModal(container, event) {
        if (event.key !== 'Tab' || !container) return;
        const focusable = Array.from(
            container.querySelectorAll(
                'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
            )
        ).filter((el) => el.offsetParent !== null);
        if (!focusable.length) return;
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) {
            event.preventDefault();
            last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
            event.preventDefault();
            first.focus();
        }
    }

    function registerAlpineComponents() {
        if (!window.Alpine || window.Alpine.__djangiotaUxRegistered) return;
        window.Alpine.__djangiotaUxRegistered = true;

        window.Alpine.data('djangiotaQuickSettleModal', () => ({
            open: true,
            submitting: false,
            openerEl: null,

            init() {
                this.openerEl = document.activeElement;
                this.$nextTick(() => {
                    const preferred =
                        this.$refs.dialog &&
                        (this.$refs.dialog.querySelector('input[name="received_amount"]') ||
                            this.$refs.dialog.querySelector('a, button'));
                    if (preferred && typeof preferred.focus === 'function') {
                        preferred.focus();
                    }
                });
            },

            onKeydown(event) {
                if (!this.open) return;
                if (event.key === 'Escape') {
                    event.preventDefault();
                    this.close();
                    return;
                }
                trapTabInModal(this.$refs.dialog, event);
            },

            close() {
                if (!this.open || this.submitting) return;
                this.open = false;
                const el = this.$root;
                const target = this.openerEl;
                this.openerEl = null;
                setTimeout(() => {
                    if (el && el.isConnected) el.remove();
                    if (target && target.isConnected && typeof target.focus === 'function') {
                        target.focus();
                    }
                }, 150);
            },
        }));

        window.Alpine.data('djangiotaSettleForm', (configId) => ({
            submitting: false,
            amount: 0,
            alreadyPaid: 0,
            recordedFee: 0,
            dueDate: '',
            lateFeePercent: 0,
            dailyInterestPercent: 0,
            daysOverdue: 0,
            suggestedFee: 0,
            currentFee: 0,
            currentDiscount: 0,
            currentReceived: 0,
            netTotal: 0,

            init() {
                const cfg = readJsonScript(configId, {});
                this.amount = parseBrl(cfg.amount);
                this.alreadyPaid = parseBrl(cfg.alreadyPaid);
                this.recordedFee = parseBrl(cfg.recordedFee);
                this.dueDate = cfg.dueDate || '';
                this.lateFeePercent = parseBrl(cfg.lateFeePercent);
                this.dailyInterestPercent = parseBrl(cfg.dailyInterestPercent);

                this.$nextTick(() => {
                    this.readFromInputs();
                    this.recomputeDateMetrics();
                    this.recomputeNetTotal();
                });
            },

            _input(name) {
                return this.$root.querySelector(`[name="${name}"]`);
            },

            readFromInputs() {
                const feeEl = this._input('late_fee_amount');
                const discEl = this._input('discount_amount');
                const recEl = this._input('received_amount');
                this.currentFee = feeEl ? parseBrl(feeEl.value) : 0;
                this.currentDiscount = discEl ? parseBrl(discEl.value) : 0;
                this.currentReceived = recEl ? parseBrl(recEl.value) : 0;
            },

            recomputeDateMetrics() {
                const dateEl = this._input('paid_date');
                const paidIso = dateEl ? dateEl.value : '';
                this.daysOverdue = computeDaysOverdue(this.dueDate, paidIso);
                this.suggestedFee = computePendingSuggestedFee({
                    amount: this.amount,
                    alreadyPaid: this.alreadyPaid,
                    recordedFee: this.recordedFee,
                    dueDateIso: this.dueDate,
                    paidDateIso: paidIso,
                    lateFeePercent: this.lateFeePercent,
                    dailyInterestPercent: this.dailyInterestPercent,
                });
            },

            recomputeNetTotal() {
                this.netTotal = Math.max(
                    0,
                    round2(this.amount + this.currentFee - this.currentDiscount - this.alreadyPaid)
                );
            },

            setFieldCurrency(name, value) {
                const el = this._input(name);
                if (!el) return;
                el.value = formatBrl(value);
            },

            onPaidDateChange() {
                this.readFromInputs();
                const prevNetTotal = this.netTotal;
                const wasTrackingFull = Math.abs(this.currentReceived - prevNetTotal) < 0.01;

                this.recomputeDateMetrics();
                if (this.recordedFee <= 0) {
                    this.currentFee = this.suggestedFee;
                    this.setFieldCurrency('late_fee_amount', this.currentFee);
                }
                this.recomputeNetTotal();
                if (wasTrackingFull) {
                    this.currentReceived = this.netTotal;
                    this.setFieldCurrency('received_amount', this.currentReceived);
                }
            },

            onFeeOrDiscountInput() {
                const prevNetTotal = this.netTotal;
                this.readFromInputs();
                const wasTrackingFull = Math.abs(this.currentReceived - prevNetTotal) < 0.01;
                this.recomputeNetTotal();
                if (wasTrackingFull) {
                    this.currentReceived = this.netTotal;
                    this.setFieldCurrency('received_amount', this.currentReceived);
                }
            },

            onReceivedInput() {
                this.readFromInputs();
            },

            applyFull() {
                this.readFromInputs();
                this.recomputeNetTotal();
                this.currentReceived = this.netTotal;
                this.setFieldCurrency('received_amount', this.currentReceived);
            },

            zeroFee() {
                const prevNetTotal = this.netTotal;
                this.readFromInputs();
                const wasTrackingFull = Math.abs(this.currentReceived - prevNetTotal) < 0.01;
                this.currentFee = 0;
                this.setFieldCurrency('late_fee_amount', 0);
                this.recomputeNetTotal();
                if (wasTrackingFull || this.currentReceived > this.netTotal) {
                    this.currentReceived = this.netTotal;
                    this.setFieldCurrency('received_amount', this.currentReceived);
                }
            },

            applyHalf() {
                this.readFromInputs();
                this.recomputeNetTotal();
                const half = round2(this.netTotal / 2);
                this.currentReceived = half;
                this.setFieldCurrency('received_amount', half);
            },

            onAfterHtmxRequest(event) {
                const xhr = event && event.detail ? event.detail.xhr : null;
                if (!xhr || !xhr.getResponseHeader('HX-Redirect')) {
                    this.submitting = false;
                    this.$dispatch('quick-settle-submitting', false);
                }
            },

            get remainingAfter() {
                return Math.max(0, round2(this.netTotal - this.currentReceived));
            },

            get overpaidAmount() {
                return Math.max(0, round2(this.currentReceived - this.netTotal));
            },

            get isPartialPreview() {
                return this.currentReceived > 0 && this.remainingAfter > 0;
            },

            fmt(value) {
                return `R$ ${formatBrl(value)}`;
            },
        }));

        window.Alpine.data('djangiotaBatchSettle', (initialDateIso) => ({
            selectedIds: [],
            itemsById: {},
            paidDate: initialDateIso || '',
            paymentMethod: 'pix',
            applyFees: true,
            confirmOpen: false,
            submitting: false,
            openerEl: null,

            init() {
                this.refreshMap();
                this.$watch('applyFees', () => {
                    if (this.selectedCount > 0) this.$nextTick(() => this.notifyShark());
                });
                this.$watch('paidDate', () => {
                    if (this.selectedCount > 0) this.$nextTick(() => this.notifyShark());
                });
            },

            notifyShark() {
                window.dispatchEvent(
                    new CustomEvent('shark:batch-selection', {
                        detail: {
                            count: this.selectedCount,
                            totalFormatted: this.formattedSelectedTotal,
                            applyFees: Boolean(this.applyFees),
                        },
                    })
                );
            },

            refreshMap() {
                const map = {};
                this.$root.querySelectorAll('input[data-batch-payment]').forEach((cb) => {
                    map[String(cb.value)] = {
                        remaining: parseBrl(cb.dataset.amount),
                        nominal: parseBrl(cb.dataset.nominal),
                        alreadyPaid: parseBrl(cb.dataset.alreadyPaid),
                        recordedFee: parseBrl(cb.dataset.recordedFee),
                        discount: parseBrl(cb.dataset.discount),
                        dueDate: cb.dataset.dueDate || '',
                        lateFeePercent: parseBrl(cb.dataset.lateFeePercent),
                        dailyInterestPercent: parseBrl(cb.dataset.dailyInterestPercent),
                    };
                });
                this.itemsById = map;
            },

            get allIds() {
                return Object.keys(this.itemsById);
            },

            get selectedCount() {
                return this.selectedIds.length;
            },

            get isAllSelected() {
                return this.allIds.length > 0 && this.selectedIds.length === this.allIds.length;
            },

            itemTotalForDate(item) {
                if (!item) return 0;
                if (!this.applyFees) return item.remaining;
                const pendingFee = computePendingSuggestedFee({
                    amount: item.nominal,
                    alreadyPaid: item.alreadyPaid,
                    recordedFee: item.recordedFee,
                    dueDateIso: item.dueDate,
                    paidDateIso: this.paidDate,
                    lateFeePercent: item.lateFeePercent,
                    dailyInterestPercent: item.dailyInterestPercent,
                });
                const effectiveFee = round2(item.recordedFee + pendingFee);
                return Math.max(
                    0,
                    round2(item.nominal + effectiveFee - item.discount - item.alreadyPaid)
                );
            },

            get formattedSelectedTotal() {
                const total = this.selectedIds.reduce(
                    (acc, id) => acc + this.itemTotalForDate(this.itemsById[String(id)]),
                    0
                );
                return `R$ ${formatBrl(total)}`;
            },

            get formattedPaidDate() {
                return formatIsoToBr(this.paidDate);
            },

            get paymentMethodLabel() {
                const current = this.paymentMethod;
                const select = this.$refs.methodSelect;
                if (!select) return current;
                const opt = Array.from(select.options).find((o) => o.value === current);
                return opt ? opt.text : current;
            },

            toggleAll(checked) {
                this.selectedIds = checked ? [...this.allIds] : [];
                this.$nextTick(() => this.notifyShark());
            },

            toggleItem(id, checked) {
                const key = String(id);
                if (checked) {
                    if (!this.selectedIds.includes(key)) {
                        this.selectedIds = [...this.selectedIds, key];
                    }
                } else {
                    this.selectedIds = this.selectedIds.filter((item) => String(item) !== key);
                }
                this.$nextTick(() => this.notifyShark());
            },

            clearSelection() {
                this.selectedIds = [];
                this.confirmOpen = false;
                this.$nextTick(() => this.notifyShark());
            },

            openConfirm() {
                if (this.selectedCount === 0 || this.submitting) return;
                this.openerEl = document.activeElement;
                this.confirmOpen = true;
                this.$nextTick(() => {
                    if (this.$refs.batchCancelBtn) this.$refs.batchCancelBtn.focus();
                });
            },

            closeConfirm() {
                if (this.submitting) return;
                this.confirmOpen = false;
                const target = this.openerEl;
                this.openerEl = null;
                if (target && target.isConnected && typeof target.focus === 'function') {
                    this.$nextTick(() => target.focus());
                }
            },

            onConfirmKeydown(event) {
                if (!this.confirmOpen) return;
                if (event.key === 'Escape') {
                    event.preventDefault();
                    this.closeConfirm();
                    return;
                }
                trapTabInModal(this.$refs.batchConfirmDialog, event);
            },

            submitBatch() {
                if (this.submitting || this.selectedCount === 0) return;
                this.submitting = true;
                if (this.$refs.batchForm) {
                    this.$refs.batchForm.submit();
                }
            },
        }));

        window.Alpine.data('djangiotaDebtorCombobox', (opts) => ({
            debtors: [],
            selectedId: '',
            query: '',
            open: false,
            highlightedIndex: 0,
            quickCreateUrl: '',
            quickModalOpen: false,
            quickSubmitting: false,
            quickErrors: {},
            quickGeneralError: '',
            quickName: '',
            quickEmail: '',
            quickOpenerEl: null,

            init() {
                this.debtors = readJsonScript(opts.configId, []);
                this.quickCreateUrl = opts.quickCreateUrl || '';
                const initialId = String(this.$root.dataset.initialId || '').trim();
                if (initialId) {
                    const found = this.debtors.find((d) => String(d.id) === initialId);
                    if (found) {
                        this.selectedId = String(found.id);
                        this.query = found.name;
                    }
                }
            },

            get selectedDebtor() {
                if (!this.selectedId) return null;
                return this.debtors.find((d) => String(d.id) === String(this.selectedId)) || null;
            },

            get filteredDebtors() {
                const q = normalizeSearch(this.query);
                const qDigits = onlyDigits(this.query);
                if (!q) return this.debtors;
                if (this.selectedDebtor && normalizeSearch(this.selectedDebtor.name) === q) {
                    return this.debtors;
                }
                return this.debtors.filter((d) => {
                    const nameMatch = normalizeSearch(d.name).includes(q);
                    const docMatch =
                        qDigits.length > 0 &&
                        (String(d.raw_document || '').includes(qDigits) ||
                            onlyDigits(d.document || '').includes(qDigits));
                    return nameMatch || docMatch;
                });
            },

            get activeDescendantId() {
                if (!this.open) return null;
                const item = this.filteredDebtors[this.highlightedIndex];
                return item ? `debtor-option-${item.id}` : null;
            },

            openDropdown() {
                this.open = true;
                this.highlightedIndex = 0;
            },

            closeDropdown() {
                this.open = false;
                if (this.selectedDebtor) {
                    this.query = this.selectedDebtor.name;
                } else if (!this.selectedId) {
                    this.query = '';
                }
            },

            onInput() {
                this.open = true;
                this.highlightedIndex = 0;
                if (
                    this.selectedDebtor &&
                    normalizeSearch(this.query) !== normalizeSearch(this.selectedDebtor.name)
                ) {
                    this.selectedId = '';
                    this.notifyHiddenChange();
                }
            },

            moveHighlight(step) {
                if (!this.open) {
                    this.open = true;
                    this.highlightedIndex = 0;
                    return;
                }
                const list = this.filteredDebtors;
                if (!list.length) return;
                this.highlightedIndex = (this.highlightedIndex + step + list.length) % list.length;
                this.$nextTick(() => {
                    const activeId = this.activeDescendantId;
                    const optEl = activeId ? document.getElementById(activeId) : null;
                    if (optEl && typeof optEl.scrollIntoView === 'function') {
                        optEl.scrollIntoView({ block: 'nearest' });
                    }
                });
            },

            selectHighlighted() {
                const list = this.filteredDebtors;
                if (this.open && list[this.highlightedIndex]) {
                    this.selectDebtor(list[this.highlightedIndex]);
                }
            },

            selectDebtor(debtor) {
                this.selectedId = String(debtor.id);
                this.query = debtor.name;
                this.open = false;
                this.$nextTick(() => this.notifyHiddenChange());
            },

            clearSelection() {
                this.selectedId = '';
                this.query = '';
                this.open = true;
                this.highlightedIndex = 0;
                this.$nextTick(() => {
                    this.notifyHiddenChange();
                    if (this.$refs.searchInput) this.$refs.searchInput.focus();
                });
            },

            notifyHiddenChange() {
                if (this.$refs.hiddenInput) {
                    this.$refs.hiddenInput.value = this.selectedId;
                    this.$refs.hiddenInput.dispatchEvent(new Event('change', { bubbles: true }));
                }
            },

            openQuickModal() {
                this.quickOpenerEl = document.activeElement;
                this.open = false;
                this.quickErrors = {};
                this.quickGeneralError = '';
                this.quickName =
                    this.query && (!this.selectedDebtor || this.query !== this.selectedDebtor.name)
                        ? this.query.trim()
                        : '';
                this.quickEmail = '';
                this.quickModalOpen = true;
                this.$nextTick(() => {
                    if (this.$refs.quickDocInput) this.$refs.quickDocInput.value = '';
                    if (this.$refs.quickWhatsappInput) this.$refs.quickWhatsappInput.value = '';
                    if (window.DjangiotaMasks && this.$refs.quickModalDialog) {
                        window.DjangiotaMasks.bindMasks(this.$refs.quickModalDialog);
                    }
                    if (this.$refs.quickNameInput) this.$refs.quickNameInput.focus();
                });
            },

            closeQuickModal({ restoreFocus = true } = {}) {
                if (this.quickSubmitting) return;
                this.quickModalOpen = false;
                this.quickErrors = {};
                this.quickGeneralError = '';
                const target = restoreFocus ? this.quickOpenerEl : this.$refs.searchInput;
                this.quickOpenerEl = null;
                if (target && target.isConnected && typeof target.focus === 'function') {
                    this.$nextTick(() => target.focus());
                }
            },

            onQuickModalKeydown(event) {
                if (!this.quickModalOpen) return;
                if (event.key === 'Escape') {
                    event.preventDefault();
                    this.closeQuickModal();
                    return;
                }
                trapTabInModal(this.$refs.quickModalDialog, event);
            },

            async submitQuickDebtor() {
                if (this.quickSubmitting) return;
                this.quickSubmitting = true;
                this.quickErrors = {};
                this.quickGeneralError = '';

                const docVal = this.$refs.quickDocInput ? this.$refs.quickDocInput.value : '';
                const waVal = this.$refs.quickWhatsappInput
                    ? this.$refs.quickWhatsappInput.value
                    : '';

                const formData = new FormData();
                formData.append('name', this.quickName.trim());
                formData.append('document', String(docVal || '').trim());
                formData.append('whatsapp', String(waVal || '').trim());
                formData.append('email', this.quickEmail.trim());

                try {
                    const resp = await fetch(this.quickCreateUrl, {
                        method: 'POST',
                        headers: {
                            'X-CSRFToken': getCookieCsrf(this.$root),
                            'X-Requested-With': 'XMLHttpRequest',
                        },
                        credentials: 'same-origin',
                        body: formData,
                    });
                    const data = await resp.json();
                    if (!resp.ok || !data.ok) {
                        this.quickErrors = data.errors || {};
                        if (!Object.keys(this.quickErrors).length) {
                            this.quickGeneralError =
                                'Não foi possível cadastrar o cliente. Verifique os dados.';
                        }
                        return;
                    }
                    const created = data.debtor;
                    this.debtors.push(created);
                    this.debtors.sort((a, b) => a.name.localeCompare(b.name, 'pt-BR'));
                    this.selectDebtor(created);
                    this.quickSubmitting = false;
                    this.closeQuickModal({ restoreFocus: false });
                } catch {
                    this.quickGeneralError = 'Erro de comunicação ao cadastrar o cliente.';
                } finally {
                    this.quickSubmitting = false;
                }
            },
        }));

        window.Alpine.data('djangiotaConfirmModal', () => ({
            open: false,
            title: '',
            description: '',
            confirmLabel: 'Confirmar',
            variant: 'rose',
            actionUrl: '',
            submitting: false,
            openerEl: null,

            openModal(detail) {
                this.openerEl = document.activeElement;
                this.title = detail.title || 'Confirmar ação';
                this.description = detail.description || '';
                this.confirmLabel = detail.confirmLabel || 'Confirmar';
                this.variant = detail.variant || 'rose';
                this.actionUrl = detail.actionUrl || '';
                this.submitting = false;
                this.open = true;
                this.$nextTick(() => {
                    if (this.$refs.cancelBtn) this.$refs.cancelBtn.focus();
                });
            },

            closeModal() {
                if (this.submitting) return;
                this.open = false;
                const target = this.openerEl;
                this.openerEl = null;
                if (target && target.isConnected && typeof target.focus === 'function') {
                    this.$nextTick(() => target.focus());
                }
            },

            onKeydown(event) {
                if (!this.open) return;
                if (event.key === 'Escape') {
                    event.preventDefault();
                    this.closeModal();
                    return;
                }
                trapTabInModal(this.$refs.confirmDialog, event);
            },
        }));

        window.Alpine.data('djangiotaAppShell', () => ({
            mobileMenuOpen: false,
            drawerOpenerEl: null,

            openMobileMenu() {
                if (this.mobileMenuOpen) return;
                this.drawerOpenerEl = document.activeElement;
                this.mobileMenuOpen = true;
                this.$nextTick(() => {
                    if (this.$refs.mobileDrawerClose) {
                        this.$refs.mobileDrawerClose.focus();
                    }
                });
            },

            closeMobileMenu({ restoreFocus = true } = {}) {
                if (!this.mobileMenuOpen) return;
                this.mobileMenuOpen = false;
                const target = restoreFocus ? this.drawerOpenerEl : null;
                this.drawerOpenerEl = null;
                if (target && target.isConnected && typeof target.focus === 'function') {
                    this.$nextTick(() => target.focus());
                }
            },

            onMobileDrawerKeydown(event) {
                if (!this.mobileMenuOpen) return;
                if (event.key === 'Escape') {
                    event.preventDefault();
                    this.closeMobileMenu();
                    return;
                }
                trapTabInModal(this.$refs.mobileDrawerPanel, event);
            },
        }));

        window.Alpine.data('djangiotaCashflowChart', (configId, defaultIndex) => ({
            months: [],
            activeIndex: Number.isInteger(defaultIndex) ? defaultIndex : 3,
            touchPending: false,
            touchStartActive: -1,

            init() {
                this.months = readJsonScript(configId, []);
                if (this.activeIndex < 0 || this.activeIndex >= this.months.length) {
                    this.activeIndex = Math.max(0, this.months.length - 1);
                }
            },

            get active() {
                return this.months[this.activeIndex] || null;
            },

            select(idx) {
                if (idx >= 0 && idx < this.months.length) {
                    this.activeIndex = idx;
                }
            },

            onMonthPointerDown(idx, event) {
                if (event && event.pointerType === 'touch') {
                    this.touchPending = true;
                    this.touchStartActive = this.activeIndex;
                } else {
                    this.touchPending = false;
                }
            },

            onMonthPointerEnter(idx, event) {
                if (event && event.pointerType === 'mouse') {
                    this.touchPending = false;
                    this.select(idx);
                }
            },

            onMonthFocus(idx) {
                if (!this.touchPending) {
                    this.select(idx);
                }
            },

            onMonthClick(idx, event) {
                const isTouch = this.touchPending || (event && event.pointerType === 'touch');
                const wasDifferent = this.touchStartActive !== idx;
                this.touchPending = false;
                this.touchStartActive = -1;
                if (isTouch && wasDifferent) {
                    event.preventDefault();
                    this.select(idx);
                }
            },
        }));

        window.Alpine.data('djangiotaCommandPalette', () => ({
            open: false,
            query: '',
            lastSwappedQuery: '',
            activeIndex: 0,
            activeDescendantId: null,
            openerEl: null,
            defaultHtml: '',

            init() {
                if (this.$refs.results) {
                    this.defaultHtml = this.$refs.results.innerHTML;
                }
            },

            openPalette() {
                if (this.open) return;
                const active = document.activeElement;
                const insideSharkDrawer = Boolean(
                    active && typeof active.closest === 'function' && active.closest('#shark-panel')
                );
                this.openerEl = insideSharkDrawer ? null : active;
                this.open = true;
                this.query = '';
                this.lastSwappedQuery = '';
                this.activeIndex = 0;
                if (this.$refs.results && this.defaultHtml) {
                    this.$refs.results.innerHTML = this.defaultHtml;
                }
                window.dispatchEvent(
                    new CustomEvent('shark:cmdk-opened', {
                        detail: { resultsEl: this.$refs.results },
                    })
                );
                this.$nextTick(() => {
                    if (this.$refs.searchInput) {
                        this.$refs.searchInput.value = '';
                        this.$refs.searchInput.focus();
                    }
                    this.syncHighlight();
                });
            },

            closePalette({ restoreFocus = true } = {}) {
                if (!this.open) return;
                this.open = false;
                if (window.htmx && this.$refs.searchInput) {
                    window.htmx.trigger(this.$refs.searchInput, 'htmx:abort');
                }
                const target = restoreFocus ? this.openerEl : null;
                this.openerEl = null;
                if (
                    target &&
                    target.isConnected &&
                    target.offsetParent !== null &&
                    !target.closest('[aria-hidden="true"]') &&
                    typeof target.focus === 'function'
                ) {
                    this.$nextTick(() => target.focus());
                }
            },

            togglePalette() {
                if (this.open) {
                    this.closePalette();
                } else {
                    this.openPalette();
                }
            },

            getItems() {
                if (!this.$refs.results) return [];
                return Array.from(this.$refs.results.querySelectorAll('[data-cmd-item]'));
            },

            syncHighlight() {
                const items = this.getItems();
                if (!items.length) {
                    this.activeIndex = 0;
                    this.activeDescendantId = null;
                    return;
                }
                if (this.activeIndex < 0) this.activeIndex = items.length - 1;
                if (this.activeIndex >= items.length) this.activeIndex = 0;

                items.forEach((el, idx) => {
                    const isActive = idx === this.activeIndex;
                    el.setAttribute('aria-selected', isActive ? 'true' : 'false');
                    el.classList.toggle('bg-emerald-50', isActive);
                    el.classList.toggle('text-emerald-950', isActive);
                    el.classList.toggle('ring-1', isActive);
                    el.classList.toggle('ring-emerald-200', isActive);
                    if (isActive) {
                        this.activeDescendantId = el.id || null;
                    }
                });
            },

            onResultsMouseover(event) {
                const item = event.target && event.target.closest
                    ? event.target.closest('[data-cmd-item]')
                    : null;
                if (!item) return;
                const items = this.getItems();
                const idx = items.indexOf(item);
                if (idx >= 0 && idx !== this.activeIndex) {
                    this.activeIndex = idx;
                    this.syncHighlight();
                }
            },

            moveHighlight(step) {
                const items = this.getItems();
                if (!items.length) return;
                this.activeIndex = (this.activeIndex + step + items.length) % items.length;
                this.syncHighlight();
                const current = items[this.activeIndex];
                if (current && typeof current.scrollIntoView === 'function') {
                    current.scrollIntoView({ block: 'nearest' });
                }
            },

            activateSelected() {
                const items = this.getItems();
                const current = items[this.activeIndex];
                if (!current || !current.href) return;
                try {
                    const targetUrl = new URL(current.href, window.location.origin);
                    if (targetUrl.origin === window.location.origin) {
                        window.location.assign(targetUrl.href);
                    }
                } catch {
                    // Ignora URL malformada
                }
            },

            onBeforeSwap(event) {
                if (!event || !event.detail) return;
                if (!this.open) {
                    event.detail.shouldSwap = false;
                    return;
                }
                const params = event.detail.requestConfig && event.detail.requestConfig.parameters;
                if (params && Object.prototype.hasOwnProperty.call(params, 'q')) {
                    const sentQ = String(params.q || '').trim();
                    if (sentQ !== this.query.trim()) {
                        event.detail.shouldSwap = false;
                    }
                }
            },

            onResultsSwap() {
                if (!this.open) return;
                this.lastSwappedQuery = this.query.trim();
                this.activeIndex = 0;
                if (this.lastSwappedQuery === '') {
                    window.dispatchEvent(
                        new CustomEvent('shark:cmdk-opened', {
                            detail: { resultsEl: this.$refs.results },
                        })
                    );
                }
                this.$nextTick(() => this.syncHighlight());
            },

            onWindowKeydown(event) {
                if (
                    (event.ctrlKey || event.metaKey) &&
                    !event.altKey &&
                    String(event.key || '').toLowerCase() === 'k'
                ) {
                    event.preventDefault();
                    this.togglePalette();
                    return;
                }
                if (!this.open) return;
                if (event.key === 'Escape') {
                    event.preventDefault();
                    this.closePalette();
                    return;
                }
                if (event.key === 'ArrowDown') {
                    event.preventDefault();
                    this.moveHighlight(1);
                    return;
                }
                if (event.key === 'ArrowUp') {
                    event.preventDefault();
                    this.moveHighlight(-1);
                    return;
                }
                if (
                    event.key === 'Enter' &&
                    document.activeElement === this.$refs.searchInput
                ) {
                    event.preventDefault();
                    if (this.query.trim() !== this.lastSwappedQuery) {
                        if (window.htmx && this.$refs.searchInput) {
                            window.htmx.trigger(this.$refs.searchInput, 'search');
                        }
                        return;
                    }
                    const items = this.getItems();
                    if (items[this.activeIndex]) {
                        this.activateSelected();
                    }
                    return;
                }
                trapTabInModal(this.$refs.dialog, event);
            },
        }));

        function filterPaymentSelectByDebtor(selectEl, debtorId) {
            if (!selectEl) return;
            const targetDebtor = String(debtorId || '').trim();
            const options = Array.from(selectEl.options || []);
            let selectedStillValid = false;
            for (const opt of options) {
                if (!opt.value) {
                    opt.hidden = false;
                    opt.disabled = false;
                    if (opt.selected) selectedStillValid = true;
                    continue;
                }
                const optDebtor = opt.getAttribute('data-debtor-id');
                const matches = !targetDebtor || !optDebtor || optDebtor === targetDebtor;
                opt.hidden = !matches;
                opt.disabled = !matches;
                if (opt.selected && matches) selectedStillValid = true;
            }
            if (!selectedStillValid) {
                selectEl.value = '';
            }
        }

        window.Alpine.data(
            'djangiotaCollectionModal',
            (initialOutcome = 'promised_to_pay', initialDebtor = '') => ({
                open: true,
                submitting: false,
                networkError: '',
                outcome: initialOutcome || 'promised_to_pay',
                selectedDebtor: String(initialDebtor || ''),

                init() {
                    const host = this.$root.closest('#collection-modal-host');
                    if (host) {
                        const active = document.activeElement;
                        if (active && active !== document.body && !host.contains(active)) {
                            host.__openerEl = active;
                        }
                    }
                    this.$nextTick(() => {
                        filterPaymentSelectByDebtor(this.$refs.paymentSelect, this.selectedDebtor);
                        if (!this.$refs.dialog) return;
                        const errorField = this.$refs.dialog.querySelector(
                            'input[aria-invalid="true"], select[aria-invalid="true"], textarea[aria-invalid="true"]'
                        );
                        const alertBox = this.$refs.dialog.querySelector('[role="alert"]');
                        const firstControl = this.$refs.dialog.querySelector(
                            'form select:not([disabled]), form input:not([type="hidden"]):not([disabled]), form textarea:not([disabled])'
                        );
                        const preferred = errorField || firstControl || alertBox || this.$refs.dialog.querySelector('button');
                        if (preferred && typeof preferred.focus === 'function') {
                            preferred.focus();
                        }
                    });
                },

                onDebtorChange() {
                    filterPaymentSelectByDebtor(this.$refs.paymentSelect, this.selectedDebtor);
                },

                onBeforeRequest() {
                    this.submitting = true;
                    this.networkError = '';
                },

                onAfterRequest(event) {
                    const xhr = event && event.detail && event.detail.xhr;
                    const hasRedirect = Boolean(
                        xhr && typeof xhr.getResponseHeader === 'function' && xhr.getResponseHeader('HX-Redirect')
                    );
                    if (!hasRedirect) {
                        this.submitting = false;
                    }
                },

                onHtmxError() {
                    this.submitting = false;
                    this.networkError =
                        'Não foi possível salvar agora. Verifique sua conexão e tente novamente.';
                },

                onKeydown(event) {
                    if (!this.open) return;
                    if (event.key === 'Escape') {
                        event.preventDefault();
                        this.close();
                        return;
                    }
                    trapTabInModal(this.$refs.dialog, event);
                },

                close() {
                    if (!this.open || this.submitting) return;
                    this.open = false;
                    const el = this.$root;
                    const host = el ? el.closest('#collection-modal-host') : null;
                    const target = host ? host.__openerEl : null;
                    if (host) host.__openerEl = null;
                    setTimeout(() => {
                        if (el && el.isConnected) el.remove();
                        if (target && target.isConnected && typeof target.focus === 'function') {
                            target.focus();
                        }
                    }, 150);
                },
            })
        );

        window.Alpine.data(
            'djangiotaCollectionForm',
            (initialOutcome = 'promised_to_pay', initialDebtor = '') => ({
                submitting: false,
                outcome: initialOutcome || 'promised_to_pay',
                selectedDebtor: String(initialDebtor || ''),

                init() {
                    this.$nextTick(() => {
                        filterPaymentSelectByDebtor(this.$refs.paymentSelect, this.selectedDebtor);
                    });
                },

                onDebtorChange() {
                    filterPaymentSelectByDebtor(this.$refs.paymentSelect, this.selectedDebtor);
                },
            })
        );

        window.Alpine.data('djangiotaTemplateCard', (sampleScriptId) => ({
            bodyText: '',
            sampleCtx: {},

            init() {
                this.sampleCtx = readJsonScript(sampleScriptId, {});
                if (this.$refs.bodyInput) {
                    this.bodyText = this.$refs.bodyInput.value || '';
                }
            },

            get livePreview() {
                const ctx = this.sampleCtx || {};
                const replaced = String(this.bodyText || '').replace(/\{([a-z_]+)\}/g, (match, key) =>
                    Object.prototype.hasOwnProperty.call(ctx, key) ? ctx[key] : match
                );
                return replaced
                    .split('\n')
                    .map((line) => line.replace(/[ \t]+$/g, ''))
                    .join('\n')
                    .replace(/\n{3,}/g, '\n\n')
                    .trim();
            },

            insertToken(token) {
                const target = this.$refs.bodyInput;
                if (!target) return;
                const start = target.selectionStart ?? this.bodyText.length;
                const end = target.selectionEnd ?? this.bodyText.length;
                this.bodyText = this.bodyText.slice(0, start) + token + this.bodyText.slice(end);
                this.$nextTick(() => {
                    target.focus();
                    const pos = start + token.length;
                    target.setSelectionRange(pos, pos);
                });
            },
        }));

        window.Alpine.data('djangiotaGuidedQueue', (configId, companyId = '') => ({
            targets: [],
            currentIndex: 0,
            collapsed: false,
            contactedIds: [],
            storageKey: `djangiota_guided_queue_collapsed_${String(companyId || '')}`,

            init() {
                const raw = readJsonScript(configId, []);
                this.targets = Array.isArray(raw)
                    ? raw
                          .filter((item) => item && typeof item === 'object')
                          .map((item) => {
                              const safeWa = this.safeWhatsappUrl(item.whatsapp_url);
                              return {
                                  ...item,
                                  debtor_url: this.safeSameOriginUrl(item.debtor_url),
                                  debtor_edit_url: this.safeSameOriginUrl(item.debtor_edit_url),
                                  loan_url: this.safeSameOriginUrl(item.loan_url),
                                  whatsapp_url: safeWa,
                                  has_whatsapp: Boolean(item.has_whatsapp && safeWa),
                                  contact_modal_url: this.safeSameOriginUrl(item.contact_modal_url),
                                  contact_fallback_url: this.safeSameOriginUrl(
                                      item.contact_fallback_url
                                  ),
                                  settle_modal_url: this.safeSameOriginUrl(item.settle_modal_url),
                                  settle_fallback_url: this.safeSameOriginUrl(
                                      item.settle_fallback_url
                                  ),
                              };
                          })
                    : [];
                this.currentIndex = 0;
                try {
                    this.collapsed = localStorage.getItem(this.storageKey) === '1';
                } catch {
                    this.collapsed = false;
                }
            },

            get current() {
                if (!this.targets.length) return null;
                const idx = Math.max(0, Math.min(this.currentIndex, this.targets.length - 1));
                return this.targets[idx] || null;
            },

            safeSameOriginUrl(url) {
                if (!url) return '';
                try {
                    const parsed = new URL(String(url), window.location.origin);
                    if (
                        parsed.origin === window.location.origin &&
                        (parsed.protocol === 'http:' || parsed.protocol === 'https:')
                    ) {
                        return parsed.pathname + parsed.search + parsed.hash;
                    }
                } catch {
                    return '';
                }
                return '';
            },

            safeWhatsappUrl(url) {
                if (!url) return '';
                const local = this.safeSameOriginUrl(url);
                if (local) return local;
                try {
                    const parsed = new URL(String(url));
                    if (parsed.protocol === 'https:' && parsed.hostname === 'wa.me') {
                        return parsed.href;
                    }
                } catch {
                    return '';
                }
                return '';
            },

            persistCollapsed() {
                try {
                    localStorage.setItem(this.storageKey, this.collapsed ? '1' : '0');
                } catch {
                    // noop
                }
            },

            toggleCollapsed() {
                this.collapsed = !this.collapsed;
                this.persistCollapsed();
            },

            expand() {
                if (this.collapsed) {
                    this.collapsed = false;
                    this.persistCollapsed();
                }
            },

            next() {
                if (this.targets.length <= 1) return;
                this.currentIndex = (this.currentIndex + 1) % this.targets.length;
            },

            prev() {
                if (this.targets.length <= 1) return;
                this.currentIndex = (this.currentIndex - 1 + this.targets.length) % this.targets.length;
            },

            markContacted(id) {
                const key = String(id || '');
                if (key && !this.contactedIds.includes(key)) {
                    this.contactedIds = [...this.contactedIds, key];
                }
            },

            isContacted(id) {
                return this.contactedIds.includes(String(id || ''));
            },

            openContactModal() {
                const item = this.current;
                if (!item) return;
                const modalUrl = this.safeSameOriginUrl(item.contact_modal_url);
                const fallbackUrl = this.safeSameOriginUrl(item.contact_fallback_url);
                if (modalUrl && window.htmx && typeof window.htmx.ajax === 'function') {
                    Promise.resolve(
                        window.htmx.ajax('GET', modalUrl, {
                            target: '#collection-modal-host',
                            swap: 'innerHTML',
                        })
                    ).catch(() => {});
                } else if (fallbackUrl) {
                    window.location.href = fallbackUrl;
                }
            },

            openSettleModal() {
                const item = this.current;
                if (!item) return;
                const modalUrl = this.safeSameOriginUrl(item.settle_modal_url);
                const fallbackUrl = this.safeSameOriginUrl(item.settle_fallback_url);
                if (modalUrl && window.htmx && typeof window.htmx.ajax === 'function') {
                    Promise.resolve(
                        window.htmx.ajax('GET', modalUrl, {
                            target: '#quick-settle-modal-host',
                            swap: 'innerHTML',
                        })
                    ).catch(() => {});
                } else if (fallbackUrl) {
                    window.location.href = fallbackUrl;
                }
            },
        }));
    }

    document.addEventListener('alpine:init', registerAlpineComponents);
    if (window.Alpine) {
        registerAlpineComponents();
    }
})();
