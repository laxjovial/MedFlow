"""HTTP/HTTPS sync transport client for MedFlow workstations.

Implements the callable transport contract expected by ``SyncEngine``:
    callable(dict) -> dict

Features:
- Enforces HTTPS in production; permits HTTP only for local loopback/testing.
- Bearer token authentication via Authorization: Bearer <token>.
- Bounded retries with exponential backoff and jitter for transient 5xx/network errors.
- Strict timeout handling (connect/read).
- Explicit, structured exceptions distinguishing network failures from server rejections.
- Zero logging of patient payloads, credentials, or bearer tokens.
"""

from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from app.utils.logging_utils import get_logger

log = get_logger("sync.transport")


class SyncTransportError(Exception):
    """Base exception for all sync transport issues."""


class NetworkTransportError(SyncTransportError):
    """Transient network error (timeout, connection drop, DNS failure)."""


class ServerRejectedError(SyncTransportError):
    """Server explicitly rejected the request (401, 403, 409, 422, etc.)."""

    def __init__(self, status_code: int, detail: str, body: dict | None = None):
        super().__init__(f"Server rejected request ({status_code}): {detail}")
        self.status_code = status_code
        self.detail = detail
        self.body = body or {}


class HttpSyncTransport:
    """Production-grade HTTPS sync transport with retry, backoff, and auth."""

    def __init__(
        self,
        base_url: str,
        token: str,
        device_id: str,
        *,
        timeout_seconds: float = 15.0,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        allow_insecure_http: bool = False,
        opener: Callable[..., Any] | None = None,
    ):
        parsed = urllib.parse.urlparse(base_url.strip())
        is_loopback = parsed.hostname in ("127.0.0.1", "::1")
        if parsed.scheme != "https" and not (allow_insecure_http or is_loopback):
            raise ValueError(
                f"Insecure transport protocol '{parsed.scheme}' disallowed. "
                "MedFlow synchronization requires HTTPS outside isolated test/loopback environments."
            )

        self.base_url = base_url.strip().rstrip("/")
        self.token = token
        self.device_id = device_id
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.opener = opener or urllib.request.urlopen

    def __call__(self, request_payload: dict) -> dict:
        """Route engine operation ('push' or 'pull') to the respective API endpoint."""
        op = request_payload.get("op")
        if op == "push":
            return self._execute_push(request_payload)
        elif op == "pull":
            return self._execute_pull(request_payload)
        raise ValueError(f"Unsupported sync transport operation: '{op}'")

    def _execute_push(self, payload: dict) -> dict:
        url = f"{self.base_url}/api/sync/push"
        body_dict = {
            "device_id": self.device_id,
            "batch_id": payload["batch_id"],
            "change_id": payload.get("change_id") or payload["batch_id"],
            "patients": payload.get("patients", []),
        }
        body_bytes = json.dumps(body_dict).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.token}",
        }
        return self._request_with_retry("POST", url, headers, body_bytes)

    def _execute_pull(self, payload: dict) -> dict:
        query_params = {
            "since": str(max(0, int(payload.get("since", 0)))),
            "removal_since": str(max(0, int(payload.get("removal_since", 0)))),
            "limit": str(max(1, min(int(payload.get("limit", 100)), 500))),
            "device_id": self.device_id,
        }
        if payload.get("scope_version") is not None:
            query_params["scope_version"] = str(payload["scope_version"])

        qs = urllib.parse.urlencode(query_params)
        url = f"{self.base_url}/api/sync/pull?{qs}"
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.token}",
        }
        return self._request_with_retry("GET", url, headers, None)

    def _request_with_retry(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> dict:
        attempt = 0
        while True:
            attempt += 1
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                log.debug("Dispatching sync HTTP %s to %s (attempt %d)", method, url, attempt)
                with self.opener(req, timeout=self.timeout_seconds) as resp:
                    resp_bytes = resp.read()
                    return json.loads(resp_bytes.decode("utf-8"))

            except urllib.error.HTTPError as exc:
                status = exc.code
                detail_msg = ""
                body_dict = None
                try:
                    raw_body = exc.read().decode("utf-8")
                    body_dict = json.loads(raw_body)
                    detail_msg = body_dict.get("detail", raw_body)
                except Exception:
                    detail_msg = str(exc)

                # Transient server errors: 502, 503, 504, 429 eligible for retry.
                # Note on HTTP 500: Server 500 Internal Server Errors in MedFlow are logged
                # and treated as fatal/deterministic application errors (e.g. database schema mismatch
                # or unhandled exception). To prevent retry storming and potential duplicate execution,
                # 500 is classified as non-retryable ServerRejectedError.
                if status in (429, 502, 503, 504) and attempt <= self.max_retries:
                    self._sleep_backoff(attempt)
                    continue

                # Permanent server rejections: 400, 401, 403, 404, 409, 422, 500
                log.warning("Sync request rejected by server: HTTP %d", status)
                raise ServerRejectedError(status, detail_msg, body_dict) from exc

            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                if attempt <= self.max_retries:
                    log.warning("Transient network failure on attempt %d: %s", attempt, exc)
                    self._sleep_backoff(attempt)
                    continue
                raise NetworkTransportError(
                    f"Sync network failure after {attempt} attempts: {exc}"
                ) from exc

    def _sleep_backoff(self, attempt: int) -> None:
        delay = self.backoff_base * (2 ** (attempt - 1))
        jitter = random.uniform(0, 0.1 * delay)
        time.sleep(delay + jitter)
