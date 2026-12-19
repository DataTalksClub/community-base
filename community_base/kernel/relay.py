from __future__ import annotations

import os
import threading
from collections.abc import Callable
from http.cookiejar import DefaultCookiePolicy
from typing import Protocol
from urllib.parse import urlsplit

import requests
from django.core.exceptions import ImproperlyConfigured
from requests.adapters import HTTPAdapter

DEFAULT_TIMEOUT_SECONDS = 15
DEFAULT_POOL_CONNECTIONS = 10
DEFAULT_POOL_MAXSIZE = 20
RETRYABLE_HTTP_STATUSES = frozenset({408, 425, 429})


class Transport(Protocol):
    def request(self, method: str, url: str, **kwargs): ...


class RequestsTransport:
    def __init__(
        self,
        *,
        pool_connections: int = DEFAULT_POOL_CONNECTIONS,
        pool_maxsize: int = DEFAULT_POOL_MAXSIZE,
    ):
        self.pool_connections = pool_connections
        self.pool_maxsize = pool_maxsize
        self.session = requests.Session()
        self.session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        adapter = HTTPAdapter(
            pool_connections=pool_connections,
            pool_maxsize=pool_maxsize,
            max_retries=0,
        )
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def request(self, method: str, url: str, **kwargs):
        return self.session.request(method, url, **kwargs)

    def close(self) -> None:
        self.session.close()


_DEFAULT_TRANSPORT_LOCK = threading.Lock()
_DEFAULT_TRANSPORT: RequestsTransport | None = None
_DEFAULT_TRANSPORT_PID: int | None = None


def default_transport() -> RequestsTransport:
    """Return the process-wide pooled RequestsTransport, recreated after fork."""
    global _DEFAULT_TRANSPORT, _DEFAULT_TRANSPORT_PID
    pid = os.getpid()
    transport = _DEFAULT_TRANSPORT
    if transport is not None and _DEFAULT_TRANSPORT_PID == pid:
        return transport
    with _DEFAULT_TRANSPORT_LOCK:
        if _DEFAULT_TRANSPORT is None or _DEFAULT_TRANSPORT_PID != pid:
            _DEFAULT_TRANSPORT = RequestsTransport()
            _DEFAULT_TRANSPORT_PID = pid
        return _DEFAULT_TRANSPORT


def reset_default_transport() -> None:
    """Close and clear the cached default transport (for tests and shutdown)."""
    global _DEFAULT_TRANSPORT, _DEFAULT_TRANSPORT_PID
    with _DEFAULT_TRANSPORT_LOCK:
        transport = _DEFAULT_TRANSPORT
        _DEFAULT_TRANSPORT = None
        _DEFAULT_TRANSPORT_PID = None
    if transport is not None:
        transport.close()


class RelayClientBase:
    error_class: type[RuntimeError]

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        transport: Transport | None = None,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    ):
        self.base_url = _absolute_http_url(base_url, "RELAY_BASE_URL").rstrip("/")
        if not isinstance(api_key, str) or not api_key:
            raise ImproperlyConfigured("RELAY_API_KEY must be configured")
        if not isinstance(timeout_seconds, int) or isinstance(timeout_seconds, bool):
            raise ImproperlyConfigured("Relay timeout must be an integer")
        if not 1 <= timeout_seconds <= 60:
            raise ImproperlyConfigured("Relay timeout must be between 1 and 60 seconds")
        self.api_key = api_key
        self.transport = transport if transport is not None else default_transport()
        self.timeout_seconds = timeout_seconds

    def _timeout_error(self) -> RuntimeError:
        raise NotImplementedError

    def _request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        expected: set[int],
        params: dict[str, str] | None = None,
        error_response: Callable[[int | None, dict | None], RuntimeError | None] | None = None,
    ) -> dict:
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
        request_kwargs: dict[str, object] = {
            "headers": headers,
            "json": payload,
            "timeout": self.timeout_seconds,
        }
        if params is not None:
            request_kwargs["params"] = params
        try:
            response = self.transport.request(
                method,
                f"{self.base_url}{path}",
                **request_kwargs,
            )
        except requests.Timeout as error:
            raise self._timeout_error() from error
        except requests.ConnectionError as error:
            raise self.error_class("relay_unavailable", retryable=True) from error
        except requests.RequestException as error:
            raise self.error_class("relay_transport_error", retryable=True) from error
        status = getattr(response, "status_code", None)
        document = _json_object(response)
        if status not in expected:
            if error_response is not None:
                classified = error_response(status, document)
                if classified is not None:
                    raise classified
            # Relay answers every request it handles, a refusal included, with
            # a JSON object. Anything else was written by something in front of
            # it: a WAF block or rate-limit page, a gateway error. That says
            # nothing about the request itself, so it is tried again instead of
            # being taken as Relay's refusal.
            retryable = (
                document is None
                or status in RETRYABLE_HTTP_STATUSES
                or (isinstance(status, int) and status >= 500)
            )
            raise self.error_class("relay_http_error", retryable=retryable, status=status)
        if document is None:
            # A success status without Relay's JSON (a WAF challenge page is
            # served as 202) is not Relay's answer either.
            raise self.error_class("malformed_relay_response", retryable=True)
        return document


def _json_object(response: object) -> dict | None:
    try:
        document = response.json()
    except (AttributeError, TypeError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def _absolute_http_url(value: object, setting_name: str = "RELAY_BASE_URL") -> str:
    if not isinstance(value, str):
        raise ImproperlyConfigured(f"{setting_name} must be an absolute HTTP URL")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ImproperlyConfigured(f"{setting_name} must be an absolute HTTP URL")
    return value
