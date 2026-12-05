"""
Lakehouse Service
Caches reads from the Databricks SQL Warehouse (project 2c) so repeated
requests don't wake a stopped warehouse — the Gold layer only changes when
the 2c pipeline runs, which is rare.
"""

import logging
import os
import threading
import time
from typing import Any, Callable

from repositories import lakehouse_repository

logger = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS = 43200  # 12 hours


class LakehouseService:
    """Thread-safe, in-memory TTL cache in front of lakehouse_repository reads.

    One entry per (function, arguments) pair, so e.g. get_anomalies(limit=50) and
    get_anomalies(limit=100) are cached separately. Errors are never cached: if
    the repository call raises, the exception propagates and the next call will
    try again.
    """

    def __init__(self, ttl_seconds: int | None = None) -> None:
        self.ttl_seconds = (
            ttl_seconds
            if ttl_seconds is not None
            else int(os.getenv("LAKEHOUSE_CACHE_TTL_SECONDS", DEFAULT_TTL_SECONDS))
        )
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, Any]] = {}

    def _cached(self, key: str, fetch: Callable[[], Any]) -> Any:
        with self._lock:
            entry = self._cache.get(key)
            if entry is not None:
                cached_at, value = entry
                if time.monotonic() - cached_at < self.ttl_seconds:
                    return value

        # Not under the lock: a slow warehouse call must not block other keys.
        # Known tradeoff: two concurrent requests for the same expired/missing
        # key can both reach the repository (and both wake the warehouse) —
        # acceptable at a 12h TTL with this site's traffic; not worth a
        # per-key in-flight guard unless that changes.
        value = fetch()

        with self._lock:
            self._cache[key] = (time.monotonic(), value)
        return value

    def get_summary(self) -> dict[str, Any]:
        return self._cached("summary", lakehouse_repository.get_summary)

    def get_anomalies(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._cached(
            f"anomalies:{limit}", lambda: lakehouse_repository.get_anomalies(limit=limit)
        )

    def get_rooms(self) -> list[dict[str, Any]]:
        return self._cached("rooms", lakehouse_repository.get_rooms)
