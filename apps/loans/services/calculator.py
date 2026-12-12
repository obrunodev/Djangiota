import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, Overflow, localcontext

from django.db import transaction
from django.db.models.functions import Length
from django.utils import timezone

TWO_PLACES = Decimal('0.01')
MAX_CALCULATED_AMOUNT = Decimal('99999999.99')
VALID_INTEREST_TYPES = {
    'simple_monthly',
    'fixed_percent',
    'price',
    'sac',
    'compound_monthly',
}


@dataclass(frozen=True)
class InstallmentScheduleItem:
    number: int
    due_date: date
    amount: Decimal
    principal_part: Decimal = Decimal('0.00')
    interest_part: Decimal = Decimal('0.00')
    remaining_balance: Decimal = Decimal('0.00')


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
        if principal > MAX_CALCULATED_AMOUNT:
            raise ValueError('O valor emprestado excede o limite suportado pelo sistema.')
        if base_rate < Decimal('0.00'):
            raise ValueError('A taxa de juros não pode ser negativa.')
        if bonus_rate < Decimal('0.00'):
            raise ValueError('O desconto de bonificação não pode ser negativo.')
        if interest_type not in VALID_INTEREST_TYPES:
            raise ValueError('Modalidade de juros inválida.')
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

        if interest_type == 'price':
            schedule, total_interest, final_amount, base_installment = cls._build_price_schedule(
                principal=principal,
                monthly_rate_percent=effective_rate,
                due_dates=due_dates,
                loan_date=loan_date,
                frequency=installment_frequency,
            )
        elif interest_type == 'sac':
            schedule, total_interest, final_amount, base_installment = cls._build_sac_schedule(
                principal=principal,
                monthly_rate_percent=effective_rate,
                due_dates=due_dates,
                loan_date=loan_date,
                frequency=installment_frequency,
            )
        elif interest_type == 'compound_monthly':
            schedule, total_interest, final_amount, base_installment = (
                cls._build_compound_schedule(
                    principal=principal,
                    monthly_rate_percent=effective_rate,
                    due_dates=due_dates,
                    loan_date=loan_date,
                )
            )
        else:
            if interest_type == 'fixed_percent':
                raw_interest = principal * (effective_rate / Decimal('100'))
            else:
                # Juros simples mensal proporcional ao prazo total (base comercial 30 dias/mês)
                total_days = (final_due_date - loan_date).days
                months = Decimal(total_days) / Decimal('30')
                raw_interest = principal * (effective_rate / Decimal('100')) * months

            total_interest = raw_interest.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            final_amount = (principal + total_interest).quantize(
                TWO_PLACES, rounding=ROUND_HALF_UP
            )
            if final_amount > MAX_CALCULATED_AMOUNT:
                raise ValueError('O valor total calculado excede o limite suportado pelo sistema.')
            schedule, base_installment = cls._build_equal_schedule(
                principal=principal,
                final_amount=final_amount,
                due_dates=due_dates,
            )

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
    def _equivalent_period_rate(
        *,
        monthly_rate_percent: Decimal,
        frequency: str,
        num_installments: int,
        loan_date: date,
        first_payment_date: date,
    ) -> Decimal:
        """Converte taxa mensal (% a.m.) para taxa equivalente por período de pagamento."""
        if monthly_rate_percent <= Decimal('0.00'):
            return Decimal('0')
        try:
            with localcontext() as ctx:
                ctx.prec = 28
                r_month = monthly_rate_percent / Decimal('100')
                if num_installments == 1 or frequency == 'single':
                    days = max(0, (first_payment_date - loan_date).days)
                    if days == 0:
                        return Decimal('0')
                    exponent = Decimal(days) / Decimal('30')
                    rate = ((Decimal('1') + r_month) ** exponent) - Decimal('1')
                elif frequency == 'weekly':
                    exponent = Decimal('7') / Decimal('30')
                    rate = ((Decimal('1') + r_month) ** exponent) - Decimal('1')
                elif frequency == 'biweekly':
                    exponent = Decimal('15') / Decimal('30')
                    rate = ((Decimal('1') + r_month) ** exponent) - Decimal('1')
                else:
                    rate = r_month
                if not rate.is_finite() or rate > MAX_CALCULATED_AMOUNT:
                    raise ValueError(
                        'A combinação de taxa e prazo excede o limite de cálculo suportado.'
                    )
                return rate
        except (Overflow, InvalidOperation) as exc:
            raise ValueError(
                'A combinação de taxa e prazo excede o limite de cálculo suportado.'
            ) from exc

    @staticmethod
    def _build_equal_schedule(
        *,
        principal: Decimal,
        final_amount: Decimal,
        due_dates: list[date],
    ) -> tuple[list[InstallmentScheduleItem], Decimal]:
        installments = len(due_dates)
        base_installment = (final_amount / Decimal(installments)).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        base_principal = (principal / Decimal(installments)).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )

        schedule: list[InstallmentScheduleItem] = []
        balance = principal
        remaining_interest = (final_amount - principal).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        for idx, due in enumerate(due_dates, start=1):
            if idx < installments:
                remaining_total = (balance + remaining_interest).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                )
                item_amount = min(base_installment, remaining_total)
                min_principal = max(Decimal('0.00'), item_amount - remaining_interest)
                max_principal = min(balance, item_amount)
                principal_part = min(max(base_principal, min_principal), max_principal).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                )
                interest_part = (item_amount - principal_part).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                )
                balance = (balance - principal_part).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                remaining_interest = (remaining_interest - interest_part).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                )
            else:
                principal_part = balance
                interest_part = remaining_interest
                item_amount = (principal_part + interest_part).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                )
                balance = Decimal('0.00')
                remaining_interest = Decimal('0.00')

            schedule.append(
                InstallmentScheduleItem(
                    number=idx,
                    due_date=due,
                    amount=item_amount,
                    principal_part=principal_part,
                    interest_part=interest_part,
                    remaining_balance=balance,
                )
            )
        return schedule, base_installment

    @classmethod
    def _build_price_schedule(
        cls,
        *,
        principal: Decimal,
        monthly_rate_percent: Decimal,
        due_dates: list[date],
        loan_date: date,
        frequency: str,
    ) -> tuple[list[InstallmentScheduleItem], Decimal, Decimal, Decimal]:
        installments = len(due_dates)
        period_rate = cls._equivalent_period_rate(
            monthly_rate_percent=monthly_rate_percent,
            frequency=frequency,
            num_installments=installments,
            loan_date=loan_date,
            first_payment_date=due_dates[0],
        )

        if period_rate <= Decimal('0'):
            schedule, base_inst = cls._build_equal_schedule(
                principal=principal,
                final_amount=principal,
                due_dates=due_dates,
            )
            return schedule, Decimal('0.00'), principal, base_inst

        try:
            with localcontext() as ctx:
                ctx.prec = 28
                factor = (Decimal('1') + period_rate) ** installments
                raw_pmt = principal * (period_rate * factor) / (factor - Decimal('1'))
                pmt_base = raw_pmt.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        except (Overflow, InvalidOperation, ZeroDivisionError) as exc:
            raise ValueError(
                'A combinação de taxa e prazo na Tabela Price excede o limite de cálculo.'
            ) from exc

        schedule: list[InstallmentScheduleItem] = []
        balance = principal
        total_interest = Decimal('0.00')
        final_amount = Decimal('0.00')

        for idx, due in enumerate(due_dates, start=1):
            try:
                raw_interest = balance * period_rate
                if not raw_interest.is_finite() or raw_interest > MAX_CALCULATED_AMOUNT:
                    raise ValueError(
                        'O valor total calculado na Tabela Price excede o limite suportado.'
                    )
                interest_part = raw_interest.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            except (Overflow, InvalidOperation) as exc:
                raise ValueError(
                    'A combinação de taxa e prazo na Tabela Price excede o limite de cálculo.'
                ) from exc
            if idx < installments:
                principal_part = (pmt_base - interest_part).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                )
                if principal_part < Decimal('0.00'):
                    principal_part = Decimal('0.00')
                    item_amount = interest_part
                elif principal_part > balance:
                    principal_part = balance
                    item_amount = (principal_part + interest_part).quantize(
                        TWO_PLACES, rounding=ROUND_HALF_UP
                    )
                else:
                    item_amount = pmt_base
                balance = (balance - principal_part).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            else:
                principal_part = balance
                item_amount = (principal_part + interest_part).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                )
                balance = Decimal('0.00')

            total_interest += interest_part
            final_amount += item_amount
            schedule.append(
                InstallmentScheduleItem(
                    number=idx,
                    due_date=due,
                    amount=item_amount,
                    principal_part=principal_part,
                    interest_part=interest_part,
                    remaining_balance=balance,
                )
            )

        total_interest = total_interest.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        final_amount = final_amount.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        if final_amount > MAX_CALCULATED_AMOUNT:
            raise ValueError('O valor total calculado na Tabela Price excede o limite suportado.')
        return schedule, total_interest, final_amount, schedule[0].amount

    @classmethod
    def _build_sac_schedule(
        cls,
        *,
        principal: Decimal,
        monthly_rate_percent: Decimal,
        due_dates: list[date],
        loan_date: date,
        frequency: str,
    ) -> tuple[list[InstallmentScheduleItem], Decimal, Decimal, Decimal]:
        installments = len(due_dates)
        period_rate = cls._equivalent_period_rate(
            monthly_rate_percent=monthly_rate_percent,
            frequency=frequency,
            num_installments=installments,
            loan_date=loan_date,
            first_payment_date=due_dates[0],
        )

        base_amort = (principal / Decimal(installments)).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        schedule: list[InstallmentScheduleItem] = []
        balance = principal
        total_interest = Decimal('0.00')
        final_amount = Decimal('0.00')

        for idx, due in enumerate(due_dates, start=1):
            try:
                raw_interest = balance * period_rate
                if not raw_interest.is_finite() or raw_interest > MAX_CALCULATED_AMOUNT:
                    raise ValueError(
                        'O valor total calculado no sistema SAC excede o limite suportado.'
                    )
                interest_part = raw_interest.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            except (Overflow, InvalidOperation) as exc:
                raise ValueError(
                    'A combinação de taxa e prazo no sistema SAC excede o limite de cálculo.'
                ) from exc
            if idx < installments:
                principal_part = min(balance, base_amort)
                balance = (balance - principal_part).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            else:
                principal_part = balance
                balance = Decimal('0.00')
            item_amount = (principal_part + interest_part).quantize(
                TWO_PLACES, rounding=ROUND_HALF_UP
            )
            total_interest += interest_part
            final_amount += item_amount
            schedule.append(
                InstallmentScheduleItem(
                    number=idx,
                    due_date=due,
                    amount=item_amount,
                    principal_part=principal_part,
                    interest_part=interest_part,
                    remaining_balance=balance,
                )
            )

        total_interest = total_interest.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        final_amount = final_amount.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        if final_amount > MAX_CALCULATED_AMOUNT:
            raise ValueError('O valor total calculado no sistema SAC excede o limite suportado.')
        return schedule, total_interest, final_amount, schedule[0].amount

    @classmethod
    def _build_compound_schedule(
        cls,
        *,
        principal: Decimal,
        monthly_rate_percent: Decimal,
        due_dates: list[date],
        loan_date: date,
    ) -> tuple[list[InstallmentScheduleItem], Decimal, Decimal, Decimal]:
        final_due_date = due_dates[-1]
        total_days = max(0, (final_due_date - loan_date).days)
        months = Decimal(total_days) / Decimal('30')

        try:
            with localcontext() as ctx:
                ctx.prec = 28
                if monthly_rate_percent <= Decimal('0.00') or months <= Decimal('0'):
                    raw_final = principal
                else:
                    r_month = monthly_rate_percent / Decimal('100')
                    raw_final = principal * ((Decimal('1') + r_month) ** months)
                if not raw_final.is_finite() or raw_final > MAX_CALCULATED_AMOUNT:
                    raise ValueError(
                        'Os juros compostos calculados excedem o valor máximo suportado.'
                    )
                final_amount = raw_final.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        except (Overflow, InvalidOperation) as exc:
            raise ValueError(
                'Os juros compostos calculados excedem o valor máximo suportado.'
            ) from exc

        total_interest = (final_amount - principal).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        schedule, base_installment = cls._build_equal_schedule(
            principal=principal,
            final_amount=final_amount,
            due_dates=due_dates,
        )
        return schedule, total_interest, final_amount, base_installment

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
