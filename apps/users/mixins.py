from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.shortcuts import redirect

from .models import CompanyMembership

ROLES_ALL = (
    CompanyMembership.ROLE_OWNER,
    CompanyMembership.ROLE_MANAGER,
    CompanyMembership.ROLE_OPERATOR,
    CompanyMembership.ROLE_VIEWER,
)
ROLES_WRITE = (
    CompanyMembership.ROLE_OWNER,
    CompanyMembership.ROLE_MANAGER,
    CompanyMembership.ROLE_OPERATOR,
)
ROLES_MANAGE = (
    CompanyMembership.ROLE_OWNER,
    CompanyMembership.ROLE_MANAGER,
)
ROLES_OWNER_ONLY = (CompanyMembership.ROLE_OWNER,)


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


def resolve_current_membership(request) -> CompanyMembership | None:
    """Retorna o vínculo (CompanyMembership) do usuário na empresa ativa sem query extra."""
    company = resolve_current_company(request)
    if company is None:
        return None
    cached = getattr(request, '_current_membership', None)
    if cached is not None and cached.company_id == company.pk:
        return cached
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return None
    membership = CompanyMembership.objects.filter(user=user, company=company).first()
    request._current_membership = membership
    return membership


def resolve_current_role(request) -> str:
    """Retorna o papel RBAC normalizado do usuário na empresa ativa."""
    membership = resolve_current_membership(request)
    if membership is None:
        return ''
    return membership.normalized_role


def user_has_company_role(request, allowed_roles) -> bool:
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return resolve_current_role(request) in allowed_roles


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


def company_role_required(*allowed_roles):
    """Exige empresa ativa e papel RBAC permitido (retorna HTTP 403 caso contrário)."""
    allowed = frozenset(allowed_roles)

    def _decorator(view_func):
        @company_required
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not user_has_company_role(request, allowed):
                raise PermissionDenied(
                    'Seu perfil atual nesta carteira não possui permissão para esta operação.'
                )
            return view_func(request, *args, **kwargs)

        return _wrapped

    return _decorator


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


class CompanyRoleRequiredMixin(CompanyRequiredMixin):
    """Mixin para CBVs que exigem papel RBAC específico na carteira ativa."""

    allowed_roles = ROLES_ALL

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if resolve_current_company(request) is None:
            messages.info(
                request,
                'Selecione ou crie uma empresa/carteira para acessar o sistema.',
            )
            return redirect('users:company_list')
        if not user_has_company_role(request, self.allowed_roles):
            raise PermissionDenied(
                'Seu perfil atual nesta carteira não possui permissão para esta operação.'
            )
        return super().dispatch(request, *args, **kwargs)


class CompanyScopedQuerysetMixin(CompanyRequiredMixin):
    """Mixin que isola automaticamente o queryset pela empresa ativa (anti-IDOR)."""

    company_field = 'company'

    def get_queryset(self):
        queryset = super().get_queryset()
        company = self.get_current_company()
        return queryset.filter(**{self.company_field: company})
