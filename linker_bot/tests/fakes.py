from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from app.core.google import GoogleTokens, InvalidGrantError


@dataclass
class FakeDiscordUser:
    """Minimal fake Discord user for testing slash commands."""

    id: int = 123456789
    display_name: str = "harsh#0001"


class FakeInteractionResponse:
    """Tracks defer and direct responses on a fake Discord interaction."""

    def __init__(self) -> None:
        self._done = False
        self.deferred = False
        self.ephemeral: bool | None = None
        self.messages: list[dict[str, object]] = []

    def is_done(self) -> bool:
        return self._done

    async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
        self._done = True
        self.deferred = True
        self.ephemeral = ephemeral

    async def send_message(
        self, content: str, *, ephemeral: bool = False, embed: object = None
    ) -> None:
        self._done = True
        self.ephemeral = ephemeral
        self.messages.append({"content": content, "ephemeral": ephemeral, "embed": embed})


class FakeInteractionFollowup:
    """Tracks followup messages on a fake Discord interaction."""

    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    async def send(
        self, content: str, *, ephemeral: bool = False, embed: object = None
    ) -> None:
        self.messages.append({"content": content, "ephemeral": ephemeral, "embed": embed})


@dataclass
class FakeDiscordInteraction:
    """Fake Discord Interaction for testing commands without Discord."""

    user: FakeDiscordUser = field(default_factory=FakeDiscordUser)
    response: FakeInteractionResponse = field(default_factory=FakeInteractionResponse)
    followup: FakeInteractionFollowup = field(default_factory=FakeInteractionFollowup)

    @property
    def all_messages(self) -> list[dict[str, object]]:
        return [*self.response.messages, *self.followup.messages]


class FakeGoogleOAuthClient:
    """Fake Google OAuth client for testing Slice 1 without network calls."""

    def __init__(self) -> None:
        self.revoked_tokens: list[str] = []
        self.fail_with_invalid_grant = False
        self.exchanged_codes: list[str] = []

    def build_authorization_url(
        self, state: str, scopes: Sequence[str] | None = None
    ) -> str:
        params = urlencode(
            {
                "state": state,
                "scope": " ".join(scopes or ["openid", "email"]),
                "access_type": "offline",
                "prompt": "consent",
            }
        )
        return f"https://accounts.google.com/o/oauth2/auth?{params}"

    def exchange_code(self, code: str) -> GoogleTokens:
        if self.fail_with_invalid_grant:
            raise InvalidGrantError("Google grant revoked or expired")
        self.exchanged_codes.append(code)
        return GoogleTokens(
            access_token=f"access-for-{code}",
            refresh_token=f"refresh-for-{code}",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scopes=["openid", "email"],
            subject="google-sub-123",
            email="harsh@example.com",
        )

    def refresh_access_token(self, refresh_token: str) -> GoogleTokens:
        if self.fail_with_invalid_grant:
            raise InvalidGrantError("Google grant revoked or expired")
        return GoogleTokens(
            access_token=f"refreshed-{refresh_token}",
            refresh_token=refresh_token,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scopes=["openid", "email"],
            subject="google-sub-123",
            email="harsh@example.com",
        )

    def revoke_token(self, token: str) -> None:
        self.revoked_tokens.append(token)
