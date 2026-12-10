"""Event-driven peer-review mail: assignment, pool-ready, review-received, window-expired.

Deadline mode sends ``review_assigned`` to each reviewer. Pooled mode sends only ``pool_ready``,
once per batch member, because every member of a pooled batch is also a reviewer: that one email
carries the member's direct review links (``COURSEWORK_REVIEW_URL_BUILDER``) and the batch due
date.

Distinct from ``reminders.py``, which scans for items approaching a deadline on a schedule.
These fire once, at the moment of the event, from the code that causes it (assignment,
submission, expiry) -- reused as plain function calls, not durable job handlers. Each wraps its
own ``mail.send()`` call in ``transaction.atomic()`` so it is safe to call from any context
(``mail.send`` requires an active transaction); nested inside an already-open transaction this is
just a savepoint.

Every purpose uses ``mail.send``'s own idempotency key, the same durable-outbox mechanism
``reminders.py`` already relies on -- no parallel send mechanism.
"""

import logging
from collections import defaultdict

from django.db import transaction

from community_base.coursework.hooks import hooks
from community_base.coursework.models import PeerReview, PeerReviewBatch, ProjectSubmission
from community_base.mail import send

logger = logging.getLogger(__name__)

REVIEW_ASSIGNED_PURPOSE = "coursework.review_assigned"
POOL_READY_PURPOSE = "coursework.pool_ready"
REVIEW_RECEIVED_PURPOSE = "coursework.review_received"
REVIEW_WINDOW_EXPIRED_PURPOSE = "coursework.review_window_expired"
PROJECT_RESULTS_PURPOSE = "coursework.project_results"


def _project_cohort(project):
    # Package projects own ``cohort``; a site project may name the same FK ``course``.
    return getattr(project, "cohort", None) or project.course


def _project_context(project) -> dict:
    cohort = _project_cohort(project)
    return {
        "course_slug": cohort.course.slug,
        "cohort_slug": cohort.slug,
        "project_slug": project.slug,
        "project_title": project.title,
    }


def _review_due_at(review: PeerReview):
    if getattr(review, "batch_id", None) is not None:
        return review.batch.due_at
    return review.submission_under_evaluation.project.peer_review_due_date


def send_review_assigned_notifications(
    reviews: list[PeerReview], *, raise_on_error: bool = False
) -> int:
    """One email per reviewer per assignment event, not one per review row.

    Duck-typed so a site that assigns reviews with its own models can call it too: a review needs
    ``id``, ``reviewer_id``, ``reviewer.student`` and ``submission_under_evaluation.project``; the
    project needs ``slug``, ``title``, ``peer_review_due_date`` and ``cohort`` (or ``course``).

    ``reviews`` is the full list a single event created (a deadline-mode
    ``assign_peer_reviews_for_project`` call, or one pooled batch) -- grouping here means a
    learner assigned several reviews at once gets one email listing the count, not a burst.
    """

    by_reviewer: dict[int, list[PeerReview]] = defaultdict(list)
    for review in reviews:
        by_reviewer[review.reviewer_id].append(review)

    sent = 0
    for reviewer_id, reviewer_reviews in by_reviewer.items():
        first = reviewer_reviews[0]
        reviewer_submission = first.reviewer
        recipient_email = (getattr(reviewer_submission.student, "email", "") or "").strip()
        if not recipient_email:
            continue
        project = first.submission_under_evaluation.project
        due_at = _review_due_at(first)
        # Deterministic across the group regardless of dict ordering: sorted by id.
        sorted_ids = sorted(review.id for review in reviewer_reviews)
        group_key = "-".join(str(review_id) for review_id in sorted_ids)
        # Broad catch: email delivery for one reviewer must not abort batch assignment or peers.
        try:
            with transaction.atomic():
                send(
                    REVIEW_ASSIGNED_PURPOSE,
                    recipient_email,
                    {
                        **_project_context(project),
                        "review_count": len(reviewer_reviews),
                        "due_date": due_at.isoformat() if due_at else None,
                        "review_list_url": _review_link(project, None),
                    },
                    f"{REVIEW_ASSIGNED_PURPOSE}:{reviewer_id}:{group_key}",
                    category="coursework",
                    user=reviewer_submission.student,
                )
            sent += 1
        except Exception:
            if raise_on_error:
                raise
            logger.exception(
                "Failed to send %s email for reviewer submission %s",
                REVIEW_ASSIGNED_PURPOSE,
                reviewer_id,
            )
    return sent


def _review_link(project, review) -> str | None:
    return hooks.review_url_builder(project=project, review=review)


def _batch_review_links(project, member_reviews: list[PeerReview]) -> list[dict]:
    links = []
    for number, review in enumerate(sorted(member_reviews, key=_review_sort_key), start=1):
        links.append(
            {"number": number, "review_id": review.id, "url": _review_link(project, review)}
        )
    return links


def _review_sort_key(review: PeerReview) -> int:
    return review.id


def send_pool_ready_notification(
    batch: PeerReviewBatch, submission: ProjectSubmission, reviews: list[PeerReview]
) -> None:
    """The one email a pooled batch member gets: the batch formed, review these peers by then.

    ``reviews`` is every review the batch created; the member's own are the ones where they are
    the reviewer. The email names how many reviews they owe, links each one directly, links the
    project's review page, and gives the batch due date.
    """

    project = batch.project
    member_reviews = []
    for review in reviews:
        if review.reviewer_id == submission.id:
            member_reviews.append(review)
    with transaction.atomic():
        send(
            POOL_READY_PURPOSE,
            submission.student.email,
            {
                **_project_context(project),
                "review_count": len(member_reviews),
                "reviews": _batch_review_links(project, member_reviews),
                "review_list_url": _review_link(project, None),
                "due_date": batch.due_at.isoformat(),
            },
            f"{POOL_READY_PURPOSE}:{submission.id}:{batch.id}",
            category="coursework",
            user=submission.student,
        )


def send_review_received_notification(review: PeerReview) -> None:
    submission = review.submission_under_evaluation
    project = submission.project
    with transaction.atomic():
        send(
            REVIEW_RECEIVED_PURPOSE,
            submission.student.email,
            {
                **_project_context(project),
            },
            f"{REVIEW_RECEIVED_PURPOSE}:{review.id}",
            category="coursework",
            user=submission.student,
        )


def send_review_expired_notification(review: PeerReview) -> None:
    reviewer_submission = review.reviewer
    project = reviewer_submission.project
    with transaction.atomic():
        send(
            REVIEW_WINDOW_EXPIRED_PURPOSE,
            reviewer_submission.student.email,
            {
                **_project_context(project),
            },
            f"{REVIEW_WINDOW_EXPIRED_PURPOSE}:{review.id}",
            category="coursework",
            user=reviewer_submission.student,
        )
