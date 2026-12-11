import json

from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.users.mixins import company_required, resolve_current_company

from .services import SharkAdvisorService

SESSION_KEY = 'shark_dismissed_by_day'


def _get_today_dismissed(request) -> set[str]:
    today_key = timezone.localdate().isoformat()
    store = request.session.get(SESSION_KEY) or {}
    return set(store.get(today_key, []))


def _save_today_dismissed(request, ids: set[str]) -> None:
    today_key = timezone.localdate().isoformat()
    request.session[SESSION_KEY] = {today_key: sorted(ids)}
    request.session.modified = True


@company_required
@require_GET
def shark_briefing(request):
    """Retorna o briefing JSON priorizado de pendências para o Avatar do Tubarão."""
    company = resolve_current_company(request)
    dismissed = _get_today_dismissed(request)
    data = SharkAdvisorService.build_briefing(company, dismissed_ids=dismissed)
    return JsonResponse(data)


@company_required
@require_POST
def shark_dismiss(request):
    """Dispensa uma fala específica por hoje ou restaura todas (action='reset')."""
    payload = {}
    if request.content_type and 'application/json' in request.content_type:
        try:
            payload = json.loads(request.body.decode('utf-8') or '{}')
        except (ValueError, UnicodeDecodeError):
            payload = {}
    else:
        payload = request.POST

    action = (payload.get('action') or 'dismiss').strip()
    if action == 'reset':
        _save_today_dismissed(request, set())
        return JsonResponse({'ok': True, 'dismissed_count': 0})

    message_id = (payload.get('message_id') or '').strip()
    if not message_id:
        return JsonResponse({'ok': False, 'error': 'message_id obrigatório.'}, status=400)

    dismissed = _get_today_dismissed(request)
    dismissed.add(message_id)
    _save_today_dismissed(request, dismissed)
    return JsonResponse({'ok': True, 'dismissed_count': len(dismissed)})
