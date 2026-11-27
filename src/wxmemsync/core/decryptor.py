# -*- coding: utf-8 -*-
"""Incremental WeChat 4.x SQLCipher decryption with (.db + -wal) dual signature."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
import re

from wxmemsync.wx4 import common as wx4_common
from wxmemsync.wx4 import decrypt as wx4_dec
from wxmemsync.wx4 import key as wx4_key

MESSAGE_DB_RE = re.compile(r"^message(?:_\d+)?\.db$", re.IGNORECASE)
MEDIA_DB_RE = re.compile(r"^media(?:_\d+)?\.db$", re.IGNORECASE)
EXACT_ESSENTIAL = {"contact.db", "session.db", "message_resource.db"}


@dataclass
class DecryptReport:
    ok: list[str] = field(default_factory=list)
    skipped_unchanged: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    missing_key_dbs: list[str] = field(default_factory=list)
    key_refresh_needed: bool = False


def is_essential_db(rel_path: str, include_media_dbs: bool = False) -> bool:
    """Filter WeChat db_storage files to only databases required for sync."""
    base = os.path.basename(rel_path.replace("\\", "/")).lower()
    if not base.endswith(".db"):
        return False
    if base.endswith("_fts.db") or base.startswith("biz_message"):
        return False
    if base in EXACT_ESSENTIAL:
        return True
    if MESSAGE_DB_RE.match(base):
        return True
    if include_media_dbs and MEDIA_DB_RE.match(base):
        return True
    return False


def db_dual_signature(src_db: str) -> list[int]:
    """Compute [db_mtime_ns, db_size, wal_mtime_ns, wal_size] signature."""
    st = os.stat(src_db)
    wal = src_db + "-wal"
    if os.path.exists(wal):
        wst = os.stat(wal)
        return [int(st.st_mtime_ns), int(st.st_size), int(wst.st_mtime_ns), int(wst.st_size)]
    return [int(st.st_mtime_ns), int(st.st_size), 0, 0]


def discover_essential_dbs(db_storage: str, include_media_dbs: bool = False) -> list[str]:
    """Walk db_storage and return relative paths of essential encrypted databases."""
    rels: list[str] = []
    if not db_storage or not os.path.isdir(db_storage):
        return rels
    for root, _dirs, files in os.walk(db_storage):
        for fname in files:
            full = os.path.join(root, fname)
            rel = os.path.relpath(full, db_storage)
            if is_essential_db(rel, include_media_dbs=include_media_dbs):
                try:
                    if os.path.getsize(full) >= wx4_common.PAGE_SZ:
                        rels.append(rel)
                except OSError:
                    continue
    rels.sort()
    return rels


def incremental_decrypt(
    db_storage: str,
    decrypt_dir: str,
    key_file: str,
    db_sigs: dict[str, list[int]],
    include_media_dbs: bool = False,
    progress=None,
) -> DecryptReport:
    """Decrypt only essential databases whose (.db + -wal) signature changed."""
    progress = progress or (lambda m: None)
    report = DecryptReport()

    if not os.path.isfile(key_file):
        report.key_refresh_needed = True
        report.missing_key_dbs = discover_essential_dbs(db_storage, include_media_dbs)
        return report

    payload = wx4_key.load_keys(key_file)
    keys = {k: v for k, v in payload.items() if not k.startswith("_") and isinstance(v, dict)}
    if not keys:
        report.key_refresh_needed = True
        report.missing_key_dbs = discover_essential_dbs(db_storage, include_media_dbs)
        return report

    essential = discover_essential_dbs(db_storage, include_media_dbs=include_media_dbs)
    to_decrypt: dict[str, dict] = {}
    for rel in essential:
        if rel not in keys:
            report.missing_key_dbs.append(rel)
            report.key_refresh_needed = True
            continue
        src = os.path.join(db_storage, rel)
        dst = os.path.join(decrypt_dir, rel)
        sig = db_dual_signature(src)
        if db_sigs.get(rel) != sig or not os.path.isfile(dst):
            to_decrypt[rel] = keys[rel]
        else:
            report.skipped_unchanged.append(rel)

    if not to_decrypt:
        return report

    res = wx4_dec.decrypt_all(to_decrypt, db_storage, decrypt_dir, progress=progress)
    for rel in res["ok"]:
        src = os.path.join(db_storage, rel)
        if os.path.exists(src):
            db_sigs[rel] = db_dual_signature(src)
        report.ok.append(rel)

    for rel, err in res["failed"]:
        report.failed.append((rel, err))
        if "HMAC" in err or "密钥校验失败" in err:
            report.key_refresh_needed = True

    return report


def import_passphrase_keys(passphrase_hex: str, db_storage: str, key_file: str) -> int:
    """Derive per-db keys from a manually provided 64-hex passphrase and save."""
    ex = wx4_key.KeyExtractor(db_storage)
    ex.keys = wx4_key.keys_from_passphrase(passphrase_hex.strip(), db_storage)
    if ex.keys:
        ex.save(key_file)
    return len(ex.keys)
