"""Anonymous device endpoints plus the session approval surface.

Wire (RFC 8628-shaped, flat `{"error": code}` errors, all slashless):

- POST /api/auth/device -> start, anonymous
- POST /api/auth/device/token -> poll, anonymous, device_code is the credential
- GET /api/auth/device/pending?user_code= -> session facts for the review page
- POST /api/auth/device/approve -> session decision, admin only

Every error carries the RFC 6749 `error_description` (the same text as the
legacy `message` key); the shared CLI loop (`dtc_device_login`) shows it.

Grants are single use: the first approved poll mints and consumes the
grant; denied, expired, consumed and unknown grants are indistinguishable
on the poll wire (`expired_token`), except a denial is reported once as
`access_denied`.
"""

from __future__ import annotations

import ipaddress
import json
import time

from django.conf import settings as django_settings
from django.core.cache import cache
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from community_base.device_login import rate_limit
from community_base.device_login.codes import (
    format_user_code,
    generate_device_code,
    generate_user_code,
    is_valid_user_code,
    normalize_user_code,
    sanitize_label,
    sha256_hex,
)
from community_base.device_login.hooks import is_device_admin, mint_device_credential
from community_base.device_login.models import DeviceGrant, DeviceGrantStatus
from community_base.kernel.conf import get

ATTEMPT_BUDGET = 5

#: A poll that found its grant pending marks it in the cache for this long; the
#: polls inside the window answer ``authorization_pending`` without the database.
PENDING_TTL_SECONDS = 30
#: Written over the pending flag when the grant is approved or denied, so a poll
#: that read the grant as pending just before the decision cannot mark it again.
_DECIDED = "decided"


def _pending_key(device_code_hash: str) -> str:
    return f"device-pending:{device_code_hash}"


def _last_poll_key(device_code_hash: str) -> str:
    return f"device-pending:{device_code_hash}:last"


def _cached_pending_poll(device_code_hash: str, interval: int) -> JsonResponse | None:
    """Answer a poll for a grant known to be pending, with no database statement.

    ``None`` means "ask the database": no flag, a decided grant, a flag past
    the grant's expiry, or any cache error.  A pending CLI polls every
    ``interval`` seconds for minutes; before, each poll read the grant and
    saved ``last_poll_at`` on the primary.
    """

    pending_key, last_key = _pending_key(device_code_hash), _last_poll_key(device_code_hash)
    try:
        found = cache.get_many([pending_key, last_key])
    except Exception:
        return None
    expires_at = found.get(pending_key)
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return None
    now = time.time()
    if now >= expires_at:
        return None
    try:
        cache.set(last_key, now, PENDING_TTL_SECONDS + interval)
    except Exception:
        return None
    last = found.get(last_key)
    if isinstance(last, (int, float)) and now - last < max(interval - 1, 0):
        return _json_error("slow_down", "Polling too fast. Slow down.")
    return _json_error("authorization_pending", "Waiting for browser approval.")


def _remember_pending(grant: DeviceGrant, now) -> None:
    """Mark ``grant`` pending for the next polls (never over a decision)."""

    try:
        cache.add(
            _pending_key(grant.device_code_hash),
            grant.expires_at.timestamp(),
            PENDING_TTL_SECONDS,
        )
        cache.set(
            _last_poll_key(grant.device_code_hash),
            now.timestamp(),
            PENDING_TTL_SECONDS + int(get("DEVICE_LOGIN_POLL_INTERVAL")),
        )
    except Exception:
        pass


def _forget_pending_on_commit(grant: DeviceGrant) -> None:
    """From the decision on, every poll reads the grant from the database.

    The decided mark goes in at once and again when the transaction commits.
    A poll between the two reads the uncommitted grant as pending, answers
    ``authorization_pending`` (true until the commit) and cannot flag it again,
    because ``_remember_pending`` never overwrites a mark.  On a cache outage
    the flag lapses on its own within ``PENDING_TTL_SECONDS``.
    """

    device_code_hash = grant.device_code_hash

    def forget() -> None:
        try:
            cache.set(_pending_key(device_code_hash), _DECIDED, PENDING_TTL_SECONDS)
        except Exception:
            pass

    forget()
    transaction.on_commit(forget)


def _json_error(code: str, message: str, *, status: int = 400, headers=None) -> JsonResponse:
    response = JsonResponse(
        {"error": code, "error_description": message, "message": message}, status=status
    )
    for name, value in (headers or {}).items():
        response[name] = value
    return response


def _read_json_object(request) -> dict:
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _client_ip(request) -> str:
    return (request.META.get("REMOTE_ADDR") or "")[:64]


def is_same_network(ip_a: str | None, ip_b: str | None) -> bool | None:
    if not ip_a or not ip_b:
        return None
    try:
        a = ipaddress.ip_address(ip_a.strip())
        b = ipaddress.ip_address(ip_b.strip())
    except ValueError:
        return None
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    if isinstance(b, ipaddress.IPv6Address) and b.ipv4_mapped:
        b = b.ipv4_mapped
    if a.version != b.version:
        return False
    if a.version == 4:
        return a == b
    net_a = ipaddress.ip_network(f"{a}/64", strict=False)
    return b in net_a


def _consume(grant: DeviceGrant) -> None:
    grant.delete()


def _expired(grant: DeviceGrant | None) -> JsonResponse:
    if grant is not None:
        _consume(grant)
    return _json_error("expired_token", "The code expired. Run login again.")


def _verification_uris(request, compact: str) -> tuple[str, str]:
    base = request.build_absolute_uri(reverse("community_device_login_page"))
    return base, f"{base}?code={format_user_code(compact)}"


@csrf_exempt
@require_POST
def device_start(request):
    allowed, retry_after = rate_limit.check_budget(
        prefix="start",
        ip=_client_ip(request),
        limit=rate_limit.START_LIMIT,
        window=rate_limit.START_WINDOW_SECONDS,
    )
    if not allowed:
        return _json_error(
            "slow_down",
            "Too many login attempts. Wait and try again.",
            status=429,
            headers={"Retry-After": str(retry_after)},
        )
    payload = _read_json_object(request)
    label = sanitize_label(payload.get("label"))
    ttl = int(get("DEVICE_LOGIN_TTL_SECONDS"))
    interval = int(get("DEVICE_LOGIN_POLL_INTERVAL"))
    for _ in range(5):
        user_code = generate_user_code()
        compact = normalize_user_code(user_code)
        device_code = generate_device_code()
        if (
            DeviceGrant.objects.filter(device_code_hash=sha256_hex(device_code)).exists()
            or DeviceGrant.objects.filter(user_code_hash=sha256_hex(compact or "")).exists()
        ):
            continue
        DeviceGrant.objects.create(
            device_code_hash=sha256_hex(device_code),
            user_code_hash=sha256_hex(compact or ""),
            label=label,
            request_ip=_client_ip(request),
            expires_at=timezone.now() + timezone.timedelta(seconds=ttl),
        )
        verification_uri, verification_uri_complete = _verification_uris(request, compact or "")
        return JsonResponse(
            {
                "device_code": device_code,
                "user_code": user_code,
                "verification_uri": verification_uri,
                "verification_uri_complete": verification_uri_complete,
                "expires_in": ttl,
                "interval": interval,
            }
        )
    return _json_error("slow_down", "Too many login attempts. Wait and try again.", status=429)


@csrf_exempt
@require_POST
def device_token(request):
    allowed, retry_after = rate_limit.check_budget(
        prefix="poll",
        ip=_client_ip(request),
        limit=rate_limit.POLL_LIMIT,
        window=rate_limit.POLL_WINDOW_SECONDS,
    )
    if not allowed:
        return _json_error(
            "slow_down",
            "Polling too fast. Slow down.",
            status=429,
            headers={"Retry-After": str(retry_after)},
        )
    payload = _read_json_object(request)
    device_code = (payload.get("device_code") or "").strip()
    if not device_code:
        return _json_error("invalid_request", "A device_code is required.")
    device_code_hash = sha256_hex(device_code)
    interval = int(get("DEVICE_LOGIN_POLL_INTERVAL"))
    cached = _cached_pending_poll(device_code_hash, interval)
    if cached is not None:
        return cached
    grant = DeviceGrant.objects.filter(device_code_hash=device_code_hash).first()
    if grant is None:
        return _json_error("expired_token", "The code expired. Run login again.")
    if grant.is_expired:
        return _expired(grant)
    now = timezone.now()
    if grant.last_poll_at and (now - grant.last_poll_at).total_seconds() < max(interval - 1, 0):
        grant.last_poll_at = now
        grant.save(update_fields=["last_poll_at"])
        return _json_error("slow_down", "Polling too fast. Slow down.")
    grant.last_poll_at = now
    grant.save(update_fields=["last_poll_at"])
    if grant.status == DeviceGrantStatus.DENIED:
        _consume(grant)
        return _json_error("access_denied", "The login was denied in the browser.")
    if grant.status != DeviceGrantStatus.APPROVED:
        _remember_pending(grant, now)
        return _json_error("authorization_pending", "Waiting for browser approval.")
    with transaction.atomic():
        locked = DeviceGrant.objects.select_for_update().filter(pk=grant.pk).first()
        if locked is None or locked.status != DeviceGrantStatus.APPROVED or locked.is_expired:
            return _expired(locked)
        user = locked.approved_by
        if user is None or not is_device_admin(user):
            _consume(locked)
            return _json_error(
                "access_denied",
                "The approving account is no longer allowed to approve device logins.",
            )
        label = locked.label
        try:
            with transaction.atomic():
                credential = mint_device_credential(user=user, label=label, request=request)
        except ValueError as error:
            # Site minters refuse with a short, PII-free reason (for example
            # missing scopes). Report it instead of a bare 500.
            _consume(locked)
            return _json_error(
                "access_denied",
                f"The approving account cannot get a CLI credential: {error}",
            )
        _consume(locked)
    return JsonResponse(credential)


def _grant_for_user_code(value: str | None) -> DeviceGrant | None:
    compact = normalize_user_code(value)
    if compact is None:
        return None
    return DeviceGrant.objects.filter(user_code_hash=sha256_hex(compact)).first()


def _spend_attempt(grant: DeviceGrant) -> bool:
    """Count one lookup/decision. Returns False when the budget is spent."""
    grant.attempts += 1
    if grant.attempts > ATTEMPT_BUDGET:
        _consume(grant)
        _forget_pending_on_commit(grant)
        return False
    grant.save(update_fields=["attempts"])
    return True


def _require_session(request):
    if not request.user.is_authenticated:
        return _json_error("authentication_required", "Sign in to approve this device.", status=401)
    return None


@never_cache
def device_pending(request):
    session_error = _require_session(request)
    if session_error is not None:
        return session_error
    grant = _grant_for_user_code(request.GET.get("user_code") or request.GET.get("userCode"))
    if grant is None or grant.is_expired:
        return _json_error("invalid_code", "That code is not waiting for confirmation.", status=404)
    if not _spend_attempt(grant):
        return _json_error("invalid_code", "That code is not waiting for confirmation.", status=404)
    if grant.status != DeviceGrantStatus.PENDING:
        return _json_error("invalid_code", "That code is not waiting for confirmation.", status=404)
    return JsonResponse(
        {
            "label": grant.label,
            "request_ip": grant.request_ip,
            "created_at": grant.created_at.isoformat(),
            "expires_at": grant.expires_at.isoformat(),
            "server_now": timezone.now().isoformat(),
            "same_network": is_same_network(_client_ip(request), grant.request_ip),
        }
    )


@csrf_exempt
@require_POST
def device_approve(request):
    session_error = _require_session(request)
    if session_error is not None:
        return session_error
    payload = _read_json_object(request)
    raw_code = payload.get("user_code", payload.get("userCode", ""))
    grant = _grant_for_user_code(raw_code)
    if grant is None or grant.is_expired:
        return _json_error("invalid_code", "That code is not waiting for confirmation.", status=404)
    if not _spend_attempt(grant):
        return _json_error("invalid_code", "That code is not waiting for confirmation.", status=404)
    if grant.status != DeviceGrantStatus.PENDING:
        return _json_error("invalid_code", "That code is not waiting for confirmation.", status=404)
    if not is_device_admin(request.user):
        return JsonResponse(
            {
                "error": "admin_only",
                "error_description": "Only admins can approve a device login.",
                "message": "Only admins can approve a device login.",
            },
            status=403,
        )
    approve = payload.get("approve", True)
    grant.status = DeviceGrantStatus.APPROVED if approve else DeviceGrantStatus.DENIED
    grant.approved_by = request.user if approve else None
    grant.decided_at = timezone.now()
    grant.save(update_fields=["status", "approved_by", "decided_at"])
    _forget_pending_on_commit(grant)
    return JsonResponse({"status": "approved" if approve else "denied", "label": grant.label})


@never_cache
def device_page(request):
    if not request.user.is_authenticated:
        login_url = str(getattr(django_settings, "LOGIN_URL", "/accounts/login/"))
        return redirect(f"{login_url}?next={request.get_full_path()}")
    context = {
        "code": "",
        "facts": None,
        "error": "",
        "result": "",
        "is_admin": is_device_admin(request.user),
    }
    if request.method == "POST":
        action = request.POST.get("action", "lookup")
        code = request.POST.get("user_code", "")
        compact = normalize_user_code(code)
        context["code"] = format_user_code(compact) if compact else code
        if not is_valid_user_code(code):
            context["error"] = "Enter the 8-character code shown by the CLI."
            return render(request, "community_base/device_login/device.html", context)
        grant = _grant_for_user_code(code)
        if grant is None or grant.is_expired or grant.status != DeviceGrantStatus.PENDING:
            context["error"] = "That code is not waiting for confirmation."
            return render(request, "community_base/device_login/device.html", context)
        if action == "decide":
            if not is_device_admin(request.user):
                context["facts"] = _facts(grant, request)
                context["error"] = "Only admins can approve a device login."
                return render(request, "community_base/device_login/device.html", context)
            approve = request.POST.get("decision") == "approve"
            grant.status = DeviceGrantStatus.APPROVED if approve else DeviceGrantStatus.DENIED
            grant.approved_by = request.user if approve else None
            grant.decided_at = timezone.now()
            grant.save(update_fields=["status", "approved_by", "decided_at"])
            _forget_pending_on_commit(grant)
            context["result"] = "approved" if approve else "denied"
            return render(request, "community_base/device_login/device.html", context)
        context["facts"] = _facts(grant, request)
        return render(request, "community_base/device_login/device.html", context)
    code = request.GET.get("code", "")
    compact = normalize_user_code(code)
    context["code"] = format_user_code(compact) if compact else code
    if code:
        if not is_valid_user_code(code):
            context["error"] = "Enter the 8-character code shown by the CLI."
        else:
            grant = _grant_for_user_code(code)
            if grant is None or grant.is_expired or grant.status != DeviceGrantStatus.PENDING:
                context["error"] = "That code is not waiting for confirmation."
            else:
                context["facts"] = _facts(grant, request)
    return render(request, "community_base/device_login/device.html", context)


def _facts(grant: DeviceGrant, request=None) -> dict:
    client_ip = _client_ip(request) if request else ""
    return {
        "label": grant.label,
        "request_ip": grant.request_ip,
        "created_at": grant.created_at,
        "expires_at": grant.expires_at,
        "now": timezone.now(),
        "same_network": is_same_network(client_ip, grant.request_ip),
    }
