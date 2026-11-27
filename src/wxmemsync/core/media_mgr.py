# -*- coding: utf-8 -*-
"""Primary-tier media decryption, size/dimension filtering, and deferred backfill."""
from __future__ import annotations

import collections
import io
import json
import os
import shutil

from PIL import Image

from wxmemsync.wx4 import media as wx4_media

from .archive_db import ArchiveDB, month_key_of
from .utils import atomic_write_text

IMG_EXTS = (".jpg", ".png", ".gif", ".webp", ".bmp")


def load_img_key(img_key_file: str) -> bytes | None:
    """Load 16-byte ASCII or 32-char hex V2 image AES key."""
    try:
        with open(img_key_file, "r", encoding="ascii") as f:
            s = f.read().strip()
        if len(s) == 16:
            return s.encode("ascii")
        if len(s) == 32:
            b = bytes.fromhex(s)
            return b if len(b) == 16 else None
    except (OSError, UnicodeError, ValueError):
        pass
    return None


class MediaManager:
    """Export primary-tier images and video thumbnails without copying mp4 files."""

    def __init__(
        self,
        account_dir: str,
        vault_root: str,
        media_root: str,
        img_key: bytes | None,
        media_filter: dict,
        pending_path: str,
        db: ArchiveDB,
        logger=None,
    ):
        self.account_dir = account_dir
        self.vault_root = vault_root
        self.media_root = media_root
        self.img_dir = os.path.join(media_root, "image")
        self.vid_dir = os.path.join(media_root, "video")
        self.img_key = img_key
        self.min_bytes = int((media_filter or {}).get("min_file_bytes", 5120))
        self.min_edge_px = int((media_filter or {}).get("min_edge_px", 128))
        self.pending_path = pending_path
        self.db = db
        self.logger = logger
        self._attach_idx: dict[str, str] | None = None
        self._video_idx: dict[str, str] | None = None

    def _ensure_indexes(self) -> None:
        if self._attach_idx is not None:
            return
        self._attach_idx = {}
        self._video_idx = {}
        if not self.account_dir or not os.path.isdir(self.account_dir):
            return
        attach_root = os.path.join(self.account_dir, "msg", "attach")
        if os.path.isdir(attach_root):
            for root, _d, fs in os.walk(attach_root):
                for fname in fs:
                    if fname.endswith(".dat"):
                        self._attach_idx[os.path.splitext(fname)[0]] = os.path.join(root, fname)
        video_root = os.path.join(self.account_dir, "msg", "video")
        if os.path.isdir(video_root):
            for root, _d, fs in os.walk(video_root):
                for fname in fs:
                    if fname.endswith(".jpg"):
                        self._video_idx[fname] = os.path.join(root, fname)

    def _rel_from_vault(self, abs_path: str) -> str:
        return os.path.relpath(abs_path, self.vault_root).replace("\\", "/")

    def _passes_image_filter(self, data: bytes) -> bool:
        if len(data) < self.min_bytes:
            return False
        try:
            with Image.open(io.BytesIO(data)) as im:
                w, h = im.size
            if w < self.min_edge_px and h < self.min_edge_px:
                return False
        except Exception:
            return False
        return True

    def _find_existing_img(self, md5: str) -> str | None:
        for ext in IMG_EXTS:
            p = os.path.join(self.img_dir, md5 + ext)
            if os.path.isfile(p):
                return p
        return None

    def _process_image(self, session_wxid: str, md5s: list[str]) -> str:
        """Return 'ok' | 'filtered' | 'pending'."""
        for md5 in md5s:
            existing = self._find_existing_img(md5)
            if existing:
                self.db.register_media_ref(md5, session_wxid, self._rel_from_vault(existing))
                return "ok"

        self._ensure_indexes()
        assert self._attach_idx is not None
        src = key = None
        for md5 in md5s:
            for suf in ("", "_h", "_t"):
                p = self._attach_idx.get(md5 + suf)
                if p:
                    src, key = p, md5
                    break
            if src:
                break
        if not src or not key:
            return "pending"

        try:
            with open(src, "rb") as f:
                raw = f.read()
            decoded = wx4_media.decode_dat(raw, aes_key=self.img_key)
        except OSError:
            decoded = None
        if not decoded or wx4_media.sniff_ext(decoded) == ".bin":
            return "pending"
        if not self._passes_image_filter(decoded):
            return "filtered"

        os.makedirs(self.img_dir, exist_ok=True)
        ext = wx4_media.sniff_ext(decoded)
        dst = os.path.join(self.img_dir, key + ext)
        if not os.path.exists(dst):
            with open(dst, "wb") as f:
                f.write(decoded)
        self.db.register_media_ref(key, session_wxid, self._rel_from_vault(dst))
        return "ok"

    def _process_video_thumb(self, session_wxid: str, md5s: list[str]) -> str:
        """Export video thumbnail only (never copy .mp4). Returns 'ok' | 'missing'."""
        for md5 in md5s:
            dst = os.path.join(self.vid_dir, f"{md5}_thumb.jpg")
            if os.path.isfile(dst):
                self.db.register_media_ref(md5, session_wxid, self._rel_from_vault(dst))
                return "ok"
        self._ensure_indexes()
        assert self._video_idx is not None
        for md5 in md5s:
            for cand in (f"{md5}_thumb.jpg", f"{md5}.jpg"):
                src = self._video_idx.get(cand)
                if src and os.path.isfile(src):
                    os.makedirs(self.vid_dir, exist_ok=True)
                    dst = os.path.join(self.vid_dir, f"{md5}_thumb.jpg")
                    if not os.path.exists(dst):
                        shutil.copy2(src, dst)
                    self.db.register_media_ref(md5, session_wxid, self._rel_from_vault(dst))
                    return "ok"
        return "missing"

    def _load_pending(self) -> list[dict]:
        if not os.path.isfile(self.pending_path):
            return []
        items: list[dict] = []
        try:
            with open(self.pending_path, "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if s:
                        try:
                            items.append(json.loads(s))
                        except ValueError:
                            continue
        except OSError:
            pass
        return items

    def _save_pending(self, items: list[dict]) -> None:
        if not items:
            if os.path.isfile(self.pending_path):
                try:
                    os.remove(self.pending_path)
                except OSError:
                    pass
            return
        lines = [json.dumps(x, ensure_ascii=False) for x in items]
        atomic_write_text(self.pending_path, "\n".join(lines) + "\n", readonly=False)

    def process_dirty_months(self, dirty_months: set[tuple[str, str]]) -> dict:
        """Export primary media for dirty months and retry deferred pending queue."""
        stats = collections.Counter()
        extra_dirty: set[tuple[str, str]] = set()
        pending_map: dict[tuple[str, str], dict] = {
            (x["session_wxid"], x["msg_uid"]): x for x in self._load_pending()
        }

        # 1. Retry existing pending items first
        for key in list(pending_map):
            item = pending_map[key]
            res = self._process_image(item["session_wxid"], item.get("md5s") or [])
            if res in ("ok", "filtered"):
                pending_map.pop(key, None)
                if res == "ok":
                    stats["backfilled"] += 1
                    extra_dirty.add((item["session_wxid"], month_key_of(item["create_time"])))
                else:
                    stats["filtered"] += 1

        # 2. Process newly dirtied primary messages
        candidates = self.db.get_primary_media_candidates(dirty_months)
        for msg in candidates:
            mtype = msg["msg_type"]
            swxid = msg["session_wxid"]
            md5s = msg["md5_list"]
            if mtype == 3:
                res = self._process_image(swxid, md5s)
                if res == "ok":
                    stats["image_ok"] += 1
                elif res == "filtered":
                    stats["filtered"] += 1
                else:
                    stats["pending"] += 1
                    pending_map[(swxid, msg["msg_uid"])] = {
                        "session_wxid": swxid,
                        "msg_uid": msg["msg_uid"],
                        "create_time": msg["create_time"],
                        "md5s": md5s,
                    }
            elif mtype in (43, 62):
                if self._process_video_thumb(swxid, md5s) == "ok":
                    stats["video_thumb"] += 1

        self._save_pending(list(pending_map.values()))
        return {"stats": dict(stats), "backfill_dirty_months": extra_dirty, "pending_count": len(pending_map)}
