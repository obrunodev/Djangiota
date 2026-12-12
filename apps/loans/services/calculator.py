import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models.functions import Length
from django.utils import timezone

TWO_PLACES = Decimal('0.01')


@dataclass(frozen=True)
class InstallmentScheduleItem:
    number: int
    due_date: date
    amount: Decimal


@dataclass(frozen=True)
class CalculationResult:
    principal: Decimal
    base_interest_rate: Decimal
    bonus_discount_rate: Decimal
    effective_interest_rate: Decimal
    interest_type: str
    installment_frequency: str
    num_installments: int
    loan_date: date
    first_payment_date: date
    due_date: date
    total_interest: Decimal
    final_amount: Decimal
    installment_amount: Decimal
    schedule: list[InstallmentScheduleItem]


def add_months(base_date: date, months: int) -> date:
    month_index = (base_date.month - 1) + months
    year = base_date.year + month_index // 12
    month = (month_index % 12) + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(base_date.day, last_day))


def format_promissory_code(
    bordero_code: str, installment_number: int, total_installments: int
) -> str:
    suffix = bordero_code[4:] if bordero_code.startswith('BRD-') else bordero_code
    return f'NP-{suffix}-{installment_number:02d}/{total_installments:02d}'


def generate_bordero_code(company, reference_date: date | None = None) -> str:
    from apps.loans.models import Loan
    from apps.users.models import Company

    ref = reference_date or timezone.localdate()
    prefix = f'BRD-{ref.year}-'
    numeric_pattern = rf'^{re.escape(prefix)}[0-9]+$'

    with transaction.atomic():
        # Serializa a emissão sequencial de códigos por empresa sem bloquear FKs (FOR NO KEY UPDATE)
        Company.objects.select_for_update(no_key=True).filter(pk=company.pk).values_list(
            'pk', flat=True
        ).first()
        last_code = (
            Loan.objects.filter(
                company=company,
                code__startswith=prefix,
                code__regex=numeric_pattern,
            )
            .annotate(code_len=Length('code'))
            .order_by('-code_len', '-code')
            .values_list('code', flat=True)
            .first()
        )
        max_seq = int(last_code.removeprefix(prefix)) if last_code else 0
        return f'{prefix}{max_seq + 1:04d}'


def generate_receipt_code(company, reference_date: date | None = None) -> str:
    """Gera código sequencial O(1) de recibo por empresa/ano (REC-YYYY-NNNNNN)."""
    from apps.loans.models import PaymentTransaction
    from apps.users.models import Company

    ref = reference_date or timezone.localdate()
    prefix = f'REC-{ref.year}-'
    numeric_pattern = rf'^{re.escape(prefix)}[0-9]+$'

    with transaction.atomic():
        Company.objects.select_for_update(no_key=True).filter(pk=company.pk).values_list(
            'pk', flat=True
        ).first()
        last_code = (
            PaymentTransaction.objects.filter(
                company=company,
                receipt_code__startswith=prefix,
                receipt_code__regex=numeric_pattern,
            )
            .annotate(code_len=Length('receipt_code'))
            .order_by('-code_len', '-receipt_code')
            .values_list('receipt_code', flat=True)
            .first()
        )
        max_seq = int(last_code.removeprefix(prefix)) if last_code else 0
        return f'{prefix}{max_seq + 1:06d}'


class BorderoCalculatorService:
    """Motor financeiro determinístico para simulação e emissão de Borderôs e Promissórias."""

    @classmethod
    def calculate(
        cls,
        *,
        amount_borrowed: Decimal,
        base_interest_rate: Decimal,
        num_installments: int,
        loan_date: date,
        first_payment_date: date,
        interest_type: str = 'simple_monthly',
        installment_frequency: str = 'monthly',
        bonus_discount_rate: Decimal = Decimal('0.00'),
    ) -> CalculationResult:
        principal = Decimal(str(amount_borrowed)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        base_rate = Decimal(str(base_interest_rate)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        bonus_rate = Decimal(str(bonus_discount_rate)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        if principal <= Decimal('0.00'):
            raise ValueError('O valor emprestado deve ser maior que zero.')
        if base_rate < Decimal('0.00'):
            raise ValueError('A taxa de juros não pode ser negativa.')
        if bonus_rate < Decimal('0.00'):
            raise ValueError('O desconto de bonificação não pode ser negativo.')
        if first_payment_date < loan_date:
            raise ValueError(
                'A data do primeiro vencimento não pode ser anterior à data do empréstimo.'
            )

        if installment_frequency == 'single':
            installments = 1
        else:
            installments = int(num_installments)
            if installments < 1:
                raise ValueError('O número de parcelas deve ser pelo menos 1.')
            if installments > 120:
                raise ValueError(
                    'O número máximo permitido é de 120 notas promissórias por borderô.'
                )

        due_dates = cls._generate_due_dates(
            first_payment_date=first_payment_date,
            num_installments=installments,
            frequency=installment_frequency,
        )
        final_due_date = due_dates[-1]

        effective_rate = max(Decimal('0.00'), base_rate - bonus_rate).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )

        if interest_type == 'fixed_percent':
            raw_interest = principal * (effective_rate / Decimal('100'))
        else:
            # Juros simples mensal proporcional ao prazo total (base comercial 30 dias/mês)
            total_days = (final_due_date - loan_date).days
            months = Decimal(total_days) / Decimal('30')
            raw_interest = principal * (effective_rate / Decimal('100')) * months

        total_interest = raw_interest.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        final_amount = (principal + total_interest).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        base_installment = (final_amount / Decimal(installments)).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )

        schedule: list[InstallmentScheduleItem] = []
        accumulated = Decimal('0.00')
        for idx, due in enumerate(due_dates, start=1):
            if idx < installments:
                item_amount = base_installment
                accumulated += item_amount
            else:
                # Absorve diferença de arredondamento na última promissória
                item_amount = (final_amount - accumulated).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                )
            schedule.append(InstallmentScheduleItem(number=idx, due_date=due, amount=item_amount))

        return CalculationResult(
            principal=principal,
            base_interest_rate=base_rate,
            bonus_discount_rate=bonus_rate,
            effective_interest_rate=effective_rate,
            interest_type=interest_type,
            installment_frequency=installment_frequency,
            num_installments=installments,
            loan_date=loan_date,
            first_payment_date=first_payment_date,
            due_date=final_due_date,
            total_interest=total_interest,
            final_amount=final_amount,
            installment_amount=base_installment,
            schedule=schedule,
        )

    @staticmethod
    def _generate_due_dates(
        *,
        first_payment_date: date,
        num_installments: int,
        frequency: str,
    ) -> list[date]:
        if frequency == 'single' or num_installments == 1:
            return [first_payment_date]
        if frequency == 'weekly':
            return [first_payment_date + timedelta(days=7 * i) for i in range(num_installments)]
        if frequency == 'biweekly':
            return [first_payment_date + timedelta(days=15 * i) for i in range(num_installments)]
        # Padrão: mensal preservando dia do mês
        return [add_months(first_payment_date, i) for i in range(num_installments)]
