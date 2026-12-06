import argparse
import asyncio

import app.slices.reminders.jobs
import app.slices.status.jobs  # noqa: F401
from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.logging import configure_logging, get_logger
from app.core.queue import queue_app
from app.slices.status.service import record_worker_heartbeat

logger = get_logger(__name__)


async def apply_procrastinate_schema() -> None:
    """Apply Procrastinate database schema idempotently."""
    async with queue_app.open_async():
        try:
            await queue_app.schema_manager.apply_schema_async()
            logger.info("Applied Procrastinate schema")
        except Exception as exc:
            details = f"{exc} {exc.__cause__ or ''}".lower()
            if "already exists" in details:
                logger.info("Procrastinate schema already exists")
            else:
                raise


async def run_worker() -> None:
    """Start the Procrastinate worker and record an initial heartbeat."""
    async with queue_app.open_async():
        factory = get_session_factory()
        async with factory() as session:
            await record_worker_heartbeat(session, worker_name="default")
        logger.info("Starting Procrastinate worker")
        await queue_app.run_worker_async(install_signal_handlers=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Linker Bot Procrastinate worker")
    parser.add_argument(
        "--apply-schema-only",
        action="store_true",
        help="Apply Procrastinate schema and exit.",
    )
    args = parser.parse_args()

    settings = get_settings()
    configure_logging(settings.log_level)

    if args.apply_schema_only:
        asyncio.run(apply_procrastinate_schema())
    else:
        asyncio.run(run_worker())


if __name__ == "__main__":
    main()
