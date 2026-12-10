"""Deadline operations for installations using the shared coursework models."""

from community_base.coursework.deadlines import DeadlineAction, DeadlineStage, deadline_is_due
from community_base.coursework.models import (
    Homework,
    HomeworkState,
    PeerReview,
    Project,
    ProjectState,
    ProjectSubmission,
)
from community_base.coursework.notifications import send_review_assigned_notifications
from community_base.coursework.project_results_notifications import (
    ProjectResultsNotificationError,
    send_project_results_notifications,
)
from community_base.coursework.project_state import set_project_state
from community_base.coursework.review import (
    ProjectActionStatus,
    assign_peer_reviews_for_project,
    score_project,
)
from community_base.coursework.scoring import HomeworkScoringStatus, score_homework_submissions

STAGE_MODELS = {
    DeadlineStage.HOMEWORK: (Homework, HomeworkState.OPEN.value, "due_date"),
    DeadlineStage.PROJECT_SUBMISSION: (
        Project,
        ProjectState.COLLECTING_SUBMISSIONS.value,
        "submission_due_date",
    ),
    DeadlineStage.PROJECT_REVIEW: (
        Project,
        ProjectState.PEER_REVIEWING.value,
        "peer_review_due_date",
    ),
}


class SharedDeadlineBackend:
    """Use shared assessment services. Sites supply their homework and certificate mail policy."""

    def candidates(self, stage, earliest, cutoff):
        model, state, deadline_field = STAGE_MODELS[stage]
        return (
            model.objects.filter(
                state=state,
                cohort__course__status="published",
                **{f"{deadline_field}__range": (earliest, cutoff)},
            )
            .exclude(cohort__mode="self_paced")
            .order_by(deadline_field, "pk")
            .values_list("pk", flat=True)
            .iterator()
        )

    def transition(self, stage, target_id, now):
        model, state, deadline_field = STAGE_MODELS[stage]
        item = (
            model.objects.select_for_update(of=("self",))
            .select_related("cohort")
            .exclude(cohort__mode="self_paced")
            .filter(pk=target_id, state=state, cohort__course__status="published")
            .first()
        )
        if item is None or not deadline_is_due(getattr(item, deadline_field), now):
            return False

        if stage == DeadlineStage.HOMEWORK:
            status, message = score_homework_submissions(item.pk)
            successful = status == HomeworkScoringStatus.OK
        elif stage == DeadlineStage.PROJECT_SUBMISSION:
            if not ProjectSubmission.objects.filter(
                project=item, volunteer_review_only=False
            ).exists():
                set_project_state(item, ProjectState.CLOSED)
                return True
            status, message = assign_peer_reviews_for_project(
                item, preserve_review_deadline=True, send_notifications=False
            )
            successful = status == ProjectActionStatus.OK
        else:
            status, message = score_project(item)
            successful = status == ProjectActionStatus.OK
        if not successful:
            raise RuntimeError(message)
        return True

    def run_action(self, action, target_id):
        if action == DeadlineAction.PEER_ASSIGNMENTS:
            reviews = PeerReview.objects.filter(
                submission_under_evaluation__project_id=target_id,
                submission_under_evaluation__project__state=ProjectState.PEER_REVIEWING.value,
                batch__isnull=True,
                optional=False,
            ).select_related(
                "reviewer__student",
                "submission_under_evaluation__project__cohort__course",
            )
            send_review_assigned_notifications(list(reviews), raise_on_error=True)
        elif action == DeadlineAction.PROJECT_RESULTS:
            project = Project.objects.filter(
                pk=target_id, state=ProjectState.COMPLETED.value
            ).first()
            if project is None:
                return
            try:
                send_project_results_notifications(project)
            except ProjectResultsNotificationError as error:
                if error.code != "no_eligible_recipients":
                    raise
        elif action == DeadlineAction.ISSUE_CERTIFICATES:
            # The project result alone does not choose a site's approved certificate design.
            return False
