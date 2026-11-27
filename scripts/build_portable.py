# -*- coding: utf-8 -*-
"""Build, deploy, and create desktop shortcut for the portable WxMemSync package."""
from __future__ import annotations

import argparse
import base64
import os
import shutil
import subprocess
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
        "1. **首次启动**：双击桌面 `WxMemSync` 快捷方式或本目录 `启动WxMemSync.vbs`（调用官方签名 `pythonw.exe` 无黑框运行），右下角出现托盘图标。\n"
        "2. **打开控制台**：右键托盘图标 ->「打开配置面板」，可通过「选择目录…」与「自动识别本机 Syncthing」完成配置。\n"
        "3. **刷新密钥**：若托盘变红，右键点击「刷新微信密钥（需管理员）」并在 UAC 弹窗点是即可。\n"
        "4. **CLI 与 MCP**：运行 `WxMemSync_CLI.bat --help` 查看命令行；或在控制台「5. AI 接入与记忆试搜」一键复制 MCP JSON 配入 Antigravity / WorkBuddy。\n"
        "5. **跨机迁移**：完整指南见 `docs/MIGRATION_GUIDE.md`。\n"
    )
    with open(os.path.join(out_dir, "使用说明.md"), "w", encoding="utf-8") as f:
        f.write(guide)


def build_portable(repo_root: str, out_dir: str, ffmpeg_src: str = DEFAULT_FFMPEG) -> str:
    saved_boot = None
    boot_path = os.path.join(out_dir, "local_bootstrap.json")
    if os.path.isfile(boot_path):
        with open(boot_path, "rb") as f:
            saved_boot = f.read()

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

    if saved_boot is not None:
        with open(boot_path, "wb") as f:
            f.write(saved_boot)

    total_bytes = sum(
        os.path.getsize(os.path.join(r, fn))
        for r, _d, fs in os.walk(out_dir)
        for fn in fs
    )
    print(f"[+] Built portable package at {out_dir} ({total_bytes / (1024 * 1024):.2f} MB)")
    return out_dir


def deploy_portable(src_dir: str, deploy_dir: str, seed_bootstrap: str | None = None) -> str:
    """Copy portable build to deploy_dir while preserving existing local_bootstrap.json."""
    saved_boot = None
    deploy_boot = os.path.join(deploy_dir, "local_bootstrap.json")
    if os.path.isfile(deploy_boot):
        with open(deploy_boot, "rb") as f:
            saved_boot = f.read()
    elif seed_bootstrap and os.path.isfile(seed_bootstrap):
        with open(seed_bootstrap, "rb") as f:
            saved_boot = f.read()

    if os.path.exists(deploy_dir):
        shutil.rmtree(deploy_dir)
    shutil.copytree(
        src_dir,
        deploy_dir,
        ignore=shutil.ignore_patterns("local_bootstrap.json", "__pycache__", "*.pyc", "*.pyo"),
    )
    if saved_boot is not None:
        with open(deploy_boot, "wb") as f:
            f.write(saved_boot)
    print(f"[+] Deployed portable package to {deploy_dir}")
    return deploy_dir


def create_desktop_shortcut(deploy_dir: str, shortcut_name: str = "WxMemSync.lnk") -> str:
    """Create a Desktop .lnk shortcut pointing directly to PSF-signed runtime\\pythonw.exe."""
    desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    if sys.platform == "win32":
        pyw = os.path.join(deploy_dir, "runtime", "pythonw.exe")
        boot = os.path.join(deploy_dir, "local_bootstrap.json")
        args = f'-I -m wxmemsync.service.tray --init --bootstrap "{boot}" --portable-dir "{deploy_dir}"'
        lnk_path = os.path.join(desktop, shortcut_name)
        ps = (
            f'$sh = New-Object -ComObject WScript.Shell\n'
            f'$sc = $sh.CreateShortcut("{lnk_path}")\n'
            f'$sc.TargetPath = "{pyw}"\n'
            f'$sc.Arguments = \'{args}\'\n'
            f'$sc.WorkingDirectory = "{deploy_dir}"\n'
            f'$sc.Description = "WxMemSync 微信记忆同步托盘"\n'
            f'$sc.Save()\n'
        )
        enc = base64.b64encode(ps.encode("utf-16le")).decode("ascii")
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-EncodedCommand", enc],
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        print(f"[+] Created Desktop shortcut: {lnk_path}")
        return lnk_path
    return ""


def main(argv: list[str] | None = None) -> int:
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(description="Build portable WxMemSync distribution")
    ap.add_argument(
        "--out",
        default=os.path.join(repo_root, "dist", "WxMemSync_Portable"),
    )
    ap.add_argument("--ffmpeg", default=DEFAULT_FFMPEG)
    ap.add_argument("--deploy", default="", help="Optional target deployment directory (e.g. D:\\WxMemSync)")
    ap.add_argument("--seed-bootstrap", default="", help="Optional local_bootstrap.json to seed deploy dir")
    ap.add_argument("--desktop-shortcut", action="store_true", help="Create Desktop WxMemSync.lnk")
    args = ap.parse_args(argv)

    built = build_portable(repo_root, args.out, args.ffmpeg)
    target = built
    if args.deploy:
        target = deploy_portable(built, args.deploy, seed_bootstrap=args.seed_bootstrap or None)
    if args.desktop_shortcut:
        create_desktop_shortcut(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
