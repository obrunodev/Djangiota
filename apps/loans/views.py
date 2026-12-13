import math
import re
import secrets
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Exists, IntegerField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, TruncMonth
from django.http import FileResponse, Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import DeleteView, DetailView, ListView, UpdateView

from apps.customers.models import CompanyBonusPolicy, Debtor, DebtorDocument
from apps.customers.services.bonus_policy import BonusPolicyService
from apps.customers.services.credit_limit import CreditLimitService
from apps.shark.context import SharkPageContextBuilder
from apps.users.cache import get_cached_shark_briefing, invalidate_company_caches
from apps.users.mixins import (
    ROLES_MANAGE,
    ROLES_WRITE,
    CompanyRoleRequiredMixin,
    CompanyScopedQuerysetMixin,
    PrecountedPaginator,
    company_required,
    company_role_required,
    resolve_current_company,
    resolve_current_membership,
)
from apps.users.models import AuditLog, Company
from apps.users.services.audit import AuditLogService

from .forms import (
    BorderoCancelForm,
    BorderoEarlyPayoffForm,
    BorderoForm,
    BorderoRenegotiationForm,
    CollectionInteractionForm,
    CollectionTemplateForm,
    LoanGuarantorForm,
    PromissoryBatchSettleForm,
    PromissorySettleForm,
    ProposalRejectForm,
    parse_brl_decimal_str,
)
from .models import (
    CollectionInteraction,
    CollectionTemplate,
    Loan,
    LoanGuarantor,
    LoanPayment,
    LoanPaymentQuerySet,
    PaymentTransaction,
)
from .services.calculator import BorderoCalculatorService, add_months
from .services.collections import (
    DEFAULT_COLLECTION_TEMPLATES,
    PLACEHOLDER_HELP,
    CollectionQueueService,
    CollectionService,
    CollectionTemplateService,
)
from .services.operations import (
    approve_proposal,
    calculate_renegotiation_summary,
    cancel_bordero,
    compute_renegotiation_quote,
    create_proposal,
    emit_bordero_directly,
    regenerate_unpaid_promissories,
    reject_proposal,
    renegotiate_bordero,
    sync_loan_guarantor,
)
from .services.payments import (
    DuplicateSettlementError,
    PromissoryPaymentService,
    calculate_early_payoff_quote,
    ensure_overdue_synced,
)
from .services.pix import PixChargeService, format_pix_key_display
from .services.reports import (
    AGING_BUCKET_SPECS,
    VALID_AGING_BUCKETS,
    WEEKDAY_HEADERS_PT,
    PortfolioReportService,
    aging_bucket_q,
    stream_csv_response,
)
from .templatetags.currency_tags import format_brl, format_brl_compact
from .utils.currency_words import currency_to_words_ptbr, date_to_words_ptbr
from .validators import ALLOWED_PROOF_CONTENT_TYPES

MAX_BATCH_SETTLE_ITEMS = 100
MONTH_PARAM_RE = re.compile(r'^(\d{4})-(0[1-9]|1[0-2])$')
MONTH_ABBR_PT = (
    '', 'Jan', 'Fev', 'Mar', 'Abr', 'Mai', 'Jun',
    'Jul', 'Ago', 'Set', 'Out', 'Nov', 'Dez',
)
MONTH_NAMES_PT = (
    '', 'Janeiro', 'Fevereiro', 'Março', 'Abril', 'Maio', 'Junho',
    'Julho', 'Agosto', 'Setembro', 'Outubro', 'Novembro', 'Dezembro',
)


def _nice_chart_ceiling(raw_max: Decimal) -> Decimal:
    """Calcula teto limpo divisível por 4 para os ticks do eixo Y do gráfico SVG."""
    if not raw_max.is_finite() or raw_max <= Decimal('0.00'):
        return Decimal('1000.00')
    if raw_max < Decimal('4.00'):
        return Decimal('4.00')
    val = float(raw_max)
    exp = math.floor(math.log10(val))
    magnitude = Decimal(10) ** exp
    normalized = raw_max / magnitude
    candidates = (
        Decimal('1'),
        Decimal('1.2'),
        Decimal('1.6'),
        Decimal('2'),
        Decimal('2.4'),
        Decimal('3.2'),
        Decimal('4'),
        Decimal('4.8'),
        Decimal('6'),
        Decimal('8'),
        Decimal('10'),
    )
    for factor in candidates:
        if normalized <= factor:
            return (factor * magnitude).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return (Decimal('10') * magnitude).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _safe_redirect_url(request, candidate: str | None, fallback_url: str) -> str:
    if candidate and url_has_allowed_host_and_scheme(
        url=candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return fallback_url


def _debtor_combobox_options(company) -> list[dict]:
    return [
        {
            'id': debtor.pk,
            'name': debtor.name,
            'document': debtor.formatted_document,
            'raw_document': debtor.document,
            'trust_score': debtor.trust_score,
            'trust_tier_label': debtor.get_trust_tier_display(),
            'is_blocked': debtor.is_blocked,
        }
        for debtor in Debtor.objects.filter(company=company).only(
            'id', 'name', 'document', 'trust_score', 'trust_tier', 'is_blocked'
        ).order_by('name', 'id')
    ]


# ---------------------------------------------------------------------------
# Simulador em tempo real (HTMX)
# ---------------------------------------------------------------------------


def _request_rbac_flags(request) -> tuple[bool, bool]:
    membership = resolve_current_membership(request)
    is_super = bool(request.user.is_authenticated and request.user.is_superuser)
    can_write = is_super or bool(membership and membership.can_write)
    can_manage = is_super or bool(membership and membership.can_manage)
    return can_write, can_manage


def _cached_portfolio_capital(company, today: date) -> Decimal:
    cached = get_cached_shark_briefing(company.pk, today)
    if cached and cached.get('capital_on_street') is not None:
        try:
            return Decimal(str(cached['capital_on_street']))
        except InvalidOperation:
            return Decimal('0.00')
    return Decimal('0.00')


@company_required
@require_POST
def loan_simulate(request):
    """Calcula prévia de Borderô, Bonificação e cronograma de Notas Promissórias via HTMX."""
    company = resolve_current_company(request)
    today = timezone.localdate()
    error_message = None
    simulation = None
    selected_debtor = None
    bonus_eval = None
    credit_eval = None

    debtor_id = request.POST.get('debtor')
    if debtor_id and debtor_id.isdigit():
        selected_debtor = (
            company.debtors.filter(pk=int(debtor_id))
            .annotate(
                has_kyc_docs=Exists(
                    DebtorDocument.objects.filter(
                        company=company,
                        debtor_id=OuterRef('pk'),
                    )
                ),
                has_overdue_nps=Exists(
                    LoanPayment.objects.filter(
                        loan__company=company,
                        loan__debtor_id=OuterRef('pk'),
                    ).overdue(today)
                ),
            )
            .first()
        )

    raw_exclude_loan = (request.POST.get('exclude_loan_id') or '').strip()
    exclude_loan_id = int(raw_exclude_loan) if raw_exclude_loan.isdigit() else None

    skip_bonus = request.POST.get('skip_bonus') in ('on', 'true', '1', 'True')
    has_guarantor_data = any(
        (request.POST.get(field) or '').strip()
        for field in (
            'guarantor-name',
            'guarantor-document',
            'guarantor-whatsapp',
            'guarantor-address',
            'guarantor-collateral_description',
        )
    )
    has_overdue_flag = bool(getattr(selected_debtor, 'has_overdue_nps', False))

    raw_amount = parse_brl_decimal_str(request.POST.get('amount_borrowed') or '')
    raw_rate = parse_brl_decimal_str(request.POST.get('interest_rate') or '0')
    raw_installments = (request.POST.get('num_installments') or '1').strip()
    raw_loan_date = (request.POST.get('loan_date') or '').strip()
    raw_first_date = (request.POST.get('first_payment_date') or '').strip()
    interest_type = request.POST.get('interest_type') or Loan.INTEREST_SIMPLE_MONTHLY
    frequency = request.POST.get('installment_frequency') or Loan.FREQ_MONTHLY

    proposed_dec = Decimal('0.00')
    amount_valid = False
    if raw_amount:
        try:
            parsed_amount = Decimal(raw_amount)
            if parsed_amount.is_finite() and parsed_amount > Decimal('0.00'):
                proposed_dec = parsed_amount
                amount_valid = True
            else:
                error_message = 'Informe um valor principal válido maior que zero.'
        except InvalidOperation:
            error_message = 'Informe um valor principal válido.'

    if selected_debtor is not None:
        credit_eval = CreditLimitService.evaluate(
            company,
            selected_debtor,
            proposed_amount=proposed_dec,
            exclude_loan_id=exclude_loan_id,
        )

    base_rate_dec = None
    try:
        parsed_rate = Decimal(raw_rate or '0')
        if parsed_rate.is_finite() and parsed_rate >= Decimal('0.00'):
            base_rate_dec = parsed_rate
        elif not error_message:
            error_message = 'Informe uma taxa de juros válida.'
    except InvalidOperation:
        if not error_message:
            error_message = 'Informe uma taxa de juros válida.'

    if base_rate_dec is not None:
        bonus_eval = BonusPolicyService.evaluate_for_debtor(
            company,
            selected_debtor,
            base_rate_dec,
            skip_bonus=skip_bonus,
            has_overdue=has_overdue_flag,
        )

    if not error_message:
        if not amount_valid or not raw_loan_date or not raw_first_date:
            error_message = 'Preencha valor principal e datas para visualizar a simulação.'
        else:
            try:
                simulation = BorderoCalculatorService.calculate(
                    amount_borrowed=proposed_dec,
                    base_interest_rate=base_rate_dec,
                    bonus_discount_rate=bonus_eval.discount_rate if bonus_eval else Decimal('0.00'),
                    num_installments=int(raw_installments or 1),
                    loan_date=date.fromisoformat(raw_loan_date),
                    first_payment_date=date.fromisoformat(raw_first_date),
                    interest_type=interest_type,
                    installment_frequency=frequency,
                )
            except (InvalidOperation, ValueError) as exc:
                error_message = str(exc)

    shark_sim_context = SharkPageContextBuilder.for_simulation_live(
        selected_debtor=selected_debtor,
        simulation=simulation,
        credit_eval=credit_eval,
        bonus_eval=bonus_eval,
        has_kyc=bool(getattr(selected_debtor, 'has_kyc_docs', True)),
        has_overdue=has_overdue_flag,
        portfolio_capital=_cached_portfolio_capital(company, today),
        has_guarantor_data=has_guarantor_data,
        is_proposal_review=request.POST.get('action') == 'approve',
        error_message=error_message,
    )

    return render(
        request,
        'loans/partials/simulation_preview.html',
        {
            'simulation': simulation,
            'error_message': error_message,
            'selected_debtor': selected_debtor,
            'bonus_eval': bonus_eval,
            'credit_eval': credit_eval,
            'shark_sim_context': shark_sim_context,
        },
    )


# ---------------------------------------------------------------------------
# Pedidos de Empréstimo (Propostas Pendentes)
# ---------------------------------------------------------------------------


@company_required
def proposal_list(request):
    """Fila de Pedidos de Empréstimo aguardando aprovação (e histórico de recusados)."""
    company = resolve_current_company(request)
    today = timezone.localdate()
    tab = request.GET.get('tab', 'pending')

    summary = Loan.objects.filter(
        company=company,
        status__in=[Loan.STATUS_PENDING_APPROVAL, Loan.STATUS_REJECTED],
    ).aggregate(
        pending_count=Count('id', filter=Q(status=Loan.STATUS_PENDING_APPROVAL)),
        pending_volume=Sum('amount_borrowed', filter=Q(status=Loan.STATUS_PENDING_APPROVAL)),
        rejected_count=Count('id', filter=Q(status=Loan.STATUS_REJECTED)),
    )
    pending_count = summary['pending_count'] or 0
    pending_volume = (summary['pending_volume'] or Decimal('0.00')).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    rejected_count = summary['rejected_count'] or 0
    request._nav_pending_proposals_count = pending_count

    overdue_subquery = (
        LoanPayment.objects.filter(loan__company=company, loan__debtor_id=OuterRef('debtor_id'))
        .overdue(today)
        .values('loan__debtor_id')
        .annotate(c=Count('id'))
        .values('c')
        .order_by()[:1]
    )

    target_status = (
        Loan.STATUS_REJECTED if tab == 'rejected' else Loan.STATUS_PENDING_APPROVAL
    )
    ordering = ('requested_at', 'id') if tab != 'rejected' else ('-reviewed_at', '-id')
    proposals_qs = (
        Loan.objects.filter(company=company, status=target_status)
        .select_related('debtor', 'reviewed_by')
        .annotate(
            debtor_overdue_count=Coalesce(
                Subquery(overdue_subquery, output_field=IntegerField()), Value(0)
            )
        )
        .order_by(*ordering)
    )
    total_for_tab = rejected_count if tab == 'rejected' else pending_count
    page_obj = PrecountedPaginator(
        proposals_qs, 25, total_count=total_for_tab
    ).get_page(request.GET.get('page'))

    return render(
        request,
        'loans/proposal_list.html',
        {
            'proposals': page_obj,
            'page_obj': page_obj,
            'is_paginated': page_obj.has_other_pages(),
            'tab': tab,
            'pending_count': pending_count,
            'pending_volume': pending_volume,
            'rejected_count': rejected_count,
        },
    )


@company_role_required(*ROLES_WRITE)
def proposal_create(request):
    """Registra um novo Pedido de Empréstimo na fila pendente."""
    company = resolve_current_company(request)
    initial = {}
    debtor_param = request.GET.get('debtor')
    if debtor_param and debtor_param.isdigit():
        if company.debtors.filter(pk=int(debtor_param)).exists():
            initial['debtor'] = int(debtor_param)

    form = BorderoForm(request.POST or None, company=company, initial=initial)
    guarantor_form = LoanGuarantorForm(request.POST or None)
    if request.method == 'POST':
        form_ok = form.is_valid()
        guarantor_ok = guarantor_form.is_valid()
        if form_ok and guarantor_ok:
            cd = form.cleaned_data
            bonus_eval = BonusPolicyService.evaluate_for_debtor(
                company,
                cd['debtor'],
                cd['interest_rate'],
                skip_bonus=cd.get('skip_bonus', False),
            )
            try:
                with transaction.atomic():
                    proposal = create_proposal(
                        company=company,
                        debtor=cd['debtor'],
                        amount_borrowed=cd['amount_borrowed'],
                        interest_rate=cd['interest_rate'],
                        bonus_discount_rate=bonus_eval.discount_rate,
                        bonus_rule_label=bonus_eval.rule_label if bonus_eval.eligible else '',
                        num_installments=cd['num_installments'],
                        loan_date=cd['loan_date'],
                        first_payment_date=cd['first_payment_date'],
                        interest_type=cd['interest_type'],
                        installment_frequency=cd['installment_frequency'],
                        late_fee_percent=cd['late_fee_percent'],
                        daily_interest_percent=cd['daily_interest_percent'],
                        purpose=cd['purpose'],
                        notes=cd['notes'],
                        allow_credit_limit_override=cd.get('override_credit_limit', False),
                        guarantor_data=guarantor_form.to_guarantor_data(),
                    )
                    AuditLogService.log(
                        company=company,
                        actor=request.user,
                        action=AuditLog.ACTION_PROPOSAL_CREATED,
                        target_type='loan',
                        target_id=proposal.pk,
                        target_label=f'{proposal.display_code} — {proposal.debtor.name}',
                        after={
                            'amount_borrowed': proposal.amount_borrowed,
                            'interest_rate': proposal.interest_rate,
                            'num_installments': proposal.num_installments,
                        },
                        request=request,
                    )
            except ValidationError as exc:
                form.add_error(None, exc.message if hasattr(exc, 'message') else str(exc))
            else:
                messages.success(
                    request,
                    f'Pedido {proposal.display_code} registrado na fila de aprovação!',
                )
                return redirect('proposal-list')

    return render(
        request,
        'loans/loan_form.html',
        {
            'form': form,
            'guarantor_form': guarantor_form,
            'title': 'Novo Pedido de Empréstimo',
            'subtitle': (
                'O pedido ficará na fila pendente até sua aprovação para emissão do borderô.'
            ),
            'submit_label': 'Registrar pedido pendente',
            'cancel_url': reverse_lazy('proposal-list'),
            'is_proposal_mode': True,
            'debtor_options': _debtor_combobox_options(company),
        },
    )


@company_role_required(*ROLES_MANAGE)
def proposal_review(request, pk):
    """Analisa um Pedido Pendente: permite ajustar e aprovar (gerando Borderô) ou recusar."""
    company = resolve_current_company(request)
    proposal = get_object_or_404(
        Loan.objects.select_related('debtor', 'guarantor').annotate(
            debtor_has_kyc=Exists(
                DebtorDocument.objects.filter(
                    company=company,
                    debtor_id=OuterRef('debtor_id'),
                )
            )
        ),
        pk=pk,
        company=company,
        status=Loan.STATUS_PENDING_APPROVAL,
    )
    today = timezone.localdate()
    debtor_overdue_count = (
        LoanPayment.objects.filter(
            loan__company=company,
            loan__debtor=proposal.debtor,
        )
        .overdue(today)
        .count()
    )

    try:
        existing_guarantor = proposal.guarantor
    except LoanGuarantor.DoesNotExist:
        existing_guarantor = None

    is_approve_post = request.method == 'POST' and request.POST.get('action') == 'approve'
    review_form = BorderoForm(
        request.POST if is_approve_post else None,
        instance=proposal,
        company=company,
        allow_debtor_change=False,
    )
    guarantor_form = LoanGuarantorForm(
        request.POST if is_approve_post else None,
        instance=existing_guarantor,
    )
    reject_form = ProposalRejectForm(
        request.POST if request.POST.get('action') == 'reject' else None
    )

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'approve':
            review_ok = review_form.is_valid()
            guarantor_ok = guarantor_form.is_valid()
            if review_ok and guarantor_ok:
                cd = review_form.cleaned_data
                bonus_eval = BonusPolicyService.evaluate_for_debtor(
                    company,
                    proposal.debtor,
                    cd['interest_rate'],
                    skip_bonus=cd.get('skip_bonus', False),
                    reference_date=today,
                    has_overdue=debtor_overdue_count > 0,
                )
                try:
                    with transaction.atomic():
                        approved = approve_proposal(
                            proposal,
                            user=request.user,
                            overrides={
                                'amount_borrowed': cd['amount_borrowed'],
                                'interest_rate': cd['interest_rate'],
                                'bonus_discount_rate': bonus_eval.discount_rate,
                                'bonus_rule_label': (
                                    bonus_eval.rule_label if bonus_eval.eligible else ''
                                ),
                                'interest_type': cd['interest_type'],
                                'installment_frequency': cd['installment_frequency'],
                                'num_installments': cd['num_installments'],
                                'loan_date': cd['loan_date'],
                                'first_payment_date': cd['first_payment_date'],
                                'late_fee_percent': cd['late_fee_percent'],
                                'daily_interest_percent': cd['daily_interest_percent'],
                                'purpose': cd['purpose'],
                                'notes': cd['notes'],
                            },
                            allow_credit_limit_override=cd.get('override_credit_limit', False),
                            guarantor_data=guarantor_form.to_guarantor_data(),
                        )
                        AuditLogService.log(
                            company=company,
                            actor=request.user,
                            action=AuditLog.ACTION_PROPOSAL_APPROVED,
                            target_type='loan',
                            target_id=approved.pk,
                            target_label=f'{approved.display_code} — {approved.debtor.name}',
                            before={'status': Loan.STATUS_PENDING_APPROVAL},
                            after={
                                'status': approved.status,
                                'code': approved.code,
                                'amount_borrowed': approved.amount_borrowed,
                                'effective_interest_rate': approved.effective_interest_rate,
                                'final_amount': approved.final_amount,
                                'num_installments': approved.num_installments,
                            },
                            request=request,
                        )
                except ValidationError as exc:
                    review_form.add_error(
                        None, exc.message if hasattr(exc, 'message') else str(exc)
                    )
                else:
                    messages.success(
                        request,
                        f'Pedido aprovado! Borderô {approved.code} emitido com '
                        f'{approved.num_installments} nota(s) promissória(s).',
                    )
                    return redirect('loan-detail', pk=approved.pk)

        elif action == 'reject' and reject_form.is_valid():
            try:
                with transaction.atomic():
                    reject_proposal(
                        proposal,
                        user=request.user,
                        reason=reject_form.cleaned_data['rejection_reason'],
                    )
                    AuditLogService.log(
                        company=company,
                        actor=request.user,
                        action=AuditLog.ACTION_PROPOSAL_REJECTED,
                        target_type='loan',
                        target_id=proposal.pk,
                        target_label=f'{proposal.display_code} — {proposal.debtor.name}',
                        before={'status': Loan.STATUS_PENDING_APPROVAL},
                        after={
                            'status': Loan.STATUS_REJECTED,
                            'reason': reject_form.cleaned_data['rejection_reason'],
                        },
                        request=request,
                    )
            except ValidationError as exc:
                reject_form.add_error(
                    None, exc.message if hasattr(exc, 'message') else str(exc)
                )
            else:
                messages.info(
                    request,
                    f'Pedido de {proposal.debtor.name} recusado e movido para o histórico.',
                )
                return redirect('proposal-list')

    bonus_eval = BonusPolicyService.evaluate_for_debtor(
        company,
        proposal.debtor,
        proposal.interest_rate,
        reference_date=today,
        has_overdue=debtor_overdue_count > 0,
    )
    simulation = None
    simulation_error = None
    try:
        simulation = BorderoCalculatorService.calculate(
            amount_borrowed=proposal.amount_borrowed,
            base_interest_rate=proposal.interest_rate,
            bonus_discount_rate=bonus_eval.discount_rate,
            num_installments=proposal.num_installments,
            loan_date=proposal.loan_date,
            first_payment_date=proposal.first_payment_date,
            interest_type=proposal.interest_type,
            installment_frequency=proposal.installment_frequency,
        )
    except (InvalidOperation, ValueError) as exc:
        simulation_error = str(exc)

    credit_eval = CreditLimitService.evaluate(
        company,
        proposal.debtor,
        proposed_amount=proposal.amount_borrowed,
    )
    shark_sim_context = SharkPageContextBuilder.for_simulation_live(
        selected_debtor=proposal.debtor,
        simulation=simulation,
        credit_eval=credit_eval,
        bonus_eval=bonus_eval,
        has_kyc=bool(getattr(proposal, 'debtor_has_kyc', True)),
        has_overdue=debtor_overdue_count > 0,
        portfolio_capital=_cached_portfolio_capital(company, today),
        has_guarantor_data=bool(existing_guarantor and existing_guarantor.has_any_data),
        is_proposal_review=True,
        error_message=simulation_error,
    )

    return render(
        request,
        'loans/proposal_review.html',
        {
            'proposal': proposal,
            'review_form': review_form,
            'guarantor_form': guarantor_form,
            'reject_form': reject_form,
            'simulation': simulation,
            'simulation_error': simulation_error,
            'bonus_eval': bonus_eval,
            'credit_eval': credit_eval,
            'debtor_overdue_count': debtor_overdue_count,
            'shark_sim_context': shark_sim_context,
        },
    )


# ---------------------------------------------------------------------------
# Borderôs (CRUD e Detalhes)
# ---------------------------------------------------------------------------


def _build_loan_list_queryset(company, params):
    queryset = Loan.objects.filter(company=company).select_related('debtor', 'parent_loan')

    status = (params.get('status') or '').strip()
    if status:
        queryset = queryset.filter(status=status)
    else:
        queryset = queryset.exclude(status=Loan.STATUS_PENDING_APPROVAL)

    origin = (params.get('origin') or '').strip()
    if origin in {Loan.ORIGIN_NEW, Loan.ORIGIN_RENEGOTIATION}:
        queryset = queryset.filter(origin_type=origin)

    debtor = (params.get('debtor') or '').strip()
    if debtor and debtor.isdigit():
        queryset = queryset.filter(debtor_id=int(debtor))

    search = (params.get('search') or '').strip()
    if search:
        queryset = queryset.filter(
            Q(code__icontains=search)
            | Q(debtor__name__icontains=search)
            | Q(purpose__icontains=search)
            | Q(notes__icontains=search)
        )

    return queryset


class LoanListView(CompanyScopedQuerysetMixin, ListView):
    """Lista os Borderôs formalizados da empresa ativa."""

    model = Loan
    template_name = 'loans/loan_list.html'
    context_object_name = 'loans'
    paginate_by = 20

    def get_queryset(self):
        company = self.get_current_company()
        ensure_overdue_synced(company)
        return _build_loan_list_queryset(company, self.request.GET)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        company = self.get_current_company()
        two_places = Decimal('0.01')

        formalized_statuses = [
            Loan.STATUS_ACTIVE,
            Loan.STATUS_OVERDUE,
            Loan.STATUS_PAID,
            Loan.STATUS_RENEGOTIATED,
        ]
        loan_summary = Loan.objects.filter(
            company=company,
            status__in=formalized_statuses,
        ).aggregate(
            total_borrowed=Sum(
                'amount_borrowed',
                filter=Q(origin_type=Loan.ORIGIN_NEW),
            ),
            total_renegotiated=Sum(
                'amount_borrowed',
                filter=Q(origin_type=Loan.ORIGIN_RENEGOTIATION),
            ),
            total_with_interest=Sum(
                'final_amount',
                filter=Q(status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE, Loan.STATUS_PAID]),
            ),
            active_loans=Count(
                'id', filter=Q(status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE])
            ),
        )
        context['total_borrowed'] = (loan_summary['total_borrowed'] or Decimal('0.00')).quantize(
            two_places, rounding=ROUND_HALF_UP
        )
        context['total_renegotiated'] = (
            loan_summary['total_renegotiated'] or Decimal('0.00')
        ).quantize(two_places, rounding=ROUND_HALF_UP)
        context['total_with_interest'] = (
            loan_summary['total_with_interest'] or Decimal('0.00')
        ).quantize(two_places, rounding=ROUND_HALF_UP)
        context['total_paid'] = (
            LoanPayment.objects.filter(
                loan__company=company,
                paid_amount__isnull=False,
            ).aggregate(total=Sum('paid_amount'))['total']
            or Decimal('0.00')
        ).quantize(two_places, rounding=ROUND_HALF_UP)
        context['active_loans'] = loan_summary['active_loans'] or 0
        context['status_choices'] = [
            choice for choice in Loan.STATUS_CHOICES if choice[0] != Loan.STATUS_PENDING_APPROVAL
        ]
        context['origin_choices'] = Loan.ORIGIN_TYPE_CHOICES
        return context


class LoanDetailView(CompanyScopedQuerysetMixin, DetailView):
    """Detalhes do Borderô e relação de Notas Promissórias."""

    model = Loan
    template_name = 'loans/loan_detail.html'
    context_object_name = 'loan'

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .select_related(
                'debtor',
                'guarantor',
                'reviewed_by',
                'cancelled_by',
                'parent_loan',
                'renegotiated_by',
            )
            .annotate(
                has_collection_interactions=Exists(
                    CollectionInteraction.objects.filter(
                        company_id=OuterRef('company_id'),
                        payment__loan_id=OuterRef('pk'),
                    )
                )
            )
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        loan = self.object
        payments = list(loan.payments.all().order_by('installment_number'))
        renegotiations = (
            list(loan.renegotiations.all().order_by('-created_at', '-id'))
            if loan.status == Loan.STATUS_RENEGOTIATED
            else []
        )

        paid_amount = sum(
            (p.paid_amount for p in payments if p.paid_amount is not None), Decimal('0.00')
        )
        paid_installments = sum(1 for p in payments if p.status == LoanPayment.STATUS_PAID)
        pending_installments = sum(1 for p in payments if p.is_open)
        cancelled_installments = sum(
            1 for p in payments if p.status == LoanPayment.STATUS_CANCELLED
        )
        has_paid_installments = any(
            p.status in {LoanPayment.STATUS_PAID, LoanPayment.STATUS_PARTIALLY_PAID}
            or (p.paid_amount is not None and p.paid_amount > Decimal('0.00'))
            for p in payments
        )
        can_be_deleted = (
            loan.status not in {Loan.STATUS_PAID, Loan.STATUS_RENEGOTIATED}
            and not loan.is_renegotiation
            and not has_paid_installments
            and not renegotiations
        )
        can_be_renegotiated = loan.can_be_renegotiated and pending_installments > 0
        can_early_payoff = loan.can_early_payoff and pending_installments > 0
        has_amortization_breakdown = any(p.principal_part > Decimal('0.00') for p in payments)
        if loan.status in {
            Loan.STATUS_PAID,
            Loan.STATUS_CANCELLED,
            Loan.STATUS_REJECTED,
            Loan.STATUS_RENEGOTIATED,
        }:
            remaining_amount = Decimal('0.00')
        elif loan.status == Loan.STATUS_PENDING_APPROVAL:
            remaining_amount = loan.final_amount
        else:
            remaining_amount = sum(
                (p.remaining_amount for p in payments if p.is_open), Decimal('0.00')
            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        context['payments'] = payments
        context['renegotiations'] = renegotiations
        context['paid_amount'] = paid_amount
        context['remaining_amount'] = remaining_amount
        context['paid_installments'] = paid_installments
        context['pending_installments'] = pending_installments
        context['cancelled_installments'] = cancelled_installments
        context['can_be_deleted'] = can_be_deleted
        context['can_be_renegotiated'] = can_be_renegotiated
        context['can_early_payoff'] = can_early_payoff
        context['has_amortization_breakdown'] = has_amortization_breakdown
        context['has_printable_promissories'] = any(
            p.status != LoanPayment.STATUS_CANCELLED for p in payments
        )
        context['cancel_form'] = BorderoCancelForm()

        transactions = list(
            PaymentTransaction.objects.filter(payment__loan=loan)
            .select_related('payment', 'recorded_by', 'reversed_by')
            .order_by('-paid_at', '-created_at', '-id')
        )
        for tx in transactions:
            tx.payment.loan = loan
        context['transactions'] = transactions
        context['active_transactions_count'] = sum(1 for t in transactions if t.is_active)

        last_tx_id = self.request.session.pop('last_receipt_tx_id', None)
        recent_tx = None
        if last_tx_id:
            recent_tx = next(
                (t for t in transactions if t.pk == last_tx_id and t.is_active),
                None,
            )
            if recent_tx is None and loan.parent_loan_id:
                recent_tx = (
                    PaymentTransaction.objects.filter(
                        pk=last_tx_id,
                        company_id=loan.company_id,
                        payment__loan_id=loan.parent_loan_id,
                        reversed_at__isnull=True,
                    )
                    .select_related('payment', 'payment__loan', 'payment__loan__debtor')
                    .first()
                )
        context['recent_receipt_tx'] = recent_tx

        if getattr(loan, 'has_collection_interactions', False):
            collection_interactions = list(
                CollectionInteraction.objects.filter(
                    company_id=loan.company_id,
                    payment__loan=loan,
                )
                .select_related('payment', 'created_by')
                .order_by('-created_at', '-id')[:30]
            )
            for ci in collection_interactions:
                if ci.payment_id:
                    ci.payment.loan = loan
                ci.debtor = loan.debtor
        else:
            collection_interactions = []
        context['collection_interactions'] = collection_interactions
        can_write, can_manage = _request_rbac_flags(self.request)
        context['shark_page_context'] = SharkPageContextBuilder.for_loan_detail(
            loan=loan,
            payments=payments,
            remaining_amount=remaining_amount,
            paid_installments=paid_installments,
            pending_installments=pending_installments,
            can_be_renegotiated=can_be_renegotiated,
            can_early_payoff=can_early_payoff,
            collection_interactions=collection_interactions,
            recent_receipt_tx=recent_tx,
            can_write=can_write,
            can_manage=can_manage,
        )
        return context


@company_role_required(*ROLES_MANAGE)
def loan_create(request):
    """Emissão direta de Borderô formalizado com geração automática de Notas Promissórias."""
    company = resolve_current_company(request)
    initial = {}
    debtor_param = request.GET.get('debtor')
    if debtor_param and debtor_param.isdigit():
        if company.debtors.filter(pk=int(debtor_param)).exists():
            initial['debtor'] = int(debtor_param)

    form = BorderoForm(request.POST or None, company=company, initial=initial)
    guarantor_form = LoanGuarantorForm(request.POST or None)
    if request.method == 'POST':
        form_ok = form.is_valid()
        guarantor_ok = guarantor_form.is_valid()
        if form_ok and guarantor_ok:
            cd = form.cleaned_data
            bonus_eval = BonusPolicyService.evaluate_for_debtor(
                company,
                cd['debtor'],
                cd['interest_rate'],
                skip_bonus=cd.get('skip_bonus', False),
            )
            try:
                with transaction.atomic():
                    bordero = emit_bordero_directly(
                        company=company,
                        debtor=cd['debtor'],
                        user=request.user,
                        amount_borrowed=cd['amount_borrowed'],
                        interest_rate=cd['interest_rate'],
                        bonus_discount_rate=bonus_eval.discount_rate,
                        bonus_rule_label=bonus_eval.rule_label if bonus_eval.eligible else '',
                        num_installments=cd['num_installments'],
                        loan_date=cd['loan_date'],
                        first_payment_date=cd['first_payment_date'],
                        interest_type=cd['interest_type'],
                        installment_frequency=cd['installment_frequency'],
                        late_fee_percent=cd['late_fee_percent'],
                        daily_interest_percent=cd['daily_interest_percent'],
                        purpose=cd['purpose'],
                        notes=cd['notes'],
                        allow_credit_limit_override=cd.get('override_credit_limit', False),
                        guarantor_data=guarantor_form.to_guarantor_data(),
                    )
                    AuditLogService.log(
                        company=company,
                        actor=request.user,
                        action=AuditLog.ACTION_BORDERO_EMITTED,
                        target_type='loan',
                        target_id=bordero.pk,
                        target_label=f'{bordero.display_code} — {bordero.debtor.name}',
                        after={
                            'code': bordero.code,
                            'amount_borrowed': bordero.amount_borrowed,
                            'effective_interest_rate': bordero.effective_interest_rate,
                            'final_amount': bordero.final_amount,
                            'num_installments': bordero.num_installments,
                        },
                        request=request,
                    )
            except ValidationError as exc:
                form.add_error(None, exc.message if hasattr(exc, 'message') else str(exc))
            else:
                messages.success(
                    request,
                    f'Borderô {bordero.code} emitido com {bordero.num_installments} '
                    'nota(s) promissória(s)!',
                )
                return redirect('loan-detail', pk=bordero.pk)

    return render(
        request,
        'loans/loan_form.html',
        {
            'form': form,
            'guarantor_form': guarantor_form,
            'title': 'Emitir Novo Borderô',
            'subtitle': 'Formaliza o crédito imediatamente e gera todas as notas promissórias.',
            'submit_label': 'Emitir borderô e promissórias',
            'cancel_url': reverse_lazy('loan-list'),
            'is_proposal_mode': False,
            'debtor_options': _debtor_combobox_options(company),
        },
    )


class LoanUpdateView(CompanyRoleRequiredMixin, CompanyScopedQuerysetMixin, UpdateView):
    """Edita um Borderô (protege valores/parcelas caso já existam pagamentos)."""

    allowed_roles = ROLES_MANAGE
    model = Loan
    form_class = BorderoForm
    template_name = 'loans/loan_form.html'

    def get_queryset(self):
        return super().get_queryset().select_related('guarantor')

    def _get_guarantor_instance(self):
        try:
            return self.object.guarantor
        except LoanGuarantor.DoesNotExist:
            return None

    def _reject_inactive_bordero(self, loan):
        if loan.status in {
            Loan.STATUS_CANCELLED,
            Loan.STATUS_REJECTED,
            Loan.STATUS_RENEGOTIATED,
        }:
            messages.error(
                self.request,
                f'O borderô {loan.display_code} está {loan.get_status_display().lower()} '
                'e não pode ser editado.',
            )
            return redirect('loan-detail', pk=loan.pk)
        return None

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        blocked = self._reject_inactive_bordero(self.object)
        if blocked is not None:
            return blocked
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        blocked = self._reject_inactive_bordero(self.object)
        if blocked is not None:
            return blocked
        # Captura estado anterior ANTES de form.is_valid() mutar self.object in-place
        self._before_snapshot = {
            'amount_borrowed': self.object.amount_borrowed,
            'interest_rate': self.object.interest_rate,
            'num_installments': self.object.num_installments,
            'late_fee_percent': self.object.late_fee_percent,
            'daily_interest_percent': self.object.daily_interest_percent,
            'purpose': self.object.purpose,
        }
        form = self.get_form()
        guarantor_form = LoanGuarantorForm(
            request.POST,
            instance=self._get_guarantor_instance(),
        )
        self._bound_guarantor_form = guarantor_form
        form_ok = form.is_valid()
        guarantor_ok = guarantor_form.is_valid()
        if form_ok and guarantor_ok:
            return self.form_valid(form)
        return self.form_invalid(form)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['company'] = self.get_current_company()
        return kwargs

    def _log_bordero_update(self, loan, before_snapshot):
        AuditLogService.log(
            company=self.get_current_company(),
            actor=self.request.user,
            action=AuditLog.ACTION_BORDERO_UPDATED,
            target_type='loan',
            target_id=loan.pk,
            target_label=f'{loan.display_code} — {loan.debtor.name}',
            before=before_snapshot,
            after={
                'amount_borrowed': loan.amount_borrowed,
                'interest_rate': loan.interest_rate,
                'num_installments': loan.num_installments,
                'late_fee_percent': loan.late_fee_percent,
                'daily_interest_percent': loan.daily_interest_percent,
                'purpose': loan.purpose,
            },
            request=self.request,
        )

    def form_valid(self, form):
        before_snapshot = getattr(self, '_before_snapshot', {})
        loan = form.save(commit=False)
        guarantor_form = getattr(self, '_bound_guarantor_form', None)
        guarantor_data = (
            guarantor_form.to_guarantor_data()
            if guarantor_form is not None and guarantor_form.is_valid()
            else None
        )
        if form.is_structurally_locked:
            with transaction.atomic():
                loan.save(
                    update_fields=[
                        'late_fee_percent',
                        'daily_interest_percent',
                        'purpose',
                        'notes',
                        'updated_at',
                    ]
                )
                sync_loan_guarantor(loan, guarantor_data)
                self._log_bordero_update(loan, before_snapshot)
            messages.success(
                self.request,
                f'Observações, encargos e garantias do borderô {loan.display_code} atualizados.',
            )
        else:
            bonus_eval = BonusPolicyService.evaluate_for_debtor(
                self.get_current_company(),
                loan.debtor,
                loan.interest_rate,
                skip_bonus=form.cleaned_data.get('skip_bonus', False),
            )
            loan.bonus_discount_rate = bonus_eval.discount_rate
            loan.bonus_rule_label = bonus_eval.rule_label if bonus_eval.eligible else ''
            allow_override = form.cleaned_data.get('override_credit_limit', False)
            if loan.status != Loan.STATUS_PENDING_APPROVAL:
                try:
                    with transaction.atomic():
                        regenerate_unpaid_promissories(
                            loan,
                            allow_credit_limit_override=allow_override,
                        )
                        sync_loan_guarantor(loan, guarantor_data)
                        self._log_bordero_update(loan, before_snapshot)
                except ValidationError as exc:
                    form.add_error(None, exc.message if hasattr(exc, 'message') else str(exc))
                    return self.form_invalid(form)
            else:
                try:
                    CreditLimitService.validate_credit_limit(
                        self.get_current_company(),
                        loan.debtor,
                        loan.amount_borrowed,
                        allow_override=allow_override,
                    )
                except ValidationError as exc:
                    form.add_error(None, exc.message if hasattr(exc, 'message') else str(exc))
                    return self.form_invalid(form)
                with transaction.atomic():
                    loan.save()
                    sync_loan_guarantor(loan, guarantor_data)
                    self._log_bordero_update(loan, before_snapshot)
                invalidate_company_caches(loan.company_id)
            messages.success(
                self.request,
                f'Borderô {loan.display_code} atualizado com sucesso!',
            )
        self.object = loan
        return redirect('loan-detail', pk=loan.pk)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        bound_guarantor = getattr(self, '_bound_guarantor_form', None)
        context['guarantor_form'] = (
            bound_guarantor
            if bound_guarantor is not None
            else LoanGuarantorForm(instance=self._get_guarantor_instance())
        )
        context['title'] = f'Editar {self.object.display_code}'
        if self.object.is_renegotiation:
            context['subtitle'] = (
                'Este borderô foi originado de renegociação; apenas encargos de atraso, '
                'finalidade, observações e avalista/garantias podem ser alterados.'
            )
        elif self.object.has_paid_installments:
            context['subtitle'] = (
                'Este borderô já possui baixas registradas; apenas encargos, observações '
                'e avalista/garantias podem ser alterados.'
            )
        else:
            context['subtitle'] = (
                'Ajuste as condições do borderô. As notas promissórias em aberto '
                'serão recalculadas.'
            )
        context['submit_label'] = 'Salvar alterações'
        context['cancel_url'] = reverse_lazy('loan-detail', kwargs={'pk': self.object.pk})
        company = self.get_current_company()
        is_locked = bool(context['form'].is_structurally_locked)
        context['debtor_options'] = [] if is_locked else _debtor_combobox_options(company)
        return context


class LoanDeleteView(CompanyRoleRequiredMixin, CompanyScopedQuerysetMixin, DeleteView):
    """Exclui Borderô ou Pedido da empresa ativa (bloqueado se houver recebimentos)."""

    allowed_roles = ROLES_MANAGE
    model = Loan
    template_name = 'loans/loan_confirm_delete.html'
    success_url = reverse_lazy('loan-list')

    @staticmethod
    def _delete_block_reason(loan: Loan, paid_count: int) -> str:
        if loan.status == Loan.STATUS_RENEGOTIATED:
            return (
                f'O borderô {loan.display_code} foi encerrado por renegociação e é mantido '
                'para preservação da trilha de auditoria do acordo.'
            )
        if loan.is_renegotiation:
            return (
                f'O borderô {loan.display_code} foi originado de uma renegociação e não pode '
                'ser excluído fisicamente. Utilize o Cancelamento Formal na página do borderô.'
            )
        if loan.renegotiations.exists():
            return (
                f'O borderô {loan.display_code} possui acordos vinculados e não pode ser '
                'excluído.'
            )
        return (
            f'O borderô {loan.display_code} possui {paid_count} nota(s) promissória(s) '
            'paga(s) ou parcial(is) e não pode ser excluído. Estorne as baixas ou utilize '
            'o cancelamento formal.'
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        loan = self.object
        paid_count = loan.payments.filter(
            Q(status__in=[LoanPayment.STATUS_PAID, LoanPayment.STATUS_PARTIALLY_PAID])
            | Q(paid_amount__gt=Decimal('0.00'))
        ).count()
        can_delete = loan.can_be_deleted
        context['can_delete'] = can_delete
        context['promissories_count'] = loan.payments.count()
        context['paid_promissories_count'] = paid_count
        context['delete_block_reason'] = (
            '' if can_delete else self._delete_block_reason(loan, paid_count)
        )
        return context

    def form_valid(self, form):
        if not self.object.can_be_deleted:
            paid_count = self.object.payments.filter(
                Q(status__in=[LoanPayment.STATUS_PAID, LoanPayment.STATUS_PARTIALLY_PAID])
                | Q(paid_amount__gt=Decimal('0.00'))
            ).count()
            messages.error(
                self.request,
                self._delete_block_reason(self.object, paid_count),
            )
            return redirect('loan-detail', pk=self.object.pk)
        code = self.object.display_code
        loan_pk = self.object.pk
        debtor_name = self.object.debtor.name
        amount_borrowed = self.object.amount_borrowed
        company = self.get_current_company()
        company_id = self.object.company_id
        with transaction.atomic():
            payment_ids = list(self.object.payments.values_list('pk', flat=True))
            if payment_ids:
                CollectionService.close_open_promises_for_payments(
                    payment_ids,
                    resolution=CollectionInteraction.RESOLUTION_CANCELLED,
                )
            response = super().form_valid(form)
            AuditLogService.log(
                company=company,
                actor=self.request.user,
                action=AuditLog.ACTION_BORDERO_DELETED,
                target_type='loan',
                target_id=loan_pk,
                target_label=f'{code} — {debtor_name}',
                before={'code': code, 'amount_borrowed': amount_borrowed},
                request=self.request,
            )
        messages.success(self.request, f'{code} excluído com sucesso.')
        invalidate_company_caches(company_id)
        return response


@company_role_required(*ROLES_MANAGE)
@require_POST
def bordero_cancel(request, pk):
    """Cancela formalmente um Borderô em aberto/atraso preservando a trilha contábil."""
    company = resolve_current_company(request)
    loan = get_object_or_404(Loan.objects.select_related('debtor'), pk=pk, company=company)
    form = BorderoCancelForm(request.POST)

    if not form.is_valid():
        for field_errors in form.errors.values():
            for err in field_errors:
                messages.error(request, err)
        return redirect('loan-detail', pk=loan.pk)

    prev_status = loan.status
    try:
        with transaction.atomic():
            cancel_bordero(
                loan,
                user=request.user,
                reason=form.cleaned_data['cancellation_reason'],
            )
            AuditLogService.log(
                company=company,
                actor=request.user,
                action=AuditLog.ACTION_BORDERO_CANCELLED,
                target_type='loan',
                target_id=loan.pk,
                target_label=f'{loan.display_code} — {loan.debtor.name}',
                before={'status': prev_status},
                after={
                    'status': Loan.STATUS_CANCELLED,
                    'reason': form.cleaned_data['cancellation_reason'],
                },
                request=request,
            )
    except ValidationError as exc:
        messages.error(request, exc.message if hasattr(exc, 'message') else str(exc))
    else:
        messages.warning(
            request,
            f'Borderô {loan.display_code} cancelado formalmente. As notas promissórias em aberto '
            'foram marcadas como canceladas.',
        )
    return redirect('loan-detail', pk=loan.pk)


def _build_renegotiation_preview_context(
    loan: Loan,
    *,
    loan_date: date | None,
    charges_amount: Decimal,
    discount_amount: Decimal,
    entry_amount: Decimal,
    interest_rate: Decimal,
    num_installments: int,
    first_payment_date: date | None,
    interest_type: str,
    installment_frequency: str,
    summary=None,
) -> dict:
    ref_date = loan_date or timezone.localdate()
    if summary is None or summary.reference_date != ref_date:
        summary = calculate_renegotiation_summary(loan, reference_date=ref_date)
    quote = None
    simulation = None
    error_message = None

    try:
        quote = compute_renegotiation_quote(
            summary,
            charges_amount=charges_amount,
            discount_amount=discount_amount,
            entry_amount=entry_amount,
        )
        if not loan_date or not first_payment_date:
            error_message = 'Informe a data do acordo e o 1º vencimento para simular.'
        else:
            simulation = BorderoCalculatorService.calculate(
                amount_borrowed=quote.financed_principal,
                base_interest_rate=interest_rate,
                bonus_discount_rate=Decimal('0.00'),
                num_installments=num_installments,
                loan_date=loan_date,
                first_payment_date=first_payment_date,
                interest_type=interest_type,
                installment_frequency=installment_frequency,
            )
    except (ValidationError, InvalidOperation, ValueError) as exc:
        error_message = exc.message if hasattr(exc, 'message') else str(exc)

    return {
        'original_loan': loan,
        'summary': summary,
        'quote': quote,
        'simulation': simulation,
        'error_message': error_message,
    }


def _parse_renegotiation_preview_from_post(loan: Loan, post_data, *, today: date) -> dict:
    try:
        raw_loan_date = (post_data.get('loan_date') or '').strip()
        raw_first_date = (post_data.get('first_payment_date') or '').strip()
        loan_date = date.fromisoformat(raw_loan_date) if raw_loan_date else today
        first_date = date.fromisoformat(raw_first_date) if raw_first_date else None
        charges = Decimal(parse_brl_decimal_str(post_data.get('charges_amount') or '0') or '0')
        discount = Decimal(parse_brl_decimal_str(post_data.get('discount_amount') or '0') or '0')
        entry = Decimal(parse_brl_decimal_str(post_data.get('entry_amount') or '0') or '0')
        rate = Decimal(parse_brl_decimal_str(post_data.get('interest_rate') or '0') or '0')
        installments = int((post_data.get('num_installments') or '1').strip())
        interest_type = post_data.get('interest_type') or loan.interest_type
        frequency = post_data.get('installment_frequency') or loan.installment_frequency
    except (InvalidOperation, ValueError):
        return {
            'original_loan': loan,
            'summary': calculate_renegotiation_summary(loan, reference_date=today),
            'quote': None,
            'simulation': None,
            'error_message': 'Verifique os valores informados para atualizar a simulação.',
        }

    return _build_renegotiation_preview_context(
        loan,
        loan_date=loan_date,
        charges_amount=charges,
        discount_amount=discount,
        entry_amount=entry,
        interest_rate=rate,
        num_installments=installments,
        first_payment_date=first_date,
        interest_type=interest_type,
        installment_frequency=frequency,
    )


@company_role_required(*ROLES_MANAGE)
@require_POST
def bordero_renegotiate_simulate(request, pk):
    """Simulador ao vivo (HTMX) das condições de renegociação de um Borderô."""
    company = resolve_current_company(request)
    loan = get_object_or_404(
        Loan.objects.select_related('debtor'),
        pk=pk,
        company=company,
    )
    if not loan.can_be_renegotiated:
        return render(
            request,
            'loans/partials/renegotiation_preview.html',
            {
                'original_loan': loan,
                'summary': calculate_renegotiation_summary(loan),
                'quote': None,
                'simulation': None,
                'error_message': 'Este borderô não está mais elegível para renegociação.',
            },
        )

    preview_ctx = _parse_renegotiation_preview_from_post(
        loan,
        request.POST,
        today=timezone.localdate(),
    )
    return render(request, 'loans/partials/renegotiation_preview.html', preview_ctx)


@company_role_required(*ROLES_MANAGE)
def bordero_renegotiate(request, pk):
    """Fluxo formal e atômico de renegociação / refinanciamento de um Borderô."""
    company = resolve_current_company(request)
    loan = get_object_or_404(
        Loan.objects.select_related('debtor'),
        pk=pk,
        company=company,
    )
    today = timezone.localdate()
    summary = calculate_renegotiation_summary(loan, reference_date=today)

    if (
        not loan.can_be_renegotiated
        or summary.open_installments_count <= 0
        or summary.open_balance <= Decimal('0.00')
    ):
        messages.warning(
            request,
            f'O borderô {loan.display_code} não possui saldo em aberto elegível para '
            'renegociação.',
        )
        return redirect('loan-detail', pk=loan.pk)

    default_installments = max(summary.open_installments_count, 3)
    default_frequency = (
        Loan.FREQ_MONTHLY
        if loan.installment_frequency == Loan.FREQ_SINGLE
        else loan.installment_frequency
    )
    initial = {
        'loan_date': today.isoformat(),
        'charges_amount': summary.suggested_charges,
        'discount_amount': Decimal('0.00'),
        'entry_amount': Decimal('0.00'),
        'entry_payment_method': LoanPayment.METHOD_PIX,
        'interest_type': loan.interest_type,
        'interest_rate': loan.interest_rate,
        'installment_frequency': default_frequency,
        'num_installments': default_installments,
        'first_payment_date': (today + timedelta(days=30)).isoformat(),
        'late_fee_percent': loan.late_fee_percent,
        'daily_interest_percent': loan.daily_interest_percent,
    }

    submitted_cd = None
    form = BorderoRenegotiationForm(request.POST or None, initial=initial)
    if request.method == 'POST' and form.is_valid():
        submitted_cd = dict(form.cleaned_data)
        try:
            with transaction.atomic():
                result = renegotiate_bordero(
                    loan,
                    user=request.user,
                    loan_date=submitted_cd['loan_date'],
                    first_payment_date=submitted_cd['first_payment_date'],
                    interest_rate=submitted_cd['interest_rate'],
                    num_installments=submitted_cd['num_installments'],
                    interest_type=submitted_cd['interest_type'],
                    installment_frequency=submitted_cd['installment_frequency'],
                    charges_amount=submitted_cd['charges_amount'],
                    discount_amount=submitted_cd['discount_amount'],
                    entry_amount=submitted_cd['entry_amount'],
                    entry_payment_method=submitted_cd['entry_payment_method'],
                    late_fee_percent=submitted_cd['late_fee_percent'],
                    daily_interest_percent=submitted_cd['daily_interest_percent'],
                    notes=submitted_cd['notes'],
                )
                AuditLogService.log(
                    company=company,
                    actor=request.user,
                    action=AuditLog.ACTION_BORDERO_RENEGOTIATED,
                    target_type='loan',
                    target_id=loan.pk,
                    target_label=f'{loan.display_code} → {result.new_loan.code}',
                    before={
                        'original_loan': loan.display_code,
                        'open_balance': result.open_balance,
                    },
                    after={
                        'child_code': result.new_loan.code,
                        'amount_borrowed': result.financed_principal,
                        'entry_amount': result.entry_amount,
                        'num_installments': result.new_loan.num_installments,
                    },
                    request=request,
                )
        except ValidationError as exc:
            form.add_error(None, exc.message if hasattr(exc, 'message') else str(exc))
        else:
            if result.entry_transaction is not None:
                request.session['last_receipt_tx_id'] = result.entry_transaction.pk
            entry_msg = (
                f' Entrada de {format_brl(result.entry_amount)} registrada '
                f'(Recibo {result.entry_transaction.display_code}).'
                if result.entry_transaction is not None
                else ''
            )
            messages.success(
                request,
                f'Renegociação concluída! Borderô {loan.display_code} marcado como Renegociado '
                f'e novo contrato {result.new_loan.code} emitido '
                f'({result.new_loan.num_installments}x).{entry_msg}',
            )
            return redirect('loan-detail', pk=result.new_loan.pk)

    if submitted_cd is not None:
        preview_ctx = _build_renegotiation_preview_context(
            loan,
            loan_date=submitted_cd['loan_date'],
            charges_amount=submitted_cd['charges_amount'],
            discount_amount=submitted_cd['discount_amount'],
            entry_amount=submitted_cd['entry_amount'],
            interest_rate=submitted_cd['interest_rate'],
            num_installments=submitted_cd['num_installments'],
            first_payment_date=submitted_cd['first_payment_date'],
            interest_type=submitted_cd['interest_type'],
            installment_frequency=submitted_cd['installment_frequency'],
            summary=summary if submitted_cd['loan_date'] == today else None,
        )
    elif form.is_bound:
        preview_ctx = _parse_renegotiation_preview_from_post(loan, request.POST, today=today)
    else:
        preview_ctx = _build_renegotiation_preview_context(
            loan,
            loan_date=today,
            charges_amount=summary.suggested_charges,
            discount_amount=Decimal('0.00'),
            entry_amount=Decimal('0.00'),
            interest_rate=loan.interest_rate,
            num_installments=default_installments,
            first_payment_date=today + timedelta(days=30),
            interest_type=loan.interest_type,
            installment_frequency=default_frequency,
            summary=summary,
        )

    return render(
        request,
        'loans/loan_renegotiate.html',
        {
            'original_loan': loan,
            'form': form,
            **preview_ctx,
        },
    )


@company_role_required(*ROLES_MANAGE)
@require_POST
def bordero_early_payoff_simulate(request, pk):
    """Simulador ao vivo (HTMX) da quitação antecipada com desconto proporcional de juros."""
    company = resolve_current_company(request)
    loan = get_object_or_404(
        Loan.objects.select_related('debtor'),
        pk=pk,
        company=company,
    )
    if not loan.can_early_payoff:
        return render(
            request,
            'loans/partials/early_payoff_preview.html',
            {
                'loan': loan,
                'quote': None,
                'error_message': 'Este borderô não está mais elegível para quitação antecipada.',
            },
        )

    today = timezone.localdate()
    raw_date = (request.POST.get('payoff_date') or '').strip()
    try:
        payoff_date = date.fromisoformat(raw_date) if raw_date else today
    except ValueError:
        return render(
            request,
            'loans/partials/early_payoff_preview.html',
            {
                'loan': loan,
                'quote': None,
                'error_message': 'Informe uma data de quitação válida.',
            },
        )

    include_fees = request.POST.get('include_overdue_fees') in ('on', 'true', '1', 'True')
    quote = calculate_early_payoff_quote(
        loan,
        payoff_date=payoff_date,
        include_overdue_fees=include_fees,
    )
    error_message = (
        'Este borderô não possui notas promissórias em aberto.'
        if quote.open_installments_count <= 0
        else None
    )
    return render(
        request,
        'loans/partials/early_payoff_preview.html',
        {
            'loan': loan,
            'quote': quote,
            'error_message': error_message,
        },
    )


@company_role_required(*ROLES_MANAGE)
def bordero_early_payoff(request, pk):
    """Tela de simulação e liquidação antecipada integral de um Borderô."""
    company = resolve_current_company(request)
    loan = get_object_or_404(
        Loan.objects.select_related('debtor'),
        pk=pk,
        company=company,
    )
    today = timezone.localdate()
    initial_quote = calculate_early_payoff_quote(
        loan,
        payoff_date=today,
        include_overdue_fees=True,
    )
    if not loan.can_early_payoff or initial_quote.open_installments_count <= 0:
        messages.warning(
            request,
            f'O borderô {loan.display_code} não possui parcelas em aberto para quitação '
            'antecipada.',
        )
        return redirect('loan-detail', pk=loan.pk)

    initial = {
        'payoff_date': today.isoformat(),
        'payment_method': LoanPayment.METHOD_PIX,
        'include_overdue_fees': True,
    }
    submitted_cd = None
    form = BorderoEarlyPayoffForm(request.POST or None, initial=initial)
    if request.method == 'POST' and form.is_valid():
        submitted_cd = dict(form.cleaned_data)
        try:
            with transaction.atomic():
                result = PromissoryPaymentService.early_payoff(
                    loan=loan,
                    payoff_date=submitted_cd['payoff_date'],
                    payment_method=submitted_cd['payment_method'],
                    include_overdue_fees=bool(submitted_cd.get('include_overdue_fees')),
                    notes=submitted_cd.get('notes', ''),
                    user=request.user,
                )
                AuditLogService.log(
                    company=company,
                    actor=request.user,
                    action=AuditLog.ACTION_BORDERO_EARLY_PAYOFF,
                    target_type='loan',
                    target_id=loan.pk,
                    target_label=f'{loan.display_code} — {loan.debtor.name}',
                    after={
                        'settled_count': result.settled_count,
                        'payoff_amount': result.total_paid,
                        'discount_amount': result.total_discount,
                    },
                    request=request,
                )
        except ValidationError as exc:
            form.add_error(None, exc.message if hasattr(exc, 'message') else str(exc))
        else:
            if len(result.transactions) == 1:
                request.session['last_receipt_tx_id'] = result.transactions[0].pk
            discount_suffix = (
                f' | Desconto antecipação: {format_brl(result.total_discount)}'
                if result.total_discount > Decimal('0.00')
                else ''
            )
            trust_suffix = ''
            if result.total_trust_delta != 0:
                sign = '+' if result.total_trust_delta > 0 else ''
                trust_suffix = f' | Rating: {sign}{result.total_trust_delta} pts'
            messages.success(
                request,
                f'Quitação antecipada concluída! Borderô {loan.display_code} 100% liquidado '
                f'({result.settled_count} nota(s) • Total recebido: '
                f'{format_brl(result.total_paid)}{discount_suffix}{trust_suffix}).',
            )
            return redirect('loan-detail', pk=loan.pk)

    if submitted_cd is not None:
        quote = calculate_early_payoff_quote(
            loan,
            payoff_date=submitted_cd['payoff_date'],
            include_overdue_fees=bool(submitted_cd.get('include_overdue_fees')),
        )
    else:
        quote = initial_quote

    return render(
        request,
        'loans/loan_early_payoff.html',
        {
            'loan': loan,
            'form': form,
            'quote': quote,
            'error_message': None,
        },
    )


# ---------------------------------------------------------------------------
# Central e Baixa de Notas Promissórias
# ---------------------------------------------------------------------------


def _build_promissory_list_context(company, params, today):
    in_7_days = today + timedelta(days=7)
    base_qs = (
        LoanPayment.objects.filter(loan__company=company)
        .exclude(status=LoanPayment.STATUS_CANCELLED)
        .select_related('loan', 'loan__debtor')
    )

    raw_tab = params.get('tab')
    search = (params.get('search') or '').strip()
    raw_month = (params.get('month') or '').strip()
    raw_aging = (params.get('aging') or '').strip()
    aging_filter = raw_aging if raw_aging in VALID_AGING_BUCKETS else ''
    aging_label_map = {code: label for code, label, _ in AGING_BUCKET_SPECS}
    aging_label = aging_label_map.get(aging_filter, '')

    month_filter = ''
    month_label = ''
    month_match = MONTH_PARAM_RE.match(raw_month)
    if month_match:
        year_num = int(month_match.group(1))
        month_num = int(month_match.group(2))
        if 1900 <= year_num <= 2100:
            try:
                m_start = date(year_num, month_num, 1)
                m_end = add_months(m_start, 1)
            except ValueError:
                pass
            else:
                month_filter = f'{year_num:04d}-{month_num:02d}'
                month_label = f'{MONTH_NAMES_PT[month_num]}/{year_num}'
                tx_in_month = PaymentTransaction.objects.filter(
                    payment_id=OuterRef('pk'),
                    reversed_at__isnull=True,
                    paid_at__gte=m_start,
                    paid_at__lt=m_end,
                )
                base_qs = base_qs.filter(
                    Q(due_date__gte=m_start, due_date__lt=m_end)
                    | Exists(tx_in_month)
                )

    tab = raw_tab or ('overdue' if aging_filter else ('all' if month_filter else 'open'))

    if search:
        base_qs = base_qs.filter(
            Q(promissory_code__icontains=search)
            | Q(loan__code__icontains=search)
            | Q(loan__debtor__name__icontains=search)
        )

    active_loan_q = Q(loan__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE])
    all_valid_q = Q(
        loan__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE, Loan.STATUS_PAID]
    ) | Q(status=LoanPayment.STATUS_PAID)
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
    next_7_days_q = active_loan_q & Q(
        status__in=[LoanPayment.STATUS_PENDING, LoanPayment.STATUS_PARTIALLY_PAID],
        due_date__gte=today,
        due_date__lte=in_7_days,
    )

    if aging_filter:
        bucket_q = aging_bucket_q(aging_filter, today)
        if bucket_q is not None:
            overdue_q = overdue_q & Q(due_date__lt=today) & bucket_q

    return {
        'base_qs': base_qs,
        'tab': tab,
        'search': search,
        'month_filter': month_filter,
        'month_label': month_label,
        'aging_filter': aging_filter,
        'aging_label': aging_label,
        'all_valid_q': all_valid_q,
        'open_q': open_q,
        'overdue_q': overdue_q,
        'due_today_q': due_today_q,
        'next_7_days_q': next_7_days_q,
    }


def _select_promissory_tab_queryset(ctx: dict):
    base_qs = ctx['base_qs']
    tab = ctx['tab']
    if tab == 'all':
        return 'all', base_qs.filter(ctx['all_valid_q']).order_by('due_date', 'id')
    if tab == 'overdue':
        return 'overdue', base_qs.filter(ctx['overdue_q']).order_by('due_date', 'id')
    if tab == 'due_today':
        return 'due_today', base_qs.filter(ctx['due_today_q']).order_by('due_date', 'id')
    if tab == 'next_7_days':
        return 'next_7_days', base_qs.filter(ctx['next_7_days_q']).order_by('due_date', 'id')
    if tab == 'paid':
        return 'paid', base_qs.filter(status=LoanPayment.STATUS_PAID).order_by('-paid_date', '-id')
    return 'open', base_qs.filter(ctx['open_q']).order_by('due_date', 'id')


@company_required
def promissory_list(request):
    """Central de Contas a Receber: todas as Notas Promissórias da carteira."""
    company = resolve_current_company(request)
    ensure_overdue_synced(company)
    today = timezone.localdate()

    pctx = _build_promissory_list_context(company, request.GET, today)
    base_qs = pctx['base_qs']
    counts = base_qs.aggregate(
        all=Count('id', filter=pctx['all_valid_q']),
        open=Count('id', filter=pctx['open_q']),
        overdue=Count('id', filter=pctx['overdue_q']),
        due_today=Count('id', filter=pctx['due_today_q']),
        next_7_days=Count('id', filter=pctx['next_7_days_q']),
        paid=Count('id', filter=Q(status=LoanPayment.STATUS_PAID)),
    )
    if not pctx['search'] and not pctx['month_filter'] and not pctx['aging_filter']:
        request._nav_overdue_promissories_count = counts['overdue'] or 0

    tab, promissories_qs = _select_promissory_tab_queryset(pctx)
    tab_total = counts.get(tab) or 0

    page_obj = PrecountedPaginator(
        promissories_qs, 25, total_count=tab_total
    ).get_page(request.GET.get('page'))

    recent_receipt_tx = None
    last_tx_id = request.session.pop('last_receipt_tx_id', None)
    if last_tx_id:
        recent_receipt_tx = (
            PaymentTransaction.objects.filter(
                pk=last_tx_id,
                company=company,
                reversed_at__isnull=True,
            )
            .select_related('payment', 'payment__loan', 'payment__loan__debtor')
            .first()
        )

    can_write, _ = _request_rbac_flags(request)
    shark_page_context = SharkPageContextBuilder.for_promissory_list(
        tab=tab,
        counts=counts,
        promissories=page_obj,
        recent_receipt_tx=recent_receipt_tx,
        can_write=can_write,
    )

    return render(
        request,
        'loans/promissory_list.html',
        {
            'promissories': page_obj,
            'page_obj': page_obj,
            'is_paginated': page_obj.has_other_pages(),
            'tab': tab,
            'search': pctx['search'],
            'month_filter': pctx['month_filter'],
            'month_label': pctx['month_label'],
            'aging_filter': pctx['aging_filter'],
            'aging_label': pctx['aging_label'],
            'counts': counts,
            'today': today,
            'today_iso': today.isoformat(),
            'payment_method_choices': LoanPayment.PAYMENT_METHOD_CHOICES,
            'recent_receipt_tx': recent_receipt_tx,
            'shark_page_context': shark_page_context,
        },
    )


@company_role_required(*ROLES_WRITE)
@require_POST
def promissory_batch_settle(request):
    """Quita em lote múltiplas Notas Promissórias em aberto selecionadas na Central."""
    company = resolve_current_company(request)
    redirect_url = _safe_redirect_url(
        request,
        request.POST.get('next'),
        reverse('promissory-list'),
    )

    raw_ids = request.POST.getlist('payment_ids')
    unique_ids: list[int] = []
    seen: set[int] = set()
    for raw_id in raw_ids:
        raw_str = str(raw_id).strip()
        if raw_str.isdigit():
            pid = int(raw_str)
            if pid > 0 and pid not in seen:
                seen.add(pid)
                unique_ids.append(pid)

    if not unique_ids:
        messages.warning(request, 'Selecione ao menos uma nota promissória em aberto para baixar.')
        return redirect(redirect_url)

    if len(unique_ids) > MAX_BATCH_SETTLE_ITEMS:
        messages.error(
            request,
            f'O limite máximo é de {MAX_BATCH_SETTLE_ITEMS} notas promissórias por lote.',
        )
        return redirect(redirect_url)

    form = PromissoryBatchSettleForm(request.POST)
    if not form.is_valid():
        for field_errors in form.errors.values():
            for err in field_errors:
                messages.error(request, err)
        return redirect(redirect_url)

    cd = form.cleaned_data
    paid_date = cd['paid_date']
    payment_method = cd['payment_method']
    apply_suggested_fees = bool(cd.get('apply_suggested_fees'))
    notes = (cd.get('notes') or '').strip()

    settled_count = 0
    total_received = Decimal('0.00')
    two_places = Decimal('0.01')

    with transaction.atomic():
        # Pré-trava na ordem canônica (Company -> Loan -> LoanPayment -> Debtor) por PK crescente
        # para eliminar TOCTOU e deadlocks AB-BA sob concorrência no PostgreSQL
        Company.objects.select_for_update(no_key=True).filter(pk=company.pk).values_list(
            'pk', flat=True
        ).first()
        open_filter = LoanPayment.objects.filter(
            pk__in=unique_ids,
            loan__company=company,
            loan__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE],
            status__in=[
                LoanPayment.STATUS_PENDING,
                LoanPayment.STATUS_OVERDUE,
                LoanPayment.STATUS_PARTIALLY_PAID,
            ],
        )
        # Obtém referências antes de travar os borderôs e promissórias elegíveis
        candidate_refs = list(
            LoanPayment.objects.filter(pk__in=unique_ids, loan__company=company).values_list(
                'loan_id', 'loan__debtor_id'
            )
        )
        loan_ids = sorted({loan_id for loan_id, _ in candidate_refs})
        debtor_ids = sorted({debtor_id for _, debtor_id in candidate_refs})

        if loan_ids:
            list(
                Loan.objects.filter(pk__in=loan_ids, company=company)
                .order_by('pk')
                .select_for_update(no_key=True)
                .values_list('pk', flat=True)
            )
        payments = list(
            open_filter.select_for_update(no_key=True, of=('self',))
            .select_related('loan', 'loan__debtor')
            .order_by('pk')
        )
        if debtor_ids:
            list(
                Debtor.objects.filter(pk__in=debtor_ids, company=company)
                .order_by('pk')
                .select_for_update(no_key=True)
                .values_list('pk', flat=True)
            )

        for payment in payments:
            if not payment.is_open or payment.loan.status not in {
                Loan.STATUS_ACTIVE,
                Loan.STATUS_OVERDUE,
            }:
                continue
            if apply_suggested_fees:
                pending_fee = payment.pending_suggested_fee(reference_date=paid_date)
                target_fee = (payment.late_fee_amount + pending_fee).quantize(
                    two_places, rounding=ROUND_HALF_UP
                )
                amount_to_receive = payment.estimated_total_to_pay(reference_date=paid_date)
            else:
                target_fee = payment.late_fee_amount
                amount_to_receive = payment.remaining_amount

            if amount_to_receive <= Decimal('0.00'):
                continue

            try:
                res = PromissoryPaymentService.settle(
                    payment=payment,
                    received_amount=amount_to_receive,
                    paid_date=paid_date,
                    late_fee_amount=target_fee,
                    payment_method=payment_method,
                    notes=notes,
                    user=request.user,
                )
            except ValidationError:
                continue
            settled_count += 1
            total_received += res.amount_received_now

        if settled_count > 0:
            AuditLogService.log(
                company=company,
                actor=request.user,
                action=AuditLog.ACTION_PROMISSORY_BATCH_SETTLED,
                target_type='payment',
                target_id=','.join(str(pid) for pid in unique_ids[:10]),
                target_label=f'Baixa em lote ({settled_count} nota(s))',
                after={
                    'settled_count': settled_count,
                    'total_received': total_received,
                    'payment_method': payment_method,
                },
                request=request,
            )

    skipped_count = len(unique_ids) - settled_count
    if settled_count > 0:
        noun = (
            'nota promissória quitada' if settled_count == 1 else 'notas promissórias quitadas'
        )
        suffix = (
            f' ({skipped_count} ignorada(s) por já estarem encerradas).'
            if skipped_count > 0
            else '.'
        )
        messages.success(
            request,
            f'Baixa em lote concluída: {settled_count} {noun} totalizando '
            f'{format_brl(total_received)}{suffix}',
        )
    else:
        messages.warning(
            request,
            'Nenhuma das notas promissórias selecionadas estava elegível para baixa em lote.',
        )

    return redirect(redirect_url)


@company_role_required(*ROLES_WRITE)
@never_cache
def promissory_settle(request, pk):
    """Baixa individual (total ou parcial) de uma Nota Promissória (página completa ou modal)."""
    company = resolve_current_company(request)
    is_modal = request.headers.get('HX-Request') == 'true' and (
        request.GET.get('modal') == '1' or request.POST.get('modal') == '1'
    )
    payment = get_object_or_404(
        LoanPayment.objects.select_related('loan', 'loan__debtor', 'loan__company'),
        pk=pk,
        loan__company=company,
    )
    raw_next = request.POST.get('next') or request.GET.get('next')
    fallback_url = (
        reverse('promissory-list')
        if is_modal
        else reverse('loan-detail', args=(payment.loan_id,))
    )
    redirect_url = _safe_redirect_url(request, raw_next, fallback_url)

    if not payment.is_open:
        notice = f'A Nota Promissória {payment.display_code} não está mais em aberto.'
        if is_modal:
            return render(
                request,
                'loans/partials/promissory_settle_modal.html',
                {
                    'payment': payment,
                    'loan': payment.loan,
                    'closed_notice': notice,
                    'next_url': redirect_url,
                },
            )
        messages.info(request, notice)
        return redirect(redirect_url)

    today = timezone.localdate()
    suggested_fee = payment.pending_suggested_fee(reference_date=today)
    initial_fee = (payment.late_fee_amount + suggested_fee).quantize(Decimal('0.01'))
    remaining_with_fee = payment.estimated_total_to_pay(reference_date=today)

    if request.method == 'POST':
        form = PromissorySettleForm(request.POST, request.FILES)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                with transaction.atomic():
                    result = PromissoryPaymentService.settle(
                        payment=payment,
                        received_amount=cd['received_amount'],
                        paid_date=cd['paid_date'],
                        late_fee_amount=cd['late_fee_amount'],
                        discount_amount=cd['discount_amount'],
                        payment_method=cd['payment_method'],
                        notes=cd['notes'],
                        proof_file=cd.get('proof_file'),
                        user=request.user,
                        idempotency_key=cd.get('idempotency_token') or None,
                    )
                    AuditLogService.log(
                        company=company,
                        actor=request.user,
                        action=AuditLog.ACTION_PROMISSORY_SETTLED,
                        target_type='payment',
                        target_id=payment.pk,
                        target_label=f'{payment.display_code} — {payment.loan.debtor.name}',
                        after={
                            'received_amount': result.amount_received_now,
                            'payment_method': cd['payment_method'],
                            'status': (
                                LoanPayment.STATUS_PAID
                                if result.was_fully_paid
                                else LoanPayment.STATUS_PARTIALLY_PAID
                            ),
                            'transaction_code': (
                                result.transaction.display_code
                                if result.transaction is not None
                                else ''
                            ),
                        },
                        request=request,
                    )
            except DuplicateSettlementError:
                messages.info(
                    request,
                    f'A baixa da Nota Promissória {payment.display_code} já foi registrada ou '
                    'está em processamento. Confira o saldo atualizado abaixo.',
                )
                if is_modal:
                    return HttpResponse(status=204, headers={'HX-Redirect': redirect_url})
                return redirect(redirect_url)
            except ValidationError as exc:
                form.add_error(None, exc.message if hasattr(exc, 'message') else str(exc))
            else:
                if result.transaction is not None:
                    request.session['last_receipt_tx_id'] = result.transaction.pk
                receipt_suffix = (
                    f' | Recibo {result.transaction.display_code}'
                    if result.transaction is not None
                    else ''
                )
                trust_suffix = ''
                if result.total_trust_delta != 0:
                    debtor = result.loan.debtor
                    sign = '+' if result.total_trust_delta > 0 else ''
                    trust_suffix = (
                        f' | Rating: {sign}{result.total_trust_delta} pts '
                        f'(Score: {debtor.trust_score} — {debtor.get_trust_tier_display()})'
                    )
                if result.loan_fully_paid:
                    messages.success(
                        request,
                        f'Nota Promissória {payment.display_code} quitada! '
                        f'Borderô {result.loan.display_code} 100% liquidado.'
                        f'{receipt_suffix}{trust_suffix}',
                    )
                elif result.was_fully_paid:
                    messages.success(
                        request,
                        f'Nota Promissória {payment.display_code} quitada!'
                        f'{receipt_suffix}{trust_suffix}',
                    )
                else:
                    messages.success(
                        request,
                        f'Pagamento parcial de {format_brl(result.amount_received_now)} '
                        f'registrado na Nota Promissória {payment.display_code}.'
                        f'{receipt_suffix}',
                    )
                if is_modal:
                    return HttpResponse(status=204, headers={'HX-Redirect': redirect_url})
                return redirect(redirect_url)
    else:
        form = PromissorySettleForm(
            initial={
                'received_amount': remaining_with_fee,
                'paid_date': today.isoformat(),
                'late_fee_amount': initial_fee,
                'discount_amount': payment.discount_amount,
                'payment_method': payment.payment_method or LoanPayment.METHOD_PIX,
                'idempotency_token': secrets.token_urlsafe(16),
            }
        )

    settle_config = {
        'amount': f'{payment.amount:.2f}',
        'alreadyPaid': f'{(payment.paid_amount or Decimal("0.00")):.2f}',
        'recordedFee': f'{payment.late_fee_amount:.2f}',
        'dueDate': payment.due_date.isoformat(),
        'lateFeePercent': f'{payment.loan.late_fee_percent:.2f}',
        'dailyInterestPercent': f'{payment.loan.daily_interest_percent:.3f}',
    }

    existing_transactions = list(
        payment.transactions.filter(reversed_at__isnull=True)
        .select_related('recorded_by')
        .order_by('-paid_at', '-created_at', '-id')
    )

    template_name = (
        'loans/partials/promissory_settle_modal.html'
        if is_modal
        else 'loans/promissory_settle_form.html'
    )
    return render(
        request,
        template_name,
        {
            'form': form,
            'payment': payment,
            'loan': payment.loan,
            'days_overdue': payment.days_overdue(today),
            'suggested_fee': suggested_fee,
            'is_modal': is_modal,
            'next_url': redirect_url,
            'settle_config': settle_config,
            'existing_transactions': existing_transactions,
        },
    )


@company_role_required(*ROLES_MANAGE)
@require_POST
def promissory_reverse(request, pk):
    """Estorna a baixa de uma Nota Promissória registrada por engano."""
    company = resolve_current_company(request)
    payment = get_object_or_404(
        LoanPayment.objects.select_related('loan', 'loan__debtor'),
        pk=pk,
        loan__company=company,
    )
    before_paid = payment.paid_amount
    before_status = payment.status
    try:
        with transaction.atomic():
            PromissoryPaymentService.reverse(payment=payment, user=request.user)
            payment.refresh_from_db()
            AuditLogService.log(
                company=company,
                actor=request.user,
                action=AuditLog.ACTION_PROMISSORY_REVERSED,
                target_type='payment',
                target_id=payment.pk,
                target_label=f'{payment.display_code} — {payment.loan.debtor.name}',
                before={'status': before_status, 'paid_amount': before_paid},
                after={'status': payment.status, 'paid_amount': payment.paid_amount},
                request=request,
            )
    except ValidationError as exc:
        messages.error(request, exc.message if hasattr(exc, 'message') else str(exc))
    else:
        messages.warning(
            request,
            f'Baixa da Nota Promissória {payment.display_code} estornada com sucesso.',
        )
    return redirect('loan-detail', pk=payment.loan_id)


# ---------------------------------------------------------------------------
# Ledger de Recebimentos, Recibo Digital, Comprovante e Estorno Granular
# ---------------------------------------------------------------------------


@company_role_required(*ROLES_MANAGE)
@require_POST
def payment_transaction_reverse(request, pk):
    """Estorna granularmente um único lançamento parcial/total preservando o ledger."""
    company = resolve_current_company(request)
    tx = get_object_or_404(
        PaymentTransaction.objects.select_related(
            'payment', 'payment__loan', 'payment__loan__debtor'
        ),
        pk=pk,
        company=company,
    )
    fallback_url = reverse('loan-detail', args=(tx.payment.loan_id,))
    redirect_url = _safe_redirect_url(request, request.POST.get('next'), fallback_url)
    try:
        with transaction.atomic():
            PromissoryPaymentService.reverse_transaction(tx=tx, user=request.user)
            AuditLogService.log(
                company=company,
                actor=request.user,
                action=AuditLog.ACTION_TRANSACTION_REVERSED,
                target_type='transaction',
                target_id=tx.pk,
                target_label=f'{tx.display_code} ({tx.payment.display_code})',
                before={'reversed_amount': tx.amount, 'status': 'paid'},
                after={'reversed_amount': tx.amount, 'status': 'cancelled'},
                request=request,
            )
    except ValidationError as exc:
        messages.error(request, exc.message if hasattr(exc, 'message') else str(exc))
    else:
        messages.warning(
            request,
            f'Lançamento {tx.display_code} ({format_brl(tx.amount)}) estornado com sucesso. '
            'Saldo e status da nota promissória foram recalculados.',
        )
    return redirect(redirect_url)


@company_required
def payment_transaction_receipt_print(request, pk):
    """Recibo formal A4 print-ready referente a um lançamento de recebimento."""
    company = resolve_current_company(request)
    tx = get_object_or_404(
        PaymentTransaction.objects.select_related(
            'payment',
            'payment__loan',
            'payment__loan__debtor',
            'company',
            'recorded_by',
            'reversed_by',
        ),
        pk=pk,
        company=company,
    )
    return render(
        request,
        'loans/print_receipt.html',
        {
            'tx': tx,
            'payment': tx.payment,
            'loan': tx.payment.loan,
            'debtor': tx.payment.loan.debtor,
            'company': tx.company,
            'amount_words': currency_to_words_ptbr(tx.amount),
            'paid_at_words': date_to_words_ptbr(tx.paid_at),
        },
    )


@company_role_required(*ROLES_WRITE)
def payment_transaction_whatsapp_redirect(request, pk):
    """Envia o link seguro do Recibo Digital diretamente no WhatsApp do sacado."""
    company = resolve_current_company(request)
    tx = get_object_or_404(
        PaymentTransaction.objects.select_related(
            'payment',
            'payment__loan',
            'payment__loan__debtor',
        ),
        pk=pk,
        company=company,
    )
    fallback_url = reverse('loan-detail', args=(tx.payment.loan_id,))
    if tx.is_reversed:
        messages.warning(
            request,
            f'O recibo {tx.display_code} foi estornado e não pode ser enviado como quitação.',
        )
        return redirect(fallback_url)

    public_url = request.build_absolute_uri(
        reverse('public-receipt-view', args=(tx.public_token,))
    )
    wa_url = tx.build_whatsapp_receipt_url(public_url=public_url)
    if not wa_url:
        messages.warning(
            request,
            f'O cliente "{tx.payment.loan.debtor.name}" não possui WhatsApp cadastrado.',
        )
        return redirect(fallback_url)
    return HttpResponseRedirect(wa_url)


@company_required
@require_GET
@never_cache
def payment_transaction_proof(request, pk):
    """Serve o comprovante anexado de forma autenticada e isolada por carteira."""
    company = resolve_current_company(request)
    tx = get_object_or_404(
        PaymentTransaction,
        pk=pk,
        company=company,
    )
    if not tx.proof_file or not tx.proof_file.name:
        raise Http404('Comprovante não encontrado.')
    try:
        file_handle = tx.proof_file.open('rb')
    except OSError as exc:
        raise Http404('Arquivo de comprovante indisponível no servidor.') from exc

    ext = tx.proof_extension
    safe_ext = ext if ext in ALLOWED_PROOF_CONTENT_TYPES else ''
    content_type = ALLOWED_PROOF_CONTENT_TYPES.get(safe_ext, 'application/octet-stream')
    as_attachment = safe_ext == ''
    safe_base = re.sub(r'[^A-Za-z0-9._-]', '-', f'comprovante-{tx.display_code}')
    safe_filename = f'{safe_base}{safe_ext}'

    response = FileResponse(
        file_handle,
        as_attachment=as_attachment,
        filename=safe_filename,
        content_type=content_type,
    )
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store, max-age=0'
    return response


def public_receipt_view(request, token):
    """Via Digital pública e segura do Recibo de Pagamento (token 192 bits + LGPD)."""
    tx = get_object_or_404(
        PaymentTransaction.objects.select_related(
            'payment',
            'payment__loan',
            'payment__loan__debtor',
            'company',
        ),
        public_token=token,
    )
    response = render(
        request,
        'loans/public_receipt.html',
        {
            'tx': tx,
            'payment': tx.payment,
            'loan': tx.payment.loan,
            'debtor': tx.payment.loan.debtor,
            'company': tx.company,
            'amount_words': currency_to_words_ptbr(tx.amount),
            'paid_at_words': date_to_words_ptbr(tx.paid_at),
        },
    )
    response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response['Cache-Control'] = 'private, no-store, max-age=0'
    response['Referrer-Policy'] = 'no-referrer'
    return response


@company_role_required(*ROLES_WRITE)
def loan_payment_create(request, loan_id):
    """Rota legada de pagamento: encaminha para a primeira Nota Promissória em aberto."""
    company = resolve_current_company(request)
    loan = get_object_or_404(Loan, id=loan_id, company=company)
    next_open = (
        loan.payments.filter(
            status__in=[
                LoanPayment.STATUS_OVERDUE,
                LoanPayment.STATUS_PARTIALLY_PAID,
                LoanPayment.STATUS_PENDING,
            ]
        )
        .order_by('installment_number')
        .first()
    )
    if next_open is None:
        messages.info(request, 'Não há notas promissórias em aberto para este borderô.')
        return redirect('loan-detail', pk=loan.pk)
    return redirect('promissory-settle', pk=next_open.pk)


# ---------------------------------------------------------------------------
# Impressão Formal (Borderô e Notas Promissórias)
# ---------------------------------------------------------------------------


@company_required
def bordero_print(request, pk):
    """Layout formal print-ready A4 do Borderô de Operação."""
    company = resolve_current_company(request)
    loan = get_object_or_404(
        Loan.objects.select_related('debtor', 'company', 'parent_loan', 'guarantor'),
        pk=pk,
        company=company,
    )
    payments = list(loan.payments.all().order_by('installment_number'))
    return render(
        request,
        'loans/print_bordero.html',
        {
            'loan': loan,
            'company': company,
            'payments': payments,
            'guarantor': loan.guarantor_info,
            'principal_words': currency_to_words_ptbr(loan.amount_borrowed),
            'final_amount_words': currency_to_words_ptbr(loan.final_amount),
            'loan_date_words': date_to_words_ptbr(loan.loan_date),
        },
    )


def _promissory_print_item(payment: LoanPayment) -> dict:
    return {
        'payment': payment,
        'amount_words': currency_to_words_ptbr(payment.amount),
        'due_date_words': date_to_words_ptbr(payment.due_date),
        'emission_date_words': date_to_words_ptbr(payment.loan.loan_date),
    }


@company_required
def promissory_print(request, pk):
    """Layout formal print-ready de uma Nota Promissória individual."""
    company = resolve_current_company(request)
    payment = get_object_or_404(
        LoanPayment.objects.select_related(
            'loan', 'loan__debtor', 'loan__company', 'loan__guarantor'
        ),
        pk=pk,
        loan__company=company,
    )
    return render(
        request,
        'loans/print_promissories.html',
        {
            'loan': payment.loan,
            'company': company,
            'guarantor': payment.loan.guarantor_info,
            'items': [_promissory_print_item(payment)],
            'document_title': f'Nota Promissória {payment.display_code}',
        },
    )


@company_required
def bordero_promissories_print(request, pk):
    """Carnê print-ready com todas as Notas Promissórias de um Borderô."""
    company = resolve_current_company(request)
    loan = get_object_or_404(
        Loan.objects.select_related('debtor', 'company', 'parent_loan', 'guarantor'),
        pk=pk,
        company=company,
    )
    payments = loan.payments.exclude(status=LoanPayment.STATUS_CANCELLED).order_by(
        'installment_number'
    )
    return render(
        request,
        'loans/print_promissories.html',
        {
            'loan': loan,
            'company': company,
            'guarantor': loan.guarantor_info,
            'items': [_promissory_print_item(p) for p in payments],
            'document_title': f'Notas Promissórias — {loan.display_code}',
        },
    )


# ---------------------------------------------------------------------------
# Portal Único do Sacado (/contrato/<token>/), Nota Promissória & WhatsApp
# ---------------------------------------------------------------------------


@require_GET
def public_bordero_portal_view(request, token):
    """Portal público seguro do Borderô (carnê completo + PIX + Recibos + Rating LGPD)."""
    loan = get_object_or_404(
        Loan.objects.select_related('debtor', 'company', 'company__bonus_policy').exclude(
            status__in=[
                Loan.STATUS_PENDING_APPROVAL,
                Loan.STATUS_REJECTED,
                Loan.STATUS_CANCELLED,
            ]
        ),
        public_token=token,
    )
    today = timezone.localdate()
    all_payments = list(loan.payments.all().order_by('installment_number', 'id'))
    active_txs = list(
        PaymentTransaction.objects.filter(
            payment__loan=loan,
            reversed_at__isnull=True,
        )
        .only(
            'id',
            'payment_id',
            'receipt_code',
            'public_token',
            'amount',
            'paid_at',
            'payment_method',
        )
        .order_by('-paid_at', '-id')
    )
    txs_by_payment: dict[int, list[PaymentTransaction]] = {}
    for tx in active_txs:
        txs_by_payment.setdefault(tx.payment_id, []).append(tx)

    for payment in all_payments:
        payment.loan = loan

    is_renegotiated_contract = loan.status == Loan.STATUS_RENEGOTIATED
    if is_renegotiated_contract:
        # Em contratos renegociados, preserva parcelas pagas e parcelas canceladas que
        # receberam entrada/pagamento (mantendo o recibo da entrada acessível ao sacado).
        payments = [
            p
            for p in all_payments
            if p.status != LoanPayment.STATUS_CANCELLED
            or (p.paid_amount is not None and p.paid_amount > Decimal('0.00'))
            or p.pk in txs_by_payment
        ]
    else:
        payments = [p for p in all_payments if p.status != LoanPayment.STATUS_CANCELLED]

    is_active_contract = loan.status in {Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE}
    open_payments = [p for p in payments if p.is_open and is_active_contract]
    overdue_payments = [p for p in open_payments if p.days_overdue(today) > 0]
    next_open_payment = (
        overdue_payments[0]
        if overdue_payments
        else (open_payments[0] if open_payments else None)
    )

    featured_pix_charge = (
        PixChargeService.for_payment(next_open_payment, reference_date=today, include_qr=True)
        if next_open_payment is not None
        else None
    )

    installment_rows = []
    for payment in payments:
        is_cancelled = payment.status == LoanPayment.STATUS_CANCELLED
        days_late = payment.days_overdue(today) if is_active_contract and not is_cancelled else 0
        suggested_fee = (
            payment.pending_suggested_fee(today)
            if is_active_contract and not is_cancelled
            else Decimal('0.00')
        )
        estimated_total = (
            payment.estimated_total_to_pay(today)
            if is_active_contract and not is_cancelled
            else Decimal('0.00')
        )
        is_next_open = next_open_payment is not None and payment.pk == next_open_payment.pk
        if is_next_open:
            pix_charge = featured_pix_charge
        elif payment.is_open and is_active_contract and not is_cancelled:
            pix_charge = PixChargeService.for_payment(
                payment, reference_date=today, include_qr=False
            )
        else:
            pix_charge = None

        installment_rows.append(
            {
                'payment': payment,
                'is_cancelled': is_cancelled,
                'days_overdue': days_late,
                'suggested_fee': suggested_fee,
                'estimated_total': estimated_total,
                'pix_charge': pix_charge,
                'receipts': txs_by_payment.get(payment.pk, []),
                'is_next_open': is_next_open,
            }
        )

    total_installments = loan.num_installments or len(payments)
    paid_installments = sum(1 for p in all_payments if p.status == LoanPayment.STATUS_PAID)
    open_installments = len(open_payments)
    overdue_installments = len(overdue_payments)
    paid_amount = sum(
        (p.paid_amount for p in all_payments if p.paid_amount is not None),
        Decimal('0.00'),
    ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    remaining_amount = (
        sum((p.remaining_amount for p in open_payments), Decimal('0.00')).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        if is_active_contract
        else Decimal('0.00')
    )
    progress_percent = (
        min(100, round((paid_installments / total_installments) * 100))
        if total_installments > 0
        else 0
    )

    gamification = BonusPolicyService.build_portal_gamification_summary(
        loan.company,
        loan.debtor,
        reference_date=today,
        has_overdue=True if overdue_installments > 0 else None,
    )

    response = render(
        request,
        'loans/public_bordero_portal.html',
        {
            'loan': loan,
            'company': loan.company,
            'debtor': loan.debtor,
            'today': today,
            'installment_rows': installment_rows,
            'total_installments': total_installments,
            'paid_installments': paid_installments,
            'open_installments': open_installments,
            'overdue_installments': overdue_installments,
            'paid_amount': paid_amount,
            'remaining_amount': remaining_amount,
            'progress_percent': progress_percent,
            'next_open_payment': next_open_payment,
            'featured_pix_charge': featured_pix_charge,
            'has_any_pix': any(row['pix_charge'] is not None for row in installment_rows),
            'gamification': gamification,
        },
    )
    response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response['Cache-Control'] = 'private, no-store, max-age=0'
    response['Referrer-Policy'] = 'no-referrer'
    return response


@company_role_required(*ROLES_MANAGE)
@require_POST
def bordero_rotate_token(request, pk):
    """Revoga o link anterior do Portal do Sacado deste borderô e gera novo token."""
    company = resolve_current_company(request)
    loan = get_object_or_404(Loan.objects.select_related('debtor'), pk=pk, company=company)
    if not loan.can_access_public_portal:
        messages.warning(
            request,
            f'O borderô {loan.display_code} não possui portal público ativo no status atual.',
        )
        return redirect('loan-detail', pk=loan.pk)
    with transaction.atomic():
        loan.rotate_public_token()
        AuditLogService.log(
            company=company,
            actor=request.user,
            action=AuditLog.ACTION_BORDERO_TOKEN_ROTATED,
            target_type='loan',
            target_id=loan.pk,
            target_label=f'{loan.display_code} — {loan.debtor.name}',
            after={'portal_token_rotated': True},
            request=request,
        )
    messages.success(
        request,
        f'Link do Portal do Cliente ({loan.display_code}) renovado! O link anterior foi revogado.',
    )
    return redirect('loan-detail', pk=loan.pk)


@company_role_required(*ROLES_WRITE)
def bordero_portal_whatsapp_redirect(request, pk):
    """Abre WhatsApp do sacado com o link seguro do carnê completo do borderô."""
    company = resolve_current_company(request)
    loan = get_object_or_404(
        Loan.objects.select_related('debtor'),
        pk=pk,
        company=company,
    )
    if not loan.can_access_public_portal:
        messages.warning(
            request,
            f'O borderô {loan.display_code} não possui portal público ativo no status atual.',
        )
        return redirect('loan-detail', pk=loan.pk)
    public_url = request.build_absolute_uri(
        reverse('public-bordero-portal', args=(loan.public_token,))
    )
    wa_url = loan.build_whatsapp_portal_url(public_url=public_url)
    if not wa_url:
        messages.warning(
            request,
            f'O cliente "{loan.debtor.name}" não possui WhatsApp cadastrado.',
        )
        return redirect('loan-detail', pk=loan.pk)
    return HttpResponseRedirect(wa_url)


def public_promissory_view(request, token):
    """Via digital pública e segura da Nota Promissória (acesso por token de 192 bits)."""
    payment = get_object_or_404(
        LoanPayment.objects.select_related('loan', 'loan__debtor', 'loan__company').exclude(
            status=LoanPayment.STATUS_CANCELLED
        ),
        public_token=token,
    )
    today = timezone.localdate()
    days_overdue = payment.days_overdue(today)
    suggested_fee = payment.pending_suggested_fee(today)
    estimated_total = payment.estimated_total_to_pay(today)
    pix_charge = PixChargeService.for_payment(payment, reference_date=today)

    response = render(
        request,
        'loans/public_promissory.html',
        {
            'payment': payment,
            'loan': payment.loan,
            'company': payment.loan.company,
            'debtor': payment.loan.debtor,
            'today': today,
            'days_overdue': days_overdue,
            'suggested_fee': suggested_fee,
            'estimated_total': estimated_total,
            'pix_charge': pix_charge,
            'amount_words': currency_to_words_ptbr(payment.amount),
            'due_date_words': date_to_words_ptbr(payment.due_date),
            'emission_date_words': date_to_words_ptbr(payment.loan.loan_date),
        },
    )
    response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response['Cache-Control'] = 'private, no-store, max-age=0'
    response['Referrer-Policy'] = 'no-referrer'
    return response


@company_role_required(*ROLES_WRITE)
def promissory_whatsapp_redirect(request, pk):
    """Monta mensagem humana com o link seguro absoluto da Nota Promissória e abre WhatsApp."""
    company = resolve_current_company(request)
    payment = get_object_or_404(
        LoanPayment.objects.select_related('loan', 'loan__debtor', 'loan__company'),
        pk=pk,
        loan__company=company,
    )
    if payment.status == LoanPayment.STATUS_CANCELLED:
        messages.warning(
            request,
            f'A Nota Promissória {payment.display_code} está cancelada e não pode ser cobrada.',
        )
        return redirect('loan-detail', pk=payment.loan_id)
    public_url = request.build_absolute_uri(
        reverse('public-promissory-view', args=(payment.public_token,))
    )
    wa_url = payment.build_whatsapp_collection_url(public_url=public_url)
    if not wa_url:
        messages.warning(
            request,
            f'O cliente "{payment.loan.debtor.name}" não possui WhatsApp cadastrado.',
        )
        return redirect('loan-detail', pk=payment.loan_id)
    CollectionService.record_whatsapp_click(
        company=company,
        payment=payment,
        user=request.user,
    )
    return HttpResponseRedirect(wa_url)


@company_role_required(*ROLES_MANAGE)
@require_POST
def promissory_rotate_token(request, pk):
    """Revoga o link público anterior e gera um novo token criptográfico."""
    company = resolve_current_company(request)
    payment = get_object_or_404(
        LoanPayment.objects.select_related('loan', 'loan__debtor'),
        pk=pk,
        loan__company=company,
    )
    if payment.status == LoanPayment.STATUS_CANCELLED:
        messages.warning(
            request,
            f'A Nota Promissória {payment.display_code} está cancelada e não possui link ativo.',
        )
        return redirect('loan-detail', pk=payment.loan_id)
    with transaction.atomic():
        payment.rotate_public_token()
        AuditLogService.log(
            company=company,
            actor=request.user,
            action=AuditLog.ACTION_PROMISSORY_TOKEN_ROTATED,
            target_type='payment',
            target_id=payment.pk,
            target_label=f'{payment.display_code} — {payment.loan.debtor.name}',
            after={'promissory_token_rotated': True},
            request=request,
        )
    messages.success(
        request,
        f'Link público da Nota Promissória {payment.display_code} renovado. '
        'O link anterior foi invalidado.',
    )
    return redirect('loan-detail', pk=payment.loan_id)


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


@company_required
def loan_dashboard(request):
    """Dashboard executivo consolidado da carteira ativa."""
    company = resolve_current_company(request)
    ensure_overdue_synced(company)
    today = timezone.localdate()
    in_7_days = today + timedelta(days=7)
    month_start = today.replace(day=1)
    two_places = Decimal('0.01')

    # 1) KPIs de promissórias agregados diretamente no SQL (sem carregar a carteira em RAM)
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
    rem_expr = LoanPaymentQuerySet.remaining_amount_expression()
    payment_stats = LoanPayment.objects.filter(loan__company=company).aggregate(
        capital_on_street=Sum(rem_expr, filter=open_q),
        overdue_total=Sum(rem_expr, filter=overdue_q),
        overdue_count=Count('id', filter=overdue_q),
        total_paid=Sum('paid_amount', filter=Q(paid_amount__isnull=False)),
    )

    capital_on_street = (payment_stats['capital_on_street'] or Decimal('0.00')).quantize(
        two_places, rounding=ROUND_HALF_UP
    )
    overdue_total = (payment_stats['overdue_total'] or Decimal('0.00')).quantize(
        two_places, rounding=ROUND_HALF_UP
    )
    overdue_count = payment_stats['overdue_count'] or 0
    total_paid_all_time = (payment_stats['total_paid'] or Decimal('0.00')).quantize(
        two_places, rounding=ROUND_HALF_UP
    )
    default_rate = (
        (overdue_total / capital_on_street * Decimal('100')).quantize(
            Decimal('0.1'), rounding=ROUND_HALF_UP
        )
        if capital_on_street > Decimal('0.00')
        else Decimal('0.0')
    )

    # 2) KPIs de borderôs, pedidos e separação Originação Nova × Renegociada em 1 query
    formalized_q = Q(
        status__in=[
            Loan.STATUS_ACTIVE,
            Loan.STATUS_OVERDUE,
            Loan.STATUS_PAID,
            Loan.STATUS_RENEGOTIATED,
        ]
    )
    active_status_q = Q(status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE])
    loan_stats = Loan.objects.filter(
        company=company,
        status__in=[
            Loan.STATUS_ACTIVE,
            Loan.STATUS_OVERDUE,
            Loan.STATUS_PAID,
            Loan.STATUS_RENEGOTIATED,
            Loan.STATUS_PENDING_APPROVAL,
        ],
    ).aggregate(
        total_active_loans=Count('id', filter=active_status_q),
        active_new_loans=Count('id', filter=active_status_q & Q(origin_type=Loan.ORIGIN_NEW)),
        active_renegotiated_loans=Count(
            'id', filter=active_status_q & Q(origin_type=Loan.ORIGIN_RENEGOTIATION)
        ),
        projected_interest=Sum('total_interest', filter=active_status_q),
        pending_proposals_count=Count('id', filter=Q(status=Loan.STATUS_PENDING_APPROVAL)),
        pending_volume=Sum('amount_borrowed', filter=Q(status=Loan.STATUS_PENDING_APPROVAL)),
        new_origination_volume=Sum(
            'amount_borrowed',
            filter=formalized_q & Q(origin_type=Loan.ORIGIN_NEW),
        ),
        new_origination_count=Count(
            'id',
            filter=formalized_q & Q(origin_type=Loan.ORIGIN_NEW),
        ),
        new_origination_month=Sum(
            'amount_borrowed',
            filter=formalized_q & Q(origin_type=Loan.ORIGIN_NEW, loan_date__gte=month_start),
        ),
        renegotiated_volume=Sum(
            'amount_borrowed',
            filter=formalized_q & Q(origin_type=Loan.ORIGIN_RENEGOTIATION),
        ),
        renegotiated_count=Count(
            'id',
            filter=formalized_q & Q(origin_type=Loan.ORIGIN_RENEGOTIATION),
        ),
        renegotiated_month=Sum(
            'amount_borrowed',
            filter=formalized_q
            & Q(origin_type=Loan.ORIGIN_RENEGOTIATION, loan_date__gte=month_start),
        ),
    )
    total_active_loans = loan_stats['total_active_loans'] or 0
    active_new_loans = loan_stats['active_new_loans'] or 0
    active_renegotiated_loans = loan_stats['active_renegotiated_loans'] or 0
    projected_interest = (loan_stats['projected_interest'] or Decimal('0.00')).quantize(
        two_places, rounding=ROUND_HALF_UP
    )
    pending_proposals_count = loan_stats['pending_proposals_count'] or 0
    pending_volume = (loan_stats['pending_volume'] or Decimal('0.00')).quantize(
        two_places, rounding=ROUND_HALF_UP
    )
    new_origination_volume = (loan_stats['new_origination_volume'] or Decimal('0.00')).quantize(
        two_places, rounding=ROUND_HALF_UP
    )
    new_origination_count = loan_stats['new_origination_count'] or 0
    new_origination_month = (loan_stats['new_origination_month'] or Decimal('0.00')).quantize(
        two_places, rounding=ROUND_HALF_UP
    )
    renegotiated_volume = (loan_stats['renegotiated_volume'] or Decimal('0.00')).quantize(
        two_places, rounding=ROUND_HALF_UP
    )
    renegotiated_count = loan_stats['renegotiated_count'] or 0
    renegotiated_month = (loan_stats['renegotiated_month'] or Decimal('0.00')).quantize(
        two_places, rounding=ROUND_HALF_UP
    )

    # Reaproveita contagens já calculadas no context processor da sidebar
    request._nav_pending_proposals_count = pending_proposals_count
    request._nav_overdue_promissories_count = overdue_count

    # 3) Listas fatiadas (apenas os registros realmente exibidos no dashboard)
    overdue_payments = (
        list(
            LoanPayment.objects.filter(loan__company=company)
            .overdue(today)
            .select_related('loan', 'loan__debtor')
            .order_by('due_date', 'id')[:8]
        )
        if overdue_count > 0
        else []
    )
    upcoming_payments = (
        list(
            LoanPayment.objects.filter(loan__company=company)
            .open_for_active_loans()
            .filter(
                status__in=[LoanPayment.STATUS_PENDING, LoanPayment.STATUS_PARTIALLY_PAID],
                due_date__gte=today,
                due_date__lte=in_7_days,
            )
            .select_related('loan', 'loan__debtor')
            .order_by('due_date', 'id')[:8]
        )
        if total_active_loans > 0
        else []
    )
    pending_proposals = (
        list(
            Loan.objects.filter(company=company, status=Loan.STATUS_PENDING_APPROVAL)
            .select_related('debtor')
            .order_by('requested_at')[:5]
        )
        if pending_proposals_count > 0
        else []
    )

    # 4) Série de 6 meses: Previsto vs. Recebido (-3m até +2m) em apenas 2 queries TruncMonth
    chart_start = add_months(month_start, -3)
    chart_end = add_months(month_start, 3)

    expected_by_month = {
        (row['month'].year, row['month'].month): (row['total'] or Decimal('0.00')).quantize(
            two_places, rounding=ROUND_HALF_UP
        )
        for row in (
            LoanPayment.objects.filter(
                loan__company=company,
                due_date__gte=chart_start,
                due_date__lt=chart_end,
            )
            .filter(
                Q(loan__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE, Loan.STATUS_PAID])
                | Q(status=LoanPayment.STATUS_PAID)
            )
            .exclude(status=LoanPayment.STATUS_CANCELLED)
            .annotate(month=TruncMonth('due_date'))
            .values('month')
            .annotate(total=Sum('amount'))
            .order_by()
        )
        if row['month'] is not None
    }
    received_by_month = {
        (row['month'].year, row['month'].month): (row['total'] or Decimal('0.00')).quantize(
            two_places, rounding=ROUND_HALF_UP
        )
        for row in (
            PaymentTransaction.objects.filter(
                company=company,
                reversed_at__isnull=True,
                paid_at__gte=chart_start,
                paid_at__lt=chart_end,
            )
            .annotate(month=TruncMonth('paid_at'))
            .values('month')
            .annotate(total=Sum('amount'))
            .order_by()
        )
        if row['month'] is not None
    }

    received_this_month = received_by_month.get(
        (month_start.year, month_start.month), Decimal('0.00')
    )

    chart_months = []
    raw_max_chart_val = Decimal('0.00')
    promissory_list_url = reverse('promissory-list')
    for idx, offset in enumerate(range(-3, 3)):
        m_start = add_months(month_start, offset)
        key = (m_start.year, m_start.month)
        expected_m = expected_by_month.get(key, Decimal('0.00'))
        received_m = received_by_month.get(key, Decimal('0.00'))
        raw_max_chart_val = max(raw_max_chart_val, expected_m, received_m)
        month_key = f'{m_start.year:04d}-{m_start.month:02d}'
        if expected_m > Decimal('0.00'):
            realization_pct = int(
                min(
                    Decimal('999'),
                    (received_m / expected_m * Decimal('100')).quantize(
                        Decimal('1'), rounding=ROUND_HALF_UP
                    ),
                )
            )
        else:
            realization_pct = 100 if received_m > Decimal('0.00') else 0

        chart_months.append(
            {
                'index': idx,
                'label': f'{MONTH_ABBR_PT[m_start.month]}/{str(m_start.year)[2:]}',
                'full_label': f'{MONTH_NAMES_PT[m_start.month]}/{m_start.year}',
                'month_key': month_key,
                'is_current': offset == 0,
                'expected': expected_m,
                'received': received_m,
                'expected_brl': format_brl(expected_m),
                'received_brl': format_brl(received_m),
                'realization_pct': realization_pct,
                'url': f'{promissory_list_url}?month={month_key}',
            }
        )

    nice_max = _nice_chart_ceiling(raw_max_chart_val)
    plot_left = 68.0
    plot_width = 516.0
    plot_top = 16.0
    plot_bottom = 176.0
    plot_height = plot_bottom - plot_top
    slot_w = plot_width / 6.0
    bar_w = 22.0

    chart_y_ticks = []
    for step in range(5):
        frac = Decimal(step) / Decimal(4)
        tick_val = (nice_max * frac).quantize(two_places, rounding=ROUND_HALF_UP)
        tick_y = plot_bottom - (plot_height * float(frac))
        chart_y_ticks.append(
            {
                'y': f'{tick_y:.1f}',
                'label': format_brl_compact(tick_val),
                'is_zero': step == 0,
            }
        )

    chart_payload = []
    for entry in chart_months:
        exp_ratio = float(entry['expected'] / nice_max) if nice_max > 0 else 0.0
        rec_ratio = float(entry['received'] / nice_max) if nice_max > 0 else 0.0
        exp_h = max(3.0, exp_ratio * plot_height) if entry['expected'] > 0 else 2.0
        rec_h = max(3.0, rec_ratio * plot_height) if entry['received'] > 0 else 2.0
        slot_x = plot_left + entry['index'] * slot_w
        center_x = slot_x + slot_w / 2.0
        entry['expected_pct'] = int(round(exp_ratio * 100))
        entry['received_pct'] = int(round(rec_ratio * 100))
        entry['slot_x'] = f'{slot_x:.1f}'
        entry['slot_w'] = f'{slot_w:.1f}'
        entry['center_x'] = f'{center_x:.1f}'
        entry['exp_x'] = f'{center_x - bar_w - 2.0:.1f}'
        entry['exp_y'] = f'{plot_bottom - exp_h:.1f}'
        entry['exp_h'] = f'{exp_h:.1f}'
        entry['rec_x'] = f'{center_x + 2.0:.1f}'
        entry['rec_y'] = f'{plot_bottom - rec_h:.1f}'
        entry['rec_h'] = f'{rec_h:.1f}'
        entry['bar_w'] = f'{bar_w:.1f}'
        chart_payload.append(
            {
                'index': entry['index'],
                'label': entry['label'],
                'full_label': entry['full_label'],
                'month_key': entry['month_key'],
                'is_current': entry['is_current'],
                'expected_brl': entry['expected_brl'],
                'received_brl': entry['received_brl'],
                'realization_pct': entry['realization_pct'],
                'url': entry['url'],
            }
        )

    # 5) Radar de Confiança (sem criar política no banco durante GET)
    top_good_payers = list(
        company.debtors.filter(trust_score__gte=700).order_by('-trust_score')[:5]
    )
    risk_debtors = list(company.debtors.filter(trust_score__lt=500).order_by('trust_score')[:5])
    try:
        bonus_policy = company.bonus_policy
    except CompanyBonusPolicy.DoesNotExist:
        bonus_policy = None

    has_debtors = bool(
        total_active_loans
        or pending_proposals_count
        or top_good_payers
        or risk_debtors
        or Debtor.objects.filter(company=company).exists()
    )

    stats = {
        'total_active_loans': total_active_loans,
        'active_new_loans': active_new_loans,
        'active_renegotiated_loans': active_renegotiated_loans,
        'pending_proposals_count': pending_proposals_count,
        'pending_volume': pending_volume,
        'capital_on_street': capital_on_street,
        'projected_interest': projected_interest,
        'received_this_month': received_this_month,
        'total_paid': total_paid_all_time,
        'overdue_count': overdue_count,
        'overdue_total': overdue_total,
        'default_rate': default_rate,
        'new_origination_volume': new_origination_volume,
        'new_origination_count': new_origination_count,
        'new_origination_month': new_origination_month,
        'renegotiated_volume': renegotiated_volume,
        'renegotiated_count': renegotiated_count,
        'renegotiated_month': renegotiated_month,
    }

    can_write, can_manage = _request_rbac_flags(request)
    shark_page_context = SharkPageContextBuilder.for_dashboard(
        company=company,
        stats=stats,
        chart_months=chart_months,
        chart_default_index=3,
        can_write=can_write,
        can_manage=can_manage,
    )

    return render(
        request,
        'loans/loan_dashboard.html',
        {
            'stats': stats,
            'pending_proposals': pending_proposals,
            'overdue_payments': overdue_payments,
            'upcoming_payments': upcoming_payments,
            'chart_months': chart_months,
            'chart_y_ticks': chart_y_ticks,
            'chart_payload': chart_payload,
            'chart_default_index': 3,
            'top_good_payers': top_good_payers,
            'risk_debtors': risk_debtors,
            'bonus_policy': bonus_policy,
            'has_debtors': has_debtors,
            'shark_page_context': shark_page_context,
        },
    )


# ---------------------------------------------------------------------------
# Busca Global / Command Palette (Ctrl+K via HTMX)
# ---------------------------------------------------------------------------


@company_required
@require_GET
@never_cache
def global_search(request):
    """Pesquisa simultaneamente Clientes, Borderôs e Notas Promissórias da carteira ativa."""
    company = resolve_current_company(request)
    query = (request.GET.get('q') or '').strip()[:80]
    debtors = []
    loans = []
    promissories = []

    if query:
        digits = re.sub(r'\D', '', query)
        debtor_q = (
            Q(name__icontains=query)
            | Q(email__icontains=query)
            | Q(document__icontains=query)
            | Q(whatsapp__icontains=query)
        )
        if len(digits) >= 3:
            debtor_q |= Q(document__icontains=digits) | Q(whatsapp__icontains=digits)

        debtors = list(
            Debtor.objects.filter(company=company)
            .filter(debtor_q)
            .only('id', 'name', 'document', 'whatsapp', 'trust_score', 'trust_tier', 'is_blocked')
            .order_by('name', 'id')[:5]
        )

        loans = list(
            Loan.objects.filter(company=company)
            .select_related('debtor')
            .filter(
                Q(code__icontains=query)
                | Q(debtor__name__icontains=query)
                | Q(purpose__icontains=query)
            )
            .only(
                'id',
                'code',
                'status',
                'amount_borrowed',
                'final_amount',
                'num_installments',
                'loan_date',
                'debtor__id',
                'debtor__name',
            )
            .order_by('-loan_date', '-id')[:5]
        )

        promissories = list(
            LoanPayment.objects.filter(loan__company=company)
            .exclude(status=LoanPayment.STATUS_CANCELLED)
            .select_related('loan', 'loan__debtor')
            .filter(
                Q(promissory_code__icontains=query)
                | Q(loan__code__icontains=query)
                | Q(loan__debtor__name__icontains=query)
            )
            .only(
                'id',
                'promissory_code',
                'installment_number',
                'due_date',
                'amount',
                'paid_amount',
                'late_fee_amount',
                'discount_amount',
                'status',
                'loan__id',
                'loan__code',
                'loan__num_installments',
                'loan__debtor__id',
                'loan__debtor__name',
            )
            .order_by('due_date', 'id')[:5]
        )

    total_results = len(debtors) + len(loans) + len(promissories)
    return render(
        request,
        'loans/partials/global_search_results.html',
        {
            'query': query,
            'debtors': debtors,
            'loans': loans,
            'promissories': promissories,
            'total_results': total_results,
        },
    )


# ---------------------------------------------------------------------------
# CRM de Cobrança: Central do Dia, Timeline, Promessas (PTP) e Templates
# ---------------------------------------------------------------------------


def _clean_return_path(request, strip_params: tuple[str, ...] = ('shark_guide',)) -> str:
    """Retorna request.get_full_path() sem parâmetros transitórios de UI (ex.: shark_guide)."""
    query = request.GET.copy()
    for param in strip_params:
        query.pop(param, None)
    qs = query.urlencode()
    return f'{request.path}?{qs}' if qs else request.path


@company_required
def collection_center(request):
    """Central de Cobrança do Dia: fila priorizada de promessas, atrasos, D0 e D-2."""
    company = resolve_current_company(request)
    ensure_overdue_synced(company)
    today = timezone.localdate()

    valid_tabs = {'all', 'promises', 'overdue', 'due_today', 'preventive', 'scheduled', 'history'}
    raw_tab = (request.GET.get('tab') or 'all').strip()
    tab = raw_tab if raw_tab in valid_tabs else 'all'
    search = (request.GET.get('search') or '').strip()

    queue = CollectionQueueService.build_daily_queue(
        company,
        reference_date=today,
        search=search,
    )

    history_page_obj = None
    if tab == 'history':
        history_qs = (
            CollectionInteraction.objects.filter(company=company)
            .select_related('debtor', 'payment', 'payment__loan', 'created_by')
            .order_by('-created_at', '-id')
        )
        if search:
            history_qs = history_qs.filter(
                Q(debtor__name__icontains=search)
                | Q(payment__promissory_code__icontains=search)
                | Q(payment__loan__code__icontains=search)
                | Q(notes__icontains=search)
            )
        history_page_obj = PrecountedPaginator(history_qs, 25).get_page(request.GET.get('page'))

    can_write, _ = _request_rbac_flags(request)
    clean_full_path = _clean_return_path(request)
    shark_page_context, guided_targets = SharkPageContextBuilder.for_collection_center(
        queue=queue,
        tab=tab,
        can_write=can_write,
        today=today,
        current_full_path=clean_full_path,
    )

    return render(
        request,
        'loans/collection_center.html',
        {
            'company': company,
            'queue': queue,
            'tab': tab,
            'search': search,
            'today': today,
            'history_interactions': history_page_obj,
            'page_obj': history_page_obj,
            'is_paginated': bool(history_page_obj and history_page_obj.has_other_pages()),
            'clean_full_path': clean_full_path,
            'next_url': clean_full_path,
            'shark_page_context': shark_page_context,
            'guided_targets': guided_targets,
        },
    )


def _collection_template_sample_context(company, category: str) -> dict[str, str]:
    today = timezone.localdate()
    if category == CollectionTemplate.CATEGORY_OVERDUE:
        sample_due = today - timedelta(days=5)
        days_late = '5'
        encargos = '• Encargos estimados por atraso: R$ 11,83'
    elif category == CollectionTemplate.CATEGORY_DUE_TODAY:
        sample_due = today
        days_late = '0'
        encargos = ''
    else:
        sample_due = today + timedelta(days=2)
        days_late = '0'
        encargos = ''

    pix_sample = (
        f'Pagamento via PIX (R$ 550,00):\n'
        f'• Chave ({company.get_pix_key_type_display() or "PIX"}): '
        f'{format_pix_key_display(company.pix_key_type, company.pix_key)}\n'
        '• PIX Copia e Cola:\n00020126...EXEMPLO-EMV...6304ABCD'
        if company.has_pix_configured
        else ''
    )
    return {
        'cliente': 'Maria Clara Silva',
        'valor': 'R$ 550,00',
        'vencimento': sample_due.strftime('%d/%m/%Y'),
        'parcela': '2 de 4',
        'bordero': 'BRD-2026-0012',
        'dias_atraso': days_late,
        'encargos': encargos,
        'pix': pix_sample,
        'link': 'https://djangiota.local/promissoria/exemplo-token-seguro/',
    }


@company_role_required(*ROLES_MANAGE)
def collection_templates_manage(request):
    """Configuração de templates de mensagens de cobrança por carteira."""
    company = resolve_current_company(request)
    valid_categories = {code for code, _ in CollectionTemplate.CATEGORY_CHOICES}
    bound_forms: dict[str, CollectionTemplateForm] = {}

    if request.method == 'POST':
        action = (request.POST.get('action') or 'save').strip()
        category = (request.POST.get('category') or '').strip()
        if category not in valid_categories:
            messages.error(request, 'Estágio de template inválido.')
            return redirect('collection-templates')

        if action == 'reset':
            deleted_count, _ = CollectionTemplate.objects.filter(
                company=company,
                category=category,
            ).delete()
            if deleted_count:
                invalidate_company_caches(company.id)
                messages.info(
                    request,
                    'Template restaurado para o texto padrão do sistema.',
                )
            else:
                messages.info(request, 'Este estágio já está utilizando o texto padrão.')
            return redirect('collection-templates')

        form = CollectionTemplateForm(request.POST, auto_id=f'id_{category}_%s')
        if form.is_valid():
            cd = form.cleaned_data
            CollectionTemplate.objects.update_or_create(
                company=company,
                category=cd['category'],
                defaults={
                    'title': cd['title'],
                    'body': cd['body'],
                    'is_active': bool(cd.get('is_active')),
                    'updated_by': request.user,
                },
            )
            invalidate_company_caches(company.id)
            status_word = 'ativado' if cd.get('is_active') else 'salvo como inativo (usando padrão)'
            messages.success(
                request,
                f'Modelo "{cd["title"]}" {status_word} com sucesso.',
            )
            return redirect('collection-templates')
        bound_forms[category] = form

    templates_data = CollectionTemplateService.get_templates_for_company(company)
    cards = []
    for item in templates_data:
        cat = item['category']
        form = bound_forms.get(cat) or CollectionTemplateForm(
            initial={
                'category': cat,
                'title': item['title'],
                'body': item['body'],
                'is_active': item['is_active'] if item['is_customized'] else True,
            },
            auto_id=f'id_{cat}_%s',
        )
        preview_body = (
            form.data.get('body') if form.is_bound else item['body']
        ) or DEFAULT_COLLECTION_TEMPLATES[cat]['body']
        sample_ctx = _collection_template_sample_context(company, cat)
        cards.append(
            {
                **item,
                'form': form,
                'sample_ctx': sample_ctx,
                'sample_ctx_script_id': f'tpl-sample-ctx-{cat}',
                'sample_preview': CollectionTemplateService.render_template_body(
                    preview_body, sample_ctx
                ),
            }
        )

    return render(
        request,
        'loans/collection_templates.html',
        {
            'company': company,
            'template_cards': cards,
            'placeholder_help': PLACEHOLDER_HELP,
        },
    )


@company_role_required(*ROLES_WRITE)
def collection_interaction_create(request):
    """Registra interação de cobrança ou Promessa de Pagamento (HTMX modal ou página)."""
    company = resolve_current_company(request)
    is_modal = request.GET.get('modal') == '1' or request.POST.get('modal') == '1' or (
        request.headers.get('HX-Request') == 'true'
    )
    modal_view = (request.POST.get('modal_view') or request.GET.get('modal_view') or '').strip()
    is_reschedule = (
        request.GET.get('reschedule') == '1' or request.POST.get('reschedule') == '1'
    )

    raw_payment_id = (
        request.POST.get('fixed_payment_id')
        or request.GET.get('payment')
        or ''
    ).strip()
    raw_loan_id = (
        request.POST.get('fixed_loan_id')
        or request.GET.get('loan')
        or ''
    ).strip()
    raw_debtor_id = (
        request.POST.get('fixed_debtor_id')
        or request.GET.get('debtor')
        or ''
    ).strip()

    fixed_payment = None
    fixed_loan = None
    fixed_debtor = None

    if raw_payment_id.isdigit():
        fixed_payment = get_object_or_404(
            LoanPayment.objects.select_related('loan', 'loan__debtor'),
            pk=int(raw_payment_id),
            loan__company=company,
        )
        fixed_loan = fixed_payment.loan
        fixed_debtor = fixed_payment.loan.debtor
    elif raw_loan_id.isdigit():
        fixed_loan = get_object_or_404(
            Loan.objects.select_related('debtor'),
            pk=int(raw_loan_id),
            company=company,
        )
        fixed_debtor = fixed_loan.debtor
    elif raw_debtor_id.isdigit():
        fixed_debtor = get_object_or_404(
            Debtor,
            pk=int(raw_debtor_id),
            company=company,
        )

    default_fallback = (
        reverse('loan-detail', args=(fixed_loan.pk,))
        if fixed_loan is not None
        else (
            reverse('customers:client_detail', args=(fixed_debtor.pk,))
            if fixed_debtor is not None
            else reverse('collection-center')
        )
    )
    redirect_url = _safe_redirect_url(
        request,
        request.POST.get('next') or request.GET.get('next'),
        default_fallback,
    )

    today = timezone.localdate()
    default_outcome = (request.GET.get('outcome') or '').strip()
    valid_outcomes = {code for code, _ in CollectionInteraction.OUTCOME_CHOICES}
    if default_outcome not in valid_outcomes:
        if fixed_payment is not None and not fixed_payment.is_open:
            default_outcome = CollectionInteraction.OUTCOME_OTHER
        else:
            default_outcome = CollectionInteraction.OUTCOME_PROMISED

    initial = {
        'channel': CollectionInteraction.CHANNEL_WHATSAPP,
        'outcome': default_outcome,
        'promised_date': (today + timedelta(days=2)).isoformat(),
    }
    if fixed_debtor is not None:
        initial['debtor'] = fixed_debtor.pk
    if fixed_payment is not None:
        initial['payment'] = fixed_payment.pk
        if fixed_payment.is_open and fixed_payment.remaining_amount > Decimal('0.00'):
            initial['promised_amount'] = fixed_payment.remaining_amount
    elif fixed_loan is not None:
        first_open = (
            fixed_loan.payments.open_for_active_loans().order_by('installment_number').first()
        )
        if first_open is not None:
            initial['payment'] = first_open.pk
            if first_open.remaining_amount > Decimal('0.00'):
                initial['promised_amount'] = first_open.remaining_amount

    if request.method == 'POST':
        post_data = request.POST.copy()
        if fixed_debtor is not None:
            post_data['debtor'] = str(fixed_debtor.pk)
        if fixed_payment is not None:
            post_data['payment'] = str(fixed_payment.pk)
        form = CollectionInteractionForm(
            post_data,
            company=company,
            debtor=fixed_debtor,
            payment=fixed_payment,
            loan=fixed_loan,
        )
        if form.is_valid():
            cd = form.cleaned_data
            try:
                interaction = CollectionService.record_interaction(
                    company=company,
                    debtor=cd['debtor'],
                    payment=cd.get('payment'),
                    channel=cd['channel'],
                    outcome=cd['outcome'],
                    promised_date=cd.get('promised_date'),
                    promised_amount=cd.get('promised_amount'),
                    notes=cd.get('notes', ''),
                    reminder_stage=CollectionInteraction.STAGE_MANUAL,
                    user=request.user,
                )
            except ValidationError as exc:
                form.add_error(None, exc.message if hasattr(exc, 'message') else str(exc))
            else:
                if interaction.is_promise:
                    amt_txt = (
                        f' de {format_brl(interaction.promised_amount)}'
                        if interaction.promised_amount
                        else ''
                    )
                    messages.success(
                        request,
                        f'Promessa de pagamento{amt_txt} para '
                        f'{interaction.promised_date.strftime("%d/%m/%Y")} registrada para '
                        f'{interaction.debtor.name}.',
                    )
                else:
                    messages.success(
                        request,
                        f'Contato ({interaction.get_channel_display()} — '
                        f'{interaction.get_outcome_display()}) registrado para '
                        f'{interaction.debtor.name}.',
                    )
                if is_modal:
                    return HttpResponse(status=204, headers={'HX-Redirect': redirect_url})
                return redirect(redirect_url)
    else:
        form = CollectionInteractionForm(
            initial=initial,
            company=company,
            debtor=fixed_debtor,
            payment=fixed_payment,
            loan=fixed_loan,
        )

    selected_outcome = (
        form.data.get('outcome')
        if form.is_bound
        else initial['outcome']
    ) or CollectionInteraction.OUTCOME_PROMISED
    selected_debtor_id = (
        str(fixed_debtor.pk)
        if fixed_debtor is not None
        else str((form.data.get('debtor') if form.is_bound else initial.get('debtor')) or '')
    )

    # Preserva o modal completo de timeline caso haja erro de validação ao enviar por lá
    if is_modal and modal_view == 'timeline' and fixed_payment is not None:
        interactions = list(
            CollectionInteraction.objects.filter(company=company, payment=fixed_payment)
            .select_related('created_by')
            .order_by('-created_at', '-id')[:25]
        )
        for ci in interactions:
            ci.payment = fixed_payment
            ci.debtor = fixed_debtor
        return render(
            request,
            'loans/partials/promissory_timeline_modal.html',
            {
                'payment': fixed_payment,
                'loan': fixed_loan,
                'debtor': fixed_debtor,
                'interactions': interactions,
                'form': form,
                'next_url': redirect_url,
                'selected_outcome': selected_outcome,
                'selected_debtor_id': selected_debtor_id,
                'is_reschedule': is_reschedule,
            },
        )

    template_name = (
        'loans/partials/collection_interaction_modal.html'
        if is_modal
        else 'loans/collection_interaction_form.html'
    )

    return render(
        request,
        template_name,
        {
            'form': form,
            'fixed_debtor': fixed_debtor,
            'fixed_payment': fixed_payment,
            'fixed_loan': fixed_loan,
            'next_url': redirect_url,
            'is_modal': is_modal,
            'selected_outcome': selected_outcome,
            'selected_debtor_id': selected_debtor_id,
            'is_reschedule': is_reschedule,
        },
    )


@company_role_required(*ROLES_WRITE)
@require_POST
def collection_promise_resolve(request, pk):
    """Marca uma Promessa de Pagamento aberta como cumprida ou encerrada/cancelada."""
    company = resolve_current_company(request)
    interaction = get_object_or_404(
        CollectionInteraction.objects.select_related('debtor'),
        pk=pk,
        company=company,
    )
    redirect_url = _safe_redirect_url(
        request,
        request.POST.get('next'),
        reverse('collection-center'),
    )
    resolution = (request.POST.get('resolution') or '').strip()
    try:
        CollectionService.resolve_promise(
            company=company,
            interaction=interaction,
            resolution=resolution,
            user=request.user,
        )
    except ValidationError as exc:
        messages.error(request, exc.message if hasattr(exc, 'message') else str(exc))
    else:
        label = (
            'marcada como cumprida'
            if resolution == CollectionInteraction.RESOLUTION_FULFILLED
            else 'cancelada'
        )
        messages.success(
            request,
            f'Promessa de pagamento de {interaction.debtor.name} {label}.',
        )
    return redirect(redirect_url)


@company_required
@require_GET
def promissory_collection_timeline(request, pk):
    """Timeline de cobrança de uma Nota Promissória + formulário rápido (modal HTMX ou página)."""
    company = resolve_current_company(request)
    payment = get_object_or_404(
        LoanPayment.objects.select_related('loan', 'loan__debtor'),
        pk=pk,
        loan__company=company,
    )
    interactions = list(
        CollectionInteraction.objects.filter(company=company, payment=payment)
        .select_related('created_by')
        .order_by('-created_at', '-id')[:25]
    )
    for ci in interactions:
        ci.payment = payment
        ci.debtor = payment.loan.debtor

    today = timezone.localdate()
    is_htmx = request.headers.get('HX-Request') == 'true'
    next_url = _safe_redirect_url(
        request,
        request.GET.get('next'),
        reverse('loan-detail', args=(payment.loan_id,)),
    )
    default_outcome = (
        CollectionInteraction.OUTCOME_PROMISED
        if payment.is_open
        else CollectionInteraction.OUTCOME_OTHER
    )
    initial = {
        'debtor': payment.loan.debtor_id,
        'payment': payment.pk,
        'channel': CollectionInteraction.CHANNEL_WHATSAPP,
        'outcome': default_outcome,
        'promised_date': (today + timedelta(days=2)).isoformat(),
    }
    if payment.is_open and payment.remaining_amount > Decimal('0.00'):
        initial['promised_amount'] = payment.remaining_amount

    form = CollectionInteractionForm(
        initial=initial,
        company=company,
        debtor=payment.loan.debtor,
        payment=payment,
        loan=payment.loan,
    )
    template_name = (
        'loans/partials/promissory_timeline_modal.html'
        if is_htmx
        else 'loans/promissory_timeline.html'
    )
    return render(
        request,
        template_name,
        {
            'payment': payment,
            'loan': payment.loan,
            'debtor': payment.loan.debtor,
            'interactions': interactions,
            'form': form,
            'next_url': next_url,
            'selected_outcome': default_outcome,
            'selected_debtor_id': str(payment.loan.debtor_id),
        },
    )


# ---------------------------------------------------------------------------
# Relatórios Gerenciais (Aging, DRE), Exportação CSV e Calendário de Vencimentos
# ---------------------------------------------------------------------------


@company_required
@require_GET
def loan_export_csv(request):
    """Exporta Borderôs da carteira ativa em CSV UTF-8 (BOM) respeitando filtros ativos."""
    company = resolve_current_company(request)
    ensure_overdue_synced(company)
    today = timezone.localdate()
    loans_qs = _build_loan_list_queryset(company, request.GET)

    headers = [
        'Código',
        'Origem',
        'Cliente',
        'CPF/CNPJ',
        'Emissão',
        'Vencimento Final',
        'Principal (R$)',
        'Total de Juros (R$)',
        'Total Borderô (R$)',
        'Taxa Efetiva (%)',
        'Modalidade',
        'Parcelas',
        'Status',
        'Finalidade',
    ]

    def _rows():
        for loan in loans_qs.iterator(chunk_size=500):
            yield [
                loan.display_code,
                loan.get_origin_type_display(),
                loan.debtor.name,
                loan.debtor.formatted_document or '',
                loan.loan_date.strftime('%d/%m/%Y'),
                loan.due_date.strftime('%d/%m/%Y'),
                loan.amount_borrowed,
                loan.total_interest,
                loan.final_amount,
                loan.effective_interest_rate,
                loan.get_interest_type_display(),
                loan.num_installments,
                loan.get_status_display(),
                loan.purpose or '',
            ]

    return stream_csv_response(f'borderos-{today.strftime("%Y%m%d")}.csv', headers, _rows())


@company_required
@require_GET
def promissory_export_csv(request):
    """Exporta Notas Promissórias da carteira ativa em CSV UTF-8 (BOM) respeitando filtros."""
    company = resolve_current_company(request)
    ensure_overdue_synced(company)
    today = timezone.localdate()
    pctx = _build_promissory_list_context(company, request.GET, today)
    _, promissories_qs = _select_promissory_tab_queryset(pctx)

    headers = [
        'Código NP',
        'Borderô',
        'Cliente',
        'Parcela',
        'Vencimento',
        'Dias em Atraso',
        'Valor Nominal (R$)',
        'Multa/Mora (R$)',
        'Desconto (R$)',
        'Valor Pago (R$)',
        'Saldo em Aberto (R$)',
        'Data Pagamento',
        'Forma',
        'Status',
    ]

    def _rows():
        for p in promissories_qs.iterator(chunk_size=500):
            yield [
                p.display_code,
                p.loan.display_code,
                p.loan.debtor.name,
                f'{p.installment_number} de {p.loan.num_installments}',
                p.due_date.strftime('%d/%m/%Y'),
                p.days_overdue(today),
                p.amount,
                p.late_fee_amount,
                p.discount_amount,
                p.paid_amount if p.paid_amount is not None else Decimal('0.00'),
                p.remaining_amount,
                p.paid_date.strftime('%d/%m/%Y') if p.paid_date else '',
                p.get_payment_method_display() if p.payment_method else '',
                p.get_status_display(),
            ]

    return stream_csv_response(f'promissorias-{today.strftime("%Y%m%d")}.csv', headers, _rows())


def _resolve_dre_period(params, today: date) -> tuple[date, date, str]:
    preset = (params.get('preset') or '').strip()
    raw_start = (params.get('start_date') or '').strip()
    raw_end = (params.get('end_date') or '').strip()

    if preset == 'last_30':
        return today - timedelta(days=29), today, 'last_30'
    if preset == 'last_90':
        return today - timedelta(days=89), today, 'last_90'
    if preset == 'year':
        return date(today.year, 1, 1), today, 'year'
    if preset == 'month':
        return today.replace(day=1), today, 'month'

    if raw_start and raw_end:
        try:
            s = date.fromisoformat(raw_start)
            e = date.fromisoformat(raw_end)
            if 1900 <= s.year <= 2100 and 1900 <= e.year <= 2100:
                if e < s:
                    s, e = e, s
                return s, e, 'custom'
        except ValueError:
            pass

    return today.replace(day=1), today, 'month'


@company_required
@require_GET
def reports_center(request):
    """Central de Relatórios Gerenciais: Aging de Inadimplência e DRE / Rentabilidade."""
    company = resolve_current_company(request)
    ensure_overdue_synced(company)
    today = timezone.localdate()

    raw_aging = (request.GET.get('aging') or '').strip()
    selected_aging = raw_aging if raw_aging in VALID_AGING_BUCKETS else ''

    aging_drilldown_items = []
    aging_drilldown_label = ''
    if selected_aging:
        bucket_q = aging_bucket_q(selected_aging, today)
        label_map = {code: label for code, label, _ in AGING_BUCKET_SPECS}
        aging_drilldown_label = label_map.get(selected_aging, '')
        if bucket_q is not None:
            aging_drilldown_items = list(
                LoanPayment.objects.filter(loan__company=company)
                .open_for_active_loans()
                .filter(Q(due_date__lt=today) & bucket_q)
                .select_related('loan', 'loan__debtor')
                .order_by('due_date', 'id')[:50]
            )

    # Curto-circuito HTMX para drill-down de Aging: evita recalcular Aging + DRE completos
    if request.headers.get('HX-Request') == 'true' and request.GET.get('partial') == 'aging':
        return render(
            request,
            'loans/reports/partials/aging_drilldown.html',
            {
                'today': today,
                'selected_aging': selected_aging,
                'aging_drilldown_items': aging_drilldown_items,
                'aging_drilldown_label': aging_drilldown_label,
                'next_url': reverse('reports-center'),
            },
        )

    start_date, end_date, active_preset = _resolve_dre_period(request.GET, today)
    aging = PortfolioReportService.build_aging_report(company, reference_date=today)
    dre = PortfolioReportService.build_dre_report(
        company,
        start_date=start_date,
        end_date=end_date,
        open_portfolio_fallback=aging.total_open_portfolio,
    )

    context = {
        'company': company,
        'today': today,
        'aging': aging,
        'dre': dre,
        'start_date': start_date,
        'end_date': end_date,
        'start_date_iso': start_date.isoformat(),
        'end_date_iso': end_date.isoformat(),
        'active_preset': active_preset,
        'selected_aging': selected_aging,
        'aging_drilldown_items': aging_drilldown_items,
        'aging_drilldown_label': aging_drilldown_label,
        'next_url': _clean_return_path(request),
        'shark_page_context': SharkPageContextBuilder.for_reports_center(
            aging=aging, dre=dre
        ),
    }
    return render(request, 'loans/reports/reports_center.html', context)


def _load_calendar_day_context(company, target_day: date, today: date) -> dict:
    promissories = list(
        LoanPayment.objects.filter(loan__company=company, due_date=target_day)
        .exclude(status=LoanPayment.STATUS_CANCELLED)
        .exclude(
            loan__status__in=[
                Loan.STATUS_PENDING_APPROVAL,
                Loan.STATUS_REJECTED,
                Loan.STATUS_CANCELLED,
            ]
        )
        .select_related('loan', 'loan__debtor')
        .order_by('loan__debtor__name', 'installment_number', 'id')
    )
    receipts = list(
        PaymentTransaction.objects.filter(
            company=company,
            reversed_at__isnull=True,
            paid_at=target_day,
        )
        .select_related('payment', 'payment__loan', 'payment__loan__debtor', 'recorded_by')
        .order_by('-created_at', '-id')
    )
    expected_total = sum((p.amount for p in promissories), Decimal('0.00')).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    open_total = sum(
        (p.remaining_amount for p in promissories if p.is_open), Decimal('0.00')
    ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    received_total = sum((tx.amount for tx in receipts), Decimal('0.00')).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    return {
        'selected_day': target_day,
        'selected_day_iso': target_day.isoformat(),
        'today': today,
        'day_promissories': promissories,
        'day_receipts': receipts,
        'day_expected_total': expected_total,
        'day_open_total': open_total,
        'day_received_total': received_total,
    }


@company_required
@require_GET
def due_calendar(request):
    """Calendário Visual de Vencimentos e Recebimentos por mês com inspeção diária (HTMX)."""
    company = resolve_current_company(request)
    ensure_overdue_synced(company)
    today = timezone.localdate()

    raw_month = (request.GET.get('month') or '').strip()
    year, month = today.year, today.month
    match = MONTH_PARAM_RE.match(raw_month)
    if match:
        y_num, m_num = int(match.group(1)), int(match.group(2))
        if 1900 <= y_num <= 2100:
            year, month = y_num, m_num

    cal = PortfolioReportService.build_calendar_month(
        company,
        year=year,
        month=month,
        reference_date=today,
    )

    selected_day = None
    raw_day = (request.GET.get('day') or '').strip()
    if raw_day:
        try:
            candidate = date.fromisoformat(raw_day)
            if candidate.year == year and candidate.month == month:
                selected_day = candidate
        except ValueError:
            pass

    if selected_day is None:
        if today.year == year and today.month == month:
            selected_day = today
        elif cal.active_days:
            selected_day = cal.active_days[0].day_date
        else:
            selected_day = date(year, month, 1)

    day_ctx = _load_calendar_day_context(company, selected_day, today)

    return render(
        request,
        'loans/reports/due_calendar.html',
        {
            'company': company,
            'cal': cal,
            'weekday_headers': WEEKDAY_HEADERS_PT,
            'next_url': _clean_return_path(request),
            'shark_page_context': SharkPageContextBuilder.for_due_calendar(cal=cal),
            **day_ctx,
        },
    )


@company_required
@require_GET
def calendar_day_detail(request, day_iso: str):
    """Partial HTMX com os vencimentos e recebimentos de um dia específico do calendário."""
    company = resolve_current_company(request)
    today = timezone.localdate()
    try:
        target_day = date.fromisoformat(day_iso)
        if not (1900 <= target_day.year <= 2100):
            raise ValueError('Ano fora do intervalo permitido.')
    except ValueError as exc:
        raise Http404('Data inválida.') from exc

    if request.headers.get('HX-Request') != 'true':
        month_str = f'{target_day.year:04d}-{target_day.month:02d}'
        return redirect(f"{reverse('due-calendar')}?month={month_str}&day={target_day.isoformat()}")

    day_ctx = _load_calendar_day_context(company, target_day, today)
    return render(request, 'loans/reports/partials/calendar_day_panel.html', day_ctx)
