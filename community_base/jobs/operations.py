from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from django.db import connections
from django.utils import timezone

from community_base.jobs.backends import get_backend, is_parallel_handler
from community_base.jobs.models import JobIntent


def _submit_in_worker(backend, intent_id):
    try:
        return backend.submit(intent_id)
    finally:
        connections.close_all()


def run_due(*, limit: int = 100) -> tuple[int, int]:
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1_000:
        raise ValueError("due-job limit must be between 1 and 1000")
    intents = list(
        JobIntent.objects.filter(
            status__in=JobIntent.CLAIMABLE_STATUSES,
            available_at__lte=timezone.now(),
            lease_token__isnull=True,
        )
        .order_by("available_at", "created_at", "id")
        .values_list("id", "handler")[:limit]
    )
    backend = get_backend()
    parallel = []
    serial = []
    for intent_id, handler in intents:
        batch = parallel if is_parallel_handler(handler) else serial
        batch.append(intent_id)

    if parallel:
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="cb-jobs") as executor:
            tasks = [
                executor.submit(_submit_in_worker, backend, intent_id) for intent_id in parallel
            ]
            for intent_id in serial:
                backend.submit(intent_id)
            for task in tasks:
                task.result()
    else:
        for intent_id in serial:
            backend.submit(intent_id)
    return len(intents), len(intents)
