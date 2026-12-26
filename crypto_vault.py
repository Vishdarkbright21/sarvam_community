import base64
import hashlib
import os
import secrets
from typing import Tuple

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from env_config import load_env

NONCE_LEN = 12


class VaultConfigError(RuntimeError):
    pass


def _load_master_key() -> bytes:
    load_env()
    raw = (os.environ.get("RECALL_MASTER_KEY") or "").strip()
    if not raw:
        raise VaultConfigError(
            "RECALL_MASTER_KEY is not configured. Generate one with: "
            "python -c \"import secrets; print(secrets.token_hex(32))\""
        )
    if len(raw) == 64:
        try:
            key = bytes.fromhex(raw)
            if len(key) == 32:
                return key
        except ValueError:
            pass
    try:
        padded = raw + "=" * (-len(raw) % 4)
        decoded = base64.urlsafe_b64decode(padded)
        if len(decoded) == 32:
            return decoded
    except Exception:
        pass
    return hashlib.sha256(raw.encode("utf-8")).digest()


def _aad_for_user(user_id: str) -> bytes:
    clean = (user_id or "").strip()
    if not clean:
        raise ValueError("user_id is required for encryption binding.")
    return f"recall:sarvam-key:{clean}".encode("utf-8")


def encrypt_secret(plaintext: str, user_id: str) -> Tuple[bytes, bytes, str]:
    secret = (plaintext or "").strip()
    if not secret:
        raise ValueError("API key cannot be empty.")
    nonce = secrets.token_bytes(NONCE_LEN)
    aesgcm = AESGCM(_load_master_key())
    ciphertext = aesgcm.encrypt(nonce, secret.encode("utf-8"), _aad_for_user(user_id))
    return ciphertext, nonce, secret[-4:]


def decrypt_secret(ciphertext: bytes, nonce: bytes, user_id: str) -> str:
    aesgcm = AESGCM(_load_master_key())
    plaintext = aesgcm.decrypt(bytes(nonce), bytes(ciphertext), _aad_for_user(user_id))
    return plaintext.decode("utf-8")


def mask_last4(last4: str) -> str:
    tail = (last4 or "").strip()[-4:]
    return f"••••{tail}" if tail else "••••"


def is_master_key_configured() -> bool:
    load_env()
    return bool((os.environ.get("RECALL_MASTER_KEY") or "").strip())
