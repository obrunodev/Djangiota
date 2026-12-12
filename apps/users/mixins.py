from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.shortcuts import redirect


class PrecountedPaginator(Paginator):
    """Paginator que reutiliza um COUNT já agregado pela view evitando query duplicada."""

    def __init__(self, object_list, per_page, total_count=None, **kwargs):
        super().__init__(object_list, per_page, **kwargs)
        if total_count is not None:
            self.__dict__['count'] = int(total_count)


def resolve_current_company(request):
    """Resolve e retorna a instância real de Company ativa (ou None)."""
    company = getattr(request, 'current_company', None)
    if not company:
        return None
    # Desembrulha SimpleLazyObject garantindo uma instância real para queries ORM
    return company._wrapped if hasattr(company, '_wrapped') else company


def company_required(view_func):
    """Exige usuário autenticado e empresa ativa na sessão."""

    @login_required
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        company = resolve_current_company(request)
        if company is None:
            messages.info(
                request,
                'Selecione ou crie uma empresa/carteira para acessar o sistema.',
            )
            return redirect('users:company_list')
        return view_func(request, *args, **kwargs)

    return _wrapped


class CompanyRequiredMixin(LoginRequiredMixin):
    """Mixin para CBVs que exigem login e empresa ativa."""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if resolve_current_company(request) is None:
            messages.info(
                request,
                'Selecione ou crie uma empresa/carteira para acessar o sistema.',
            )
            return redirect('users:company_list')
        return super().dispatch(request, *args, **kwargs)

    def get_current_company(self):
        return resolve_current_company(self.request)


class CompanyScopedQuerysetMixin(CompanyRequiredMixin):
    """Mixin que isola automaticamente o queryset pela empresa ativa (anti-IDOR)."""

    company_field = 'company'

    def get_queryset(self):
        queryset = super().get_queryset()
        company = self.get_current_company()
        return queryset.filter(**{self.company_field: company})
