import json
import os
from typing import Any, Optional

# Redis is optional. If the package isn't installed, or REDIS_URL isn't set, or
# the server can't be reached, every cache call becomes a no-op and the route
# falls through to its direct DB query.
try:
    import redis
except ImportError:  # package not installed (e.g. a lean CI environment)
    redis = None

REDIS_URL = os.getenv("REDIS_URL", "").strip()
CACHE_TTL = int(os.getenv("CACHE_TTL", "60"))

_redis_client: Optional[Any] = None


def get_redis() -> Optional[Any]:
    global _redis_client
    if _redis_client is None:
        if redis is None or not REDIS_URL:
            return None
        try:
            _redis_client = redis.from_url(REDIS_URL, decode_responses=True)
            _redis_client.ping()
        except Exception:
            _redis_client = None
    return _redis_client


def cache_get(key: str) -> Optional[dict]:
    r = get_redis()
    if r is None:
        return None
    try:
        raw = r.get(key)
        if raw is not None:
            return json.loads(raw)
    except Exception:
        pass
    return None


def cache_set(key: str, value, ttl: int = CACHE_TTL) -> None:
    r = get_redis()
    if r is None:
        return
    try:
        r.setex(key, ttl, json.dumps(value, default=str))
    except Exception:
        pass


def invalidate_user_analytics(user_id: int) -> None:
    r = get_redis()
    if r is None:
        return
    try:
        cursor = 0
        prefix = f"analytics:{user_id}:"
        while True:
            cursor, keys = r.scan(cursor, match=f"{prefix}*", count=100)
            if keys:
                r.delete(*keys)
            if cursor == 0:
                break
    except Exception:
        pass
