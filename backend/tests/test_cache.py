"""
Redis is optional. The cache layer must degrade to a no-op (direct DB queries)
when the redis package is missing or REDIS_URL is unset, and must never crash
the app at import time.
"""
import importlib
import os
import sys

import pytest


def _reload_cache():
    import app.cache as cache

    return importlib.reload(cache)


def _restore_cache():
    """Reload app.cache in the normal environment after a test changed it.

    Reloading (rather than re-importing) keeps the same module object that the
    route modules already reference.
    """
    return _reload_cache()


def _assert_noop(cache):
    assert cache.get_redis() is None
    assert cache.cache_get("analytics:1:anything") is None
    cache.cache_set("analytics:1:anything", {"a": 1})  # must not raise
    cache.invalidate_user_analytics(1)  # must not raise


def test_import_survives_missing_redis_package():
    real_redis = sys.modules.get("redis")
    saved_url = os.environ.pop("REDIS_URL", None)
    sys.modules["redis"] = None  # makes `import redis` raise ImportError
    try:
        cache = _reload_cache()
        assert cache.redis is None
        _assert_noop(cache)
    finally:
        if real_redis is None:
            sys.modules.pop("redis", None)
        else:
            sys.modules["redis"] = real_redis
        if saved_url is not None:
            os.environ["REDIS_URL"] = saved_url
        _restore_cache()


def test_unset_redis_url_is_noop_without_connecting():
    saved_url = os.environ.pop("REDIS_URL", None)
    try:
        cache = _reload_cache()
        assert cache.REDIS_URL == ""
        if cache.redis is not None:
            original = cache.redis.from_url

            def _boom(*args, **kwargs):
                raise AssertionError("must not try to connect when REDIS_URL is unset")

            cache.redis.from_url = _boom
            try:
                _assert_noop(cache)
            finally:
                cache.redis.from_url = original
        else:
            _assert_noop(cache)
    finally:
        if saved_url is not None:
            os.environ["REDIS_URL"] = saved_url
        _restore_cache()


def test_unreachable_redis_degrades_to_noop():
    saved_url = os.environ.get("REDIS_URL")
    os.environ["REDIS_URL"] = "redis://127.0.0.1:1/0"
    try:
        cache = _reload_cache()
        if cache.redis is None:
            pytest.skip("redis package not installed")
        _assert_noop(cache)
    finally:
        if saved_url is None:
            os.environ.pop("REDIS_URL", None)
        else:
            os.environ["REDIS_URL"] = saved_url
        _restore_cache()
