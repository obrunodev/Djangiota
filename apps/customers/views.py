from django.contrib import messages
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render

from apps.users.mixins import company_required, resolve_current_company

from .forms import DebtorForm
from .models import Debtor


@company_required
def debtor_list(request):
    company = resolve_current_company(request)
    debtors = company.debtors.all()

    search = request.GET.get('search', '').strip()
    if search:
        debtors = debtors.filter(
            Q(name__icontains=search) | Q(whatsapp__icontains=search)
        )

    trust_level = request.GET.get('trust_level', '').strip()
    if trust_level in {
        Debtor.TRUST_LEVEL_LOW,
        Debtor.TRUST_LEVEL_MEDIUM,
        Debtor.TRUST_LEVEL_HIGH,
    }:
        debtors = debtors.filter(trust_level=trust_level)

    return render(
        request,
        'customers/client_list.html',
        {
            'company': company,
            'debtors': debtors,
            'total_debtors': company.debtors.count(),
            'trust_choices': Debtor.TRUST_LEVEL_CHOICES,
            'search': search,
            'selected_trust_level': trust_level,
        },
    )


@company_required
def debtor_create(request):
    company = resolve_current_company(request)
    form = DebtorForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        debtor = form.save(commit=False)
        debtor.company = company
        debtor.save()
        messages.success(request, f'Cliente "{debtor.name}" cadastrado com sucesso!')
        return redirect('customers:client_list')

    return render(
        request,
        'customers/client_form.html',
        {'form': form, 'company': company},
    )


@company_required
def debtor_update(request, pk):
    company = resolve_current_company(request)
    debtor = get_object_or_404(company.debtors, pk=pk)
    form = DebtorForm(request.POST or None, instance=debtor)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'Dados de "{debtor.name}" atualizados com sucesso!')
        return redirect('customers:client_list')

    return render(
        request,
        'customers/client_form.html',
        {'form': form, 'company': company, 'debtor': debtor},
    )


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
