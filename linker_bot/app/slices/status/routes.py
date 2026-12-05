from fastapi import APIRouter, Depends, Response
from fastapi import status as http_status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_db_session
from app.slices.status.service import get_status

router = APIRouter(tags=["status"])


@router.get("/health")
async def health_check() -> dict[str, str]:
    """Lightweight liveness probe for container healthchecks."""
    return {"status": "ok"}


@router.get("/status")
async def system_status(
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    """Return database and worker health status."""
    settings = get_settings()
    result = await get_status(
        session, ttl_seconds=settings.worker_heartbeat_ttl_seconds
    )
    if not result.is_healthy:
        response.status_code = http_status.HTTP_503_SERVICE_UNAVAILABLE
    return {
        "healthy": result.is_healthy,
        "database": "ok" if result.db_ok else "down",
        "worker": "ok" if result.worker_ok else "down",
        "worker_last_seen": (
            result.worker_last_seen.isoformat() if result.worker_last_seen else None
        ),
        "checked_at": result.checked_at.isoformat(),
    }
