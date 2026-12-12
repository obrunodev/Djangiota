from urllib.parse import urlsplit

from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView, LogoutView
from django.shortcuts import redirect, render
from django.urls import Resolver404, resolve, reverse, reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from .forms import CompanyForm, LoginForm, RegisterForm
from .mixins import resolve_current_company
from .models import CompanyMembership


class DjangiotaLoginView(LoginView):
    template_name = 'users/login.html'
    authentication_form = LoginForm
    redirect_authenticated_user = True

    def form_valid(self, form):
        display_name = form.get_user().get_short_name() or form.get_user().username
        messages.success(self.request, f'Bem-vindo de volta, {display_name}!')
        return super().form_valid(form)


class DjangiotaLogoutView(LogoutView):
    next_page = reverse_lazy('auth:login')

    def post(self, request, *args, **kwargs):
        messages.info(request, 'Você encerrou sua sessão.')
        return super().post(request, *args, **kwargs)


def register_view(request):
    if request.user.is_authenticated:
        return redirect('loan-dashboard')

    form = RegisterForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        user = form.save()
        login(request, user)
        messages.success(
            request,
            'Conta criada com sucesso! Crie sua primeira empresa/carteira para começar.',
        )
        return redirect('users:company_list')

    return render(request, 'users/register.html', {'form': form})


@login_required
def company_list(request):
    companies = request.user.get_companies()
    memberships = {
        m.company_id: m.role
        for m in request.user.company_memberships.all()
    }
    company_items = [
        {
            'company': company,
            'role': memberships.get(company.id, 'member'),
        }
        for company in companies
    ]
    return render(
        request,
        'users/company_list.html',
        {
            'companies': companies,
            'company_items': company_items,
            'current_company': resolve_current_company(request),
            'form': CompanyForm(),
        },
    )


@login_required
def company_create(request):
    form = CompanyForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        company = form.save()
        CompanyMembership.objects.create(
            user=request.user,
            company=company,
            role='owner',
        )
        request.session['current_company_id'] = company.id
        messages.success(request, f'Carteira "{company.name}" criada e ativada com sucesso!')
        return redirect('loan-dashboard')

    return render(
        request,
        'users/company_form.html',
        {
            'form': form,
            'current_company': resolve_current_company(request),
        },
    )


def _safe_post_switch_redirect(next_url: str) -> str:
    """Evita 404 ao trocar de empresa estando em tela de item específico (pk de outra carteira)."""
    path = urlsplit(next_url).path
    try:
        match = resolve(path)
    except Resolver404:
        return reverse('loan-dashboard')

    if not match.kwargs:
        return next_url

    if match.namespace == 'customers':
        return reverse('customers:client_list')
    if match.url_name and match.url_name.startswith('proposal-'):
        return reverse('proposal-list')
    if match.url_name and match.url_name.startswith('promissory-'):
        return reverse('promissory-list')
    if match.url_name and (
        match.url_name.startswith('loan-') or match.url_name.startswith('bordero-')
    ):
        return reverse('loan-list')

    return reverse('loan-dashboard')


@login_required
@require_POST
def switch_company(request, company_id):
    company = request.user.get_companies().filter(pk=company_id).first()
    if company:
        request.session['current_company_id'] = company.id
        messages.success(request, f'Carteira ativa alterada para "{company.name}".')
    else:
        messages.error(request, 'Você não tem permissão para acessar esta carteira.')

    next_url = request.POST.get('next')
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(_safe_post_switch_redirect(next_url))

    return redirect('users:company_list')
