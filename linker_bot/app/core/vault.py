from collections.abc import Sequence

from cryptography.fernet import Fernet, MultiFernet

from app.core.config import get_settings


class TokenVault:
    """Encrypts and decrypts OAuth tokens using MultiFernet key rotation."""

    def __init__(self, keys: Sequence[str | bytes]) -> None:
        fernets = [
            Fernet(key.encode("utf-8") if isinstance(key, str) else key)
            for key in keys
            if key
        ]
        if not fernets:
            raise ValueError("At least one Fernet key is required for TokenVault")
        self._multi = MultiFernet(fernets)

    def encrypt(self, plaintext: str) -> str:
        """Encrypt a secret string and return a UTF-8 token."""
        return self._multi.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        """Decrypt a stored token string back to plaintext."""
        return self._multi.decrypt(ciphertext.encode("utf-8")).decode("utf-8")

    def rotate(self, ciphertext: str) -> str:
        """Re-encrypt an existing token under the newest primary Fernet key."""
        return self._multi.rotate(ciphertext.encode("utf-8")).decode("utf-8")


def get_vault() -> TokenVault:
    """Construct a TokenVault from configured FERNET_KEYS."""
    return TokenVault(get_settings().fernet_key_list)
