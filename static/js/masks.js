(function () {
    function onlyDigits(value) {
        return String(value || '').replace(/\D/g, '');
    }

    function formatCpfCnpj(raw) {
        const digits = onlyDigits(raw).slice(0, 14);
        if (digits.length <= 11) {
            if (digits.length <= 3) return digits;
            if (digits.length <= 6) return `${digits.slice(0, 3)}.${digits.slice(3)}`;
            if (digits.length <= 9) {
                return `${digits.slice(0, 3)}.${digits.slice(3, 6)}.${digits.slice(6)}`;
            }
            return `${digits.slice(0, 3)}.${digits.slice(3, 6)}.${digits.slice(6, 9)}-${digits.slice(9)}`;
        }
        // CNPJ (12 a 14 dígitos)
        if (digits.length <= 12) {
            return `${digits.slice(0, 2)}.${digits.slice(2, 5)}.${digits.slice(5, 8)}/${digits.slice(8)}`;
        }
        return `${digits.slice(0, 2)}.${digits.slice(2, 5)}.${digits.slice(5, 8)}/${digits.slice(8, 12)}-${digits.slice(12)}`;
    }

    function formatPhoneBr(raw) {
        const digits = onlyDigits(raw).slice(0, 13);
        if (!digits) return '';

        // Suporte a números colados com DDI +55 (12 ou 13 dígitos)
        if (digits.startsWith('55') && digits.length > 11) {
            const local = digits.slice(2);
            const ddd = local.slice(0, 2);
            const rest = local.slice(2);
            if (rest.length <= 4) return `+55 (${ddd}) ${rest}`;
            if (rest.length <= 8) return `+55 (${ddd}) ${rest.slice(0, 4)}-${rest.slice(4)}`;
            return `+55 (${ddd}) ${rest.slice(0, 5)}-${rest.slice(5, 9)}`;
        }

        const local = digits.slice(0, 11);
        if (local.length <= 2) return `(${local}`;
        if (local.length <= 6) return `(${local.slice(0, 2)}) ${local.slice(2)}`;
        if (local.length <= 10) {
            return `(${local.slice(0, 2)}) ${local.slice(2, 6)}-${local.slice(6)}`;
        }
        return `(${local.slice(0, 2)}) ${local.slice(2, 7)}-${local.slice(7, 11)}`;
    }

    function formatCurrencyCents(raw) {
        const digits = onlyDigits(raw).slice(0, 12);
        if (!digits) return '';
        const cents = parseInt(digits, 10);
        if (Number.isNaN(cents)) return '';
        const value = (cents / 100).toFixed(2);
        const [intPart, decPart] = value.split('.');
        const intFormatted = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, '.');
        return `${intFormatted},${decPart}`;
    }

    function formatInitialCurrency(raw) {
        const cleaned = String(raw || '').replace(/[^\d.,]/g, '');
        if (!cleaned || !onlyDigits(cleaned)) return '';

        const hasComma = cleaned.includes(',');
        const hasDot = cleaned.includes('.');
        let intDigits = '';
        let decDigits = '';

        if (hasComma && hasDot) {
            const lastComma = cleaned.lastIndexOf(',');
            const lastDot = cleaned.lastIndexOf('.');
            if (lastComma > lastDot) {
                // Formato BR: 1.500,50
                intDigits = onlyDigits(cleaned.slice(0, lastComma));
                decDigits = onlyDigits(cleaned.slice(lastComma + 1));
            } else {
                // Formato US: 1,500.50
                intDigits = onlyDigits(cleaned.slice(0, lastDot));
                decDigits = onlyDigits(cleaned.slice(lastDot + 1));
            }
        } else if (hasComma) {
            const parts = cleaned.split(',');
            if (parts.length > 2) {
                // Múltiplas vírgulas como separador de milhar (ex.: 1,500,000)
                intDigits = onlyDigits(cleaned);
            } else {
                intDigits = onlyDigits(parts[0]);
                decDigits = onlyDigits(parts[1]);
            }
        } else if (hasDot) {
            const parts = cleaned.split('.');
            if (parts.length === 2 && parts[1].length <= 2) {
                // Ponto decimal (ex.: 1500.5 ou 1500.50)
                intDigits = onlyDigits(parts[0]);
                decDigits = onlyDigits(parts[1]);
            } else if (
                parts[0] &&
                !/^0+$/.test(parts[0]) &&
                parts[0].length <= 3 &&
                parts.slice(1).every((group) => group.length === 3)
            ) {
                // Separador de milhar BR (ex.: 1.500 ou 12.500.000)
                intDigits = onlyDigits(cleaned);
            } else {
                const lastDot = cleaned.lastIndexOf('.');
                intDigits = onlyDigits(cleaned.slice(0, lastDot));
                decDigits = onlyDigits(cleaned.slice(lastDot + 1));
            }
        } else {
            // Inteiro puro (ex.: 1500 -> 1.500,00)
            intDigits = onlyDigits(cleaned);
        }

        const normalizedInt = (intDigits || '0').replace(/^0+(?=\d)/, '').slice(0, 10) || '0';
        const normalizedDec = (decDigits || '').padEnd(2, '0').slice(0, 2);
        const intFormatted = normalizedInt.replace(/\B(?=(\d{3})+(?!\d))/g, '.');
        return `${intFormatted},${normalizedDec}`;
    }

    function positionAfterNthDigit(formatted, targetDigits) {
        if (targetDigits <= 0) return 0;
        let seen = 0;
        for (let i = 0; i < formatted.length; i += 1) {
            if (/\d/.test(formatted[i])) {
                seen += 1;
                if (seen === targetDigits) {
                    return i + 1;
                }
            }
        }
        return formatted.length;
    }

    function positionBeforeLastNDigits(formatted, trailingDigits) {
        if (trailingDigits <= 0) return formatted.length;
        const leadingDigits = onlyDigits(formatted).length - trailingDigits;
        return leadingDigits <= 0 ? 0 : positionAfterNthDigit(formatted, leadingDigits);
    }

    function setCaretSafe(input, pos) {
        try {
            input.setSelectionRange(pos, pos);
        } catch {
            // Alguns tipos de input não suportam setSelectionRange
        }
    }

    function applyMask(input, isInitial = false) {
        const maskType = input.dataset.mask;
        if (!maskType) return;

        const rawValue = input.value;
        const wasFocused = document.activeElement === input;
        const selStart = typeof input.selectionStart === 'number' ? input.selectionStart : null;

        let formatted = rawValue;
        if (maskType === 'cpf-cnpj') {
            formatted = formatCpfCnpj(rawValue);
        } else if (maskType === 'phone') {
            formatted = formatPhoneBr(rawValue);
        } else if (maskType === 'currency') {
            formatted = isInitial
                ? formatInitialCurrency(rawValue)
                : formatCurrencyCents(rawValue);
        }

        if (rawValue !== formatted) {
            let nextCaret = null;
            if (wasFocused && selStart !== null && !isInitial) {
                if (selStart >= rawValue.length) {
                    nextCaret = formatted.length;
                } else if (maskType === 'currency') {
                    const digitsAfter = onlyDigits(rawValue.slice(selStart)).length;
                    nextCaret = positionBeforeLastNDigits(formatted, digitsAfter);
                } else {
                    const digitsBefore = onlyDigits(rawValue.slice(0, selStart)).length;
                    nextCaret = positionAfterNthDigit(formatted, digitsBefore);
                }
            }

            input.value = formatted;
            if (nextCaret !== null) {
                setCaretSafe(input, nextCaret);
            }
        }
    }

    function handleCurrencyPaste(input, event) {
        if (input.readOnly || input.disabled) return;

        const clipboard = event.clipboardData || window.clipboardData;
        const pasted = clipboard ? clipboard.getData('text') : '';
        if (!pasted) return;

        event.preventDefault();
        if (!onlyDigits(pasted)) return;

        const previousValue = input.value;
        const start = typeof input.selectionStart === 'number' ? input.selectionStart : 0;
        const end = typeof input.selectionEnd === 'number' ? input.selectionEnd : previousValue.length;
        const isCollapsed = start === end;
        const existingDigits = onlyDigits(previousValue);
        const isZeroValue = existingDigits !== '' && /^0+$/.test(existingDigits);
        const commaIndex = previousValue.indexOf(',');
        const isCollapsedAfterComma = isCollapsed && commaIndex !== -1 && start > commaIndex;
        const isStandaloneCurrency = /R\$|[.,]/i.test(pasted);

        const isFullReplace =
            !previousValue ||
            (start === 0 && end === previousValue.length) ||
            (isZeroValue && isCollapsed) ||
            isCollapsedAfterComma ||
            isStandaloneCurrency;

        const candidate = isFullReplace
            ? pasted
            : `${previousValue.slice(0, start)}${pasted}${previousValue.slice(end)}`;

        const formatted = formatInitialCurrency(candidate);
        if (!formatted) return;

        const nextCaret = isFullReplace
            ? formatted.length
            : positionBeforeLastNDigits(formatted, onlyDigits(previousValue.slice(end)).length);

        const changed = formatted !== previousValue;
        input.value = formatted;
        setCaretSafe(input, nextCaret);

        if (changed) {
            input.dispatchEvent(new Event('change', { bubbles: true }));
        }
    }

    function bindMasks(root) {
        const inputs = (root || document).querySelectorAll('input[data-mask]');
        inputs.forEach((input) => {
            if (input.dataset.maskBound === 'true') return;
            input.dataset.maskBound = 'true';

            if (input.value) {
                applyMask(input, true);
            }

            if (input.dataset.mask === 'currency') {
                input.addEventListener('paste', (event) => {
                    handleCurrencyPaste(input, event);
                });
            }

            input.addEventListener('input', () => {
                applyMask(input, false);
            });

            input.addEventListener('blur', () => {
                applyMask(input, input.dataset.mask === 'currency');
            });
        });
    }

    window.DjangiotaMasks = {
        formatCpfCnpj,
        formatPhoneBr,
        formatCurrencyCents,
        formatInitialCurrency,
        bindMasks,
    };

    document.addEventListener('DOMContentLoaded', () => bindMasks(document));
    document.addEventListener('htmx:afterSwap', (event) => bindMasks(event.target));
})();
