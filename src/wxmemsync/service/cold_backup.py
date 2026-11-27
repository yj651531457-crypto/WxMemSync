# -*- coding: utf-8 -*-
"""One-click cold backup to removable drive (events, _media, .stignore, optional portable app)."""
from __future__ import annotations

from datetime import datetime
import os
import shutil

from wxmemsync.core.config import EVENTS_DIR_NAME, MD_SUBDIR_NAME, MEDIA_SUBDIR_NAME

EXCLUDED_PORTABLE_DIRS = {".venv", "__pycache__", ".git", ".pytest_cache", "build", "dist"}
EXCLUDED_PORTABLE_FILES = {"local_bootstrap.json", "local_secrets.json", "wx4_keys.json", "wx4_img_key.txt"}


def _copy_tree_filtered(src: str, dst: str, ignore_dirs: set[str], ignore_files: set[str]) -> tuple[int, int]:
    files_copied = 0
    total_bytes = 0
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in ignore_dirs]
        rel = os.path.relpath(root, src)
        target_dir = dst if rel == "." else os.path.join(dst, rel)
        os.makedirs(target_dir, exist_ok=True)
        for fname in files:
            if fname in ignore_files or fname.endswith((".pyc", ".pyo", ".log", ".tmp")):
                continue
            sp = os.path.join(root, fname)
            dp = os.path.join(target_dir, fname)
            shutil.copy2(sp, dp)
            files_copied += 1
            try:
                total_bytes += os.path.getsize(dp)
            except OSError:
                pass
    return files_copied, total_bytes


def create_cold_backup(
    sync_root: str,
    target_parent_dir: str,
    portable_dir: str | None = None,
) -> dict:
    """Create a clean cold-seed backup directory without rendered MD files or local secrets."""
    if not os.path.isdir(sync_root):
        raise FileNotFoundError(f"同步区目录不存在: {sync_root}")
    if not target_parent_dir:
        raise ValueError("备份目标目录不能为空")
    os.makedirs(target_parent_dir, exist_ok=True)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_root = os.path.join(target_parent_dir, f"WxMemVault_Backup_{stamp}")
    vault_dst = os.path.join(backup_root, "WxMemVault")
    os.makedirs(vault_dst, exist_ok=True)

    files_copied = 0
    total_bytes = 0

    events_src = os.path.join(sync_root, EVENTS_DIR_NAME)
    if os.path.isdir(events_src):
        fc, tb = _copy_tree_filtered(
            events_src,
            os.path.join(vault_dst, EVENTS_DIR_NAME),
            ignore_dirs=set(),
            ignore_files=set(),
        )
        files_copied += fc
        total_bytes += tb

    media_src = os.path.join(sync_root, MD_SUBDIR_NAME, MEDIA_SUBDIR_NAME)
    if os.path.isdir(media_src):
        fc, tb = _copy_tree_filtered(
            media_src,
            os.path.join(vault_dst, MD_SUBDIR_NAME, MEDIA_SUBDIR_NAME),
            ignore_dirs=set(),
            ignore_files=set(),
        )
        files_copied += fc
        total_bytes += tb

    stignore_src = os.path.join(sync_root, ".stignore")
    if os.path.isfile(stignore_src):
        stignore_dst = os.path.join(vault_dst, ".stignore")
        shutil.copy2(stignore_src, stignore_dst)
        files_copied += 1
        total_bytes += os.path.getsize(stignore_dst)

    if portable_dir and os.path.isdir(portable_dir):
        app_dst = os.path.join(backup_root, "WxMemSync_Portable")
        fc, tb = _copy_tree_filtered(
            portable_dir,
            app_dst,
            ignore_dirs=EXCLUDED_PORTABLE_DIRS,
            ignore_files=EXCLUDED_PORTABLE_FILES,
        )
        files_copied += fc
        total_bytes += tb

    return {
        "backup_dir": backup_root,
        "files_copied": files_copied,
        "total_bytes": total_bytes,
    }
