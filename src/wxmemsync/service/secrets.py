# -*- coding: utf-8 -*-
"""Local-only secret store and strict 127.0.0.1 loopback validation."""
from __future__ import annotations

import os
from urllib.parse import urlparse

from wxmemsync.core.utils import atomic_write_json, load_json

ALLOWED_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def validate_loopback_url(url: str) -> str:
    """Validate that a local service URL points strictly to loopback."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Syncthing URL 不能为空")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"不支持的协议 {parsed.scheme!r}，仅允许 http/https")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_LOOPBACK_HOSTS:
        raise ValueError(
            f"零外网安全拦截：禁止访问非本机地址 {host!r}（仅允许 127.0.0.1 / localhost）"
        )
    return raw.rstrip("/")


class LocalSecrets:
    """Manage local_secrets.json inside local_private_dir (never synced)."""

    def __init__(self, path: str, syncthing_api_key: str = ""):
        self.path = path
        self.syncthing_api_key = syncthing_api_key

    @classmethod
    def load(cls, private_account_dir: str) -> "LocalSecrets":
        p = os.path.join(private_account_dir, "local_secrets.json")
        data = load_json(p, default={}) or {}
        return cls(path=p, syncthing_api_key=str(data.get("syncthing_api_key") or ""))

    def save(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        atomic_write_json(self.path, {"syncthing_api_key": self.syncthing_api_key})
