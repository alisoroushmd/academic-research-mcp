"""Regression tests for credential-safe shared HTTP failures."""

from unittest.mock import MagicMock, patch

import pytest
import requests

import http_client


@pytest.mark.parametrize("method", ["get", "post"])
def test_transport_failure_redacts_prepared_query_string(method):
    secret = "ncbi-secret-value"
    prepared = requests.Request(
        method.upper(),
        "https://example.test/endpoint",
        params={"api_key": secret, "email": "person@example.test"},
    ).prepare()
    original = requests.ConnectionError(
        f"failed for {prepared.url}", request=prepared
    )
    session = MagicMock()
    getattr(session, method).side_effect = original

    with patch("http_client.get_session", return_value=session):
        with pytest.raises(requests.ConnectionError) as exc_info:
            getattr(http_client, method)(
                "https://example.test/endpoint",
                params={"api_key": secret},
            )

    message = str(exc_info.value)
    assert secret not in message
    assert "person@example.test" not in message
    assert message == (
        "ConnectionError for https://example.test/endpoint "
        "(query string redacted)"
    )
    assert exc_info.value.request is None


def test_sync_session_returns_final_retryable_response():
    """Exhausted 429/5xx retries surface the status, not a bare RetryError."""
    with patch("http_client._session", None):
        retry = http_client.get_session().get_adapter("https://x.test").max_retries
    assert retry.raise_on_status is False
    assert 429 in retry.status_forcelist


def test_exhausted_rate_limit_reports_status_code():
    resp = MagicMock(status_code=429, url="https://api.example.test/search?key=s")
    with pytest.raises(requests.HTTPError, match=r"^HTTP 429 error for "
                       r"https://api\.example\.test/search \(query"):
        http_client.raise_for_status_sanitized(resp)
