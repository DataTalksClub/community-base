from __future__ import annotations

from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache

from community_base.jobs.models import JobIntent
from community_base.kernel.decorators import staff_required
from community_base.mail.announcements import (
    AnnouncementError,
    preview_announcement,
    queue_service_announcement,
    recipient_delivery_status,
    resolve_announcement_audience,
    save_announcement_draft,
    summarize_announcements,
)
from community_base.mail.models import ServiceAnnouncement
from community_base.mail.studio import masked_email

# Status and counts on the row are a snapshot; the page shows what Relay reports now.
_ANNOUNCEMENTS = ServiceAnnouncement.objects.select_related("submission_job")


def _history_for_scope(scope_type: str, scope_id: str):
    return list(
        _ANNOUNCEMENTS.filter(scope_type=scope_type, scope_id=str(scope_id)).order_by(
            "-created_at"
        )[:20]
    )


def _queued_message(summary) -> str:
    message = f"Announcement queued for {summary.pending_count} recipients in one Relay batch."
    if summary.suppressed_count:
        message += f" {summary.suppressed_count} suppressed by recipient preferences."
    return message


def _submission(announcement, summary) -> dict:
    """How far the batch has got with Relay, for the delivery summary line."""
    job = announcement.submission_job
    dead = job is not None and job.status == JobIntent.Status.DEAD
    if announcement.queued_at is None:
        return {"state": "not_queued"}
    if announcement.relay_submitted_at is not None:
        return {"state": "accepted", "at": announcement.relay_submitted_at}
    if dead and summary.sent_count == 0:
        return {"state": "not_accepted", "code": job.last_error}
    if summary.pending_count == 0:
        return {"state": "nothing_submitted"}
    return {
        "state": "waiting",
        "attempts": job.attempts if job is not None else 0,
        "max_attempts": job.max_attempts if job is not None else 0,
    }


@never_cache
@staff_required
def announcement_list(request):
    scope_type = (request.GET.get("scope_type") or "").strip()
    status = (request.GET.get("status") or "").strip()
    rows = _ANNOUNCEMENTS.all()
    if scope_type:
        rows = rows.filter(scope_type=scope_type)
    announcements = list(rows)
    summaries = summarize_announcements(announcements)
    if status in ServiceAnnouncement.Status.values:
        # Filter on what Relay reports, not on the snapshot stored with the row.
        announcements = [
            announcement
            for announcement in announcements
            if summaries[announcement.pk].status == status
        ]
    return render(
        request,
        "community_base/mail/announcements/list.html",
        {
            "announcements": announcements[:100],
            "summaries": summaries,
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
        history = _history_for_scope(scope_type, str(scope_id))
        return render(
            request,
            "community_base/mail/announcements/compose.html",
            {
                "adapter_error": str(error),
                "scope_type": scope_type,
                "scope_id": str(scope_id),
                "history": history,
                "summaries": summarize_announcements(history),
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
                        _queued_message(summarize_announcements([queued_row])[queued_row.pk]),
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

    history = _history_for_scope(resolved.scope_type, resolved.scope_id)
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
            "history": history,
            "summaries": summarize_announcements(history),
        },
    )


@never_cache
@staff_required
def announcement_detail(request, announcement_id):
    announcement = get_object_or_404(_ANNOUNCEMENTS, pk=announcement_id)
    if request.method == "POST" and request.POST.get("action") == "send":
        try:
            announcement, queued = queue_service_announcement(announcement.pk)
            if queued:
                messages.success(
                    request,
                    _queued_message(summarize_announcements([announcement])[announcement.pk]),
                )
            else:
                messages.info(request, "Announcement was already queued.")
        except (AnnouncementError, ImproperlyConfigured) as error:
            messages.error(request, str(error))
        return redirect(
            "community_base_mail_announcement_detail",
            announcement_id=announcement.pk,
        )

    recipient_rows = []
    for item in announcement.recipients.select_related("delivery").order_by("created_at", "id")[
        :200
    ]:
        status, label, reason = recipient_delivery_status(item)
        recipient_rows.append(
            {
                "masked_email": masked_email(item.recipient_email),
                "status": status,
                "status_display": label,
                "reason_code": reason,
            }
        )
    summary = summarize_announcements([announcement])[announcement.pk]
    return render(
        request,
        "community_base/mail/announcements/detail.html",
        {
            "announcement": announcement,
            "recipient_rows": recipient_rows,
            "summary": summary,
            "submission": _submission(announcement, summary),
        },
    )
