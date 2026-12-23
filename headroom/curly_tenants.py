"""Curly multi-tenant stats buckets (fork extension).

Resolves end-user id via FreeRouter loopback ``/api/v1/gateway/tenant`` and
accumulates per-tenant compression counters for ``GET /stats?tenant_id=``.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Any

import httpx

TENANT_RESOLVE_URL = os.environ.get(
    "HEADROOM_TENANT_RESOLVE_URL",
    "http://127.0.0.1:3000/api/v1/gateway/tenant",
)
CACHE_TTL_SECONDS = int(os.environ.get("HEADROOM_TENANT_CACHE_TTL", "300"))


class TenantResolver:
    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, str]] = {}
        self._lock = threading.Lock()

    def resolve(self, authorization: str | None) -> str | None:
        if not authorization or not TENANT_RESOLVE_URL:
            return None
        cache_key = hashlib.sha256(authorization.encode()).hexdigest()
        now = time.time()
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached and cached[0] > now:
                return cached[1]
        try:
            response = httpx.get(
                TENANT_RESOLVE_URL,
                headers={"Authorization": authorization},
                timeout=5.0,
            )
            if response.status_code != 200:
                return None
            data = response.json()
            user_id = data.get("user_id")
            if not user_id:
                return None
            with self._lock:
                self._cache[cache_key] = (now + CACHE_TTL_SECONDS, str(user_id))
            return str(user_id)
        except Exception:
            return None


class TenantBucketStore:
    def __init__(self) -> None:
        self._buckets: dict[str, dict[str, int | float]] = {}
        self._lock = threading.Lock()

    def record(
        self,
        tenant_id: str,
        *,
        prompt_tokens: int = 0,
        saved_tokens: int = 0,
    ) -> None:
        with self._lock:
            bucket = self._buckets.setdefault(
                tenant_id,
                {"total_requests": 0, "tokens_saved": 0, "prompt_tokens": 0},
            )
            bucket["total_requests"] = int(bucket["total_requests"]) + 1
            bucket["tokens_saved"] = int(bucket["tokens_saved"]) + max(0, saved_tokens)
            bucket["prompt_tokens"] = int(bucket["prompt_tokens"]) + max(0, prompt_tokens)

    def snapshot(self, tenant_id: str) -> dict[str, Any] | None:
        with self._lock:
            bucket = self._buckets.get(tenant_id)
            if not bucket:
                return None
            prompt = int(bucket["prompt_tokens"])
            saved = int(bucket["tokens_saved"])
            ratio = (saved / prompt) if prompt > 0 else 0.0
            return {
                "tenant_id": tenant_id,
                "total_requests": int(bucket["total_requests"]),
                "tokens_saved": saved,
                "compression_ratio": ratio,
            }


_resolver = TenantResolver()
_store = TenantBucketStore()


def tenant_resolver() -> TenantResolver:
    return _resolver


def tenant_store() -> TenantBucketStore:
    return _store


def record_from_stats_payload(tenant_id: str, payload: dict[str, Any]) -> None:
    """Increment tenant bucket from a full /stats tokens section."""
    tokens = payload.get("tokens") if isinstance(payload.get("tokens"), dict) else {}
    saved = int(tokens.get("saved", 0) or tokens.get("input_tokens_saved", 0) or 0)
    prompt = int(tokens.get("prompt", 0) or tokens.get("input", 0) or 0)
    tenant_store().record(tenant_id, prompt_tokens=prompt, saved_tokens=saved)