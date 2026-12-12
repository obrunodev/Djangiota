import ipaddress
import uuid
from datetime import date, datetime
from decimal import Decimal

from apps.users.models import AuditLog


def _sanitize_value(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _sanitize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_sanitize_value(item) for item in value]
    return str(value)


def sanitize_audit_payload(data: dict | None) -> dict:
    if not data:
        return {}
    return {str(k): _sanitize_value(v) for k, v in data.items()}


def extract_client_ip(request) -> str | None:
    if request is None:
        return None
    raw_ip = (request.META.get('REMOTE_ADDR') or '').strip()
    if not raw_ip:
        return None
    try:
        return str(ipaddress.ip_address(raw_ip))
    except ValueError:
        return None


class AuditLogService:
    """Registra eventos imutáveis de governança e auditoria por empresa/carteira."""

    @classmethod
    def log(
        cls,
        *,
        company,
        actor=None,
        action: str,
        target_type: str = '',
        target_id: str | int = '',
        target_label: str = '',
        before: dict | None = None,
        after: dict | None = None,
        request=None,
    ) -> AuditLog:
        actor_obj = actor if getattr(actor, 'is_authenticated', False) else None
        username = getattr(actor_obj, 'username', '') if actor_obj is not None else ''
        return AuditLog.objects.create(
            company=company,
            actor=actor_obj,
            actor_username=username,
            action=action,
            target_type=(target_type or '')[:48],
            target_id=str(target_id)[:64] if target_id not in (None, '') else '',
            target_label=(target_label or '')[:200],
            before_data=sanitize_audit_payload(before),
            after_data=sanitize_audit_payload(after),
            ip_address=extract_client_ip(request),
        )
