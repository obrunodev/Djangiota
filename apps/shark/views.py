import json

from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.users.mixins import (
    company_required,
    resolve_current_company,
    resolve_current_membership,
)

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

    # Ajusta CTAs conforme papel RBAC do usuário para não oferecer links 403
    membership = resolve_current_membership(request)
    is_super = bool(request.user.is_superuser)
    can_write = is_super or bool(membership and membership.can_write)
    can_manage = is_super or bool(membership and membership.can_manage)
    if not can_manage:
        filtered_msgs = []
        for raw_msg in data['messages']:
            msg = dict(raw_msg)
            if not can_write:
                msg.pop('secondary_cta_label', None)
                msg.pop('secondary_cta_url', None)
                msg.pop('secondary_cta_external', None)
            if msg.get('fallback_cta_url'):
                msg['cta_label'] = msg['fallback_cta_label']
                msg['cta_url'] = msg['fallback_cta_url']
            msg.pop('fallback_cta_label', None)
            msg.pop('fallback_cta_url', None)
            filtered_msgs.append(msg)
        data['messages'] = filtered_msgs
    else:
        for msg in data['messages']:
            msg.pop('fallback_cta_label', None)
            msg.pop('fallback_cta_url', None)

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
