from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.utils import timezone

from apps.customers.models import CompanyBonusPolicy, Debtor

TWO_PLACES = Decimal('0.01')


@dataclass(frozen=True)
class BonusEvaluation:
    eligible: bool
    policy_enabled: bool
    rule_label: str
    base_rate: Decimal
    discount_rate: Decimal
    effective_rate: Decimal
    reason: str


class BonusPolicyService:
    """Avalia e aplica descontos de juros para bons pagantes segundo a política da empresa."""

    @classmethod
    def has_overdue_promissories(
        cls, company, debtor: Debtor, reference_date: date | None = None
    ) -> bool:
        from apps.loans.models import LoanPayment

        ref = reference_date or timezone.localdate()
        return (
            LoanPayment.objects.filter(loan__company=company, loan__debtor=debtor)
            .overdue(ref)
            .exists()
        )

    @classmethod
    def _get_existing_policy(cls, company) -> CompanyBonusPolicy | None:
        # Só reutiliza o cache reverso quando a empresa já veio com select_related('bonus_policy')
        if 'bonus_policy' in company._state.fields_cache:
            return company._state.fields_cache['bonus_policy']
        return CompanyBonusPolicy.objects.filter(company=company).first()

    @classmethod
    def evaluate_for_debtor(
        cls,
        company,
        debtor: Debtor | None,
        base_rate: Decimal,
        *,
        skip_bonus: bool = False,
        reference_date: date | None = None,
        has_overdue: bool | None = None,
    ) -> BonusEvaluation:
        rate = max(
            Decimal('0.00'),
            Decimal(str(base_rate)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        )
        policy = cls._get_existing_policy(company)

        if policy is None or not policy.is_enabled:
            return BonusEvaluation(
                eligible=False,
                policy_enabled=False,
                rule_label='',
                base_rate=rate,
                discount_rate=Decimal('0.00'),
                effective_rate=rate,
                reason='Bonificação para bons pagantes desativada nesta carteira.',
            )

        if debtor is None:
            return BonusEvaluation(
                eligible=False,
                policy_enabled=True,
                rule_label='',
                base_rate=rate,
                discount_rate=Decimal('0.00'),
                effective_rate=rate,
                reason='Selecione um cliente para verificar elegibilidade à bonificação.',
            )

        if skip_bonus:
            return BonusEvaluation(
                eligible=False,
                policy_enabled=True,
                rule_label='',
                base_rate=rate,
                discount_rate=Decimal('0.00'),
                effective_rate=rate,
                reason='Bonificação desmarcada manualmente pelo credor nesta operação.',
            )

        if policy.require_zero_overdue:
            debtor_has_overdue = (
                bool(has_overdue)
                if has_overdue is not None
                else cls.has_overdue_promissories(company, debtor, reference_date=reference_date)
            )
            if debtor_has_overdue:
                return BonusEvaluation(
                    eligible=False,
                    policy_enabled=True,
                    rule_label='',
                    base_rate=rate,
                    discount_rate=Decimal('0.00'),
                    effective_rate=rate,
                    reason='Cliente possui nota(s) promissória(s) em atraso — bônus suspenso.',
                )

        active_rules = list(
            policy.tier_rules.filter(is_active=True).order_by('-min_score', 'id')
        )
        matching_rule = next(
            (rule for rule in active_rules if rule.min_score <= debtor.trust_score),
            None,
        )
        if matching_rule is None:
            next_rule = active_rules[-1] if active_rules else None
            min_needed = f' (mínimo: {next_rule.min_score} pts)' if next_rule else ''
            return BonusEvaluation(
                eligible=False,
                policy_enabled=True,
                rule_label='',
                base_rate=rate,
                discount_rate=Decimal('0.00'),
                effective_rate=rate,
                reason=(
                    f'Score atual ({debtor.trust_score} pts) ainda não atinge faixa '
                    f'de bônus{min_needed}.'
                ),
            )

        if policy.discount_mode == CompanyBonusPolicy.MODE_RELATIVE_PERCENT:
            raw_discount = (rate * (matching_rule.discount_value / Decimal('100'))).quantize(
                TWO_PLACES, rounding=ROUND_HALF_UP
            )
        else:
            raw_discount = matching_rule.discount_value.quantize(
                TWO_PLACES, rounding=ROUND_HALF_UP
            )

        floor = policy.min_interest_rate_floor.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        if rate <= floor:
            return BonusEvaluation(
                eligible=False,
                policy_enabled=True,
                rule_label=matching_rule.label,
                base_rate=rate,
                discount_rate=Decimal('0.00'),
                effective_rate=rate,
                reason=f'Taxa base já está no piso mínimo permitido ({floor}%).',
            )

        effective_rate = max(floor, rate - raw_discount).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        applied_discount = max(Decimal('0.00'), rate - effective_rate).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )

        return BonusEvaluation(
            eligible=applied_discount > Decimal('0.00'),
            policy_enabled=True,
            rule_label=matching_rule.label,
            base_rate=rate,
            discount_rate=applied_discount,
            effective_rate=effective_rate,
            reason=f'Bônus {matching_rule.label} aplicado (-{applied_discount}%).',
        )
