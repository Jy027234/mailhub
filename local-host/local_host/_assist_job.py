"""Bind the chat request to one account-scoped job in the existing local store."""

from __future__ import annotations

from uuid import NAMESPACE_URL, uuid5

from agentctl.embed.assist_jobs import job_checkpoint

from local_host.resume_screening import ScreeningError, cache_key
from local_host.screening_store import mailbox_scope


def identity(chat, state, run_id, message):
    scope = cache_key(
        state["_key"],
        state["thread_id"],
        mailbox_scope(chat.service.store.config("account")),
    )
    return dict(
        run_id=run_id,
        actor=chat.personal.key(),
        scope=scope,
        request={"operation": "screening", "question": cache_key(message)},
    )


def job_id(binding):
    return str(
        uuid5(
            NAMESPACE_URL,
            cache_key(binding["actor"], binding["scope"], binding["run_id"]),
        )
    )


def observe(binding, job, *, previous=None):
    if job["id"] != job_id(binding):
        raise ScreeningError("screening_job_mismatch")
    actual = dict(binding, request={**binding["request"], "criteria": job["criteria"]})
    start = job_checkpoint(**actual)
    if job.get("assist_key") != start["idempotency_key"]:
        raise ScreeningError("screening_request_changed")
    status = job["status"]
    progress = job.get("progress", {})
    receipt = {"job_id": job["id"], "status": status}
    if status == "completed":
        receipt["progress"] = 100
    elif progress.get("candidates"):
        receipt["progress"] = min(
            100, 100 * progress.get("processed", 0) / progress["candidates"]
        )
    # Preserve product-specific partial/interrupted outcomes. No automatic submission.
    if status in ("partial", "interrupted"):
        receipt = {"job_id": job["id"], "status": "running"}
    checkpoint = job_checkpoint(
        **actual,
        previous=previous or start,
        receipt=receipt,
        cancel_requested=progress.get("stage") == "正在取消",
    )
    if status in ("partial", "interrupted"):
        checkpoint = job_checkpoint(**actual, previous=checkpoint)
    checkpoint["product_status"] = status
    return checkpoint


def submission(binding, criteria):
    actual = dict(
        binding, request={**binding["request"], "criteria": criteria.model_dump()}
    )
    return job_id(binding), job_checkpoint(**actual)["idempotency_key"]
