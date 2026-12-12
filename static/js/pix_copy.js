(function () {
    function fallbackCopy(text) {
        const prevActive = document.activeElement;
        const area = document.createElement('textarea');
        area.value = text;
        area.setAttribute('readonly', '');
        area.setAttribute('aria-hidden', 'true');
        area.style.position = 'fixed';
        area.style.left = '-9999px';
        area.style.top = '0';
        document.body.appendChild(area);
        area.focus({ preventScroll: true });
        area.select();
        area.setSelectionRange(0, area.value.length);
        let ok = false;
        try {
            ok = document.execCommand('copy');
        } catch {
            ok = false;
        }
        document.body.removeChild(area);
        if (prevActive && prevActive.isConnected && typeof prevActive.focus === 'function') {
            prevActive.focus({ preventScroll: true });
        }
        return ok;
    }

    async function copyText(text) {
        if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
            try {
                await navigator.clipboard.writeText(text);
                return true;
            } catch {
                return fallbackCopy(text);
            }
        }
        return fallbackCopy(text);
    }

    document.addEventListener('DOMContentLoaded', () => {
        const btnTimers = new WeakMap();
        const feedbackTimers = new WeakMap();

        function setFeedback(feedbackEl, message, isError) {
            if (!feedbackEl) return;
            const prevTimer = feedbackTimers.get(feedbackEl);
            if (prevTimer) clearTimeout(prevTimer);

            const isToast = feedbackEl.getAttribute('data-floating-toast') === 'true';
            if (isToast) {
                feedbackEl.classList.remove('hidden');
                feedbackEl.classList.toggle('border-rose-200', Boolean(isError));
                feedbackEl.classList.toggle('border-emerald-200', !isError);
            }
            feedbackEl.classList.toggle('text-rose-700', Boolean(isError));
            feedbackEl.classList.toggle('text-emerald-800', isToast && !isError);
            feedbackEl.classList.toggle('text-emerald-700', !isToast && !isError);
            feedbackEl.textContent = '';

            window.requestAnimationFrame(() => {
                feedbackEl.textContent = message;
            });

            feedbackTimers.set(
                feedbackEl,
                setTimeout(() => {
                    feedbackEl.textContent = '';
                    if (isToast) {
                        feedbackEl.classList.add('hidden');
                    }
                }, 4000)
            );
        }

        document.querySelectorAll('[data-copy-target]').forEach((btn) => {
            const defaultLabel = btn.textContent.trim();
            btn.addEventListener('click', async () => {
                const targetSelector = btn.getAttribute('data-copy-target');
                const target = targetSelector ? document.querySelector(targetSelector) : null;
                if (!target) return;

                const rawValue =
                    typeof target.value === 'string' ? target.value : target.textContent || '';
                const text = rawValue.trim();
                if (!text) return;

                const copied = await copyText(text);
                const feedbackSel = btn.getAttribute('data-copy-feedback');
                const feedbackEl = feedbackSel ? document.querySelector(feedbackSel) : null;
                const copiedLabel = btn.getAttribute('data-copy-label-copied') || 'Copiado!';
                const feedbackMsg =
                    btn.getAttribute('data-copy-message') ||
                    'Código copiado! Cole no app do seu banco na opção PIX Copia e Cola.';

                if (copied) {
                    btn.textContent = copiedLabel;
                    setFeedback(feedbackEl, feedbackMsg, false);
                } else {
                    btn.textContent = 'Erro ao copiar';
                    const isSelectable =
                        (target.tagName === 'TEXTAREA' || target.tagName === 'INPUT') &&
                        !target.classList.contains('hidden');
                    setFeedback(
                        feedbackEl,
                        isSelectable
                            ? 'Não foi possível copiar automaticamente. Selecione e copie o código manualmente.'
                            : 'Não foi possível copiar automaticamente. Abra a Promissória da parcela para copiar o código.',
                        true
                    );
                    if (isSelectable) {
                        target.focus();
                        target.select();
                    }
                }

                const prevTimer = btnTimers.get(btn);
                if (prevTimer) clearTimeout(prevTimer);
                btnTimers.set(
                    btn,
                    setTimeout(() => {
                        btn.textContent = defaultLabel;
                    }, 2600)
                );
            });
        });

        const payloadBox = document.getElementById('pix-brcode-payload');
        if (payloadBox) {
            payloadBox.addEventListener('focus', () => {
                payloadBox.select();
            });
        }
    });
})();
