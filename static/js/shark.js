(function () {
    const stage = document.getElementById('djangiota-shark-stage');
    if (!stage) return;

    const briefingUrl = stage.dataset.briefingUrl;
    const dismissUrl = stage.dataset.dismissUrl;
    const csrfToken = stage.dataset.csrfToken;
    const companyId = stage.dataset.companyId || '';
    const urlName = (stage.dataset.urlName || '').trim();
    const currentPath = (stage.dataset.currentPath || window.location.pathname).trim();
    const flashMessage = (stage.dataset.sharkFlash || '').trim();

    // Elementos do Dock (Sidebar Desktop)
    const sidebarDock = document.getElementById('shark-sidebar-dock');
    const dockCard = document.getElementById('shark-dock-card');
    const dockAvatarBtn = document.getElementById('shark-dock-avatar-btn');
    const dockOpenBtn = document.getElementById('shark-dock-open-btn');
    const dockSonarBtn = document.getElementById('shark-dock-sonar-btn');
    const dockBadge = document.getElementById('shark-dock-badge');
    const dockContextChip = document.getElementById('shark-dock-context-chip');
    const dockHeadline = document.getElementById('shark-dock-headline');
    const dockMissionRatio = document.getElementById('shark-dock-mission-ratio');
    const dockMissionBar = document.getElementById('shark-dock-mission-bar');

    // Elementos da Pílula no Header (Mobile + Modo Ultra-discreto)
    const headerPill = document.getElementById('shark-header-pill');
    const headerPillLabel = document.getElementById('shark-header-pill-label');
    const headerPillCount = document.getElementById('shark-header-pill-count');

    // Elementos da Faixa Contextual Inline
    const ribbon = document.getElementById('shark-contextual-ribbon');
    const ribbonAvatar = document.getElementById('shark-ribbon-avatar');
    const ribbonTag = document.getElementById('shark-ribbon-tag');
    const ribbonText = document.getElementById('shark-ribbon-text');
    const ribbonCta = document.getElementById('shark-ribbon-cta');
    const ribbonActionBtn = document.getElementById('shark-ribbon-action-btn');
    const ribbonMoreBtn = document.getElementById('shark-ribbon-more-btn');
    const ribbonDismissBtn = document.getElementById('shark-ribbon-dismiss-btn');

    // Elementos da Gaveta Lateral (Copiloto 3 Abas)
    const drawer = document.getElementById('shark-panel');
    const drawerBackdrop = document.getElementById('shark-drawer-backdrop');
    const drawerAvatar = document.getElementById('shark-panel-avatar');
    const drawerSubtitle = document.getElementById('shark-panel-subtitle');
    const drawerCloseBtn = document.getElementById('shark-panel-close');
    const drawerBody = document.getElementById('shark-drawer-body');
    const missionKpis = document.getElementById('shark-mission-kpis');
    const statOverdue = document.getElementById('shark-stat-overdue');
    const statPromises = document.getElementById('shark-stat-promises');
    const statProposals = document.getElementById('shark-stat-proposals');
    const statToday = document.getElementById('shark-stat-today');
    const tabMissionBadge = document.getElementById('shark-tab-mission-badge');
    const tabHealthBadge = document.getElementById('shark-tab-health-badge');
    const togglePresenceBtn = document.getElementById('shark-toggle-presence');
    const resetDismissedBtn = document.getElementById('shark-reset-dismissed');
    const tabButtons = Array.from(document.querySelectorAll('.shark-tab-btn'));

    // Elementos do Sussurro Contextual (Peek)
    const peekEl = document.getElementById('shark-peek');
    const peekAvatar = document.getElementById('shark-peek-avatar');
    const peekBadge = document.getElementById('shark-peek-badge');
    const peekText = document.getElementById('shark-peek-text');
    const peekActions = document.getElementById('shark-peek-actions');
    const peekCloseBtn = document.getElementById('shark-peek-close');

    const PREFS_KEY = 'djangiota_shark_prefs_v2';
    const RIBBON_DISMISS_KEY = `djangiota_shark_ribbon_hidden_${companyId}`;
    const POLL_INTERVAL_MS = 90000;
    const prefersReducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    const SCREEN_LABELS = {
        'loan-dashboard': 'Dashboard',
        'proposal-list': 'Pedidos',
        'proposal-create': 'Novo Pedido',
        'proposal-review': 'Análise',
        'loan-list': 'Borderôs',
        'loan-create': 'Novo Borderô',
        'loan-detail': 'Borderô',
        'loan-update': 'Editar Borderô',
        'bordero-renegotiate': 'Renegociação',
        'bordero-early-payoff': 'Quitação Antec.',
        'promissory-list': 'Promissórias',
        'promissory-settle': 'Baixa',
        'collection-center': 'Cobrança',
        'collection-templates': 'Modelos',
        'client_list': 'Clientes',
        'client_detail': 'Sacado',
        'client_create': 'Novo Cliente',
        'client_update': 'Editar Cliente',
        'bonus_policy': 'Bonificação',
        'reports-center': 'Relatórios',
        'due-calendar': 'Calendário',
        'company_list': 'Empresas',
        'company_update': 'Configuração',
        'company_team': 'Equipe',
        'audit_log_list': 'Auditoria',
    };

    const CATEGORY_BADGE_CLASSES = {
        overdue: 'bg-rose-100 text-rose-800',
        overdue_no_contact: 'bg-rose-100 text-rose-800',
        aging_critical: 'bg-rose-100 text-rose-800',
        promise_broken: 'bg-rose-100 text-rose-800',
        promise_today: 'bg-amber-100 text-amber-900',
        proposal: 'bg-amber-100 text-amber-800',
        due_today: 'bg-amber-100 text-amber-800',
        upcoming: 'bg-sky-100 text-sky-800',
        concentration: 'bg-orange-100 text-orange-900',
        partial_stale: 'bg-amber-100 text-amber-900',
        audit_alert: 'bg-indigo-100 text-indigo-800',
        renewal: 'bg-emerald-100 text-emerald-900',
        near_tier: 'bg-emerald-100 text-emerald-800',
        rating: 'bg-emerald-100 text-emerald-800',
        celebration: 'bg-amber-100 text-amber-900',
        calm: 'bg-emerald-50 text-emerald-700',
    };

    const TONE_CARD_CLASSES = {
        rose: 'border-rose-200 bg-rose-50/55',
        amber: 'border-amber-200 bg-amber-50/55',
        emerald: 'border-emerald-200 bg-emerald-50/55',
        sky: 'border-sky-200 bg-sky-50/55',
        indigo: 'border-indigo-200 bg-indigo-50/55',
        slate: 'border-slate-200 bg-white',
    };

    const TONE_BADGE_CLASSES = {
        rose: 'bg-rose-100 text-rose-800',
        amber: 'bg-amber-100 text-amber-900',
        emerald: 'bg-emerald-100 text-emerald-800',
        sky: 'bg-sky-100 text-sky-800',
        indigo: 'bg-indigo-100 text-indigo-800',
        slate: 'bg-slate-100 text-slate-700',
    };

    function loadPrefs() {
        try {
            const parsed = JSON.parse(localStorage.getItem(PREFS_KEY) || '{}');
            return {
                presence: parsed.presence === 'minimal' ? 'minimal' : 'dock',
            };
        } catch {
            return { presence: 'dock' };
        }
    }

    function savePrefs(prefs) {
        try {
            localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
        } catch {
            // Ignora erro de quota/privacidade
        }
    }

    function loadRibbonHiddenSet() {
        try {
            const arr = JSON.parse(sessionStorage.getItem(RIBBON_DISMISS_KEY) || '[]');
            return new Set(Array.isArray(arr) ? arr : []);
        } catch {
            return new Set();
        }
    }

    function saveRibbonHiddenSet(hiddenSet) {
        try {
            sessionStorage.setItem(RIBBON_DISMISS_KEY, JSON.stringify(Array.from(hiddenSet)));
        } catch {
            // noop
        }
    }

    function readJsonContextScript(elementId, root = document) {
        const script =
            root === document
                ? document.getElementById(elementId)
                : root.querySelector(`#${elementId}`);
        if (!script) return null;
        try {
            return JSON.parse(script.textContent || 'null');
        } catch {
            return null;
        }
    }

    function readInitialPageContext() {
        return readJsonContextScript('shark-page-context') || readJsonContextScript('shark-sim-context');
    }

    function isSamePageUrl(url) {
        if (!url) return false;
        try {
            const target = new URL(url, window.location.origin);
            const current = new URL(window.location.href);
            if (target.origin !== current.origin) return false;
            if (target.pathname !== current.pathname) return false;
            if (!target.search) return !current.search;
            return target.search === current.search;
        } catch {
            return false;
        }
    }

    function isSafeSameOriginUrl(url) {
        if (!url) return false;
        try {
            const target = new URL(url, window.location.origin);
            return (
                target.origin === window.location.origin &&
                (target.protocol === 'http:' || target.protocol === 'https:')
            );
        } catch {
            return false;
        }
    }

    function toggleDisplay(el, show, displayClass = 'inline-flex') {
        if (!el) return;
        el.classList.toggle('hidden', !show);
        if (displayClass) {
            el.classList.toggle(displayClass, show);
        }
    }

    function trapFocusInContainer(container, event) {
        if (event.key !== 'Tab' || !container) return;
        const focusable = Array.from(
            container.querySelectorAll(
                'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
            )
        ).filter((node) => node.offsetParent !== null);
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

    function createEl(tag, className = '', text = '') {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== '' && text !== null && text !== undefined) {
            node.textContent = String(text);
        }
        return node;
    }

    const initialPageCtx = readInitialPageContext();
    const state = {
        prefs: loadPrefs(),
        ribbonHidden: loadRibbonHiddenSet(),
        briefing: null,
        basePageContext: initialPageCtx,
        pageContext: initialPageCtx,
        drawerOpen: false,
        activeTab: 'context',
        openerEl: null,
        openFocusTimerId: null,
        peekTimerId: null,
        peekHovered: false,
        sonarTimerId: null,
        sonarRepositionTimerId: null,
        sonarRafId: null,
        sonarCleanup: null,
        guideTimerId: null,
        pollTimerId: null,
        wasHidden: document.hidden,
        briefingSeq: 0,
        briefingInFlight: false,
    };

    stage.dataset.rafActive = 'false';

    function screenKey() {
        return `${currentPath}:${window.location.search}`;
    }

    function getContextChipLabel() {
        if (state.pageContext && state.pageContext.chip) {
            return state.pageContext.chip;
        }
        return SCREEN_LABELS[urlName] || 'Carteira';
    }

    function getDefaultSonarSpec() {
        if (state.pageContext && state.pageContext.sonar_default) {
            return state.pageContext.sonar_default;
        }
        if (state.pageContext && Array.isArray(state.pageContext.insights)) {
            const withSonar = state.pageContext.insights.find((item) => item && item.sonar_target);
            if (withSonar) {
                return {
                    target: withSonar.sonar_target,
                    tone: withSonar.sonar_tone || withSonar.tone || 'emerald',
                    label: withSonar.sonar_label || withSonar.title || 'Ponto de atenção',
                };
            }
        }
        return null;
    }

    function getEffectiveMood() {
        if (state.pageContext && state.pageContext.mood) {
            return state.pageContext.mood;
        }
        return (state.briefing && state.briefing.mood) || 'calm';
    }

    function setMoodAcrossSurfaces(mood) {
        const safeMood = mood || 'calm';
        if (dockCard) dockCard.dataset.mood = safeMood;
        if (headerPill) headerPill.dataset.mood = safeMood;
        if (ribbonAvatar) ribbonAvatar.dataset.mood = safeMood;
        if (drawerAvatar) drawerAvatar.dataset.mood = safeMood;
    }

    function updateExpandedAria() {
        const expanded = state.drawerOpen ? 'true' : 'false';
        [dockAvatarBtn, dockOpenBtn, headerPill].forEach((btn) => {
            if (btn) btn.setAttribute('aria-expanded', expanded);
        });
    }

    function syncPresenceMode() {
        const isMinimal = state.prefs.presence === 'minimal';
        stage.dataset.presence = state.prefs.presence;

        if (sidebarDock) {
            sidebarDock.classList.toggle('hidden', isMinimal);
        }
        if (headerPill) {
            headerPill.classList.toggle('lg:hidden', !isMinimal);
            headerPill.classList.toggle('inline-flex', true);
        }
        if (togglePresenceBtn) {
            togglePresenceBtn.textContent = isMinimal
                ? 'Voltar ao Dock lateral'
                : 'Modo ultra-discreto';
        }
        renderRibbon();
    }

    // =========================================================================
    // SONAR / FAROL NA TELA
    // =========================================================================
    const ALLOWED_SET_INPUT_SELECTORS = new Set([
        'input[name="amount_borrowed"]',
        '#id_amount_borrowed',
    ]);
    const DISALLOWED_INPUT_TYPES = new Set([
        'hidden',
        'password',
        'file',
        'checkbox',
        'radio',
        'submit',
        'button',
    ]);

    function isElementVisible(node) {
        if (!node || !node.isConnected) return false;
        const style = window.getComputedStyle(node);
        if (style.display === 'none' || style.visibility === 'hidden') return false;
        return node.getClientRects().length > 0;
    }

    function isInsideStickyOrFixed(node) {
        let curr = node;
        while (curr && curr !== document.body && curr !== document.documentElement) {
            const pos = window.getComputedStyle(curr).position;
            if (pos === 'sticky' || pos === 'fixed') return true;
            curr = curr.parentElement;
        }
        return false;
    }

    function clearSonar() {
        if (state.sonarTimerId !== null) {
            clearTimeout(state.sonarTimerId);
            state.sonarTimerId = null;
        }
        if (state.sonarRepositionTimerId !== null) {
            clearTimeout(state.sonarRepositionTimerId);
            state.sonarRepositionTimerId = null;
        }
        if (state.sonarRafId !== null) {
            cancelAnimationFrame(state.sonarRafId);
            state.sonarRafId = null;
        }
        if (typeof state.sonarCleanup === 'function') {
            state.sonarCleanup();
            state.sonarCleanup = null;
        }
        document.querySelectorAll('.shark-sonar-active').forEach((node) => {
            node.classList.remove('shark-sonar-active');
            node.removeAttribute('data-sonar-tone');
        });
        document.querySelectorAll('.shark-sonar-tag').forEach((tag) => tag.remove());
    }

    function findSonarElement(targetKey) {
        if (!targetKey) return null;
        const rawKey = String(targetKey);
        try {
            const escaped =
                window.CSS && typeof window.CSS.escape === 'function'
                    ? window.CSS.escape(rawKey)
                    : rawKey.replace(/["\\]/g, '\\$&');
            const matches = Array.from(document.querySelectorAll(`[data-shark-target="${escaped}"]`));
            const visibleMatch = matches.find(isElementVisible);
            if (visibleMatch) return visibleMatch;
        } catch {
            // fallback abaixo
        }
        const byId = document.getElementById(rawKey);
        return isElementVisible(byId) ? byId : null;
    }

    function positionSonarTag(target, tag) {
        if (!target || !target.isConnected || !tag || !tag.isConnected) {
            clearSonar();
            return;
        }
        const rect = target.getBoundingClientRect();
        if (rect.width === 0 && rect.height === 0) {
            clearSonar();
            return;
        }
        const tagRect = tag.getBoundingClientRect();
        const viewportW = document.documentElement.clientWidth || window.innerWidth;
        const viewportH = document.documentElement.clientHeight || window.innerHeight;
        const targetKey = String(target.dataset.sharkTarget || '');
        const isCalCell = targetKey.startsWith('cal-day-');
        const isSticky = isInsideStickyOrFixed(target);
        const isNarrow = rect.width < tagRect.width;

        const minLeft = 16;
        const maxLeft = Math.max(minLeft, viewportW - tagRect.width - 16);
        const desiredLeft =
            isCalCell || isNarrow ? rect.left : rect.right - tagRect.width - 8;
        const clampedLeft = Math.min(maxLeft, Math.max(minLeft, desiredLeft));

        const preferBelow = isSticky || isCalCell;
        const gap = isSticky ? 8 : 6;
        let desiredTop;
        if (preferBelow && rect.bottom + tagRect.height + gap + 6 <= viewportH) {
            desiredTop = rect.bottom + gap;
        } else if (rect.top >= tagRect.height + 10) {
            desiredTop = rect.top - tagRect.height + 6;
        } else {
            desiredTop = Math.min(viewportH - tagRect.height - 8, rect.bottom + gap);
        }
        desiredTop = Math.max(8, desiredTop);

        tag.style.left = `${Math.round(clampedLeft)}px`;
        tag.style.top = `${Math.round(desiredTop)}px`;
    }

    function triggerSonar(targetKey, tone = 'emerald', label = 'Tubarão apontou aqui') {
        clearSonar();
        const target = findSonarElement(targetKey);
        if (!target) return false;

        let didAutoExpand = false;
        const toggleBtn = target.querySelector('button[aria-expanded="false"]');
        if (toggleBtn && target.dataset.sharkAutoExpand === 'true') {
            toggleBtn.click();
            didAutoExpand = true;
        }

        if (window.innerWidth < 1180 && state.drawerOpen) {
            closeDrawer({ restoreFocus: false });
        }

        if (!isInsideStickyOrFixed(target)) {
            target.scrollIntoView({
                behavior: prefersReducedMotion ? 'auto' : 'smooth',
                block: 'center',
            });
        }
        target.classList.add('shark-sonar-active');
        target.setAttribute('data-sonar-tone', tone || 'emerald');

        const tag = createEl('div', 'shark-sonar-tag', label || 'Tubarão apontou aqui');
        tag.setAttribute('aria-hidden', 'true');
        document.body.appendChild(tag);
        positionSonarTag(target, tag);

        const scheduleReposition = () => {
            if (state.sonarRafId !== null) return;
            state.sonarRafId = requestAnimationFrame(() => {
                state.sonarRafId = null;
                positionSonarTag(target, tag);
            });
        };

        scheduleReposition();
        if (didAutoExpand) {
            state.sonarRepositionTimerId = setTimeout(() => {
                state.sonarRepositionTimerId = null;
                scheduleReposition();
            }, 140);
        }

        const onTargetClick = () => clearSonar();
        target.addEventListener('click', onTargetClick, { once: true });
        window.addEventListener('resize', scheduleReposition, { passive: true });
        window.addEventListener('scroll', scheduleReposition, { passive: true, capture: true });
        state.sonarCleanup = () => {
            target.removeEventListener('click', onTargetClick);
            window.removeEventListener('resize', scheduleReposition);
            window.removeEventListener('scroll', scheduleReposition, true);
        };
        state.sonarTimerId = setTimeout(clearSonar, 4600);
        return true;
    }

    const SHARK_GUIDE_SPECS = {
        pix: {
            targets: ['company-pix-fieldset'],
            tone: 'emerald',
            label: 'Configure sua chave PIX aqui',
            peekText:
                'Preencha o tipo e a chave PIX para liberar QR Code e PIX Copia e Cola automático na Via Digital das promissórias.',
        },
        collection_guide: {
            targets: ['collection-guided-card', 'collection-kpis'],
            tone: 'emerald',
            label: 'Modo Guia: resolva 1 alvo por vez',
            peekText:
                'Comece pelo Alvo #1 destacado: cobre no WhatsApp, registre o retorno ou dê baixa sem perder o foco.',
            expandGuidedQueue: true,
        },
        simulator: {
            targets: ['sim-preview-card', 'sim-guarantor-box'],
            tone: 'emerald',
            label: 'Simulador ao vivo: teste valor e sacado',
            peekText:
                'Escolha um sacado e digite o valor — o Tubarão avalia limite, bônus VIP, KYC e avalista em tempo real.',
        },
        aging: {
            targets: [
                'aging-bucket-60_plus',
                'aging-bucket-31_60',
                'aging-bucket-8_30',
                'aging-bucket-1_7',
                'reports-aging-section',
            ],
            preferSonarDefault: true,
            tone: 'amber',
            label: 'Clique em uma faixa para inspecionar',
            peekText:
                'Clique em qualquer faixa do Aging para filtrar os títulos em atraso e agir direto sobre o maior gargalo.',
        },
        calendar: {
            targets: ['calendar-grid-section'],
            preferSonarDefault: true,
            tone: 'amber',
            label: 'Clique no dia para ver as parcelas',
            peekText:
                'O Tubarão apontou o pico do mês. Clique em qualquer dia da grade para inspecionar e baixar parcelas.',
        },
    };

    function runSharkGuide(guideId) {
        const key = String(guideId || '').trim();
        if (!Object.prototype.hasOwnProperty.call(SHARK_GUIDE_SPECS, key)) return false;
        const spec = SHARK_GUIDE_SPECS[key];

        if (state.guideTimerId !== null) {
            clearTimeout(state.guideTimerId);
            state.guideTimerId = null;
        }
        if (state.drawerOpen) {
            closeDrawer({ restoreFocus: false });
        }
        if (spec.expandGuidedQueue) {
            window.dispatchEvent(new CustomEvent('shark:expand-guided-queue'));
        }

        const execute = () => {
            state.guideTimerId = null;
            let chosenTarget = null;
            let chosenTone = spec.tone || 'emerald';
            let chosenLabel = spec.label || 'Guia do Tubarão';

            if (spec.preferSonarDefault) {
                const defSpec = getDefaultSonarSpec();
                if (defSpec && defSpec.target && findSonarElement(defSpec.target)) {
                    chosenTarget = defSpec.target;
                    chosenTone = defSpec.tone || chosenTone;
                    chosenLabel = defSpec.label || chosenLabel;
                }
            }
            if (!chosenTarget && Array.isArray(spec.targets)) {
                chosenTarget = spec.targets.find((t) => Boolean(findSonarElement(t))) || null;
            }
            if (chosenTarget) {
                triggerSonar(chosenTarget, chosenTone, chosenLabel);
            }
            if (spec.peekText) {
                showPeek({
                    mood: 'calm',
                    badge: 'Guia do Tubarão',
                    text: spec.peekText,
                    durationMs: 6500,
                });
            }
        };

        if (spec.expandGuidedQueue) {
            state.guideTimerId = setTimeout(execute, 100);
        } else {
            execute();
        }
        return true;
    }

    function extractAndCleanIncomingGuide() {
        try {
            const params = new URLSearchParams(window.location.search);
            const guideId = (params.get('shark_guide') || '').trim();
            if (!guideId) return '';
            params.delete('shark_guide');
            const qs = params.toString();
            const cleanUrl = `${window.location.pathname}${qs ? `?${qs}` : ''}${window.location.hash || ''}`;
            window.history.replaceState(window.history.state, '', cleanUrl);
            return Object.prototype.hasOwnProperty.call(SHARK_GUIDE_SPECS, guideId) ? guideId : '';
        } catch {
            return '';
        }
    }

    // =========================================================================
    // CONFETE & SUSSURRO CONTEXTUAL (PEEK)
    // =========================================================================
    function spawnConfetti() {
        if (prefersReducedMotion) return;
        const colors = ['#10b981', '#38bdf8', '#facc15', '#34d399', '#818cf8'];
        const originX = window.innerWidth >= 1024 ? 150 : window.innerWidth - 60;
        const originY = window.innerWidth >= 1024 ? window.innerHeight - 100 : 72;
        for (let i = 0; i < 16; i += 1) {
            const dot = createEl('div', 'shark-confetti-dot');
            dot.style.left = `${originX + (Math.random() - 0.5) * 60}px`;
            dot.style.top = `${originY + (Math.random() - 0.5) * 24}px`;
            dot.style.background = colors[i % colors.length];
            dot.style.setProperty('--tx', `${(Math.random() - 0.35) * 170}px`);
            dot.style.setProperty('--ty', `${-75 - Math.random() * 120}px`);
            document.body.appendChild(dot);
            setTimeout(() => dot.remove(), 950);
        }
    }

    function hidePeek() {
        if (state.peekTimerId !== null) {
            clearTimeout(state.peekTimerId);
            state.peekTimerId = null;
        }
        if (!peekEl) return;
        peekEl.classList.add('is-hidden');
        peekEl.setAttribute('aria-hidden', 'true');
    }

    function showPeek({ mood = 'celebrating', badge = 'Tubarão', text = '', actions = [], durationMs = 7500 }) {
        if (!peekEl || !text || state.prefs.presence === 'minimal') return;
        if (state.peekTimerId !== null) {
            clearTimeout(state.peekTimerId);
            state.peekTimerId = null;
        }
        if (peekAvatar) peekAvatar.dataset.mood = mood;
        if (peekBadge) {
            const toneCls =
                mood === 'angry'
                    ? 'bg-rose-100 text-rose-800'
                    : mood === 'alert'
                      ? 'bg-amber-100 text-amber-900'
                      : 'bg-emerald-100 text-emerald-800';
            peekBadge.className = `inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-bold ${toneCls}`;
            peekBadge.textContent = badge;
        }
        if (peekText) peekText.textContent = text;

        if (peekActions) {
            peekActions.innerHTML = '';
            actions.forEach((act) => {
                if (act.href && isSafeSameOriginUrl(act.href)) {
                    const a = createEl(
                        'a',
                        act.primary
                            ? 'inline-flex min-h-[32px] items-center rounded-xl bg-abyss-900 px-3 py-1 text-xs font-bold text-white transition hover:bg-abyss-800'
                            : 'inline-flex min-h-[32px] items-center rounded-xl border border-emerald-200 bg-emerald-50 px-3 py-1 text-xs font-bold text-emerald-800 transition hover:bg-emerald-100',
                        act.label
                    );
                    a.href = act.href;
                    if (act.external) {
                        a.setAttribute('target', '_blank');
                        a.setAttribute('rel', 'noopener noreferrer');
                    }
                    peekActions.appendChild(a);
                } else if (typeof act.onClick === 'function') {
                    const btn = createEl(
                        'button',
                        act.primary
                            ? 'inline-flex min-h-[32px] items-center rounded-xl bg-abyss-900 px-3 py-1 text-xs font-bold text-white transition hover:bg-abyss-800'
                            : 'inline-flex min-h-[32px] items-center rounded-xl border border-slate-200 px-2.5 py-1 text-xs font-semibold text-slate-700 transition hover:bg-slate-100',
                        act.label
                    );
                    btn.type = 'button';
                    btn.addEventListener('click', act.onClick);
                    peekActions.appendChild(btn);
                }
            });
        }

        peekEl.classList.remove('is-hidden');
        peekEl.setAttribute('aria-hidden', 'false');

        const scheduleAutoHide = () => {
            state.peekTimerId = setTimeout(() => {
                if (state.peekHovered) {
                    scheduleAutoHide();
                } else {
                    hidePeek();
                }
            }, durationMs);
        };
        scheduleAutoHide();
    }

    // =========================================================================
    // RENDERIZAÇÃO: DOCK, PÍLULA NO HEADER & FAIXA CONTEXTUAL
    // =========================================================================
    function getPrimaryNonRedundantMessage() {
        const msgs = (state.briefing && state.briefing.messages) || [];
        return (
            msgs.find((m) => m.category !== 'calm' && !isSamePageUrl(m.cta_url)) ||
            msgs.find((m) => m.category !== 'calm') ||
            msgs[0] ||
            null
        );
    }

    function renderDockAndHeader() {
        const mood = getEffectiveMood();
        setMoodAcrossSurfaces(mood);

        const totalPending = (state.briefing && state.briefing.total_pending_count) || 0;
        const badgeText = totalPending > 99 ? '99+' : String(totalPending);
        const chipLabel = getContextChipLabel();

        if (dockContextChip) dockContextChip.textContent = chipLabel;

        if (dockBadge) {
            dockBadge.textContent = badgeText;
            toggleDisplay(dockBadge, totalPending > 0, 'flex');
        }
        if (headerPillCount) {
            headerPillCount.textContent = badgeText;
            toggleDisplay(headerPillCount, totalPending > 0, 'inline-flex');
        }
        if (headerPillLabel) {
            headerPillLabel.textContent = chipLabel;
        }

        // Headline viva no Dock
        let headline = 'Monitorando sua carteira...';
        if (state.pageContext && state.pageContext.dock_headline) {
            headline = state.pageContext.dock_headline;
        } else if (state.briefing) {
            const topMsg = getPrimaryNonRedundantMessage();
            const role = state.briefing.rbac && state.briefing.rbac.role;
            if (role === 'viewer' && totalPending === 0) {
                headline = `Carteira ${state.briefing.company} em dia — modo visualização.`;
            } else if (topMsg) {
                headline = topMsg.text;
            }
        }
        if (dockHeadline) dockHeadline.textContent = headline;

        // Barra da Missão do Dia no Dock
        const mission = state.briefing && state.briefing.mission;
        if (mission && dockMissionRatio && dockMissionBar) {
            const done = mission.completed_today || 0;
            const total = mission.total_today || 0;
            if (total === 0) {
                dockMissionRatio.textContent = 'Em dia';
                dockMissionBar.style.width = '100%';
            } else {
                dockMissionRatio.textContent = `${done}/${total}`;
                dockMissionBar.style.width = `${Math.min(100, Math.max(6, mission.progress_pct || 0))}%`;
            }
        }

        // Botão Sonar no Dock (só aparece se esta página tiver um alvo real no DOM!)
        const sonarSpec = getDefaultSonarSpec();
        if (dockSonarBtn) {
            const hasRealTarget = Boolean(sonarSpec && findSonarElement(sonarSpec.target));
            dockSonarBtn.classList.toggle('hidden', !hasRealTarget);
            if (hasRealTarget) {
                dockSonarBtn.title = sonarSpec.label || 'Apontar ponto de atenção nesta tela';
            }
        }
    }

    function findEditableSetInput(selector) {
        const cleanSel = String(selector || '').trim();
        if (!ALLOWED_SET_INPUT_SELECTORS.has(cleanSel)) return null;
        const input = document.querySelector(cleanSel);
        const inputType = input ? String(input.type || 'text').toLowerCase() : '';
        if (
            !(input instanceof HTMLInputElement) ||
            DISALLOWED_INPUT_TYPES.has(inputType) ||
            input.name !== 'amount_borrowed' ||
            !input.closest('#bordero-form, #proposal-approve-form') ||
            input.disabled ||
            input.readOnly ||
            !isElementVisible(input)
        ) {
            return null;
        }
        return input;
    }

    function canExecuteClientAction(actionSpec) {
        if (!actionSpec || !actionSpec.label) return false;
        if (actionSpec.type === 'sonar') {
            return Boolean(actionSpec.target && findSonarElement(actionSpec.target));
        }
        if (actionSpec.type === 'set_input') {
            return Boolean(actionSpec.value !== undefined && findEditableSetInput(actionSpec.selector));
        }
        return actionSpec.type === 'open_drawer';
    }

    function renderRibbon() {
        if (!ribbon) return;
        const isMinimal = state.prefs.presence === 'minimal';
        const isDismissedHere = state.ribbonHidden.has(screenKey());

        if (isMinimal || isDismissedHere) {
            ribbon.classList.add('hidden');
            return;
        }

        let tag = '';
        let tone = 'slate';
        let text = '';
        let ctaLabel = '';
        let ctaUrl = '';
        let actionSpec = null;

        if (state.pageContext) {
            if (!state.pageContext.ribbon_text) {
                ribbon.classList.add('hidden');
                return;
            }
            tag = state.pageContext.ribbon_tag || getContextChipLabel();
            tone = state.pageContext.ribbon_tone || 'sky';
            text = state.pageContext.ribbon_text;
            ctaLabel = state.pageContext.ribbon_cta_label || '';
            ctaUrl = state.pageContext.ribbon_cta_url || '';
            actionSpec = state.pageContext.ribbon_action || null;
        } else if (state.briefing) {
            // Na ausência de contexto de tela específico, exibe faixa apenas para urgências críticas/altas não redundantes
            const urgent = (state.briefing.messages || []).find(
                (m) =>
                    (m.severity === 'critical' || m.severity === 'high') &&
                    !isSamePageUrl(m.cta_url)
            );
            if (urgent) {
                tag = urgent.category_label || 'Atenção';
                tone = urgent.severity === 'critical' ? 'rose' : 'amber';
                text = urgent.text;
                ctaLabel = urgent.cta_label || '';
                ctaUrl = urgent.cta_url || '';
            }
        }

        if (!text) {
            ribbon.classList.add('hidden');
            return;
        }

        const ribbonMood =
            tone === 'rose'
                ? 'angry'
                : tone === 'amber'
                  ? 'alert'
                  : tone === 'emerald'
                    ? 'celebrating'
                    : getEffectiveMood();
        if (ribbonAvatar) ribbonAvatar.dataset.mood = ribbonMood;

        const borderTone =
            tone === 'rose'
                ? 'border-rose-200/90 bg-rose-50/35'
                : tone === 'amber'
                  ? 'border-amber-200/90 bg-amber-50/35'
                  : tone === 'emerald'
                    ? 'border-emerald-200/90 bg-emerald-50/35'
                    : 'border-slate-200/90 bg-white';
        ribbon.className = `no-print rounded-2xl border px-3.5 py-2.5 sm:px-4 shadow-xs ${borderTone}`;

        if (ribbonTag) {
            ribbonTag.className = `inline-flex shrink-0 items-center rounded-full px-2 py-0.5 text-[11px] font-bold ${TONE_BADGE_CLASSES[tone] || TONE_BADGE_CLASSES.slate}`;
            ribbonTag.textContent = tag;
        }
        if (ribbonText) ribbonText.textContent = text;

        if (ribbonCta && ribbonActionBtn) {
            toggleDisplay(ribbonCta, false, 'inline-flex');
            toggleDisplay(ribbonActionBtn, false, 'inline-flex');
            ribbonActionBtn.onclick = null;

            if (canExecuteClientAction(actionSpec)) {
                ribbonActionBtn.textContent = actionSpec.label;
                toggleDisplay(ribbonActionBtn, true, 'inline-flex');
                ribbonActionBtn.onclick = () => executeClientAction(actionSpec);
            } else if (ctaUrl && ctaLabel && isSafeSameOriginUrl(ctaUrl) && !isSamePageUrl(ctaUrl)) {
                ribbonCta.href = ctaUrl;
                ribbonCta.textContent = `${ctaLabel} →`;
                toggleDisplay(ribbonCta, true, 'inline-flex');
            }
        }
    }

    function executeClientAction(actionSpec) {
        if (!actionSpec) return;
        if (actionSpec.type === 'sonar' && actionSpec.target) {
            triggerSonar(actionSpec.target, actionSpec.tone || 'emerald', actionSpec.sonar_label || actionSpec.label);
            return;
        }
        if (actionSpec.type === 'set_input' && actionSpec.selector && actionSpec.value !== undefined) {
            const input = findEditableSetInput(actionSpec.selector);
            if (!input) return;
            const rawVal = String(actionSpec.value);
            input.value =
                window.DjangiotaMasks && typeof window.DjangiotaMasks.formatInitialCurrency === 'function'
                    ? window.DjangiotaMasks.formatInitialCurrency(rawVal) || rawVal
                    : rawVal;
            input.dispatchEvent(new Event('change', { bubbles: true }));
            triggerSonar(actionSpec.sonar_target || input.id, 'emerald', 'Valor ajustado pelo Tubarão');
            return;
        }
        if (actionSpec.type === 'open_drawer') {
            openDrawer(actionSpec.tab || 'context');
        }
    }

    // =========================================================================
    // RENDERIZAÇÃO DA GAVETA LATERAL (3 ABAS)
    // =========================================================================
    function createActionLink(label, href, variant = 'primary', external = false) {
        const classes =
            variant === 'whatsapp'
                ? 'inline-flex min-h-[34px] items-center gap-1 rounded-xl border border-emerald-200 bg-emerald-50 px-3 py-1 text-xs font-bold text-emerald-800 transition hover:bg-emerald-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-600'
                : 'inline-flex min-h-[34px] items-center gap-1 rounded-xl bg-abyss-900 px-3 py-1 text-xs font-bold text-white transition hover:bg-abyss-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-500';
        const link = createEl('a', classes, variant === 'primary' ? `${label} →` : label);
        link.href = href;
        if (external) {
            link.setAttribute('target', '_blank');
            link.setAttribute('rel', 'noopener noreferrer');
            const sr = createEl('span', 'sr-only', ' (abre em nova aba)');
            link.appendChild(sr);
        }
        return link;
    }

    function createInsightCard(item, { allowSnooze = false } = {}) {
        const tone =
            item.tone ||
            (item.severity === 'critical'
                ? 'rose'
                : item.severity === 'high' || item.severity === 'medium'
                  ? 'amber'
                  : item.mood === 'celebrating'
                    ? 'emerald'
                    : 'slate');
        const card = createEl(
            'article',
            `rounded-2xl border p-3.5 space-y-2 ${TONE_CARD_CLASSES[tone] || TONE_CARD_CLASSES.slate}`
        );

        const topRow = createEl('div', 'flex items-center justify-between gap-2');
        const badgeCls =
            CATEGORY_BADGE_CLASSES[item.category] ||
            TONE_BADGE_CLASSES[tone] ||
            TONE_BADGE_CLASSES.slate;
        const badge = createEl(
            'span',
            `inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-bold ${badgeCls}`,
            item.badge || item.category_label || 'Tubarão'
        );
        topRow.appendChild(badge);

        if (allowSnooze && item.id && item.category !== 'calm') {
            const controls = createEl('div', 'flex items-center gap-1');
            const snoozeBtn = createEl(
                'button',
                'rounded-lg px-2 py-1 text-[11px] font-semibold text-slate-600 hover:bg-white/80 hover:text-slate-900 transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-slate-400',
                '2h'
            );
            snoozeBtn.type = 'button';
            snoozeBtn.title = 'Lembrar novamente em 2 horas';
            snoozeBtn.setAttribute('aria-label', 'Adiar aviso por 2 horas');
            snoozeBtn.addEventListener('click', () => postDismissAction('snooze', item.id, 120));
            controls.appendChild(snoozeBtn);

            const dismissBtn = createEl(
                'button',
                'rounded-lg px-2 py-1 text-[11px] font-semibold text-slate-500 hover:bg-white/80 hover:text-slate-900 transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-slate-400',
                'Dispensar'
            );
            dismissBtn.type = 'button';
            dismissBtn.title = 'Dispensar este aviso hoje';
            dismissBtn.addEventListener('click', () => postDismissAction('dismiss', item.id));
            controls.appendChild(dismissBtn);

            topRow.appendChild(controls);
        }
        card.appendChild(topRow);

        if (item.title) {
            card.appendChild(createEl('h3', 'text-xs font-extrabold text-slate-900 leading-snug', item.title));
        }

        const bodyText = item.body || item.text || '';
        if (bodyText) {
            card.appendChild(createEl('p', 'text-xs leading-relaxed text-slate-700', bodyText));
        }

        const actionsRow = createEl('div', 'pt-1 flex flex-wrap items-center gap-1.5');
        if (item.cta_url && item.cta_label && isSafeSameOriginUrl(item.cta_url) && !isSamePageUrl(item.cta_url)) {
            actionsRow.appendChild(createActionLink(item.cta_label, item.cta_url, 'primary', false));
        }
        if (item.secondary_cta_url && item.secondary_cta_label && isSafeSameOriginUrl(item.secondary_cta_url)) {
            actionsRow.appendChild(
                createActionLink(
                    item.secondary_cta_label,
                    item.secondary_cta_url,
                    'whatsapp',
                    Boolean(item.secondary_cta_external)
                )
            );
        }
        if (canExecuteClientAction(item.action)) {
            const actBtn = createEl(
                'button',
                'inline-flex min-h-[34px] items-center rounded-xl bg-abyss-900 px-3 py-1 text-xs font-bold text-white transition hover:bg-abyss-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-500',
                item.action.label
            );
            actBtn.type = 'button';
            actBtn.addEventListener('click', () => executeClientAction(item.action));
            actionsRow.appendChild(actBtn);
        }
        if (item.sonar_target && findSonarElement(item.sonar_target)) {
            const sonarBtn = createEl(
                'button',
                'inline-flex min-h-[34px] items-center rounded-xl border border-slate-300 bg-white px-2.5 py-1 text-xs font-semibold text-slate-700 transition hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-500',
                'Mostrar na tela'
            );
            sonarBtn.type = 'button';
            sonarBtn.addEventListener('click', () => {
                triggerSonar(
                    item.sonar_target,
                    item.sonar_tone || tone || 'emerald',
                    item.sonar_label || item.title || 'Tubarão apontou aqui'
                );
            });
            actionsRow.appendChild(sonarBtn);
        }

        if (actionsRow.hasChildNodes()) {
            card.appendChild(actionsRow);
        }

        return card;
    }

    function renderContextTab() {
        const pageCtx = state.pageContext;
        if (pageCtx && Array.isArray(pageCtx.insights) && pageCtx.insights.length > 0) {
            pageCtx.insights.forEach((ins) => {
                drawerBody.appendChild(createInsightCard(ins, { allowSnooze: false }));
            });
            return;
        }

        if (!state.briefing) {
            drawerBody.appendChild(
                createEl('p', 'text-xs text-slate-500', 'Carregando leitura da carteira...')
            );
            return;
        }

        const msgs = (state.briefing.messages || []).filter((m) => !isSamePageUrl(m.cta_url));
        const extras = (state.briefing.extra_insights || []).filter((i) => !isSamePageUrl(i.cta_url));
        const combined = [...msgs, ...extras];

        if (!combined.length) {
            const calmCard = createEl(
                'div',
                'rounded-2xl border border-emerald-200 bg-emerald-50/70 p-4 space-y-1.5'
            );
            calmCard.appendChild(
                createEl('p', 'text-xs font-extrabold text-emerald-900', 'Você já está no lugar certo!')
            );
            calmCard.appendChild(
                createEl(
                    'p',
                    'text-xs leading-relaxed text-emerald-800',
                    'Nenhuma pendência externa urgente além do que já está visível nesta tela.'
                )
            );
            drawerBody.appendChild(calmCard);
            return;
        }

        combined.forEach((item) => {
            drawerBody.appendChild(createInsightCard(item, { allowSnooze: true }));
        });
    }

    function renderMissionTab() {
        if (!state.briefing) {
            drawerBody.appendChild(
                createEl('p', 'text-xs text-slate-500', 'Carregando missão do dia...')
            );
            return;
        }

        const mission = state.briefing.mission || {};
        const done = mission.completed_today || 0;
        const pending = mission.pending_count || 0;
        const total = mission.total_today || 0;
        const pct = mission.progress_pct !== undefined ? mission.progress_pct : 100;

        const progressBox = createEl(
            'div',
            'rounded-2xl border border-slate-200 bg-slate-50 p-3.5 space-y-2'
        );
        const top = createEl('div', 'flex items-center justify-between text-xs font-bold text-slate-800');
        top.appendChild(createEl('span', '', 'Progresso operacional de hoje'));
        top.appendChild(
            createEl(
                'span',
                'text-emerald-700 tabular-nums',
                total > 0 ? `${done} resolvida(s) • ${pending} fila` : 'Tudo em dia'
            )
        );
        progressBox.appendChild(top);

        const barTrack = createEl('div', 'h-2 w-full overflow-hidden rounded-full bg-slate-200');
        const barFill = createEl(
            'div',
            'h-full rounded-full bg-emerald-600 transition-all duration-300'
        );
        barFill.style.width = `${Math.min(100, Math.max(done > 0 ? 8 : 0, total === 0 ? 100 : pct))}%`;
        barTrack.appendChild(barFill);
        progressBox.appendChild(barTrack);
        drawerBody.appendChild(progressBox);

        const items = mission.items || [];
        if (!items.length) {
            const emptyCard = createEl(
                'div',
                'rounded-2xl border border-emerald-200 bg-emerald-50/70 p-4 space-y-1.5'
            );
            emptyCard.appendChild(
                createEl('p', 'text-xs font-extrabold text-emerald-900', 'Águas calmas hoje!')
            );
            emptyCard.appendChild(
                createEl(
                    'p',
                    'text-xs leading-relaxed text-emerald-800',
                    'Nenhuma promessa vencida, atraso ou pedido pendente aguardando ação.'
                )
            );
            drawerBody.appendChild(emptyCard);
        } else {
            items.forEach((mItem) => {
                drawerBody.appendChild(
                    createInsightCard(
                        {
                            ...mItem,
                            category_label:
                                mItem.severity === 'critical'
                                    ? 'Prioridade Crítica'
                                    : mItem.severity === 'high'
                                      ? 'Prioridade Alta'
                                      : 'Hoje',
                            body: mItem.subtitle,
                        },
                        { allowSnooze: false }
                    )
                );
            });
        }

        // Oportunidades e extras abaixo da fila principal (sem duplicar categorias já exibidas na fila)
        const missionCats = new Set(items.map((i) => i.category).filter(Boolean));
        const opportunities = (state.briefing.messages || []).filter(
            (m) =>
                (m.category === 'renewal' ||
                    m.category === 'rating' ||
                    m.category === 'concentration') &&
                !missionCats.has(m.category)
        );
        const extras = (state.briefing.extra_insights || []).filter(
            (i) => !missionCats.has(i.category)
        );
        const secondary = [...opportunities, ...extras];
        if (secondary.length) {
            drawerBody.appendChild(
                createEl(
                    'p',
                    'pt-2 text-[11px] font-bold uppercase tracking-wider text-slate-500',
                    'Sinais e Oportunidades'
                )
            );
            secondary.forEach((item) => {
                drawerBody.appendChild(createInsightCard(item, { allowSnooze: true }));
            });
        }
    }

    function renderHealthTab() {
        if (!state.briefing) {
            drawerBody.appendChild(
                createEl('p', 'text-xs text-slate-500', 'Carregando saúde da carteira...')
            );
            return;
        }

        const setup = state.briefing.setup_health || {};
        const items = setup.items || [];
        const doneCount = setup.completed_count || 0;
        const totalCount = setup.total_count || 0;
        const scorePct = setup.score_pct !== undefined ? setup.score_pct : 100;

        const headerCard = createEl(
            'div',
            'rounded-2xl border border-emerald-200 bg-emerald-50/60 p-3.5 space-y-2'
        );
        const headerRow = createEl('div', 'flex items-center justify-between text-xs font-bold text-emerald-950');
        headerRow.appendChild(
            createEl('span', '', setup.is_onboarding ? 'Primeiros passos da carteira' : 'Saúde da carteira')
        );
        headerRow.appendChild(createEl('span', 'tabular-nums', `${doneCount}/${totalCount} (${scorePct}%)`));
        headerCard.appendChild(headerRow);

        const track = createEl('div', 'h-2 w-full overflow-hidden rounded-full bg-white/80 ring-1 ring-emerald-200');
        const fill = createEl('div', 'h-full rounded-full bg-emerald-600 transition-all duration-300');
        fill.style.width = `${scorePct}%`;
        track.appendChild(fill);
        headerCard.appendChild(track);
        drawerBody.appendChild(headerCard);

        items.forEach((item) => {
            const row = createEl(
                'div',
                `rounded-2xl border p-3 flex items-start justify-between gap-2.5 ${
                    item.done ? 'border-slate-200/80 bg-slate-50/70' : 'border-amber-200 bg-white'
                }`
            );
            const left = createEl('div', 'flex items-start gap-2.5 min-w-0');
            const marker = createEl(
                'span',
                `mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[11px] font-extrabold ${
                    item.done
                        ? 'bg-emerald-100 text-emerald-700'
                        : 'bg-amber-100 text-amber-800'
                }`,
                item.done ? '✓' : '!'
            );
            const copy = createEl('div', 'min-w-0');
            copy.appendChild(
                createEl(
                    'p',
                    `text-xs font-bold leading-snug ${item.done ? 'text-slate-600' : 'text-slate-900'}`,
                    item.title
                )
            );
            copy.appendChild(createEl('p', 'mt-0.5 text-[11px] leading-relaxed text-slate-600', item.description));
            left.appendChild(marker);
            left.appendChild(copy);
            row.appendChild(left);

            if (!item.done && item.cta_url && item.cta_label && isSafeSameOriginUrl(item.cta_url)) {
                const link = createEl(
                    'a',
                    'shrink-0 inline-flex min-h-[40px] sm:min-h-[34px] items-center rounded-xl bg-abyss-900 px-3 py-1.5 text-[11px] font-bold text-white transition hover:bg-abyss-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-500',
                    item.cta_label
                );
                link.href = item.cta_url;
                row.appendChild(link);
            }
            drawerBody.appendChild(row);
        });

        const guides = Array.isArray(setup.guides) ? setup.guides : [];
        if (guides.length > 0) {
            drawerBody.appendChild(
                createEl(
                    'p',
                    'pt-2 text-[11px] font-bold uppercase tracking-wider text-slate-500',
                    'Guias interativos (Como fazer)'
                )
            );
            guides.forEach((guide) => {
                if (!guide || !guide.id || !guide.cta_url || !isSafeSameOriginUrl(guide.cta_url)) {
                    return;
                }
                const gRow = createEl(
                    'div',
                    'rounded-2xl border border-slate-200/90 bg-white p-3 flex items-start justify-between gap-2.5'
                );
                const gCopy = createEl('div', 'min-w-0');
                gCopy.appendChild(
                    createEl('p', 'text-xs font-bold leading-snug text-slate-900', guide.title)
                );
                gCopy.appendChild(
                    createEl(
                        'p',
                        'mt-0.5 text-[11px] leading-relaxed text-slate-600',
                        guide.description || ''
                    )
                );
                gRow.appendChild(gCopy);

                let samePath = false;
                try {
                    const parsed = new URL(guide.cta_url, window.location.origin);
                    samePath = parsed.pathname === window.location.pathname;
                    if (samePath && guide.id === 'collection_guide') {
                        const currentTab = new URLSearchParams(window.location.search).get('tab') || 'all';
                        if (currentTab === 'history' || currentTab === 'scheduled') {
                            samePath = false;
                        }
                    }
                } catch {
                    samePath = false;
                }

                if (samePath) {
                    const btn = createEl(
                        'button',
                        'shrink-0 inline-flex min-h-[40px] sm:min-h-[34px] items-center rounded-xl border border-emerald-300 bg-emerald-50 px-3 py-1.5 text-[11px] font-bold text-emerald-900 transition hover:bg-emerald-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-500',
                        'Mostrar aqui'
                    );
                    btn.type = 'button';
                    btn.addEventListener('click', () => runSharkGuide(guide.id));
                    gRow.appendChild(btn);
                } else {
                    const link = createEl(
                        'a',
                        'shrink-0 inline-flex min-h-[40px] sm:min-h-[34px] items-center rounded-xl border border-slate-200 bg-slate-50 px-3 py-1.5 text-[11px] font-bold text-slate-800 transition hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-500',
                        `${guide.cta_label || 'Guiar'} →`
                    );
                    link.href = guide.cta_url;
                    gRow.appendChild(link);
                }
                drawerBody.appendChild(gRow);
            });
        }
    }

    function renderDrawer() {
        if (!drawer || !drawerBody) return;

        const chipLabel = getContextChipLabel();
        if (drawerSubtitle) {
            if (state.pageContext && state.pageContext.subtitle) {
                drawerSubtitle.textContent = state.pageContext.subtitle;
            } else if (state.briefing) {
                const total = state.briefing.total_pending_count || 0;
                drawerSubtitle.textContent =
                    total > 0
                        ? `${chipLabel} • ${total} pendência(s) na carteira`
                        : `${chipLabel} • Águas calmas em ${state.briefing.company}`;
            }
        }

        if (state.briefing) {
            const { summary, dismissed_count: dismissedCount = 0, snoozed_count: snoozedCount = 0 } = state.briefing;
            if (statOverdue) statOverdue.textContent = summary.overdue_count || 0;
            if (statPromises) {
                statPromises.textContent =
                    (summary.broken_promises_count || 0) + (summary.promises_due_today_count || 0);
            }
            if (statProposals) statProposals.textContent = summary.pending_proposals_count || 0;
            if (statToday) statToday.textContent = summary.due_today_count || 0;

            const missionPending = (state.briefing.mission && state.briefing.mission.pending_count) || 0;
            if (tabMissionBadge) {
                tabMissionBadge.textContent = missionPending;
                tabMissionBadge.classList.toggle('hidden', missionPending <= 0);
            }

            const setup = state.briefing.setup_health || {};
            const healthMissing = Math.max(0, (setup.total_count || 0) - (setup.completed_count || 0));
            if (tabHealthBadge) {
                tabHealthBadge.textContent = healthMissing;
                tabHealthBadge.classList.toggle('hidden', healthMissing <= 0);
            }

            if (resetDismissedBtn) {
                const totalHidden = dismissedCount + snoozedCount;
                toggleDisplay(resetDismissedBtn, totalHidden > 0, 'inline-flex');
                if (totalHidden > 0) {
                    resetDismissedBtn.textContent = `Restaurar avisos (${totalHidden})`;
                }
            }
        }

        const activeTabId = `shark-tab-btn-${state.activeTab}`;
        drawerBody.setAttribute('aria-labelledby', activeTabId);

        tabButtons.forEach((btn) => {
            const isActive = btn.dataset.sharkTab === state.activeTab;
            btn.setAttribute('aria-selected', isActive ? 'true' : 'false');
            btn.setAttribute('tabindex', isActive ? '0' : '-1');
            btn.className = `shark-tab-btn inline-flex items-center justify-center gap-1 rounded-t-xl border-b-2 px-2 py-2.5 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-500 ${
                isActive
                    ? 'border-emerald-600 bg-white text-slate-900'
                    : 'border-transparent text-slate-600 hover:text-slate-900'
            }`;
        });

        toggleDisplay(missionKpis, state.activeTab === 'mission', 'grid');

        const focusWasInsideBody =
            state.drawerOpen && drawerBody.contains(document.activeElement);
        drawerBody.innerHTML = '';
        if (state.activeTab === 'context') {
            renderContextTab();
        } else if (state.activeTab === 'mission') {
            renderMissionTab();
        } else {
            renderHealthTab();
        }
        if (focusWasInsideBody) {
            const activeTabBtn = document.getElementById(activeTabId);
            if (activeTabBtn && typeof activeTabBtn.focus === 'function') {
                activeTabBtn.focus();
            } else if (drawerCloseBtn && typeof drawerCloseBtn.focus === 'function') {
                drawerCloseBtn.focus();
            }
        }
    }

    function renderAll() {
        renderDockAndHeader();
        renderRibbon();
        renderDrawer();
    }

    function openDrawer(tab) {
        if (tab) state.activeTab = tab;
        window.dispatchEvent(new CustomEvent('close-command-palette'));
        if (!state.drawerOpen) {
            const active = document.activeElement;
            const insideCmdK = Boolean(
                active && typeof active.closest === 'function' && active.closest('[aria-label="Busca global rápida"]')
            );
            state.openerEl = insideCmdK ? null : active;
        }
        if (state.openFocusTimerId !== null) {
            clearTimeout(state.openFocusTimerId);
            state.openFocusTimerId = null;
        }
        state.drawerOpen = true;
        hidePeek();
        renderDrawer();
        if (drawer) {
            drawer.classList.remove('is-closed');
            drawer.setAttribute('aria-hidden', 'false');
        }
        if (drawerBackdrop) {
            drawerBackdrop.classList.remove('hidden');
        }
        document.body.classList.add('overflow-hidden');
        updateExpandedAria();
        if (drawerCloseBtn && typeof drawerCloseBtn.focus === 'function') {
            state.openFocusTimerId = setTimeout(() => {
                state.openFocusTimerId = null;
                if (state.drawerOpen && drawerCloseBtn && drawerCloseBtn.isConnected) {
                    drawerCloseBtn.focus();
                }
            }, 60);
        }
    }

    function closeDrawer({ restoreFocus = true } = {}) {
        if (state.openFocusTimerId !== null) {
            clearTimeout(state.openFocusTimerId);
            state.openFocusTimerId = null;
        }
        if (!state.drawerOpen) return;
        state.drawerOpen = false;
        if (drawer) {
            drawer.classList.add('is-closed');
            drawer.setAttribute('aria-hidden', 'true');
        }
        if (drawerBackdrop) {
            drawerBackdrop.classList.add('hidden');
        }
        document.body.classList.remove('overflow-hidden');
        updateExpandedAria();
        const target = restoreFocus ? state.openerEl : null;
        state.openerEl = null;
        if (target && target.isConnected && typeof target.focus === 'function') {
            target.focus();
        }
    }

    // =========================================================================
    // INTEGRAÇÃO COM CTRL+K (COMMAND PALETTE)
    // =========================================================================
    function injectSharkSuggestionsIntoCmdK(resultsEl) {
        if (!resultsEl || !state.briefing) return;
        const container = resultsEl.firstElementChild;
        if (!container) return;

        const existing = resultsEl.querySelector('#cmd-group-shark-wrap');
        if (existing) existing.remove();

        const candidates = [];
        (state.briefing.mission && state.briefing.mission.items || []).forEach((item) => {
            if (item.cta_url && item.cta_label && isSafeSameOriginUrl(item.cta_url)) {
                candidates.push({
                    title: item.title,
                    sub: item.subtitle || 'Missão do dia • Tubarão',
                    url: item.cta_url,
                    badge: item.severity === 'critical' ? 'Urgente' : 'Hoje',
                    badgeCls:
                        item.severity === 'critical'
                            ? 'bg-rose-100 text-rose-800'
                            : 'bg-amber-100 text-amber-900',
                });
            }
        });
        (state.briefing.messages || []).forEach((m) => {
            if (
                candidates.length < 3 &&
                m.category !== 'calm' &&
                m.cta_url &&
                m.cta_label &&
                isSafeSameOriginUrl(m.cta_url) &&
                !candidates.some((c) => c.url === m.cta_url)
            ) {
                candidates.push({
                    title: `${m.category_label}: ${m.cta_label}`,
                    sub: m.text,
                    url: m.cta_url,
                    badge: m.category_label || 'Tubarão',
                    badgeCls: CATEGORY_BADGE_CLASSES[m.category] || 'bg-emerald-100 text-emerald-800',
                });
            }
        });

        const top = candidates.slice(0, 3);
        if (!top.length) return;

        const group = createEl('div', 'pb-2 border-b border-slate-100');
        group.id = 'cmd-group-shark-wrap';
        group.setAttribute('role', 'group');
        group.setAttribute('aria-labelledby', 'cmd-group-shark');

        const heading = createEl(
            'p',
            'px-2.5 pb-1.5 text-[11px] font-bold uppercase tracking-wider text-emerald-700',
            'Pulso do Tubarão agora'
        );
        heading.id = 'cmd-group-shark';
        group.appendChild(heading);

        const list = createEl('div', 'space-y-0.5');
        top.forEach((item, idx) => {
            const a = createEl(
                'a',
                'flex items-center justify-between gap-3 rounded-xl px-3 py-2 text-sm text-slate-800 transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-500'
            );
            a.id = `cmd-shark-item-${idx}`;
            a.href = item.url;
            a.setAttribute('data-cmd-item', 'true');
            a.setAttribute('role', 'option');
            a.setAttribute('tabindex', '-1');
            a.setAttribute('aria-selected', 'false');

            const left = createEl('div', 'min-w-0 flex-1');
            left.appendChild(createEl('p', 'truncate text-xs font-bold text-slate-900', item.title));
            left.appendChild(createEl('p', 'truncate text-[11px] text-slate-500', item.sub));
            a.appendChild(left);

            a.appendChild(
                createEl(
                    'span',
                    `shrink-0 rounded-full px-2 py-0.5 text-[10px] font-bold ${item.badgeCls}`,
                    item.badge
                )
            );
            list.appendChild(a);
        });
        group.appendChild(list);

        container.insertBefore(group, container.firstChild);
    }

    // =========================================================================
    // REDE: BRIEFING, SNOOZE, DISMISS & POLLING
    // =========================================================================
    function stopPolling() {
        if (state.pollTimerId !== null) {
            clearInterval(state.pollTimerId);
            state.pollTimerId = null;
        }
        stage.dataset.pollingActive = 'false';
    }

    function startPolling() {
        stopPolling();
        if (document.hidden) return;
        state.pollTimerId = setInterval(() => {
            if (!document.hidden) {
                fetchBriefing({ force: false });
            }
        }, POLL_INTERVAL_MS);
        stage.dataset.pollingActive = 'true';
    }

    async function fetchBriefing({ force = false } = {}) {
        if (!force && state.briefingInFlight) return;
        const seq = ++state.briefingSeq;
        state.briefingInFlight = true;

        try {
            const resp = await fetch(briefingUrl, {
                headers: { 'X-Requested-With': 'XMLHttpRequest' },
                credentials: 'same-origin',
            });
            if (!resp.ok || seq !== state.briefingSeq) return;
            const data = await resp.json();
            if (seq !== state.briefingSeq) return;

            state.briefing = data;
            renderAll();
        } catch {
            // Silencioso em caso de navegação/abort
        } finally {
            if (seq === state.briefingSeq) {
                state.briefingInFlight = false;
            }
        }
    }

    async function postDismissAction(action, messageId = '', minutes = 120) {
        try {
            const body = { action };
            if (messageId) body.message_id = messageId;
            if (action === 'snooze') body.minutes = minutes;

            await fetch(dismissUrl, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken,
                },
                credentials: 'same-origin',
                body: JSON.stringify(body),
            });
            await fetchBriefing({ force: true });
        } catch {
            // noop
        }
    }

    // =========================================================================
    // EVENTOS & INICIALIZAÇÃO
    // =========================================================================
    [dockAvatarBtn, dockOpenBtn, headerPill].forEach((btn) => {
        if (!btn) return;
        btn.addEventListener('click', () => {
            if (state.drawerOpen) {
                closeDrawer();
            } else {
                openDrawer(state.activeTab);
            }
        });
    });

    if (dockSonarBtn) {
        dockSonarBtn.addEventListener('click', () => {
            const spec = getDefaultSonarSpec();
            if (spec) triggerSonar(spec.target, spec.tone, spec.label);
        });
    }

    if (ribbonMoreBtn) {
        ribbonMoreBtn.addEventListener('click', () => openDrawer('context'));
    }

    if (ribbonDismissBtn) {
        ribbonDismissBtn.addEventListener('click', () => {
            state.ribbonHidden.add(screenKey());
            saveRibbonHiddenSet(state.ribbonHidden);
            renderRibbon();
        });
    }

    if (drawerCloseBtn) {
        drawerCloseBtn.addEventListener('click', () => closeDrawer());
    }
    if (drawerBackdrop) {
        drawerBackdrop.addEventListener('click', () => closeDrawer());
    }

    tabButtons.forEach((btn, idx) => {
        btn.addEventListener('click', () => {
            state.activeTab = btn.dataset.sharkTab || 'context';
            renderDrawer();
        });
        btn.addEventListener('keydown', (e) => {
            if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
            e.preventDefault();
            let nextIdx = idx;
            if (e.key === 'ArrowRight') nextIdx = (idx + 1) % tabButtons.length;
            else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + tabButtons.length) % tabButtons.length;
            else if (e.key === 'Home') nextIdx = 0;
            else if (e.key === 'End') nextIdx = tabButtons.length - 1;
            const nextBtn = tabButtons[nextIdx];
            if (nextBtn) {
                state.activeTab = nextBtn.dataset.sharkTab || 'context';
                renderDrawer();
                nextBtn.focus();
            }
        });
    });

    if (togglePresenceBtn) {
        togglePresenceBtn.addEventListener('click', () => {
            state.prefs.presence = state.prefs.presence === 'minimal' ? 'dock' : 'minimal';
            savePrefs(state.prefs);
            syncPresenceMode();
        });
    }

    if (resetDismissedBtn) {
        resetDismissedBtn.addEventListener('click', () => postDismissAction('reset'));
    }

    if (peekCloseBtn) {
        peekCloseBtn.addEventListener('click', hidePeek);
    }
    if (peekEl) {
        peekEl.addEventListener('mouseenter', () => {
            state.peekHovered = true;
        });
        peekEl.addEventListener('mouseleave', () => {
            state.peekHovered = false;
        });
    }

    document.addEventListener('keydown', (e) => {
        if (state.drawerOpen && e.key === 'Tab') {
            trapFocusInContainer(drawer, e);
            return;
        }
        if (e.key === 'Escape') {
            if (state.drawerOpen) {
                e.preventDefault();
                closeDrawer();
            } else if (peekEl && !peekEl.classList.contains('is-hidden')) {
                hidePeek();
            }
            return;
        }
        if (
            e.altKey &&
            !e.ctrlKey &&
            !e.metaKey &&
            (e.code === 'KeyT' || String(e.key || '').toLowerCase() === 't')
        ) {
            e.preventDefault();
            if (state.drawerOpen) {
                closeDrawer();
            } else {
                openDrawer(state.activeTab);
            }
        }
    });

    document.addEventListener('visibilitychange', () => {
        if (document.hidden) {
            state.wasHidden = true;
            stopPolling();
        } else {
            startPolling();
            if (state.wasHidden) {
                state.wasHidden = false;
                fetchBriefing({ force: false });
            }
        }
    });

    window.addEventListener('pagehide', () => {
        if (state.openFocusTimerId !== null) {
            clearTimeout(state.openFocusTimerId);
            state.openFocusTimerId = null;
        }
        if (state.guideTimerId !== null) {
            clearTimeout(state.guideTimerId);
            state.guideTimerId = null;
        }
        document.body.classList.remove('overflow-hidden');
        hidePeek();
        clearSonar();
        stopPolling();
    });
    window.addEventListener('pageshow', (event) => {
        if (event.persisted && !document.hidden) {
            state.wasHidden = false;
            startPolling();
            fetchBriefing({ force: false });
        }
    });

    function syncSimContextFromRoot(root) {
        const parsed = readJsonContextScript('shark-sim-context', root || document);
        if (!parsed) return false;
        state.pageContext = parsed;
        renderDockAndHeader();
        renderRibbon();
        if (state.drawerOpen) {
            renderDrawer();
        }
        return true;
    }

    document.body.addEventListener('htmx:afterSwap', (event) => {
        const swapTarget = event && event.target ? event.target : null;
        if (!swapTarget || typeof swapTarget.querySelector !== 'function') return;
        if (
            swapTarget.id === 'simulation-preview' ||
            swapTarget.id === 'proposal-simulation-preview' ||
            swapTarget.querySelector('#shark-sim-context')
        ) {
            syncSimContextFromRoot(swapTarget);
        }
    });

    window.addEventListener('shark:batch-selection', (event) => {
        const detail = event && event.detail ? event.detail : {};
        const count = Number(detail.count || 0);
        if (count > 0) {
            const totalFormatted = String(detail.totalFormatted || 'R$ 0,00');
            const feesNote = detail.applyFees
                ? 'Multa e mora sugeridas incluídas no cálculo.'
                : 'Multa e mora sugeridas desmarcadas.';
            state.pageContext = {
                chip: `Lote (${count})`,
                subtitle: `Baixa em Lote • ${count} título(s)`,
                mood: 'celebrating',
                dock_headline: `${count} promissória(s) selecionada(s) (${totalFormatted}) para baixa em lote.`,
                ribbon_tag: 'Baixa em Lote',
                ribbon_tone: 'emerald',
                ribbon_text: `${count} promissória(s) selecionada(s) somando ${totalFormatted}. ${feesNote}`,
                ribbon_action: {
                    type: 'sonar',
                    target: 'promissory-batch-bar',
                    tone: 'emerald',
                    label: 'Ver barra do lote',
                    sonar_label: 'Confirme a baixa em lote aqui',
                },
                sonar_default: {
                    target: 'promissory-batch-bar',
                    tone: 'emerald',
                    label: 'Barra de baixa em lote',
                },
                insights: [
                    {
                        tone: 'emerald',
                        badge: 'Baixa em Lote Ativa',
                        title: `${count} promissória(s) selecionada(s) (${totalFormatted})`,
                        body: `${feesNote} Revise data e forma de pagamento na barra verde acima da lista.`,
                        sonar_target: 'promissory-batch-bar',
                        sonar_tone: 'emerald',
                        sonar_label: 'Barra de baixa em lote',
                    },
                ],
            };
        } else {
            clearSonar();
            state.pageContext = state.basePageContext;
        }
        renderDockAndHeader();
        renderRibbon();
        if (state.drawerOpen) {
            renderDrawer();
        }
    });

    window.addEventListener('shark:cmdk-opened', (event) => {
        if (state.drawerOpen) {
            closeDrawer({ restoreFocus: false });
        }
        const resultsEl = event.detail && event.detail.resultsEl;
        injectSharkSuggestionsIntoCmdK(resultsEl);
    });

    window.addEventListener('shark:react', (event) => {
        const detail = event.detail || {};
        if (detail.text) {
            const mood = detail.mood || 'celebrating';
            if (mood === 'celebrating') spawnConfetti();
            showPeek({
                mood,
                badge: detail.badge || 'Tubarão Reagiu!',
                text: detail.text,
                actions: detail.actions || [],
            });
        }
        fetchBriefing({ force: true });
    });

    window.addEventListener('shark:refresh', () => {
        fetchBriefing({ force: true });
    });

    // API pública leve para extensões de tela (Simulador ao vivo, Guias, etc.)
    window.DjangiotaShark = {
        sonar: triggerSonar,
        clearSonar,
        runGuide: runSharkGuide,
        openDrawer,
        closeDrawer,
        setPageContext(ctx) {
            state.pageContext = ctx || null;
            renderAll();
        },
        react(opts) {
            if (opts && opts.mood === 'celebrating') spawnConfetti();
            showPeek(opts || {});
        },
        refresh() {
            return fetchBriefing({ force: true });
        },
    };

    // Inicialização
    const incomingGuideId = extractAndCleanIncomingGuide();
    const activeSidebarLink = document.querySelector('aside nav a[aria-current="page"]');
    if (activeSidebarLink && typeof activeSidebarLink.scrollIntoView === 'function') {
        activeSidebarLink.scrollIntoView({ block: 'nearest' });
    }
    syncPresenceMode();
    renderAll();
    startPolling();

    if (incomingGuideId) {
        state.guideTimerId = setTimeout(() => {
            state.guideTimerId = null;
            runSharkGuide(incomingGuideId);
        }, 180);
    }

    fetchBriefing({ force: true }).then(() => {
        if (!flashMessage) return;
        const lower = flashMessage.toLowerCase();
        const isCelebration =
            lower.includes('quitada') ||
            lower.includes('liquidado') ||
            lower.includes('aprovado') ||
            lower.includes('emitido') ||
            lower.includes('pagamento') ||
            lower.includes('bonificação') ||
            lower.includes('renegoci');

        if (isCelebration) {
            const peekActs = [];
            const waReceiptLink = document.querySelector('a[href*="/recibos/"][href*="/whatsapp/"]');
            if (waReceiptLink) {
                peekActs.push({
                    label: 'Enviar Recibo WA',
                    href: waReceiptLink.getAttribute('href'),
                    external: true,
                    primary: false,
                });
            }
            const waPortalLink = document.querySelector('a[href*="/enviar-portal-whatsapp/"]');
            if (waPortalLink && !waReceiptLink) {
                peekActs.push({
                    label: 'Enviar Portal WA',
                    href: waPortalLink.getAttribute('href'),
                    external: true,
                    primary: false,
                });
            }
            spawnConfetti();
            showPeek({
                mood: 'celebrating',
                badge: 'Mandou bem!',
                text: flashMessage,
                actions: peekActs,
            });
        }
    });
})();
