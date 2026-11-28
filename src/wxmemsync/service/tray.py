# -*- coding: utf-8 -*-
"""Windows system tray application with 4-color live icon, IPC focus, and Web UI."""
from __future__ import annotations

import argparse
import ctypes
import os
import sys
import traceback
import webbrowser

from PIL import Image, ImageDraw
import pystray

from wxmemsync.core.config import BootstrapConfig, VaultMeta
from wxmemsync.core.utils import atomic_write_json, is_pid_alive, load_json
from wxmemsync.wx4 import paths as wx4_paths

from .autostart import is_autostart_enabled, set_autostart
from .key_helper import launch_elevated_key_refresh
from .scheduler import (
    ServiceSnapshot,
    SyncScheduler,
    acquire_app_mutex,
    release_app_mutex,
)
from .web_ui import LocalWebConsole

COLOR_RGB = {
    "green": (22, 163, 74, 255),
    "blue": (37, 99, 235, 255),
    "yellow": (217, 119, 6, 255),
    "red": (220, 38, 38, 255),
}


def create_tray_image(color_name: str) -> Image.Image:
    """Draw a crisp 64x64 circular tray badge for the given state color."""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    rgba = COLOR_RGB.get(color_name, COLOR_RGB["green"])
    draw.ellipse((4, 4, 60, 60), fill=rgba, outline=(255, 255, 255, 230), width=4)
    draw.ellipse((22, 22, 42, 42), fill=(255, 255, 255, 220))
    return img


def _ipc_path(bootstrap_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(bootstrap_path)), ".tray_ipc.json")


def _try_open_existing_console(bootstrap_path: str) -> bool:
    info = load_json(_ipc_path(bootstrap_path), default={}) or {}
    pid = int(info.get("pid") or 0)
    url = str(info.get("url") or "")
    if pid and url and is_pid_alive(pid):
        webbrowser.open(url)
        return True
    return False


def _show_error_dialog(title: str, body: str) -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.MessageBoxW(None, body, title, 0x10)
            return
        except Exception:
            pass
    sys.stderr.write(f"[{title}] {body}\n")


class WxMemSyncTrayApp:
    """System tray host controlling SyncScheduler and on-demand LocalWebConsole."""

    def __init__(
        self,
        bootstrap_path: str,
        init_if_empty: bool = False,
        portable_dir: str | None = None,
        silent: bool = False,
    ):
        self.bootstrap_path = bootstrap_path
        self.init_if_empty = init_if_empty
        self.portable_dir = portable_dir
        self.silent = silent
        self._last_alert_key = ""
        self._icon: pystray.Icon | None = None
        self.scheduler = SyncScheduler(
            bootstrap_path=bootstrap_path,
            on_status_change=self._on_status_change,
            init_if_empty=init_if_empty,
        )
        self.console = LocalWebConsole(
            bootstrap_path=bootstrap_path,
            scheduler=self.scheduler,
            portable_dir=portable_dir,
        )

    def _on_status_change(self, snap: ServiceSnapshot) -> None:
        if not self._icon:
            return
        self._icon.icon = create_tray_image(snap.color)
        self._icon.title = f"WxMemSync - {snap.summary}"[:60]
        if snap.color in ("red", "yellow"):
            key = f"{snap.color}:{snap.summary}"
            if key != self._last_alert_key:
                self._last_alert_key = key
                try:
                    self._icon.notify(snap.summary, "WxMemSync 提醒")
                except Exception:
                    pass
        else:
            self._last_alert_key = ""

    def _open_console(self, _icon=None, _item=None) -> None:
        url = self.console.start()
        atomic_write_json(_ipc_path(self.bootstrap_path), {"pid": os.getpid(), "url": url})
        webbrowser.open(url)

    def _open_vault_dir(self, _icon=None, _item=None) -> None:
        cfg = BootstrapConfig.load_or_init(self.bootstrap_path)
        target = cfg.md_output_root if os.path.isdir(cfg.md_output_root) else cfg.sync_root
        if os.path.isdir(target) and sys.platform == "win32":
            os.startfile(target)

    def _refresh_key(self, _icon=None, _item=None) -> None:
        cfg = BootstrapConfig.load_or_init(self.bootstrap_path)
        meta = VaultMeta.load(cfg.events_root())
        acc = None
        try:
            acc = wx4_paths.find_account()
        except Exception:
            acc = None
        owner_wxid = meta.owner_wxid if meta else (acc or {}).get("wxid", "")
        launch_elevated_key_refresh(self.bootstrap_path, owner_wxid)

    def _toggle_autostart(self, _icon=None, _item=None) -> None:
        cur = is_autostart_enabled()
        set_autostart(not cur, self.bootstrap_path, portable_dir=self.portable_dir)

    def _quit(self, icon, _item=None) -> None:
        self.scheduler.stop()
        self.console.stop()
        try:
            os.remove(_ipc_path(self.bootstrap_path))
        except OSError:
            pass
        icon.stop()

    def run(self) -> int:
        mutex = acquire_app_mutex()
        if not mutex:
            if not self.silent:
                _try_open_existing_console(self.bootstrap_path)
            return 0
        try:
            cfg = BootstrapConfig.load_or_init(self.bootstrap_path)
            url = self.console.start()
            atomic_write_json(_ipc_path(self.bootstrap_path), {"pid": os.getpid(), "url": url})

            menu = pystray.Menu(
                pystray.MenuItem(
                    lambda _i: f"状态: {self.scheduler.snapshot().summary}",
                    lambda _i, _it: None,
                    enabled=False,
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("立即同步", lambda _i, _it: self.scheduler.trigger_now()),
                pystray.MenuItem("刷新微信密钥（需管理员）", self._refresh_key),
                pystray.MenuItem("打开配置面板", self._open_console, default=True),
                pystray.MenuItem("打开 Obsidian 聊天目录", self._open_vault_dir),
                pystray.MenuItem(
                    "开机静默自启",
                    self._toggle_autostart,
                    checked=lambda _i: is_autostart_enabled(),
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出", self._quit),
            )
            self._icon = pystray.Icon(
                "WxMemSync",
                create_tray_image("blue"),
                "WxMemSync - 初始化中",
                menu,
            )

            def _setup(icon):
                icon.visible = True
                self.scheduler.start()
                if (not self.silent) or cfg.cloned_detected:
                    webbrowser.open(url)

            self._icon.run(setup=_setup)
            return 0
        finally:
            try:
                os.remove(_ipc_path(self.bootstrap_path))
            except OSError:
                pass
            release_app_mutex(mutex)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="WxMemSync system tray daemon")
    ap.add_argument(
        "--bootstrap",
        default=os.path.join(os.getcwd(), "local_bootstrap.json"),
    )
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--portable-dir", default="")
    ap.add_argument("--silent", action="store_true", help="Do not auto-open browser on launch")
    args = ap.parse_args(argv)
    try:
        app = WxMemSyncTrayApp(
            bootstrap_path=args.bootstrap,
            init_if_empty=args.init,
            portable_dir=args.portable_dir or None,
            silent=args.silent,
        )
        return app.run()
    except Exception as exc:
        err_txt = traceback.format_exc()
        crash_p = os.path.join(os.path.dirname(os.path.abspath(args.bootstrap)), "crash.log")
        try:
            with open(crash_p, "w", encoding="utf-8") as f:
                f.write(err_txt)
        except OSError:
            pass
        _show_error_dialog(
            "WxMemSync 启动失败",
            f"启动过程中发生异常：{exc}\n\n详细日志已保存至：{crash_p}",
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
