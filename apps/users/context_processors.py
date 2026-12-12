from django.utils import timezone

from .mixins import resolve_current_company


def active_company(request):
    user = getattr(request, 'user', None)
    company = resolve_current_company(request)
    if user and user.is_authenticated:
        companies = getattr(request, '_user_companies', None)
        if companies is None:
            companies = list(user.get_companies())
    else:
        companies = []

    pending_proposals_count = getattr(request, '_nav_pending_proposals_count', None)
    overdue_promissories_count = getattr(request, '_nav_overdue_promissories_count', None)

    if company is not None:
        from apps.loans.models import Loan, LoanPayment

        if pending_proposals_count is None:
            pending_proposals_count = Loan.objects.filter(
                company=company,
                status=Loan.STATUS_PENDING_APPROVAL,
            ).count()
        if overdue_promissories_count is None:
            today = timezone.localdate()
            overdue_promissories_count = (
                LoanPayment.objects.filter(loan__company=company).overdue(today).count()
            )
    else:
        pending_proposals_count = 0
        overdue_promissories_count = 0

    return {
        'current_company': company,
        'user_companies': companies,
        'nav_pending_proposals_count': pending_proposals_count,
        'nav_overdue_promissories_count': overdue_promissories_count,
    }
