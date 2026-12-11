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
        const str = String(raw || '').trim();
        if (!str) return '';
        if (str.includes(',')) {
            const normalized = str.replace(/[^\d,]/g, '');
            const [i, d = '00'] = normalized.split(',');
            const intClean = String(parseInt(i || '0', 10));
            const decClean = d.padEnd(2, '0').slice(0, 2);
            return `${intClean.replace(/\B(?=(\d{3})+(?!\d))/g, '.')},${decClean}`;
        }
        const num = Number(str.replace(/[^\d.]/g, ''));
        if (Number.isNaN(num)) return formatCurrencyCents(str);
        const [intPart, decPart] = num.toFixed(2).split('.');
        return `${intPart.replace(/\B(?=(\d{3})+(?!\d))/g, '.')},${decPart}`;
    }

    function applyMask(input, isInitial = false) {
        const maskType = input.dataset.mask;
        if (!maskType) return;

        let formatted = input.value;
        if (maskType === 'cpf-cnpj') {
            formatted = formatCpfCnpj(input.value);
        } else if (maskType === 'phone') {
            formatted = formatPhoneBr(input.value);
        } else if (maskType === 'currency') {
            formatted = isInitial
                ? formatInitialCurrency(input.value)
                : formatCurrencyCents(input.value);
        }

        if (input.value !== formatted) {
            input.value = formatted;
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

            input.addEventListener('input', () => {
                applyMask(input, false);
            });

            input.addEventListener('blur', () => {
                applyMask(input, input.dataset.mask === 'currency');
            });
        });
    }

    document.addEventListener('DOMContentLoaded', () => bindMasks(document));
    document.addEventListener('htmx:afterSwap', (event) => bindMasks(event.target));
})();
