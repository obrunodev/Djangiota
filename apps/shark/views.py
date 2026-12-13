import json
from datetime import datetime, timedelta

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
SNOOZE_SESSION_KEY = 'shark_snoozed_until'
MAX_MESSAGE_ID_LEN = 160
VALID_DISMISS_ACTIONS = {'dismiss', 'snooze', 'reset'}


def _company_bucket_key(company) -> str:
    return str(company.pk)


def _get_today_dismissed(request, company) -> set[str]:
    """Lê avisos dispensados hoje estritamente isolados pela empresa ativa (read-only)."""
    today_key = timezone.localdate().isoformat()
    store = request.session.get(SESSION_KEY)
    if not isinstance(store, dict):
        return set()
    day_data = store.get(today_key)
    if isinstance(day_data, dict):
        raw_ids = day_data.get(_company_bucket_key(company), [])
        return {mid for mid in raw_ids if isinstance(mid, str)}
    return set()


def _save_today_dismissed(request, company, ids: set[str]) -> None:
    today_key = timezone.localdate().isoformat()
    old_store = request.session.get(SESSION_KEY)
    day_map = {}
    if isinstance(old_store, dict) and isinstance(old_store.get(today_key), dict):
        day_map = dict(old_store[today_key])
    day_map[_company_bucket_key(company)] = sorted(ids)
    request.session[SESSION_KEY] = {today_key: day_map}
    request.session.modified = True


def _get_active_snoozed(request, company) -> dict[str, str]:
    """Lê itens adiados vigentes na sessão para a empresa ativa (100% read-only em GET)."""
    raw_store = request.session.get(SNOOZE_SESSION_KEY)
    if not isinstance(raw_store, dict):
        return {}
    company_map = raw_store.get(_company_bucket_key(company))
    if not isinstance(company_map, dict):
        return {}
    now = timezone.now()
    active: dict[str, str] = {}
    for msg_id, iso_ts in company_map.items():
        if not isinstance(msg_id, str) or not isinstance(iso_ts, str):
            continue
        try:
            until_dt = datetime.fromisoformat(iso_ts)
            if timezone.is_naive(until_dt):
                until_dt = timezone.make_aware(until_dt, timezone.get_current_timezone())
            if until_dt > now:
                active[msg_id] = iso_ts
        except ValueError:
            continue
    return active


def _save_snoozed(request, company, company_map: dict[str, str]) -> None:
    old_store = request.session.get(SNOOZE_SESSION_KEY)
    full_store = {}
    if isinstance(old_store, dict):
        for key, val in old_store.items():
            if isinstance(key, str) and isinstance(val, dict):
                full_store[key] = dict(val)
    full_store[_company_bucket_key(company)] = company_map
    request.session[SNOOZE_SESSION_KEY] = full_store
    request.session.modified = True


def _sanitize_cta_item(
    raw_item: dict,
    *,
    can_write: bool,
    can_manage: bool,
    is_owner: bool,
) -> dict:
    """Sanitiza CTAs e permissões por papel RBAC sem mutar o payload em cache."""
    item = dict(raw_item)
    requires_owner = bool(item.pop('requires_owner', False))
    requires_manage = bool(item.pop('requires_manage', False))
    requires_write = bool(item.pop('requires_write', False))
    fallback_label = item.pop('fallback_cta_label', None)
    fallback_url = item.pop('fallback_cta_url', None)
    fallback_title = item.pop('fallback_title', None)

    if not can_write:
        item.pop('secondary_cta_label', None)
        item.pop('secondary_cta_url', None)
        item.pop('secondary_cta_external', None)

    if not can_manage and fallback_title:
        item['title'] = fallback_title

    if requires_owner and not is_owner:
        if fallback_url:
            item['cta_label'] = fallback_label
            item['cta_url'] = fallback_url
        else:
            item.pop('cta_label', None)
            item.pop('cta_url', None)
    elif requires_manage and not can_manage:
        if fallback_url:
            item['cta_label'] = fallback_label
            item['cta_url'] = fallback_url
        else:
            item.pop('cta_label', None)
            item.pop('cta_url', None)
    elif requires_write and not can_write:
        item.pop('cta_label', None)
        item.pop('cta_url', None)
    elif not can_manage and fallback_url:
        item['cta_label'] = fallback_label
        item['cta_url'] = fallback_url

    return item


@company_required
@require_GET
def shark_briefing(request):
    """Retorna o briefing JSON priorizado do Tubarão 3.0 respeitando RBAC e snooze por carteira."""
    company = resolve_current_company(request)
    dismissed = _get_today_dismissed(request, company)
    active_snoozed = _get_active_snoozed(request, company)

    data = SharkAdvisorService.build_briefing(
        company,
        dismissed_ids=dismissed,
        snoozed_ids=set(active_snoozed.keys()),
    )

    membership = resolve_current_membership(request)
    is_super = bool(request.user.is_superuser)
    is_owner = is_super or bool(membership and membership.is_owner)
    can_manage = is_super or bool(membership and membership.can_manage)
    can_write = is_super or bool(membership and membership.can_write)
    role = 'owner' if is_super else (membership.normalized_role if membership else 'viewer')
    role_label = (
        'Proprietário' if is_super else (membership.role_label if membership else 'Visualizador')
    )

    # Sanitiza messages, extra_insights, mission e setup_health sem mutar o cache compartilhado
    data['messages'] = [
        _sanitize_cta_item(
            m, can_write=can_write, can_manage=can_manage, is_owner=is_owner
        )
        for m in data['messages']
    ]

    filtered_extra = []
    for raw_ins in data.get('extra_insights', []):
        if raw_ins.get('requires_manage') and not can_manage:
            continue
        if raw_ins.get('requires_owner') and not is_owner:
            continue
        filtered_extra.append(
            _sanitize_cta_item(
                raw_ins, can_write=can_write, can_manage=can_manage, is_owner=is_owner
            )
        )
    data['extra_insights'] = filtered_extra

    if not can_manage and isinstance(data.get('summary'), dict):
        summary = dict(data['summary'])
        summary['recent_reversals_count'] = 0
        data['summary'] = summary

    mission = dict(data.get('mission', {}))
    mission['items'] = [
        _sanitize_cta_item(
            m, can_write=can_write, can_manage=can_manage, is_owner=is_owner
        )
        for m in mission.get('items', [])
    ]
    data['mission'] = mission

    setup = dict(data.get('setup_health', {}))
    setup['items'] = [
        _sanitize_cta_item(
            s, can_write=can_write, can_manage=can_manage, is_owner=is_owner
        )
        for s in setup.get('items', [])
    ]
    filtered_guides = []
    for raw_guide in setup.get('guides', []):
        guide = dict(raw_guide)
        req_owner = bool(guide.pop('requires_owner', False))
        req_manage = bool(guide.pop('requires_manage', False))
        req_write = bool(guide.pop('requires_write', False))
        fb_req_write = bool(guide.pop('fallback_requires_write', False))
        fb_label = guide.pop('fallback_cta_label', None)
        fb_url = guide.pop('fallback_cta_url', None)

        if req_owner and not is_owner:
            continue
        if req_write and not can_write:
            continue
        if req_manage and not can_manage:
            if fb_url and (not fb_req_write or can_write):
                guide['cta_label'] = fb_label or guide.get('cta_label', 'Guiar')
                guide['cta_url'] = fb_url
            else:
                continue
        filtered_guides.append(guide)
    setup['guides'] = filtered_guides
    data['setup_health'] = setup

    data['rbac'] = {
        'role': role,
        'role_label': role_label,
        'can_write': can_write,
        'can_manage': can_manage,
        'is_owner': is_owner,
    }

    return JsonResponse(data)


@company_required
@require_POST
def shark_dismiss(request):
    """Dispensa (hoje), adia (snooze N min) ou restaura avisos da carteira ativa na sessão."""
    company = resolve_current_company(request)
    payload = {}
    if request.content_type and 'application/json' in request.content_type:
        try:
            parsed = json.loads(request.body.decode('utf-8') or '{}')
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({'ok': False, 'error': 'JSON inválido.'}, status=400)
        if not isinstance(parsed, dict):
            return JsonResponse(
                {'ok': False, 'error': 'Payload deve ser um objeto JSON.'}, status=400
            )
        payload = parsed
    else:
        payload = request.POST

    raw_action = payload.get('action', 'dismiss')
    if raw_action is None:
        raw_action = 'dismiss'
    if not isinstance(raw_action, str):
        return JsonResponse({'ok': False, 'error': 'action inválido.'}, status=400)
    action = raw_action.strip() or 'dismiss'
    if action not in VALID_DISMISS_ACTIONS:
        return JsonResponse({'ok': False, 'error': 'action não suportado.'}, status=400)

    if action == 'reset':
        _save_today_dismissed(request, company, set())
        _save_snoozed(request, company, {})
        return JsonResponse({'ok': True, 'dismissed_count': 0, 'snoozed_count': 0})

    raw_msg_id = payload.get('message_id', '')
    if not isinstance(raw_msg_id, str):
        return JsonResponse({'ok': False, 'error': 'message_id inválido.'}, status=400)
    message_id = raw_msg_id.strip()
    if not message_id or len(message_id) > MAX_MESSAGE_ID_LEN:
        return JsonResponse(
            {'ok': False, 'error': 'message_id obrigatório (máx. 160 caracteres).'}, status=400
        )

    dismissed = _get_today_dismissed(request, company)
    snoozed = _get_active_snoozed(request, company)

    if action == 'snooze':
        raw_minutes = payload.get('minutes', 120)
        if isinstance(raw_minutes, bool):
            return JsonResponse({'ok': False, 'error': 'minutes inválido.'}, status=400)
        try:
            minutes_int = int(raw_minutes)
        except (TypeError, ValueError):
            return JsonResponse({'ok': False, 'error': 'minutes inválido.'}, status=400)
        minutes = max(15, min(480, minutes_int))
        until_dt = timezone.now() + timedelta(minutes=minutes)
        dismissed.discard(message_id)
        snoozed[message_id] = until_dt.isoformat()
        _save_today_dismissed(request, company, dismissed)
        _save_snoozed(request, company, snoozed)
        return JsonResponse(
            {
                'ok': True,
                'snoozed_count': len(snoozed),
                'dismissed_count': len(dismissed),
                'snoozed_until': snoozed[message_id],
            }
        )

    snoozed.pop(message_id, None)
    dismissed.add(message_id)
    _save_today_dismissed(request, company, dismissed)
    _save_snoozed(request, company, snoozed)
    return JsonResponse(
        {
            'ok': True,
            'dismissed_count': len(dismissed),
            'snoozed_count': len(snoozed),
        }
    )
