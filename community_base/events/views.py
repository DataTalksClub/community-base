import json

from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.cache import patch_vary_headers
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from community_base.events.anonymous_registration import (
    cancel_anonymous_registration,
    confirm_anonymous_registration,
    request_anonymous_registration,
)
from community_base.events.feedback import submit_feedback
from community_base.events.forms import AnonymousEventRegistrationForm, EventFeedbackForm
from community_base.events.integrations.calendar import generate_ics
from community_base.events.models import VISIBILITY_HIDDEN, Event, EventRegistration, EventSeries
from community_base.events.registration import (
    cancel_series_registration,
    register_for_event,
    register_for_series,
    unregister_from_event,
)
from community_base.events.routing import event_series_url, event_url
from community_base.events.services import (
    can_register_for_event,
    get_public_series,
    series_public_context,
)
from community_base.events.tokens import RegistrationTokenError
from community_base.kernel.conf import get
from community_base.kernel.responses import no_store

PUBLIC_STATUSES = ("upcoming", "completed")
# A cancelled event keeps its own detail page so guests with the link see the
# cancellation instead of a 404; it disappears from listings, which stay on
# PUBLIC_STATUSES.
DETAIL_STATUSES = (*PUBLIC_STATUSES, "cancelled")


def _private(response):
    no_store(response)
    response["Referrer-Policy"] = "no-referrer"
    patch_vary_headers(response, ("Cookie",))
    return response


def _lookup_event(*, slug, public_id=None):
    events = Event.objects.filter(status__in=DETAIL_STATUSES).select_related("event_series")
    if public_id is not None:
        return get_object_or_404(events, public_id=public_id)
    event = events.filter(slug=slug).order_by("-start_datetime", "-pk").first()
    if event is None:
        raise Http404
    return event


def _event_and_redirect(*, slug, public_id=None):
    event = _lookup_event(slug=slug, public_id=public_id)
    canonical = event_url(event)
    if slug != event.slug or canonical.rstrip("/") != _request_path(public_id, slug):
        return event, redirect(canonical, permanent=True)
    return event, None


def _request_path(public_id, slug):
    if public_id is None:
        return f"/events/{slug}"
    return f"/events/{public_id}/{slug}"


def _registration_for_user(event, user):
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    return EventRegistration.objects.filter(event=event, user=user).first()


def _event_schema(event):
    data = {
        "@context": "https://schema.org",
        "@type": "Event",
        "name": event.title,
        "eventStatus": (
            "https://schema.org/EventCancelled"
            if event.status == "cancelled"
            else "https://schema.org/EventScheduled"
        ),
        "startDate": event.start_datetime.isoformat(),
        "endDate": event.effective_end_datetime.isoformat(),
    }
    site_url = get("SITE_URL")
    if site_url:
        try:
            data["url"] = f"{str(site_url).rstrip('/')}{event_url(event)}"
        except ImproperlyConfigured:
            pass
    # Keep the JSON valid while preventing a </script> breakout from user data.
    return json.dumps(data).replace("</", "<\\/")


@require_GET
def event_list(request):
    events = (
        Event.objects.filter(status__in=PUBLIC_STATUSES)
        .exclude(event_series__visibility=VISIBILITY_HIDDEN)
        .prefetch_related("event_host_links__host")
    )
    upcoming = sorted(
        (event for event in events if event.is_upcoming), key=lambda item: item.start_datetime
    )
    past = [event for event in events if event.is_past]
    response = render(
        request,
        "events/event_list.html",
        {"upcoming_events": upcoming, "past_events": past, "event_url": event_url},
    )
    return response


@require_GET
def event_detail(request, slug, public_id=None):
    event, canonical_redirect = _event_and_redirect(slug=slug, public_id=public_id)
    if canonical_redirect is not None:
        return canonical_redirect
    registration = _registration_for_user(event, request.user)
    feedback = getattr(registration, "feedback", None) if registration else None
    response = render(
        request,
        "events/event_detail.html",
        {
            "event": event,
            "registration": registration,
            "can_register": can_register_for_event(request.user, event),
            "anonymous_form": AnonymousEventRegistrationForm(),
            "feedback": feedback,
            "event_schema": _event_schema(event),
            "feedback_form": EventFeedbackForm(
                initial={
                    "rating": getattr(feedback, "rating", None),
                    "comment": getattr(feedback, "comment", ""),
                    "would_change": getattr(feedback, "would_change", ""),
                }
            ),
        },
    )
    return _private(response) if request.user.is_authenticated else response


@require_POST
def event_register(request, slug, public_id=None):
    event = _lookup_event(slug=slug, public_id=public_id)
    if request.user.is_authenticated:
        try:
            _registration, changed = register_for_event(event, request.user)
        except (PermissionDenied, ValidationError) as error:
            messages.error(request, str(error))
        else:
            messages.success(
                request, "You are registered." if changed else "You are registered already."
            )
        return redirect(event_url(event))

    form = AnonymousEventRegistrationForm(request.POST)
    if form.is_valid():
        try:
            result = request_anonymous_registration(
                event,
                form.cleaned_data["email"],
                display_name=form.cleaned_data["display_name"],
                privacy_notice_version=get("EVENT_PRIVACY_NOTICE_VERSION"),
                newsletter_consent=form.cleaned_data["newsletter_consent"],
                newsletter_consent_version=get("EVENT_NEWSLETTER_CONSENT_VERSION"),
                newsletter_consent_source="event-registration",
            )
        except ValidationError as error:
            form.add_error(None, error)
        else:
            message = (
                "Check your email to confirm your registration."
                if result.delivery is not None
                else "This email is registered already."
            )
            return _private(
                render(
                    request,
                    "events/registration_result.html",
                    {"event": event, "success": True, "message": message},
                )
            )
    return _private(
        render(
            request,
            "events/event_detail.html",
            {
                "event": event,
                "registration": None,
                "can_register": event.required_level == 0 and event.is_upcoming,
                "anonymous_form": form,
                "feedback": None,
                "feedback_form": EventFeedbackForm(),
            },
            status=400,
        )
    )


@require_POST
def event_unregister(request, slug, public_id=None):
    if not request.user.is_authenticated:
        raise PermissionDenied
    event = _lookup_event(slug=slug, public_id=public_id)
    try:
        _registration, changed = unregister_from_event(event, request.user)
    except ValidationError as error:
        messages.error(request, str(error))
    else:
        messages.success(
            request, "Registration cancelled." if changed else "No active registration found."
        )
    return redirect(event_url(event))


@require_GET
def registration_verify(request):
    try:
        registration, changed = confirm_anonymous_registration(request.GET.get("token", ""))
    except RegistrationTokenError as error:
        message = (
            "This verification link has expired."
            if error.code == "expired"
            else "This verification link is invalid."
        )
        return _private(
            render(
                request,
                "events/registration_result.html",
                {"success": False, "message": message},
                status=400,
            )
        )
    return _private(
        render(
            request,
            "events/registration_result.html",
            {
                "event": registration.event,
                "success": True,
                "message": (
                    "Your registration is confirmed."
                    if changed
                    else "Your registration was confirmed already."
                ),
            },
        )
    )


@require_http_methods(("GET", "POST"))
def registration_manage(request):
    token = request.GET.get("token") or request.POST.get("token", "")
    if request.method == "POST":
        try:
            registration, changed = cancel_anonymous_registration(token)
        except RegistrationTokenError:
            return _private(
                render(
                    request,
                    "events/registration_result.html",
                    {"success": False, "message": "This management link is invalid or expired."},
                    status=400,
                )
            )
        return _private(
            render(
                request,
                "events/registration_result.html",
                {
                    "event": registration.event,
                    "success": True,
                    "message": (
                        "Your registration is cancelled."
                        if changed
                        else "Your registration was cancelled already."
                    ),
                },
            )
        )
    return _private(render(request, "events/registration_manage.html", {"token": token}))


@require_POST
def event_feedback(request, slug, public_id=None):
    if not request.user.is_authenticated:
        raise PermissionDenied
    event = _lookup_event(slug=slug, public_id=public_id)
    registration = get_object_or_404(EventRegistration, event=event, user=request.user)
    form = EventFeedbackForm(request.POST)
    if form.is_valid():
        try:
            submit_feedback(registration, user=request.user, **form.cleaned_data)
        except (PermissionDenied, ValidationError) as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Feedback saved.")
            return redirect(event_url(event))
    return _private(
        render(
            request,
            "events/event_detail.html",
            {
                "event": event,
                "registration": registration,
                "can_register": False,
                "anonymous_form": AnonymousEventRegistrationForm(),
                "feedback": getattr(registration, "feedback", None),
                "feedback_form": form,
            },
            status=400,
        )
    )


@require_GET
def event_calendar(request, slug, public_id=None):
    event = _lookup_event(slug=slug, public_id=public_id)
    attendee_email = request.user.email if request.user.is_authenticated else None
    method = "CANCEL" if event.status == "cancelled" else "REQUEST"
    response = HttpResponse(
        generate_ics(event, method=method, audience="attendee", attendee_email=attendee_email),
        content_type="text/calendar; charset=utf-8",
    )
    response["Content-Disposition"] = f'attachment; filename="{event.slug}.ics"'
    return _private(response) if request.user.is_authenticated else response


@require_GET
def event_series_redirect(request, series_id):
    series = get_object_or_404(EventSeries, pk=series_id)
    return redirect(event_series_url(series), permanent=True)


@require_GET
def event_series_detail(request, series_id, slug):
    series = get_object_or_404(EventSeries, pk=series_id)
    if slug != series.slug:
        return redirect(event_series_url(series), permanent=True)
    visible = get_public_series(series, user=request.user)
    if visible is None:
        raise Http404("Event series is not publicly visible.")
    context = series_public_context(visible, user=request.user)
    context["event_url"] = event_url
    response = render(request, "events/event_series.html", context)
    return _private(response) if (request.user.is_authenticated or visible.is_hidden) else response


def _public_series_or_404(request, series_id):
    series = get_object_or_404(EventSeries, pk=series_id)
    visible = get_public_series(series, user=request.user)
    if visible is None:
        raise Http404("Event series is not publicly visible.")
    return visible


@require_POST
def event_series_register(request, series_id, slug):
    if not request.user.is_authenticated:
        raise PermissionDenied
    visible = _public_series_or_404(request, series_id)
    _standing, created, summary = register_for_series(visible, request.user)
    if not created:
        # A repeated request: what the member decided since still stands.
        messages.info(request, "You are registered for all sessions already.")
    elif summary.registered:
        noun = "session" if summary.registered == 1 else "sessions"
        messages.success(
            request,
            f"You are registered for all sessions: {summary.registered} upcoming {noun}, "
            "and every new session as it is added.",
        )
    else:
        messages.success(
            request,
            "You are registered for all sessions. Each new session is added to your "
            "registration automatically.",
        )
    return redirect(event_series_url(visible))


@require_POST
def event_series_cancel(request, series_id, slug):
    """End the member's standing registration for the series."""
    if not request.user.is_authenticated:
        raise PermissionDenied
    visible = _public_series_or_404(request, series_id)
    result = cancel_series_registration(visible, request.user)
    if not result.registered:
        messages.info(request, "You are not registered for this series.")
    elif result.cancelled:
        noun = "session" if result.cancelled == 1 else "sessions"
        messages.success(
            request,
            f"Your series registration is cancelled, with your {result.cancelled} upcoming {noun}.",
        )
    else:
        messages.success(request, "Your series registration is cancelled.")
    return redirect(event_series_url(visible))
