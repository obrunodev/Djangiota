from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django import template

register = template.Library()

TWO_PLACES = Decimal('0.01')
MAX_CURRENCY_ABS = Decimal('1e18')


def _safe_finite_decimal(dec: Decimal) -> Decimal:
    if not dec.is_finite() or abs(dec) > MAX_CURRENCY_ABS:
        return Decimal('0.00')
    return dec


def _to_decimal(value) -> Decimal:
    if value is None or value == '' or isinstance(value, bool):
        return Decimal('0.00')
    if isinstance(value, Decimal):
        return _safe_finite_decimal(value)
    if isinstance(value, (int, float)):
        try:
            return _safe_finite_decimal(Decimal(str(value)))
        except (InvalidOperation, ValueError):
            return Decimal('0.00')
    text = str(value).strip().replace('R$', '').replace('\xa0', '').replace(' ', '')
    if not text:
        return Decimal('0.00')
    if ',' in text:
        text = text.replace('.', '').replace(',', '.')
    try:
        dec = Decimal(text)
    except (InvalidOperation, TypeError, ValueError):
        return Decimal('0.00')
    return _safe_finite_decimal(dec)


def format_brl_number(value) -> str:
    try:
        amount = _to_decimal(value).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return '0,00'
    negative = amount < Decimal('0.00')
    abs_amount = abs(amount)
    formatted = f'{abs_amount:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')
    return f'-{formatted}' if negative else formatted


def format_brl(value) -> str:
    try:
        amount = _to_decimal(value).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return 'R$ 0,00'
    negative = amount < Decimal('0.00')
    abs_amount = abs(amount)
    formatted = f'{abs_amount:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')
    return f'-R$ {formatted}' if negative else f'R$ {formatted}'


def format_brl_compact(value) -> str:
    amount = _to_decimal(value)
    abs_amount = abs(amount)
    if abs_amount < Decimal('0.50'):
        return 'R$ 0'
    prefix = '-R$ ' if amount < Decimal('0') else 'R$ '
    try:
        if abs_amount < Decimal('1000'):
            whole = abs_amount.quantize(Decimal('1'), rounding=ROUND_HALF_UP)
            if whole < Decimal('1000'):
                return f'{prefix}{whole}'
            return f'{prefix}1k'
        if abs_amount < Decimal('1000000'):
            scaled = (abs_amount / Decimal('1000')).quantize(
                Decimal('0.1'), rounding=ROUND_HALF_UP
            )
            if scaled < Decimal('1000'):
                text = f'{scaled}'.replace('.', ',').removesuffix(',0')
                return f'{prefix}{text}k'
            return f'{prefix}1M'
        scaled = (abs_amount / Decimal('1000000')).quantize(
            Decimal('0.1'), rounding=ROUND_HALF_UP
        )
        text = f'{scaled}'.replace('.', ',').removesuffix(',0')
        return f'{prefix}{text}M'
    except InvalidOperation:
        return 'R$ 0'


@register.filter(name='brl')
def brl_filter(value) -> str:
    """Formata um valor numérico como moeda brasileira (ex.: R$ 12.500,00)."""
    return format_brl(value)


@register.filter(name='brl_number')
def brl_number_filter(value) -> str:
    """Formata um valor numérico no padrão brasileiro sem prefixo (ex.: 12.500,00)."""
    return format_brl_number(value)


@register.filter(name='brl_compact')
def brl_compact_filter(value) -> str:
    """Formata valores monetários compactos para eixos de gráficos (ex.: R$ 12,5k)."""
    return format_brl_compact(value)
