# -*- coding: utf-8 -*-
"""Native Windows folder picker (zero-dependency PowerShell WinForms) & Explorer launcher."""
from __future__ import annotations

import base64
import os
import subprocess
import sys


def pick_folder(title: str = "选择文件夹", initial_dir: str = "") -> str | None:
    """Open a topmost native Windows FolderBrowserDialog and return the selected path."""
    if sys.platform != "win32":
        return None
    init_clean = os.path.abspath(initial_dir) if initial_dir and os.path.isdir(initial_dir) else ""
    t_b64 = base64.b64encode(title.encode("utf-8")).decode("ascii")
    d_b64 = base64.b64encode(init_clean.encode("utf-8")).decode("ascii")

    ps_script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
        "Add-Type -AssemblyName System.Windows.Forms\n"
        "$title = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + t_b64 + "'))\n"
        "$init = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + d_b64 + "'))\n"
        "$owner = New-Object System.Windows.Forms.Form\n"
        "$owner.TopMost = $true\n"
        "$owner.StartPosition = 'CenterScreen'\n"
        "$owner.Width = 1; $owner.Height = 1\n"
        "$owner.ShowInTaskbar = $false\n"
        "$owner.Opacity = 0\n"
        "$owner.Show()\n"
        "$owner.Activate()\n"
        "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog\n"
        "$dlg.Description = $title\n"
        "$dlg.UseDescriptionForTitle = $true\n"
        "$dlg.ShowNewFolderButton = $true\n"
        "if ($init -and (Test-Path $init)) { $dlg.SelectedPath = $init }\n"
        "$res = $dlg.ShowDialog($owner)\n"
        "$owner.Close(); $owner.Dispose()\n"
        "if ($res -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }\n"
    )
    encoded_cmd = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-STA", "-EncodedCommand", encoded_cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        creationflags=flags,
        timeout=120,
    )
    if proc.returncode != 0:
        return None
    chosen = (proc.stdout or "").strip()
    return chosen if chosen else None


def open_in_explorer(path: str) -> None:
    """Open an existing directory in Windows Explorer."""
    target = os.path.abspath(path or "")
    if not target or not os.path.isdir(target):
        raise FileNotFoundError(f"目录不存在: {path}")
    if sys.platform == "win32":
        os.startfile(target)
