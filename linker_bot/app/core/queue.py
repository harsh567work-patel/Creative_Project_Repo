import procrastinate

from app.core.config import get_settings


def create_queue_app(dsn: str | None = None) -> procrastinate.App:
    """Build a Procrastinate App backed by PostgreSQL."""
    conninfo = dsn or get_settings().procrastinate_dsn
    return procrastinate.App(
        connector=procrastinate.PsycopgConnector(conninfo=conninfo),
    )


queue_app = create_queue_app()
