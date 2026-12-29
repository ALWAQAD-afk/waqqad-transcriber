"""إدارة مجمع اتصالات PostgreSQL المركزي لمشروع مفرغ الوقاد."""

import atexit
import logging
import os
import threading
from contextlib import contextmanager
from typing import Optional

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

log = logging.getLogger("db")

POOL_MIN_SIZE = int(os.environ.get("DATABASE_POOL_MIN", "1"))
POOL_MAX_SIZE = int(os.environ.get("DATABASE_POOL_MAX", "10"))
POOL_TIMEOUT = float(os.environ.get("DATABASE_POOL_TIMEOUT", "30.0"))
POOL_MAX_IDLE = float(os.environ.get("DATABASE_POOL_MAX_IDLE", "180.0"))

_POOLS: dict[str, ConnectionPool] = {}
_POOL_LOCK = threading.Lock()


def get_default_database_url() -> str:
    return (
        os.environ.get("DATABASE_URL")
        or os.environ.get("WARRAQ_DATABASE_URL")
        or ""
    ).strip()


def get_pool(conninfo: Optional[str] = None) -> ConnectionPool:
    """استرجاع مجمع الاتصالات المناسب لعنوان قاعدة البيانات المحدد (Thread-safe)."""
    global _POOLS
    url = (conninfo or get_default_database_url()).strip()
    if not url:
        raise RuntimeError("DATABASE_URL is not configured")

    pool = _POOLS.get(url)
    if pool is not None:
        return pool

    with _POOL_LOCK:
        pool = _POOLS.get(url)
        if pool is not None:
            return pool

        pool_kwargs = {
            "conninfo": url,
            "min_size": POOL_MIN_SIZE,
            "max_size": POOL_MAX_SIZE,
            "timeout": POOL_TIMEOUT,
            "max_idle": POOL_MAX_IDLE,
            "open": True,
            "kwargs": {
                "row_factory": dict_row,
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 5,
            },
        }
        check_fn = getattr(ConnectionPool, "check_connection", None)
        if check_fn is not None:
            pool_kwargs["check"] = check_fn
        pool = ConnectionPool(**pool_kwargs)
        _POOLS[url] = pool
        log.info(
            "Created central PostgreSQL connection pool (min=%s, max=%s)",
            POOL_MIN_SIZE,
            POOL_MAX_SIZE,
        )

    return pool


@contextmanager
def get_db_connection(conninfo: Optional[str] = None):
    """استعارة اتصال من مجمع الاتصالات المركزي وإرجاعه تلقائياً عند انتهاء السياق."""
    pool = get_pool(conninfo)
    with pool.connection() as conn:
        yield conn


def close_all_pools():
    """إغلاق جميع مجمعات الاتصالات المفتوحة عند إنهاء التطبيق."""
    global _POOLS
    with _POOL_LOCK:
        items = list(_POOLS.items())
        _POOLS.clear()
    for url, pool in items:
        try:
            pool.close()
        except Exception:
            pass


atexit.register(close_all_pools)
