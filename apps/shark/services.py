from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import (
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

from apps.customers.models import Debtor, TrustScoreEvent
from apps.loans.models import CollectionInteraction, Loan, LoanPayment, LoanPaymentQuerySet
from apps.users.cache import (
    get_cached_shark_briefing,
    get_company_cache_version,
    set_cached_shark_briefing,
)
from apps.users.models import Company

TWO_PLACES = Decimal('0.01')
CONCENTRATION_THRESHOLD = Decimal('0.25')


def _fmt_brl(value: Decimal | None) -> str:
    amount = (value or Decimal('0.00')).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    formatted = f'{amount:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')
    return f'R$ {formatted}'


class SharkAdvisorService:
    """Motor de inteligência que gera o briefing de pendências para o Avatar do Tubarão."""

    @classmethod
    def _compute_raw_briefing(cls, company, today: date) -> dict:
        messages_list: list[dict] = []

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
        due_today_q = active_loan_q & Q(
            status__in=[LoanPayment.STATUS_PENDING, LoanPayment.STATUS_PARTIALLY_PAID],
            due_date=today,
        )
        upcoming_3d_q = active_loan_q & Q(
            status__in=[LoanPayment.STATUS_PENDING, LoanPayment.STATUS_PARTIALLY_PAID],
            due_date__gt=today,
            due_date__lte=today + timedelta(days=3),
        )
        rem_expr = LoanPaymentQuerySet.remaining_amount_expression()

        base_payments = LoanPayment.objects.filter(loan__company=company)
        payment_stats = base_payments.aggregate(
            overdue_count=Count('id', filter=overdue_q),
            overdue_total=Sum(rem_expr, filter=overdue_q),
            due_today_count=Count('id', filter=due_today_q),
            due_today_total=Sum(rem_expr, filter=due_today_q),
            upcoming_3d_count=Count('id', filter=upcoming_3d_q),
            upcoming_3d_total=Sum(rem_expr, filter=upcoming_3d_q),
            capital_on_street=Sum(rem_expr, filter=open_q),
            open_debtors_count=Count('loan__debtor_id', filter=open_q, distinct=True),
        )

        overdue_count = payment_stats['overdue_count'] or 0
        overdue_total = (payment_stats['overdue_total'] or Decimal('0.00')).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        due_today_count = payment_stats['due_today_count'] or 0
        due_today_total = (payment_stats['due_today_total'] or Decimal('0.00')).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        upcoming_3d_count = payment_stats['upcoming_3d_count'] or 0
        upcoming_3d_total = (payment_stats['upcoming_3d_total'] or Decimal('0.00')).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        capital_on_street = (payment_stats['capital_on_street'] or Decimal('0.00')).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        open_debtors_count = payment_stats['open_debtors_count'] or 0

        # Destaque cirúrgico de atraso (apenas LIMIT 1 em vez de carregar toda a carteira)
        if overdue_count > 0:
            oldest = (
                base_payments.overdue(today)
                .select_related('loan', 'loan__debtor')
                .order_by('due_date', 'id')
                .first()
            )
            if oldest is not None:
                oldest_days = oldest.days_overdue(today)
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

        # 2) Pedidos Pendentes + Promessas + Concentração + Renovação em 1 única query SQL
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
            )
            .values(
                'pending_count',
                'pending_volume',
                'broken_promises_count',
                'promises_due_today_count',
                'top_debtor_id',
                'top_debtor_name',
                'top_debtor_balance',
                'renewal_debtor_id',
                'renewal_debtor_name',
                'renewal_debtor_score',
                'renewal_loan_code',
                'renewal_loan_id',
            )
            .first()
            or {}
        )
        pending_proposals_count = company_stats.get('pending_count') or 0
        broken_promises_count = company_stats.get('broken_promises_count') or 0
        promises_due_today_count = company_stats.get('promises_due_today_count') or 0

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
                messages_list.append(
                    {
                        'id': (
                            f'ptp-broken-{company.id}-{broken_promises_count}-'
                            f'{today.isoformat()}'
                        ),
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

        if promises_due_today_count > 0:
            first_ptp_today = (
                CollectionInteraction.objects.filter(company=company)
                .due_today_promises(today)
                .select_related('debtor', 'payment')
                .order_by('id')
                .first()
            )
            if first_ptp_today is not None:
                plural_ptp = (
                    'promessa de pagamento vence'
                    if promises_due_today_count == 1
                    else 'promessas de pagamento vencem'
                )
                messages_list.append(
                    {
                        'id': (
                            f'ptp-today-{company.id}-{promises_due_today_count}-'
                            f'{today.isoformat()}'
                        ),
                        'category': 'promise_today',
                        'category_label': 'Promessa Hoje',
                        'severity': 'high',
                        'mood': 'alert',
                        'text': (
                            f'Acompanhamento de hoje: {promises_due_today_count} {plural_ptp} '
                            f'hoje (ex.: {first_ptp_today.debtor.name}). '
                            'Confirme o PIX na Central de Cobrança!'
                        ),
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

                messages_list.append(
                    {
                        'id': (
                            f'proposals-pending-{company.id}-{pending_proposals_count}-'
                            f'{today.isoformat()}'
                        ),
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

        # 3) Promissórias Vencendo Hoje (LIMIT 1) ou Próximos 3 dias (já agregado acima)
        if due_today_count > 0:
            first_due_today = (
                base_payments.filter(due_today_q)
                .select_related('loan', 'loan__debtor')
                .order_by('id')
                .first()
            )
            if first_due_today is not None:
                plural_today = (
                    'promissória vence' if due_today_count == 1 else 'promissórias vencem'
                )
                messages_list.append(
                    {
                        'id': f'due-today-{company.id}-{today.isoformat()}',
                        'category': 'due_today',
                        'category_label': 'Vence Hoje',
                        'severity': 'medium',
                        'mood': 'alert',
                        'text': (
                            f'Fica de olho no PIX! Hoje {due_today_count} {plural_today} '
                            f'totalizando {_fmt_brl(due_today_total)} '
                            f'(ex.: {first_due_today.loan.debtor.name}).'
                        ),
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

        # 4) Tubarão 2.0 — Alerta de Concentração de Carteira (> 25% em 1 único sacado)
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

        # 5) Tubarão 2.0 — Oportunidade de Renovação (Bom Pagador/VIP quitou nos últimos 7d)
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

        # 6) Destaques de Rating nas últimas 48h (LIMIT 1)
        since_48h = timezone.now() - timedelta(hours=48)
        recent_upgrade = (
            TrustScoreEvent.objects.filter(
                company=company,
                created_at__gte=since_48h,
                points_delta__gt=0,
                debtor__trust_tier__in=[Debtor.TIER_VIP, Debtor.TIER_GOOD_PAYER],
            )
            .select_related('debtor')
            .order_by('-created_at')
            .first()
        )
        if recent_upgrade is not None:
            messages_list.append(
                {
                    'id': f'rating-up-{recent_upgrade.id}',
                    'category': 'rating',
                    'category_label': 'Bom Pagador',
                    'severity': 'info',
                    'mood': 'celebrating',
                    'text': (
                        f'Boa notícia! {recent_upgrade.debtor.name} está com '
                        f'{recent_upgrade.debtor.trust_score} pts '
                        f'({recent_upgrade.debtor.get_trust_tier_display()}) '
                        f'após ganhar +{recent_upgrade.points_delta} pts recentemente!'
                    ),
                    'cta_label': 'Ver ficha',
                    'cta_url': reverse('customers:client_detail', args=(recent_upgrade.debtor_id,)),
                }
            )

        return {
            'messages_list': messages_list,
            'overdue_count': overdue_count,
            'overdue_total': str(overdue_total),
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
        reference_date: date | None = None,
    ) -> dict:
        today = reference_date or timezone.localdate()
        dismissed = dismissed_ids or set()

        cache_ver = get_company_cache_version(company.pk)
        raw = get_cached_shark_briefing(company.pk, today, version=cache_ver)
        if raw is None:
            raw = cls._compute_raw_briefing(company, today)
            set_cached_shark_briefing(company.pk, today, raw, version=cache_ver)

        messages_list = [dict(m) for m in raw['messages_list']]
        overdue_count = raw['overdue_count']
        overdue_total = Decimal(str(raw['overdue_total']))
        pending_proposals_count = raw['pending_proposals_count']
        due_today_count = raw['due_today_count']
        broken_promises_count = raw.get('broken_promises_count', 0)
        promises_due_today_count = raw.get('promises_due_today_count', 0)
        concentration_alert = bool(raw.get('concentration_alert', False))
        renewal_opportunity = bool(raw.get('renewal_opportunity', False))

        # Filtra mensagens dispensadas pelo usuário hoje
        visible_messages = [m for m in messages_list if m['id'] not in dismissed]
        dismissed_visible_count = len(messages_list) - len(visible_messages)

        # Se todas as pendências foram zeradas ou dispensadas -> estado calmo
        if not visible_messages:
            if dismissed_visible_count > 0:
                calm_text = (
                    'Você dispensou os avisos de hoje. Se quiser rever tudo, '
                    'clique em mim para restaurar o painel de pendências!'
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

        return {
            'company': company.name,
            'mood': mood,
            'total_pending_count': total_pending_count,
            'dismissed_count': dismissed_visible_count,
            'summary': {
                'overdue_count': overdue_count,
                'overdue_total': float(overdue_total),
                'pending_proposals_count': pending_proposals_count,
                'due_today_count': due_today_count,
                'broken_promises_count': broken_promises_count,
                'promises_due_today_count': promises_due_today_count,
                'concentration_alert': concentration_alert,
                'renewal_opportunity': renewal_opportunity,
            },
            'messages': visible_messages,
        }
