"""HTTP helper for live adapters: disk cache, retries, Retry-After, rate limit.

Tests inject an ``httpx.MockTransport``; no test calls the network.
Secrets (tokens, passwords) are never logged, cached or put in provenance.
Cache keys are our own strings; cache files store only response bodies and the
request URL (never headers or credentials).
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from app.deps import settings


class HttpError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class RateLimitError(HttpError):
    """Server kept returning HTTP 429/503 after all retries."""


def cache_root() -> Path:
    path = Path(settings.CACHE_DIR)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path  # backend/.cache
    return path


class CachedHttpClient:
    """Small opinionated HTTP client for live adapters.

    - Disk cache: body + meta file per cache key, TTL from settings.
    - Retries: 429/500/502/503/504 and transport errors; honours Retry-After.
    - Rate limit: minimum interval between requests to the same host.
    """

    def __init__(
        self,
        cache_dir: Path | str | None = None,
        *,
        timeout: float | None = None,
        max_retries: int | None = None,
        backoff_seconds: float | None = None,
        min_interval_seconds: float | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.cache_dir = Path(cache_dir) if cache_dir is not None else cache_root()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.timeout = settings.HTTP_TIMEOUT_SECONDS if timeout is None else timeout
        self.max_retries = settings.HTTP_MAX_RETRIES if max_retries is None else max_retries
        self.backoff_seconds = settings.HTTP_BACKOFF_SECONDS if backoff_seconds is None else backoff_seconds
        self.min_interval_seconds = (
            settings.HTTP_MIN_INTERVAL_SECONDS if min_interval_seconds is None else min_interval_seconds
        )
        self._sleep = sleep
        self._last_request: dict[str, float] = {}
        self._client = httpx.Client(
            timeout=self.timeout,
            follow_redirects=True,
            transport=transport,
            headers={"User-Agent": "AetherField/0.1 (local pilot; offline-capable)"},
        )

    # ------------------------------------------------------------------ cache
    def _paths(self, key: str, suffix: str) -> tuple[Path, Path]:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:40]
        return self.cache_dir / f"{digest}{suffix}", self.cache_dir / f"{digest}.meta.json"

    def _cache_read(self, key: str, suffix: str, ttl_seconds: float) -> bytes | None:
        body_path, meta_path = self._paths(key, suffix)
        if not body_path.exists() or not meta_path.exists():
            return None
        try:
            info = json.loads(meta_path.read_text(encoding="utf-8"))
            fetched_at = float(info.get("fetched_at", 0.0))
        except Exception:
            return None
        if float(ttl_seconds) > 0 and (time.time() - fetched_at) > float(ttl_seconds):
            return None
        try:
            return body_path.read_bytes()
        except Exception:
            return None

    def _cache_write(self, key: str, suffix: str, url: str, body: bytes) -> Path:
        body_path, meta_path = self._paths(key, suffix)
        tmp = body_path.with_name(body_path.name + ".tmp")
        tmp.write_bytes(body)
        tmp.replace(body_path)
        meta_path.write_text(
            json.dumps({"key": key, "url": url, "fetched_at": time.time()}),
            encoding="utf-8",
        )
        return body_path

    # -------------------------------------------------------------- politeness
    def _throttle(self, url: str) -> None:
        host = urlsplit(url).netloc
        now = time.monotonic()
        last = self._last_request.get(host)
        if last is not None and self.min_interval_seconds > 0:
            wait = self.min_interval_seconds - (now - last)
            if wait > 0:
                self._sleep(wait)
        self._last_request[host] = time.monotonic()

    @staticmethod
    def _retry_after_seconds(resp: httpx.Response) -> float | None:
        raw = resp.headers.get("Retry-After")
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None  # HTTP-date form not parsed; fall back to backoff

    def _request(self, method: str, url: str, *, headers: dict | None = None, **kwargs) -> httpx.Response:
        attempts = max(1, int(self.max_retries) + 1)
        for attempt in range(attempts):
            self._throttle(url)
            try:
                resp = self._client.request(method, url, headers=headers, **kwargs)
            except httpx.HTTPError as exc:
                if attempt + 1 >= attempts:
                    raise HttpError(f"network error: {type(exc).__name__}") from exc
                self._sleep(self.backoff_seconds * (2**attempt))
                continue
            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt + 1 >= attempts:
                    msg = f"HTTP {resp.status_code} after {attempts} attempts"
                    if resp.status_code in (429, 503):
                        raise RateLimitError(msg, resp.status_code)
                    raise HttpError(msg, resp.status_code)
                retry_after = self._retry_after_seconds(resp)
                wait = retry_after if retry_after is not None else self.backoff_seconds * (2**attempt)
                self._sleep(max(0.0, min(float(wait), 120.0)))
                continue
            if resp.status_code >= 400:
                raise HttpError(f"HTTP {resp.status_code}", resp.status_code)
            return resp
        raise HttpError("request failed")

    # ---------------------------------------------------------------- public
    def get_file(
        self,
        url: str,
        *,
        params: dict | None = None,
        headers: Callable[[], dict] | dict | None = None,
        cache_key: str | None = None,
        ttl_seconds: float | None = None,
        suffix: str = ".bin",
    ) -> Path:
        """Return a local cached file for ``url``; download on cache miss.

        ``headers`` may be a callable so auth tokens are only fetched on a cache miss.
        """
        ttl = settings.CACHE_TTL_SECONDS if ttl_seconds is None else ttl_seconds
        key = cache_key or url
        if self._cache_read(key, suffix, ttl) is not None:
            return self._paths(key, suffix)[0]
        hdrs = headers() if callable(headers) else headers
        resp = self._request("GET", url, headers=hdrs, params=params)
        return self._cache_write(key, suffix, url, resp.content)

    def get_json(
        self,
        url: str,
        *,
        params: dict | None = None,
        headers: Callable[[], dict] | dict | None = None,
        cache_key: str | None = None,
        ttl_seconds: float | None = None,
    ) -> Any:
        ttl = settings.CACHE_TTL_SECONDS if ttl_seconds is None else ttl_seconds
        key = cache_key or url
        raw = self._cache_read(key, ".json", ttl)
        if raw is None:
            hdrs = headers() if callable(headers) else headers
            resp = self._request("GET", url, headers=hdrs, params=params)
            raw = resp.content
            self._cache_write(key, ".json", url, raw)
        return json.loads(raw.decode("utf-8"))

    def post_json(
        self,
        url: str,
        *,
        json_body: Any = None,
        data: dict | None = None,
        headers: Callable[[], dict] | dict | None = None,
        cache_key: str | None = None,
        ttl_seconds: float | None = None,
    ) -> Any:
        ttl = settings.CACHE_TTL_SECONDS if ttl_seconds is None else ttl_seconds
        if cache_key is not None:
            raw = self._cache_read(cache_key, ".json", ttl)
            if raw is not None:
                return json.loads(raw.decode("utf-8"))
        hdrs = headers() if callable(headers) else headers
        resp = self._request("POST", url, headers=hdrs, json=json_body, data=data)
        raw = resp.content
        if cache_key is not None:
            self._cache_write(cache_key, ".json", url, raw)
        return json.loads(raw.decode("utf-8"))

    def post_form(self, url: str, *, data: dict) -> Any:
        """POST form data (e.g. OAuth token request). Never cached, never logged."""
        resp = self._request("POST", url, data=data)
        return resp.json()
