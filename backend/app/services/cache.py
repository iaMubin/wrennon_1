from collections import OrderedDict
import hashlib
import json
import os
import re
import time
from typing import Any, Optional

from app.api.agent import DummyRedis, get_redis
from app.logger import logger

_STOPWORDS = frozenset({"a", "an", "the", "is", "are", "was", "were", "do", "does", "can", "i", "my", "you", "your", "me", "to", "for", "of", "in", "on", "what", "how", "please", "tell"})
_LOCAL_LRU_MAX = 256
_local_cache: dict[str, OrderedDict[str, tuple[float, Any, set[str]]]] = {}


def _tenant() -> str:
    # Cached replies are per tenant: a shared key would serve one merchant's answer
    # (policies, prices, order data) to another merchant's customers.
    from app.db.tenancy import DEFAULT_TENANT_ID, current_tenant

    return current_tenant.get() or DEFAULT_TENANT_ID


def _normalize_query(text: str) -> str:
    cleaned = re.sub(r"[^\w\s]", " ", (text or "").lower())
    return " ".join(cleaned.split())


def _is_order_or_pii_specific(text: str) -> bool:
    """Never fuzzy-match queries containing digits, hashes, or emails across sessions."""
    raw = text or ""
    return bool(re.search(r"(\d|@|#|\border[-_\s]+[a-z0-9]{4,})", raw, re.IGNORECASE))


def _content_tokens(norm: str) -> set[str]:
    return {tok for tok in norm.split() if len(tok) >= 2 and tok not in _STOPWORDS}


def _digest(norm: str) -> str:
    return hashlib.md5(norm.encode(), usedforsecurity=False).hexdigest()


def _best_fuzzy_token_match(tokens: set[str], candidates: list[tuple[set[str], Any]]) -> Any | None:
    if len(tokens) < 3:
        return None
    best_score = 0.0
    best_val = None
    for cand_tokens, val in candidates:
        if not cand_tokens or len(cand_tokens) < 2:
            continue
        inter = len(tokens & cand_tokens)
        union = len(tokens | cand_tokens)
        if union <= 0:
            continue
        score = inter / union
        if inter >= 3 and score >= 0.75 and score > best_score:
            best_score = score
            best_val = val
    return best_val


async def get_cache(key: str) -> Optional[Any]:
    """Retrieve exact-normalized or safe-FAQ-similarity semantic cache hit."""
    tid = _tenant()
    norm = _normalize_query(key)
    if not norm:
        return None
    specific = _is_order_or_pii_specific(key)
    tokens = set() if specific else _content_tokens(norm)
    d = _digest(norm)

    try:
        r = get_redis()
        if not isinstance(r, DummyRedis):
            cache_key = f"semantic_cache:{tid}:{d}"
            data = await r.get(cache_key)
            if data:
                return json.loads(data)
            if not specific and len(tokens) >= 3:
                idx_raw = await r.hgetall(f"semantic_faq_idx:{tid}")
                if idx_raw:
                    parsed_candidates: list[tuple[set[str], str]] = []
                    for hkey, meta_str in idx_raw.items():
                        try:
                            meta = json.loads(meta_str)
                        except (json.JSONDecodeError, TypeError, ValueError) as exc:
                            logger.debug("Skipping malformed semantic index entry (%s)", type(exc).__name__)
                        else:
                            parsed_candidates.append((set(meta.get("tokens") or []), hkey))
                    best_hkey = _best_fuzzy_token_match(tokens, parsed_candidates)
                    if best_hkey:
                        hit_data = await r.get(f"semantic_cache:{tid}:{best_hkey}")
                        if hit_data:
                            return json.loads(hit_data)
        elif not os.environ.get("PYTEST_CURRENT_TEST"):
            bucket = _local_cache.get(tid)
            if bucket:
                now = time.monotonic()
                expired = [k for k, (exp, _, _) in bucket.items() if exp <= now]
                for ek in expired:
                    bucket.pop(ek, None)
                entry = bucket.get(d)
                if entry:
                    bucket.move_to_end(d)
                    return entry[1]
                if not specific and len(tokens) >= 3:
                    return _best_fuzzy_token_match(tokens, [(tks, val) for _, val, tks in bucket.values()])
    except Exception as e:
        logger.debug(f"Semantic cache read failed, treating as cache miss: {e}")
    return None


async def set_cache(key: str, value: Any, ttl: int = 3600) -> None:
    """Store normalized response in Redis (or bounded local FAQ cache in single-node dev)."""
    tid = _tenant()
    norm = _normalize_query(key)
    if not norm:
        return
    specific = _is_order_or_pii_specific(key)
    tokens = [] if specific else sorted(_content_tokens(norm))
    d = _digest(norm)

    try:
        r = get_redis()
        if not isinstance(r, DummyRedis):
            cache_key = f"semantic_cache:{tid}:{d}"
            await r.set(cache_key, json.dumps(value), ex=ttl)
            if not specific and len(tokens) >= 3:
                idx_key = f"semantic_faq_idx:{tid}"
                await r.hset(idx_key, d, json.dumps({"tokens": tokens}))
                await r.expire(idx_key, ttl)
        elif not os.environ.get("PYTEST_CURRENT_TEST"):
            bucket = _local_cache.setdefault(tid, OrderedDict())
            bucket[d] = (time.monotonic() + ttl, value, set(tokens))
            bucket.move_to_end(d)
            while len(bucket) > _LOCAL_LRU_MAX:
                bucket.popitem(last=False)
    except Exception as e:
        logger.debug(f"Semantic cache write failed, continuing without cache: {e}")


async def invalidate_tenant_cache(tenant_id: str | None = None) -> int:
    """Purge cached semantic responses for a tenant when KB documents change."""
    tid = tenant_id or _tenant()
    removed = 0
    local_bucket = _local_cache.pop(tid, None)
    if local_bucket:
        removed += len(local_bucket)
    try:
        r = get_redis()
        if not isinstance(r, DummyRedis):
            await r.delete(f"semantic_faq_idx:{tid}")
            pattern = f"semantic_cache:{tid}:*"
            scan_iter = getattr(r, "scan_iter", None)
            if callable(scan_iter):
                batch: list[str] = []
                async for k in scan_iter(match=pattern, count=100):
                    batch.append(k)
                    if len(batch) >= 100:
                        removed += int(await r.delete(*batch) or 0)
                        batch.clear()
                if batch:
                    removed += int(await r.delete(*batch) or 0)
    except Exception as e:
        logger.debug("Semantic cache invalidation skipped for tenant %s: %s", tid, e)
    return removed
