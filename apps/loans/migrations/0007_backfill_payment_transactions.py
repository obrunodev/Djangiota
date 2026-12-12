import re
import secrets
from decimal import Decimal

from django.db import migrations
from django.db.models import Exists, OuterRef


def backfill_payment_transactions(apps, schema_editor):
    LoanPayment = apps.get_model('loans', 'LoanPayment')
    PaymentTransaction = apps.get_model('loans', 'PaymentTransaction')

    # Inicializa sequenciais existentes por (company_id, year) para manter idempotência
    seq_by_company_year: dict[tuple[int, int], int] = {}
    code_re = re.compile(r'^REC-(\d{4})-(\d+)$')
    for company_id, code in PaymentTransaction.objects.exclude(receipt_code='').values_list(
        'company_id', 'receipt_code'
    ):
        match = code_re.match(code or '')
        if match:
            key = (company_id, int(match.group(1)))
            seq_by_company_year[key] = max(seq_by_company_year.get(key, 0), int(match.group(2)))

    has_tx = Exists(PaymentTransaction.objects.filter(payment_id=OuterRef('pk')))
    legacy_payments = (
        LoanPayment.objects.select_related('loan')
        .filter(
            paid_amount__isnull=False,
            paid_amount__gt=Decimal('0.00'),
        )
        .filter(~has_tx)
        .order_by('paid_date', 'due_date', 'id')
    )

    to_create = []
    for payment in legacy_payments:
        paid_at = payment.paid_date or payment.due_date
        company_id = payment.loan.company_id
        key = (company_id, paid_at.year)
        next_seq = seq_by_company_year.get(key, 0) + 1
        seq_by_company_year[key] = next_seq

        to_create.append(
            PaymentTransaction(
                payment_id=payment.pk,
                company_id=company_id,
                amount=payment.paid_amount,
                late_fee_part=payment.late_fee_amount or Decimal('0.00'),
                discount_part=payment.discount_amount or Decimal('0.00'),
                paid_at=paid_at,
                payment_method=payment.payment_method or 'pix',
                receipt_code=f'REC-{paid_at.year}-{next_seq:06d}',
                public_token=secrets.token_urlsafe(24),
                notes=payment.notes or '',
            )
        )

    if to_create:
        PaymentTransaction.objects.bulk_create(to_create, batch_size=1000)


def reverse_backfill_payment_transactions(apps, schema_editor):
    # Não apaga transações reais no rollback; schema migration 0006 já remove a tabela se revertida.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('loans', '0006_payment_transaction_ledger'),
    ]

    operations = [
        migrations.RunPython(
            backfill_payment_transactions,
            reverse_backfill_payment_transactions,
        ),
    ]
