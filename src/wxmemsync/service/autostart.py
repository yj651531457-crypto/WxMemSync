# -*- coding: utf-8 -*-
"""Windows HKCU Run registry autostart helper (non-elevated pythonw)."""
from __future__ import annotations

import os
import sys

RUN_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_VALUE_NAME = "WxMemSync"


def build_autostart_command(
    bootstrap_path: str,
    pythonw_exe: str | None = None,
    portable_dir: str | None = None,
) -> str:
    """Build silent isolated pythonw command line for HKCU Run."""
    exe = pythonw_exe or sys.executable
    if exe.lower().endswith("python.exe"):
        cand = exe[:-len("python.exe")] + "pythonw.exe"
        if os.path.isfile(cand):
            exe = cand
    boot = os.path.abspath(bootstrap_path)
    cmd = f'"{exe}" -I -m wxmemsync.service.tray --silent --init --bootstrap "{boot}"'
    if portable_dir:
        cmd += f' --portable-dir "{os.path.abspath(portable_dir)}"'
    return cmd


def is_autostart_enabled(
    value_name: str = APP_VALUE_NAME,
    subkey: str = RUN_SUBKEY,
) -> bool:
    if sys.platform != "win32":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, value_name)
            return bool(str(val).strip())
    except OSError:
        return False


def set_autostart(
    enabled: bool,
    bootstrap_path: str,
    value_name: str = APP_VALUE_NAME,
    subkey: str = RUN_SUBKEY,
    pythonw_exe: str | None = None,
    portable_dir: str | None = None,
) -> bool:
    if sys.platform != "win32":
        return False
    import winreg
    if enabled:
        cmd = build_autostart_command(
            bootstrap_path, pythonw_exe=pythonw_exe, portable_dir=portable_dir
        )
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey) as k:
            winreg.SetValueEx(k, value_name, 0, winreg.REG_SZ, cmd)
        return True
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, value_name)
    except FileNotFoundError:
        pass
    return False
