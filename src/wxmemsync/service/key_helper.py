# -*- coding: utf-8 -*-
"""On-demand elevated WeChat key extraction, manual key import, and diagnostics."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys

from wxmemsync.core.config import BootstrapConfig
from wxmemsync.core.decryptor import discover_essential_dbs, import_passphrase_keys
from wxmemsync.core.media_mgr import load_img_key
from wxmemsync.core.utils import atomic_write_json, atomic_write_text
from wxmemsync.wx4 import common as wx4_common
from wxmemsync.wx4 import key as wx4_key
from wxmemsync.wx4 import media as wx4_media
from wxmemsync.wx4 import paths as wx4_paths


def is_admin() -> bool:
    if sys.platform != "win32":
        return os.geteuid() == 0
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def get_key_diagnostics(
    db_storage: str,
    key_file: str,
    img_key_file: str,
) -> dict:
    """Return non-sensitive key health diagnostics for Web UI / status."""
    procs = []
    try:
        procs = wx4_key.find_weixin_processes()
    except Exception:
        procs = []

    essential = discover_essential_dbs(db_storage) if db_storage else []
    keys = {}
    if os.path.isfile(key_file):
        try:
            payload = wx4_key.load_keys(key_file)
            keys = {
                k: v for k, v in payload.items()
                if not k.startswith("_") and isinstance(v, dict) and v.get("enc_key")
            }
        except Exception:
            keys = {}

    missing = [rel for rel in essential if rel not in keys]
    covered = len(essential) - len(missing)

    img_key = load_img_key(img_key_file)
    kvcomm_codes = []
    try:
        codes, _wxids = wx4_media._kvcomm_sources()
        kvcomm_codes = codes
    except Exception:
        kvcomm_codes = []

    return {
        "weixin_online": len(procs) > 0,
        "weixin_process_count": len(procs),
        "essential_total": len(essential),
        "covered": covered,
        "missing_dbs": missing,
        "has_img_key": img_key is not None,
        "kvcomm_ready": len(kvcomm_codes) > 0,
    }


def import_manual_keys_json(raw_json_str: str, db_storage: str, key_file: str) -> int:
    """Validate and save a manually pasted wx4_keys.json payload."""
    data = json.loads(raw_json_str)
    if not isinstance(data, dict):
        raise ValueError("JSON 顶层必须是对象")
    entries = {
        k: v for k, v in data.items()
        if not k.startswith("_") and isinstance(v, dict) and v.get("enc_key")
    }
    if not entries:
        raise ValueError("未在 JSON 中找到有效的 enc_key 条目")

    # Verify at least one key against actual db_storage if directory exists
    verified = 0
    if db_storage and os.path.isdir(db_storage):
        for rel, info in entries.items():
            p = os.path.join(db_storage, rel)
            if not os.path.isfile(p):
                continue
            try:
                enc_key = bytes.fromhex(info["enc_key"])
                with open(p, "rb") as f:
                    page1 = f.read(wx4_common.PAGE_SZ)
                if not wx4_common.verify_enc_key(enc_key, page1):
                    raise ValueError(f"密钥校验失败（HMAC 不匹配）: {rel}")
                verified += 1
            except ValueError:
                raise
            except OSError:
                continue
    data["_db_storage"] = data.get("_db_storage") or db_storage
    atomic_write_json(key_file, data)
    return verified if verified > 0 else len(entries)


def import_manual_passphrase(passphrase_hex: str, db_storage: str, key_file: str) -> int:
    """Validate 64-char hex passphrase and derive per-db keys."""
    cleaned = (passphrase_hex or "").strip()
    if len(cleaned) != 64:
        raise ValueError("Passphrase 必须是 64 位十六进制字符串")
    bytes.fromhex(cleaned)
    if not db_storage or not os.path.isdir(db_storage):
        raise ValueError("未检测到本地微信 db_storage 目录，无法派生密钥")
    count = import_passphrase_keys(cleaned, db_storage, key_file)
    if count <= 0:
        raise ValueError("Passphrase 未命中任何本地数据库")
    return count


def import_manual_img_key(key_str: str, img_key_file: str) -> None:
    """Validate and store 16-byte ASCII or 32-hex V2 image AES key."""
    s = (key_str or "").strip()
    if len(s) == 16:
        s.encode("ascii")
    elif len(s) == 32:
        b = bytes.fromhex(s)
        if len(b) != 16:
            raise ValueError("图片密钥长度无效")
    else:
        raise ValueError("V2 图片密钥必须是 16 位 ASCII 文本或 32 位十六进制字符串")
    atomic_write_text(img_key_file, s)


def refresh_keys_in_process(db_storage: str, key_file: str, progress=None) -> int:
    """Extract WeChat 4.x DB keys from running Weixin.exe memory."""
    ex = wx4_key.KeyExtractor(db_storage, progress=progress)
    ex.extract(save_to=key_file)
    return len(ex.keys)


def launch_elevated_key_refresh(bootstrap_path: str, owner_wxid: str = "") -> bool:
    """Launch a short-lived elevated UAC subprocess to extract WeChat keys."""
    if sys.platform != "win32":
        return False
    args = [
        "-I",
        "-m",
        "wxmemsync.service.key_helper",
        "--bootstrap",
        bootstrap_path,
    ]
    if owner_wxid:
        args.extend(["--wxid", owner_wxid])
    params = " ".join(f'"{a}"' if " " in a else a for a in args)
    py_exe = sys.executable
    if py_exe.lower().endswith("pythonw.exe"):
        cand = py_exe[:-len("pythonw.exe")] + "python.exe"
        if os.path.isfile(cand):
            py_exe = cand
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", py_exe, params, None, 1)
    return rc > 32


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="WxMemSync elevated WeChat key extractor")
    ap.add_argument("--bootstrap", required=True)
    ap.add_argument("--wxid", default="")
    args = ap.parse_args(argv)

    cfg = BootstrapConfig.load_or_init(args.bootstrap)
    acc = wx4_paths.find_account(args.wxid or None)
    if not acc:
        print("[ERROR] 未检测到本地微信 4.x 数据目录")
        return 1
    wxid = args.wxid or acc["wxid"]
    key_file = os.path.join(cfg.private_account_dir(wxid), "wx4_keys.json")
    try:
        n = refresh_keys_in_process(acc["db_storage"], key_file, progress=print)
        print(f"[OK] 成功提取 {n} 组数据库密钥")
        return 0 if n > 0 else 2
    except Exception as exc:
        print(f"[ERROR] 提取密钥失败: {exc}")
        return 3


if __name__ == "__main__":
    sys.exit(main())
