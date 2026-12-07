from __future__ import annotations

import concurrent.futures
import logging
import os
import threading
from concurrent.futures import Future, ThreadPoolExecutor

from django.db import IntegrityError, close_old_connections, transaction
from django.utils import timezone

from community_base.jobs.models import JobIntent
from community_base.jobs.relay import RelayError, configured_client
from community_base.kernel.conf import get

logger = logging.getLogger(__name__)

SUPPORTS_ASYNC_SUBMIT = True
ASYNC_SUBMIT_WORKERS = 4
ASYNC_SUBMIT_MAX_PENDING = 256

_EXECUTOR_LOCK = threading.Lock()
_EXECUTOR: ThreadPoolExecutor | None = None
_SEMAPHORE: threading.BoundedSemaphore | None = None
_EXECUTOR_PID: int | None = None
_PENDING_FUTURES: set[Future] = set()


def _get_executor() -> tuple[ThreadPoolExecutor, threading.BoundedSemaphore]:
    global _EXECUTOR, _SEMAPHORE, _EXECUTOR_PID
    pid = os.getpid()
    executor = _EXECUTOR
    semaphore = _SEMAPHORE
    if executor is not None and semaphore is not None and _EXECUTOR_PID == pid:
        return executor, semaphore
    with _EXECUTOR_LOCK:
        if _EXECUTOR is None or _SEMAPHORE is None or _EXECUTOR_PID != pid:
            _EXECUTOR = ThreadPoolExecutor(
                max_workers=ASYNC_SUBMIT_WORKERS,
                thread_name_prefix="cb-relay-submit",
            )
            _SEMAPHORE = threading.BoundedSemaphore(ASYNC_SUBMIT_MAX_PENDING)
            _EXECUTOR_PID = pid
            _PENDING_FUTURES.clear()
        return _EXECUTOR, _SEMAPHORE


def _discard_future(future: Future) -> None:
    with _EXECUTOR_LOCK:
        _PENDING_FUTURES.discard(future)


def _run_async_submit(intent_id, semaphore: threading.BoundedSemaphore) -> bool:
    try:
        close_old_connections()
        submit(intent_id)
        return True
    except RelayError as error:
        logger.warning(
            "durable_job_submit_failed",
            extra={
                "job_intent_id": str(intent_id),
                "error_code": error.code,
                "retryable": error.retryable,
                "status": error.status,
            },
        )
        return False
    except Exception as error:
        logger.warning(
            "durable_job_submit_failed",
            extra={
                "job_intent_id": str(intent_id),
                "exception_type": type(error).__name__,
            },
        )
        return False
    finally:
        try:
            close_old_connections()
        finally:
            semaphore.release()


def submit_async(intent_id) -> bool:
    """Enqueue best-effort Relay submission off the caller's request thread.

    The durable JobIntent row is already committed; if the bounded queue is full,
    the worker is shutting down, or Relay fails in the background thread, the
    failure is logged loudly and the intent stays PENDING for durable retry via
    ``jobs_run_due``.
    """
    if not get("RELAY_SUBMIT_ASYNC"):
        submit(intent_id)
        return True
    executor, semaphore = _get_executor()
    if not semaphore.acquire(blocking=False):
        logger.warning(
            "durable_job_submit_queue_full",
            extra={"job_intent_id": str(intent_id)},
        )
        return False
    try:
        future = executor.submit(_run_async_submit, intent_id, semaphore)
    except Exception as error:
        semaphore.release()
        logger.warning(
            "durable_job_submit_failed",
            extra={
                "job_intent_id": str(intent_id),
                "exception_type": type(error).__name__,
            },
        )
        return False
    with _EXECUTOR_LOCK:
        _PENDING_FUTURES.add(future)
    future.add_done_callback(_discard_future)
    return True


def wait_for_async_submits(timeout: float = 5.0) -> None:
    """Wait for currently queued best-effort Relay submits to complete."""
    with _EXECUTOR_LOCK:
        pending = tuple(_PENDING_FUTURES)
    if pending:
        concurrent.futures.wait(pending, timeout=timeout)


def reset_async_submitter(*, wait: bool = True) -> None:
    """Shut down and clear the cached background submit executor."""
    global _EXECUTOR, _SEMAPHORE, _EXECUTOR_PID
    with _EXECUTOR_LOCK:
        executor = _EXECUTOR
        _EXECUTOR = None
        _SEMAPHORE = None
        _EXECUTOR_PID = None
        _PENDING_FUTURES.clear()
    if executor is not None:
        executor.shutdown(wait=wait)


def submit(intent_id) -> str:
    intent = JobIntent.objects.get(id=intent_id)
    if intent.external_id:
        return intent.external_id
    document = configured_client().submit_webhook(intent)
    task_id = document["id"]
    try:
        with transaction.atomic():
            updated = JobIntent.objects.filter(id=intent.id, external_id="").update(
                external_id=task_id,
                status=JobIntent.Status.SUBMITTED,
                updated_at=timezone.now(),
            )
    except IntegrityError as error:
        raise RelayError("relay_task_id_conflict") from error
    if updated == 0:
        intent.refresh_from_db(fields=("external_id",))
        if intent.external_id != task_id:
            raise RelayError("relay_submission_race")
    return task_id
