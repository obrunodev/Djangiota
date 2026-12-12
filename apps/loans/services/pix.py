import base64
import io
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import segno
from django.core.exceptions import ValidationError
from django.core.validators import EmailValidator
from django.utils import timezone

from apps.customers.validators import (
    format_cpf_cnpj,
    format_phone_br,
    is_valid_cnpj,
    is_valid_cpf,
    normalize_digits,
)

PIX_GUI = 'br.gov.bcb.pix'

PIX_KEY_CPF = 'cpf'
PIX_KEY_CNPJ = 'cnpj'
PIX_KEY_EMAIL = 'email'
PIX_KEY_PHONE = 'phone'
PIX_KEY_EVP = 'evp'

PIX_KEY_TYPE_CHOICES = [
    (PIX_KEY_CPF, 'CPF'),
    (PIX_KEY_CNPJ, 'CNPJ'),
    (PIX_KEY_EMAIL, 'E-mail'),
    (PIX_KEY_PHONE, 'Telefone (+55)'),
    (PIX_KEY_EVP, 'Chave Aleatória (EVP)'),
]

PIX_KEY_TYPE_LABELS = dict(PIX_KEY_TYPE_CHOICES)

UUID_EVP_RE = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
)
BACEN_ALLOWED_TEXT_RE = re.compile(r'[^A-Za-z0-9 .\-/]')
ALNUM_ONLY_RE = re.compile(r'[^A-Za-z0-9]')
MULTI_SPACE_RE = re.compile(r'\s+')
EMAIL_VALIDATOR = EmailValidator(
    message='Informe um endereço de e-mail válido para a chave PIX.',
    allowlist=[],
)

TWO_PLACES = Decimal('0.01')


def _strip_accents_ascii(text: str) -> str:
    normalized = unicodedata.normalize('NFKD', text or '')
    return normalized.encode('ascii', 'ignore').decode('ascii')


def sanitize_bacen_text(value: str, max_len: int, fallback: str = '') -> str:
    """Normaliza texto para ASCII maiúsculo sem acentos respeitando limites do BACEN."""
    ascii_text = _strip_accents_ascii(value)
    cleaned = BACEN_ALLOWED_TEXT_RE.sub(' ', ascii_text)
    cleaned = MULTI_SPACE_RE.sub(' ', cleaned).strip().upper()[:max_len].strip()
    if cleaned:
        return cleaned
    fb_ascii = _strip_accents_ascii(fallback)
    fb_cleaned = BACEN_ALLOWED_TEXT_RE.sub(' ', fb_ascii)
    return MULTI_SPACE_RE.sub(' ', fb_cleaned).strip().upper()[:max_len].strip()


def sanitize_txid(raw_txid: str) -> str:
    """Normaliza identificador TXID para [A-Za-z0-9] com até 25 caracteres (padrão BR Code)."""
    ascii_text = _strip_accents_ascii(raw_txid)
    alnum = ALNUM_ONLY_RE.sub('', ascii_text).upper()[:25]
    return alnum or '***'


def normalize_and_validate_pix_key(key_type: str, raw_key: str) -> str:
    """Valida e normaliza a chave PIX no formato oficial exigido pelo DICT/BACEN."""
    cleaned = (raw_key or '').strip()
    if not cleaned:
        return ''

    if key_type == PIX_KEY_CPF:
        digits = normalize_digits(cleaned)
        if not is_valid_cpf(digits):
            raise ValidationError('Chave PIX CPF inválida. Informe 11 dígitos válidos.')
        return digits

    if key_type == PIX_KEY_CNPJ:
        digits = normalize_digits(cleaned)
        if not is_valid_cnpj(digits):
            raise ValidationError('Chave PIX CNPJ inválida. Informe 14 dígitos válidos.')
        return digits

    if key_type == PIX_KEY_EMAIL:
        email = cleaned.lower()
        if len(email) > 77:
            raise ValidationError('A chave PIX de e-mail deve ter no máximo 77 caracteres.')
        try:
            email.encode('ascii')
        except UnicodeEncodeError as exc:
            raise ValidationError(
                'A chave PIX de e-mail deve conter apenas caracteres ASCII.'
            ) from exc
        EMAIL_VALIDATOR(email)
        return email

    if key_type == PIX_KEY_PHONE:
        digits = normalize_digits(cleaned)
        if cleaned.startswith('+'):
            if not (10 <= len(digits) <= 14) or digits.startswith('0'):
                raise ValidationError(
                    'Telefone PIX inválido. Use formato internacional (ex.: +5511999998888).'
                )
            if digits.startswith('55'):
                if len(digits) not in (12, 13):
                    raise ValidationError(
                        'Telefone brasileiro inválido. Informe DDD + número (ex.: +5511999998888).'
                    )
                if int(digits[2:4]) < 11:
                    raise ValidationError('DDD inválido para a chave PIX de telefone.')
            return f'+{digits}'

        if len(digits) in (10, 11):
            digits = f'55{digits}'
        if not (digits.startswith('55') and len(digits) in (12, 13)):
            raise ValidationError(
                'Telefone PIX inválido. Informe DDD + número (ex.: (11) 99999-8888).'
            )
        ddd = int(digits[2:4])
        if ddd < 11:
            raise ValidationError('DDD inválido para a chave PIX de telefone.')
        return f'+{digits}'

    if key_type == PIX_KEY_EVP:
        evp = cleaned.lower()
        if not UUID_EVP_RE.match(evp):
            raise ValidationError(
                'Chave aleatória (EVP) inválida. Use o formato UUID '
                '(ex.: 123e4567-e89b-12d3-a456-426614174000).'
            )
        return evp

    raise ValidationError('Selecione um tipo válido para a chave PIX.')


def format_pix_key_display(key_type: str, key: str) -> str:
    """Formata a chave PIX para leitura confortável na interface sem alterar o payload EMV."""
    if not key:
        return ''
    if key_type in (PIX_KEY_CPF, PIX_KEY_CNPJ):
        return format_cpf_cnpj(key)
    if key_type == PIX_KEY_PHONE:
        digits = normalize_digits(key)
        if digits.startswith('55') and len(digits) in (12, 13):
            return format_phone_br(key)
        return key
    return key


def _tlv(tag: str, value: str) -> str:
    encoded = value.encode('utf-8')
    if len(encoded) > 99:
        raise ValueError(f'Campo EMV {tag} excede o limite de 99 bytes ({len(encoded)}).')
    return f'{tag}{len(encoded):02d}{value}'


def crc16_ccitt(payload: str) -> str:
    """Calcula CRC16-CCITT (FALSE: poly 0x1021, init 0xFFFF) conforme padrão EMVCo/BACEN."""
    crc = 0xFFFF
    for byte in payload.encode('utf-8'):
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return f'{crc:04X}'


def verify_crc16(payload: str) -> bool:
    """Valida a integridade CRC16-CCITT de um payload PIX Copia e Cola."""
    if not payload or len(payload) < 12 or payload[-8:-4] != '6304':
        return False
    expected = crc16_ccitt(payload[:-4])
    return payload[-4:].upper() == expected


def build_pix_brcode(
    *,
    pix_key: str,
    beneficiary_name: str,
    city: str,
    amount: Decimal | None = None,
    txid: str = '***',
) -> str:
    """Gera payload BR Code / EMV estático oficial do Banco Central (PIX Copia e Cola)."""
    raw_key = pix_key or ''
    if any(ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in raw_key):
        raise ValueError(
            'A chave PIX não pode conter caracteres de controle ou fora da tabela ASCII.'
        )
    clean_key = raw_key.strip()
    if not clean_key:
        raise ValueError('A chave PIX é obrigatória para gerar o BR Code.')
    if any(ord(ch) <= 0x20 for ch in clean_key):
        raise ValueError('A chave PIX não pode conter espaços internos.')
    if len(clean_key) > 77:
        raise ValueError('A chave PIX excede o limite de 77 caracteres do padrão BACEN.')

    merchant_name = sanitize_bacen_text(beneficiary_name, max_len=25, fallback='RECEBEDOR')
    merchant_city = sanitize_bacen_text(city, max_len=15, fallback='BRASIL')
    clean_txid = sanitize_txid(txid)

    merchant_account = _tlv('00', PIX_GUI) + _tlv('01', clean_key)

    parts = [
        _tlv('00', '01'),  # Payload Format Indicator
        _tlv('26', merchant_account),  # Merchant Account Information (PIX)
        _tlv('52', '0000'),  # Merchant Category Code
        _tlv('53', '986'),  # Transaction Currency (BRL = 986)
    ]

    if amount is not None:
        if not isinstance(amount, Decimal):
            try:
                amount = Decimal(str(amount))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise ValueError('Valor inválido para cobrança PIX.') from exc
        if not amount.is_finite():
            raise ValueError('Valor inválido para cobrança PIX.')
        try:
            quantized = amount.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        except InvalidOperation as exc:
            raise ValueError('Valor da cobrança PIX excede a precisão suportada.') from exc
        if quantized < Decimal('0.00'):
            raise ValueError('O valor da cobrança PIX não pode ser negativo.')
        if quantized > Decimal('0.00'):
            amount_str = f'{quantized:.2f}'
            if len(amount_str) > 13:
                raise ValueError('Valor da cobrança PIX excede o limite EMV de 13 caracteres.')
            parts.append(_tlv('54', amount_str))

    parts.extend(
        [
            _tlv('58', 'BR'),  # Country Code
            _tlv('59', merchant_name),  # Merchant Name (<= 25 ASCII)
            _tlv('60', merchant_city),  # Merchant City (<= 15 ASCII)
            _tlv('62', _tlv('05', clean_txid)),  # Additional Data Field Template (TXID)
        ]
    )

    body_with_crc_header = ''.join(parts) + '6304'
    return body_with_crc_header + crc16_ccitt(body_with_crc_header)


def generate_qr_svg_data_uri(payload: str) -> str:
    """Renderiza QR Code SVG vetorial no servidor como data URI base64 (sem |safe)."""
    qr = segno.make(payload, error='m')
    buf = io.BytesIO()
    qr.save(
        buf,
        kind='svg',
        scale=1,
        border=2,
        dark='#0f172a',
        light='#ffffff',
        xmldecl=False,
        omitsize=True,
    )
    encoded = base64.b64encode(buf.getvalue()).decode('ascii')
    return f'data:image/svg+xml;base64,{encoded}'


@dataclass(frozen=True)
class PixCharge:
    payload: str
    qr_data_uri: str
    amount: Decimal
    txid: str
    key_raw: str
    key_display: str
    key_type: str
    key_type_label: str
    beneficiary_name: str
    city: str
    includes_estimated_fees: bool


class PixChargeService:
    """Constrói cobranças PIX EMV + QR Code SVG para Notas Promissórias em aberto."""

    @classmethod
    def for_payment(
        cls,
        payment,
        *,
        reference_date: date | None = None,
        include_qr: bool = True,
    ) -> PixCharge | None:
        if not payment.is_open:
            return None

        if getattr(payment.loan, 'status', None) not in ('active', 'overdue'):
            return None

        company = payment.loan.company
        if not company.has_pix_configured:
            return None

        ref_date = reference_date or timezone.localdate()
        amount = payment.estimated_total_to_pay(reference_date=ref_date)
        if amount <= Decimal('0.00'):
            return None

        includes_fees = payment.pending_suggested_fee(reference_date=ref_date) > Decimal('0.00')
        txid = sanitize_txid(payment.display_code)
        beneficiary = company.effective_pix_beneficiary
        city = company.effective_pix_city

        try:
            payload = build_pix_brcode(
                pix_key=company.pix_key,
                beneficiary_name=beneficiary,
                city=city,
                amount=amount,
                txid=txid,
            )
        except ValueError:
            return None

        qr_uri = generate_qr_svg_data_uri(payload) if include_qr else ''
        return PixCharge(
            payload=payload,
            qr_data_uri=qr_uri,
            amount=amount,
            txid=txid,
            key_raw=company.pix_key,
            key_display=company.formatted_pix_key,
            key_type=company.pix_key_type,
            key_type_label=company.get_pix_key_type_display() or 'Chave PIX',
            beneficiary_name=beneficiary,
            city=city,
            includes_estimated_fees=includes_fees,
        )
