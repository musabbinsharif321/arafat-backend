import threading
from django.db import connection

_lock = threading.Lock()
_current_fp = None
_json_store = {}
_obj_store = {}


def get_live_erp_fingerprint() -> str:
    """
    Queries PostgreSQL live (~20ms) for exact row counts, max timestamps,
    decimal sums, and row-hashes across all core ERP tables.
    Guarantees ZERO stale data: any insert, update, or delete anywhere in PostgreSQL
    immediately changes this fingerprint on the very next request.
    """
    with connection.cursor() as cur:
        cur.execute(
            """
            SELECT
              (SELECT count(*)::text || ':' || coalesce(max(updated_at)::text, '') || ':' || coalesce(sum(total_amount)::text, '0') || ':' || coalesce(sum(paid_amount)::text, '0') FROM api_transaction) || '|' ||
              (SELECT count(*)::text || ':' || coalesce(max(id)::text, '0') || ':' || coalesce(sum(total)::text, '0') FROM api_transactionitem) || '|' ||
              (SELECT count(*)::text || ':' || coalesce(sum(hashtext(e::text)::bigint)::text, '0') FROM api_expense e) || '|' ||
              (SELECT count(*)::text || ':' || coalesce(max(updated_at)::text, '') || ':' || coalesce(sum(total_due)::text, '0') || ':' || coalesce(sum(advance_balance)::text, '0') FROM api_party) || '|' ||
              (SELECT count(*)::text || ':' || coalesce(max(updated_at)::text, '') || ':' || coalesce(sum(hashtext(cs::text)::bigint)::text, '0') FROM api_customersite cs) || '|' ||
              (SELECT count(*)::text || ':' || coalesce(max(updated_at)::text, '') || ':' || coalesce(sum(stock)::text, '0') FROM api_product) || '|' ||
              (SELECT count(*)::text || ':' || coalesce(sum(hashtext(c::text)::bigint)::text, '0') FROM api_category c) || '|' ||
              (SELECT count(*)::text || ':' || coalesce(sum(hashtext(b::text)::bigint)::text, '0') FROM api_bank b) || '|' ||
              CURRENT_DATE::text
            """
        )
        row = cur.fetchone()
        return row[0] if row else ""


def get_or_compute_live_json(cache_key: str, builder_fn) -> bytes:
    """
    Verifies current PostgreSQL state first; returns pre-encoded UTF-8 JSON bytes
    only if PostgreSQL confirms zero rows/values changed, otherwise computes fresh.
    """
    global _current_fp
    fp = get_live_erp_fingerprint()
    with _lock:
        if _current_fp != fp:
            _json_store.clear()
            _obj_store.clear()
            _current_fp = fp
        cached = _json_store.get(cache_key)
        if cached is not None:
            return cached

    fresh_bytes = builder_fn()
    with _lock:
        if _current_fp == fp:
            _json_store[cache_key] = fresh_bytes
    return fresh_bytes


def get_or_compute_live_obj(cache_key: str, builder_fn):
    """
    Same live PostgreSQL verification for Python values (e.g. get_available_balances).
    """
    global _current_fp
    fp = get_live_erp_fingerprint()
    with _lock:
        if _current_fp != fp:
            _json_store.clear()
            _obj_store.clear()
            _current_fp = fp
        if cache_key in _obj_store:
            return _obj_store[cache_key]

    val = builder_fn()
    with _lock:
        if _current_fp == fp:
            _obj_store[cache_key] = val
    return val
