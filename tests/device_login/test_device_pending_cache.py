"""A pending device-login poll answers from the cache (website intake 14588913).

A CLI waiting for browser approval polls every few seconds for minutes.  Each
poll read the grant and saved ``last_poll_at`` on the primary database (3
statements, 32 ms of primary time per poll in production).  The first pending
poll now flags the grant in the cache for 30 seconds and the polls inside that
window run no database statement; a decision is seen by the very next poll; a
cache outage takes the database path as before.
"""

import json
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from community_base.device_login import codes, views
from community_base.device_login.models import DeviceGrant


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def admin_user(db):
    return get_user_model().objects.create_user(email="pending-admin@example.com", is_staff=True)


def start_grant(client):
    response = client.post(
        "/api/auth/device",
        data=json.dumps({"label": "agent@box"}),
        content_type="application/json",
        REMOTE_ADDR="10.1.0.1",
    )
    assert response.status_code == 200
    return response.json()


def raw_poll(client, device_code):
    return client.post(
        "/api/auth/device/token",
        data=json.dumps({"device_code": device_code}),
        content_type="application/json",
        REMOTE_ADDR="10.1.0.2",
    )


def interval_passes(device_code):
    """As if the poll interval had passed since the last poll."""
    DeviceGrant.objects.update(last_poll_at=None)
    cache.delete(views._last_poll_key(codes.sha256_hex(device_code)))


def decide(admin_user, user_code, approve):
    browser = Client()
    browser.force_login(admin_user)
    response = browser.post(
        "/api/auth/device/approve",
        data=json.dumps({"user_code": user_code, "approve": approve}),
        content_type="application/json",
    )
    assert response.status_code == 200


def test_a_pending_poll_with_the_flag_cached_runs_no_statement(db):
    client = Client()
    offer = start_grant(client)
    first = raw_poll(client, offer["device_code"])
    assert first.json()["error"] == "authorization_pending"
    interval_passes(offer["device_code"])

    with CaptureQueriesContext(connection) as captured:
        second = raw_poll(client, offer["device_code"])

    assert second.status_code == 400
    assert second.json()["error"] == "authorization_pending"
    assert second.json()["error_description"] == "Waiting for browser approval."
    assert captured.captured_queries == []


def test_a_cached_poll_still_answers_slow_down_when_too_fast(db):
    client = Client()
    offer = start_grant(client)
    raw_poll(client, offer["device_code"])
    interval_passes(offer["device_code"])
    assert raw_poll(client, offer["device_code"]).json()["error"] == "authorization_pending"

    with CaptureQueriesContext(connection) as captured:
        too_fast = raw_poll(client, offer["device_code"])

    assert too_fast.json()["error"] == "slow_down"
    assert captured.captured_queries == []


def test_approval_is_seen_by_the_next_poll(db, admin_user):
    client = Client()
    offer = start_grant(client)
    raw_poll(client, offer["device_code"])
    interval_passes(offer["device_code"])
    assert raw_poll(client, offer["device_code"]).json()["error"] == "authorization_pending"

    decide(admin_user, offer["user_code"], approve=True)
    interval_passes(offer["device_code"])
    minted = raw_poll(client, offer["device_code"])

    assert minted.status_code == 200
    assert minted.json()["token"]


def test_denial_is_seen_by_the_next_poll(db, admin_user):
    client = Client()
    offer = start_grant(client)
    raw_poll(client, offer["device_code"])

    decide(admin_user, offer["user_code"], approve=False)
    interval_passes(offer["device_code"])
    denied = raw_poll(client, offer["device_code"])

    assert denied.json()["error"] == "access_denied"


@pytest.mark.django_db(transaction=True)
def test_a_committed_decision_replaces_a_flag_set_by_a_racing_poll(admin_user):
    """A poll that read the grant before the decision cannot keep it pending."""
    client = Client()
    offer = start_grant(client)
    raw_poll(client, offer["device_code"])

    decide(admin_user, offer["user_code"], approve=True)
    # A racing poll that read the grant as pending tries to flag it again.
    grant = DeviceGrant.objects.get()
    grant.status = "pending"
    views._remember_pending(grant, timezone.now())
    interval_passes(offer["device_code"])

    assert raw_poll(client, offer["device_code"]).status_code == 200


def test_a_flag_past_the_grant_expiry_reads_the_database(db):
    client = Client()
    offer = start_grant(client)
    raw_poll(client, offer["device_code"])
    device_hash = codes.sha256_hex(offer["device_code"])
    cache.set(views._pending_key(device_hash), timezone.now().timestamp() - 1, 30)
    DeviceGrant.objects.update(expires_at=timezone.now() - timezone.timedelta(seconds=1))
    interval_passes(offer["device_code"])

    assert raw_poll(client, offer["device_code"]).json()["error"] == "expired_token"


def test_the_flag_lives_thirty_seconds():
    assert views.PENDING_TTL_SECONDS == 30


def test_a_cache_outage_takes_the_database_path(db, admin_user):
    client = Client()
    offer = start_grant(client)
    with mock.patch.object(views.cache, "get_many", side_effect=ConnectionError("down")):
        with mock.patch.object(views.cache, "add", side_effect=ConnectionError("down")):
            with CaptureQueriesContext(connection) as captured:
                pending = raw_poll(client, offer["device_code"])
            assert pending.json()["error"] == "authorization_pending"
            assert len(captured.captured_queries) > 0

            decide(admin_user, offer["user_code"], approve=True)
            interval_passes(offer["device_code"])
            minted = raw_poll(client, offer["device_code"])

    assert minted.status_code == 200
