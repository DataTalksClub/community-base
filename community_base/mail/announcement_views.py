from __future__ import annotations

from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache

from community_base.kernel.decorators import staff_required
from community_base.mail.announcements import (
    AnnouncementError,
    preview_announcement,
    queue_service_announcement,
    resolve_announcement_audience,
    save_announcement_draft,
)
from community_base.mail.models import ServiceAnnouncement
from community_base.mail.studio import masked_email


def _history_for_scope(scope_type: str, scope_id: str):
    return list(
        ServiceAnnouncement.objects.filter(scope_type=scope_type, scope_id=str(scope_id)).order_by(
            "-created_at"
        )[:20]
    )


@never_cache
@staff_required
def announcement_list(request):
    scope_type = (request.GET.get("scope_type") or "").strip()
    status = (request.GET.get("status") or "").strip()
    rows = ServiceAnnouncement.objects.all()
    if scope_type:
        rows = rows.filter(scope_type=scope_type)
    if status in ServiceAnnouncement.Status.values:
        rows = rows.filter(status=status)
    return render(
        request,
        "community_base/mail/announcements/list.html",
        {
            "announcements": list(rows[:100]),
            "selected_scope_type": scope_type,
            "selected_status": status,
            "statuses": ServiceAnnouncement.Status.choices,
        },
    )


@never_cache
@staff_required
def announcement_compose(request, scope_type: str, scope_id: str):
    draft_id = (request.GET.get("draft") or request.POST.get("draft_id") or "").strip()
    draft = None
    if draft_id:
        draft = get_object_or_404(
            ServiceAnnouncement,
            pk=draft_id,
            scope_type=scope_type,
            scope_id=str(scope_id),
        )

    requested_mode = (
        request.POST.get("audience_mode")
        or request.GET.get("audience")
        or (draft.audience_mode if draft else "")
        or None
    )

    try:
        resolved = resolve_announcement_audience(scope_type, str(scope_id), requested_mode)
    except (AnnouncementError, ImproperlyConfigured) as error:
        return render(
            request,
            "community_base/mail/announcements/compose.html",
            {
                "adapter_error": str(error),
                "scope_type": scope_type,
                "scope_id": str(scope_id),
                "history": _history_for_scope(scope_type, str(scope_id)),
            },
            status=400,
        )

    subject = (
        request.POST.get("subject")
        if request.method == "POST"
        else (draft.subject if draft else "")
    ) or ""
    body = (
        request.POST.get("body") if request.method == "POST" else (draft.body if draft else "")
    ) or ""
    errors: list[str] = []
    preview = None

    if request.method == "POST":
        action = (request.POST.get("action") or "preview").strip()
        try:
            if action == "draft":
                saved = save_announcement_draft(
                    scope_type=resolved.scope_type,
                    scope_id=resolved.scope_id,
                    scope_label=resolved.scope_label,
                    audience_mode=resolved.audience_mode,
                    subject=subject,
                    body=body,
                    author=request.user,
                    announcement=draft,
                )
                messages.success(request, "Announcement draft saved.")
                return redirect(
                    "community_base_mail_announcement_detail",
                    announcement_id=saved.pk,
                )
            if action == "send":
                saved = save_announcement_draft(
                    scope_type=resolved.scope_type,
                    scope_id=resolved.scope_id,
                    scope_label=resolved.scope_label,
                    audience_mode=resolved.audience_mode,
                    subject=subject,
                    body=body,
                    author=request.user,
                    announcement=draft,
                )
                queued_row, queued = queue_service_announcement(saved.pk)
                if queued:
                    messages.success(
                        request,
                        f"Announcement queued for {queued_row.recipient_count} recipients.",
                    )
                else:
                    messages.info(request, "Announcement was already queued.")
                return redirect(
                    "community_base_mail_announcement_detail",
                    announcement_id=queued_row.pk,
                )
            preview = preview_announcement(
                scope_type=resolved.scope_type,
                scope_id=resolved.scope_id,
                audience_mode=resolved.audience_mode,
                subject=subject,
                body=body,
            )
        except AnnouncementError as error:
            errors.append(str(error))

    return render(
        request,
        "community_base/mail/announcements/compose.html",
        {
            "resolved": resolved,
            "draft": draft,
            "subject": subject,
            "body": body,
            "errors": errors,
            "preview": preview,
            "history": _history_for_scope(resolved.scope_type, resolved.scope_id),
        },
    )


@never_cache
@staff_required
def announcement_detail(request, announcement_id):
    announcement = get_object_or_404(ServiceAnnouncement, pk=announcement_id)
    if request.method == "POST" and request.POST.get("action") == "send":
        try:
            announcement, queued = queue_service_announcement(announcement.pk)
            if queued:
                messages.success(
                    request,
                    f"Announcement queued for {announcement.recipient_count} recipients.",
                )
            else:
                messages.info(request, "Announcement was already queued.")
        except (AnnouncementError, ImproperlyConfigured) as error:
            messages.error(request, str(error))
        return redirect(
            "community_base_mail_announcement_detail",
            announcement_id=announcement.pk,
        )

    recipient_rows = [
        {
            "masked_email": masked_email(item.recipient_email),
            "status": item.status,
            "status_display": item.get_status_display(),
            "reason_code": item.reason_code,
        }
        for item in announcement.recipients.order_by("created_at", "id")[:200]
    ]
    return render(
        request,
        "community_base/mail/announcements/detail.html",
        {
            "announcement": announcement,
            "recipient_rows": recipient_rows,
        },
    )
