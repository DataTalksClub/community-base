"""Self-service profile name correction and certificate reissue.

Design contract:
- One name only: the student's profile name. There is no separate certificate-name field.
- Editing and confirming the profile name updates the profile name and reissues every
  certificate already issued to that student from the same issuance record, replacing the
  artifact at the SAME URL and invalidating CloudFront for that URL.
- Every correction writes a ``ProfileNameCorrectionAudit`` record and per-certificate
  ``CertificateReissueItem`` records so failures on individual certificates are recorded,
  surfaced clearly, and retryable without affecting other certificates or other students.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone

from community_base.coursework.models import CertificateReissueItem, ProfileNameCorrectionAudit
from community_base.curriculum.models import Certificate
from community_base.kernel.conf import get
from community_base.kernel.hooks import configured_callable
from community_base.kernel.redaction import redact

logger = logging.getLogger(__name__)

INVALIDATION_BATCH = 3000
MAX_PROFILE_NAME_LENGTH = 255
DEFAULT_ORIGIN = "self_service"


class NameCorrectionError(Exception):
    """Domain error raised when a profile name correction cannot proceed."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class CertificateReissueBackend(Protocol):
    """Site-owned adapter for reading/updating profile name and reissuing certificates."""

    def get_profile_name(self, user: Any) -> str:
        """Return the student's current profile name."""

    def set_profile_name(self, user: Any, new_name: str) -> None:
        """Persist ``new_name`` as the student's single profile name."""

    def list_user_certificates(self, user: Any) -> Sequence[Certificate]:
        """Return ``cb_curriculum.Certificate`` records owned by ``user``."""

    def reissue_certificate(self, certificate: Certificate, *, new_name: str) -> str:
        """Regenerate and publish the certificate at its existing URL; return that URL."""


class DefaultCertificateReissueBackend:
    """Default backend using ``User`` name and ``COURSEWORK_CERTIFICATE_GENERATOR``."""

    def get_profile_name(self, user: Any) -> str:
        full_name = ""
        if hasattr(user, "get_full_name"):
            full_name = (user.get_full_name() or "").strip()
        if full_name:
            return full_name
        return (getattr(user, "email", "") or "").strip()

    def set_profile_name(self, user: Any, new_name: str) -> None:
        parts = new_name.strip().split(None, 1)
        user.first_name = parts[0] if parts else ""
        user.last_name = parts[1] if len(parts) > 1 else ""
        user.save(update_fields=["first_name", "last_name"])

    def list_user_certificates(self, user: Any) -> Sequence[Certificate]:
        return list(
            Certificate.objects.filter(enrollment__user=user)
            .exclude(url="")
            .select_related("enrollment__cohort__course", "enrollment__user")
            .order_by("issued_at", "pk")
        )

    def reissue_certificate(self, certificate: Certificate, *, new_name: str) -> str:
        from community_base.coursework.integrations import generate_certificate_artifact

        del new_name
        return generate_certificate_artifact(certificate.enrollment, certificate)


def resolve_reissue_backend(
    backend: CertificateReissueBackend | None = None,
) -> CertificateReissueBackend:
    """Resolve the configured ``COURSEWORK_CERTIFICATE_REISSUE_BACKEND`` or default."""

    if backend is not None:
        return backend
    configured = get("COURSEWORK_CERTIFICATE_REISSUE_BACKEND")
    if not configured:
        return DefaultCertificateReissueBackend()
    if isinstance(configured, str):
        obj = configured_callable("COURSEWORK_CERTIFICATE_REISSUE_BACKEND")
        if isinstance(obj, type) or (callable(obj) and not hasattr(obj, "reissue_certificate")):
            obj = obj()
        if not hasattr(obj, "reissue_certificate"):
            raise ImproperlyConfigured(
                "COURSEWORK_CERTIFICATE_REISSUE_BACKEND must resolve to a backend "
                "instance or factory."
            )
        return obj
    if isinstance(configured, type) or (
        callable(configured) and not hasattr(configured, "reissue_certificate")
    ):
        return configured()
    return configured


def invalidate_cloudfront_paths(
    distribution_id: str,
    paths: Sequence[str],
    *,
    client: Any = None,
    aws_access_key_id: str = "",
    aws_secret_access_key: str = "",
    aws_region: str = "",
) -> bool:
    """Invalidate CloudFront paths for reissued certificates.

    Returns True when at least one invalidation batch was submitted, False when
    ``distribution_id`` or ``paths`` is empty or invalidation fails (logged).
    """

    dist_id = (distribution_id or "").strip()
    normalized = [
        p if p.startswith("/") else f"/{p}"
        for p in paths
        if isinstance(p, str) and p.strip()
    ]
    if not dist_id or not normalized:
        return False
    try:
        if client is None:
            import boto3  # type: ignore[import-untyped]

            kwargs: dict[str, Any] = {}
            if aws_region:
                kwargs["region_name"] = aws_region
            if aws_access_key_id and aws_secret_access_key:
                kwargs["aws_access_key_id"] = aws_access_key_id
                kwargs["aws_secret_access_key"] = aws_secret_access_key
            client = boto3.client("cloudfront", **kwargs)
        for start in range(0, len(normalized), INVALIDATION_BATCH):
            batch = normalized[start : start + INVALIDATION_BATCH]
            client.create_invalidation(
                DistributionId=dist_id,
                InvalidationBatch={
                    "Paths": {"Quantity": len(batch), "Items": batch},
                    "CallerReference": f"cert-reissue-{uuid.uuid4().hex}",
                },
            )
    except Exception:
        logger.exception(
            "CloudFront invalidation failed for distribution %s (%d paths)",
            dist_id,
            len(normalized),
        )
        return False
    return True


def url_path_for_invalidation(url: str) -> str:
    """Extract the URL path (with leading slash) for CloudFront invalidation."""

    path = urlsplit((url or "").strip()).path
    if not path:
        return ""
    return path if path.startswith("/") else f"/{path}"


@dataclass(frozen=True)
class NameCorrectionResult:
    audit: ProfileNameCorrectionAudit
    old_name: str
    new_name: str
    items: tuple[CertificateReissueItem, ...]
    succeeded_count: int
    failed_count: int

    @property
    def has_failures(self) -> bool:
        return self.failed_count > 0


def _validate_user(user: Any) -> None:
    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or getattr(user, "pk", None) is None
    ):
        raise NameCorrectionError("auth_required", "You must be signed in to update your name.")


def _validate_new_name(raw_name: Any) -> str:
    cleaned = str(raw_name or "").strip()
    if not cleaned:
        raise NameCorrectionError("name_required", "Please enter a non-empty name.")
    if len(cleaned) > MAX_PROFILE_NAME_LENGTH:
        raise NameCorrectionError(
            "name_too_long",
            f"Name must be at most {MAX_PROFILE_NAME_LENGTH} characters.",
        )
    return cleaned


def _recompute_audit_state(audit: ProfileNameCorrectionAudit) -> ProfileNameCorrectionAudit:
    items = list(
        CertificateReissueItem.objects.filter(audit=audit)
        .select_related("certificate")
        .order_by("created_at", "id")
    )
    if not items:
        audit.status = ProfileNameCorrectionAudit.Status.NO_CERTIFICATES
        audit.certificates_reissued = []
        audit.save(update_fields=["status", "certificates_reissued"])
        return audit

    succeeded = [item for item in items if item.status == CertificateReissueItem.Status.SUCCEEDED]
    failed = [item for item in items if item.status == CertificateReissueItem.Status.FAILED]
    if not failed and len(succeeded) == len(items):
        audit.status = ProfileNameCorrectionAudit.Status.COMPLETED
    elif succeeded and failed:
        audit.status = ProfileNameCorrectionAudit.Status.PARTIAL_FAILURE
    elif failed:
        audit.status = ProfileNameCorrectionAudit.Status.FAILED
    else:
        audit.status = ProfileNameCorrectionAudit.Status.PENDING

    audit.certificates_reissued = [
        {"certificate_id": str(item.certificate_id), "url": item.certificate.url}
        for item in succeeded
    ]
    audit.save(update_fields=["status", "certificates_reissued"])
    return audit


def _execute_reissue_items(
    items: Sequence[CertificateReissueItem],
    *,
    user: Any,
    new_name: str,
    resolved_backend: CertificateReissueBackend,
) -> tuple[list[CertificateReissueItem], int, int]:
    succeeded_count = 0
    failed_count = 0
    touched_audits: dict[Any, ProfileNameCorrectionAudit] = {}

    for item in items:
        if item.user_id != user.pk or item.certificate.enrollment.user_id != user.pk:
            raise NameCorrectionError(
                "forbidden",
                "You can only reissue your own certificates.",
            )
        now = timezone.now()
        try:
            reissued_url = resolved_backend.reissue_certificate(
                item.certificate,
                new_name=new_name,
            )
            if item.certificate.url and reissued_url and reissued_url != item.certificate.url:
                raise RuntimeError(
                    f"Reissue URL changed from {item.certificate.url} to {reissued_url}."
                )
            item.status = CertificateReissueItem.Status.SUCCEEDED
            item.error = ""
            item.attempts += 1
            item.last_attempted_at = now
            item.succeeded_at = now
            item.save(
                update_fields=[
                    "status",
                    "error",
                    "attempts",
                    "last_attempted_at",
                    "succeeded_at",
                    "updated_at",
                ]
            )
            succeeded_count += 1
        except Exception as exc:
            logger.exception(
                "Certificate reissue failed for certificate=%s user=%s",
                item.certificate_id,
                user.pk,
            )
            item.status = CertificateReissueItem.Status.FAILED
            item.error = redact(str(exc) or exc.__class__.__name__)[:1000]
            item.attempts += 1
            item.last_attempted_at = now
            item.save(
                update_fields=[
                    "status",
                    "error",
                    "attempts",
                    "last_attempted_at",
                    "updated_at",
                ]
            )
            failed_count += 1
        touched_audits[item.audit_id] = item.audit

    for audit in touched_audits.values():
        _recompute_audit_state(audit)

    return list(items), succeeded_count, failed_count


def correct_profile_name_and_reissue(
    *,
    user: Any,
    new_name: str,
    origin: str = DEFAULT_ORIGIN,
    backend: CertificateReissueBackend | None = None,
) -> NameCorrectionResult:
    """Update ``user``'s profile name, write an audit record, and reissue all their certificates."""

    _validate_user(user)
    cleaned_name = _validate_new_name(new_name)
    resolved_backend = resolve_reissue_backend(backend)

    with transaction.atomic():
        old_name = (resolved_backend.get_profile_name(user) or "").strip()
        resolved_backend.set_profile_name(user, cleaned_name)
        certificates = list(resolved_backend.list_user_certificates(user))
        for cert in certificates:
            if cert.enrollment.user_id != user.pk:
                raise NameCorrectionError(
                    "forbidden",
                    "You can only reissue your own certificates.",
                )

        audit = ProfileNameCorrectionAudit.objects.create(
            user=user,
            old_name=old_name,
            new_name=cleaned_name,
            origin=(origin or DEFAULT_ORIGIN).strip() or DEFAULT_ORIGIN,
            status=(
                ProfileNameCorrectionAudit.Status.PENDING
                if certificates
                else ProfileNameCorrectionAudit.Status.NO_CERTIFICATES
            ),
        )
        items = [
            CertificateReissueItem.objects.create(
                audit=audit,
                certificate=cert,
                user=user,
                status=CertificateReissueItem.Status.PENDING,
            )
            for cert in certificates
        ]

    if not items:
        return NameCorrectionResult(
            audit=audit,
            old_name=old_name,
            new_name=cleaned_name,
            items=(),
            succeeded_count=0,
            failed_count=0,
        )

    executed, succeeded_count, failed_count = _execute_reissue_items(
        items,
        user=user,
        new_name=cleaned_name,
        resolved_backend=resolved_backend,
    )
    audit.refresh_from_db()
    return NameCorrectionResult(
        audit=audit,
        old_name=old_name,
        new_name=cleaned_name,
        items=tuple(executed),
        succeeded_count=succeeded_count,
        failed_count=failed_count,
    )


def retry_failed_reissues(
    *,
    user: Any,
    item_id: Any = None,
    audit_id: Any = None,
    backend: CertificateReissueBackend | None = None,
) -> NameCorrectionResult | None:
    """Retry failed certificate reissues owned by ``user`` using their current profile name."""

    _validate_user(user)
    resolved_backend = resolve_reissue_backend(backend)
    current_name = _validate_new_name(resolved_backend.get_profile_name(user))

    qs = (
        CertificateReissueItem.objects.filter(
            user=user,
            certificate__enrollment__user=user,
            status=CertificateReissueItem.Status.FAILED,
        )
        .select_related(
            "audit",
            "certificate__enrollment__cohort__course",
            "certificate__enrollment__user",
        )
        .order_by("created_at", "id")
    )
    if item_id is not None:
        qs = qs.filter(pk=item_id)
    if audit_id is not None:
        qs = qs.filter(audit_id=audit_id)

    items = list(qs)
    if not items:
        if item_id is not None or audit_id is not None:
            raise NameCorrectionError(
                "not_found",
                "No failed certificate reissue was found for your account.",
            )
        return None

    executed, succeeded_count, failed_count = _execute_reissue_items(
        items,
        user=user,
        new_name=current_name,
        resolved_backend=resolved_backend,
    )
    latest_audit = executed[-1].audit
    latest_audit.refresh_from_db()
    return NameCorrectionResult(
        audit=latest_audit,
        old_name=latest_audit.old_name,
        new_name=current_name,
        items=tuple(executed),
        succeeded_count=succeeded_count,
        failed_count=failed_count,
    )


def build_reissue_context(
    user: Any,
    *,
    backend: CertificateReissueBackend | None = None,
) -> dict[str, Any]:
    """Return template context for the self-service name correction and reissue UI."""

    resolved_backend = resolve_reissue_backend(backend)
    current_name = (resolved_backend.get_profile_name(user) or "").strip()
    certificates = list(resolved_backend.list_user_certificates(user))
    failed_items = list(
        CertificateReissueItem.objects.filter(
            user=user,
            status=CertificateReissueItem.Status.FAILED,
        )
        .select_related("certificate__enrollment__cohort__course", "audit")
        .order_by("-created_at")
    )
    recent_audits = list(
        ProfileNameCorrectionAudit.objects.filter(user=user).order_by("-created_at")[:5]
    )
    return {
        "current_profile_name": current_name,
        "issued_certificates": certificates,
        "failed_reissue_items": failed_items,
        "recent_name_corrections": recent_audits,
    }
