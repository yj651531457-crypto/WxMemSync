# -*- coding: utf-8 -*-
"""Build the zero-install portable WxMemSync package with official Python Embedded."""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import urllib.request
import zipfile

EMBED_URL = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip"
EMBED_ZIP_NAME = "python-3.12.10-embed-amd64.zip"
DEFAULT_FFMPEG = r"C:\Users\Administrator\WorkBuddy\2026-11-18-14-57-08\WeChatMsg-4x\app\resources\ffmpeg.exe"
REQUIRED_SITE_PKGS = ("Cryptodome", "zstandard", "PIL", "pystray", "six")


def _download_embed_zip(cache_dir: str) -> str:
    os.makedirs(cache_dir, exist_ok=True)
    zip_path = os.path.join(cache_dir, EMBED_ZIP_NAME)
    if os.path.isfile(zip_path) and os.path.getsize(zip_path) > 5 * 1024 * 1024:
        print(f"[*] Reusing cached {zip_path}")
        return zip_path
    print(f"[*] Downloading {EMBED_URL} ...")
    req = urllib.request.Request(EMBED_URL, headers={"User-Agent": "WxMemSync-Builder/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(zip_path + ".tmp", "wb") as f:
        shutil.copyfileobj(resp, f)
    os.replace(zip_path + ".tmp", zip_path)
    print(f"[+] Downloaded {os.path.getsize(zip_path) / (1024 * 1024):.2f} MB")
    return zip_path


def _copy_site_packages(venv_site: str, dst_site: str) -> None:
    os.makedirs(dst_site, exist_ok=True)
    for entry in os.listdir(venv_site):
        low = entry.lower()
        match = any(
            entry == pkg
            or entry == f"{pkg}.py"
            or low.startswith(pkg.lower() + "-")
            or low.startswith(pkg.lower() + "_")
            for pkg in REQUIRED_SITE_PKGS
        )
        if not match:
            continue
        sp = os.path.join(venv_site, entry)
        dp = os.path.join(dst_site, entry)
        if os.path.isdir(sp):
            shutil.copytree(
                sp,
                dp,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
                dirs_exist_ok=True,
            )
        else:
            shutil.copy2(sp, dp)


def _patch_pth(runtime_dir: str) -> None:
    pth_files = [f for f in os.listdir(runtime_dir) if f.endswith("._pth")]
    if not pth_files:
        raise RuntimeError("No ._pth file found in embedded Python runtime")
    pth_path = os.path.join(runtime_dir, pth_files[0])
    content = (
        "python312.zip\n"
        ".\n"
        "Lib\\site-packages\n"
        "..\\src\n"
        "import site\n"
    )
    with open(pth_path, "w", encoding="utf-8") as f:
        f.write(content)


def _write_launchers(out_dir: str) -> None:
    vbs = (
        'Set fso = CreateObject("Scripting.FileSystemObject")\r\n'
        'appDir = fso.GetParentFolderName(WScript.ScriptFullName)\r\n'
        'Set sh = CreateObject("WScript.Shell")\r\n'
        'pyw = fso.BuildPath(appDir, "runtime\\pythonw.exe")\r\n'
        'boot = fso.BuildPath(appDir, "local_bootstrap.json")\r\n'
        'cmd = """" & pyw & """ -I -m wxmemsync.service.tray --init --bootstrap """ & boot & """ --portable-dir """ & appDir & """"\r\n'
        'sh.Run cmd, 0, False\r\n'
    )
    with open(os.path.join(out_dir, "启动WxMemSync.vbs"), "w", encoding="gbk") as f:
        f.write(vbs)

    cli_bat = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        'set "APP=%~dp0"\r\n'
        'if "%APP:~-1%"=="\\" set "APP=%APP:~0,-1%"\r\n'
        'if not defined WXMEM_BOOTSTRAP set "WXMEM_BOOTSTRAP=%APP%\\local_bootstrap.json"\r\n'
        '"%APP%\\runtime\\python.exe" -I -X utf8 -m wxmemsync.mcp_server.cli %*\r\n'
    )
    with open(os.path.join(out_dir, "WxMemSync_CLI.bat"), "w", encoding="ascii") as f:
        f.write(cli_bat)

    mcp_bat = (
        "@echo off\r\n"
        'set "APP=%~dp0"\r\n'
        'if "%APP:~-1%"=="\\" set "APP=%APP:~0,-1%"\r\n'
        'if not defined WXMEM_BOOTSTRAP set "WXMEM_BOOTSTRAP=%APP%\\local_bootstrap.json"\r\n'
        '"%APP%\\runtime\\python.exe" -I -X utf8 -m wxmemsync.mcp_server.server %*\r\n'
    )
    with open(os.path.join(out_dir, "WxMemSync_MCP.bat"), "w", encoding="ascii") as f:
        f.write(mcp_bat)

    guide = (
        "# WxMemSync 绿色便携版使用说明\n\n"
        "1. **首次启动**：双击 `启动WxMemSync.vbs`（调用官方签名 `pythonw.exe` 无黑框运行），右下角出现托盘图标。\n"
        "2. **打开控制台**：右键托盘图标 ->「打开配置面板」，在网页端设置本机私有目录、同步区目录与 Syncthing API。\n"
        "3. **刷新密钥**：若托盘变红，右键点击「刷新微信密钥（需管理员）」并在 UAC 弹窗点是即可。\n"
        "4. **CLI 与 MCP**：运行 `WxMemSync_CLI.bat --help` 查看命令行；将 `WxMemSync_MCP.bat` 配入 Antigravity / WorkBuddy 作为 stdio MCP Server。\n"
        "5. **跨机迁移**：完整指南见 `docs/MIGRATION_GUIDE.md`。\n"
    )
    with open(os.path.join(out_dir, "使用说明.md"), "w", encoding="utf-8") as f:
        f.write(guide)


def build_portable(repo_root: str, out_dir: str, ffmpeg_src: str = DEFAULT_FFMPEG) -> str:
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir, exist_ok=True)

    runtime_dir = os.path.join(out_dir, "runtime")
    cache_dir = os.path.join(repo_root, "build")
    zip_path = _download_embed_zip(cache_dir)
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(runtime_dir)

    _patch_pth(runtime_dir)

    venv_site = os.path.join(repo_root, ".venv", "Lib", "site-packages")
    if not os.path.isdir(venv_site):
        raise RuntimeError(f"Missing venv site-packages: {venv_site}")
    _copy_site_packages(venv_site, os.path.join(runtime_dir, "Lib", "site-packages"))

    if ffmpeg_src and os.path.isfile(ffmpeg_src):
        shutil.copy2(ffmpeg_src, os.path.join(runtime_dir, "ffmpeg.exe"))
        print(f"[+] Bundled ffmpeg.exe ({os.path.getsize(ffmpeg_src)/(1024*1024):.2f} MB)")
    else:
        print("[!] Warning: ffmpeg.exe not found; wxgf decoding will require ffmpeg in PATH")

    shutil.copytree(
        os.path.join(repo_root, "src"),
        os.path.join(out_dir, "src"),
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    shutil.copytree(
        os.path.join(repo_root, "docs"),
        os.path.join(out_dir, "docs"),
    )
    shutil.copy2(os.path.join(repo_root, "README.md"), os.path.join(out_dir, "README.md"))
    _write_launchers(out_dir)

    total_bytes = sum(
        os.path.getsize(os.path.join(r, fn))
        for r, _d, fs in os.walk(out_dir)
        for fn in fs
    )
    print(f"[+] Built portable package at {out_dir} ({total_bytes / (1024 * 1024):.2f} MB)")
    return out_dir


def main(argv: list[str] | None = None) -> int:
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(description="Build portable WxMemSync distribution")
    ap.add_argument(
        "--out",
        default=os.path.join(repo_root, "dist", "WxMemSync_Portable"),
    )
    ap.add_argument("--ffmpeg", default=DEFAULT_FFMPEG)
    args = ap.parse_args(argv)
    build_portable(repo_root, args.out, args.ffmpeg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
