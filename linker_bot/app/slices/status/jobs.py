from app.core.db import get_session_factory
from app.core.logging import get_logger
from app.core.queue import queue_app
from app.slices.status.service import record_worker_heartbeat

logger = get_logger(__name__)


@queue_app.periodic(cron="*/15 * * * * *")
@queue_app.task(name="status.worker_heartbeat")
async def worker_heartbeat_job(timestamp: int) -> None:
    """Periodic Procrastinate job that records worker liveness (idempotent)."""
    factory = get_session_factory()
    async with factory() as session:
        await record_worker_heartbeat(session, worker_name="default")
    logger.debug("Recorded worker heartbeat at tick %s", timestamp)
