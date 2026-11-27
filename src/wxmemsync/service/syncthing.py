# -*- coding: utf-8 -*-
"""Local Syncthing REST API monitor (127.0.0.1 only) and conflict file scanner."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from .secrets import validate_loopback_url


def _extract_syncthing_homes_from_cmdline(cmdline: str) -> list[str]:
    """Parse -H / -home / --home directory flags from a Syncthing command line."""
    if not cmdline:
        return []
    try:
        tokens = shlex.split(cmdline, posix=False)
    except ValueError:
        tokens = cmdline.split()
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i].strip('"').strip("'")
        if tok in ("-H", "-home", "--home") and i + 1 < len(tokens):
            val = tokens[i + 1].strip('"').strip("'")
            if val:
                out.append(val)
            i += 2
            continue
        m = re.match(r"^(?:-H|-home|--home)=(.+)$", tok)
        if m:
            val = m.group(1).strip('"').strip("'")
            if val:
                out.append(val)
        i += 1
    return out


def _running_syncthing_config_paths() -> list[str]:
    if sys.platform != "win32":
        return []
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process -Filter \"Name='syncthing.exe'\" | Select-Object -ExpandProperty CommandLine",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            creationflags=flags,
            timeout=4,
        )
        paths: list[str] = []
        for line in (r.stdout or "").splitlines():
            for home in _extract_syncthing_homes_from_cmdline(line.strip()):
                paths.append(os.path.join(home, "config.xml"))
        return paths
    except Exception:
        return []


def discover_local_syncthing_config(search_paths: list[str] | None = None) -> dict | None:
    """Discover local Syncthing GUI address & API Key from config.xml."""
    if search_paths is None:
        local_app = os.environ.get("LOCALAPPDATA") or ""
        roaming = os.environ.get("APPDATA") or ""
        search_paths = [
            *_running_syncthing_config_paths(),
            os.path.join(local_app, "Syncthing", "config.xml"),
            os.path.join(roaming, "Syncthing", "config.xml"),
        ]
    for cfg_path in search_paths:
        if not cfg_path or not os.path.isfile(cfg_path):
            continue
        try:
            tree = ET.parse(cfg_path)
            root = tree.getroot()
            gui = root.find("gui")
            if gui is None:
                continue
            addr_el = gui.find("address")
            key_el = gui.find("apikey")
            raw_addr = (addr_el.text if addr_el is not None and addr_el.text else "127.0.0.1:8384").strip()
            api_key = (key_el.text if key_el is not None and key_el.text else "").strip()
            if not api_key:
                continue
            tls = (gui.attrib.get("tls") or "").lower() == "true"
            scheme = "https" if tls else "http"
            host_port = raw_addr.replace("0.0.0.0:", "127.0.0.1:").replace("[::]:", "127.0.0.1:")
            if host_port.startswith(":"):
                host_port = "127.0.0.1" + host_port
            url = validate_loopback_url(f"{scheme}://{host_port}")
            return {"url": url, "api_key": api_key, "config_path": cfg_path}
        except Exception:
            continue
    return None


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
