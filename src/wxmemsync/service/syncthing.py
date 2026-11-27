# -*- coding: utf-8 -*-
"""Local Syncthing REST API monitor (127.0.0.1 only) and conflict file scanner."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from .secrets import validate_loopback_url


@dataclass
class SyncthingStatus:
    configured: bool = False
    online: bool = False
    folder_id: str = ""
    folder_state: str = ""
    completion_pct: float = 100.0
    connected_peers: int = 0
    total_peers: int = 0
    conflicts: list[str] = field(default_factory=list)
    error: str = ""


def scan_sync_conflicts(sync_root: str, limit: int = 100) -> list[str]:
    """Scan sync_root for Syncthing .sync-conflict- files, excluding .stversions."""
    if not sync_root or not os.path.isdir(sync_root):
        return []
    hits: list[str] = []
    for root, dirs, files in os.walk(sync_root):
        dirs[:] = [d for d in dirs if d not in (".stversions", ".stfolder")]
        for fname in files:
            if ".sync-conflict-" in fname:
                full = os.path.join(root, fname)
                hits.append(os.path.relpath(full, sync_root).replace("\\", "/"))
                if len(hits) >= limit:
                    return hits
    return hits


def _norm_folder_path(p: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(p or "")))


class SyncthingMonitor:
    """Queries local Syncthing REST API over loopback and checks for sync conflicts."""

    def __init__(self, base_url: str, api_key: str, sync_root: str, timeout: float = 2.0):
        self.base_url = validate_loopback_url(base_url) if (base_url or "").strip() else ""
        self.api_key = (api_key or "").strip()
        self.sync_root = sync_root
        self.timeout = timeout

    def _get_json(self, path: str):
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers={"X-API-Key": self.api_key},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def check(self) -> SyncthingStatus:
        conflicts = scan_sync_conflicts(self.sync_root)
        if not self.base_url or not self.api_key:
            return SyncthingStatus(
                configured=False,
                online=False,
                conflicts=conflicts,
                error="未配置 Syncthing API Key",
            )
        try:
            ping = self._get_json("/rest/system/ping")
            if (ping or {}).get("ping") != "pong":
                return SyncthingStatus(
                    configured=True,
                    online=False,
                    conflicts=conflicts,
                    error="Syncthing ping 响应异常",
                )
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            return SyncthingStatus(
                configured=True,
                online=False,
                conflicts=conflicts,
                error=f"Syncthing 未响应: {exc}",
            )

        status = SyncthingStatus(configured=True, online=True, conflicts=conflicts)
        try:
            conns = self._get_json("/rest/system/connections") or {}
            peers = (conns.get("connections") or {})
            status.total_peers = len(peers)
            status.connected_peers = sum(1 for v in peers.values() if v.get("connected"))
        except Exception:
            pass

        try:
            folders = self._get_json("/rest/config/folders") or []
            target = _norm_folder_path(self.sync_root)
            matched_id = ""
            for f in folders:
                fp = _norm_folder_path(f.get("path") or "")
                if fp and (fp == target or target.startswith(fp + os.sep)):
                    matched_id = f.get("id") or ""
                    break
            if matched_id:
                status.folder_id = matched_id
                q = urllib.parse.urlencode({"folder": matched_id})
                db_st = self._get_json(f"/rest/db/status?{q}") or {}
                status.folder_state = str(db_st.get("state") or "")
                need_b = float(db_st.get("needBytes") or 0)
                global_b = float(db_st.get("globalBytes") or 0)
                if global_b > 0:
                    status.completion_pct = max(0.0, min(100.0, (1.0 - need_b / global_b) * 100.0))
                if db_st.get("errors"):
                    status.error = f"Syncthing 文件夹报错 ({db_st.get('errors')} 项)"
        except Exception as exc:
            status.error = f"读取 Syncthing 文件夹状态失败: {exc}"

        return status
