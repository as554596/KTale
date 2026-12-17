# -*- coding: utf-8 -*-
"""
Symmetric encryption helpers for user API keys using cryptography.fernet.Fernet.
"""

import os
from cryptography.fernet import Fernet, InvalidToken


def validate_encryption_config() -> Fernet:
    """
    Initialize and return a Fernet instance from DATA_ENCRYPTION_KEY.
    Fails fast with a clear RuntimeError if missing or invalid.
    """
    raw_key = os.environ.get('DATA_ENCRYPTION_KEY', '').strip()
    if not raw_key:
        raise RuntimeError(
            'DATA_ENCRYPTION_KEY environment variable is required. '
            'Generate one with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
        )
    try:
        return Fernet(raw_key.encode('utf-8'))
    except Exception as exc:
        raise RuntimeError(
            'DATA_ENCRYPTION_KEY is invalid; it must be a 32-byte url-safe base64-encoded Fernet key.'
        ) from exc


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a plaintext secret using DATA_ENCRYPTION_KEY."""
    if not plaintext:
        return ''
    fernet = validate_encryption_config()
    return fernet.encrypt(plaintext.encode('utf-8')).decode('utf-8')


def decrypt_secret(ciphertext: str) -> str:
    """Decrypt a Fernet-encrypted secret using DATA_ENCRYPTION_KEY."""
    if not ciphertext:
        return ''
    fernet = validate_encryption_config()
    try:
        return fernet.decrypt(ciphertext.encode('utf-8')).decode('utf-8')
    except InvalidToken as exc:
        raise RuntimeError('Failed to decrypt secret with current DATA_ENCRYPTION_KEY.') from exc


def mask_secret(plaintext_or_last4: str) -> str:
    """Return a masked representation such as ****1234 without revealing the secret."""
    val = (plaintext_or_last4 or '').strip()
    if not val:
        return ''
    last4 = val[-4:] if len(val) >= 4 else val
    return f'****{last4}'
