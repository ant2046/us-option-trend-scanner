from __future__ import annotations

import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Lock
from collections.abc import Mapping
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

import requests


class MassiveError(RuntimeError):
    """A sanitized Massive request failure."""

    def __init__(self, message, *, kind="invalid_response", http_status=None):
        super().__init__(message)
        self.kind = kind
        self.http_status = http_status


class MassiveClient:
    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api.massive.com",
        timeout_seconds: int = 10,
        retries: int = 1,
        session=None,
        sleep: Callable[[float], None] = time.sleep,
        min_request_interval: float = 0,
    ):
        if not api_key:
            raise ValueError("api_key is required")
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._retries = retries
        self._session = session or requests.Session()
        self._sleep = sleep
        self._min_request_interval = min_request_interval
        self._next_request = 0.0
        self._request_lock = Lock()

    @staticmethod
    def _retry_after(response, default):
        value = getattr(response, "headers", {}).get("Retry-After", "").strip()
        if value.isascii() and value.isdigit() and len(value) <= 10:
            return int(value)
        try:
            stamp = parsedate_to_datetime(value)
            return max(0, (stamp - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return default

    def _get_response(self, url, params, attempt):
        with self._request_lock:
            delay = self._next_request - time.monotonic()
            if delay > 0:
                self._sleep(delay)
            self._next_request = time.monotonic() + self._min_request_interval
            response = self._session.get(
                url, params=dict(params) if params is not None else None,
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=self._timeout_seconds, allow_redirects=False,
            )
            if response.status_code == 429:
                cooldown = self._retry_after(response, max(self._min_request_interval, 2**attempt))
                self._next_request = max(self._next_request, time.monotonic() + cooldown)
            return response

    def _url(self, path: str) -> str:
        url = urljoin(f"{self._base_url}/", path)
        target, origin = urlsplit(url), urlsplit(self._base_url)
        if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
            raise MassiveError("Massive request failed: unexpected URL origin")
        return url

    def _request(self, url: str, params: Mapping[str, object] | None) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                response = self._get_response(url, params, attempt)
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = exc
                if attempt < self._retries:
                    self._sleep(2**attempt)
                    continue
                raise MassiveError("Massive request failed: network error",
                                   kind="timeout" if isinstance(exc, requests.Timeout) else "connection_error") from None

            if response.status_code == 200:
                try:
                    payload = response.json()
                except Exception as exc:
                    raise MassiveError("Massive request failed: invalid JSON", kind="invalid_json", http_status=200) from None
                if not isinstance(payload, dict):
                    raise MassiveError("Massive request failed: invalid payload")
                return payload

            code = response.status_code
            kind = {401: "authentication", 403: "forbidden", 429: "rate_limited"}.get(
                code, "server_error" if code >= 500 else "http_error")
            last_error = MassiveError(f"Massive request failed: HTTP {code}", kind=kind, http_status=code)
            transient = response.status_code == 429 or response.status_code >= 500
            if transient and attempt < self._retries:
                if code != 429:
                    self._sleep(2**attempt)
                continue
            raise last_error

        raise MassiveError("Massive request failed") from last_error

    def get(
        self,
        path: str,
        params: Mapping[str, object] | None = None,
        *,
        paginate: bool = False,
    ) -> tuple[dict[str, Any], ...] | dict[str, Any]:
        url = self._url(path)
        if not paginate:
            return self._request(url, params)

        results: list[dict[str, Any]] = []
        next_params = params
        visited = set()
        while url:
            if url in visited:
                raise MassiveError("Massive request failed: pagination loop")
            visited.add(url)
            payload = self._request(url, next_params)
            page = payload.get("results")
            if not isinstance(page, list):
                raise MassiveError("Massive request failed: invalid results")
            if not all(isinstance(item, dict) for item in page):
                raise MassiveError("Massive request failed: invalid result item")
            results.extend(page)
            next_url = payload.get("next_url")
            if next_url is not None and not isinstance(next_url, str):
                raise MassiveError("Massive request failed: invalid next page")
            url = self._url(next_url) if next_url else ""
            next_params = None
        return tuple(results)
