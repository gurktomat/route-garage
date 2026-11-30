"""
Session storage for Rivian tokens.

Windows: the session file is encrypted with DPAPI (CurrentUser scope) — the
same mechanism Chrome/Edge use for saved passwords. Only your Windows login
on this PC can decrypt it. Other platforms: plain JSON with 0600 permissions.

The file lives in %LOCALAPPDATA%\\route-garage\\session.bin — deliberately
OUTSIDE the project folder, so it can never be committed to git.

Your Rivian password is never stored. Only the session tokens are.
If you set up email alerts, that email account's app password is stored the
same way, in email.bin next to it.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"

APP_DIR = (
    Path(os.environ["LOCALAPPDATA"]) / "route-garage"
    if IS_WINDOWS and os.environ.get("LOCALAPPDATA")
    else Path.home() / ".local" / "share" / "route-garage"
)
SESSION_FILE = APP_DIR / "session.bin"
EMAIL_FILE = APP_DIR / "email.bin"  # alert email settings, incl. app password


# --- Windows DPAPI via ctypes (no extra dependency) -------------------------
if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _PBLOB = ctypes.POINTER(_DATA_BLOB)

    _crypt32.CryptProtectData.argtypes = [
        _PBLOB, wintypes.LPCWSTR, _PBLOB, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, _PBLOB,
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        _PBLOB, ctypes.c_void_p, _PBLOB, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, _PBLOB,
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    _CRYPTPROTECT_UI_FORBIDDEN = 0x1

    def _blob_in(data: bytes):
        buf = ctypes.create_string_buffer(data, len(data))
        blob = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        return blob, buf  # keep buf alive while blob is in use

    def _protect(data: bytes) -> bytes:
        blob, _buf = _blob_in(data)
        out = _DATA_BLOB()
        if not _crypt32.CryptProtectData(
            ctypes.byref(blob), "route-garage", None, None, None,
            _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out),
        ):
            raise ctypes.WinError()
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))

    def _unprotect(data: bytes) -> bytes:
        blob, _buf = _blob_in(data)
        out = _DATA_BLOB()
        if not _crypt32.CryptUnprotectData(
            ctypes.byref(blob), None, None, None, None,
            _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out),
        ):
            raise ctypes.WinError()
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


# --- Public API --------------------------------------------------------------
def _save(path: Path, data: dict) -> Path:
    APP_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not IS_WINDOWS:
        os.chmod(APP_DIR, 0o700)
    raw = json.dumps(data).encode("utf-8")
    payload = _protect(raw) if IS_WINDOWS else raw
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(payload)
    if not IS_WINDOWS:
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def _load(path: Path) -> dict | None:
    if not path.exists():
        return None
    data = path.read_bytes()
    raw = _unprotect(data) if IS_WINDOWS else data
    return json.loads(raw.decode("utf-8"))


def save_session(session: dict) -> Path:
    return _save(SESSION_FILE, session)


def load_session() -> dict | None:
    return _load(SESSION_FILE)


def clear_session() -> None:
    SESSION_FILE.unlink(missing_ok=True)


def save_email_settings(settings: dict) -> Path:
    return _save(EMAIL_FILE, settings)


def load_email_settings() -> dict | None:
    return _load(EMAIL_FILE)


def clear_email_settings() -> None:
    EMAIL_FILE.unlink(missing_ok=True)
