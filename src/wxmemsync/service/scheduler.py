# -*- coding: utf-8 -*-
"""Background single-instance scheduler and 4-color tray status state machine."""
from __future__ import annotations

import ctypes
from dataclasses import asdict, dataclass, field
import os
import sys
import threading
import time

from wxmemsync.core.config import BootstrapConfig, VaultMeta
from wxmemsync.core.pipeline import SyncEngine, SyncResult
from wxmemsync.wx4 import key as wx4_key
from wxmemsync.wx4 import paths as wx4_paths

from .secrets import LocalSecrets
from .syncthing import SyncthingMonitor, SyncthingStatus


def acquire_app_mutex(name: str = r"Local\WxMemSync_Tray_Singleton"):
    """Acquire a Windows Named Mutex; returns handle or None if already running."""
    if sys.platform != "win32":
        return object()
    h = ctypes.windll.kernel32.CreateMutexW(None, False, name)
    if not h:
        return None
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        ctypes.windll.kernel32.CloseHandle(h)
        return None
    return h


def release_app_mutex(handle) -> None:
    if sys.platform == "win32" and handle:
        try:
            ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass


@dataclass
class ServiceSnapshot:
    color: str = "green"  # green | blue | yellow | red
    syncing: bool = False
    summary: str = "等待首次同步"
    last_sync_at: int = 0
    cloned_detected: bool = False
    last_result: dict = field(default_factory=dict)
    syncthing: dict = field(default_factory=dict)


class SyncScheduler:
    """Single-worker background scheduler: syncs on startup, then every interval."""

    def __init__(
        self,
        bootstrap_path: str,
        on_status_change=None,
        init_if_empty: bool = False,
        include_media_dbs: bool = False,
    ):
        self.bootstrap_path = bootstrap_path
        self.on_status_change = on_status_change
        self.init_if_empty = init_if_empty
        self.include_media_dbs = include_media_dbs

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._run_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._snapshot = ServiceSnapshot()

    def snapshot(self) -> ServiceSnapshot:
        with self._state_lock:
            return ServiceSnapshot(**asdict(self._snapshot))

    def _emit(self, snap: ServiceSnapshot) -> None:
        with self._state_lock:
            self._snapshot = snap
        if self.on_status_change:
            try:
                self.on_status_change(snap)
            except Exception:
                pass

    def _check_syncthing(self, cfg: BootstrapConfig, owner_wxid: str) -> SyncthingStatus:
        api_key = ""
        if owner_wxid:
            api_key = LocalSecrets.load(cfg.private_account_dir(owner_wxid)).syncthing_api_key
        try:
            mon = SyncthingMonitor(cfg.syncthing_url, api_key, cfg.sync_root)
            return mon.check()
        except Exception as exc:
            return SyncthingStatus(configured=bool(api_key), online=False, error=str(exc))

    def _evaluate_color(
        self,
        res: SyncResult,
        st: SyncthingStatus,
        cloned_detected: bool,
        weixin_online: bool = True,
    ) -> tuple[str, str]:
        if res.key_refresh_needed or res.status == "key_needed":
            return "red", "需要刷新微信密钥（请点击托盘刷新或手动导入）"
        if res.status == "circuit_breaker":
            return "yellow", res.message or "数据目录路径异常，已安全熔断"
        if res.status == "account_mismatch":
            return "yellow", res.message or "检测到非主力微信号，已暂停采集"
        if st.conflicts:
            return "yellow", f"检测到 {len(st.conflicts)} 个 Syncthing 冲突文件"
        if st.configured and (not st.online or st.error):
            return "yellow", st.error or "Syncthing 离线"
        if cloned_detected:
            return "yellow", "检测到迁移至新电脑，请确认目录配置"
        if not res.ok:
            return "yellow", res.message or "降级运行"
        if not weixin_online:
            return "green", f"同步正常 · 微信未运行（{res.elapsed_sec:.1f}s）"
        return "green", f"同步正常（{res.elapsed_sec:.1f}s）"

    def run_once_blocking(self) -> ServiceSnapshot:
        """Execute a single sync + Syncthing check synchronously."""
        with self._run_lock:
            cfg = BootstrapConfig.load_or_init(self.bootstrap_path)
            cur = self.snapshot()
            cur.syncing = True
            cur.color = "blue"
            cur.summary = "正在增量同步…"
            cur.cloned_detected = cfg.cloned_detected
            self._emit(cur)

            engine = SyncEngine(
                bootstrap_path=self.bootstrap_path,
                init_if_empty=self.init_if_empty,
                include_media_dbs=self.include_media_dbs,
            )
            res = engine.run_cycle()

            meta = VaultMeta.load(cfg.events_root())
            acc = None
            try:
                acc = wx4_paths.find_account()
            except Exception:
                acc = None
            owner_wxid = meta.owner_wxid if meta else (acc or {}).get("wxid", "")
            st = self._check_syncthing(cfg, owner_wxid)
            try:
                wx_online = bool(wx4_key.find_weixin_processes())
            except Exception:
                wx_online = False
            color, summary = self._evaluate_color(
                res, st, cfg.cloned_detected, weixin_online=wx_online
            )

            snap = ServiceSnapshot(
                color=color,
                syncing=False,
                summary=summary,
                last_sync_at=int(time.time()),
                cloned_detected=cfg.cloned_detected,
                last_result=asdict(res),
                syncthing=asdict(st),
            )
            self._emit(snap)
            return snap

    def trigger_now(self) -> None:
        """Coalescing trigger to wake up background loop for an immediate sync."""
        self._wake_event.set()

    def _loop(self) -> None:
        # Run immediately on startup
        self.run_once_blocking()
        while not self._stop_event.is_set():
            try:
                cfg = BootstrapConfig.load_or_init(self.bootstrap_path)
                interval = max(1, int(cfg.sync_interval_minutes or 15)) * 60
            except Exception:
                interval = 15 * 60
            woke = self._wake_event.wait(timeout=interval)
            if self._stop_event.is_set():
                break
            if woke:
                self._wake_event.clear()
            self.run_once_blocking()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="WxMemSyncScheduler", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
