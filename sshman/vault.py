"""Encryption for secrets kept in profiles.json (saved passwords, API key).

Windows: DPAPI (CryptProtectData), bound to the current Windows user. No
master password, and the file cannot be decrypted on another account or PC.
Elsewhere: Fernet (AES-128-CBC + HMAC) with a random key stored next to the
profile file, readable only by the owner (chmod 600).

Stored form: "enc:dpapi:<base64>" or "enc:fernet:<token>". Anything without
the prefix is legacy plain text: it is read as-is and encrypted on the next
save.
"""
from __future__ import annotations

import base64
import os
import sys
from typing import Optional

PREFIX = "enc:"
_ENTROPY = b"ssh-terminal-studio/v1"


class SecretError(Exception):
    pass


def is_encrypted(value: str) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


# ------------------------------------------------------------------ DPAPI --
if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _CRYPTPROTECT_UI_FORBIDDEN = 0x01

    def _blob(data: bytes):
        buf = ctypes.create_string_buffer(data, len(data))
        return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    def _dpapi(data: bytes, protect: bool) -> bytes:
        src, _keep = _blob(data)
        ent, _keep2 = _blob(_ENTROPY)
        out = _Blob()
        fn = _crypt32.CryptProtectData if protect else _crypt32.CryptUnprotectData
        ok = fn(ctypes.byref(src), None, ctypes.byref(ent), None, None,
                _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
        if not ok:
            raise SecretError(f"DPAPI error {ctypes.GetLastError()}")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(out.pbData)


# ----------------------------------------------------------------- Fernet --
def _fernet(key_dir: str):
    from cryptography.fernet import Fernet
    path = os.path.join(key_dir or ".", ".secret.key")
    if os.path.exists(path):
        with open(path, "rb") as fh:
            key = fh.read().strip()
    else:
        os.makedirs(key_dir or ".", exist_ok=True)
        key = Fernet.generate_key()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(key)
    return Fernet(key)


class Vault:
    """Encrypts/decrypts strings for one profile store."""

    def __init__(self, key_dir: str, backend: Optional[str] = None):
        self.key_dir = key_dir
        self.backend = backend or ("dpapi" if sys.platform == "win32" else "fernet")
        self.failed = 0          # values that could not be decrypted on load

    def encrypt(self, plain: str) -> str:
        if not plain:
            return ""
        if is_encrypted(plain):
            return plain
        data = plain.encode("utf-8")
        if self.backend == "dpapi":
            return PREFIX + "dpapi:" + base64.b64encode(_dpapi(data, True)).decode("ascii")
        return PREFIX + "fernet:" + _fernet(self.key_dir).encrypt(data).decode("ascii")

    def decrypt(self, stored: str) -> str:
        """Plain text for a stored value. Legacy plain text passes through;
        a value that cannot be decrypted (other user/PC) becomes empty."""
        if not stored or not is_encrypted(stored):
            return stored or ""
        try:
            kind, _, payload = stored[len(PREFIX):].partition(":")
            if kind == "dpapi":
                if sys.platform != "win32":
                    raise SecretError("encrypted with Windows DPAPI")
                return _dpapi(base64.b64decode(payload), False).decode("utf-8")
            if kind == "fernet":
                return _fernet(self.key_dir).decrypt(payload.encode("ascii")).decode("utf-8")
            raise SecretError(f"unknown scheme {kind!r}")
        except Exception:
            self.failed += 1
            return ""
