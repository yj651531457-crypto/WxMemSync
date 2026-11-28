# -*- coding: utf-8 -*-
"""One-click incremental/full cold backup to removable drive (events, _media, .stignore, optional portable app)."""
from __future__ import annotations

from datetime import datetime
import os
import shutil

from wxmemsync.core.config import EVENTS_DIR_NAME, MD_SUBDIR_NAME, MEDIA_SUBDIR_NAME
from wxmemsync.core.utils import atomic_write_json, clear_readonly

EXCLUDED_PORTABLE_DIRS = {".venv", "__pycache__", ".git", ".pytest_cache", "build", "dist"}
EXCLUDED_PORTABLE_FILES = {
    "local_bootstrap.json",
    "local_secrets.json",
    "wx4_keys.json",
    "wx4_img_key.txt",
    ".tray_ipc.json",
}


def _should_skip_existing(sp: str, dp: str, content_addressed: bool = False) -> tuple[bool, int]:
    """Return (should_skip, dst_size) when target exists and matches source."""
    if not os.path.isfile(dp):
        return False, 0
    try:
        src_st = os.stat(sp)
        dst_st = os.stat(dp)
    except OSError:
        return False, 0
    if src_st.st_size != dst_st.st_size:
        return False, 0
    if content_addressed:
        return True, dst_st.st_size
    if int(src_st.st_mtime) == int(dst_st.st_mtime):
        return True, dst_st.st_size
    return False, 0


def _copy_single_file(
    sp: str,
    dp: str,
    incremental: bool = True,
    content_addressed: bool = False,
) -> tuple[bool, int]:
    """Copy one file if needed. Returns (was_copied, byte_size)."""
    if incremental:
        skip, skipped_sz = _should_skip_existing(sp, dp, content_addressed=content_addressed)
        if skip:
            return False, skipped_sz
    os.makedirs(os.path.dirname(dp), exist_ok=True)
    if os.path.exists(dp):
        clear_readonly(dp)
    shutil.copy2(sp, dp)
    try:
        sz = os.path.getsize(dp)
    except OSError:
        sz = 0
    return True, sz


def _copy_tree_filtered(
    src: str,
    dst: str,
    ignore_dirs: set[str],
    ignore_files: set[str],
    incremental: bool = True,
    content_addressed: bool = False,
    content_addressed_segments: bool = False,
) -> tuple[int, int, int, int]:
    files_copied = 0
    files_skipped = 0
    total_bytes = 0
    skipped_bytes = 0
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
            is_ca = content_addressed or (
                content_addressed_segments and fname.startswith("seg_") and fname.endswith(".jsonl")
            )
            copied, sz = _copy_single_file(sp, dp, incremental=incremental, content_addressed=is_ca)
            if copied:
                files_copied += 1
                total_bytes += sz
            else:
                files_skipped += 1
                skipped_bytes += sz
    return files_copied, files_skipped, total_bytes, skipped_bytes


def create_cold_backup(
    sync_root: str,
    target_parent_dir: str,
    portable_dir: str | None = None,
    full_snapshot: bool = False,
) -> dict:
    """Create or incrementally update a cold-seed backup directory (never deletes existing backup files)."""
    if not os.path.isdir(sync_root):
        raise FileNotFoundError(f"同步区目录不存在: {sync_root}")
    if not target_parent_dir:
        raise ValueError("备份目标目录不能为空")
    norm_target = os.path.abspath(target_parent_dir)
    os.makedirs(norm_target, exist_ok=True)

    if full_snapshot:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_root = os.path.join(norm_target, f"WxMemVault_Backup_{stamp}")
    else:
        if os.path.basename(norm_target) == "WxMemVault_Backup":
            backup_root = norm_target
        else:
            backup_root = os.path.join(norm_target, "WxMemVault_Backup")

    incremental = not full_snapshot
    vault_dst = os.path.join(backup_root, "WxMemVault")
    os.makedirs(vault_dst, exist_ok=True)

    files_copied = 0
    files_skipped = 0
    total_bytes = 0
    skipped_bytes = 0

    events_src = os.path.join(sync_root, EVENTS_DIR_NAME)
    if os.path.isdir(events_src):
        fc, fs, tb, sb = _copy_tree_filtered(
            events_src,
            os.path.join(vault_dst, EVENTS_DIR_NAME),
            ignore_dirs=set(),
            ignore_files=set(),
            incremental=incremental,
            content_addressed_segments=True,
        )
        files_copied += fc
        files_skipped += fs
        total_bytes += tb
        skipped_bytes += sb

    media_src = os.path.join(sync_root, MD_SUBDIR_NAME, MEDIA_SUBDIR_NAME)
    if os.path.isdir(media_src):
        fc, fs, tb, sb = _copy_tree_filtered(
            media_src,
            os.path.join(vault_dst, MD_SUBDIR_NAME, MEDIA_SUBDIR_NAME),
            ignore_dirs=set(),
            ignore_files=set(),
            incremental=incremental,
            content_addressed=True,
        )
        files_copied += fc
        files_skipped += fs
        total_bytes += tb
        skipped_bytes += sb

    stignore_src = os.path.join(sync_root, ".stignore")
    if os.path.isfile(stignore_src):
        stignore_dst = os.path.join(vault_dst, ".stignore")
        copied, sz = _copy_single_file(stignore_src, stignore_dst, incremental=incremental)
        if copied:
            files_copied += 1
            total_bytes += sz
        else:
            files_skipped += 1
            skipped_bytes += sz

    if portable_dir and os.path.isdir(portable_dir):
        app_dst = os.path.join(backup_root, "WxMemSync_Portable")
        fc, fs, tb, sb = _copy_tree_filtered(
            portable_dir,
            app_dst,
            ignore_dirs=EXCLUDED_PORTABLE_DIRS,
            ignore_files=EXCLUDED_PORTABLE_FILES,
            incremental=incremental,
        )
        files_copied += fc
        files_skipped += fs
        total_bytes += tb
        skipped_bytes += sb

    mode = "full" if full_snapshot else "incremental"
    manifest = {
        "mode": mode,
        "last_backup_at": datetime.now().isoformat(timespec="seconds"),
        "backup_dir": backup_root,
        "files_copied": files_copied,
        "files_skipped": files_skipped,
        "total_bytes": total_bytes,
        "skipped_bytes": skipped_bytes,
    }
    atomic_write_json(os.path.join(backup_root, "backup_manifest.json"), manifest)
    return {
        "backup_dir": backup_root,
        "mode": mode,
        "files_copied": files_copied,
        "files_skipped": files_skipped,
        "total_bytes": total_bytes,
        "skipped_bytes": skipped_bytes,
    }
