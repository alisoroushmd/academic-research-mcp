"""
Shared HTTP clients with connection pooling, retry logic, and timeouts.

Provides both sync (requests) and async (httpx) clients. API clients should
use the async client for true concurrency; the sync client remains available
for contexts that require blocking calls (e.g., cache decorator internals).
"""

import os
from urllib.parse import urlsplit, urlunsplit

import httpx
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import s2_pacing

# --------------------------------------------------------------------------
# Sync client (requests) — used by cache decorator, scholarly, etc.
# --------------------------------------------------------------------------

_session = None

DEFAULT_TIMEOUT = 15  # seconds
BATCH_TIMEOUT = 30  # for batch/bulk endpoints

_USER_AGENT = (
    "academic-research-mcp/0.2.0 "
    "(+https://github.com/alisoroushmd/academic-research-mcp)"
)


def sanitize_url(url) -> str:
    """Strip the query string and fragment from a URL for safe error text.

    API keys (NCBI_API_KEY) and polite-pool emails ride in URL query
    parameters; error messages built from the full URL would leak them into
    client-visible tool responses and logs.
    """
    parts = urlsplit(str(url))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def raise_for_status_sanitized(resp) -> None:
    """
    Like Response.raise_for_status(), but the exception message contains only
    the status code and the endpoint path — never the query string, which may
    carry an API key or email. Use this instead of resp.raise_for_status()
    everywhere the request URL carries query parameters.
    """
    status = getattr(resp, "status_code", None)
    if status is not None and 400 <= status < 600:
        safe_url = sanitize_url(getattr(resp, "url", ""))
        raise requests.HTTPError(
            f"HTTP {status} error for {safe_url} (query string redacted)",
            response=resp,
        )


class _S2Retry(Retry):
    """Retry policy whose repeat attempts also wait for a rate-limit slot."""

    def sleep(self, response=None) -> None:
        super().sleep(response)  # urllib3 does not wait before the first retry
        s2_pacing.pace()


class _S2Adapter(HTTPAdapter):
    """Adapter that sends every Semantic Scholar request in its own slot."""

    def send(self, request, *args, **kwargs):
        s2_pacing.pace()
        return super().send(request, *args, **kwargs)


async def _pace_s2(request: httpx.Request) -> None:
    if request.url.host == s2_pacing.HOST:
        await s2_pacing.async_pace()


def get_session() -> requests.Session:
    """
    Get or create a shared requests.Session with retry logic and connection pooling.
    """
    global _session
    if _session is None:
        _session = requests.Session()

        retry_options = dict(
            total=3,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET", "POST"],
            respect_retry_after_header=True,
            # Return the last 429/5xx response instead of raising RetryError,
            # so raise_for_status_sanitized reports the real status code.
            raise_on_status=False,
        )

        adapter = HTTPAdapter(
            max_retries=Retry(**retry_options),
            pool_connections=10,
            pool_maxsize=20,
        )
        _session.mount("https://", adapter)
        _session.mount(
            f"https://{s2_pacing.HOST}/",
            _S2Adapter(max_retries=_S2Retry(**retry_options)),
        )
        _session.headers.update({"User-Agent": _USER_AGENT})

    return _session


def _require_https(url: str) -> None:
    """Reject plain HTTP URLs to prevent accidental credential leakage."""
    if url.startswith("http://"):
        raise ValueError(
            f"HTTP (non-TLS) requests are blocked for security. Use HTTPS: {url}"
        )


def get(url: str, timeout: int = DEFAULT_TIMEOUT, **kwargs) -> requests.Response:
    """Make a GET request with connection pooling and retry logic."""
    _require_https(url)
    session = get_session()
    try:
        return session.get(url, timeout=timeout, **kwargs)
    except requests.RequestException as exc:
        _raise_transport_error_sanitized(exc, url)


def post(url: str, timeout: int = BATCH_TIMEOUT, **kwargs) -> requests.Response:
    """Make a POST request with connection pooling and retry logic."""
    _require_https(url)
    session = get_session()
    try:
        return session.post(url, timeout=timeout, **kwargs)
    except requests.RequestException as exc:
        _raise_transport_error_sanitized(exc, url)


def _raise_transport_error_sanitized(
    exc: requests.RequestException, fallback_url: str
) -> None:
    """Re-raise a transport failure without query credentials in its text."""
    request = getattr(exc, "request", None)
    request_url = getattr(request, "url", None) or fallback_url
    safe_url = sanitize_url(request_url)
    # Preserve the requests exception subtype so callers can still distinguish
    # timeouts from connection failures. Do not attach the original request:
    # its prepared URL may itself contain the secret query string.
    raise type(exc)(
        f"{type(exc).__name__} for {safe_url} (query string redacted)"
    ) from None


# --------------------------------------------------------------------------
# Async client (httpx) — preferred for MCP tool handlers
# --------------------------------------------------------------------------

_async_client = None

# httpx transport with retry-like behavior
_RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
_MAX_RETRIES = 3


def _get_async_transport() -> httpx.AsyncHTTPTransport:
    return httpx.AsyncHTTPTransport(
        retries=_MAX_RETRIES,
        http2=False,
    )


def get_async_client() -> httpx.AsyncClient:
    """
    Get or create a shared httpx.AsyncClient with connection pooling.

    httpx's built-in transport retries handle connection-level retries.
    For HTTP-level retries (429, 5xx), use async_get/async_post which
    implement retry with backoff.
    """
    global _async_client
    if _async_client is None:
        _async_client = httpx.AsyncClient(
            transport=_get_async_transport(),
            timeout=httpx.Timeout(DEFAULT_TIMEOUT, connect=10.0),
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT},
            event_hooks={"request": [_pace_s2]},
        )
    return _async_client


async def async_get(
    url: str, timeout: float = DEFAULT_TIMEOUT, **kwargs
) -> httpx.Response:
    """Async GET with retry on 429/5xx and exponential backoff."""
    import asyncio

    _require_https(url)
    client = get_async_client()
    for attempt in range(_MAX_RETRIES + 1):
        resp = await client.get(url, timeout=timeout, **kwargs)
        if resp.status_code not in _RETRY_STATUS_CODES or attempt == _MAX_RETRIES:
            return resp
        # Backoff: 1s, 2s, 4s
        wait = 2**attempt
        if resp.status_code == 429:
            retry_after = resp.headers.get("Retry-After")
            if retry_after and retry_after.isdigit():
                wait = max(wait, int(retry_after))
        await asyncio.sleep(wait)
    return resp


async def async_post(
    url: str, timeout: float = BATCH_TIMEOUT, **kwargs
) -> httpx.Response:
    """Async POST with retry on 429/5xx and exponential backoff."""
    import asyncio

    _require_https(url)
    client = get_async_client()
    for attempt in range(_MAX_RETRIES + 1):
        resp = await client.post(url, timeout=timeout, **kwargs)
        if resp.status_code not in _RETRY_STATUS_CODES or attempt == _MAX_RETRIES:
            return resp
        wait = 2**attempt
        if resp.status_code == 429:
            retry_after = resp.headers.get("Retry-After")
            if retry_after and retry_after.isdigit():
                wait = max(wait, int(retry_after))
        await asyncio.sleep(wait)
    return resp


# --------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------


def get_env(name: str, default: str = "") -> str:
    """
    Get an environment variable at call time (not import time).
    This ensures env vars set by Claude Desktop's config are picked up.
    """
    return os.environ.get(name, default)
