from django.utils import timezone

from .mixins import resolve_current_company


def active_company(request):
    user = getattr(request, 'user', None)
    company = resolve_current_company(request)
    companies = user.get_companies() if user and user.is_authenticated else []

    pending_proposals_count = 0
    overdue_promissories_count = 0
    if company is not None:
        from apps.loans.models import Loan, LoanPayment

        today = timezone.localdate()
        pending_proposals_count = Loan.objects.filter(
            company=company,
            status=Loan.STATUS_PENDING_APPROVAL,
        ).count()
        overdue_promissories_count = LoanPayment.objects.filter(
            loan__company=company,
            loan__status__in=[Loan.STATUS_ACTIVE, Loan.STATUS_OVERDUE],
            status__in=[
                LoanPayment.STATUS_OVERDUE,
                LoanPayment.STATUS_PENDING,
                LoanPayment.STATUS_PARTIALLY_PAID,
            ],
            due_date__lt=today,
        ).count()

    return {
        'current_company': company,
        'user_companies': companies,
        'nav_pending_proposals_count': pending_proposals_count,
        'nav_overdue_promissories_count': overdue_promissories_count,
    }
