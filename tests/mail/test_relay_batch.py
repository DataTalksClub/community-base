from __future__ import annotations

import pytest
import requests

from community_base.kernel.relay import RelayClientBase
from community_base.mail.relay import (
    BATCH_SEND_PATH,
    BATCH_TIMEOUT_SECONDS,
    BatchMember,
    RelayMailClient,
    RelayMailError,
)
from community_base.testing import FakeRelay, FakeResponse

BASE_URL = "https://relay.example.com"
SCOPE = {"audience": "datatalksclub", "client": "dtc-website"}


def _client(transport):
    return RelayMailClient(BASE_URL, "relay-test-key", transport=transport)


def _members(count=3):
    return tuple(
        BatchMember(member_key=f"member-{index}", email=f"person{index}@example.com")
        for index in range(count)
    )


def _send(mail_client, **overrides):
    arguments = {
        **SCOPE,
        "template_key": "service_announcement",
        "idempotency_key": "sa:announcement-1",
        "context": {"subject": "Room changed"},
        "members": _members(),
    }
    arguments.update(overrides)
    return mail_client.send_batch(**arguments)


def _paths(transport):
    return [call[1].removeprefix(BASE_URL) for call in transport.calls]


def test_send_batch_is_one_request_in_relay_list_send_shape():
    transport = FakeRelay()
    members = (
        BatchMember("member-0", "person0@example.com", {"first_name": "Ada"}),
        BatchMember("member-1", "person1@example.com"),
    )
    _send(
        _client(transport),
        members=members,
        sender_id="courses",
        name="Event 42 announcement",
    )

    assert _paths(transport) == [BATCH_SEND_PATH]
    method, _, kwargs = transport.calls[0]
    assert method == "POST"
    assert kwargs["timeout"] == BATCH_TIMEOUT_SECONDS
    assert kwargs["json"] == {
        "audience": "datatalksclub",
        "client": "dtc-website",
        "template_key": "service_announcement",
        "idempotency_key": "sa:announcement-1",
        "context": {"subject": "Room changed"},
        "list": {"key": "sa:announcement-1", "name": "Event 42 announcement"},
        "members": [
            {
                "source_object_key": "member-0",
                "email": "person0@example.com",
                "metadata": {"first_name": "Ada"},
            },
            {"source_object_key": "member-1", "email": "person1@example.com"},
        ],
        "from_email": "courses",
    }


def test_the_batch_request_goes_through_a_site_wrapper_of_request():
    """DataTalksClub/website replaces `RelayClientBase._request` at startup.

    Its diagnostics wrapper (`core/relay_diagnostics.py`) forwards a fixed set
    of keywords. Found by running this flow under the site's real settings: the
    first version passed a new keyword here and raised TypeError on the site.
    """
    original = RelayClientBase._request
    seen = {}

    def site_wrapper(
        self, method, path, payload=None, *, expected, params=None, error_response=None
    ):
        seen["timeout"] = self.timeout_seconds
        seen["is_shared_client"] = self is shared
        return original(
            self,
            method,
            path,
            payload,
            expected=expected,
            params=params,
            error_response=error_response,
        )

    shared = _client(FakeRelay())
    shared.timeout_seconds = 15
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(RelayClientBase, "_request", site_wrapper)
        result = _send(shared)

    assert result.enqueued == ("member-0", "member-1", "member-2")
    assert seen == {"timeout": BATCH_TIMEOUT_SECONDS, "is_shared_client": False}
    # The caller's client is as it was.
    assert shared.timeout_seconds == 15


def test_without_a_name_the_batch_key_names_the_list_and_no_sender_is_sent():
    transport = FakeRelay()

    _send(_client(transport))

    payload = transport.calls[0].kwargs["json"]
    assert payload["list"] == {"key": "sa:announcement-1", "name": "sa:announcement-1"}
    assert "from_email" not in payload
    assert all("metadata" not in member for member in payload["members"])


def test_result_names_what_relay_enqueued_and_what_it_skipped():
    transport = FakeRelay()
    transport.batch_suppressed["person1@example.com"] = "hard_bounce"
    transport.batch_suppressed["person2@example.com"] = "complaint"

    result = _send(_client(transport))

    assert result.idempotency_key == "sa:announcement-1"
    assert result.enqueued == ("member-0",)
    assert [(item.member_key, item.reason) for item in result.skipped] == [
        ("member-1", "hard_bounce"),
        ("member-2", "complaint"),
    ]
    assert result.replayed_count == 0
    assert all(item.message_id for item in result.skipped)


def test_resubmitting_the_same_keys_is_a_replay_not_a_second_send():
    transport = FakeRelay()
    transport.batch_suppressed["person1@example.com"] = "hard_bounce"
    client = _client(transport)
    first = _send(client)

    second = _send(client)

    assert len(transport.messages) == 3
    assert second.replayed_count == 3
    # Every member Relay still holds as queued is reported, new or replayed.
    assert second.enqueued == ("member-0", "member-2")
    assert [item.member_key for item in second.skipped] == ["member-1"]
    assert first.enqueued == ("member-0", "member-2")
    assert len(transport.messages) == 3
    assert _paths(transport) == [BATCH_SEND_PATH, BATCH_SEND_PATH]


def test_an_unknown_skip_reason_becomes_the_generic_relay_reason():
    transport = FakeRelay()
    transport.next_response = FakeResponse(
        202,
        {
            "template_key": "service_announcement",
            "idempotency_key": "sa:announcement-1",
            "created_count": 3,
            "enqueued_count": 2,
            "skipped_count": 1,
            "idempotent_replay_count": 0,
            "skipped": [{"source_object_key": "member-1", "reason": "Not A Code!"}],
        },
    )

    result = _send(_client(transport))

    assert result.skipped[0].reason == "relay_suppressed"
    assert result.skipped[0].message_id == ""


@pytest.mark.parametrize(
    "overrides",
    [
        {"audience": " "},
        {"client": ""},
        {"template_key": "not valid"},
        {"idempotency_key": "sa announcement"},
        {"idempotency_key": "k" * 200},
        {"context": "subject"},
        {"members": ()},
        {"members": "person0@example.com"},
        {"members": (BatchMember("a", "not-an-email"),)},
        {"members": (BatchMember("a/b", "person0@example.com"),)},
        {"members": (BatchMember("", "person0@example.com"),)},
        {"members": (BatchMember("a", "p@example.com"), BatchMember("a", "q@example.com"))},
        {"members": (BatchMember("m" * 200, "person0@example.com"),)},
        {"members": (BatchMember("a", "p@example.com", "name"),)},
        {"members": ("person0@example.com",)},
        {"sender_id": 7},
    ],
)
def test_invalid_arguments_are_refused_before_any_request(overrides):
    transport = FakeRelay()

    with pytest.raises(ValueError) as raised:
        _send(_client(transport), **overrides)

    assert transport.calls == []
    assert "example.com" not in str(raised.value)


def test_a_joined_key_may_not_outgrow_the_delivery_idempotency_column():
    transport = FakeRelay()

    # 180 and 20 characters each fit on their own; joined with the colon they
    # exceed the 200 a delivery idempotency key may hold.
    with pytest.raises(ValueError, match="invalid batch member key"):
        _send(
            _client(transport),
            members=(BatchMember("m" * 20, "person0@example.com"),),
            idempotency_key="k" * 180,
        )


HONEST_ANSWER = {
    "template_key": "service_announcement",
    "idempotency_key": "sa:announcement-1",
    "created_count": 3,
    "enqueued_count": 3,
    "skipped_count": 0,
    "idempotent_replay_count": 0,
    "skipped": [],
}


@pytest.mark.parametrize(
    "mutation",
    [
        {"template_key": "another_template"},
        {"idempotency_key": "sa:announcement-2"},
        {"created_count": 4},
        {"enqueued_count": 2},
        {"skipped_count": 1},
        {"idempotent_replay_count": 1},
        {"skipped": "none"},
        {"enqueued_count": True},
        {"enqueued_count": "3"},
        {"skipped": [{"source_object_key": "member-9", "reason": "hard_bounce"}]},
        {
            "enqueued_count": 1,
            "skipped_count": 2,
            "skipped": [
                {"source_object_key": "member-1", "reason": "hard_bounce"},
                {"source_object_key": "member-1", "reason": "hard_bounce"},
            ],
        },
        {
            "created_count": 3,
            "enqueued_count": 1,
            "skipped_count": 2,
            "skipped": [{"source_object_key": "member-1", "reason": "hard_bounce"}],
        },
        {
            "created_count": 2,
            "enqueued_count": 2,
            "skipped_count": 0,
            "skipped": [
                {"source_object_key": "member-0", "reason": "hard_bounce"},
                {"source_object_key": "member-1", "reason": "hard_bounce"},
            ],
            "idempotent_replay_count": 1,
        },
        {
            "created_count": 3,
            "enqueued_count": 2,
            "skipped_count": 1,
            "idempotent_replay_count": 0,
            "skipped": [
                {
                    "source_object_key": "member-1",
                    "reason": "hard_bounce",
                    "message_id": "https://evil.example.com/x",
                }
            ],
        },
    ],
)
def test_an_answer_that_does_not_account_for_the_batch_is_malformed(mutation):
    transport = FakeRelay()
    # Prove the honest answer is accepted, so each mutation is what turns it red.
    assert _send(_client(transport)).enqueued == ("member-0", "member-1", "member-2")
    transport.next_response = FakeResponse(202, {**HONEST_ANSWER, **mutation})

    with pytest.raises(RelayMailError, match="malformed_batch_response") as raised:
        _send(_client(transport))

    assert "example.com" not in str(raised.value)


def test_a_partially_skipped_batch_is_accepted_and_split_by_member():
    transport = FakeRelay()
    transport.next_response = FakeResponse(
        202,
        {
            **HONEST_ANSWER,
            "enqueued_count": 2,
            "skipped_count": 1,
            "skipped": [
                {"source_object_key": "member-1", "reason": "hard_bounce", "message_id": 17}
            ],
        },
    )

    result = _send(_client(transport))

    assert result.enqueued == ("member-0", "member-2")
    assert [(item.member_key, item.reason, item.message_id) for item in result.skipped] == [
        ("member-1", "hard_bounce", "17")
    ]


@pytest.mark.parametrize(
    ("failure", "code", "flag"),
    [
        (requests.ConnectionError("unavailable"), "relay_unavailable", "retryable"),
        (requests.Timeout("unknown acknowledgement"), "relay_ack_unknown", "ambiguous"),
    ],
)
def test_transport_failures_classify_as_for_a_single_send(failure, code, flag):
    transport = FakeRelay()
    transport.next_response = failure

    with pytest.raises(RelayMailError, match=code) as raised:
        _send(_client(transport))

    assert getattr(raised.value, flag) is True


@pytest.mark.parametrize(
    ("status", "retryable"),
    [(400, False), (403, False), (404, False), (429, True), (500, True), (503, True)],
)
def test_a_rejected_batch_is_retryable_only_when_relay_asked_for_a_retry(status, retryable):
    transport = FakeRelay()
    transport.next_response = FakeResponse(status, {"error": {"code": "validation_error"}})

    with pytest.raises(RelayMailError, match="relay_http_error") as raised:
        _send(_client(transport))

    assert raised.value.retryable is retryable
    assert raised.value.status == status
