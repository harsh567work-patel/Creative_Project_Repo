import html

from fastapi import APIRouter, Depends, Form, Query
from fastapi import status as http_status
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db_session
from app.core.google import GoogleOAuthClient
from app.core.vault import get_vault
from app.slices.account.service import (
    AccountError,
    complete_link,
    get_pending_link,
)

router = APIRouter(tags=["account"])


def _render_html(title: str, body_html: str) -> str:
    escaped_title = html.escape(title)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{escaped_title}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 520px; margin: 4rem auto; padding: 0 1rem; color: #111827; }}
    .card {{ border: 1px solid #e5e7eb; border-radius: 12px; padding: 1.5rem; background: #ffffff; }}
    button {{ background: #5865F2; color: #ffffff; border: 0; border-radius: 8px; padding: 0.75rem 1.25rem; font-size: 1rem; cursor: pointer; }}
    button:hover {{ background: #4752C4; }}
  </style>
</head>
<body>
  <div class="card">{body_html}</div>
</body>
</html>"""


@router.get("/oauth/google/callback", response_class=HTMLResponse)
async def google_oauth_callback(
    state: str = Query(...),
    code: str | None = Query(default=None),
    error: str | None = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
) -> HTMLResponse:
    """Validate OAuth state and render a confirmation page naming the Discord account."""
    if error:
        return HTMLResponse(
            content=_render_html(
                "Link Cancelled",
                f"<h1>Link Cancelled</h1><p>Google returned: {html.escape(error)}</p>",
            ),
            status_code=http_status.HTTP_400_BAD_REQUEST,
        )
    if not code:
        return HTMLResponse(
            content=_render_html(
                "Invalid Request",
                "<h1>Invalid Request</h1><p>Missing authorization code.</p>",
            ),
            status_code=http_status.HTTP_400_BAD_REQUEST,
        )

    try:
        pending = await get_pending_link(session, state)
    except AccountError as exc:
        return HTMLResponse(
            content=_render_html(
                "Link Unavailable",
                f"<h1>Link Unavailable</h1><p>{html.escape(str(exc))}</p>",
            ),
            status_code=http_status.HTTP_400_BAD_REQUEST,
        )

    discord_name = html.escape(pending.discord_display_name)
    escaped_state = html.escape(state)
    escaped_code = html.escape(code)
    body = f"""
    <h1>Confirm Google Account Link</h1>
    <p>You are linking your Google account to Discord user <strong>{discord_name}</strong>.</p>
    <form method="post" action="/oauth/google/confirm">
      <input type="hidden" name="state" value="{escaped_state}" />
      <input type="hidden" name="code" value="{escaped_code}" />
      <button type="submit">Confirm Link</button>
    </form>
    """
    return HTMLResponse(content=_render_html("Confirm Link", body))


@router.post("/oauth/google/confirm", response_class=HTMLResponse)
async def google_oauth_confirm(
    state: str = Form(...),
    code: str = Form(...),
    session: AsyncSession = Depends(get_db_session),
) -> HTMLResponse:
    """Consume the single-use state and complete the Google OAuth link."""
    try:
        result = await complete_link(
            session,
            state,
            code,
            google_client=GoogleOAuthClient(),
            vault=get_vault(),
        )
    except AccountError as exc:
        return HTMLResponse(
            content=_render_html(
                "Link Failed",
                f"<h1>Link Failed</h1><p>{html.escape(str(exc))}</p>",
            ),
            status_code=http_status.HTTP_400_BAD_REQUEST,
        )

    discord_name = html.escape(result.discord_display_name)
    google_email = html.escape(result.google_email)
    body = (
        "<h1>Account Linked</h1>"
        f"<p><strong>{google_email}</strong> is now linked to Discord user "
        f"<strong>{discord_name}</strong>. You can close this window.</p>"
    )
    return HTMLResponse(content=_render_html("Account Linked", body))
