"""Tests for self-service profile name correction and certificate reissue."""

from unittest.mock import MagicMock

import pytest
from django.urls import include, path, reverse

from community_base.accounts.models import User
from community_base.coursework.certificate_reissue import (
    NameCorrectionError,
    correct_profile_name_and_reissue,
    invalidate_cloudfront_paths,
    retry_failed_reissues,
    url_path_for_invalidation,
)
from community_base.coursework.certificates import issue_certificate
from community_base.coursework.models import CertificateReissueItem, ProfileNameCorrectionAudit
from community_base.curriculum.models import Enrollment
from testproject.urls import urlpatterns as _base_urlpatterns
from tests.curriculum.test_models import make_cohort, make_course

pytestmark = pytest.mark.django_db

urlpatterns = [
    path("certificates/", include("community_base.coursework.certificate_reissue_urls")),
    path("courses/", include("community_base.coursework.urls")),
] + list(_base_urlpatterns)


@pytest.fixture(autouse=True)
def reissue_urlconf(settings):
    settings.ROOT_URLCONF = __name__


def _make_user_with_certs(email: str, first_name: str, last_name: str, urls: list[str]):
    user = User.objects.create_user(
        email=email,
        first_name=first_name,
        last_name=last_name,
    )
    certs = []
    for idx, url in enumerate(urls, start=1):
        course = make_course(slug=f"reissue-course-{user.pk}-{idx}", title=f"Course {idx}")
        cohort = make_cohort(course, slug=f"cohort-{user.pk}-{idx}", title=f"Cohort {idx}")
        enrollment = Enrollment.objects.create(user=user, cohort=cohort)
        cert, _ = issue_certificate(enrollment, url=url)
        certs.append(cert)
    return user, certs


def test_correct_profile_name_reissues_all_certs_at_same_url_and_writes_audit(settings):
    student_a, certs_a = _make_user_with_certs(
        "alice@example.com",
        "Alice",
        "Old",
        [
            "https://certs.example.com/course-1/2026/alice1.pdf",
            "https://certs.example.com/course-2/2026/alice2.pdf",
        ],
    )
    student_b, certs_b = _make_user_with_certs(
        "bob@example.com",
        "Bob",
        "Builder",
        ["https://certs.example.com/course-1/2026/bob1.pdf"],
    )

    reissued_calls = []

    def generator(enrollment, cert):
        reissued_calls.append((cert.pk, enrollment.user.get_full_name(), cert.url))
        return cert.url

    settings.COMMUNITY_BASE = {
        "COURSEWORK_CERTIFICATE_GENERATOR": generator,
    }

    result = correct_profile_name_and_reissue(
        user=student_a,
        new_name="Alice Corrected",
        origin="self_service",
    )

    student_a.refresh_from_db()
    student_b.refresh_from_db()
    assert student_a.get_full_name() == "Alice Corrected"
    assert student_b.get_full_name() == "Bob Builder"

    assert result.old_name == "Alice Old"
    assert result.new_name == "Alice Corrected"
    assert result.succeeded_count == 2
    assert result.failed_count == 0
    assert len(reissued_calls) == 2
    assert {c[0] for c in reissued_calls} == {c.pk for c in certs_a}
    assert all(c[1] == "Alice Corrected" for c in reissued_calls)

    # URLs unchanged
    for cert in certs_a:
        old_url = cert.url
        cert.refresh_from_db()
        assert cert.url == old_url

    # Second student's certificates untouched
    assert certs_b[0].pk not in {c[0] for c in reissued_calls}

    audit = ProfileNameCorrectionAudit.objects.get(pk=result.audit.pk)
    assert audit.user == student_a
    assert audit.old_name == "Alice Old"
    assert audit.new_name == "Alice Corrected"
    assert audit.origin == "self_service"
    assert audit.status == ProfileNameCorrectionAudit.Status.COMPLETED
    assert len(audit.certificates_reissued) == 2


def test_partial_failure_is_recorded_and_retryable(settings):
    student, certs = _make_user_with_certs(
        "carol@example.com",
        "Carol",
        "Typo",
        [
            "https://certs.example.com/c1/2026/carol1.pdf",
            "https://certs.example.com/c2/2026/carol2.pdf",
        ],
    )

    fail_first = {"fail_id": certs[1].pk}

    def flaky_generator(enrollment, cert):
        if cert.pk == fail_first["fail_id"]:
            raise RuntimeError("Banner generator timeout")
        return cert.url

    settings.COMMUNITY_BASE = {
        "COURSEWORK_CERTIFICATE_GENERATOR": flaky_generator,
    }

    result = correct_profile_name_and_reissue(user=student, new_name="Carol Fixed")
    assert result.succeeded_count == 1
    assert result.failed_count == 1
    assert result.audit.status == ProfileNameCorrectionAudit.Status.PARTIAL_FAILURE
    assert len(result.audit.certificates_reissued) == 1

    failed_item = CertificateReissueItem.objects.get(
        user=student,
        status=CertificateReissueItem.Status.FAILED,
    )
    assert failed_item.certificate_id == certs[1].pk
    assert "Banner generator timeout" in failed_item.error
    assert failed_item.attempts == 1

    # Now fix the generator and retry
    fail_first["fail_id"] = None
    retry_result = retry_failed_reissues(user=student)
    assert retry_result is not None
    assert retry_result.succeeded_count == 1
    assert retry_result.failed_count == 0

    failed_item.refresh_from_db()
    assert failed_item.status == CertificateReissueItem.Status.SUCCEEDED
    assert failed_item.error == ""
    assert failed_item.attempts == 2

    result.audit.refresh_from_db()
    assert result.audit.status == ProfileNameCorrectionAudit.Status.COMPLETED
    assert len(result.audit.certificates_reissued) == 2


def test_empty_name_rejected_and_cross_user_retry_rejected(settings):
    student_a, certs_a = _make_user_with_certs(
        "dave@example.com",
        "Dave",
        "One",
        ["https://certs.example.com/c1/2026/dave1.pdf"],
    )
    student_b = User.objects.create_user(email="eve@example.com", first_name="Eve", last_name="Two")

    with pytest.raises(NameCorrectionError) as exc_info:
        correct_profile_name_and_reissue(user=student_a, new_name="   ")
    assert exc_info.value.code == "name_required"

    def failing_generator(enrollment, cert):
        raise RuntimeError("Downstream error")

    settings.COMMUNITY_BASE = {"COURSEWORK_CERTIFICATE_GENERATOR": failing_generator}
    correct_profile_name_and_reissue(user=student_a, new_name="Dave Updated")
    item_a = CertificateReissueItem.objects.get(user=student_a)

    # Student B cannot retry Student A's failed item
    with pytest.raises(NameCorrectionError) as retry_exc:
        retry_failed_reissues(user=student_b, item_id=item_a.pk)
    assert retry_exc.value.code == "not_found"


def test_invalidate_cloudfront_paths_batches_and_normalizes():
    cf = MagicMock()
    ok = invalidate_cloudfront_paths(
        "EDIST123",
        [
            url_path_for_invalidation("https://certificate.datatalks.club/ml/2026/abc.pdf"),
            "ml/2026/abc.png",
        ],
        client=cf,
    )
    assert ok is True
    cf.create_invalidation.assert_called_once()
    kwargs = cf.create_invalidation.call_args.kwargs
    assert kwargs["DistributionId"] == "EDIST123"
    assert kwargs["InvalidationBatch"]["Paths"]["Items"] == [
        "/ml/2026/abc.pdf",
        "/ml/2026/abc.png",
    ]


def test_self_service_views_get_post_and_retry(client, settings):
    student, certs = _make_user_with_certs(
        "frank@example.com",
        "Frank",
        "Initial",
        ["https://certs.example.com/c1/2026/frank1.pdf"],
    )
    should_fail = {"flag": True}

    def generator(enrollment, cert):
        if should_fail["flag"]:
            raise RuntimeError("S3 unavailable")
        return cert.url

    settings.COMMUNITY_BASE = {"COURSEWORK_CERTIFICATE_GENERATOR": generator}

    # Anonymous redirected
    url = reverse("coursework_name_correction")
    assert client.get(url).status_code == 302

    client.force_login(student)
    get_resp = client.get(url)
    assert get_resp.status_code == 200
    assert b"Frank Initial" in get_resp.content
    assert b"frank1.pdf" in get_resp.content

    # Missing confirm rejected
    bad_resp = client.post(url, {"profile_name": "Frank Fixed"})
    assert bad_resp.status_code == 400

    # Confirmed POST updates name, records failure
    post_resp = client.post(url, {"profile_name": "Frank Fixed", "confirm": "1"})
    assert post_resp.status_code == 302
    student.refresh_from_db()
    assert student.get_full_name() == "Frank Fixed"

    get_after_fail = client.get(url)
    assert b"S3 unavailable" in get_after_fail.content
    assert b"Retry" in get_after_fail.content

    # Retry succeeds
    should_fail["flag"] = False
    retry_resp = client.post(reverse("coursework_name_correction_retry"))
    assert retry_resp.status_code == 302
    assert not CertificateReissueItem.objects.filter(
        user=student, status=CertificateReissueItem.Status.FAILED
    ).exists()
