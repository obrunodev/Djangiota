import os
import re
from decimal import ROUND_HALF_UP, Decimal

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import (
    CharField,
    Count,
    DecimalField,
    Exists,
    IntegerField,
    OuterRef,
    Q,
    RestrictedError,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from apps.loans.models import CollectionInteraction, Loan, LoanPayment, LoanPaymentQuerySet
from apps.loans.services.reports import stream_csv_response
from apps.loans.validators import ALLOWED_PROOF_CONTENT_TYPES
from apps.shark.context import SharkPageContextBuilder
from apps.users.cache import invalidate_company_caches
from apps.users.mixins import (
    ROLES_MANAGE,
    ROLES_OWNER_ONLY,
    ROLES_WRITE,
    PrecountedPaginator,
    company_required,
    company_role_required,
    resolve_current_company,
    user_has_company_role,
)
from apps.users.models import AuditLog
from apps.users.services.audit import AuditLogService

from .forms import (
    BonusTierRuleFormSet,
    CompanyBonusPolicyForm,
    DebtorDocumentForm,
    DebtorForm,
    ManualTrustAdjustmentForm,
    QuickDebtorForm,
)
from .models import BonusTierRule, CompanyBonusPolicy, Debtor, DebtorDocument, TrustScoreEvent
from .services.bonus_policy import BonusPolicyService
from .services.credit_limit import CreditLimitService
from .services.trust_score import TrustScoreService
from .validators import normalize_digits


def _build_debtor_list_queryset(company, params, today):
    loans_subquery = (
        Loan.objects.filter(company=company, debtor_id=OuterRef('pk'))
        .values('debtor_id')
        .annotate(c=Count('id'))
        .values('c')
        .order_by()[:1]
    )
    overdue_subquery = (
        LoanPayment.objects.filter(loan__company=company, loan__debtor_id=OuterRef('pk'))
        .overdue(today)
        .values('loan__debtor_id')
        .annotate(c=Count('id'))
        .values('c')
        .order_by()[:1]
    )

    debtors = company.debtors.annotate(
        loans_count=Coalesce(Subquery(loans_subquery, output_field=IntegerField()), Value(0)),
        overdue_payments_count=Coalesce(
            Subquery(overdue_subquery, output_field=IntegerField()), Value(0)
        ),
    ).order_by('name', 'id')

    has_filters = False
    search = (params.get('search') or '').strip()
    if search:
        has_filters = True
        digits = normalize_digits(search)
        query = Q(name__icontains=search) | Q(whatsapp__icontains=search)
        if digits:
            query |= Q(document__icontains=digits)
        debtors = debtors.filter(query)

    trust_tier = (params.get('trust_tier') or '').strip()
    valid_tiers = {code for code, _ in Debtor.TRUST_TIER_CHOICES}
    if trust_tier in valid_tiers:
        has_filters = True
        debtors = debtors.filter(trust_tier=trust_tier)
    else:
        trust_tier = ''

    # Compatibilidade com filtro legado trust_level
    trust_level = (params.get('trust_level') or '').strip()
    if trust_level in {
        Debtor.TRUST_LEVEL_LOW,
        Debtor.TRUST_LEVEL_MEDIUM,
        Debtor.TRUST_LEVEL_HIGH,
    }:
        has_filters = True
        debtors = debtors.filter(trust_level=trust_level)

    status_filter = (params.get('status') or '').strip()
    if status_filter == 'active':
        has_filters = True
        debtors = debtors.filter(is_blocked=False)
    elif status_filter == 'blocked':
        has_filters = True
        debtors = debtors.filter(is_blocked=True)
    elif status_filter == 'overdue':
        has_filters = True
        debtors = debtors.filter(
            Exists(
                LoanPayment.objects.filter(
                    loan__company=company, loan__debtor_id=OuterRef('pk')
                ).overdue(today)
            )
        )
    else:
        status_filter = ''

    return debtors, {
        'has_filters': has_filters,
        'search': search,
        'trust_tier': trust_tier,
        'status_filter': status_filter,
    }


@company_required
def debtor_list(request):
    company = resolve_current_company(request)
    today = timezone.localdate()
    debtors, flt = _build_debtor_list_queryset(company, request.GET, today)

    summary = company.debtors.aggregate(
        total_debtors=Count('id'),
        blocked_count=Count('id', filter=Q(is_blocked=True)),
    )
    total_debtors = summary['total_debtors'] or 0
    blocked_count = summary['blocked_count'] or 0

    page_obj = PrecountedPaginator(
        debtors,
        25,
        total_count=total_debtors if not flt['has_filters'] else None,
    ).get_page(request.GET.get('page'))

    return render(
        request,
        'customers/client_list.html',
        {
            'company': company,
            'debtors': page_obj,
            'page_obj': page_obj,
            'is_paginated': page_obj.has_other_pages(),
            'total_debtors': total_debtors,
            'blocked_count': blocked_count,
            'tier_choices': Debtor.TRUST_TIER_CHOICES,
            'search': flt['search'],
            'selected_trust_tier': flt['trust_tier'],
            'selected_status': flt['status_filter'],
        },
    )


@company_required
@require_GET
def debtor_export_csv(request):
    """Exporta clientes da carteira ativa em CSV UTF-8 (BOM) respeitando filtros ativos."""
    company = resolve_current_company(request)
    today = timezone.localdate()
    debtors_qs, _ = _build_debtor_list_queryset(company, request.GET, today)

    headers = [
        'Nome',
        'CPF/CNPJ',
        'WhatsApp',
        'E-mail',
        'Score',
        'Faixa de Confiança',
        'Limite Individual (R$)',
        'Situação',
        'Borderôs',
        'Promissórias em Atraso',
        'Cadastrado em',
    ]

    def _rows():
        for debtor in debtors_qs.iterator(chunk_size=500):
            yield [
                debtor.name,
                debtor.formatted_document or '',
                debtor.whatsapp or '',
                debtor.email or '',
                debtor.trust_score,
                debtor.get_trust_tier_display(),
                debtor.credit_limit if debtor.credit_limit is not None else '',
                'Bloqueado' if debtor.is_blocked else 'Ativo',
                debtor.loans_count,
                debtor.overdue_payments_count,
                timezone.localtime(debtor.created_at).strftime('%d/%m/%Y')
                if debtor.created_at
                else '',
            ]

    filename = f'clientes-{today.strftime("%Y%m%d")}.csv'
    return stream_csv_response(filename, headers, _rows())


@company_required
def debtor_detail(request, pk):
    company = resolve_current_company(request)
    today = timezone.localdate()
    two_places = Decimal('0.01')
    money_field = DecimalField(max_digits=14, decimal_places=2)

    payments_for_debtor = LoanPayment.objects.filter(
        loan__company=company,
        loan__debtor_id=OuterRef('pk'),
    )
    total_paid_sq = (
        payments_for_debtor.filter(paid_amount__isnull=False)
        .values('loan__debtor_id')
        .annotate(v=Sum('paid_amount'))
        .values('v')
        .order_by()[:1]
    )
    open_balance_sq = (
        payments_for_debtor.open_for_active_loans()
        .values('loan__debtor_id')
        .annotate(v=Sum(LoanPaymentQuerySet.remaining_amount_expression()))
        .values('v')
        .order_by()[:1]
    )
    paid_count_sq = (
        payments_for_debtor.filter(status=LoanPayment.STATUS_PAID)
        .values('loan__debtor_id')
        .annotate(v=Count('id'))
        .values('v')
        .order_by()[:1]
    )
    overdue_count_sq = (
        payments_for_debtor.overdue(today)
        .values('loan__debtor_id')
        .annotate(v=Count('id'))
        .values('v')
        .order_by()[:1]
    )

    suggested_tier_qs = BonusTierRule.objects.filter(
        policy__company=company,
        is_active=True,
        suggested_credit_limit__isnull=False,
        min_score__lte=OuterRef('trust_score'),
    ).order_by('-min_score', 'id')

    debtor = get_object_or_404(
        company.debtors.annotate(
            summary_total_paid=Coalesce(
                Subquery(total_paid_sq, output_field=money_field),
                Value(Decimal('0.00'), output_field=money_field),
            ),
            summary_open_balance=Coalesce(
                Subquery(open_balance_sq, output_field=money_field),
                Value(Decimal('0.00'), output_field=money_field),
            ),
            summary_paid_count=Coalesce(
                Subquery(paid_count_sq, output_field=IntegerField()),
                Value(0),
            ),
            summary_overdue_count=Coalesce(
                Subquery(overdue_count_sq, output_field=IntegerField()),
                Value(0),
            ),
            debtor_suggested_limit=Subquery(
                suggested_tier_qs.values('suggested_credit_limit')[:1],
                output_field=money_field,
            ),
            debtor_suggested_label=Coalesce(
                Subquery(
                    suggested_tier_qs.values('label')[:1],
                    output_field=CharField(),
                ),
                Value('', output_field=CharField()),
            ),
            has_collection_interactions=Exists(
                CollectionInteraction.objects.filter(
                    company=company,
                    debtor_id=OuterRef('pk'),
                )
            ),
            has_kyc_documents=Exists(
                DebtorDocument.objects.filter(
                    company=company,
                    debtor_id=OuterRef('pk'),
                )
            ),
        ),
        pk=pk,
    )

    all_loans = list(debtor.loans.select_related('parent_loan').order_by('-created_at'))
    formal_statuses = {Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE, Loan.STATUS_PAID}
    formalized_statuses = formal_statuses | {Loan.STATUS_RENEGOTIATED}
    formal_loans = [loan for loan in all_loans if loan.status in formal_statuses]
    new_originated_loans = [
        loan
        for loan in all_loans
        if loan.status in formalized_statuses and loan.origin_type == Loan.ORIGIN_NEW
    ]
    renegotiation_loans = [
        loan
        for loan in all_loans
        if loan.status in formalized_statuses and loan.origin_type == Loan.ORIGIN_RENEGOTIATION
    ]

    total_borrowed = sum(
        (loan.amount_borrowed for loan in new_originated_loans), Decimal('0.00')
    ).quantize(two_places, rounding=ROUND_HALF_UP)
    renegotiated_volume = sum(
        (loan.amount_borrowed for loan in renegotiation_loans), Decimal('0.00')
    ).quantize(two_places, rounding=ROUND_HALF_UP)
    total_contracted = sum(
        (loan.final_amount for loan in formal_loans), Decimal('0.00')
    ).quantize(two_places, rounding=ROUND_HALF_UP)
    total_paid = (debtor.summary_total_paid or Decimal('0.00')).quantize(
        two_places, rounding=ROUND_HALF_UP
    )
    open_balance = (debtor.summary_open_balance or Decimal('0.00')).quantize(
        two_places, rounding=ROUND_HALF_UP
    )
    paid_count = debtor.summary_paid_count or 0
    overdue_count = debtor.summary_overdue_count or 0

    trust_events = list(debtor.trust_events.select_related('loan', 'created_by')[:30])
    if getattr(debtor, 'has_collection_interactions', False):
        collection_interactions = list(
            CollectionInteraction.objects.filter(company=company, debtor=debtor)
            .select_related('payment', 'payment__loan', 'created_by')
            .order_by('-created_at', '-id')[:30]
        )
        for ci in collection_interactions:
            ci.debtor = debtor
    else:
        collection_interactions = []
    if getattr(debtor, 'has_kyc_documents', False):
        kyc_documents = list(
            DebtorDocument.objects.filter(company=company, debtor=debtor)
            .select_related('uploaded_by')
            .order_by('-created_at', '-id')
        )
    else:
        kyc_documents = []
    bonus_sample = BonusPolicyService.evaluate_for_debtor(
        company,
        debtor,
        Decimal('10.00'),
        reference_date=today,
        has_overdue=overdue_count > 0,
    )
    credit_eval = CreditLimitService.evaluate(
        company,
        debtor,
        current_exposure=open_balance,
        suggested_tier_limit=debtor.debtor_suggested_limit,
        suggested_tier_label=debtor.debtor_suggested_label or '',
    )
    summary_dict = {
        'total_borrowed': total_borrowed,
        'renegotiated_volume': renegotiated_volume,
        'renegotiations_count': len(renegotiation_loans),
        'total_contracted': total_contracted,
        'total_paid': total_paid,
        'open_balance': open_balance,
        'paid_count': paid_count,
        'overdue_count': overdue_count,
        'formal_loans_count': len(formal_loans),
    }
    shark_page_context = SharkPageContextBuilder.for_client_detail(
        debtor=debtor,
        summary=summary_dict,
        credit_eval=credit_eval,
        bonus_sample=bonus_sample,
        trust_events=trust_events,
        collection_interactions=collection_interactions,
        kyc_documents=kyc_documents,
        can_write=user_has_company_role(request, ROLES_WRITE),
        can_manage=user_has_company_role(request, ROLES_MANAGE),
    )

    return render(
        request,
        'customers/client_detail.html',
        {
            'company': company,
            'debtor': debtor,
            'loans': all_loans,
            'trust_events': trust_events,
            'collection_interactions': collection_interactions,
            'kyc_documents': kyc_documents,
            'kyc_form': DebtorDocumentForm(),
            'kyc_open': request.GET.get('kyc_open') == '1',
            'adjust_form': ManualTrustAdjustmentForm(),
            'bonus_sample': bonus_sample,
            'credit_eval': credit_eval,
            'summary': summary_dict,
            'shark_page_context': shark_page_context,
        },
    )


@company_role_required(*ROLES_MANAGE)
@require_POST
def debtor_adjust_score(request, pk):
    company = resolve_current_company(request)
    debtor = get_object_or_404(company.debtors, pk=pk)
    form = ManualTrustAdjustmentForm(request.POST)

    if form.is_valid():
        try:
            with transaction.atomic():
                event = TrustScoreService.adjust_manually(
                    debtor,
                    delta=form.cleaned_data['delta'],
                    reason=form.cleaned_data['reason'],
                    user=request.user,
                )
                AuditLogService.log(
                    company=company,
                    actor=request.user,
                    action=AuditLog.ACTION_DEBTOR_SCORE_ADJUSTED,
                    target_type='debtor',
                    target_id=debtor.pk,
                    target_label=debtor.name,
                    before={'trust_score': event.score_before},
                    after={
                        'trust_score': event.score_after,
                        'delta': event.points_delta,
                        'reason': event.reason,
                    },
                    request=request,
                )
        except ValidationError as exc:
            messages.error(request, exc.message if hasattr(exc, 'message') else str(exc))
        else:
            sign = '+' if event.points_delta >= 0 else ''
            messages.success(
                request,
                f'Score de "{debtor.name}" ajustado em {sign}{event.points_delta} pts '
                f'(Score atual: {event.score_after} — {debtor.get_trust_tier_display()}).',
            )
    else:
        for field_errors in form.errors.values():
            for err in field_errors:
                messages.error(request, err)

    return redirect('customers:client_detail', pk=debtor.pk)


@company_role_required(*ROLES_WRITE)
def debtor_create(request):
    company = resolve_current_company(request)
    can_manage = user_has_company_role(request, ROLES_MANAGE)
    form = DebtorForm(request.POST or None, company=company, can_manage=can_manage)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            debtor = form.save(commit=False)
            debtor.company = company
            if not can_manage:
                debtor.is_blocked = False
            debtor.save()
            TrustScoreEvent.objects.create(
                debtor=debtor,
                company=company,
                event_type=TrustScoreEvent.EVENT_INITIAL,
                points_delta=0,
                score_before=debtor.trust_score,
                score_after=debtor.trust_score,
                reason=f'Cadastro inicial do cliente com {debtor.trust_score} pontos.',
                created_by=request.user,
            )
            if can_manage and debtor.is_blocked:
                AuditLogService.log(
                    company=company,
                    actor=request.user,
                    action=AuditLog.ACTION_DEBTOR_BLOCK_TOGGLED,
                    target_type='debtor',
                    target_id=debtor.pk,
                    target_label=debtor.name,
                    before={'is_blocked': False},
                    after={'is_blocked': True},
                    request=request,
                )
        invalidate_company_caches(company.id)
        messages.success(request, f'Cliente "{debtor.name}" cadastrado com sucesso!')
        return redirect('customers:client_detail', pk=debtor.pk)

    return render(
        request,
        'customers/client_form.html',
        {'form': form, 'company': company},
    )


@company_role_required(*ROLES_WRITE)
@require_POST
def debtor_quick_create(request):
    """Cria cliente rapidamente via JSON para seleção imediata no formulário de Borderô/Pedido."""
    company = resolve_current_company(request)
    form = QuickDebtorForm(request.POST, company=company)
    if not form.is_valid():
        errors = {
            field: [str(msg) for msg in field_errors]
            for field, field_errors in form.errors.items()
        }
        return JsonResponse({'ok': False, 'errors': errors}, status=400)

    try:
        with transaction.atomic():
            debtor = form.save(commit=False)
            debtor.company = company
            debtor.trust_score = 500
            debtor.save()
            TrustScoreEvent.objects.create(
                debtor=debtor,
                company=company,
                event_type=TrustScoreEvent.EVENT_INITIAL,
                points_delta=0,
                score_before=debtor.trust_score,
                score_after=debtor.trust_score,
                reason=f'Cadastro rápido do cliente com {debtor.trust_score} pontos.',
                created_by=request.user,
            )
    except IntegrityError:
        return JsonResponse(
            {
                'ok': False,
                'errors': {
                    'document': [
                        'Já existe um cliente cadastrado com este CPF/CNPJ nesta carteira.'
                    ]
                },
            },
            status=400,
        )
    invalidate_company_caches(company.id)
    return JsonResponse(
        {
            'ok': True,
            'debtor': {
                'id': debtor.pk,
                'name': debtor.name,
                'document': debtor.formatted_document,
                'raw_document': debtor.document,
                'trust_score': debtor.trust_score,
                'trust_tier_label': debtor.get_trust_tier_display(),
                'is_blocked': debtor.is_blocked,
            },
        },
        status=201,
    )


@company_role_required(*ROLES_WRITE)
def debtor_update(request, pk):
    company = resolve_current_company(request)
    debtor = get_object_or_404(company.debtors, pk=pk)
    can_manage = user_has_company_role(request, ROLES_MANAGE)
    was_blocked = debtor.is_blocked
    form = DebtorForm(
        request.POST or None,
        instance=debtor,
        company=company,
        can_manage=can_manage,
    )
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            updated = form.save(commit=False)
            if not can_manage:
                updated.is_blocked = was_blocked
            updated.save()
            if can_manage and updated.is_blocked != was_blocked:
                AuditLogService.log(
                    company=company,
                    actor=request.user,
                    action=AuditLog.ACTION_DEBTOR_BLOCK_TOGGLED,
                    target_type='debtor',
                    target_id=updated.pk,
                    target_label=updated.name,
                    before={'is_blocked': was_blocked},
                    after={'is_blocked': updated.is_blocked},
                    request=request,
                )
        invalidate_company_caches(company.id)
        messages.success(request, f'Dados de "{debtor.name}" atualizados com sucesso!')
        return redirect('customers:client_detail', pk=debtor.pk)

    return render(
        request,
        'customers/client_form.html',
        {'form': form, 'company': company, 'debtor': debtor},
    )


@company_role_required(*ROLES_MANAGE)
@require_POST
def debtor_toggle_block(request, pk):
    company = resolve_current_company(request)
    debtor = get_object_or_404(company.debtors, pk=pk)
    with transaction.atomic():
        before_blocked = debtor.is_blocked
        debtor.is_blocked = not debtor.is_blocked
        debtor.save(update_fields=['is_blocked', 'updated_at'])
        AuditLogService.log(
            company=company,
            actor=request.user,
            action=AuditLog.ACTION_DEBTOR_BLOCK_TOGGLED,
            target_type='debtor',
            target_id=debtor.pk,
            target_label=debtor.name,
            before={'is_blocked': before_blocked},
            after={'is_blocked': debtor.is_blocked},
            request=request,
        )
    invalidate_company_caches(company.id)
    if debtor.is_blocked:
        messages.warning(
            request,
            f'Cliente "{debtor.name}" bloqueado para novos pedidos e borderôs.',
        )
    else:
        messages.success(request, f'Cliente "{debtor.name}" desbloqueado com sucesso.')
    return redirect('customers:client_detail', pk=debtor.pk)


@company_role_required(*ROLES_MANAGE)
def debtor_delete(request, pk):
    company = resolve_current_company(request)
    debtor = get_object_or_404(company.debtors, pk=pk)
    loans_count = debtor.loans.count()

    if request.method == 'POST':
        if loans_count > 0:
            messages.error(
                request,
                f'Não é possível excluir "{debtor.name}" porque existem {loans_count} '
                'operação(ões) vinculada(s). Use "Bloquear cliente" para impedir novos créditos '
                'preservando o histórico financeiro.',
            )
            return redirect('customers:client_detail', pk=debtor.pk)
        name = debtor.name
        try:
            debtor.delete()
        except RestrictedError:
            messages.error(
                request,
                f'Não é possível excluir "{name}" pois existem operações vinculadas.',
            )
            return redirect('customers:client_detail', pk=debtor.pk)
        invalidate_company_caches(company.id)
        messages.success(request, f'Cliente "{name}" excluído com sucesso.')
        return redirect('customers:client_list')

    return render(
        request,
        'customers/client_confirm_delete.html',
        {'company': company, 'debtor': debtor, 'loans_count': loans_count},
    )


@company_role_required(*ROLES_OWNER_ONLY)
def bonus_policy_settings(request):
    """Tela de configuração da Bonificação para Bons Pagantes por empresa (owner only)."""
    company = resolve_current_company(request)
    policy = CompanyBonusPolicy.get_or_create_for_company(company)

    if request.method == 'POST':
        before_policy = {
            'is_enabled': policy.is_enabled,
            'discount_mode': policy.discount_mode,
            'min_interest_rate_floor': policy.min_interest_rate_floor,
            'require_zero_overdue': policy.require_zero_overdue,
        }
        form = CompanyBonusPolicyForm(request.POST, instance=policy)
        formset = BonusTierRuleFormSet(request.POST, instance=policy, prefix='rules')
        if form.is_valid() and formset.is_valid():
            with transaction.atomic():
                form.save()
                formset.save()
                AuditLogService.log(
                    company=company,
                    actor=request.user,
                    action=AuditLog.ACTION_BONUS_POLICY_UPDATED,
                    target_type='bonus_policy',
                    target_id=policy.pk,
                    target_label=f'Política de Bonificação — {company.name}',
                    before=before_policy,
                    after={
                        'is_enabled': policy.is_enabled,
                        'discount_mode': policy.discount_mode,
                        'min_interest_rate_floor': policy.min_interest_rate_floor,
                        'require_zero_overdue': policy.require_zero_overdue,
                    },
                    request=request,
                )
            invalidate_company_caches(company.id)
            status_msg = 'ativada' if policy.is_enabled else 'desativada'
            messages.success(
                request,
                f'Política de bonificação salva com sucesso (atualmente {status_msg}).',
            )
            return redirect('customers:bonus_policy')
    else:
        form = CompanyBonusPolicyForm(instance=policy)
        formset = BonusTierRuleFormSet(instance=policy, prefix='rules')

    active_rules = list(policy.tier_rules.filter(is_active=True).order_by('min_score'))
    eligible_clients_count = 0
    if active_rules:
        min_required = active_rules[0].min_score
        eligible_clients_count = company.debtors.filter(
            is_blocked=False,
            trust_score__gte=min_required,
        ).count()

    return render(
        request,
        'customers/bonus_policy.html',
        {
            'company': company,
            'policy': policy,
            'form': form,
            'formset': formset,
            'active_rules': active_rules,
            'eligible_clients_count': eligible_clients_count,
        },
    )


@company_role_required(*ROLES_WRITE)
@require_POST
def debtor_document_upload(request, pk):
    """Recebe upload privado de documento KYC vinculado ao cliente da carteira ativa."""
    company = resolve_current_company(request)
    debtor = get_object_or_404(company.debtors, pk=pk)
    form = DebtorDocumentForm(request.POST, request.FILES)
    base_detail_url = reverse('customers:client_detail', args=(debtor.pk,))

    if form.is_valid():
        uploaded = form.cleaned_data['file']
        doc = form.save(commit=False)
        doc.company = company
        doc.debtor = debtor
        doc.uploaded_by = request.user
        doc.original_filename = os.path.basename(getattr(uploaded, 'name', '') or '')[:255]
        doc.file_size = getattr(uploaded, 'size', 0) or 0
        doc.save()
        invalidate_company_caches(company.id)
        messages.success(
            request,
            f'Documento "{doc.title}" anexado com segurança à ficha de {debtor.name}.',
        )
        return redirect(f'{base_detail_url}#documentos-kyc')

    for field_errors in form.errors.values():
        for err in field_errors:
            messages.error(request, err)

    return redirect(f'{base_detail_url}?kyc_open=1')


@company_required
@require_GET
@never_cache
def debtor_document_download(request, pk, doc_pk):
    """Serve documento KYC de forma estritamente autenticada e isolada por empresa/cliente."""
    company = resolve_current_company(request)
    doc = get_object_or_404(
        DebtorDocument,
        pk=doc_pk,
        debtor_id=pk,
        company=company,
    )
    if not doc.file or not doc.file.name:
        raise Http404('Documento KYC não encontrado.')
    try:
        file_handle = doc.file.open('rb')
    except OSError as exc:
        raise Http404('Arquivo do documento indisponível no servidor.') from exc

    ext = doc.file_extension
    safe_ext = ext if ext in ALLOWED_PROOF_CONTENT_TYPES else ''
    content_type = ALLOWED_PROOF_CONTENT_TYPES.get(safe_ext, 'application/octet-stream')
    force_download = request.GET.get('download') == '1'
    as_attachment = force_download or safe_ext == ''
    safe_base = re.sub(r'[^A-Za-z0-9._-]', '-', f'kyc-{doc.doc_type}-{doc.pk}')
    safe_filename = f'{safe_base}{safe_ext}'

    response = FileResponse(
        file_handle,
        as_attachment=as_attachment,
        filename=safe_filename,
        content_type=content_type,
    )
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store, max-age=0'
    response['Referrer-Policy'] = 'no-referrer'
    return response


@company_role_required(*ROLES_WRITE)
@require_POST
def debtor_document_delete(request, pk, doc_pk):
    """Remove documento KYC do cliente da carteira ativa e limpa o arquivo físico pós-commit."""
    company = resolve_current_company(request)
    doc = get_object_or_404(
        DebtorDocument,
        pk=doc_pk,
        debtor_id=pk,
        company=company,
    )
    title = doc.title or doc.get_doc_type_display()
    with transaction.atomic():
        doc.delete()
    invalidate_company_caches(company.id)

    messages.info(request, f'Documento "{title}" removido da ficha do cliente.')
    return redirect(f"{reverse('customers:client_detail', args=(pk,))}#documentos-kyc")
