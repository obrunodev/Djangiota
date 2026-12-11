from datetime import date
from decimal import ROUND_HALF_UP, Decimal

_UNITS = (
    '',
    'um',
    'dois',
    'três',
    'quatro',
    'cinco',
    'seis',
    'sete',
    'oito',
    'nove',
)
_TEENS = (
    'dez',
    'onze',
    'doze',
    'treze',
    'quatorze',
    'quinze',
    'dezesseis',
    'dezessete',
    'dezoito',
    'dezenove',
)
_TENS = (
    '',
    'dez',
    'vinte',
    'trinta',
    'quarenta',
    'cinquenta',
    'sessenta',
    'setenta',
    'oitenta',
    'noventa',
)
_HUNDREDS = (
    '',
    'cento',
    'duzentos',
    'trezentos',
    'quatrocentos',
    'quinhentos',
    'seiscentos',
    'setecentos',
    'oitocentos',
    'novecentos',
)

_MONTHS_PT = {
    1: 'janeiro',
    2: 'fevereiro',
    3: 'março',
    4: 'abril',
    5: 'maio',
    6: 'junho',
    7: 'julho',
    8: 'agosto',
    9: 'setembro',
    10: 'outubro',
    11: 'novembro',
    12: 'dezembro',
}


def _triplet_to_words(n: int) -> str:
    if n == 0:
        return ''
    if n == 100:
        return 'cem'

    parts: list[str] = []
    hundreds = n // 100
    rem = n % 100
    if hundreds:
        parts.append(_HUNDREDS[hundreds])

    if 10 <= rem <= 19:
        parts.append(_TEENS[rem - 10])
    else:
        tens = rem // 10
        units = rem % 10
        if tens:
            parts.append(_TENS[tens])
        if units:
            parts.append(_UNITS[units])

    return ' e '.join(parts)


def integer_to_words_ptbr(n: int) -> str:
    if n == 0:
        return 'zero'
    if n < 0:
        return f'menos {integer_to_words_ptbr(abs(n))}'

    scales = [
        (1_000_000_000, 'bilhão', 'bilhões'),
        (1_000_000, 'milhão', 'milhões'),
        (1_000, 'mil', 'mil'),
        (1, '', ''),
    ]

    groups: list[tuple[int, str]] = []
    remaining = n
    for divisor, singular, plural in scales:
        chunk = remaining // divisor
        remaining %= divisor
        if chunk == 0:
            continue
        if divisor == 1_000 and chunk == 1:
            groups.append((chunk, 'mil'))
        elif divisor == 1:
            groups.append((chunk, _triplet_to_words(chunk)))
        else:
            unit_label = singular if chunk == 1 else plural
            groups.append((chunk, f'{_triplet_to_words(chunk)} {unit_label}'))

    if len(groups) == 1:
        return groups[0][1]

    last_chunk, last_text = groups[-1]
    prefix_texts = [text for _, text in groups[:-1]]
    joiner = ' e ' if (last_chunk < 100 or last_chunk % 100 == 0) else ' '
    return f"{', '.join(prefix_texts)}{joiner}{last_text}"


def currency_to_words_ptbr(value: Decimal | float | int | str) -> str:
    amount = Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if amount < 0:
        raise ValueError('Valor monetário não pode ser negativo.')

    total_cents = int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))
    reais = total_cents // 100
    centavos = total_cents % 100

    parts: list[str] = []
    if reais > 0:
        reais_words = integer_to_words_ptbr(reais)
        if reais == 1:
            currency_unit = 'real'
        elif reais % 1_000_000 == 0:
            currency_unit = 'de reais'
        else:
            currency_unit = 'reais'
        parts.append(f'{reais_words} {currency_unit}')

    if centavos > 0:
        centavos_words = integer_to_words_ptbr(centavos)
        cent_unit = 'centavo' if centavos == 1 else 'centavos'
        parts.append(f'{centavos_words} {cent_unit}')

    if not parts:
        return 'zero reais'
    return ' e '.join(parts)


def date_to_words_ptbr(dt: date) -> str:
    month_name = _MONTHS_PT[dt.month]
    return f'{dt.day} de {month_name} de {dt.year}'
