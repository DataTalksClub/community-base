from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.utils import timezone

from community_base.config import service
from community_base.coursework.automation import COURSEWORK_AUTOMATION_KEY
from community_base.coursework.deadlines import (
    ACTION_HANDLER,
    DeadlineAction,
    DeadlineStage,
    close_due_deadlines,
    effective_deadline,
    review_deadline_after_assignment,
    run_deadline_action,
)
from community_base.coursework.models import HomeworkState, PeerReview, ProjectState
from community_base.coursework.review import ReviewWindowClosedError, submit_peer_review
from community_base.coursework.submissions import submit_homework
from community_base.jobs.models import JobIntent
from tests.coursework.test_models import coursework_cohort, enrollment_for, homework
from tests.coursework.test_peer_review import make_criteria, make_submissions, submit_all_reviews
from tests.coursework.test_projects import make_project

pytestmark = pytest.mark.django_db


@pytest.fixture
def rollout(settings):
    now = timezone.now()
    start = now - timedelta(days=2)
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "COURSEWORK_DEADLINE_START_AT": lambda: start.isoformat(),
    }
    service.runtime.reset()
    yield now
    service.runtime.reset()


def scheduled_actions():
    return {
        (intent.payload["action"], intent.payload["target_id"])
        for intent in JobIntent.objects.filter(handler=ACTION_HANDLER)
    }


def test_assignment_gets_a_usable_review_window_when_worker_catches_up(rollout):
    now = rollout.replace(minute=12, second=0, microsecond=0)
    reviewed_by = review_deadline_after_assignment(now - timedelta(days=1), now, review_days=3)
    assert reviewed_by == now.replace(minute=0) + timedelta(days=3, hours=1)
    future = now + timedelta(hours=1)
    assert review_deadline_after_assignment(future, now) == future


def test_homework_accepts_grace_and_skips_historical_and_self_paced(rollout):
    now = rollout
    cohort = coursework_cohort()
    user, _enrollment = enrollment_for(cohort)
    due = homework(cohort, slug="due", due_date=now - timedelta(hours=12))
    within_grace = homework(cohort, slug="grace", due_date=now - timedelta(hours=11))
    historical = homework(cohort, slug="old", due_date=now - timedelta(days=3))
    self_paced = coursework_cohort(slug="pool", mode="self_paced")
    self_paced_homework = homework(self_paced, due_date=due.due_date)

    assert effective_deadline(due.due_date) == now
    assert effective_deadline(historical.due_date) == historical.due_date
    assert submit_homework(due, user, answers_by_question_id={}) is None
    assert submit_homework(within_grace, user, answers_by_question_id={}) is not None

    assert close_due_deadlines(now=now)[DeadlineStage.HOMEWORK] == 1
    assert close_due_deadlines(now=now)[DeadlineStage.HOMEWORK] == 0
    due.refresh_from_db()
    assert due.state == HomeworkState.SCORED.value
    for untouched in (within_grace, historical, self_paced_homework):
        untouched.refresh_from_db()
        assert untouched.state == HomeworkState.OPEN.value
    assert scheduled_actions() == {(DeadlineAction.HOMEWORK_RESULTS, due.pk)}


def test_project_assigns_at_grace_cutoff_and_scores_before_fanning_out(rollout):
    now = rollout
    cohort = coursework_cohort()
    project = make_project(cohort, number_of_peers_to_evaluate=1)
    make_criteria(project)
    submissions = make_submissions(project, cohort, 2)
    project.submission_due_date = now - timedelta(hours=12)
    review_due = now + timedelta(days=5)
    project.peer_review_due_date = review_due
    project.save()

    assert (
        close_due_deadlines(now=now - timedelta(seconds=1))[DeadlineStage.PROJECT_SUBMISSION] == 0
    )
    assert close_due_deadlines(now=now)[DeadlineStage.PROJECT_SUBMISSION] == 1
    assert close_due_deadlines(now=now)[DeadlineStage.PROJECT_SUBMISSION] == 0
    project.refresh_from_db()
    assert project.state == ProjectState.PEER_REVIEWING.value
    assert project.peer_review_due_date == review_due
    assert PeerReview.objects.filter(submission_under_evaluation__project=project).count() == 2
    assert scheduled_actions() == {(DeadlineAction.PEER_ASSIGNMENTS, project.pk)}

    submit_all_reviews(project)
    project.peer_review_due_date = now - timedelta(hours=12)
    project.save(update_fields=["peer_review_due_date"])
    review = PeerReview.objects.filter(submission_under_evaluation__project=project).first()
    with pytest.raises(ReviewWindowClosedError):
        submit_peer_review(review, {project.criteria_for_project()[0].pk: "2"})
    assert close_due_deadlines(now=now)[DeadlineStage.PROJECT_REVIEW] == 1
    assert close_due_deadlines(now=now)[DeadlineStage.PROJECT_REVIEW] == 0
    project.refresh_from_db()
    assert project.state == ProjectState.COMPLETED.value
    for submission in submissions:
        submission.refresh_from_db()
        assert submission.passed
    assert scheduled_actions() == {
        (DeadlineAction.PEER_ASSIGNMENTS, project.pk),
        (DeadlineAction.PROJECT_RESULTS, project.pk),
        (DeadlineAction.ISSUE_CERTIFICATES, project.pk),
    }


def test_certificate_notice_is_queued_only_after_success_and_dedupes(rollout, settings):
    run_action = Mock(side_effect=[RuntimeError("issue failure"), None, None])
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "COURSEWORK_DEADLINE_BACKEND": SimpleNamespace(
            candidates=Mock(), transition=Mock(), run_action=run_action
        ),
    }
    issuance = {"action": str(DeadlineAction.ISSUE_CERTIFICATES), "target_id": 45}

    with pytest.raises(RuntimeError, match="issue failure"):
        run_deadline_action(None, issuance)
    assert scheduled_actions() == set()

    run_deadline_action(None, issuance)
    run_deadline_action(None, issuance)
    assert JobIntent.objects.filter(handler=ACTION_HANDLER).count() == 1
    assert scheduled_actions() == {(DeadlineAction.CERTIFICATE_NOTICES, 45)}


def test_candidates_are_rechecked_and_runtime_switch_stops_sweep(rollout):
    now = rollout
    cohort = coursework_cohort()
    hw = homework(cohort, due_date=now + timedelta(hours=1))
    with patch(
        "community_base.coursework.deadline_backend.SharedDeadlineBackend.candidates",
        side_effect=lambda stage, earliest, cutoff: (
            [hw.pk] if stage == DeadlineStage.HOMEWORK else []
        ),
    ) as candidates:
        assert close_due_deadlines(now=now)[DeadlineStage.HOMEWORK] == 0
        hw.due_date = now - timedelta(hours=13)
        hw.save(update_fields=["due_date"])
        candidates.reset_mock()
        service.set(COURSEWORK_AUTOMATION_KEY, False, "test:deadline-sweep")
        assert close_due_deadlines(now=now)[DeadlineStage.HOMEWORK] == 0
        candidates.assert_not_called()
    assert scheduled_actions() == set()


def test_failed_transition_does_not_block_independent_coursework(rollout, settings):
    transition = Mock(side_effect=[RuntimeError("grading inputs missing"), True])
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "COURSEWORK_DEADLINE_BACKEND": SimpleNamespace(
            candidates=lambda stage, earliest, cutoff: (
                [12, 24] if stage == DeadlineStage.HOMEWORK else []
            ),
            transition=transition,
            run_action=Mock(),
        ),
    }

    with pytest.raises(RuntimeError, match="1 coursework deadline transitions failed"):
        close_due_deadlines(now=rollout)
    assert scheduled_actions() == {(DeadlineAction.HOMEWORK_RESULTS, 24)}
