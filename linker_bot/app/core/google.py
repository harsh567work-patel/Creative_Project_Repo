import os
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol, TypeVar

import requests
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import id_token as google_id_token
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow

from app.core.config import Settings, get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

DEFAULT_IDENTITY_SCOPES = ["openid", "email"]
TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}
T = TypeVar("T")


class InvalidGrantError(Exception):
    """Raised when Google rejects or revokes a grant (invalid_grant)."""


class GoogleTransientError(Exception):
    """Raised when a Google call fails after exhausting transient retries."""


@dataclass(frozen=True)
class GoogleTokens:
    """Normalized OAuth token bundle returned after code exchange or refresh."""

    access_token: str
    refresh_token: str | None
    expires_at: datetime | None
    scopes: list[str]
    subject: str
    email: str


class GoogleOAuthClientProtocol(Protocol):
    """Interface for Google web-server OAuth operations (real or fake)."""

    def build_authorization_url(
        self, state: str, scopes: Sequence[str] | None = None
    ) -> str: ...

    def exchange_code(self, code: str) -> GoogleTokens: ...

    def refresh_access_token(self, refresh_token: str) -> GoogleTokens: ...

    def revoke_token(self, token: str) -> None: ...


class GoogleOAuthClient:
    """Google web-server OAuth client with per-thread transport and retries."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._thread_local = threading.local()

    def _get_session(self) -> requests.Session:
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = requests.Session()
            self._thread_local.session = session
        return session

    def _get_auth_request(self) -> GoogleAuthRequest:
        return GoogleAuthRequest(session=self._get_session())

    def _client_config(self) -> dict[str, dict[str, object]]:
        return {
            "web": {
                "client_id": self._settings.google_client_id,
                "client_secret": self._settings.google_client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [self._settings.google_redirect_uri],
            }
        }

    def build_authorization_url(
        self, state: str, scopes: Sequence[str] | None = None
    ) -> str:
        """Build a Google OAuth 2.0 web-server authorization URL."""
        target_scopes = list(scopes or DEFAULT_IDENTITY_SCOPES)
        flow = Flow.from_client_config(
            self._client_config(),
            scopes=target_scopes,
            redirect_uri=self._settings.google_redirect_uri,
        )
        auth_url, _ = flow.authorization_url(
            state=state,
            access_type="offline",
            prompt="consent",
            include_granted_scopes="true",
        )
        return str(auth_url)

    def exchange_code(self, code: str) -> GoogleTokens:
        """Exchange an authorization code for access and refresh tokens."""
        flow = Flow.from_client_config(
            self._client_config(),
            scopes=DEFAULT_IDENTITY_SCOPES,
            redirect_uri=self._settings.google_redirect_uri,
        )

        def _do_exchange() -> Credentials:
            os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
            flow.fetch_token(code=code)
            return flow.credentials

        creds = self._call_with_retry(_do_exchange)
        subject, email = self._extract_identity(creds)
        expiry = (
            creds.expiry.replace(tzinfo=UTC)
            if creds.expiry and creds.expiry.tzinfo is None
            else creds.expiry
        )
        return GoogleTokens(
            access_token=creds.token or "",
            refresh_token=creds.refresh_token,
            expires_at=expiry,
            scopes=list(creds.scopes or DEFAULT_IDENTITY_SCOPES),
            subject=subject,
            email=email,
        )

    def refresh_access_token(self, refresh_token: str) -> GoogleTokens:
        """Refresh an access token; raises InvalidGrantError on invalid_grant."""
        creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=self._settings.google_client_id,
            client_secret=self._settings.google_client_secret,
        )
        self._call_with_retry(lambda: creds.refresh(self._get_auth_request()))
        expiry = (
            creds.expiry.replace(tzinfo=UTC)
            if creds.expiry and creds.expiry.tzinfo is None
            else creds.expiry
        )
        return GoogleTokens(
            access_token=creds.token or "",
            refresh_token=creds.refresh_token or refresh_token,
            expires_at=expiry,
            scopes=list(creds.scopes or []),
            subject="",
            email="",
        )

    def revoke_token(self, token: str) -> None:
        """Best-effort token revocation on /unlink."""
        try:
            self._get_session().post(
                "https://oauth2.googleapis.com/revoke",
                params={"token": token},
                headers={"content-type": "application/x-www-form-urlencoded"},
                timeout=10,
            )
        except requests.RequestException as exc:
            logger.warning("Google token revocation failed: %s", type(exc).__name__)

    def _extract_identity(self, creds: Credentials) -> tuple[str, str]:
        id_tok = getattr(creds, "id_token", None)
        if id_tok:
            info = google_id_token.verify_oauth2_token(
                id_tok,
                self._get_auth_request(),
                self._settings.google_client_id,
            )
            return str(info.get("sub", "")), str(info.get("email", ""))

        resp = self._get_session().get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {creds.token}"},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        return str(data.get("sub", "")), str(data.get("email", ""))

    def _call_with_retry(
        self,
        fn: Callable[[], T],
        *,
        max_attempts: int = 3,
        base_delay: float = 0.25,
        on_invalid_grant: Callable[[], None] | None = None,
    ) -> T:
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                return fn()
            except RefreshError as exc:
                if "invalid_grant" in str(exc).lower():
                    if on_invalid_grant is not None:
                        on_invalid_grant()
                    raise InvalidGrantError("Google grant revoked or expired") from exc
                last_exc = exc
            except TransportError as exc:
                last_exc = exc
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else 0
                body = exc.response.text.lower() if exc.response is not None else ""
                if status == 400 and "invalid_grant" in body:
                    if on_invalid_grant is not None:
                        on_invalid_grant()
                    raise InvalidGrantError("Google grant revoked or expired") from exc
                if status not in TRANSIENT_STATUS_CODES:
                    raise
                last_exc = exc
            except requests.RequestException as exc:
                if "invalid_grant" in str(exc).lower():
                    if on_invalid_grant is not None:
                        on_invalid_grant()
                    raise InvalidGrantError("Google grant revoked or expired") from exc
                raise

            if attempt < max_attempts:
                time.sleep(base_delay * (2 ** (attempt - 1)))

        raise GoogleTransientError("Google request failed after retries") from last_exc
