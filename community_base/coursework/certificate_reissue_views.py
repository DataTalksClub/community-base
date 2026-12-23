"""Views for self-service profile name correction and certificate reissue."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods, require_POST

from community_base.coursework.certificate_reissue import (
    NameCorrectionError,
    build_reissue_context,
    correct_profile_name_and_reissue,
    retry_failed_reissues,
)


@login_required
@require_http_methods(["GET", "POST"])
def name_correction_view(request):
    """Edit the signed-in student's profile name and reissue all their certificates."""

    error_message = ""
    submitted_name = None

    if request.method == "POST":
        submitted_name = (request.POST.get("profile_name") or "").strip()
        confirmed = request.POST.get("confirm") in {"1", "true", "on", "yes"}
        if not confirmed:
            error_message = (
                "Please confirm that you want to update your profile name and "
                "reissue your certificates."
            )
        else:
            try:
                result = correct_profile_name_and_reissue(
                    user=request.user,
                    new_name=submitted_name,
                    origin="self_service",
                )
            except NameCorrectionError as exc:
                error_message = exc.message
            else:
                if result.failed_count > 0:
                    messages.warning(
                        request,
                        f"Your profile name was updated to {result.new_name}. "
                        f"{result.succeeded_count} certificate(s) reissued, "
                        f"{result.failed_count} failed and can be retried below.",
                    )
                elif result.succeeded_count > 0:
                    messages.success(
                        request,
                        f"Your profile name was updated to {result.new_name} and "
                        f"{result.succeeded_count} certificate(s) were reissued.",
                    )
                else:
                    messages.success(
                        request,
                        f"Your profile name was updated to {result.new_name}.",
                    )
                return redirect("coursework_name_correction")

    context = build_reissue_context(request.user)
    context.update(
        {
            "error_message": error_message,
            "form_profile_name": (
                submitted_name if submitted_name is not None else context["current_profile_name"]
            ),
        }
    )
    status_code = 400 if error_message else 200
    return render(
        request,
        "community_base/coursework/name_correction.html",
        context,
        status=status_code,
    )


@login_required
@require_POST
def retry_certificate_reissue_view(request):
    """Retry failed certificate reissues for the signed-in student only."""

    item_id = (request.POST.get("item_id") or "").strip() or None
    try:
        result = retry_failed_reissues(user=request.user, item_id=item_id)
    except NameCorrectionError as exc:
        messages.error(request, exc.message)
        return redirect("coursework_name_correction")

    if result is None:
        messages.info(request, "There are no failed certificate reissues to retry.")
    elif result.failed_count > 0:
        messages.warning(
            request,
            f"Retried certificate reissue: {result.succeeded_count} succeeded, "
            f"{result.failed_count} still failing.",
        )
    else:
        messages.success(
            request,
            f"All {result.succeeded_count} certificate(s) have been reissued.",
        )
    return redirect("coursework_name_correction")
