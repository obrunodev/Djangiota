from django.utils import timezone

from .cache import get_cached_nav_counts, get_company_cache_version, set_cached_nav_counts
from .mixins import resolve_current_company, resolve_current_membership


def _is_htmx_partial_request(request) -> bool:
    return (
        request.headers.get('HX-Request') == 'true'
        and request.headers.get('HX-Boosted') != 'true'
    )


def _rbac_context(request, membership) -> dict:
    user = getattr(request, 'user', None)
    is_super = bool(user and user.is_authenticated and user.is_superuser)
    role = membership.normalized_role if membership is not None else ''
    role_label = membership.role_label if membership is not None else ''
    return {
        'current_membership': membership,
        'current_membership_role': role,
        'current_membership_role_label': role_label,
        'rbac_can_write': is_super or bool(membership and membership.can_write),
        'rbac_can_manage': is_super or bool(membership and membership.can_manage),
        'rbac_is_owner': is_super or bool(membership and membership.is_owner),
    }


def active_company(request):
    user = getattr(request, 'user', None)
    company = resolve_current_company(request)
    membership = resolve_current_membership(request)
    rbac_ctx = _rbac_context(request, membership)

    if _is_htmx_partial_request(request):
        return {
            'current_company': company,
            'user_companies': [],
            'nav_pending_proposals_count': 0,
            'nav_overdue_promissories_count': 0,
            **rbac_ctx,
        }

    if user and user.is_authenticated:
        companies = getattr(request, '_user_companies', None)
        if companies is None:
            companies = list(user.get_companies())
    else:
        companies = []

    pending_proposals_count = getattr(request, '_nav_pending_proposals_count', None)
    overdue_promissories_count = getattr(request, '_nav_overdue_promissories_count', None)

    if company is not None:
        today = timezone.localdate()
        # Usa a versão capturada antes das leituras da view para impedir cache poisoning concorrente
        pre_read_ver = getattr(request, '_company_cache_version', None)
        current_ver = get_company_cache_version(company.pk)
        write_ver = pre_read_ver if pre_read_ver is not None else current_ver

        if pending_proposals_count is not None and overdue_promissories_count is not None:
            set_cached_nav_counts(
                company.pk,
                today,
                pending_proposals=pending_proposals_count,
                overdue_promissories=overdue_promissories_count,
                version=write_ver,
            )
        else:
            cached = get_cached_nav_counts(company.pk, today, version=current_ver)
            if cached is not None:
                if pending_proposals_count is None:
                    pending_proposals_count = cached['pending_proposals']
                if overdue_promissories_count is None:
                    overdue_promissories_count = cached['overdue_promissories']
                if (
                    cached['pending_proposals'] != pending_proposals_count
                    or cached['overdue_promissories'] != overdue_promissories_count
                ):
                    set_cached_nav_counts(
                        company.pk,
                        today,
                        pending_proposals=pending_proposals_count,
                        overdue_promissories=overdue_promissories_count,
                        version=write_ver,
                    )
            else:
                from apps.loans.models import Loan, LoanPayment

                # Quando ambos são consultados aqui, a leitura ocorre após current_ver
                if pending_proposals_count is None and overdue_promissories_count is None:
                    write_ver = current_ver

                if pending_proposals_count is None:
                    pending_proposals_count = Loan.objects.filter(
                        company=company,
                        status=Loan.STATUS_PENDING_APPROVAL,
                    ).count()
                if overdue_promissories_count is None:
                    overdue_promissories_count = (
                        LoanPayment.objects.filter(loan__company=company).overdue(today).count()
                    )
                set_cached_nav_counts(
                    company.pk,
                    today,
                    pending_proposals=pending_proposals_count,
                    overdue_promissories=overdue_promissories_count,
                    version=write_ver,
                )
    else:
        pending_proposals_count = 0
        overdue_promissories_count = 0

    return {
        'current_company': company,
        'user_companies': companies,
        'nav_pending_proposals_count': pending_proposals_count,
        'nav_overdue_promissories_count': overdue_promissories_count,
        **rbac_ctx,
    }
