"""Unit and contract tests for Step 5C: Authenticated HTTPS Transport."""

import json
from io import BytesIO
import urllib.error
import urllib.response
import pytest

from app.services.transport import (
    HttpSyncTransport,
    NetworkTransportError,
    ServerRejectedError,
)


class MockHttpHandler:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, req, timeout=None):
        self.calls.append(req)
        if not self.responses:
            raise urllib.error.URLError("Connection refused")
        resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        status_code, body_dict = resp
        body_bytes = json.dumps(body_dict).encode("utf-8")
        fp = BytesIO(body_bytes)
        return urllib.response.addinfourl(fp, {}, req.get_full_url(), code=status_code)


def test_https_enforced_for_remote_hosts():
    """HTTPS must be enforced when connecting to remote hosts."""
    with pytest.raises(ValueError, match="requires HTTPS"):
        HttpSyncTransport("http://remote.clinic.org:8000", token="t", device_id="w-01")

    # Local loopback is permitted for testing / offline-server mode
    t_local = HttpSyncTransport("http://127.0.0.1:8000", token="t", device_id="w-01")
    assert t_local.base_url == "http://127.0.0.1:8000"

    # HTTPS is permitted
    t_https = HttpSyncTransport("https://remote.clinic.org", token="t", device_id="w-01")
    assert t_https.base_url == "https://remote.clinic.org"


def test_push_request_structure_and_bearer_auth():
    """Verify push sends Bearer token and exact payload structure."""
    handler = MockHttpHandler([(200, {
        "accepted": 1,
        "accepted_patient_numbers": ["MF-000001"],
        "conflicted_patient_numbers": [],
        "server_cursor": 5,
    })])

    transport = HttpSyncTransport(
        "https://api.medflow.internal",
        token="jwt-desktop-token-123",
        device_id="ws-alpha",
        opener=handler,
    )

    resp = transport({
        "op": "push",
        "batch_id": "b-999",
        "patients": [{"patient_number": "MF-000001", "name": "Jane"}],
    })

    assert resp["accepted"] == 1
    assert len(handler.calls) == 1
    call = handler.calls[0]
    assert call.get_full_url() == "https://api.medflow.internal/api/sync/push"
    assert call.headers["Authorization"] == "Bearer jwt-desktop-token-123"
    assert call.headers["Content-type"] == "application/json"
    sent_body = json.loads(call.data.decode("utf-8"))
    assert sent_body["device_id"] == "ws-alpha"
    assert sent_body["batch_id"] == "b-999"
    assert sent_body["patients"][0]["patient_number"] == "MF-000001"


def test_pull_request_structure_and_query_parameters():
    """Verify pull routes query parameters accurately."""
    handler = MockHttpHandler([(200, {
        "reset_required": False,
        "patients": [],
        "cursor": 12,
        "has_more": False,
        "removals": [],
        "removal_cursor": 4,
        "has_more_removals": False,
    })])

    transport = HttpSyncTransport(
        "https://api.medflow.internal",
        token="jwt-token-456",
        device_id="ws-beta",
        opener=handler,
    )

    resp = transport({
        "op": "pull",
        "since": 10,
        "removal_since": 3,
        "limit": 50,
        "scope_version": 2,
    })

    assert resp["cursor"] == 12
    call = handler.calls[0]
    assert call.get_method() == "GET"
    url = call.get_full_url()
    assert url.startswith("https://api.medflow.internal/api/sync/pull?")
    assert "since=10" in url
    assert "removal_since=3" in url
    assert "limit=50" in url
    assert "scope_version=2" in url
    assert "device_id=ws-beta" in url
    assert call.headers["Authorization"] == "Bearer jwt-token-456"


def test_retry_on_503_transient_error():
    """503 Service Unavailable triggers bounded retry with backoff."""
    fp_err = BytesIO(b'{"detail": "temporarily unavailable"}')
    err_503 = urllib.error.HTTPError("url", 503, "Unavailable", {}, fp_err)
    success = (200, {"cursor": 1, "patients": [], "removals": []})

    handler = MockHttpHandler([err_503, success])
    transport = HttpSyncTransport(
        "https://api.medflow.internal",
        token="jwt",
        device_id="w-1",
        max_retries=2,
        backoff_base=0.01,
        opener=handler,
    )

    res = transport({"op": "pull", "since": 0})
    assert res["cursor"] == 1
    assert len(handler.calls) == 2


def test_server_rejection_raises_server_rejected_error():
    """403 Forbidden raises ServerRejectedError without retrying."""
    fp_err = BytesIO(b'{"detail": "device revoked"}')
    err_403 = urllib.error.HTTPError("url", 403, "Forbidden", {}, fp_err)

    handler = MockHttpHandler([err_403])
    transport = HttpSyncTransport(
        "https://api.medflow.internal",
        token="jwt",
        device_id="w-1",
        max_retries=3,
        opener=handler,
    )

    with pytest.raises(ServerRejectedError) as exc_info:
        transport({"op": "push", "batch_id": "b1", "patients": []})

    assert exc_info.value.status_code == 403
    assert "device revoked" in exc_info.value.detail
    assert len(handler.calls) == 1  # No pointless retries on 403


def test_network_failure_exhausts_retries_and_raises_network_error():
    """Repeated network connection failures raise NetworkTransportError."""
    err_net = urllib.error.URLError("Connection reset by peer")
    handler = MockHttpHandler([err_net, err_net, err_net, err_net])

    transport = HttpSyncTransport(
        "https://api.medflow.internal",
        token="jwt",
        device_id="w-1",
        max_retries=2,
        backoff_base=0.01,
        opener=handler,
    )

    with pytest.raises(NetworkTransportError, match="Connection reset by peer"):
        transport({"op": "pull", "since": 0})

    assert len(handler.calls) == 3  # 1 initial + 2 retries
