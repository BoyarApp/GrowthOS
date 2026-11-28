"""Short-lived broker wake-ups; durable work and retries live in PostgreSQL."""

import asyncio

from celery import Celery

from growthos.config import Settings
from growthos.runtime import Runtime
from growthos.worker import run_once, tick

settings = Settings()
celery = Celery("growthos", broker=settings.redis_url)
celery.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    task_ignore_result=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    task_routes={
        "growthos.run_one": {"queue": "jobs"},
        "growthos.tick": {"queue": "maintenance"},
    },
    beat_schedule={
        "durable-job-wakeup": {
            "task": "growthos.run_one",
            "schedule": settings.worker_poll_seconds,
            "options": {"expires": settings.worker_poll_seconds * 2},
        },
        "durable-maintenance-wakeup": {
            "task": "growthos.tick",
            "schedule": settings.worker_poll_seconds,
            "options": {"expires": settings.worker_poll_seconds * 2},
        },
    },
    timezone="UTC",
    enable_utc=True,
)


async def _with_runtime(operation):
    runtime = Runtime(Settings())
    try:
        return await operation(runtime)
    finally:
        await runtime.aclose()


@celery.task(
    name="growthos.run_one",
    soft_time_limit=settings.job_timeout_seconds + 10,
    time_limit=settings.job_timeout_seconds + 20,
)
def run_job():
    # One bounded job fits its task limit. A killed process leaves a reclaimable lease.
    return asyncio.run(_with_runtime(run_once))


@celery.task(
    name="growthos.tick",
    soft_time_limit=settings.worker_maintenance_seconds + 10,
    time_limit=settings.worker_maintenance_seconds + 20,
)
def maintenance():
    return asyncio.run(_with_runtime(tick))
