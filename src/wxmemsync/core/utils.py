# -*- coding: utf-8 -*-
"""Shared filesystem, hashing, locking, and Windows attribute utilities."""
from __future__ import annotations

import ctypes
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import socket
import stat
import sys
import time
import uuid

INVALID_FS_RE = re.compile(r'[\\/:*?"<>|\r\n\t\x00-\x1f]')
RESERVED_WIN_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
FILE_ATTRIBUTE_READONLY = 0x1
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF


def is_readonly(path: str) -> bool:
    """Return True if path has the read-only attribute."""
    if not os.path.exists(path):
        return False
    if sys.platform == "win32":
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        if attrs == INVALID_FILE_ATTRIBUTES:
            return False
        return bool(attrs & FILE_ATTRIBUTE_READONLY)
    mode = os.stat(path).st_mode
    return not bool(mode & stat.S_IWRITE)


def set_readonly(path: str) -> None:
    """Mark a file read-only (Windows FILE_ATTRIBUTE_READONLY)."""
    if not os.path.exists(path):
        return
    if sys.platform == "win32":
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        if attrs != INVALID_FILE_ATTRIBUTES and not (attrs & FILE_ATTRIBUTE_READONLY):
            ctypes.windll.kernel32.SetFileAttributesW(
                str(path), attrs | FILE_ATTRIBUTE_READONLY
            )
    else:
        os.chmod(path, stat.S_IREAD)


def clear_readonly(path: str) -> None:
    """Remove read-only attribute from a file if present."""
    if not os.path.exists(path):
        return
    if sys.platform == "win32":
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        if attrs != INVALID_FILE_ATTRIBUTES and (attrs & FILE_ATTRIBUTE_READONLY):
            new_attrs = attrs & ~FILE_ATTRIBUTE_READONLY
            if new_attrs == 0:
                new_attrs = 0x80  # FILE_ATTRIBUTE_NORMAL
            ctypes.windll.kernel32.SetFileAttributesW(str(path), new_attrs)
    else:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)


def atomic_write_bytes(path: str, data: bytes, readonly: bool = False) -> None:
    """Atomically write bytes via temp file + fsync + os.replace."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(path):
        clear_readonly(path)
    os.replace(tmp, path)
    if readonly:
        set_readonly(path)


def atomic_write_text(path: str, text: str, readonly: bool = False) -> None:
    """Atomically write UTF-8 text via temp file + fsync + os.replace."""
    atomic_write_bytes(path, text.encode("utf-8"), readonly=readonly)


def atomic_write_json(path: str, obj: object, indent: int = 2) -> None:
    """Atomically write JSON with UTF-8 encoding."""
    text = json.dumps(obj, ensure_ascii=False, indent=indent) + "\n"
    atomic_write_text(path, text, readonly=False)


def load_json(path: str, default=None):
    """Load JSON file or return default on missing/corrupt file."""
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def safe_name(name: str, maxlen: int = 60) -> str:
    """Sanitize display name into a cross-platform safe directory/file component."""
    cleaned = INVALID_FS_RE.sub("_", (name or "").strip()).strip(" .")
    if not cleaned:
        cleaned = "unknown"
    if cleaned.upper() in RESERVED_WIN_NAMES:
        cleaned = cleaned + "_"
    cleaned = cleaned[:maxlen].rstrip(" .")
    return cleaned or "unknown"


def get_machine_guid_hash() -> str:
    """Return SHA-256 hash of Windows MachineGuid (or host fallback)."""
    raw = ""
    if sys.platform == "win32":
        import winreg
        try:
            access = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography",
                0,
                access,
            ) as k:
                raw = str(winreg.QueryValueEx(k, "MachineGuid")[0] or "").strip()
        except OSError:
            raw = ""
    if not raw:
        raw = f"{socket.gethostname()}:{uuid.getnode()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def generate_device_id() -> str:
    """Generate a readable unique device identifier for this machine."""
    host = safe_name(socket.gethostname() or "WIN", maxlen=20)
    suffix = uuid.uuid4().hex[:6].upper()
    return f"{host}-{suffix}"


def build_msg_uid(
    server_id: int | None,
    create_time: int,
    msg_type: int,
    sender_wxid: str,
    text: str,
) -> str:
    """Build deterministic global message UID across devices."""
    sid = int(server_id or 0)
    if sid > 0:
        return f"svr:{sid}"
    norm = (text or "").strip()
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]
    return f"loc:{int(create_time or 0)}:{int(msg_type or 0)}:{sender_wxid or ''}:{digest}"


def is_pid_alive(pid: int) -> bool:
    """Check whether a local process ID is still active."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not h:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(exit_code)):
                return exit_code.value == 259  # STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class FileLock:
    """Single-instance lockfile context manager with stale PID cleanup."""

    def __init__(self, lock_path: str, stale_seconds: int = 90 * 60):
        self.lock_path = lock_path
        self.stale_seconds = stale_seconds
        self._acquired = False

    def acquire(self) -> bool:
        os.makedirs(os.path.dirname(os.path.abspath(self.lock_path)), exist_ok=True)
        if os.path.exists(self.lock_path):
            stale = False
            try:
                pid = int(open(self.lock_path, "r", encoding="utf-8").read().strip())
                if not is_pid_alive(pid):
                    stale = True
            except (OSError, ValueError):
                stale = True
            if not stale:
                try:
                    if time.time() - os.path.getmtime(self.lock_path) > self.stale_seconds:
                        stale = True
                except OSError:
                    stale = True
            if stale:
                try:
                    os.remove(self.lock_path)
                except OSError:
                    return False
            else:
                return False
        try:
            fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
            self._acquired = True
            return True
        except OSError:
            return False

    def release(self) -> None:
        if self._acquired:
            try:
                os.remove(self.lock_path)
            except OSError:
                pass
            self._acquired = False

    def __enter__(self) -> "FileLock":
        if not self.acquire():
            raise RuntimeError(f"Lock already held: {self.lock_path}")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()


def setup_logger(log_path: str | None = None, name: str = "wxmemsync") -> logging.Logger:
    """Configure a non-sensitive rotating logger."""
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    if log_path:
        os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
        fh = RotatingFileHandler(
            log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    return logger
