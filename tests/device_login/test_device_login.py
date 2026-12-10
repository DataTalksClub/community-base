import json
import os
import re
import stat

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from community_base.api.models import APIKey
from community_base.device_login import codes, rate_limit
from community_base.device_login.client import DeviceLoginError, device_login
from community_base.device_login.models import DeviceGrant, DeviceGrantStatus
from community_base.device_login.storage import read_private_json, save_private_json


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def admin_user(db):
    return get_user_model().objects.create_user(email="admin@example.com", is_staff=True)


@pytest.fixture
def plain_user(db):
    return get_user_model().objects.create_user(email="member@example.com")


def start_grant(client, label="agent@box", ip="10.0.0.1"):
    response = client.post(
        "/api/auth/device",
        data=json.dumps({"label": label}),
        content_type="application/json",
        REMOTE_ADDR=ip,
    )
    assert response.status_code == 200
    return response.json()


def poll(client, device_code, ip="10.0.0.2"):
    grant = DeviceGrant.objects.filter(device_code_hash=codes.sha256_hex(device_code)).first()
    if grant is not None:
        DeviceGrant.objects.filter(pk=grant.pk).update(last_poll_at=None)
    # As if the poll interval had passed: the cached poll time goes too.
    cache.delete(f"device-pending:{codes.sha256_hex(device_code)}:last")
    response = client.post(
        "/api/auth/device/token",
        data=json.dumps({"device_code": device_code}),
        content_type="application/json",
        REMOTE_ADDR=ip,
    )
    return response


def approve(client, user_code, approve=True):
    return client.post(
        "/api/auth/device/approve",
        data=json.dumps({"user_code": user_code, "approve": approve}),
        content_type="application/json",
    )


def test_user_code_format_and_normalization():
    seen = {codes.generate_user_code() for _ in range(50)}
    assert len(seen) > 1
    for code in seen:
        assert re.fullmatch(
            r"[BCDFGHJKMNPQRSTWXZ23456789]{4}-[BCDFGHJKMNPQRSTWXZ23456789]{4}",
            code,
        )
        assert "A" not in code and "E" not in code and "U" not in code
        assert "L" not in code and "V" not in code
        assert "0" not in code and "1" not in code and "O" not in code and "I" not in code
    assert codes.normalize_user_code("abcd-efgh") is None
    assert codes.normalize_user_code("  bcdf-ghj k  ") == "BCDFGHJK"
    assert codes.normalize_user_code("BCDF-GHJKLMNP") is None
    assert codes.normalize_user_code("") is None
    assert codes.normalize_user_code(None) is None
    # Never truncate overlong codes even if extra chars are invalid or vowels
    assert codes.normalize_user_code("BCDF-GHJKA") is None
    assert codes.normalize_user_code("BCDF-GHJK-AAA") is None
    # Dakit excluded characters (ambiguous characters L, V, 0, 1)
    assert codes.normalize_user_code("BCDF-GHJL") is None
    assert codes.normalize_user_code("BCDF-GHJV") is None
    assert codes.normalize_user_code("BCDF-GHJ0") is None
    assert codes.normalize_user_code("BCDF-GHJ1") is None
    # Separator variants per dakit spec (unicode dashes, dots, underscores)
    assert codes.normalize_user_code("bcdf–ghjk") == "BCDFGHJK"
    assert codes.normalize_user_code("bcdf—ghjk") == "BCDFGHJK"
    assert codes.normalize_user_code("bcdf−ghjk") == "BCDFGHJK"
    assert codes.normalize_user_code("bcdf.ghjk") == "BCDFGHJK"
    assert codes.normalize_user_code("bcdf_ghjk") == "BCDFGHJK"


def test_start_returns_offer_and_stores_hashes_only(db):
    offer = start_grant(Client())
    assert set(offer) >= {
        "device_code",
        "user_code",
        "verification_uri",
        "verification_uri_complete",
        "expires_in",
        "interval",
    }
    assert offer["device_code"].startswith("cbdl_")
    assert offer["verification_uri"].endswith("/device")
    assert offer["verification_uri_complete"].endswith(f"?code={offer['user_code']}")
    grant = DeviceGrant.objects.get()
    assert offer["device_code"] not in grant.device_code_hash
    assert offer["user_code"].replace("-", "") not in grant.user_code_hash
    assert grant.device_code_hash == codes.sha256_hex(offer["device_code"])
    assert grant.label == "agent@box"
    assert grant.request_ip == "10.0.0.1"


def test_start_sanitizes_label(db):
    start_grant(Client(), label="  ")
    assert DeviceGrant.objects.get().label == "CLI"
    long_label = "x" * 200
    start_grant(Client(), label=long_label, ip="10.0.0.9")
    assert len(DeviceGrant.objects.get(label__startswith="x").label) == 80


def test_token_pending_until_approved(db, admin_user):
    client = Client()
    offer = start_grant(client)
    response = poll(client, offer["device_code"])
    assert response.status_code == 400
    assert response.json()["error"] == "authorization_pending"


def test_happy_path_mints_single_use_credential(db, admin_user):
    client = Client()
    offer = start_grant(client)
    browser = Client()
    browser.force_login(admin_user)
    response = approve(browser, offer["user_code"])
    assert response.status_code == 200
    assert response.json()["status"] == "approved"

    token_response = poll(client, offer["device_code"])
    assert token_response.status_code == 200
    credential = token_response.json()
    assert credential["token"].startswith("cb_staff_")
    assert APIKey.authenticate(credential["token"]) is not None

    again = poll(client, offer["device_code"])
    assert again.status_code == 400
    assert again.json()["error"] == "expired_token"


def test_deny_reports_access_denied_once(db, admin_user):
    client = Client()
    offer = start_grant(client)
    browser = Client()
    browser.force_login(admin_user)
    assert approve(browser, offer["user_code"], approve=False).status_code == 200
    denied = poll(client, offer["device_code"])
    assert denied.status_code == 400
    assert denied.json()["error"] == "access_denied"
    gone = poll(client, offer["device_code"])
    assert gone.json()["error"] == "expired_token"


def test_expired_grant_reads_as_expired(db):
    client = Client()
    offer = start_grant(client)
    DeviceGrant.objects.update(expires_at=timezone.now() - timezone.timedelta(seconds=1))
    response = poll(client, offer["device_code"])
    assert response.status_code == 400
    assert response.json()["error"] == "expired_token"


def test_unknown_device_code_is_expired(db):
    response = Client().post(
        "/api/auth/device/token",
        data=json.dumps({"device_code": "cbdl_unknown"}),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert response.json()["error"] == "expired_token"


def test_non_admin_approval_is_refused_and_mints_nothing(db, plain_user, admin_user):
    client = Client()
    offer = start_grant(client)
    browser = Client()
    browser.force_login(plain_user)
    refused = approve(browser, offer["user_code"])
    assert refused.status_code == 403
    assert refused.json()["error"] == "admin_only"
    grant = DeviceGrant.objects.get()
    assert grant.status == DeviceGrantStatus.PENDING

    pending = poll(client, offer["device_code"])
    assert pending.json()["error"] == "authorization_pending"

    admin_browser = Client()
    admin_browser.force_login(admin_user)
    assert approve(admin_browser, offer["user_code"]).status_code == 200
    assert poll(client, offer["device_code"]).status_code == 200


def test_non_admin_page_shows_refusal(db, plain_user):
    offer = start_grant(Client())
    browser = Client()
    browser.force_login(plain_user)
    response = browser.post("/device", {"action": "lookup", "user_code": offer["user_code"]})
    assert response.status_code == 200
    assert b"Only admins can approve" in response.content


def test_downgraded_admin_cannot_mint_at_poll_time(db, admin_user):
    client = Client()
    offer = start_grant(client)
    browser = Client()
    browser.force_login(admin_user)
    assert approve(browser, offer["user_code"]).status_code == 200
    admin_user.is_staff = False
    admin_user.is_superuser = False
    admin_user.save(update_fields=("is_staff", "is_superuser"))
    response = poll(client, offer["device_code"])
    assert response.status_code == 400
    assert response.json()["error"] == "access_denied"


def test_attempt_budget_kills_grant(db, admin_user):
    browser = Client()
    browser.force_login(admin_user)
    offer = start_grant(Client())
    for _ in range(rate_limit_budget_plus_one()):
        response = browser.get("/api/auth/device/pending", {"user_code": offer["user_code"]})
    assert response.status_code == 404
    assert DeviceGrant.objects.count() == 0


def rate_limit_budget_plus_one():
    from community_base.device_login.views import ATTEMPT_BUDGET

    return ATTEMPT_BUDGET + 1


def test_pending_returns_facts(db, admin_user):
    browser = Client()
    browser.force_login(admin_user)
    offer = start_grant(Client())
    response = browser.get("/api/auth/device/pending", {"user_code": offer["user_code"]})
    assert response.status_code == 200
    facts = response.json()
    assert facts["label"] == "agent@box"
    assert facts["request_ip"] == "10.0.0.1"
    assert "expires_at" in facts and "server_now" in facts


def test_pending_requires_session(db):
    offer = start_grant(Client())
    response = Client().get("/api/auth/device/pending", {"user_code": offer["user_code"]})
    assert response.status_code == 401


def test_fast_poll_returns_slow_down(db):
    client = Client()
    offer = start_grant(client, ip="10.0.0.21")
    first = client.post(
        "/api/auth/device/token",
        data=json.dumps({"device_code": offer["device_code"]}),
        content_type="application/json",
        REMOTE_ADDR="10.0.0.22",
    )
    assert first.json()["error"] == "authorization_pending"
    second = client.post(
        "/api/auth/device/token",
        data=json.dumps({"device_code": offer["device_code"]}),
        content_type="application/json",
        REMOTE_ADDR="10.0.0.22",
    )
    assert second.json()["error"] == "slow_down"


def test_start_rate_limit(db):
    client = Client()
    for index in range(rate_limit.START_LIMIT):
        response = client.post(
            "/api/auth/device",
            data=json.dumps({}),
            content_type="application/json",
            REMOTE_ADDR="10.9.9.9",
        )
        assert response.status_code == 200, index
    limited = client.post(
        "/api/auth/device",
        data=json.dumps({}),
        content_type="application/json",
        REMOTE_ADDR="10.9.9.9",
    )
    assert limited.status_code == 429
    assert limited.json()["error"] == "slow_down"


def test_device_page_requires_login(db):
    response = Client().get("/device")
    assert response.status_code == 302
    assert "next=" in response["Location"]


def test_device_page_full_flow(db, admin_user):
    offer = start_grant(Client())
    browser = Client()
    browser.force_login(admin_user)
    lookup = browser.post("/device", {"action": "lookup", "user_code": offer["user_code"]})
    assert lookup.status_code == 200
    assert b"Authorize this machine?" in lookup.content
    decide = browser.post(
        "/device",
        {"action": "decide", "user_code": offer["user_code"], "decision": "approve"},
    )
    assert b"Sign-in approved" in decide.content
    credential = poll(Client(), offer["device_code"]).json()
    assert credential["token"].startswith("cb_staff_")


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, script):
        self.script = list(script)
        self.posts = []

    def post(self, url, json=None, timeout=None):
        self.posts.append((url, json))
        return self.script.pop(0)


class FakeClock:
    """Deterministic clock/sleeper pair for the shared loop."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def run_login(script, **kwargs):
    fake = FakeClock()
    session = FakeSession(script)
    kwargs.setdefault("printer", lambda line: None)
    credential = device_login(
        "https://example.com", session=session, sleeper=fake.sleep, clock=fake.time, **kwargs
    )
    return credential, session


OFFER = {
    "device_code": "cbdl_x",
    "user_code": "BCDF-GHJK",
    "verification_uri": "https://example.com/device",
    "verification_uri_complete": "https://example.com/device?code=BCDF-GHJK",
    "expires_in": 600,
    "interval": 5,
}


def test_client_uses_shared_dtc_device_login_module():
    import dtc_device_login

    from community_base.device_login import client

    assert client.DeviceLoginError is dtc_device_login.DeviceLoginError
    assert client.shared_device_login is dtc_device_login.device_login


def test_client_loop_happy_path():
    printed = []
    opened = []
    credential, session = run_login(
        [
            FakeResponse(200, OFFER),
            FakeResponse(400, {"error": "authorization_pending"}),
            FakeResponse(200, {"token": "cb_staff_secret"}),
        ],
        label="agent@box",
        printer=printed.append,
        opener=opened.append,
    )
    assert credential == {"token": "cb_staff_secret"}
    assert any("Confirm this code:  BCDF-GHJK" in line for line in printed)
    assert any("https://example.com/device?code=BCDF-GHJK" in line for line in printed)
    assert not any("cbdl_x" in line for line in printed)
    assert opened == ["https://example.com/device?code=BCDF-GHJK"]
    assert session.posts[0] == ("https://example.com/api/auth/device", {"label": "agent@box"})
    assert [url for url, _ in session.posts[1:]] == [
        "https://example.com/api/auth/device/token",
        "https://example.com/api/auth/device/token",
    ]
    assert session.posts[1][1] == {
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        "device_code": "cbdl_x",
    }


def test_client_loop_denied_and_expired_use_server_description():
    with pytest.raises(DeviceLoginError) as denied:
        run_login(
            [
                FakeResponse(200, OFFER),
                FakeResponse(
                    400,
                    {
                        "error": "access_denied",
                        "error_description": "The approving account cannot get a CLI "
                        "credential: approver needs event management read access",
                    },
                ),
            ]
        )
    assert denied.value.code == "access_denied"
    assert str(denied.value) == (
        "The login was denied in the browser. The approving account cannot get a CLI "
        "credential: approver needs event management read access."
    )
    with pytest.raises(DeviceLoginError) as expired:
        run_login([FakeResponse(200, OFFER), FakeResponse(400, {"error": "expired_token"})])
    assert expired.value.code == "expired_token"
    assert str(expired.value) == "The code expired. Run login again."


class FlakySession(FakeSession):
    def post(self, url, json=None, timeout=None):
        self.posts.append((url, json))
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def test_client_loop_retries_transient_network_errors():
    import requests

    fake = FakeClock()
    session = FlakySession(
        [
            requests.ConnectionError("TLS handshake timeout"),
            FakeResponse(200, OFFER),
            OSError("Network is unreachable"),
            FakeResponse(502, {}),
            requests.Timeout("read timed out"),
            FakeResponse(200, {"token": "cb_staff_secret"}),
        ]
    )
    credential = device_login(
        "https://example.com",
        session=session,
        printer=lambda line: None,
        sleeper=fake.sleep,
        clock=fake.time,
    )
    assert credential == {"token": "cb_staff_secret"}


def test_client_loop_treats_httpx_transport_errors_as_transient():
    httpx = pytest.importorskip("httpx")
    from community_base.device_login.client import TRANSIENT_ERRORS

    assert httpx.TransportError in TRANSIENT_ERRORS


def test_client_loop_gives_up_with_network_error():
    import requests

    fake = FakeClock()
    session = FlakySession([FakeResponse(200, OFFER)] + [requests.ConnectionError("down")] * 20)
    with pytest.raises(DeviceLoginError) as exc_info:
        device_login(
            "https://example.com",
            session=session,
            printer=lambda line: None,
            sleeper=fake.sleep,
            clock=fake.time,
        )
    assert exc_info.value.code == "network_error"
    assert "Gave up after 20 failed polls" in str(exc_info.value)
    assert "ConnectionError: down" in str(exc_info.value)


def test_client_loop_rejects_credential_without_token():
    with pytest.raises(DeviceLoginError) as exc_info:
        run_login([FakeResponse(200, OFFER), FakeResponse(200, {"ok": True})])
    assert exc_info.value.code == "invalid_response"


def test_client_loop_timeout():
    offer = dict(OFFER, expires_in=10)
    pending = FakeResponse(400, {"error": "authorization_pending"})
    with pytest.raises(DeviceLoginError) as exc_info:
        run_login(
            [FakeResponse(200, offer)] + [pending] * 10,
            timeout=1,
        )
    assert exc_info.value.code == "timeout"


def test_poll_reports_minter_refusal_reason(admin_user, settings):
    client = Client()
    offer = start_grant(client)
    client.force_login(admin_user)
    assert approve(client, offer["user_code"]).status_code == 200
    settings.COMMUNITY_BASE = {
        **getattr(settings, "COMMUNITY_BASE", {}),
        "DEVICE_LOGIN_TOKEN_MINTER": "tests.device_login.test_device_login.refusing_minter",
    }
    response = poll(Client(), offer["device_code"])
    assert response.status_code == 400
    body = response.json()
    assert body["error"] == "access_denied"
    assert body["error_description"] == (
        "The approving account cannot get a CLI credential: approver needs launch access"
    )
    assert not DeviceGrant.objects.filter(pk__isnull=False).exists()


def refusing_minter(*, user, label, request):
    raise ValueError("approver needs launch access")


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes; Windows ACLs have portable storage tests")
def test_storage_writes_private_file(tmp_path):
    target = tmp_path / "sub" / "credentials.json"
    save_private_json(target, {"token": "secret"})
    assert read_private_json(target) == {"token": "secret"}
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(target.parent).st_mode) == 0o700

    os.chmod(target, 0o644)
    with pytest.raises(PermissionError):
        read_private_json(target)
    assert read_private_json(target, enforce_mode=False) == {"token": "secret"}


def test_default_label():
    from community_base.device_login.client import default_label

    label = default_label()
    assert isinstance(label, str)
    assert len(label) > 0


def test_is_same_network():
    from community_base.device_login.views import is_same_network

    assert is_same_network("10.0.0.1", "10.0.0.1") is True
    assert is_same_network("10.0.0.1", "192.168.1.1") is False
    assert is_same_network("2001:db8:abcd:12::1", "2001:db8:abcd:12::99") is True
    assert is_same_network("2001:db8:abcd:12::1", "2001:db8:abcd:13::1") is False
    assert is_same_network("::ffff:10.0.0.1", "10.0.0.1") is True
    assert is_same_network("invalid", "10.0.0.1") is None
    assert is_same_network("", "10.0.0.1") is None
    assert is_same_network(None, "10.0.0.1") is None


def test_pending_same_network_flag(db, admin_user):
    offer = start_grant(Client(), ip="10.0.0.1")
    browser = Client()
    browser.force_login(admin_user)

    # Different network:
    resp_diff = browser.get(
        "/api/auth/device/pending",
        {"user_code": offer["user_code"]},
        REMOTE_ADDR="192.168.1.50",
    )
    assert resp_diff.status_code == 200
    assert resp_diff.json()["same_network"] is False

    # Same network:
    resp_same = browser.get(
        "/api/auth/device/pending",
        {"user_code": offer["user_code"]},
        REMOTE_ADDR="10.0.0.1",
    )
    assert resp_same.status_code == 200
    assert resp_same.json()["same_network"] is True


def test_device_page_same_network_warning(db, admin_user):
    offer = start_grant(Client(), ip="10.0.0.1")
    browser = Client()
    browser.force_login(admin_user)

    # Different network renders warning and disabled Authorize button:
    diff_page = browser.post(
        "/device",
        {"action": "lookup", "user_code": offer["user_code"]},
        REMOTE_ADDR="192.168.1.50",
    )
    assert diff_page.status_code == 200
    assert b"dk-device-page" in diff_page.content
    assert b"This request came from a different network." in diff_page.content
    assert b'id="ack"' in diff_page.content
    assert b'id="approve" disabled aria-describedby="net-warning"' in diff_page.content

    # Same network does not render warning:
    same_page = browser.post(
        "/device",
        {"action": "lookup", "user_code": offer["user_code"]},
        REMOTE_ADDR="10.0.0.1",
    )
    assert same_page.status_code == 200
    assert b"dk-device-page" in same_page.content
    assert b"This request came from a different network." not in same_page.content
    assert b'id="ack"' not in same_page.content
    assert b'id="approve">Authorize</button>' in same_page.content


def test_device_page_formats_code(db, admin_user):
    browser = Client()
    browser.force_login(admin_user)
    resp = browser.get("/device?code=bcdfghjk")
    assert resp.status_code == 200
    assert b'value="BCDF-GHJK"' in resp.content


def test_device_page_invalid_code_handling(db, admin_user):
    browser = Client()
    browser.force_login(admin_user)

    # Submitting an invalid user code format renders field error:
    resp = browser.post("/device", {"action": "lookup", "user_code": "invalid-code"})
    assert resp.status_code == 200
    assert b"Enter the 8-character code shown by the CLI." in resp.content

    # Submitting an unknown but validly-formatted code renders not-waiting error:
    resp_unknown = browser.post("/device", {"action": "lookup", "user_code": "BCDF-GHJ9"})
    assert resp_unknown.status_code == 200
    assert b"That code is not waiting for confirmation." in resp_unknown.content

    # GET with invalid code format in query param:
    resp_get_invalid = browser.get("/device?code=invalid")
    assert resp_get_invalid.status_code == 200
    assert b"Enter the 8-character code shown by the CLI." in resp_get_invalid.content

    # GET with unknown code in query param:
    resp_get_unknown = browser.get("/device?code=BCDF-GHJ9")
    assert resp_get_unknown.status_code == 200
    assert b"That code is not waiting for confirmation." in resp_get_unknown.content

    # API endpoints reject invalid user codes with 404:
    assert browser.get("/api/auth/device/pending", {"user_code": "invalid"}).status_code == 404
    assert (
        browser.post(
            "/api/auth/device/approve",
            data=json.dumps({"user_code": "invalid", "approve": True}),
            content_type="application/json",
        ).status_code
        == 404
    )
