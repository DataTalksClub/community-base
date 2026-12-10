"""Schedule dated coursework transitions and their independent, durable follow-up jobs."""

import logging
from datetime import UTC
from enum import StrEnum
from importlib import import_module

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone
from django.utils.module_loading import import_string

from community_base.coursework.automation import get_automation_policy
from community_base.coursework.deadline_policy import (
    DEADLINE_GRACE,
)
from community_base.coursework.deadline_policy import (
    deadline_is_due as deadline_is_due,
)
from community_base.coursework.deadline_policy import (
    effective_deadline as effective_deadline,
)
from community_base.coursework.deadline_policy import (
    get_deadline_start_at as get_deadline_start_at,
)
from community_base.coursework.deadline_policy import (
    review_deadline_after_assignment as review_deadline_after_assignment,
)
from community_base.jobs import dispatch_after_commit, register_handler, schedule
from community_base.kernel.conf import get
from community_base.kernel.redaction import redact

logger = logging.getLogger(__name__)

SWEEP_HANDLER = "coursework.close_due_deadlines"
ACTION_HANDLER = "coursework.deadline_action"


class DeadlineStage(StrEnum):
    HOMEWORK = "homework"
    PROJECT_SUBMISSION = "project_submission"
    PROJECT_REVIEW = "project_review"


class DeadlineAction(StrEnum):
    HOMEWORK_RESULTS = "homework_results"
    PEER_ASSIGNMENTS = "peer_assignments"
    PROJECT_RESULTS = "project_results"
    ISSUE_CERTIFICATES = "issue_certificates"
    CERTIFICATE_NOTICES = "certificate_notices"


FOLLOW_UP = {
    DeadlineStage.HOMEWORK: (DeadlineAction.HOMEWORK_RESULTS,),
    DeadlineStage.PROJECT_SUBMISSION: (DeadlineAction.PEER_ASSIGNMENTS,),
    DeadlineStage.PROJECT_REVIEW: (
        DeadlineAction.PROJECT_RESULTS,
        DeadlineAction.ISSUE_CERTIFICATES,
    ),
}


def load_coursework_backend(setting, methods):
    configured = get(setting)
    if configured is None:
        return None
    if isinstance(configured, str):
        try:
            configured = import_module(configured)
        except ModuleNotFoundError as error:
            if error.name != configured:
                raise
            configured = import_string(configured)
    if isinstance(configured, type):
        configured = configured()
    for method in methods:
        if not callable(getattr(configured, method, None)):
            raise ImproperlyConfigured(f"{setting} must provide {method}().")
    return configured


def _get_backend():
    backend = load_coursework_backend(
        "COURSEWORK_DEADLINE_BACKEND", ("candidates", "transition", "run_action")
    )
    if backend is not None:
        return backend
    from community_base.coursework.deadline_backend import SharedDeadlineBackend

    return SharedDeadlineBackend()


def _dispatch_action(action: DeadlineAction, target_id: int) -> None:
    dispatch_after_commit(
        ACTION_HANDLER,
        f"coursework.deadline:{action}:{target_id}",
        {"action": str(action), "target_id": target_id},
    )


def queue_deadline_followups(stage: DeadlineStage, target_id: int) -> None:
    """Persist the stage's usual follow-ups inside the successful state change transaction."""
    for action in FOLLOW_UP[stage]:
        _dispatch_action(action, target_id)


def close_due_deadlines(*, now=None) -> dict[str, int]:
    """Close each due item once. Persist follow-up intents in the same transaction."""
    closed = dict.fromkeys(DeadlineStage, 0)
    earliest = get_deadline_start_at()
    if earliest is None or not get_automation_policy().enabled:
        return closed

    now = (now or timezone.now()).astimezone(UTC)
    cutoff = now - DEADLINE_GRACE
    if cutoff < earliest:
        return closed

    backend = _get_backend()
    failures = 0
    for stage in DeadlineStage:
        for target_id in backend.candidates(stage, earliest, cutoff):
            try:
                with transaction.atomic():
                    changed = backend.transition(stage, target_id, now)
                    if changed:
                        queue_deadline_followups(stage, target_id)
                closed[stage] += int(changed)
            except Exception as error:
                failures += 1
                logger.error(
                    "Coursework deadline transition failed: %s %s (%s: %s)",
                    stage,
                    target_id,
                    type(error).__name__,
                    redact(str(error)),
                )
    if failures:
        raise RuntimeError(f"{failures} coursework deadline transitions failed.")
    return closed


@register_handler(SWEEP_HANDLER)
def run_deadline_sweep(context, payload):
    return close_due_deadlines()


@register_handler(ACTION_HANDLER)
def run_deadline_action(context, payload):
    if not get_automation_policy().enabled:
        raise RuntimeError("Coursework automation is paused.")
    action = DeadlineAction(payload["action"])
    target_id = payload["target_id"]
    result = _get_backend().run_action(action, target_id)
    if action == DeadlineAction.ISSUE_CERTIFICATES and result is not False:
        with transaction.atomic():
            _dispatch_action(DeadlineAction.CERTIFICATE_NOTICES, target_id)


schedule(SWEEP_HANDLER, "*/5 * * * *", {})
