import threading
import uuid
from unittest.mock import patch

import pytest
import requests
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

from community_base.jobs.backends import get_backend
from community_base.jobs.backends import relay as relay_backend
from community_base.jobs.dispatch import dispatch_after_commit
from community_base.jobs.models import JobIntent
from community_base.jobs.operations import run_due
from community_base.jobs.registry import JobContext, JobPayload, register_handler, schedule
from community_base.jobs.relay import RelayError, configured_client
from community_base.jobs.relay_scheduling import sync_relay_schedules
from community_base.testing import FakeRelay, FakeResponse


@register_handler("tests.relay.scheduled")
def scheduled_handler(context: JobContext, payload: JobPayload):
    del context, payload


schedule(
    "tests.relay.scheduled",
    "23 * * * *",
    {"record_id": 23},
    name="tests.relay.hourly",
)


@pytest.fixture
def relay_settings(settings):
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "JOBS_BACKEND": "relay",
        "SITE_KEY": "test-site",
        "SITE_URL": "https://community.example.com/",
        "RELAY_BASE_URL": "https://relay.example.com/",
        "RELAY_API_KEY": "relay-test-key",
    }
    return settings


def make_intent(**overrides):
    values = {
        "handler": "system.noop",
        "key_hash": uuid.uuid4().hex + uuid.uuid4().hex,
        "payload": {},
        "payload_hash": uuid.uuid4().hex + uuid.uuid4().hex,
        "available_at": timezone.now(),
    }
    values.update(overrides)
    return JobIntent.objects.create(**values)


def test_backend_loader_selects_relay(relay_settings):
    assert get_backend().__name__.endswith(".relay")


@pytest.mark.django_db
def test_relay_backend_submits_webhook_and_persists_task_id(relay_settings):
    intent = make_intent(correlation_id=str(uuid.uuid4()))
    transport = FakeRelay()
    client = configured_client(transport=transport)

    with patch("community_base.jobs.backends.relay.configured_client", return_value=client):
        task_id = get_backend().submit(intent.id)

    intent.refresh_from_db()
    assert intent.external_id == task_id
    assert intent.status == JobIntent.Status.SUBMITTED
    request = transport.tasks[task_id]["request"]
    assert request == {
        "type": "webhook",
        "url": "https://community.example.com/internal/jobs/run",
        "idempotency_key": f"test-site:{intent.key_hash}",
        "params": {"intent_id": str(intent.id)},
        "correlation_id": intent.correlation_id,
    }


@pytest.mark.django_db
def test_relay_backend_does_not_resubmit_bound_intent(relay_settings):
    intent = make_intent(external_id=str(uuid.uuid4()), status=JobIntent.Status.SUBMITTED)
    transport = FakeRelay()
    client = configured_client(transport=transport)
    with patch("community_base.jobs.backends.relay.configured_client", return_value=client):
        assert get_backend().submit(intent.id) == intent.external_id
    assert transport.calls == []


@pytest.mark.django_db
def test_non_uuid_correlation_is_not_sent_to_relay(relay_settings):
    intent = make_intent(correlation_id="request-correlation")
    transport = FakeRelay()
    configured_client(transport=transport).submit_webhook(intent)
    request = next(iter(transport.tasks.values()))["request"]
    assert "correlation_id" not in request


def test_relay_timeout_is_safe_and_retryable(relay_settings):
    transport = FakeRelay()
    transport.next_response = requests.Timeout("credential-canary")
    client = configured_client(transport=transport)
    with pytest.raises(RelayError) as captured:
        client.health()
    assert captured.value.code == "relay_unavailable"
    assert captured.value.retryable
    assert "credential-canary" not in str(captured.value)


@pytest.mark.parametrize("status, retryable", [(400, False), (429, True), (503, True)])
def test_relay_http_errors_are_classified_without_response_body(relay_settings, status, retryable):
    transport = FakeRelay()
    transport.next_response = FakeResponse(status, {"secret": "response-canary"})
    client = configured_client(transport=transport)
    with pytest.raises(RelayError) as captured:
        client.health()
    assert captured.value.status == status
    assert captured.value.retryable is retryable
    assert "response-canary" not in str(captured.value)


def test_malformed_success_response_is_rejected(relay_settings):
    transport = FakeRelay()
    transport.next_response = FakeResponse(200, ValueError("bad json"))
    with pytest.raises(RelayError, match="malformed_relay_response"):
        configured_client(transport=transport).health()


def test_relay_client_requires_explicit_configuration(settings):
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "RELAY_BASE_URL": "",
        "RELAY_API_KEY": "",
    }
    with pytest.raises(ImproperlyConfigured):
        configured_client()


@pytest.mark.parametrize(
    "url",
    [
        "https://user:password@relay.example.com",
        "https://relay.example.com/api",
        "https://relay.example.com?credential=value",
    ],
)
def test_relay_base_url_rejects_credentials_paths_and_queries(settings, url):
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "RELAY_BASE_URL": url,
        "RELAY_API_KEY": "relay-test-key",
    }
    with pytest.raises(ImproperlyConfigured, match="absolute HTTP URL"):
        configured_client()


def test_relay_schedule_sync_creates_updates_deletes_and_is_idempotent(relay_settings):
    transport = FakeRelay()
    client = configured_client(transport=transport)
    unmanaged = client.upsert_schedule(
        {
            "name": "owned-by-another-integration",
            "cron": "0 0 * * *",
            "type": "webhook",
            "url": "https://community.example.com/other",
            "params": {},
        }
    )
    stale = client.upsert_schedule(
        {
            "name": "community-base:test-site:removed",
            "cron": "0 0 * * *",
            "type": "webhook",
            "url": "https://community.example.com/internal/jobs/run",
            "params": {"schedule_name": "removed"},
        }
    )

    first = sync_relay_schedules(client)

    assert ("create", "community-base:test-site:tests.relay.hourly", None) in first
    assert ("delete", stale.name, stale.id) in first
    assert transport.schedules[stale.id]["enabled"] is False
    assert transport.schedules[unmanaged.id]["enabled"] is True

    managed = next(
        row
        for row in transport.schedules.values()
        if row["name"] == "community-base:test-site:tests.relay.hourly"
    )
    managed["cron"] = "0 0 * * *"
    second = sync_relay_schedules(client)
    assert (
        "update",
        "community-base:test-site:tests.relay.hourly",
        managed["id"],
    ) in second
    assert all(action in {"unchanged", "update"} for action, _name, _id in second)

    mutation_count = len([call for call in transport.calls if call[0] in {"POST", "DELETE"}])
    third = sync_relay_schedules(client)
    assert (
        "unchanged",
        "community-base:test-site:tests.relay.hourly",
        managed["id"],
    ) in third
    assert all(action == "unchanged" for action, _name, _id in third)
    final_mutation_count = len([call for call in transport.calls if call[0] in {"POST", "DELETE"}])
    assert final_mutation_count == mutation_count


def test_relay_schedule_dry_run_makes_no_changes(relay_settings):
    transport = FakeRelay()
    client = configured_client(transport=transport)
    changes = sync_relay_schedules(client, dry_run=True)
    assert ("create", "community-base:test-site:tests.relay.hourly", None) in changes
    assert all(action == "create" for action, _name, _id in changes)
    assert transport.schedules == {}


def test_sync_relay_schedules_command_reports_dry_run(relay_settings, capsys):
    transport = FakeRelay()
    client = configured_client(transport=transport)
    with patch(
        "community_base.jobs.management.commands.sync_relay_schedules.configured_client",
        return_value=client,
    ):
        call_command("sync_relay_schedules", "--dry-run")
    assert "create: community-base:test-site:tests.relay.hourly" in capsys.readouterr().out
    assert transport.schedules == {}


@pytest.mark.django_db
def test_fake_relay_webhook_lifecycle_reaches_succeeded(relay_settings, client, settings):
    intent = make_intent()
    transport = FakeRelay()
    relay_client = configured_client(transport=transport)
    with patch("community_base.jobs.backends.relay.configured_client", return_value=relay_client):
        task_id = get_backend().submit(intent.id)

    assert transport.tasks[task_id]["status"] == "queued"
    response = transport.deliver(
        task_id,
        client,
        settings.COMMUNITY_BASE["RELAY_WEBHOOK_SECRET"],
    )
    intent.refresh_from_db()
    assert response.status_code == 200
    assert intent.status == JobIntent.Status.SUCCEEDED
    assert transport.tasks[task_id]["status"] == "succeeded"


@pytest.mark.django_db(transaction=True)
def test_relay_on_commit_submit_runs_off_request_thread(relay_settings):
    started = threading.Event()
    release = threading.Event()
    thread_ids: list[int] = []
    inner = FakeRelay()

    class BlockingTransport:
        def request(self, method: str, url: str, **kwargs):
            thread_ids.append(threading.get_ident())
            started.set()
            assert release.wait(timeout=5), "background submit was not released in time"
            return inner.request(method, url, **kwargs)

    relay_client = configured_client(transport=BlockingTransport())
    main_thread_id = threading.get_ident()
    try:
        with patch(
            "community_base.jobs.backends.relay.configured_client",
            return_value=relay_client,
        ):
            with transaction.atomic():
                intent, created = dispatch_after_commit(
                    "system.noop",
                    f"async-submit-{uuid.uuid4().hex}",
                    {},
                )
            # Transaction commit returns immediately without waiting for Relay HTTP.
            assert created
            assert started.wait(timeout=5)
            intent.refresh_from_db()
            assert intent.status == JobIntent.Status.PENDING
            release.set()
            relay_backend.wait_for_async_submits(timeout=5)
    finally:
        release.set()
        relay_backend.reset_async_submitter(wait=True)

    assert len(thread_ids) == 1
    assert thread_ids[0] != main_thread_id
    intent.refresh_from_db()
    assert intent.status == JobIntent.Status.SUBMITTED
    assert intent.external_id in inner.tasks


@pytest.mark.django_db(transaction=True)
def test_relay_async_submit_failure_logs_loudly_and_preserves_durable_retry(relay_settings):
    failing_transport = FakeRelay(error=requests.Timeout("secret-canary"))
    failing_client = configured_client(transport=failing_transport)
    try:
        with (
            patch(
                "community_base.jobs.backends.relay.configured_client",
                return_value=failing_client,
            ),
            patch("community_base.jobs.backends.relay.logger.warning") as warning,
        ):
            with transaction.atomic():
                intent, _ = dispatch_after_commit(
                    "system.noop",
                    f"async-failure-{uuid.uuid4().hex}",
                    {},
                )
            relay_backend.wait_for_async_submits(timeout=5)
    finally:
        relay_backend.reset_async_submitter(wait=True)

    warning.assert_called_once()
    assert warning.call_args.args == ("durable_job_submit_failed",)
    assert warning.call_args.kwargs["extra"]["job_intent_id"] == str(intent.id)
    assert warning.call_args.kwargs["extra"]["error_code"] == "relay_unavailable"
    assert warning.call_args.kwargs["extra"]["retryable"] is True
    assert "secret-canary" not in repr(warning.call_args_list)

    intent.refresh_from_db()
    assert intent.status == JobIntent.Status.PENDING
    assert intent.external_id == ""

    # Durable retry via jobs_run_due picks up the PENDING intent and submits it.
    healthy_transport = FakeRelay()
    healthy_client = configured_client(transport=healthy_transport)
    with patch(
        "community_base.jobs.backends.relay.configured_client",
        return_value=healthy_client,
    ):
        found, submitted = run_due()

    assert found == 1
    assert submitted == 1
    intent.refresh_from_db()
    assert intent.status == JobIntent.Status.SUBMITTED
    assert intent.external_id in healthy_transport.tasks


@pytest.mark.django_db(transaction=True)
def test_relay_async_submit_backpressure_logs_loudly_and_falls_back_to_durable_retry(
    relay_settings,
):
    zero_sem = threading.BoundedSemaphore(1)
    zero_sem.acquire()
    executor = relay_backend._get_executor()[0]
    try:
        with (
            patch(
                "community_base.jobs.backends.relay._get_executor",
                return_value=(executor, zero_sem),
            ),
            patch("community_base.jobs.backends.relay.logger.warning") as warning,
        ):
            with transaction.atomic():
                intent, _ = dispatch_after_commit(
                    "system.noop",
                    f"async-backpressure-{uuid.uuid4().hex}",
                    {},
                )
    finally:
        zero_sem.release()
        relay_backend.reset_async_submitter(wait=True)

    warning.assert_called_once_with(
        "durable_job_submit_queue_full",
        extra={"job_intent_id": str(intent.id)},
    )
    intent.refresh_from_db()
    assert intent.status == JobIntent.Status.PENDING
    assert intent.external_id == ""

    healthy_transport = FakeRelay()
    healthy_client = configured_client(transport=healthy_transport)
    with patch(
        "community_base.jobs.backends.relay.configured_client",
        return_value=healthy_client,
    ):
        found, submitted = run_due()

    assert found == 1
    assert submitted == 1
    intent.refresh_from_db()
    assert intent.status == JobIntent.Status.SUBMITTED
    assert intent.external_id in healthy_transport.tasks


@pytest.mark.django_db(transaction=True)
def test_relay_submit_async_can_be_disabled_via_setting(relay_settings):
    relay_settings.COMMUNITY_BASE = {
        **relay_settings.COMMUNITY_BASE,
        "RELAY_SUBMIT_ASYNC": False,
    }
    thread_ids: list[int] = []
    inner = FakeRelay()

    class RecordingTransport:
        def request(self, method: str, url: str, **kwargs):
            thread_ids.append(threading.get_ident())
            return inner.request(method, url, **kwargs)

    relay_client = configured_client(transport=RecordingTransport())
    with patch(
        "community_base.jobs.backends.relay.configured_client",
        return_value=relay_client,
    ):
        with transaction.atomic():
            intent, _ = dispatch_after_commit(
                "system.noop",
                f"sync-override-{uuid.uuid4().hex}",
                {},
            )

    assert thread_ids == [threading.get_ident()]
    intent.refresh_from_db()
    assert intent.status == JobIntent.Status.SUBMITTED
    assert intent.external_id in inner.tasks
