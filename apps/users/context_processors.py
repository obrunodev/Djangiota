from .mixins import resolve_current_company


def active_company(request):
    user = getattr(request, 'user', None)
    companies = user.get_companies() if user and user.is_authenticated else []
    return {
        'current_company': resolve_current_company(request),
        'user_companies': companies,
    }
