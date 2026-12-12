from datetime import date

from django.core.cache import cache
from django.db import connection, transaction

COMPANY_CACHE_TTL_SECONDS = 60


def _company_version_key(company_id: int) -> str:
    return f'djangiota:company_ver:{company_id}'


def _bump_company_cache_version(company_id: int) -> None:
    key = _company_version_key(company_id)
    # Usa add atômico (SET NX) no cold-start para impedir regressão de versão sob concorrência
    if not cache.add(key, 2, timeout=None):
        try:
            cache.incr(key)
        except ValueError:
            cache.add(key, 2, timeout=None)


def get_company_cache_version(company_id: int) -> int:
    return int(cache.get(_company_version_key(company_id), 1))


def invalidate_company_caches(company_id: int | None) -> None:
    """Invalida contadores de sidebar e briefing do Shark da empresa imediatamente e pós-commit."""
    if not company_id:
        return
    cid = int(company_id)
    _bump_company_cache_version(cid)
    if connection.in_atomic_block:
        transaction.on_commit(lambda target_id=cid: _bump_company_cache_version(target_id))


def _nav_counts_key(company_id: int, ref_date: date, version: int | None = None) -> str:
    ver = version if version is not None else get_company_cache_version(company_id)
    return f'djangiota:nav_counts:{company_id}:v{ver}:{ref_date.isoformat()}'


def get_cached_nav_counts(
    company_id: int,
    ref_date: date,
    *,
    version: int | None = None,
) -> dict[str, int] | None:
    return cache.get(_nav_counts_key(company_id, ref_date, version=version))


def set_cached_nav_counts(
    company_id: int,
    ref_date: date,
    *,
    pending_proposals: int,
    overdue_promissories: int,
    ttl_seconds: int = COMPANY_CACHE_TTL_SECONDS,
    version: int | None = None,
) -> None:
    cache.set(
        _nav_counts_key(company_id, ref_date, version=version),
        {
            'pending_proposals': int(pending_proposals),
            'overdue_promissories': int(overdue_promissories),
        },
        timeout=ttl_seconds,
    )


def _shark_briefing_key(company_id: int, ref_date: date, version: int | None = None) -> str:
    ver = version if version is not None else get_company_cache_version(company_id)
    return f'djangiota:shark_briefing:{company_id}:v{ver}:{ref_date.isoformat()}'


def get_cached_shark_briefing(
    company_id: int,
    ref_date: date,
    *,
    version: int | None = None,
) -> dict | None:
    return cache.get(_shark_briefing_key(company_id, ref_date, version=version))


def set_cached_shark_briefing(
    company_id: int,
    ref_date: date,
    payload: dict,
    *,
    ttl_seconds: int = COMPANY_CACHE_TTL_SECONDS,
    version: int | None = None,
) -> None:
    cache.set(
        _shark_briefing_key(company_id, ref_date, version=version),
        payload,
        timeout=ttl_seconds,
    )
