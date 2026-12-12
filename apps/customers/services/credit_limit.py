from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from django.core.exceptions import ValidationError
from django.db.models import Sum

from apps.customers.models import BonusTierRule, Debtor

TWO_PLACES = Decimal('0.01')


def _fmt_brl(value: Decimal) -> str:
    amount = (value or Decimal('0.00')).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    formatted = f'{amount:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')
    return f'R$ {formatted}'


@dataclass(frozen=True)
class CreditExposureEvaluation:
    effective_limit: Decimal | None
    limit_source: str  # 'individual' | 'tier' | 'none'
    limit_source_label: str
    individual_limit: Decimal | None
    suggested_tier_limit: Decimal | None
    suggested_tier_label: str
    current_exposure: Decimal
    proposed_amount: Decimal
    projected_exposure: Decimal
    available_credit: Decimal | None
    exceeded_amount: Decimal
    utilization_percent: int
    projected_percent: int
    is_exceeded: bool
    is_warning: bool


_UNSET = object()


class CreditLimitService:
    """Avalia exposição em aberto e limite de crédito (individual ou sugerido por faixa)."""

    @classmethod
    def get_current_exposure(
        cls,
        company,
        debtor: Debtor,
        *,
        exclude_loan_id: int | None = None,
    ) -> Decimal:
        from apps.loans.models import LoanPayment, LoanPaymentQuerySet

        qs = LoanPayment.objects.filter(
            loan__company=company,
            loan__debtor=debtor,
        ).open_for_active_loans()
        if exclude_loan_id is not None:
            qs = qs.exclude(loan_id=exclude_loan_id)
        total = qs.aggregate(total=Sum(LoanPaymentQuerySet.remaining_amount_expression()))['total']
        return (total or Decimal('0.00')).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

    @classmethod
    def get_suggested_tier_limit(cls, company, debtor: Debtor) -> tuple[Decimal | None, str]:
        matching_rule = (
            BonusTierRule.objects.filter(
                policy__company=company,
                is_active=True,
                suggested_credit_limit__isnull=False,
                min_score__lte=debtor.trust_score,
            )
            .order_by('-min_score', 'id')
            .first()
        )
        if matching_rule is None:
            return None, ''
        return (
            matching_rule.suggested_credit_limit.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
            matching_rule.label,
        )

    @classmethod
    def evaluate(
        cls,
        company,
        debtor: Debtor | None,
        proposed_amount: Decimal = Decimal('0.00'),
        *,
        current_exposure: Decimal | None = None,
        suggested_tier_limit=_UNSET,
        suggested_tier_label: str = '',
        exclude_loan_id: int | None = None,
    ) -> CreditExposureEvaluation | None:
        if debtor is None:
            return None

        exposure = (
            Decimal(str(current_exposure)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            if current_exposure is not None
            else cls.get_current_exposure(company, debtor, exclude_loan_id=exclude_loan_id)
        )
        proposed = max(
            Decimal('0.00'),
            Decimal(str(proposed_amount or '0')).quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        )
        projected = (exposure + proposed).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        individual = (
            debtor.credit_limit.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            if debtor.credit_limit is not None
            else None
        )
        if suggested_tier_limit is not _UNSET:
            suggested_limit = (
                Decimal(str(suggested_tier_limit)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                if suggested_tier_limit is not None
                else None
            )
            suggested_label = suggested_tier_label or ''
        elif individual is None:
            suggested_limit, suggested_label = cls.get_suggested_tier_limit(company, debtor)
        else:
            suggested_limit, suggested_label = None, ''

        if individual is not None:
            effective_limit = individual
            limit_source = 'individual'
            limit_source_label = 'Limite individual'
        elif suggested_limit is not None:
            effective_limit = suggested_limit
            limit_source = 'tier'
            limit_source_label = f'Sugerido ({suggested_label})'
        else:
            effective_limit = None
            limit_source = 'none'
            limit_source_label = 'Sem limite definido'

        if effective_limit is None:
            return CreditExposureEvaluation(
                effective_limit=None,
                limit_source=limit_source,
                limit_source_label=limit_source_label,
                individual_limit=None,
                suggested_tier_limit=None,
                suggested_tier_label='',
                current_exposure=exposure,
                proposed_amount=proposed,
                projected_exposure=projected,
                available_credit=None,
                exceeded_amount=Decimal('0.00'),
                utilization_percent=0,
                projected_percent=0,
                is_exceeded=False,
                is_warning=False,
            )

        available = max(Decimal('0.00'), effective_limit - exposure).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        exceeded = max(Decimal('0.00'), projected - effective_limit).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        if effective_limit > Decimal('0.00'):
            util_pct = int(
                min(
                    Decimal('999'),
                    (exposure / effective_limit * Decimal('100')).quantize(
                        Decimal('1'), rounding=ROUND_HALF_UP
                    ),
                )
            )
            proj_pct = int(
                min(
                    Decimal('999'),
                    (projected / effective_limit * Decimal('100')).quantize(
                        Decimal('1'), rounding=ROUND_HALF_UP
                    ),
                )
            )
        else:
            util_pct = 100 if exposure > Decimal('0.00') else 0
            proj_pct = 100 if projected > Decimal('0.00') else 0

        is_exceeded = projected > effective_limit
        is_warning = is_exceeded or util_pct >= 80 or proj_pct >= 80

        return CreditExposureEvaluation(
            effective_limit=effective_limit,
            limit_source=limit_source,
            limit_source_label=limit_source_label,
            individual_limit=individual,
            suggested_tier_limit=suggested_limit,
            suggested_tier_label=suggested_label,
            current_exposure=exposure,
            proposed_amount=proposed,
            projected_exposure=projected,
            available_credit=available,
            exceeded_amount=exceeded,
            utilization_percent=util_pct,
            projected_percent=proj_pct,
            is_exceeded=is_exceeded,
            is_warning=is_warning,
        )

    @classmethod
    def validate_credit_limit(
        cls,
        company,
        debtor: Debtor,
        proposed_amount: Decimal,
        *,
        allow_override: bool = False,
        exclude_loan_id: int | None = None,
    ) -> CreditExposureEvaluation:
        evaluation = cls.evaluate(
            company,
            debtor,
            proposed_amount=proposed_amount,
            exclude_loan_id=exclude_loan_id,
        )
        if evaluation is not None and evaluation.is_exceeded and not allow_override:
            raise ValidationError(
                f'Limite de crédito excedido para "{debtor.name}": exposição projetada de '
                f'{_fmt_brl(evaluation.projected_exposure)} ultrapassa o limite '
                f'({evaluation.limit_source_label}) de {_fmt_brl(evaluation.effective_limit)} '
                f'(excedente de {_fmt_brl(evaluation.exceeded_amount)}). '
                'Ajuste o valor ou marque a autorização expressa acima do limite.'
            )
        return evaluation
