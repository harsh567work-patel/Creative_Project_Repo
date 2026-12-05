from fastapi import FastAPI

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.slices.account.routes import router as account_router
from app.slices.status.routes import router as status_router


def create_app() -> FastAPI:
    """Create and configure the FastAPI web application."""
    settings = get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(title="Linker Bot Web", version="0.1.0")
    app.include_router(status_router)
    app.include_router(account_router)
    return app


app = create_app()
