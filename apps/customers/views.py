from decimal import ROUND_HALF_UP, Decimal

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Count, Q, RestrictedError, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.loans.models import Loan, LoanPayment, LoanPaymentQuerySet
from apps.users.mixins import company_required, resolve_current_company

from .forms import (
    BonusTierRuleFormSet,
    CompanyBonusPolicyForm,
    DebtorForm,
    ManualTrustAdjustmentForm,
)
from .models import CompanyBonusPolicy, Debtor, TrustScoreEvent
from .services.bonus_policy import BonusPolicyService
from .services.trust_score import TrustScoreService
from .validators import normalize_digits


@company_required
def debtor_list(request):
    company = resolve_current_company(request)
    today = timezone.localdate()

    debtors = company.debtors.annotate(
        loans_count=Count('loans', distinct=True),
        overdue_payments_count=Count(
            'loans__payments',
            filter=Q(loans__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE])
            & (
                Q(loans__payments__status=LoanPayment.STATUS_OVERDUE)
                | Q(
                    loans__payments__status__in=[
                        LoanPayment.STATUS_PENDING,
                        LoanPayment.STATUS_PARTIALLY_PAID,
                    ],
                    loans__payments__due_date__lt=today,
                )
            ),
            distinct=True,
        ),
    )

    search = request.GET.get('search', '').strip()
    if search:
        digits = normalize_digits(search)
        query = Q(name__icontains=search) | Q(whatsapp__icontains=search)
        if digits:
            query |= Q(document__icontains=digits)
        debtors = debtors.filter(query)

    trust_tier = request.GET.get('trust_tier', '').strip()
    valid_tiers = {code for code, _ in Debtor.TRUST_TIER_CHOICES}
    if trust_tier in valid_tiers:
        debtors = debtors.filter(trust_tier=trust_tier)

    # Compatibilidade com filtro legado trust_level
    trust_level = request.GET.get('trust_level', '').strip()
    if trust_level in {
        Debtor.TRUST_LEVEL_LOW,
        Debtor.TRUST_LEVEL_MEDIUM,
        Debtor.TRUST_LEVEL_HIGH,
    }:
        debtors = debtors.filter(trust_level=trust_level)

    status_filter = request.GET.get('status', '').strip()
    if status_filter == 'active':
        debtors = debtors.filter(is_blocked=False)
    elif status_filter == 'blocked':
        debtors = debtors.filter(is_blocked=True)
    elif status_filter == 'overdue':
        debtors = debtors.filter(overdue_payments_count__gt=0)

    return render(
        request,
        'customers/client_list.html',
        {
            'company': company,
            'debtors': debtors,
            'total_debtors': company.debtors.count(),
            'blocked_count': company.debtors.filter(is_blocked=True).count(),
            'tier_choices': Debtor.TRUST_TIER_CHOICES,
            'search': search,
            'selected_trust_tier': trust_tier,
            'selected_status': status_filter,
        },
    )


@company_required
def debtor_detail(request, pk):
    company = resolve_current_company(request)
    debtor = get_object_or_404(company.debtors, pk=pk)
    today = timezone.localdate()

    all_loans = debtor.loans.all().order_by('-created_at')
    formal_statuses = [Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE, Loan.STATUS_PAID]
    formal_loans = all_loans.filter(status__in=formal_statuses)

    total_borrowed = formal_loans.aggregate(total=Sum('amount_borrowed'))['total'] or Decimal(
        '0.00'
    )
    total_contracted = formal_loans.aggregate(total=Sum('final_amount'))['total'] or Decimal(
        '0.00'
    )

    payments = LoanPayment.objects.filter(loan__debtor=debtor, loan__company=company)
    total_paid = payments.aggregate(total=Sum('paid_amount'))['total'] or Decimal('0.00')
    open_balance = (
        payments.open_for_active_loans().aggregate(
            total=Sum(LoanPaymentQuerySet.remaining_amount_expression())
        )['total']
        or Decimal('0.00')
    ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    paid_count = payments.filter(status=LoanPayment.STATUS_PAID).count()
    overdue_count = payments.overdue(today).count()

    trust_events = debtor.trust_events.select_related('loan', 'payment', 'created_by')[:30]
    bonus_sample = BonusPolicyService.evaluate_for_debtor(company, debtor, Decimal('10.00'))

    return render(
        request,
        'customers/client_detail.html',
        {
            'company': company,
            'debtor': debtor,
            'loans': all_loans,
            'trust_events': trust_events,
            'adjust_form': ManualTrustAdjustmentForm(),
            'bonus_sample': bonus_sample,
            'summary': {
                'total_borrowed': total_borrowed,
                'total_contracted': total_contracted,
                'total_paid': total_paid,
                'open_balance': open_balance,
                'paid_count': paid_count,
                'overdue_count': overdue_count,
                'formal_loans_count': formal_loans.count(),
            },
        },
    )


@company_required
@require_POST
def debtor_adjust_score(request, pk):
    company = resolve_current_company(request)
    debtor = get_object_or_404(company.debtors, pk=pk)
    form = ManualTrustAdjustmentForm(request.POST)

    if form.is_valid():
        try:
            event = TrustScoreService.adjust_manually(
                debtor,
                delta=form.cleaned_data['delta'],
                reason=form.cleaned_data['reason'],
                user=request.user,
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


@company_required
def debtor_create(request):
    company = resolve_current_company(request)
    form = DebtorForm(request.POST or None, company=company)
    if request.method == 'POST' and form.is_valid():
        debtor = form.save(commit=False)
        debtor.company = company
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
        messages.success(request, f'Cliente "{debtor.name}" cadastrado com sucesso!')
        return redirect('customers:client_detail', pk=debtor.pk)

    return render(
        request,
        'customers/client_form.html',
        {'form': form, 'company': company},
    )


@company_required
def debtor_update(request, pk):
    company = resolve_current_company(request)
    debtor = get_object_or_404(company.debtors, pk=pk)
    form = DebtorForm(request.POST or None, instance=debtor, company=company)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'Dados de "{debtor.name}" atualizados com sucesso!')
        return redirect('customers:client_detail', pk=debtor.pk)

    return render(
        request,
        'customers/client_form.html',
        {'form': form, 'company': company, 'debtor': debtor},
    )


@company_required
@require_POST
def debtor_toggle_block(request, pk):
    company = resolve_current_company(request)
    debtor = get_object_or_404(company.debtors, pk=pk)
    debtor.is_blocked = not debtor.is_blocked
    debtor.save(update_fields=['is_blocked', 'updated_at'])
    if debtor.is_blocked:
        messages.warning(
            request,
            f'Cliente "{debtor.name}" bloqueado para novos pedidos e borderôs.',
        )
    else:
        messages.success(request, f'Cliente "{debtor.name}" desbloqueado com sucesso.')
    return redirect('customers:client_detail', pk=debtor.pk)


@company_required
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
        messages.success(request, f'Cliente "{name}" excluído com sucesso.')
        return redirect('customers:client_list')

    return render(
        request,
        'customers/client_confirm_delete.html',
        {'company': company, 'debtor': debtor, 'loans_count': loans_count},
    )


@company_required
def bonus_policy_settings(request):
    """Tela de configuração da Bonificação para Bons Pagantes por empresa."""
    company = resolve_current_company(request)
    policy = CompanyBonusPolicy.get_or_create_for_company(company)

    if request.method == 'POST':
        form = CompanyBonusPolicyForm(request.POST, instance=policy)
        formset = BonusTierRuleFormSet(request.POST, instance=policy, prefix='rules')
        if form.is_valid() and formset.is_valid():
            form.save()
            formset.save()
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
