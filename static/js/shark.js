(function () {
    const stage = document.getElementById('djangiota-shark-stage');
    if (!stage) return;

    const briefingUrl = stage.dataset.briefingUrl;
    const dismissUrl = stage.dataset.dismissUrl;
    const csrfToken = stage.dataset.csrfToken;
    const flashMessage = (stage.dataset.sharkFlash || '').trim();

    const actor = document.getElementById('shark-actor');
    const svgWrap = document.getElementById('shark-svg-wrap');
    const bodyTrigger = document.getElementById('shark-body-trigger');
    const badgeCount = document.getElementById('shark-badge-count');

    const bubble = document.getElementById('shark-bubble');
    const bubbleBadge = document.getElementById('shark-bubble-badge');
    const bubbleCounter = document.getElementById('shark-bubble-counter');
    const bubbleText = document.getElementById('shark-bubble-text');
    const bubbleCta = document.getElementById('shark-bubble-cta');
    const bubbleCtaLabel = document.getElementById('shark-bubble-cta-label');
    const bubbleSecondaryCta = document.getElementById('shark-bubble-secondary-cta');
    const bubbleSecondaryCtaLabel = document.getElementById('shark-bubble-secondary-cta-label');
    const bubbleNext = document.getElementById('shark-bubble-next');
    const bubbleDismiss = document.getElementById('shark-bubble-dismiss');
    const bubbleClose = document.getElementById('shark-bubble-close');

    const panel = document.getElementById('shark-panel');
    const panelAvatar = document.getElementById('shark-panel-avatar');
    const panelClose = document.getElementById('shark-panel-close');
    const panelSubtitle = document.getElementById('shark-panel-subtitle');
    const panelList = document.getElementById('shark-panel-list');
    const statOverdue = document.getElementById('shark-stat-overdue');
    const statPromises = document.getElementById('shark-stat-promises');
    const statProposals = document.getElementById('shark-stat-proposals');
    const statToday = document.getElementById('shark-stat-today');
    const toggleSwimBtn = document.getElementById('shark-toggle-swim');
    const minimizeBtn = document.getElementById('shark-minimize-btn');
    const resetDismissedBtn = document.getElementById('shark-reset-dismissed');

    const finMinimized = document.getElementById('shark-fin-minimized');
    const finBadge = document.getElementById('shark-fin-badge');

    const PREFS_KEY = 'djangiota_shark_prefs_v1';
    const POLL_INTERVAL_MS = 90000;
    const REST_DURATION_MS = 7500;
    const prefersReducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    const isFormControl = (el) =>
        Boolean(el && ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName));

    function loadPrefs() {
        try {
            const parsed = JSON.parse(localStorage.getItem(PREFS_KEY) || '{}');
            return {
                minimized: Boolean(parsed.minimized),
                swimPaused:
                    parsed.swimPaused !== undefined
                        ? Boolean(parsed.swimPaused)
                        : prefersReducedMotion,
            };
        } catch {
            return { minimized: false, swimPaused: prefersReducedMotion };
        }
    }

    function savePrefs(prefs) {
        try {
            localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
        } catch {
            // Ignora erro de quota/privacidade
        }
    }

    const state = {
        prefs: loadPrefs(),
        briefing: null,
        messages: [],
        currentIndex: 0,
        bubbleOpen: false,
        panelOpen: false,
        isHovered: false,
        inputFocused: isFormControl(document.activeElement),
        reactingUntil: 0,
        x: Math.max(320, window.innerWidth - 110),
        y: Math.max(120, window.innerHeight - 104),
        targetX: Math.max(320, window.innerWidth - 110),
        targetY: Math.max(120, window.innerHeight - 104),
        tiltDir: 0, // -1 esquerda, 0 neutro, 1 direita
        phase: 'rest', // 'swim' | 'rest'
        phaseEndAt: performance.now() + REST_DURATION_MS,
        lastFrameAt: performance.now(),
        waveClock: 0,
        rafId: null,
        restTimerId: null,
        pollTimerId: null,
        wasHidden: document.hidden,
        briefingSeq: 0,
        briefingInFlight: false,
    };

    const CATEGORY_BADGE_CLASSES = {
        overdue: 'bg-rose-100 text-rose-800',
        promise_broken: 'bg-rose-100 text-rose-800',
        promise_today: 'bg-amber-100 text-amber-900',
        proposal: 'bg-amber-100 text-amber-800',
        due_today: 'bg-amber-100 text-amber-800',
        upcoming: 'bg-sky-100 text-sky-800',
        concentration: 'bg-orange-100 text-orange-900',
        renewal: 'bg-emerald-100 text-emerald-900',
        rating: 'bg-emerald-100 text-emerald-800',
        celebration: 'bg-amber-100 text-amber-900',
        calm: 'bg-emerald-50 text-emerald-700',
    };

    function updateTelemetryAttrs() {
        stage.dataset.rafActive = state.rafId !== null ? 'true' : 'false';
        stage.dataset.pollingActive = state.pollTimerId !== null ? 'true' : 'false';
        actor.dataset.phase = state.phase;
    }

    function stopAnimationLoop() {
        if (state.rafId !== null) {
            cancelAnimationFrame(state.rafId);
            state.rafId = null;
        }
        updateTelemetryAttrs();
    }

    function clearRestTimer() {
        if (state.restTimerId !== null) {
            clearTimeout(state.restTimerId);
            state.restTimerId = null;
        }
    }

    function stopPolling() {
        if (state.pollTimerId !== null) {
            clearInterval(state.pollTimerId);
            state.pollTimerId = null;
        }
        updateTelemetryAttrs();
    }

    function startPolling() {
        stopPolling();
        if (document.hidden) return;
        state.pollTimerId = setInterval(() => {
            if (!document.hidden) {
                fetchBriefing(false);
            }
        }, POLL_INTERVAL_MS);
        updateTelemetryAttrs();
    }

    function canMoveOnDesktop() {
        return (
            !document.hidden &&
            !state.prefs.minimized &&
            !state.prefs.swimPaused &&
            !state.isHovered &&
            !state.panelOpen &&
            !state.inputFocused &&
            window.innerWidth >= 640
        );
    }

    function getBounds() {
        const isDesktop = window.innerWidth >= 1024;
        const isMobile = window.innerWidth < 640;
        if (isMobile) {
            const x = Math.max(12, window.innerWidth - 80);
            const y = Math.max(100, window.innerHeight - 80);
            return { minX: x, maxX: x, minY: y, maxY: y, isMobile: true };
        }
        const minX = isDesktop ? 304 : 16;
        const maxX = Math.max(minX, window.innerWidth - 104);
        const maxY = Math.max(100, window.innerHeight - 100);
        const minY = Math.max(100, window.innerHeight - 160);
        return { minX, maxX, minY, maxY, isMobile: false };
    }

    function pickNextWaypoint() {
        const b = getBounds();
        if (b.isMobile || state.prefs.swimPaused) {
            state.targetX = b.maxX;
            state.targetY = b.maxY;
            return;
        }
        const span = b.maxX - b.minX;
        const slots = [0.06, 0.34, 0.62, 0.90];
        const candidates = slots
            .map((ratio) => b.minX + span * ratio)
            .filter((cx) => Math.abs(cx - state.x) > Math.min(180, span * 0.25));
        const chosenX = candidates.length
            ? candidates[Math.floor(Math.random() * candidates.length)]
            : b.maxX;
        const chosenY = b.minY + Math.random() * (b.maxY - b.minY);
        state.targetX = Math.min(b.maxX, Math.max(b.minX, chosenX));
        state.targetY = Math.min(b.maxY, Math.max(b.minY, chosenY));
    }

    function updateBubbleAlignment() {
        const vw = window.innerWidth;
        bubble.classList.remove('align-left', 'align-right', 'align-center');
        if (vw < 640) {
            bubble.classList.add('align-right');
            return;
        }
        if (state.x < 360) {
            bubble.classList.add('align-left');
        } else if (vw - state.x < 360) {
            bubble.classList.add('align-right');
        } else {
            bubble.classList.add('align-center');
        }
    }

    function applyActorPosition() {
        const b = getBounds();
        state.x = Math.min(b.maxX, Math.max(b.minX, state.x));
        state.y = Math.min(b.maxY, Math.max(b.minY, state.y));
        const waveOffset =
            state.phase === 'swim' && !state.prefs.swimPaused
                ? Math.sin(state.waveClock * 3.2) * 5
                : 0;
        actor.style.transform = `translate3d(${Math.round(state.x)}px, ${Math.round(state.y + waveOffset)}px, 0)`;
        svgWrap.classList.toggle('tilt-left', state.tiltDir < 0);
        svgWrap.classList.toggle('tilt-right', state.tiltDir > 0);
        actor.dataset.phase = state.phase;
        updateBubbleAlignment();
    }

    function setMood(mood) {
        const value = mood || 'calm';
        actor.dataset.mood = value;
        finMinimized.dataset.mood = value;
        if (panelAvatar) {
            panelAvatar.dataset.mood = value;
        }
    }

    function renderBubble(customMessage) {
        const msg = customMessage || state.messages[state.currentIndex];
        if (!msg) return;

        const cls = CATEGORY_BADGE_CLASSES[msg.category] || 'bg-slate-100 text-slate-700';
        bubbleBadge.className = `inline-flex items-center rounded-full px-2.5 py-0.5 text-[11px] font-bold ${cls}`;
        bubbleBadge.textContent = msg.category_label || 'Tubarão';
        bubbleText.textContent = msg.text;

        if (customMessage) {
            bubbleCounter.textContent = 'Agora';
            bubbleNext.classList.add('hidden');
            bubbleDismiss.classList.add('hidden');
        } else {
            bubbleCounter.textContent = `${state.currentIndex + 1}/${state.messages.length}`;
            bubbleNext.classList.toggle('hidden', state.messages.length <= 1);
            bubbleDismiss.classList.toggle('hidden', msg.category === 'calm');
        }

        if (msg.cta_url && msg.cta_label) {
            bubbleCta.href = msg.cta_url;
            bubbleCtaLabel.textContent = msg.cta_label;
            bubbleCta.classList.remove('hidden');
        } else {
            bubbleCta.classList.add('hidden');
        }

        if (bubbleSecondaryCta && bubbleSecondaryCtaLabel) {
            if (msg.secondary_cta_url && msg.secondary_cta_label) {
                bubbleSecondaryCta.href = msg.secondary_cta_url;
                bubbleSecondaryCtaLabel.textContent = msg.secondary_cta_label;
                if (msg.secondary_cta_external) {
                    bubbleSecondaryCta.setAttribute('target', '_blank');
                    bubbleSecondaryCta.setAttribute('rel', 'noopener noreferrer');
                } else {
                    bubbleSecondaryCta.removeAttribute('target');
                    bubbleSecondaryCta.removeAttribute('rel');
                }
                bubbleSecondaryCta.classList.remove('hidden');
            } else {
                bubbleSecondaryCta.classList.add('hidden');
            }
        }

        setMood(msg.mood || (state.briefing && state.briefing.mood) || 'calm');
    }

    function openBubble(customMessage) {
        if (state.prefs.minimized || state.panelOpen) return;
        renderBubble(customMessage);
        updateBubbleAlignment();
        bubble.classList.remove('is-hidden');
        bubble.setAttribute('aria-hidden', 'false');
        state.bubbleOpen = true;
    }

    function closeBubble() {
        bubble.classList.add('is-hidden');
        bubble.setAttribute('aria-hidden', 'true');
        state.bubbleOpen = false;
    }

    function closePanel() {
        state.panelOpen = false;
        panel.classList.add('is-hidden');
        panel.setAttribute('aria-hidden', 'true');
        bodyTrigger.setAttribute('aria-expanded', 'false');
        syncScheduler();
    }

    function enterRestForReading(durationMs = REST_DURATION_MS) {
        state.phase = 'rest';
        state.tiltDir = 0;
        state.phaseEndAt = performance.now() + durationMs;
        applyActorPosition();
    }

    function renderPanel() {
        if (!state.briefing) return;
        const { summary, total_pending_count: total, dismissed_count: dismissedCount } = state.briefing;

        panelSubtitle.textContent =
            total > 0
                ? `${total} pendência(s) na carteira ${state.briefing.company}`
                : `Águas calmas em ${state.briefing.company}`;

        statOverdue.textContent = summary.overdue_count;
        if (statPromises) {
            statPromises.textContent =
                (summary.broken_promises_count || 0) + (summary.promises_due_today_count || 0);
        }
        statProposals.textContent = summary.pending_proposals_count;
        statToday.textContent = summary.due_today_count;

        toggleSwimBtn.classList.toggle('hidden', window.innerWidth < 640);
        toggleSwimBtn.textContent = state.prefs.swimPaused ? 'Voltar a mover' : 'Pausar movimento';
        resetDismissedBtn.classList.toggle('hidden', !dismissedCount);

        panelList.innerHTML = '';
        state.messages.forEach((msg) => {
            const item = document.createElement('div');
            item.className = 'p-3 hover:bg-slate-50 rounded-xl transition';

            const cls = CATEGORY_BADGE_CLASSES[msg.category] || 'bg-slate-100 text-slate-700';
            item.innerHTML = `
                <div class="flex items-center justify-between gap-2 mb-1">
                    <span class="inline-flex rounded-full px-2 py-0.5 text-[10px] font-bold ${cls}"></span>
                </div>
                <p class="text-xs leading-relaxed text-slate-700"></p>
                <div class="mt-2 flex flex-wrap items-center gap-2">
                    <a data-role="primary" class="inline-flex min-h-[36px] items-center rounded-lg px-2 py-1 text-xs font-semibold text-emerald-700 hover:bg-emerald-50 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-600"></a>
                    <a data-role="secondary" class="hidden inline-flex min-h-[36px] items-center rounded-lg border border-emerald-200 bg-emerald-50 px-2.5 py-1 text-xs font-bold text-emerald-800 transition hover:bg-emerald-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-600"></a>
                </div>
            `;
            item.querySelector('span').textContent = msg.category_label;
            item.querySelector('p').textContent = msg.text;
            const link = item.querySelector('a[data-role="primary"]');
            if (msg.cta_url && msg.cta_label) {
                link.href = msg.cta_url;
                link.textContent = `${msg.cta_label} →`;
            } else {
                link.remove();
            }
            const secLink = item.querySelector('a[data-role="secondary"]');
            if (msg.secondary_cta_url && msg.secondary_cta_label) {
                secLink.href = msg.secondary_cta_url;
                secLink.textContent = msg.secondary_cta_label;
                if (msg.secondary_cta_external) {
                    secLink.setAttribute('target', '_blank');
                    secLink.setAttribute('rel', 'noopener noreferrer');
                    const sr = document.createElement('span');
                    sr.className = 'sr-only';
                    sr.textContent = ' (abre em nova aba)';
                    secLink.appendChild(sr);
                }
                secLink.classList.remove('hidden');
            } else {
                secLink.remove();
            }
            panelList.appendChild(item);
        });
    }

    function syncScheduler() {
        clearRestTimer();

        if (document.hidden || state.prefs.minimized) {
            stopAnimationLoop();
            return;
        }

        // Em mobile ou com movimento pausado, nunca agenda requestAnimationFrame
        if (window.innerWidth < 640 || state.prefs.swimPaused) {
            stopAnimationLoop();
            if (
                window.innerWidth >= 640 &&
                !state.inputFocused &&
                state.prefs.swimPaused &&
                !state.bubbleOpen &&
                !state.panelOpen &&
                state.messages.length > 0
            ) {
                const targetAt = Math.max(state.phaseEndAt, state.reactingUntil);
                const waitMs = Math.max(50, Math.ceil(targetAt - performance.now()));
                state.restTimerId = setTimeout(() => {
                    state.restTimerId = null;
                    if (
                        document.hidden ||
                        state.prefs.minimized ||
                        !state.prefs.swimPaused ||
                        window.innerWidth < 640 ||
                        state.inputFocused ||
                        state.bubbleOpen ||
                        state.panelOpen ||
                        state.messages.length === 0
                    ) {
                        return;
                    }
                    const now = performance.now();
                    if (now < state.reactingUntil) {
                        syncScheduler();
                        return;
                    }
                    openBubble();
                    state.phaseEndAt = now + 15000;
                }, waitMs);
            }
            return;
        }

        // Pausa imediatamente (0% CPU) quando há hover, painel aberto ou digitação em campo
        if (state.isHovered || state.panelOpen || state.inputFocused) {
            stopAnimationLoop();
            return;
        }

        if (state.phase === 'swim') {
            if (state.rafId === null) {
                state.lastFrameAt = performance.now();
                state.rafId = requestAnimationFrame(tick);
                updateTelemetryAttrs();
            }
            return;
        }

        // Fase 'rest': para o rAF e aguarda o próximo deslocamento via setTimeout único
        stopAnimationLoop();
        const targetAt = Math.max(state.phaseEndAt, state.reactingUntil);
        const waitMs = Math.max(50, Math.ceil(targetAt - performance.now()));
        state.restTimerId = setTimeout(() => {
            state.restTimerId = null;
            if (!canMoveOnDesktop()) return;
            const now = performance.now();
            if (now < state.reactingUntil) {
                syncScheduler();
                return;
            }
            closeBubble();
            if (state.messages.length > 1) {
                state.currentIndex = (state.currentIndex + 1) % state.messages.length;
            }
            pickNextWaypoint();
            state.phase = 'swim';
            syncScheduler();
        }, waitMs);
    }

    function syncVisibilityMode() {
        const total = (state.briefing && state.briefing.total_pending_count) || 0;
        const hasPending = total > 0;
        const badgeText = total > 99 ? '99+' : String(total);

        badgeCount.textContent = badgeText;
        badgeCount.classList.toggle('hidden', !hasPending);
        finBadge.textContent = badgeText;
        finBadge.classList.toggle('hidden', !hasPending);

        const pausedFlag = state.prefs.swimPaused ? 'true' : 'false';
        actor.dataset.paused = pausedFlag;
        finMinimized.dataset.paused = pausedFlag;

        if (state.prefs.minimized) {
            actor.style.display = 'none';
            panel.classList.add('is-hidden');
            panel.setAttribute('aria-hidden', 'true');
            bodyTrigger.setAttribute('aria-expanded', 'false');
            state.panelOpen = false;
            closeBubble();
            finMinimized.classList.remove('is-hidden');
        } else {
            finMinimized.classList.add('is-hidden');
            actor.style.display = 'block';
            applyActorPosition();
        }
        toggleSwimBtn.classList.toggle('hidden', window.innerWidth < 640);
        toggleSwimBtn.textContent = state.prefs.swimPaused ? 'Voltar a mover' : 'Pausar movimento';
        syncScheduler();
    }

    async function fetchBriefing(openAfterLoad = false, { force = false } = {}) {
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
            state.messages = Array.isArray(data.messages) ? data.messages : [];
            if (state.currentIndex >= state.messages.length) {
                state.currentIndex = 0;
            }
            setMood(data.mood);
            if (openAfterLoad && !state.prefs.minimized && !state.panelOpen) {
                enterRestForReading(REST_DURATION_MS);
            }
            syncVisibilityMode();
            renderPanel();

            if (openAfterLoad && !state.prefs.minimized) {
                openBubble();
                syncScheduler();
            }
        } catch {
            // Silencioso em caso de navegação/abort
        } finally {
            if (seq === state.briefingSeq) {
                state.briefingInFlight = false;
            }
        }
    }

    async function dismissCurrentMessage() {
        const msg = state.messages[state.currentIndex];
        if (!msg || msg.category === 'calm') return;

        try {
            await fetch(dismissUrl, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken,
                },
                credentials: 'same-origin',
                body: JSON.stringify({ message_id: msg.id }),
            });
            await fetchBriefing(true, { force: true });
        } catch {
            // noop
        }
    }

    async function resetDismissedMessages() {
        try {
            await fetch(dismissUrl, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken,
                },
                credentials: 'same-origin',
                body: JSON.stringify({ action: 'reset' }),
            });
            await fetchBriefing(false, { force: true });
            renderPanel();
        } catch {
            // noop
        }
    }

    function triggerReaction(text, mood = 'celebrating', durationMs = 6500) {
        if (state.prefs.minimized) return;
        state.reactingUntil = performance.now() + durationMs;
        enterRestForReading(durationMs);
        openBubble({
            category: 'celebration',
            category_label: 'Tubarão Reagiu!',
            mood,
            text,
            cta_label: '',
            cta_url: '',
        });
        syncScheduler();
    }

    function tick(now) {
        state.rafId = null;

        if (!canMoveOnDesktop() || state.phase !== 'swim') {
            syncScheduler();
            return;
        }

        const dt = Math.min(0.05, Math.max(0, (now - state.lastFrameAt) / 1000));
        state.lastFrameAt = now;
        state.waveClock += dt;

        const dx = state.targetX - state.x;
        const dy = state.targetY - state.y;
        const dist = Math.hypot(dx, dy);
        const speed = 82;

        if (dist <= 6) {
            state.x = state.targetX;
            state.y = state.targetY;
            state.tiltDir = 0;
            state.phase = 'rest';
            state.phaseEndAt = now + REST_DURATION_MS;
            applyActorPosition();
            if (state.messages.length > 0 && now >= state.reactingUntil) {
                openBubble();
            }
            syncScheduler();
            return;
        }

        state.tiltDir = dx < 0 ? -1 : 1;
        state.x += (dx / dist) * speed * dt;
        state.y += (dy / dist) * speed * dt;
        applyActorPosition();

        state.rafId = requestAnimationFrame(tick);
        updateTelemetryAttrs();
    }

    actor.addEventListener('mouseenter', () => {
        state.isHovered = true;
        syncScheduler();
    });
    actor.addEventListener('mouseleave', () => {
        state.isHovered = false;
        syncScheduler();
    });

    document.addEventListener('focusin', (e) => {
        if (isFormControl(e.target)) {
            state.inputFocused = true;
            syncScheduler();
        }
    });
    document.addEventListener('focusout', (e) => {
        if (state.inputFocused && !isFormControl(e.relatedTarget)) {
            state.inputFocused = false;
            syncScheduler();
        }
    });

    document.addEventListener('keydown', (e) => {
        if (e.key !== 'Escape') return;
        if (state.panelOpen) {
            closePanel();
            bodyTrigger.focus();
        } else if (state.bubbleOpen) {
            closeBubble();
            state.phaseEndAt = performance.now() + 9000;
            syncScheduler();
        }
    });

    bodyTrigger.addEventListener('click', () => {
        state.panelOpen = !state.panelOpen;
        if (state.panelOpen) {
            closeBubble();
            renderPanel();
            panel.classList.remove('is-hidden');
            panel.setAttribute('aria-hidden', 'false');
            bodyTrigger.setAttribute('aria-expanded', 'true');
        } else {
            panel.classList.add('is-hidden');
            panel.setAttribute('aria-hidden', 'true');
            bodyTrigger.setAttribute('aria-expanded', 'false');
        }
        syncScheduler();
    });

    panelClose.addEventListener('click', () => {
        closePanel();
    });

    bubbleClose.addEventListener('click', () => {
        closeBubble();
        state.phaseEndAt = performance.now() + 9000;
        syncScheduler();
    });

    bubbleNext.addEventListener('click', () => {
        if (state.messages.length > 1) {
            state.currentIndex = (state.currentIndex + 1) % state.messages.length;
            openBubble();
        }
    });

    bubbleDismiss.addEventListener('click', () => {
        dismissCurrentMessage();
    });

    toggleSwimBtn.addEventListener('click', () => {
        state.prefs.swimPaused = !state.prefs.swimPaused;
        savePrefs(state.prefs);
        if (state.prefs.swimPaused) {
            const b = getBounds();
            state.x = b.maxX;
            state.y = b.maxY;
            enterRestForReading(REST_DURATION_MS);
        } else {
            pickNextWaypoint();
            state.phase = 'swim';
        }
        syncVisibilityMode();
    });

    minimizeBtn.addEventListener('click', () => {
        state.prefs.minimized = true;
        savePrefs(state.prefs);
        enterRestForReading(REST_DURATION_MS);
        syncVisibilityMode();
    });

    finMinimized.addEventListener('click', () => {
        state.prefs.minimized = false;
        savePrefs(state.prefs);
        enterRestForReading(REST_DURATION_MS);
        syncVisibilityMode();
        openBubble();
        syncScheduler();
    });

    resetDismissedBtn.addEventListener('click', () => {
        resetDismissedMessages();
    });

    window.addEventListener('resize', () => {
        const b = getBounds();
        if (b.isMobile) {
            state.phase = 'rest';
            state.tiltDir = 0;
            state.targetX = b.maxX;
            state.targetY = b.maxY;
        } else {
            state.targetX = Math.min(b.maxX, Math.max(b.minX, state.targetX));
            state.targetY = Math.min(b.maxY, Math.max(b.minY, state.targetY));
        }
        applyActorPosition();
        toggleSwimBtn.classList.toggle('hidden', b.isMobile);
        syncScheduler();
    });

    document.addEventListener('visibilitychange', () => {
        if (document.hidden) {
            state.wasHidden = true;
            stopAnimationLoop();
            clearRestTimer();
            stopPolling();
        } else {
            state.lastFrameAt = performance.now();
            startPolling();
            syncScheduler();
            if (state.wasHidden) {
                state.wasHidden = false;
                fetchBriefing(false);
            }
        }
    });

    window.addEventListener('pagehide', () => {
        stopAnimationLoop();
        clearRestTimer();
        stopPolling();
    });

    window.addEventListener('pageshow', (event) => {
        if (event.persisted && !document.hidden) {
            state.wasHidden = false;
            state.lastFrameAt = performance.now();
            startPolling();
            syncScheduler();
            fetchBriefing(false);
        }
    });

    window.addEventListener('shark:react', (event) => {
        const detail = event.detail || {};
        if (detail.text) {
            triggerReaction(detail.text, detail.mood || 'celebrating');
        }
        fetchBriefing(false, { force: true });
    });

    window.addEventListener('shark:refresh', () => {
        fetchBriefing(false, { force: true });
    });

    bubble.setAttribute('aria-hidden', 'true');
    panel.setAttribute('aria-hidden', 'true');
    const b = getBounds();
    state.x = b.maxX;
    state.y = b.maxY;
    syncVisibilityMode();
    startPolling();

    fetchBriefing(!flashMessage, { force: true }).then(() => {
        if (flashMessage && !state.prefs.minimized) {
            const lower = flashMessage.toLowerCase();
            if (
                lower.includes('quitada') ||
                lower.includes('liquidado') ||
                lower.includes('aprovado') ||
                lower.includes('emitido') ||
                lower.includes('pagamento') ||
                lower.includes('bonificação')
            ) {
                triggerReaction(`Mandou bem, chefe! ${flashMessage}`, 'celebrating', 6500);
            } else {
                enterRestForReading(REST_DURATION_MS);
                openBubble();
                syncScheduler();
            }
        }
    });
})();
