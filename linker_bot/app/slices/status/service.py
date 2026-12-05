from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import check_db_health
from app.slices.status.models import WorkerHeartbeat


@dataclass(frozen=True)
class SystemStatus:
    """Health snapshot returned by /status."""

    db_ok: bool
    worker_ok: bool
    worker_last_seen: datetime | None
    checked_at: datetime

    @property
    def is_healthy(self) -> bool:
        return self.db_ok and self.worker_ok

    def format_message(self) -> str:
        db_label = "OK" if self.db_ok else "DOWN"
        if self.worker_ok and self.worker_last_seen is not None:
            age_s = max(0, int((self.checked_at - self.worker_last_seen).total_seconds()))
            worker_label = f"OK (last seen {age_s}s ago)"
        elif self.worker_last_seen is not None:
            age_s = max(0, int((self.checked_at - self.worker_last_seen).total_seconds()))
            worker_label = f"STALE (last seen {age_s}s ago)"
        else:
            worker_label = "DOWN (no heartbeat yet)"

        overall = "Healthy" if self.is_healthy else "Degraded"
        return f"**System Status: {overall}**\n- Database: {db_label}\n- Worker: {worker_label}"


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


async def record_worker_heartbeat(
    session: AsyncSession,
    worker_name: str = "default",
    *,
    now: datetime | None = None,
) -> None:
    """Idempotently upsert a worker heartbeat row (safe to run twice)."""
    ts = _as_utc(now) or datetime.now(UTC)
    dialect = session.bind.dialect.name if session.bind is not None else ""

    if dialect == "postgresql":
        stmt = (
            pg_insert(WorkerHeartbeat)
            .values(worker_name=worker_name, started_at=ts, last_seen_at=ts)
            .on_conflict_do_update(
                index_elements=[WorkerHeartbeat.worker_name],
                set_={"last_seen_at": ts},
            )
        )
        await session.execute(stmt)
    else:
        existing = await session.get(WorkerHeartbeat, worker_name)
        if existing is None:
            session.add(
                WorkerHeartbeat(worker_name=worker_name, started_at=ts, last_seen_at=ts)
            )
        else:
            existing.last_seen_at = ts

    await session.commit()


async def get_status(
    session: AsyncSession,
    *,
    ttl_seconds: int = 45,
    now: datetime | None = None,
) -> SystemStatus:
    """Evaluate database and worker health."""
    checked_at = _as_utc(now) or datetime.now(UTC)
    db_ok = await check_db_health(session)
    if not db_ok:
        return SystemStatus(
            db_ok=False,
            worker_ok=False,
            worker_last_seen=None,
            checked_at=checked_at,
        )

    stmt = select(WorkerHeartbeat.last_seen_at).order_by(
        WorkerHeartbeat.last_seen_at.desc()
    )
    last_seen = _as_utc(await session.scalar(stmt))
    cutoff = checked_at - timedelta(seconds=ttl_seconds)
    worker_ok = last_seen is not None and last_seen >= cutoff

    return SystemStatus(
        db_ok=True,
        worker_ok=worker_ok,
        worker_last_seen=last_seen,
        checked_at=checked_at,
    )
