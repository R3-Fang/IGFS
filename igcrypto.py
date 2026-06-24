"""
igcrypto.py — AES-256-GCM encrypt/decrypt

Blob layout: [16B salt][12B nonce][ciphertext + 16B tag]
Wrong password or tampered data raises cryptography.exceptions.InvalidTag.
"""

import os
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

SALT_LEN   = 16
NONCE_LEN  = 12
ITERATIONS = 600_000


def _derive_key(password: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITERATIONS)
    return kdf.derive(password.encode())


def encrypt(plaintext: bytes, password: str) -> bytes:
    salt, nonce = os.urandom(SALT_LEN), os.urandom(NONCE_LEN)
    return salt + nonce + AESGCM(_derive_key(password, salt)).encrypt(nonce, plaintext, None)


def decrypt(blob: bytes, password: str) -> bytes:
    salt, nonce, ct = blob[:SALT_LEN], blob[SALT_LEN:SALT_LEN+NONCE_LEN], blob[SALT_LEN+NONCE_LEN:]
    return AESGCM(_derive_key(password, salt)).decrypt(nonce, ct, None)
