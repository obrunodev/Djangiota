from django.utils.functional import SimpleLazyObject


def get_current_company(request):
    if not request.user.is_authenticated:
        request._user_companies = []
        return None

    companies = list(request.user.companies.select_related('bonus_policy').all())
    request._user_companies = companies
    if not companies:
        return None

    company_id = request.session.get('current_company_id')
    if company_id is not None:
        company_id_str = str(company_id)
        for company in companies:
            if str(company.pk) == company_id_str:
                return company

    first_company = companies[0]
    request.session['current_company_id'] = first_company.id
    return first_company


class CurrentCompanyMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.current_company = SimpleLazyObject(lambda: get_current_company(request))
        response = self.get_response(request)
        return response
