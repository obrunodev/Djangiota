from django.utils.functional import SimpleLazyObject

from .cache import get_company_cache_version


def get_current_company(request):
    if not request.user.is_authenticated:
        request._user_companies = []
        request._company_memberships_by_id = {}
        request._current_membership = None
        return None

    memberships = list(
        request.user.company_memberships.select_related(
            'company', 'company__bonus_policy'
        ).order_by('company__name')
    )
    companies = [m.company for m in memberships]
    request._user_companies = companies
    request._company_memberships_by_id = {m.company_id: m for m in memberships}
    if not memberships:
        request._current_membership = None
        return None

    selected_membership = None
    company_id = request.session.get('current_company_id')
    if company_id is not None:
        company_id_str = str(company_id)
        for membership in memberships:
            if str(membership.company_id) == company_id_str:
                selected_membership = membership
                break

    if selected_membership is None:
        selected_membership = memberships[0]
        request.session['current_company_id'] = selected_membership.company_id

    request._current_membership = selected_membership
    request._company_cache_version = get_company_cache_version(selected_membership.company_id)
    return selected_membership.company


class CurrentCompanyMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.current_company = SimpleLazyObject(lambda: get_current_company(request))
        response = self.get_response(request)
        return response
