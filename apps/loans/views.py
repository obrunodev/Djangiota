from datetime import timedelta
from decimal import Decimal

from django.contrib import messages
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.views.generic import CreateView, DeleteView, DetailView, ListView, UpdateView

from apps.users.mixins import (
    CompanyRequiredMixin,
    CompanyScopedQuerysetMixin,
    company_required,
    resolve_current_company,
)

from .forms import LoanForm, LoanPaymentForm
from .models import Loan, LoanPayment


class LoanListView(CompanyScopedQuerysetMixin, ListView):
    """Lista todos os empréstimos da empresa ativa"""

    model = Loan
    template_name = 'loans/loan_list.html'
    context_object_name = 'loans'
    paginate_by = 20

    def get_queryset(self):
        queryset = super().get_queryset().select_related('debtor')

        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)

        debtor = self.request.GET.get('debtor')
        if debtor:
            queryset = queryset.filter(debtor_id=debtor)

        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(debtor__name__icontains=search) | Q(notes__icontains=search)
            )

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        company = self.get_current_company()

        company_loans = Loan.objects.filter(company=company)
        context['total_borrowed'] = company_loans.aggregate(total=Sum('amount_borrowed'))[
            'total'
        ] or Decimal('0.00')

        context['total_with_interest'] = company_loans.aggregate(total=Sum('final_amount'))[
            'total'
        ] or Decimal('0.00')

        context['total_paid'] = LoanPayment.objects.filter(
            loan__company=company,
            status='paid',
        ).aggregate(total=Sum('paid_amount'))['total'] or Decimal('0.00')

        context['active_loans'] = company_loans.filter(status='active').count()
        context['status_choices'] = Loan.STATUS_CHOICES

        return context


class LoanDetailView(CompanyScopedQuerysetMixin, DetailView):
    """Detalhes de um empréstimo da empresa ativa"""

    model = Loan
    template_name = 'loans/loan_detail.html'
    context_object_name = 'loan'

    def get_queryset(self):
        return super().get_queryset().select_related('debtor')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        loan = self.object

        context['payments'] = loan.payments.all().order_by('installment_number')
        context['paid_amount'] = loan.get_paid_amount()
        context['remaining_amount'] = loan.get_remaining_amount()
        context['paid_installments'] = loan.get_paid_installments()
        context['pending_installments'] = loan.get_pending_installments()

        return context


class LoanCreateView(CompanyRequiredMixin, CreateView):
    """Criar novo empréstimo vinculado à empresa ativa"""

    model = Loan
    form_class = LoanForm
    template_name = 'loans/loan_form.html'
    success_url = reverse_lazy('loan-list')

    def form_valid(self, form):
        form.instance.company = self.get_current_company()
        response = super().form_valid(form)
        self.create_installments()
        messages.success(
            self.request,
            f'Empréstimo para {self.object.debtor.name} criado com sucesso!',
        )
        return response

    def create_installments(self):
        """Cria as parcelas baseado nas configurações do empréstimo"""
        loan = self.object
        days_between = (loan.due_date - loan.first_payment_date).days

        for i in range(1, loan.num_installments + 1):
            if loan.num_installments == 1:
                payment_date = loan.first_payment_date
            else:
                days_per_installment = days_between // (loan.num_installments - 1)
                payment_date = loan.first_payment_date + timedelta(
                    days=days_per_installment * (i - 1)
                )

            LoanPayment.objects.create(
                loan=loan,
                installment_number=i,
                amount=loan.installment_amount,
                due_date=payment_date,
                status='pending',
            )

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['company'] = self.get_current_company()
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Novo Empréstimo'
        return context


class LoanUpdateView(CompanyScopedQuerysetMixin, UpdateView):
    """Editar empréstimo existente da empresa ativa"""

    model = Loan
    form_class = LoanForm
    template_name = 'loans/loan_form.html'
    success_url = reverse_lazy('loan-list')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['company'] = self.get_current_company()
        return kwargs

    def form_valid(self, form):
        messages.success(self.request, 'Empréstimo atualizado com sucesso!')
        return super().form_valid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Editar Empréstimo'
        return context


class LoanDeleteView(CompanyScopedQuerysetMixin, DeleteView):
    """Deletar empréstimo da empresa ativa"""

    model = Loan
    template_name = 'loans/loan_confirm_delete.html'
    success_url = reverse_lazy('loan-list')

    def form_valid(self, form):
        messages.success(self.request, 'Empréstimo excluído com sucesso.')
        return super().form_valid(form)


@company_required
def loan_payment_create(request, loan_id):
    """Registrar pagamento de uma parcela da empresa ativa"""
    company = resolve_current_company(request)
    loan = get_object_or_404(Loan, id=loan_id, company=company)
    pending_payments = loan.payments.filter(status='pending').order_by('installment_number')

    if request.method == 'POST':
        form = LoanPaymentForm(request.POST)
        if form.is_valid():
            target_payment = pending_payments.first()
            if target_payment is None:
                messages.warning(request, 'Não há parcelas pendentes para este empréstimo.')
                return redirect('loan-detail', pk=loan.id)

            target_payment.status = form.cleaned_data['status']
            target_payment.paid_date = form.cleaned_data['paid_date'] or timezone.localdate()
            target_payment.paid_amount = form.cleaned_data['paid_amount'] or target_payment.amount
            target_payment.notes = form.cleaned_data['notes']
            target_payment.save()
            messages.success(
                request,
                f'Pagamento da parcela #{target_payment.installment_number} registrado!',
            )
            return redirect('loan-detail', pk=loan.id)
    else:
        form = LoanPaymentForm()

    return render(
        request,
        'loans/loan_payment_form.html',
        {
            'form': form,
            'loan': loan,
            'pending_payments': pending_payments,
        },
    )


@company_required
def loan_dashboard(request):
    """Dashboard com resumo dos empréstimos da empresa ativa"""
    company = resolve_current_company(request)
    today = timezone.localdate()

    active_loans = Loan.objects.filter(company=company, status='active').select_related('debtor')

    stats = {
        'total_active_loans': active_loans.count(),
        'total_borrowed': active_loans.aggregate(Sum('amount_borrowed'))['amount_borrowed__sum']
        or Decimal('0.00'),
        'total_with_interest': active_loans.aggregate(Sum('final_amount'))['final_amount__sum']
        or Decimal('0.00'),
        'total_paid': LoanPayment.objects.filter(
            loan__company=company,
            status='paid',
        ).aggregate(Sum('paid_amount'))['paid_amount__sum']
        or Decimal('0.00'),
    }

    overdue_loans = Loan.objects.filter(
        company=company,
        status='active',
        due_date__lt=today,
    ).select_related('debtor')

    upcoming_payments = (
        LoanPayment.objects.filter(
            loan__company=company,
            status='pending',
            due_date__gte=today,
        )
        .select_related('loan', 'loan__debtor')
        .order_by('due_date')[:10]
    )

    context = {
        'stats': stats,
        'active_loans': active_loans[:5],
        'overdue_loans': overdue_loans,
        'upcoming_payments': upcoming_payments,
    }

    return render(request, 'loans/loan_dashboard.html', context)
