"""مجمع اتصالات HTTP مشترك لإعادة استخدام TCP/TLS (Keep-Alive).

يوفر جلسة `requests.Session` مهيّأة بحجم تجمع مناسب للتنفيذ المتوازي، مع
التحقق تلقائياً من عدم وجود mock نشط على `requests.get`/`requests.post`
كي تظل الاختبارات التي تستبدل `requests.*` متوافقة بالكامل.
"""

import os
import threading
import requests
from requests.adapters import HTTPAdapter

_ORIG_GET = requests.get
_ORIG_POST = requests.post
_ORIG_SESSION = requests.Session

_POOL_CONNECTIONS = max(
    4, int(os.environ.get("HTTP_POOL_CONNECTIONS", "16") or 16)
)
_POOL_MAXSIZE = max(
    8, int(os.environ.get("HTTP_POOL_MAXSIZE", "32") or 32)
)

_LOCK = threading.Lock()
_SHARED_SESSION = None


def configure_session(
    session,
    pool_connections=_POOL_CONNECTIONS,
    pool_maxsize=_POOL_MAXSIZE,
):
    """تهيئة جلسة requests لإعادة استخدام الاتصالات بكفاءة عالية."""
    adapter = HTTPAdapter(
        pool_connections=pool_connections,
        pool_maxsize=pool_maxsize,
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def get_session():
    """إرجاع جلسة HTTP المشتركة (Lazy & Thread-safe)."""
    global _SHARED_SESSION
    if _SHARED_SESSION is None:
        with _LOCK:
            if _SHARED_SESSION is None:
                _SHARED_SESSION = configure_session(requests.Session())
    return _SHARED_SESSION


def get(url, requests_mod=requests, **kwargs):
    """GET عبر التجمع المشترك، مع احترام أي mock على requests.get."""
    if requests_mod.get is not _ORIG_GET:
        return requests_mod.get(url, **kwargs)
    return get_session().get(url, **kwargs)


def post(url, requests_mod=requests, **kwargs):
    """POST عبر التجمع المشترك، مع احترام أي mock على requests.post."""
    if requests_mod.post is not _ORIG_POST:
        return requests_mod.post(url, **kwargs)
    return get_session().post(url, **kwargs)


def is_session_mocked(requests_mod=requests):
    """هل استُبدلت requests.Session بـ mock في اختبار؟"""
    return requests_mod.Session is not _ORIG_SESSION
