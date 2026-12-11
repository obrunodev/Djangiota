import re
from urllib.parse import quote

from django.core.exceptions import ValidationError


def normalize_digits(value: str) -> str:
    return re.sub(r'\D', '', value or '')


def is_valid_cpf(digits: str) -> bool:
    if len(digits) != 11 or digits == digits[0] * 11:
        return False
    nums = [int(d) for d in digits]
    first_sum = sum(nums[i] * (10 - i) for i in range(9))
    first_check = (first_sum * 10) % 11
    first_check = 0 if first_check == 10 else first_check
    if nums[9] != first_check:
        return False

    second_sum = sum(nums[i] * (11 - i) for i in range(10))
    second_check = (second_sum * 10) % 11
    second_check = 0 if second_check == 10 else second_check
    return nums[10] == second_check


def is_valid_cnpj(digits: str) -> bool:
    if len(digits) != 14 or digits == digits[0] * 14:
        return False
    nums = [int(d) for d in digits]

    weights_1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    rem_1 = sum(nums[i] * weights_1[i] for i in range(12)) % 11
    check_1 = 0 if rem_1 < 2 else 11 - rem_1
    if nums[12] != check_1:
        return False

    weights_2 = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    rem_2 = sum(nums[i] * weights_2[i] for i in range(13)) % 11
    check_2 = 0 if rem_2 < 2 else 11 - rem_2
    return nums[13] == check_2


def validate_cpf_cnpj(value: str) -> None:
    digits = normalize_digits(value)
    if not digits:
        return
    if len(digits) == 11:
        if not is_valid_cpf(digits):
            raise ValidationError('CPF inválido. Verifique os dígitos informados.')
    elif len(digits) == 14:
        if not is_valid_cnpj(digits):
            raise ValidationError('CNPJ inválido. Verifique os dígitos informados.')
    else:
        raise ValidationError('Informe um CPF (11 dígitos) ou CNPJ (14 dígitos) válido.')


def format_cpf_cnpj(value: str) -> str:
    digits = normalize_digits(value)
    if len(digits) == 11:
        return f'{digits[:3]}.{digits[3:6]}.{digits[6:9]}-{digits[9:]}'
    if len(digits) == 14:
        return f'{digits[:2]}.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-{digits[12:]}'
    return value or ''


def mask_cpf_cnpj(value: str) -> str:
    """Mascara CPF/CNPJ para exibição pública (LGPD / privacidade)."""
    digits = normalize_digits(value)
    if len(digits) == 11:
        return f'***.{digits[3:6]}.{digits[6:9]}-**'
    if len(digits) == 14:
        return f'**.{digits[2:5]}.{digits[5:8]}/****-{digits[12:]}'
    return ''


def format_phone_br(value: str) -> str:
    digits = normalize_digits(value)
    if not digits:
        return ''
    if digits.startswith('55') and len(digits) in (12, 13):
        local = digits[2:]
        if len(local) == 11:
            return f'+55 ({local[:2]}) {local[2:7]}-{local[7:]}'
        return f'+55 ({local[:2]}) {local[2:6]}-{local[6:]}'
    if len(digits) == 11:
        return f'({digits[:2]}) {digits[2:7]}-{digits[7:]}'
    if len(digits) == 10:
        return f'({digits[:2]}) {digits[2:6]}-{digits[6:]}'
    return value.strip()


def build_whatsapp_url(phone: str, message: str = '') -> str:
    digits = normalize_digits(phone)
    if not digits:
        return ''
    if len(digits) in (10, 11) and not digits.startswith('55'):
        digits = f'55{digits}'
    base = f'https://wa.me/{digits}'
    if message:
        return f'{base}?text={quote(message)}'
    return base
