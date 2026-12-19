from __future__ import annotations

import inspect
import os
from unittest.mock import patch

import pytest
import requests
from django.core.exceptions import ImproperlyConfigured
from requests.adapters import HTTPAdapter

from community_base.jobs.relay import RelayClient, RelayError
from community_base.kernel.relay import (
    DEFAULT_POOL_CONNECTIONS,
    DEFAULT_POOL_MAXSIZE,
    DEFAULT_TIMEOUT_SECONDS,
    RETRYABLE_HTTP_STATUSES,
    RelayClientBase,
    RequestsTransport,
    default_transport,
    reset_default_transport,
)
from community_base.mail.models import EmailDelivery
from community_base.mail.relay import RelayMailClient, RelayMailError
from community_base.mail.relay_contacts import RelayContactsClient
from community_base.testing import FakeRelay, FakeResponse

BASE_URL = "https://relay.example.com"
API_KEY = "relay-test-key"


def _mail_delivery() -> EmailDelivery:
    return EmailDelivery(
        idempotency_key="welcome:test",
        purpose="welcome",
        template_key="welcome",
        template_version=1,
        recipient_email="person@example.com",
        context_hash="0" * 64,
    )


def test_jobs_and_mail_clients_share_one_relay_http_client_base():
    from community_base.jobs import relay as jobs_relay
    from community_base.mail import relay as mail_relay

    assert issubclass(RelayClient, RelayClientBase)
    assert issubclass(RelayMailClient, RelayClientBase)
    assert RelayClient.__init__ is RelayClientBase.__init__
    assert RelayMailClient.__init__ is RelayClientBase.__init__
    assert RelayClient._request is RelayClientBase._request
    assert RelayMailClient._request is RelayClientBase._request
    assert jobs_relay.RequestsTransport is RequestsTransport
    assert mail_relay.RequestsTransport is RequestsTransport


def test_base_requires_subclass_timeout_classification_hook():
    class IncompleteClient(RelayClientBase):
        error_class = RelayError

    transport = FakeRelay(error=requests.Timeout("timed out"))
    client = IncompleteClient(BASE_URL, API_KEY, transport=transport)
    with pytest.raises(NotImplementedError):
        client._request("GET", "/health/ready", expected={200})


@pytest.mark.parametrize("client_cls", [RelayClient, RelayMailClient])
@pytest.mark.parametrize(
    ("base_url", "api_key", "timeout_seconds", "message"),
    [
        (None, API_KEY, DEFAULT_TIMEOUT_SECONDS, "RELAY_BASE_URL must be an absolute HTTP URL"),
        ("ftp://relay.example.com", API_KEY, DEFAULT_TIMEOUT_SECONDS, "absolute HTTP URL"),
        (
            "https://user:pass@relay.example.com",
            API_KEY,
            DEFAULT_TIMEOUT_SECONDS,
            "absolute HTTP URL",
        ),
        ("https://relay.example.com/api", API_KEY, DEFAULT_TIMEOUT_SECONDS, "absolute HTTP URL"),
        ("https://relay.example.com?a=1", API_KEY, DEFAULT_TIMEOUT_SECONDS, "absolute HTTP URL"),
        ("https://relay.example.com#frag", API_KEY, DEFAULT_TIMEOUT_SECONDS, "absolute HTTP URL"),
        (BASE_URL, "", DEFAULT_TIMEOUT_SECONDS, "RELAY_API_KEY must be configured"),
        (BASE_URL, None, DEFAULT_TIMEOUT_SECONDS, "RELAY_API_KEY must be configured"),
        (BASE_URL, API_KEY, True, "Relay timeout must be an integer"),
        (BASE_URL, API_KEY, "15", "Relay timeout must be an integer"),
        (BASE_URL, API_KEY, 0, "Relay timeout must be between 1 and 60 seconds"),
        (BASE_URL, API_KEY, 61, "Relay timeout must be between 1 and 60 seconds"),
    ],
)
def test_shared_constructor_validation(client_cls, base_url, api_key, timeout_seconds, message):
    with pytest.raises(ImproperlyConfigured, match=message):
        client_cls(base_url, api_key, timeout_seconds=timeout_seconds)


@pytest.mark.parametrize("client_cls", [RelayClient, RelayMailClient])
def test_default_transport_and_base_url_normalization(client_cls):
    client = client_cls("https://relay.example.com/", API_KEY)
    assert client.base_url == BASE_URL
    assert isinstance(client.transport, RequestsTransport)
    assert client.timeout_seconds == DEFAULT_TIMEOUT_SECONDS


def test_timeout_hook_preserves_jobs_retryable_and_mail_ambiguous_semantics():
    jobs_transport = FakeRelay(error=requests.Timeout("jobs timeout"))
    jobs_client = RelayClient(BASE_URL, API_KEY, transport=jobs_transport)
    with pytest.raises(RelayError) as jobs_err:
        jobs_client.health()
    assert jobs_err.value.code == "relay_unavailable"
    assert jobs_err.value.retryable is True
    assert jobs_err.value.status is None

    mail_transport = FakeRelay(error=requests.Timeout("mail timeout"))
    mail_client = RelayMailClient(BASE_URL, API_KEY, transport=mail_transport)
    with pytest.raises(RelayMailError) as mail_err:
        mail_client.templates()
    assert mail_err.value.code == "relay_ack_unknown"
    assert mail_err.value.ambiguous is True
    assert mail_err.value.retryable is False
    assert mail_err.value.suppressed is False
    assert mail_err.value.status is None


@pytest.mark.parametrize(
    ("exc", "expected_code"),
    [
        (requests.ConnectionError("refused"), "relay_unavailable"),
        (requests.RequestException("broken"), "relay_transport_error"),
    ],
)
def test_connection_and_request_exceptions_keep_error_semantics(exc, expected_code):
    jobs_client = RelayClient(BASE_URL, API_KEY, transport=FakeRelay(error=exc))
    with pytest.raises(RelayError) as jobs_err:
        jobs_client.health()
    assert jobs_err.value.code == expected_code
    assert jobs_err.value.retryable is True

    mail_client = RelayMailClient(BASE_URL, API_KEY, transport=FakeRelay(error=exc))
    with pytest.raises(RelayMailError) as mail_err:
        mail_client.templates()
    assert mail_err.value.code == expected_code
    assert mail_err.value.retryable is True
    assert mail_err.value.ambiguous is False


@pytest.mark.parametrize(
    ("status", "retryable"),
    [
        (400, False),
        (404, False),
        (409, False),
        *((code, True) for code in sorted(RETRYABLE_HTTP_STATUSES)),
        (500, True),
        (503, True),
    ],
)
def test_http_status_classification_matches_across_both_clients(status, retryable):
    jobs_transport = FakeRelay()
    jobs_transport.next_response = FakeResponse(status, {"error": "failed"})
    jobs_client = RelayClient(BASE_URL, API_KEY, transport=jobs_transport)
    with pytest.raises(RelayError) as jobs_err:
        jobs_client.health()
    assert jobs_err.value.code == "relay_http_error"
    assert jobs_err.value.status == status
    assert jobs_err.value.retryable is retryable

    mail_transport = FakeRelay()
    mail_transport.next_response = FakeResponse(status, {"error": "failed"})
    mail_client = RelayMailClient(BASE_URL, API_KEY, transport=mail_transport)
    with pytest.raises(RelayMailError) as mail_err:
        mail_client.send(_mail_delivery())
    assert mail_err.value.code == "relay_http_error"
    assert mail_err.value.status == status
    assert mail_err.value.retryable is retryable
    assert mail_err.value.ambiguous is False
    assert mail_err.value.suppressed is False


@pytest.mark.parametrize("bad_document", [ValueError("bad json"), ["not", "a", "dict"], "text"])
def test_malformed_json_response_keep_error_semantics(bad_document):
    jobs_transport = FakeRelay()
    jobs_transport.next_response = FakeResponse(200, bad_document)
    jobs_client = RelayClient(BASE_URL, API_KEY, transport=jobs_transport)
    with pytest.raises(RelayError, match="^malformed_relay_response$"):
        jobs_client.health()

    mail_transport = FakeRelay()
    mail_transport.next_response = FakeResponse(200, bad_document)
    mail_client = RelayMailClient(BASE_URL, API_KEY, transport=mail_transport)
    with pytest.raises(RelayMailError, match="^malformed_relay_response$"):
        mail_client.templates()


def test_default_transport_pools_https_connections_across_clients():
    reset_default_transport()
    try:
        jobs_client = RelayClient(BASE_URL, API_KEY)
        mail_client = RelayMailClient(BASE_URL, API_KEY)
        contacts_client = RelayContactsClient(BASE_URL, API_KEY, "dtc")

        assert jobs_client.transport is mail_client.transport
        assert jobs_client.transport is contacts_client.transport
        assert jobs_client.transport is default_transport()
        assert jobs_client.transport.session is mail_client.transport.session

        https_adapter = jobs_client.transport.session.get_adapter("https://relay.example.com")
        http_adapter = jobs_client.transport.session.get_adapter("http://relay.example.com")
        assert isinstance(https_adapter, HTTPAdapter)
        assert isinstance(http_adapter, HTTPAdapter)
        assert https_adapter._pool_connections == DEFAULT_POOL_CONNECTIONS
        assert https_adapter._pool_maxsize == DEFAULT_POOL_MAXSIZE
        assert https_adapter.max_retries.total == 0
    finally:
        reset_default_transport()


def test_default_transport_recreates_pool_after_fork():
    reset_default_transport()
    try:
        parent_transport = default_transport()
        child_pid = os.getpid() + 10000
        with patch("community_base.kernel.relay.os.getpid", return_value=child_pid):
            child_transport = default_transport()
        assert child_transport is not parent_transport
        assert child_transport.session is not parent_transport.session
    finally:
        reset_default_transport()


def test_explicit_transport_bypasses_shared_pool():
    custom = FakeRelay()
    client = RelayClient(BASE_URL, API_KEY, transport=custom)
    assert client.transport is custom
    assert client.transport is not default_transport()


def test_request_keeps_the_keyword_set_a_site_wrapper_forwards():
    """`_request` is replaced by a site, so its keyword set is a seam.

    DataTalksClub/website installs `core.relay_diagnostics._request_with_error_details`
    in `core.apps.ready`; it accepts exactly these keywords and forwards them.
    A new keyword here raises TypeError on that site, whatever this package's
    own tests say. Add one only together with that wrapper.
    """
    parameters = inspect.signature(RelayClientBase._request).parameters
    kinds = {
        name: parameter.kind
        for name, parameter in parameters.items()
        if name not in {"self", "method", "path", "payload"}
    }

    assert list(parameters) == [
        "self",
        "method",
        "path",
        "payload",
        "expected",
        "params",
        "error_response",
    ]
    assert all(kind is inspect.Parameter.KEYWORD_ONLY for kind in kinds.values())


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422, 429, 502, 503])
@pytest.mark.parametrize("body", [ValueError("<html>blocked</html>"), "Forbidden", ["x"]])
def test_an_error_answer_that_is_not_a_json_object_is_retryable(status, body):
    for client_cls, error_cls, call in (
        (RelayClient, RelayError, lambda client: client.health()),
        (RelayMailClient, RelayMailError, lambda client: client.send(_mail_delivery())),
    ):
        transport = FakeRelay()
        transport.next_response = FakeResponse(status, body)
        with pytest.raises(error_cls) as raised:
            call(client_cls(BASE_URL, API_KEY, transport=transport))
        assert raised.value.code == "relay_http_error"
        assert raised.value.status == status
        assert raised.value.retryable is True


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_a_json_error_answer_from_relay_is_not_retryable(status):
    for client_cls, error_cls, call in (
        (RelayClient, RelayError, lambda client: client.health()),
        (RelayMailClient, RelayMailError, lambda client: client.send(_mail_delivery())),
    ):
        transport = FakeRelay()
        transport.next_response = FakeResponse(status, {"error": {"code": "validation_error"}})
        with pytest.raises(error_cls) as raised:
            call(client_cls(BASE_URL, API_KEY, transport=transport))
        assert raised.value.code == "relay_http_error"
        assert raised.value.retryable is False


def test_a_success_status_without_relays_json_is_retryable():
    transport = FakeRelay()
    transport.next_response = FakeResponse(202, ValueError("<html>challenge</html>"))
    with pytest.raises(RelayMailError) as raised:
        RelayMailClient(BASE_URL, API_KEY, transport=transport).send(_mail_delivery())
    assert raised.value.code == "malformed_relay_response"
    assert raised.value.retryable is True
