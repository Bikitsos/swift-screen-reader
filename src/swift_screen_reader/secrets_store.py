"""Encrypt secrets for the current Windows user (DPAPI), so they are never stored as plain text."""

from __future__ import annotations

import base64
import ctypes
import sys

PREFIX = "dpapi:"
ENTROPY = b"SwiftScreenReader"

if sys.platform == "win32":
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [ctypes.POINTER(DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(DATA_BLOB),
                                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
    _crypt32.CryptUnprotectData.argtypes = [ctypes.POINTER(DATA_BLOB), ctypes.c_void_p, ctypes.POINTER(DATA_BLOB),
                                            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                                            ctypes.POINTER(DATA_BLOB)]
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]


def _blob(data: bytes) -> "DATA_BLOB":
    buffer = ctypes.create_string_buffer(data, len(data))
    return DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))


def _call(function, data: bytes) -> bytes:
    source, entropy, out = _blob(data), _blob(ENTROPY), DATA_BLOB()
    if not function(ctypes.byref(source), None, ctypes.byref(entropy), None, None, 0x1, ctypes.byref(out)):
        raise OSError(f"Windows could not {'encrypt' if function is _crypt32.CryptProtectData else 'decrypt'} "
                      f"the secret (error {ctypes.get_last_error()})")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        _kernel32.LocalFree(out.pbData)


def protect(secret: str) -> str:
    if not secret:
        return ""
    if sys.platform != "win32":
        raise OSError("Secrets can only be stored on Windows.")
    return PREFIX + base64.b64encode(_call(_crypt32.CryptProtectData, secret.encode("utf-8"))).decode()


def unprotect(stored: str) -> str:
    """Decrypt a protect() value; "" if empty or if it can't be decrypted (another user or PC)."""
    if not stored or not stored.startswith(PREFIX) or sys.platform != "win32":
        return ""
    try:
        return _call(_crypt32.CryptUnprotectData, base64.b64decode(stored[len(PREFIX):])).decode("utf-8")
    except (OSError, ValueError):
        return ""
