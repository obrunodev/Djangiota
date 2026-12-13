from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import (
    BooleanField,
    CharField,
    Count,
    DecimalField,
    Exists,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone

from apps.customers.models import CompanyBonusPolicy, Debtor, DebtorDocument, TrustScoreEvent
from apps.loans.models import (
    CollectionInteraction,
    CollectionTemplate,
    Loan,
    LoanPayment,
    LoanPaymentQuerySet,
)
from apps.users.cache import (
    get_cached_shark_briefing,
    get_company_cache_version,
    set_cached_shark_briefing,
)
from apps.users.models import AuditLog, Company

TWO_PLACES = Decimal('0.01')
CONCENTRATION_THRESHOLD = Decimal('0.25')
HIGH_EXPOSURE_KYC_THRESHOLD = Decimal('1000.00')
NEAR_TIER_MAX_GAP = 30

REVERSAL_AUDIT_ACTIONS = (
    AuditLog.ACTION_PROMISSORY_REVERSED,
    AuditLog.ACTION_TRANSACTION_REVERSED,
    AuditLog.ACTION_BORDERO_CANCELLED,
)


def _fmt_brl(value: Decimal | None) -> str:
    amount = (value or Decimal('0.00')).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    formatted = f'{amount:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')
    return f'R$ {formatted}'


class SharkAdvisorService:
    """Motor determinístico de inteligência do Tubarão 3.0 (0 LLM, <= 6 queries, LIMIT 1)."""

    @classmethod
    def _compute_raw_briefing(cls, company, today: date) -> dict:
        messages_list: list[dict] = []
        extra_insights: list[dict] = []
        now = timezone.now()
        tz = timezone.get_current_timezone()
        today_start = timezone.make_aware(datetime.combine(today, time.min), tz)
        since_3d = now - timedelta(days=3)
        since_24h = now - timedelta(hours=24)
        stale_partial_cutoff_date = today - timedelta(days=7)
        stale_partial_cutoff_dt = now - timedelta(days=7)
        overdue_60d_cutoff = today - timedelta(days=60)

        # 1) Agregação unificada de promissórias + capital em aberto em 1 query SQL
        active_loan_q = Q(loan__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE])
        open_q = active_loan_q & Q(
            status__in=[
                LoanPayment.STATUS_PENDING,
                LoanPayment.STATUS_OVERDUE,
                LoanPayment.STATUS_PARTIALLY_PAID,
            ]
        )
        overdue_q = active_loan_q & (
            Q(status=LoanPayment.STATUS_OVERDUE)
            | Q(
                status__in=[LoanPayment.STATUS_PENDING, LoanPayment.STATUS_PARTIALLY_PAID],
                due_date__lt=today,
            )
        )
        overdue_60_plus_q = overdue_q & Q(due_date__lt=overdue_60d_cutoff)
        due_today_q = active_loan_q & Q(
            status__in=[LoanPayment.STATUS_PENDING, LoanPayment.STATUS_PARTIALLY_PAID],
            due_date=today,
        )
        upcoming_3d_q = active_loan_q & Q(
            status__in=[LoanPayment.STATUS_PENDING, LoanPayment.STATUS_PARTIALLY_PAID],
            due_date__gt=today,
            due_date__lte=today + timedelta(days=3),
        )
        partial_stale_q = (
            active_loan_q
            & Q(status=LoanPayment.STATUS_PARTIALLY_PAID)
            & (
                Q(paid_date__lt=stale_partial_cutoff_date)
                | Q(paid_date__isnull=True, updated_at__lt=stale_partial_cutoff_dt)
            )
        )
        paid_today_q = Q(status=LoanPayment.STATUS_PAID, paid_date=today)
        rem_expr = LoanPaymentQuerySet.remaining_amount_expression()

        base_payments = LoanPayment.objects.filter(loan__company=company)
        payment_stats = base_payments.aggregate(
            overdue_count=Count('id', filter=overdue_q),
            overdue_total=Sum(rem_expr, filter=overdue_q),
            overdue_60_plus_count=Count('id', filter=overdue_60_plus_q),
            overdue_60_plus_total=Sum(rem_expr, filter=overdue_60_plus_q),
            due_today_count=Count('id', filter=due_today_q),
            due_today_total=Sum(rem_expr, filter=due_today_q),
            upcoming_3d_count=Count('id', filter=upcoming_3d_q),
            upcoming_3d_total=Sum(rem_expr, filter=upcoming_3d_q),
            partially_paid_stale_count=Count('id', filter=partial_stale_q),
            paid_today_count=Count('id', filter=paid_today_q),
            capital_on_street=Sum(rem_expr, filter=open_q),
            open_debtors_count=Count('loan__debtor_id', filter=open_q, distinct=True),
        )

        overdue_count = payment_stats['overdue_count'] or 0
        overdue_total = (payment_stats['overdue_total'] or Decimal('0.00')).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        overdue_60_plus_count = payment_stats['overdue_60_plus_count'] or 0
        overdue_60_plus_total = (
            payment_stats['overdue_60_plus_total'] or Decimal('0.00')
        ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        due_today_count = payment_stats['due_today_count'] or 0
        due_today_total = (payment_stats['due_today_total'] or Decimal('0.00')).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        upcoming_3d_count = payment_stats['upcoming_3d_count'] or 0
        upcoming_3d_total = (payment_stats['upcoming_3d_total'] or Decimal('0.00')).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        partially_paid_stale_count = payment_stats['partially_paid_stale_count'] or 0
        paid_today_count = payment_stats['paid_today_count'] or 0
        capital_on_street = (payment_stats['capital_on_street'] or Decimal('0.00')).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        open_debtors_count = payment_stats['open_debtors_count'] or 0

        oldest_overdue_wa_extra: dict = {}
        oldest_overdue_label = ''
        # Destaque cirúrgico de atraso (apenas LIMIT 1)
        if overdue_count > 0:
            oldest = (
                base_payments.overdue(today)
                .select_related('loan', 'loan__debtor')
                .order_by('due_date', 'id')
                .first()
            )
            if oldest is not None:
                oldest_days = oldest.days_overdue(today)
                oldest_overdue_label = f'{oldest.loan.debtor.name} ({oldest_days}d)'
                plural_t = (
                    'nota promissória atrasada'
                    if overdue_count == 1
                    else 'notas promissórias atrasadas'
                )
                wa_extra = {}
                if oldest.loan.debtor.whatsapp:
                    wa_extra = {
                        'secondary_cta_label': 'Cobrar WA',
                        'secondary_cta_url': reverse('promissory-whatsapp', args=(oldest.pk,)),
                        'secondary_cta_external': True,
                    }
                    oldest_overdue_wa_extra = dict(wa_extra)

                messages_list.append(
                    {
                        'id': f'overdue-summary-{company.id}-{today.isoformat()}',
                        'category': 'overdue',
                        'category_label': 'Atraso Crítico',
                        'severity': 'critical',
                        'mood': 'angry',
                        'text': (
                            f'Alerta vermelho, chefe! Temos {overdue_count} {plural_t} '
                            f'somando {_fmt_brl(overdue_total)}. '
                            f'A mais antiga é de {oldest.loan.debtor.name} '
                            f'({oldest_days}d em atraso).'
                        ),
                        'cta_label': 'Ver atrasadas',
                        'cta_url': f"{reverse('promissory-list')}?tab=overdue",
                        **wa_extra,
                    }
                )

                messages_list.append(
                    {
                        'id': f'overdue-worst-{oldest.id}-{today.isoformat()}',
                        'category': 'overdue',
                        'category_label': 'Cobrança Prioritária',
                        'severity': 'critical',
                        'mood': 'angry',
                        'text': (
                            f'{oldest.loan.debtor.name} está há {oldest_days} dia(s) sem quitar '
                            f'a promissória {oldest.display_code} '
                            f'({_fmt_brl(oldest.remaining_amount)}). '
                            'Vamos cobrar ou dar baixa?'
                        ),
                        'cta_label': 'Abrir borderô',
                        'cta_url': reverse('loan-detail', args=(oldest.loan_id,)),
                        **wa_extra,
                    }
                )

        # 2) Pedidos + Promessas + Concentração + Renovação + Saúde/Sinais 3.0 em 1 única query SQL
        pending_qs = Loan.objects.filter(
            company=company,
            status=Loan.STATUS_PENDING_APPROVAL,
        )
        money_field = DecimalField(max_digits=14, decimal_places=2)

        pending_count_sq = (
            Loan.objects.filter(
                company_id=OuterRef('pk'),
                status=Loan.STATUS_PENDING_APPROVAL,
            )
            .values('company_id')
            .annotate(c=Count('id'))
            .values('c')
            .order_by()[:1]
        )
        pending_volume_sq = (
            Loan.objects.filter(
                company_id=OuterRef('pk'),
                status=Loan.STATUS_PENDING_APPROVAL,
            )
            .values('company_id')
            .annotate(v=Sum('amount_borrowed'))
            .values('v')
            .order_by()[:1]
        )
        broken_ptp_sq = (
            CollectionInteraction.objects.filter(company_id=OuterRef('pk'))
            .broken_promises(today)
            .values('company_id')
            .annotate(c=Count('id'))
            .values('c')
            .order_by()[:1]
        )
        due_today_ptp_sq = (
            CollectionInteraction.objects.filter(company_id=OuterRef('pk'))
            .due_today_promises(today)
            .values('company_id')
            .annotate(c=Count('id'))
            .values('c')
            .order_by()[:1]
        )
        overdue_no_contact_sq = (
            LoanPayment.objects.filter(loan__company_id=OuterRef('pk'))
            .overdue(today)
            .exclude(
                Exists(
                    CollectionInteraction.objects.filter(
                        company_id=company.pk,
                        payment_id=OuterRef('pk'),
                        created_at__gte=since_3d,
                    )
                )
            )
            .values('loan__company_id')
            .annotate(c=Count('id'))
            .values('c')
            .order_by()[:1]
        )

        # Subqueries de Concentração de Carteira (maior exposição por cliente)
        top_debtor_base = (
            LoanPayment.objects.filter(loan__company_id=OuterRef('pk'))
            .open_for_active_loans()
            .values('loan__debtor_id', 'loan__debtor__name')
            .annotate(bal=Sum(rem_expr))
            .order_by('-bal', 'loan__debtor_id')
        )

        # Subqueries de Oportunidade de Renovação (VIP/Bom Pagador quitou nos últimos 7 dias)
        renewal_window_start = today - timedelta(days=7)
        renewal_base = (
            Loan.objects.filter(
                company_id=OuterRef('pk'),
                status=Loan.STATUS_PAID,
                debtor__is_blocked=False,
                debtor__trust_tier__in=[Debtor.TIER_VIP, Debtor.TIER_GOOD_PAYER],
            )
            .annotate(
                recent_paid=Exists(
                    LoanPayment.objects.filter(
                        loan_id=OuterRef('pk'),
                        status=LoanPayment.STATUS_PAID,
                        paid_date__gte=renewal_window_start,
                        paid_date__lte=today,
                    )
                ),
                has_active_loan=Exists(
                    Loan.objects.filter(
                        company_id=company.pk,
                        debtor_id=OuterRef('debtor_id'),
                        status__in=[
                            Loan.STATUS_ACTIVE,
                            Loan.STATUS_OVERDUE,
                            Loan.STATUS_PENDING_APPROVAL,
                        ],
                    )
                ),
            )
            .filter(recent_paid=True, has_active_loan=False)
            .order_by('-updated_at', '-id')
        )

        # Subqueries de Saúde da Carteira, Progresso Diário e Sinais 3.0
        debtors_count_sq = (
            Debtor.objects.filter(company_id=OuterRef('pk'))
            .values('company_id')
            .annotate(c=Count('id'))
            .values('c')
            .order_by()[:1]
        )
        loans_count_sq = (
            Loan.objects.filter(company_id=OuterRef('pk'))
            .values('company_id')
            .annotate(c=Count('id'))
            .values('c')
            .order_by()[:1]
        )
        debtors_no_wa_sq = (
            Debtor.objects.filter(
                company_id=OuterRef('pk'),
                is_blocked=False,
                whatsapp='',
            )
            .filter(
                Exists(
                    Loan.objects.filter(
                        company_id=company.pk,
                        debtor_id=OuterRef('pk'),
                        status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE],
                    )
                )
            )
            .values('company_id')
            .annotate(c=Count('id'))
            .values('c')
            .order_by()[:1]
        )
        active_no_kyc_sq = (
            Debtor.objects.filter(company_id=OuterRef('pk'), is_blocked=False)
            .filter(
                Exists(
                    Loan.objects.filter(
                        company_id=company.pk,
                        debtor_id=OuterRef('pk'),
                        status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE],
                        amount_borrowed__gte=HIGH_EXPOSURE_KYC_THRESHOLD,
                    )
                )
            )
            .exclude(
                Exists(
                    DebtorDocument.objects.filter(
                        company_id=company.pk,
                        debtor_id=OuterRef('pk'),
                    )
                )
            )
            .values('company_id')
            .annotate(c=Count('id'))
            .values('c')
            .order_by()[:1]
        )
        bonus_policy_enabled_sq = Exists(
            CompanyBonusPolicy.objects.filter(company_id=OuterRef('pk'), is_enabled=True)
        )
        bonus_eligible_debtors_sq = (
            Debtor.objects.filter(
                company_id=OuterRef('pk'),
                is_blocked=False,
                trust_score__gte=700,
            )
            .values('company_id')
            .annotate(c=Count('id'))
            .values('c')
            .order_by()[:1]
        )
        custom_templates_sq = (
            CollectionTemplate.objects.filter(company_id=OuterRef('pk'), is_active=True)
            .values('company_id')
            .annotate(c=Count('id'))
            .values('c')
            .order_by()[:1]
        )
        recent_reversals_sq = (
            AuditLog.objects.filter(
                company_id=OuterRef('pk'),
                created_at__gte=since_24h,
                action__in=REVERSAL_AUDIT_ACTIONS,
            )
            .values('company_id')
            .annotate(c=Count('id'))
            .values('c')
            .order_by()[:1]
        )
        interactions_today_sq = (
            CollectionInteraction.objects.filter(
                company_id=OuterRef('pk'),
                created_at__gte=today_start,
            )
            .values('company_id')
            .annotate(c=Count('id'))
            .values('c')
            .order_by()[:1]
        )
        proposals_reviewed_today_sq = (
            Loan.objects.filter(
                company_id=OuterRef('pk'),
                reviewed_at__gte=today_start,
            )
            .values('company_id')
            .annotate(c=Count('id'))
            .values('c')
            .order_by()[:1]
        )
        near_tier_base = (
            Debtor.objects.filter(
                company_id=OuterRef('pk'),
                is_blocked=False,
            )
            .filter(
                Q(trust_score__gte=700 - NEAR_TIER_MAX_GAP, trust_score__lt=700)
                | Q(trust_score__gte=850 - NEAR_TIER_MAX_GAP, trust_score__lt=850)
            )
            .order_by('-trust_score', 'id')
        )
        first_ptp_today_base = (
            CollectionInteraction.objects.filter(company_id=OuterRef('pk'))
            .due_today_promises(today)
            .order_by('id')
        )
        first_due_today_base = (
            LoanPayment.objects.filter(loan__company_id=OuterRef('pk'))
            .filter(due_today_q)
            .order_by('id')
        )
        since_48h = now - timedelta(hours=48)
        recent_upgrade_base = TrustScoreEvent.objects.filter(
            company_id=OuterRef('pk'),
            created_at__gte=since_48h,
            points_delta__gt=0,
            debtor__is_blocked=False,
            debtor__trust_tier__in=[Debtor.TIER_VIP, Debtor.TIER_GOOD_PAYER],
        ).order_by('-created_at', '-id')

        company_stats = (
            Company.objects.filter(pk=company.pk)
            .annotate(
                pending_count=Coalesce(
                    Subquery(pending_count_sq, output_field=IntegerField()),
                    Value(0),
                ),
                pending_volume=Coalesce(
                    Subquery(pending_volume_sq, output_field=money_field),
                    Value(Decimal('0.00'), output_field=money_field),
                ),
                broken_promises_count=Coalesce(
                    Subquery(broken_ptp_sq, output_field=IntegerField()),
                    Value(0),
                ),
                promises_due_today_count=Coalesce(
                    Subquery(due_today_ptp_sq, output_field=IntegerField()),
                    Value(0),
                ),
                overdue_no_contact_count=Coalesce(
                    Subquery(overdue_no_contact_sq, output_field=IntegerField()),
                    Value(0),
                ),
                top_debtor_id=Subquery(
                    top_debtor_base.values('loan__debtor_id')[:1],
                    output_field=IntegerField(),
                ),
                top_debtor_name=Subquery(
                    top_debtor_base.values('loan__debtor__name')[:1],
                    output_field=CharField(),
                ),
                top_debtor_balance=Coalesce(
                    Subquery(top_debtor_base.values('bal')[:1], output_field=money_field),
                    Value(Decimal('0.00'), output_field=money_field),
                ),
                renewal_debtor_id=Subquery(
                    renewal_base.values('debtor_id')[:1],
                    output_field=IntegerField(),
                ),
                renewal_debtor_name=Subquery(
                    renewal_base.values('debtor__name')[:1],
                    output_field=CharField(),
                ),
                renewal_debtor_score=Subquery(
                    renewal_base.values('debtor__trust_score')[:1],
                    output_field=IntegerField(),
                ),
                renewal_loan_code=Subquery(
                    renewal_base.values('code')[:1],
                    output_field=CharField(),
                ),
                renewal_loan_id=Subquery(
                    renewal_base.values('id')[:1],
                    output_field=IntegerField(),
                ),
                debtors_count=Coalesce(
                    Subquery(debtors_count_sq, output_field=IntegerField()),
                    Value(0),
                ),
                loans_count=Coalesce(
                    Subquery(loans_count_sq, output_field=IntegerField()),
                    Value(0),
                ),
                debtors_without_whatsapp_count=Coalesce(
                    Subquery(debtors_no_wa_sq, output_field=IntegerField()),
                    Value(0),
                ),
                high_exposure_no_kyc_count=Coalesce(
                    Subquery(active_no_kyc_sq, output_field=IntegerField()),
                    Value(0),
                ),
                bonus_policy_enabled=Coalesce(
                    bonus_policy_enabled_sq,
                    Value(False),
                    output_field=BooleanField(),
                ),
                bonus_eligible_debtors_count=Coalesce(
                    Subquery(bonus_eligible_debtors_sq, output_field=IntegerField()),
                    Value(0),
                ),
                custom_templates_count=Coalesce(
                    Subquery(custom_templates_sq, output_field=IntegerField()),
                    Value(0),
                ),
                recent_reversals_count=Coalesce(
                    Subquery(recent_reversals_sq, output_field=IntegerField()),
                    Value(0),
                ),
                interactions_today_count=Coalesce(
                    Subquery(interactions_today_sq, output_field=IntegerField()),
                    Value(0),
                ),
                proposals_reviewed_today_count=Coalesce(
                    Subquery(proposals_reviewed_today_sq, output_field=IntegerField()),
                    Value(0),
                ),
                near_tier_debtor_id=Subquery(
                    near_tier_base.values('id')[:1],
                    output_field=IntegerField(),
                ),
                near_tier_debtor_name=Subquery(
                    near_tier_base.values('name')[:1],
                    output_field=CharField(),
                ),
                near_tier_debtor_score=Subquery(
                    near_tier_base.values('trust_score')[:1],
                    output_field=IntegerField(),
                ),
                first_ptp_today_debtor_name=Subquery(
                    first_ptp_today_base.values('debtor__name')[:1],
                    output_field=CharField(),
                ),
                first_due_today_debtor_name=Subquery(
                    first_due_today_base.values('loan__debtor__name')[:1],
                    output_field=CharField(),
                ),
                recent_upgrade_id=Subquery(
                    recent_upgrade_base.values('id')[:1],
                    output_field=IntegerField(),
                ),
                recent_upgrade_debtor_id=Subquery(
                    recent_upgrade_base.values('debtor_id')[:1],
                    output_field=IntegerField(),
                ),
                recent_upgrade_debtor_name=Subquery(
                    recent_upgrade_base.values('debtor__name')[:1],
                    output_field=CharField(),
                ),
                recent_upgrade_debtor_score=Subquery(
                    recent_upgrade_base.values('debtor__trust_score')[:1],
                    output_field=IntegerField(),
                ),
                recent_upgrade_debtor_tier=Subquery(
                    recent_upgrade_base.values('debtor__trust_tier')[:1],
                    output_field=CharField(),
                ),
                recent_upgrade_points_delta=Subquery(
                    recent_upgrade_base.values('points_delta')[:1],
                    output_field=IntegerField(),
                ),
            )
            .values(
                'pending_count',
                'pending_volume',
                'broken_promises_count',
                'promises_due_today_count',
                'overdue_no_contact_count',
                'top_debtor_id',
                'top_debtor_name',
                'top_debtor_balance',
                'renewal_debtor_id',
                'renewal_debtor_name',
                'renewal_debtor_score',
                'renewal_loan_code',
                'renewal_loan_id',
                'debtors_count',
                'loans_count',
                'debtors_without_whatsapp_count',
                'high_exposure_no_kyc_count',
                'bonus_policy_enabled',
                'bonus_eligible_debtors_count',
                'custom_templates_count',
                'recent_reversals_count',
                'interactions_today_count',
                'proposals_reviewed_today_count',
                'near_tier_debtor_id',
                'near_tier_debtor_name',
                'near_tier_debtor_score',
                'first_ptp_today_debtor_name',
                'first_due_today_debtor_name',
                'recent_upgrade_id',
                'recent_upgrade_debtor_id',
                'recent_upgrade_debtor_name',
                'recent_upgrade_debtor_score',
                'recent_upgrade_debtor_tier',
                'recent_upgrade_points_delta',
            )
            .first()
            or {}
        )
        pending_proposals_count = company_stats.get('pending_count') or 0
        broken_promises_count = company_stats.get('broken_promises_count') or 0
        promises_due_today_count = company_stats.get('promises_due_today_count') or 0
        overdue_no_contact_count = company_stats.get('overdue_no_contact_count') or 0
        debtors_count = company_stats.get('debtors_count') or 0
        loans_count = company_stats.get('loans_count') or 0
        debtors_without_whatsapp_count = (
            company_stats.get('debtors_without_whatsapp_count') or 0
        )
        high_exposure_no_kyc_count = company_stats.get('high_exposure_no_kyc_count') or 0
        bonus_policy_enabled = bool(company_stats.get('bonus_policy_enabled', False))
        bonus_eligible_debtors_count = company_stats.get('bonus_eligible_debtors_count') or 0
        custom_templates_count = company_stats.get('custom_templates_count') or 0
        recent_reversals_count = company_stats.get('recent_reversals_count') or 0
        interactions_today_count = company_stats.get('interactions_today_count') or 0
        proposals_reviewed_today_count = (
            company_stats.get('proposals_reviewed_today_count') or 0
        )

        mission_items: list[dict] = []

        if broken_promises_count > 0:
            oldest_broken = (
                CollectionInteraction.objects.filter(company=company)
                .broken_promises(today)
                .select_related('debtor', 'payment')
                .order_by('promised_date', 'id')
                .first()
            )
            if oldest_broken is not None:
                days_broken = max(1, (today - oldest_broken.promised_date).days)
                plural_bp = (
                    'promessa de pagamento quebrada'
                    if broken_promises_count == 1
                    else 'promessas de pagamento quebradas'
                )
                amount_hint = (
                    f' ({_fmt_brl(oldest_broken.promised_amount)})'
                    if oldest_broken.promised_amount
                    else ''
                )
                broken_wa_extra = {}
                if (
                    oldest_broken.payment_id
                    and oldest_broken.debtor.whatsapp
                    and oldest_broken.payment.status != LoanPayment.STATUS_CANCELLED
                ):
                    broken_wa_extra = {
                        'secondary_cta_label': 'Cobrar WA',
                        'secondary_cta_url': reverse(
                            'promissory-whatsapp', args=(oldest_broken.payment_id,)
                        ),
                        'secondary_cta_external': True,
                    }
                msg_id = (
                    f'ptp-broken-{company.id}-{broken_promises_count}-{today.isoformat()}'
                )
                messages_list.append(
                    {
                        'id': msg_id,
                        'category': 'promise_broken',
                        'category_label': 'Promessa Quebrada',
                        'severity': 'critical',
                        'mood': 'angry',
                        'text': (
                            f'Olho vivo, chefe! Temos {broken_promises_count} {plural_bp}. '
                            f'{oldest_broken.debtor.name}{amount_hint} prometeu para '
                            f'{oldest_broken.promised_date.strftime("%d/%m/%Y")} '
                            f'({days_broken}d atrás) e ainda não regularizou.'
                        ),
                        'cta_label': 'Abrir cobranças',
                        'cta_url': f"{reverse('collection-center')}?tab=promises",
                        **broken_wa_extra,
                    }
                )
                mission_items.append(
                    {
                        'id': msg_id,
                        'title': (
                            f'Cobrar {broken_promises_count} promessa(s) quebrada(s)'
                        ),
                        'subtitle': (
                            f'Mais antiga: {oldest_broken.debtor.name}{amount_hint} '
                            f'({days_broken}d atrasada)'
                        ),
                        'category': 'promise_broken',
                        'severity': 'critical',
                        'done': False,
                        'cta_label': 'Abrir promessas',
                        'cta_url': f"{reverse('collection-center')}?tab=promises",
                        **broken_wa_extra,
                    }
                )

        if overdue_no_contact_count > 0:
            extra_insights.append(
                {
                    'id': f'overdue-no-contact-{company.id}-{today.isoformat()}',
                    'category': 'overdue_no_contact',
                    'category_label': 'Sem Contato (>3d)',
                    'severity': 'high',
                    'mood': 'angry',
                    'text': (
                        f'{overdue_no_contact_count} promissória(s) vencida(s) sem nenhum '
                        'contato registrado há mais de 3 dias. Priorize na Central de Cobrança.'
                    ),
                    'cta_label': 'Atacar fila',
                    'cta_url': f"{reverse('collection-center')}?tab=overdue",
                }
            )
            mission_items.append(
                {
                    'id': f'mission-no-contact-{company.id}-{today.isoformat()}',
                    'title': (
                        f'Contatar {overdue_no_contact_count} atrasado(s) sem retorno'
                    ),
                    'subtitle': 'Títulos vencidos há mais de 3 dias sem interação registrada',
                    'category': 'overdue_no_contact',
                    'severity': 'critical',
                    'done': False,
                    'cta_label': 'Abrir fila',
                    'cta_url': f"{reverse('collection-center')}?tab=overdue",
                }
            )
        elif overdue_count > 0:
            mission_items.append(
                {
                    'id': f'overdue-summary-{company.id}-{today.isoformat()}',
                    'title': (
                        f'Acompanhar {overdue_count} título(s) vencido(s) '
                        f'({_fmt_brl(overdue_total)})'
                    ),
                    'subtitle': (
                        f'Mais antigo: {oldest_overdue_label}'
                        if oldest_overdue_label
                        else 'Promissórias em atraso na carteira'
                    ),
                    'category': 'overdue',
                    'severity': 'critical',
                    'done': False,
                    'cta_label': 'Ver atrasadas',
                    'cta_url': f"{reverse('promissory-list')}?tab=overdue",
                    **oldest_overdue_wa_extra,
                }
            )

        if promises_due_today_count > 0:
            first_ptp_today_name = company_stats.get('first_ptp_today_debtor_name') or ''
            if first_ptp_today_name:
                plural_ptp = (
                    'promessa de pagamento vence'
                    if promises_due_today_count == 1
                    else 'promessas de pagamento vencem'
                )
                msg_id = (
                    f'ptp-today-{company.id}-{promises_due_today_count}-{today.isoformat()}'
                )
                messages_list.append(
                    {
                        'id': msg_id,
                        'category': 'promise_today',
                        'category_label': 'Promessa Hoje',
                        'severity': 'high',
                        'mood': 'alert',
                        'text': (
                            f'Acompanhamento de hoje: {promises_due_today_count} {plural_ptp} '
                            f'hoje (ex.: {first_ptp_today_name}). '
                            'Confirme o PIX na Central de Cobrança!'
                        ),
                        'cta_label': 'Ver promessas',
                        'cta_url': f"{reverse('collection-center')}?tab=promises",
                    }
                )
                mission_items.append(
                    {
                        'id': msg_id,
                        'title': (
                            f'Confirmar {promises_due_today_count} promessa(s) de hoje'
                        ),
                        'subtitle': (
                            f'Ex.: {first_ptp_today_name} — confirmar entrada do PIX'
                        ),
                        'category': 'promise_today',
                        'severity': 'high',
                        'done': False,
                        'cta_label': 'Ver promessas',
                        'cta_url': f"{reverse('collection-center')}?tab=promises",
                    }
                )

        if pending_proposals_count > 0:
            proposals_volume = (
                company_stats.get('pending_volume') or Decimal('0.00')
            ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            first_prop = pending_qs.select_related('debtor').order_by('requested_at', 'id').first()
            if first_prop is not None:
                if pending_proposals_count == 1:
                    prop_text = (
                        f'Tem 1 pedido de empréstimo pendente: {first_prop.debtor.name} pediu '
                        f'{_fmt_brl(first_prop.amount_borrowed)} '
                        f'({first_prop.num_installments}x). '
                        'Vamos analisar?'
                    )
                    prop_cta_url = reverse('proposal-review', args=(first_prop.pk,))
                    prop_cta_label = 'Analisar pedido'
                    prop_fallback = {
                        'fallback_cta_label': 'Ver pedidos',
                        'fallback_cta_url': reverse('proposal-list'),
                    }
                else:
                    prop_text = (
                        f'Chefe, existem {pending_proposals_count} pedidos de empréstimo '
                        f'aguardando aprovação somando {_fmt_brl(proposals_volume)}. '
                        f'O mais antigo é de {first_prop.debtor.name}!'
                    )
                    prop_cta_url = reverse('proposal-list')
                    prop_cta_label = 'Ver pedidos'
                    prop_fallback = {}

                msg_id = (
                    f'proposals-pending-{company.id}-{pending_proposals_count}-'
                    f'{today.isoformat()}'
                )
                messages_list.append(
                    {
                        'id': msg_id,
                        'category': 'proposal',
                        'category_label': 'Pedidos Pendentes',
                        'severity': 'high',
                        'mood': 'alert',
                        'text': prop_text,
                        'cta_label': prop_cta_label,
                        'cta_url': prop_cta_url,
                        **prop_fallback,
                    }
                )
                mission_items.append(
                    {
                        'id': msg_id,
                        'title': (
                            f'Analisar {pending_proposals_count} pedido(s) '
                            f'({_fmt_brl(proposals_volume)})'
                        ),
                        'fallback_title': (
                            f'Acompanhar {pending_proposals_count} pedido(s) em análise '
                            f'({_fmt_brl(proposals_volume)})'
                        ),
                        'subtitle': f'Mais antigo: {first_prop.debtor.name}',
                        'category': 'proposal',
                        'severity': 'high',
                        'done': False,
                        'cta_label': prop_cta_label,
                        'cta_url': prop_cta_url,
                        **prop_fallback,
                    }
                )

        # 3) Promissórias Vencendo Hoje ou Próximos 3 dias (já agregados acima)
        if due_today_count > 0:
            first_due_today_name = company_stats.get('first_due_today_debtor_name') or ''
            if first_due_today_name:
                plural_today = (
                    'promissória vence' if due_today_count == 1 else 'promissórias vencem'
                )
                msg_id = f'due-today-{company.id}-{today.isoformat()}'
                messages_list.append(
                    {
                        'id': msg_id,
                        'category': 'due_today',
                        'category_label': 'Vence Hoje',
                        'severity': 'medium',
                        'mood': 'alert',
                        'text': (
                            f'Fica de olho no PIX! Hoje {due_today_count} {plural_today} '
                            f'totalizando {_fmt_brl(due_today_total)} '
                            f'(ex.: {first_due_today_name}).'
                        ),
                        'cta_label': 'Ver vencimentos',
                        'cta_url': f"{reverse('promissory-list')}?tab=due_today",
                    }
                )
                mission_items.append(
                    {
                        'id': msg_id,
                        'title': (
                            f'Acompanhar {due_today_count} vencimento(s) de hoje '
                            f'({_fmt_brl(due_today_total)})'
                        ),
                        'subtitle': f'Ex.: {first_due_today_name}',
                        'category': 'due_today',
                        'severity': 'medium',
                        'done': False,
                        'cta_label': 'Ver vencimentos',
                        'cta_url': f"{reverse('promissory-list')}?tab=due_today",
                    }
                )
        elif upcoming_3d_count > 0:
            messages_list.append(
                {
                    'id': f'due-soon-{company.id}-{today.isoformat()}',
                    'category': 'upcoming',
                    'category_label': 'Próximos 3 dias',
                    'severity': 'medium',
                    'mood': 'alert',
                    'text': (
                        f'Nos próximos 3 dias vencem {upcoming_3d_count} promissória(s) '
                        f'somando {_fmt_brl(upcoming_3d_total)}. Que tal enviar um lembrete?'
                    ),
                    'cta_label': 'Ver próximos 7 dias',
                    'cta_url': f"{reverse('promissory-list')}?tab=next_7_days",
                }
            )

        # 4) Alerta de Concentração de Carteira (> 25% em 1 único sacado)
        concentration_alert = False
        top_debtor_id = company_stats.get('top_debtor_id')
        top_debtor_name = company_stats.get('top_debtor_name') or ''
        top_debtor_balance = (
            company_stats.get('top_debtor_balance') or Decimal('0.00')
        ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        if (
            capital_on_street > Decimal('0.00')
            and open_debtors_count >= 2
            and top_debtor_id
            and top_debtor_balance > Decimal('0.00')
            and (top_debtor_balance / capital_on_street) > CONCENTRATION_THRESHOLD
        ):
            concentration_alert = True
            share_pct = (
                (top_debtor_balance / capital_on_street) * Decimal('100')
            ).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)
            share_str = f'{share_pct:.1f}'.replace('.', ',')
            messages_list.append(
                {
                    'id': f'concentration-{company.id}-{top_debtor_id}-{today.isoformat()}',
                    'category': 'concentration',
                    'category_label': 'Risco de Concentração',
                    'severity': 'medium',
                    'mood': 'alert',
                    'text': (
                        f'Atenção à exposição, chefe! {top_debtor_name} concentra '
                        f'{share_str}% do capital na rua ({_fmt_brl(top_debtor_balance)} de '
                        f'{_fmt_brl(capital_on_street)}). Avalie diversificar a carteira.'
                    ),
                    'cta_label': 'Ver cliente',
                    'cta_url': reverse('customers:client_detail', args=(top_debtor_id,)),
                }
            )

        # 5) Oportunidade de Renovação (Bom Pagador/VIP quitou nos últimos 7d)
        renewal_opportunity = False
        renewal_debtor_id = company_stats.get('renewal_debtor_id')
        if renewal_debtor_id:
            renewal_opportunity = True
            renewal_name = company_stats.get('renewal_debtor_name') or 'Cliente'
            renewal_score = company_stats.get('renewal_debtor_score') or 0
            renewal_code = (
                company_stats.get('renewal_loan_code')
                or f'BRD-#{company_stats.get("renewal_loan_id")}'
            )
            messages_list.append(
                {
                    'id': f'renewal-{company.id}-{renewal_debtor_id}-{today.isoformat()}',
                    'category': 'renewal',
                    'category_label': 'Oportunidade de Renovação',
                    'severity': 'info',
                    'mood': 'celebrating',
                    'text': (
                        f'Oportunidade de ouro! {renewal_name} ({renewal_score} pts) quitou '
                        f'{renewal_code} nos últimos 7 dias e está sem operação ativa. '
                        'Que tal oferecer uma renovação?'
                    ),
                    'cta_label': 'Novo borderô',
                    'cta_url': f"{reverse('loan-create')}?debtor={renewal_debtor_id}",
                    'fallback_cta_label': 'Ver ficha',
                    'fallback_cta_url': reverse(
                        'customers:client_detail', args=(renewal_debtor_id,)
                    ),
                }
            )

        # 6) Destaques de Rating nas últimas 48h (já buscado na subquery de company_stats)
        recent_upgrade_id = company_stats.get('recent_upgrade_id')
        if recent_upgrade_id is not None:
            tier_labels = dict(Debtor.TRUST_TIER_CHOICES)
            up_tier_code = company_stats.get('recent_upgrade_debtor_tier') or ''
            up_tier_display = tier_labels.get(up_tier_code, up_tier_code)
            up_debtor_id = company_stats.get('recent_upgrade_debtor_id')
            up_debtor_name = company_stats.get('recent_upgrade_debtor_name') or 'Cliente'
            up_debtor_score = company_stats.get('recent_upgrade_debtor_score') or 0
            up_delta = company_stats.get('recent_upgrade_points_delta') or 0
            messages_list.append(
                {
                    'id': f'rating-up-{recent_upgrade_id}',
                    'category': 'rating',
                    'category_label': 'Bom Pagador',
                    'severity': 'info',
                    'mood': 'celebrating',
                    'text': (
                        f'Boa notícia! {up_debtor_name} está com '
                        f'{up_debtor_score} pts '
                        f'({up_tier_display}) '
                        f'após ganhar +{up_delta} pts recentemente!'
                    ),
                    'cta_label': 'Ver ficha',
                    'cta_url': reverse('customers:client_detail', args=(up_debtor_id,)),
                }
            )

        # 7) Sinais proativos adicionais do Tubarão 3.0 (0 queries extras!)
        if overdue_60_plus_count > 0:
            extra_insights.append(
                {
                    'id': f'overdue-60plus-{company.id}-{today.isoformat()}',
                    'category': 'aging_critical',
                    'category_label': 'Inadimplência 60d+',
                    'severity': 'critical',
                    'mood': 'angry',
                    'text': (
                        f'{overdue_60_plus_count} título(s) com mais de 60 dias de atraso '
                        f'somando {_fmt_brl(overdue_60_plus_total)}. Avalie acordo ou '
                        'acionamento de garantias.'
                    ),
                    'cta_label': 'Ver Aging 60d+',
                    'cta_url': f"{reverse('reports-center')}?aging=60_plus",
                }
            )

        if partially_paid_stale_count > 0:
            extra_insights.append(
                {
                    'id': f'partial-stale-{company.id}-{today.isoformat()}',
                    'category': 'partial_stale',
                    'category_label': 'Saldo Residual',
                    'severity': 'medium',
                    'mood': 'alert',
                    'text': (
                        f'{partially_paid_stale_count} promissória(s) paga(s) parcialmente '
                        'estão há mais de 7 dias sem novo lançamento. Vale confirmar o saldo.'
                    ),
                    'cta_label': 'Ver em aberto',
                    'cta_url': f"{reverse('promissory-list')}?tab=open",
                }
            )

        if recent_reversals_count > 0:
            extra_insights.append(
                {
                    'id': f'audit-reversals-{company.id}-{today.isoformat()}',
                    'category': 'audit_alert',
                    'category_label': 'Auditoria (24h)',
                    'severity': 'medium',
                    'mood': 'alert',
                    'requires_manage': True,
                    'text': (
                        f'Houve {recent_reversals_count} estorno(s) ou cancelamento(s) '
                        'registrado(s) nas últimas 24h. Revise a trilha de auditoria.'
                    ),
                    'cta_label': 'Abrir auditoria',
                    'cta_url': reverse('users:audit_log_list'),
                }
            )

        near_debtor_id = company_stats.get('near_tier_debtor_id')
        if near_debtor_id:
            near_name = company_stats.get('near_tier_debtor_name') or 'Cliente'
            near_score = int(company_stats.get('near_tier_debtor_score') or 0)
            target_score = 850 if near_score >= 700 else 700
            target_label = 'VIP / Tubarão Ouro' if target_score == 850 else 'Bom Pagador'
            gap = max(1, target_score - near_score)
            extra_insights.append(
                {
                    'id': f'near-tier-{company.id}-{near_debtor_id}-{today.isoformat()}',
                    'category': 'near_tier',
                    'category_label': 'Quase Subindo',
                    'severity': 'info',
                    'mood': 'celebrating',
                    'text': (
                        f'{near_name} ({near_score} pts) está a apenas {gap} pt(s) de '
                        f'alcançar {target_label} — ótimo argumento para pagamento em dia!'
                    ),
                    'cta_label': 'Ver ficha',
                    'cta_url': reverse('customers:client_detail', args=(near_debtor_id,)),
                }
            )

        # 8) Checklist de Setup & Saúde da Carteira (determinístico, sem LLM)
        setup_items: list[dict] = []
        is_onboarding = debtors_count == 0 or loans_count == 0

        if is_onboarding:
            setup_items.append(
                {
                    'id': 'setup-first-client',
                    'done': debtors_count > 0,
                    'title': 'Cadastrar o primeiro cliente (sacado)',
                    'description': (
                        'Base cadastrada com sucesso.'
                        if debtors_count > 0
                        else 'Cadastre CPF/CNPJ e WhatsApp para liberar cobranças e score.'
                    ),
                    'cta_label': 'Novo cliente',
                    'cta_url': reverse('customers:client_create'),
                    'requires_write': True,
                }
            )

        setup_items.append(
            {
                'id': 'setup-pix',
                'done': bool(company.has_pix_configured),
                'title': 'Configurar chave PIX da carteira',
                'description': (
                    'PIX Copia e Cola ativo nas mensagens de cobrança e no Portal do Sacado.'
                    if company.has_pix_configured
                    else 'Desbloqueia PIX Copia e Cola automático no WhatsApp e Portal do Sacado.'
                ),
                'cta_label': 'Configurar PIX',
                'cta_url': reverse('users:company_update', args=(company.pk,)),
                'requires_owner': True,
            }
        )

        if is_onboarding:
            setup_items.append(
                {
                    'id': 'setup-first-loan',
                    'done': loans_count > 0,
                    'title': 'Emitir primeiro borderô ou pedido',
                    'description': (
                        'Primeira operação registrada.'
                        if loans_count > 0
                        else 'Gere parcelas, promissórias e fluxo de caixa automático.'
                    ),
                    'cta_label': 'Novo borderô',
                    'cta_url': reverse('loan-create'),
                    'fallback_cta_label': 'Novo pedido',
                    'fallback_cta_url': reverse('proposal-create'),
                    'requires_write': True,
                }
            )

        if bonus_eligible_debtors_count > 0 or bonus_policy_enabled:
            setup_items.append(
                {
                    'id': 'setup-bonus',
                    'done': bonus_policy_enabled,
                    'title': 'Política de bonificação para bons pagantes',
                    'description': (
                        'Desconto automático nos juros ativo conforme o score.'
                        if bonus_policy_enabled
                        else (
                            f'Você já tem {bonus_eligible_debtors_count} cliente(s) com '
                            'score >= 700 pts. Ative descontos para incentivar pagamentos em dia.'
                        )
                    ),
                    'cta_label': 'Configurar',
                    'cta_url': reverse('customers:bonus_policy'),
                    'requires_owner': True,
                }
            )

        if loans_count > 0:
            setup_items.append(
                {
                    'id': 'setup-kyc',
                    'done': high_exposure_no_kyc_count == 0,
                    'title': 'Documentos KYC em contratos relevantes',
                    'description': (
                        'Todos os clientes com contratos >= R$ 1.000 possuem KYC anexado.'
                        if high_exposure_no_kyc_count == 0
                        else (
                            f'{high_exposure_no_kyc_count} cliente(s) com contrato ativo '
                            '>= R$ 1.000 ainda sem documentos KYC na ficha.'
                        )
                    ),
                    'cta_label': 'Ver clientes',
                    'cta_url': f"{reverse('customers:client_list')}?status=active",
                }
            )
            setup_items.append(
                {
                    'id': 'setup-whatsapp',
                    'done': debtors_without_whatsapp_count == 0,
                    'title': 'WhatsApp preenchido nos sacados ativos',
                    'description': (
                        'Todos os clientes ativos têm WhatsApp cadastrado para cobrança rápida.'
                        if debtors_without_whatsapp_count == 0
                        else (
                            f'{debtors_without_whatsapp_count} sacado(s) ativo(s) sem WhatsApp '
                            'cadastrado (impede envio de cobrança e recibo 1-clique).'
                        )
                    ),
                    'cta_label': 'Revisar clientes',
                    'cta_url': f"{reverse('customers:client_list')}?status=active",
                }
            )
            setup_items.append(
                {
                    'id': 'setup-templates',
                    'done': custom_templates_count > 0,
                    'title': 'Personalizar modelos de cobrança',
                    'description': (
                        f'{custom_templates_count} modelo(s) personalizado(s) ativo(s) na régua.'
                        if custom_templates_count > 0
                        else 'Personalize o tom das mensagens D-3, D0 e Atraso da sua carteira.'
                    ),
                    'cta_label': 'Editar modelos',
                    'cta_url': reverse('collection-templates'),
                    'requires_manage': True,
                }
            )

        completed_today = (
            paid_today_count + interactions_today_count + proposals_reviewed_today_count
        )

        return {
            'messages_list': messages_list,
            'extra_insights': extra_insights,
            'mission_items': mission_items,
            'completed_today': completed_today,
            'setup_items': setup_items,
            'is_onboarding': is_onboarding,
            'overdue_count': overdue_count,
            'overdue_total': str(overdue_total),
            'overdue_60_plus_count': overdue_60_plus_count,
            'overdue_no_contact_count': overdue_no_contact_count,
            'partially_paid_stale_count': partially_paid_stale_count,
            'recent_reversals_count': recent_reversals_count,
            'paid_today_count': paid_today_count,
            'capital_on_street': str(capital_on_street),
            'pending_proposals_count': pending_proposals_count,
            'due_today_count': due_today_count,
            'broken_promises_count': broken_promises_count,
            'promises_due_today_count': promises_due_today_count,
            'concentration_alert': concentration_alert,
            'renewal_opportunity': renewal_opportunity,
        }

    @classmethod
    def build_briefing(
        cls,
        company,
        *,
        dismissed_ids: set[str] | None = None,
        snoozed_ids: set[str] | None = None,
        reference_date: date | None = None,
    ) -> dict:
        today = reference_date or timezone.localdate()
        dismissed = set(dismissed_ids or set())
        snoozed = set(snoozed_ids or set()) - dismissed
        hidden_ids = dismissed | snoozed

        cache_ver = get_company_cache_version(company.pk)
        raw = get_cached_shark_briefing(company.pk, today, version=cache_ver)
        if raw is None:
            raw = cls._compute_raw_briefing(company, today)
            set_cached_shark_briefing(company.pk, today, raw, version=cache_ver)

        messages_list = [dict(m) for m in raw['messages_list']]
        raw_extra = raw.get('extra_insights', [])
        extra_insights = [dict(i) for i in raw_extra if i['id'] not in hidden_ids]
        mission_items = [dict(m) for m in raw.get('mission_items', [])]
        setup_items = [dict(s) for s in raw.get('setup_items', [])]
        completed_today = int(raw.get('completed_today', 0))

        overdue_count = raw['overdue_count']
        overdue_total = Decimal(str(raw['overdue_total']))
        pending_proposals_count = raw['pending_proposals_count']
        due_today_count = raw['due_today_count']
        broken_promises_count = raw.get('broken_promises_count', 0)
        promises_due_today_count = raw.get('promises_due_today_count', 0)
        concentration_alert = bool(raw.get('concentration_alert', False))
        renewal_opportunity = bool(raw.get('renewal_opportunity', False))

        # Filtra e contabiliza separadamente dispensados e adiados (zero dupla contagem)
        visible_messages = [m for m in messages_list if m['id'] not in hidden_ids]
        all_actionable_ids = [m['id'] for m in messages_list] + [i['id'] for i in raw_extra]
        dismissed_visible_count = sum(1 for mid in all_actionable_ids if mid in dismissed)
        snoozed_visible_count = sum(1 for mid in all_actionable_ids if mid in snoozed)

        # Se todas as pendências foram zeradas ou dispensadas -> estado calmo
        if not visible_messages:
            if dismissed_visible_count > 0 or snoozed_visible_count > 0:
                calm_text = (
                    'Você dispensou ou adiou os avisos de agora. Se quiser rever tudo, '
                    'abra o Copiloto para restaurar o painel de pendências.'
                )
            else:
                calm_text = (
                    'Águas calmas hoje, chefe! Nenhum pedido pendente e nenhuma '
                    'nota promissória atrasada na carteira.'
                )
            visible_messages.append(
                {
                    'id': f'calm-{company.id}-{today.isoformat()}',
                    'category': 'calm',
                    'category_label': 'Águas Calmas',
                    'severity': 'calm',
                    'mood': 'calm',
                    'text': calm_text,
                    'cta_label': 'Emitir borderô',
                    'cta_url': reverse('loan-create'),
                    'fallback_cta_label': 'Ver borderôs',
                    'fallback_cta_url': reverse('loan-list'),
                }
            )

        # Determina o humor principal do Tubarão
        severities = {m['severity'] for m in visible_messages}
        if 'critical' in severities:
            mood = 'angry'
        elif 'high' in severities or 'medium' in severities:
            mood = 'alert'
        elif any(m['mood'] == 'celebrating' for m in visible_messages):
            mood = 'celebrating'
        else:
            mood = 'calm'

        total_pending_count = (
            overdue_count
            + pending_proposals_count
            + due_today_count
            + broken_promises_count
            + promises_due_today_count
        )

        pending_mission_count = len(mission_items)
        total_mission_units = completed_today + pending_mission_count
        if total_mission_units > 0:
            mission_pct = round((completed_today / total_mission_units) * 100)
        else:
            mission_pct = 100

        setup_done_count = sum(1 for item in setup_items if item['done'])
        setup_total_count = len(setup_items)
        setup_pct = (
            round((setup_done_count / setup_total_count) * 100) if setup_total_count else 100
        )

        interactive_guides = [
            {
                'id': 'pix',
                'title': 'Configurar PIX Copia e Cola',
                'description': 'Ative QR Code e PIX automático na Via Digital das promissórias.',
                'cta_label': 'Guiar',
                'cta_url': f"{reverse('users:company_update', args=(company.pk,))}?shark_guide=pix",
                'requires_owner': True,
            },
            {
                'id': 'collection_guide',
                'title': 'Usar a Fila Guiada de Cobrança',
                'description': (
                    'Resolva promessas e atrasos um alvo por vez na Central de Cobrança.'
                ),
                'cta_label': 'Guiar',
                'cta_url': f"{reverse('collection-center')}?shark_guide=collection_guide",
                'requires_write': True,
            },
            {
                'id': 'simulator',
                'title': 'Simular limite, bônus e avalista',
                'description': 'Veja o copiloto avaliar score, limite e garantia ao vivo.',
                'cta_label': 'Guiar',
                'cta_url': f"{reverse('loan-create')}?shark_guide=simulator",
                'requires_manage': True,
                'fallback_cta_label': 'Guiar',
                'fallback_cta_url': f"{reverse('proposal-create')}?shark_guide=simulator",
                'fallback_requires_write': True,
            },
            {
                'id': 'aging',
                'title': 'Inspecionar atrasos por faixa (Aging)',
                'description': 'Identifique onde está concentrada a inadimplência e o DRE.',
                'cta_label': 'Guiar',
                'cta_url': f"{reverse('reports-center')}?shark_guide=aging",
            },
            {
                'id': 'calendar',
                'title': 'Identificar pico de caixa no Calendário',
                'description': 'Encontre o dia mais carregado do mês para enviar lembretes.',
                'cta_label': 'Guiar',
                'cta_url': f"{reverse('due-calendar')}?shark_guide=calendar",
            },
        ]

        return {
            'company': company.name,
            'mood': mood,
            'total_pending_count': total_pending_count,
            'dismissed_count': dismissed_visible_count,
            'snoozed_count': snoozed_visible_count,
            'summary': {
                'overdue_count': overdue_count,
                'overdue_total': float(overdue_total),
                'overdue_60_plus_count': raw.get('overdue_60_plus_count', 0),
                'overdue_no_contact_count': raw.get('overdue_no_contact_count', 0),
                'partially_paid_stale_count': raw.get('partially_paid_stale_count', 0),
                'recent_reversals_count': raw.get('recent_reversals_count', 0),
                'paid_today_count': raw.get('paid_today_count', 0),
                'capital_on_street': float(Decimal(str(raw.get('capital_on_street', '0.00')))),
                'pending_proposals_count': pending_proposals_count,
                'due_today_count': due_today_count,
                'broken_promises_count': broken_promises_count,
                'promises_due_today_count': promises_due_today_count,
                'concentration_alert': concentration_alert,
                'renewal_opportunity': renewal_opportunity,
            },
            'messages': visible_messages,
            'extra_insights': extra_insights,
            'mission': {
                'completed_today': completed_today,
                'pending_count': pending_mission_count,
                'total_today': total_mission_units,
                'progress_pct': mission_pct,
                'items': mission_items,
            },
            'setup_health': {
                'is_onboarding': bool(raw.get('is_onboarding', False)),
                'completed_count': setup_done_count,
                'total_count': setup_total_count,
                'score_pct': setup_pct,
                'items': setup_items,
                'guides': interactive_guides,
            },
        }
