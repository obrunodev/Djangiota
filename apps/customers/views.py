from decimal import Decimal

from django.contrib import messages
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.loans.models import Loan, LoanPayment
from apps.users.mixins import company_required, resolve_current_company

from .forms import DebtorForm
from .models import Debtor
from .validators import normalize_digits


@company_required
def debtor_list(request):
    company = resolve_current_company(request)
    today = timezone.localdate()

    debtors = company.debtors.annotate(
        loans_count=Count('loans', distinct=True),
        overdue_payments_count=Count(
            'loans__payments',
            filter=Q(loans__payments__status='overdue')
            | Q(
                loans__payments__status__in=['pending', 'partially_paid'],
                loans__payments__due_date__lt=today,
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
            'trust_choices': Debtor.TRUST_LEVEL_CHOICES,
            'search': search,
            'selected_trust_level': trust_level,
            'selected_status': status_filter,
        },
    )


@company_required
def debtor_detail(request, pk):
    company = resolve_current_company(request)
    debtor = get_object_or_404(company.debtors, pk=pk)
    today = timezone.localdate()

    all_loans = debtor.loans.all().order_by('-created_at')
    formal_statuses = ['active', 'overdue', 'paid']
    formal_loans = all_loans.filter(status__in=formal_statuses)
    pending_proposals = all_loans.filter(status='pending_approval')

    total_borrowed = formal_loans.aggregate(total=Sum('amount_borrowed'))['total'] or Decimal(
        '0.00'
    )
    total_contracted = formal_loans.aggregate(total=Sum('final_amount'))['total'] or Decimal(
        '0.00'
    )

    payments = LoanPayment.objects.filter(loan__debtor=debtor, loan__company=company)
    total_paid = payments.aggregate(total=Sum('paid_amount'))['total'] or Decimal('0.00')
    open_balance = max(Decimal('0.00'), total_contracted - total_paid)

    paid_count = payments.filter(status='paid').count()
    overdue_count = payments.filter(
        Q(status='overdue')
        | Q(status__in=['pending', 'partially_paid'], due_date__lt=today)
    ).count()

    return render(
        request,
        'customers/client_detail.html',
        {
            'company': company,
            'debtor': debtor,
            'loans': all_loans,
            'pending_proposals': pending_proposals,
            'summary': {
                'total_borrowed': total_borrowed,
                'total_contracted': total_contracted,
                'total_paid': total_paid,
                'open_balance': open_balance,
                'paid_count': paid_count,
                'overdue_count': overdue_count,
                'formal_loans_count': formal_loans.count(),
            },
            'proposal_status_value': Loan.STATUS_CHOICES[0][0],
        },
    )


@company_required
def debtor_create(request):
    company = resolve_current_company(request)
    form = DebtorForm(request.POST or None, company=company)
    if request.method == 'POST' and form.is_valid():
        debtor = form.save(commit=False)
        debtor.company = company
        debtor.save()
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
    if request.method == 'POST':
        name = debtor.name
        debtor.delete()
        messages.success(request, f'Cliente "{name}" excluído com sucesso.')
        return redirect('customers:client_list')

    return render(
        request,
        'customers/client_confirm_delete.html',
        {'company': company, 'debtor': debtor},
    )
