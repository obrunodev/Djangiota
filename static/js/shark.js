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
    const bubbleNext = document.getElementById('shark-bubble-next');
    const bubbleDismiss = document.getElementById('shark-bubble-dismiss');
    const bubbleClose = document.getElementById('shark-bubble-close');

    const panel = document.getElementById('shark-panel');
    const panelAvatar = document.getElementById('shark-panel-avatar');
    const panelClose = document.getElementById('shark-panel-close');
    const panelSubtitle = document.getElementById('shark-panel-subtitle');
    const panelList = document.getElementById('shark-panel-list');
    const statOverdue = document.getElementById('shark-stat-overdue');
    const statProposals = document.getElementById('shark-stat-proposals');
    const statToday = document.getElementById('shark-stat-today');
    const toggleSwimBtn = document.getElementById('shark-toggle-swim');
    const minimizeBtn = document.getElementById('shark-minimize-btn');
    const resetDismissedBtn = document.getElementById('shark-reset-dismissed');

    const finMinimized = document.getElementById('shark-fin-minimized');
    const finBadge = document.getElementById('shark-fin-badge');

    const PREFS_KEY = 'djangiota_shark_prefs_v1';
    const prefersReducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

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
        inputFocused: false,
        reactingUntil: 0,
        x: Math.max(320, window.innerWidth - 110),
        y: Math.max(120, window.innerHeight - 104),
        targetX: Math.max(320, window.innerWidth - 110),
        targetY: Math.max(120, window.innerHeight - 104),
        tiltDir: 0, // -1 esquerda, 0 neutro, 1 direita
        phase: 'rest', // 'swim' | 'rest'
        phaseEndAt: performance.now() + 1800,
        lastFrameAt: performance.now(),
        waveClock: 0,
    };

    const CATEGORY_BADGE_CLASSES = {
        overdue: 'bg-rose-100 text-rose-800',
        proposal: 'bg-amber-100 text-amber-800',
        due_today: 'bg-amber-100 text-amber-800',
        upcoming: 'bg-sky-100 text-sky-800',
        rating: 'bg-emerald-100 text-emerald-800',
        celebration: 'bg-amber-100 text-amber-900',
        calm: 'bg-emerald-50 text-emerald-700',
    };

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

        setMood(msg.mood || (state.briefing && state.briefing.mood) || 'calm');
    }

    function openBubble(customMessage) {
        if (state.prefs.minimized || state.panelOpen) return;
        renderBubble(customMessage);
        updateBubbleAlignment();
        bubble.classList.remove('is-hidden');
        state.bubbleOpen = true;
    }

    function closeBubble() {
        bubble.classList.add('is-hidden');
        state.bubbleOpen = false;
    }

    function renderPanel() {
        if (!state.briefing) return;
        const { summary, total_pending_count: total, dismissed_count: dismissedCount } = state.briefing;

        panelSubtitle.textContent =
            total > 0
                ? `${total} pendência(s) na carteira ${state.briefing.company}`
                : `Águas calmas em ${state.briefing.company}`;

        statOverdue.textContent = summary.overdue_count;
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
                <div class="mt-2 flex items-center justify-between gap-2">
                    <a class="text-xs font-semibold text-emerald-700 hover:underline"></a>
                </div>
            `;
            item.querySelector('span').textContent = msg.category_label;
            item.querySelector('p').textContent = msg.text;
            const link = item.querySelector('a');
            if (msg.cta_url && msg.cta_label) {
                link.href = msg.cta_url;
                link.textContent = `${msg.cta_label} →`;
            } else {
                link.remove();
            }
            panelList.appendChild(item);
        });
    }

    function syncVisibilityMode() {
        const total = (state.briefing && state.briefing.total_pending_count) || 0;
        const hasPending = total > 0;
        const badgeText = total > 99 ? '99+' : String(total);

        badgeCount.textContent = badgeText;
        badgeCount.classList.toggle('hidden', !hasPending);
        finBadge.textContent = badgeText;
        finBadge.classList.toggle('hidden', !hasPending);

        if (state.prefs.minimized) {
            actor.style.display = 'none';
            panel.classList.add('is-hidden');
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
    }

    async function fetchBriefing(openAfterLoad = false) {
        try {
            const resp = await fetch(briefingUrl, {
                headers: { 'X-Requested-With': 'XMLHttpRequest' },
                credentials: 'same-origin',
            });
            if (!resp.ok) return;
            const data = await resp.json();
            state.briefing = data;
            state.messages = Array.isArray(data.messages) ? data.messages : [];
            if (state.currentIndex >= state.messages.length) {
                state.currentIndex = 0;
            }
            setMood(data.mood);
            syncVisibilityMode();
            renderPanel();

            if (openAfterLoad && !state.prefs.minimized) {
                openBubble();
            }
        } catch {
            // Silencioso em caso de navegação/abort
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
            await fetchBriefing(true);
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
            await fetchBriefing(false);
            renderPanel();
        } catch {
            // noop
        }
    }

    function triggerReaction(text, mood = 'celebrating', durationMs = 6500) {
        if (state.prefs.minimized) return;
        state.reactingUntil = performance.now() + durationMs;
        state.phase = 'rest';
        state.tiltDir = 0;
        state.phaseEndAt = state.reactingUntil;
        applyActorPosition();
        openBubble({
            category: 'celebration',
            category_label: 'Tubarão Reagiu!',
            mood,
            text,
            cta_label: '',
            cta_url: '',
        });
    }

    function tick(now) {
        const dt = Math.min(0.05, (now - state.lastFrameAt) / 1000);
        state.lastFrameAt = now;

        const canMove =
            !state.prefs.minimized &&
            !state.prefs.swimPaused &&
            !state.isHovered &&
            !state.panelOpen &&
            !state.inputFocused &&
            window.innerWidth >= 640;

        if (canMove) {
            if (state.phase === 'swim') {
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
                    state.phaseEndAt = now + 7500;
                    if (state.messages.length > 0 && now > state.reactingUntil) {
                        openBubble();
                    }
                } else {
                    state.tiltDir = dx < 0 ? -1 : 1;
                    state.x += (dx / dist) * speed * dt;
                    state.y += (dy / dist) * speed * dt;
                }
                applyActorPosition();
            } else if (now >= state.phaseEndAt) {
                if (now > state.reactingUntil) {
                    closeBubble();
                    if (state.messages.length > 1) {
                        state.currentIndex = (state.currentIndex + 1) % state.messages.length;
                    }
                }
                pickNextWaypoint();
                state.phase = 'swim';
            }
        } else if (
            !state.prefs.minimized &&
            state.prefs.swimPaused &&
            !state.bubbleOpen &&
            !state.panelOpen &&
            now > state.reactingUntil &&
            now >= state.phaseEndAt &&
            state.messages.length > 0
        ) {
            openBubble();
            state.phaseEndAt = now + 15000;
        }

        requestAnimationFrame(tick);
    }

    actor.addEventListener('mouseenter', () => {
        state.isHovered = true;
    });
    actor.addEventListener('mouseleave', () => {
        state.isHovered = false;
    });

    document.addEventListener('focusin', (e) => {
        if (e.target && ['INPUT', 'TEXTAREA', 'SELECT'].includes(e.target.tagName)) {
            state.inputFocused = true;
        }
    });
    document.addEventListener('focusout', () => {
        state.inputFocused = false;
    });

    bodyTrigger.addEventListener('click', () => {
        state.panelOpen = !state.panelOpen;
        if (state.panelOpen) {
            closeBubble();
            renderPanel();
            panel.classList.remove('is-hidden');
        } else {
            panel.classList.add('is-hidden');
        }
    });

    panelClose.addEventListener('click', () => {
        state.panelOpen = false;
        panel.classList.add('is-hidden');
    });

    bubbleClose.addEventListener('click', () => {
        closeBubble();
        state.phaseEndAt = performance.now() + 9000;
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
            state.tiltDir = 0;
            state.phase = 'rest';
            applyActorPosition();
        } else {
            pickNextWaypoint();
            state.phase = 'swim';
        }
        syncVisibilityMode();
    });

    minimizeBtn.addEventListener('click', () => {
        state.prefs.minimized = true;
        savePrefs(state.prefs);
        syncVisibilityMode();
    });

    finMinimized.addEventListener('click', () => {
        state.prefs.minimized = false;
        savePrefs(state.prefs);
        syncVisibilityMode();
        openBubble();
    });

    resetDismissedBtn.addEventListener('click', () => {
        resetDismissedMessages();
    });

    window.addEventListener('resize', () => {
        applyActorPosition();
        toggleSwimBtn.classList.toggle('hidden', window.innerWidth < 640);
    });

    window.addEventListener('shark:react', (event) => {
        const detail = event.detail || {};
        if (detail.text) {
            triggerReaction(detail.text, detail.mood || 'celebrating');
        }
        fetchBriefing(false);
    });

    window.addEventListener('shark:refresh', () => {
        fetchBriefing(false);
    });

    const b = getBounds();
    state.x = b.maxX;
    state.y = b.maxY;
    syncVisibilityMode();

    fetchBriefing(!flashMessage).then(() => {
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
                openBubble();
            }
        }
    });

    setInterval(() => fetchBriefing(false), 90000);
    requestAnimationFrame(tick);
})();
