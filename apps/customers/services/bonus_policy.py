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


@dataclass(frozen=True)
class PortalGamificationTier:
    label: str
    min_score: int
    discount_display: str
    reached: bool


@dataclass(frozen=True)
class PortalGamificationSummary:
    trust_score: int
    trust_score_percent: int
    tier_label: str
    tier_variant: str
    current_rule_label: str
    current_discount_display: str
    next_rule_label: str
    next_rule_min_score: int | None
    next_discount_display: str
    points_to_next: int
    paused_by_overdue: bool
    headline: str
    tiers: tuple[PortalGamificationTier, ...]


def _format_discount_value(discount_value: Decimal, discount_mode: str) -> str:
    quantized = discount_value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    formatted = f'{quantized:f}'.rstrip('0').rstrip('.').replace('.', ',')
    if discount_mode == CompanyBonusPolicy.MODE_RELATIVE_PERCENT:
        return f'-{formatted}%'
    return f'-{formatted} p.p.'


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

    @classmethod
    def build_portal_gamification_summary(
        cls,
        company,
        debtor: Debtor,
        *,
        reference_date: date | None = None,
        has_overdue: bool | None = None,
    ) -> PortalGamificationSummary | None:
        """Monta resumo gamificado de Bom Pagador para o Portal do Sacado (se política ativa)."""
        policy = cls._get_existing_policy(company)
        if policy is None or not policy.is_enabled:
            return None

        active_rules_asc = list(
            policy.tier_rules.filter(is_active=True).order_by('min_score', 'id')
        )
        if not active_rules_asc:
            return None

        score = int(debtor.trust_score)
        paused_by_overdue = False
        if policy.require_zero_overdue:
            paused_by_overdue = (
                bool(has_overdue)
                if has_overdue is not None
                else cls.has_overdue_promissories(company, debtor, reference_date=reference_date)
            )

        current_rule = None
        next_rule = None
        for rule in active_rules_asc:
            if rule.min_score <= score:
                if current_rule is None or rule.min_score > current_rule.min_score:
                    current_rule = rule
            elif next_rule is None:
                next_rule = rule

        current_discount = (
            _format_discount_value(current_rule.discount_value, policy.discount_mode)
            if current_rule is not None
            else ''
        )
        next_discount = (
            _format_discount_value(next_rule.discount_value, policy.discount_mode)
            if next_rule is not None
            else ''
        )
        points_to_next = max(0, next_rule.min_score - score) if next_rule is not None else 0

        if paused_by_overdue:
            headline = (
                'Regularize as parcelas em atraso para reativar seu desconto de '
                'Bom Pagador nos próximos contratos.'
            )
        elif current_rule is not None and next_rule is not None:
            headline = (
                f'Você já conquistou a faixa {current_rule.label} ({current_discount} nos juros)! '
                f'Faltam {points_to_next} pts para alcançar {next_rule.label} e ganhar '
                f'{next_discount} no próximo empréstimo.'
            )
        elif current_rule is not None:
            headline = (
                f'Parabéns! Você atingiu a faixa máxima ({current_rule.label}) com '
                f'{current_discount} de desconto nos juros do próximo empréstimo.'
            )
        else:
            headline = (
                f'Faltam {points_to_next} pts para alcançar {next_rule.label} e ganhar '
                f'{next_discount} de desconto nos juros do próximo empréstimo!'
            )

        tiers = tuple(
            PortalGamificationTier(
                label=rule.label,
                min_score=rule.min_score,
                discount_display=_format_discount_value(
                    rule.discount_value, policy.discount_mode
                ),
                reached=(score >= rule.min_score) and not paused_by_overdue,
            )
            for rule in active_rules_asc
        )

        return PortalGamificationSummary(
            trust_score=score,
            trust_score_percent=debtor.trust_score_percent,
            tier_label=debtor.get_trust_tier_display(),
            tier_variant=debtor.trust_tier_variant,
            current_rule_label=current_rule.label if current_rule is not None else '',
            current_discount_display=current_discount,
            next_rule_label=next_rule.label if next_rule is not None else '',
            next_rule_min_score=next_rule.min_score if next_rule is not None else None,
            next_discount_display=next_discount,
            points_to_next=points_to_next,
            paused_by_overdue=paused_by_overdue,
            headline=headline,
            tiers=tiers,
        )
