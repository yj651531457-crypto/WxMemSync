# -*- coding: utf-8 -*-
"""End-to-end 8-step incremental sync orchestrator."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import os
import sys
import time

from wxmemsync.wx4 import paths as wx4_paths

from .archive_db import ArchiveDB
from .config import (
    AccountMismatchError,
    BootstrapConfig,
    PathCircuitBreakerError,
    SharedRules,
    VaultMeta,
    ensure_stignore,
)
from .decryptor import incremental_decrypt
from .events import SegmentReader, SegmentWriter
from .extractor import Wx4IncrementalExtractor
from .media_mgr import MediaManager, load_img_key
from .renderer import MarkdownRenderer
from .utils import FileLock, atomic_write_json, load_json, setup_logger
from .voice_asr import VoiceTranscriber


@dataclass
class SyncResult:
    ok: bool
    elapsed_sec: float = 0.0
    status: str = "ok"  # ok | degraded | key_needed | circuit_breaker | account_mismatch
    remote_events: int = 0
    local_events: int = 0
    decrypted_dbs: list[str] = field(default_factory=list)
    missing_key_dbs: list[str] = field(default_factory=list)
    key_refresh_needed: bool = False
    rendered_files: int = 0
    media_stats: dict = field(default_factory=dict)
    message: str = ""


class SyncEngine:
    """Runs one deterministic, crash-safe incremental synchronization cycle."""

    def __init__(
        self,
        bootstrap_path: str,
        init_if_empty: bool = False,
        wxid_override: str = "",
        include_media_dbs: bool = True,
    ):
        self.bootstrap_path = bootstrap_path
        self.init_if_empty = init_if_empty
        self.wxid_override = wxid_override
        self.include_media_dbs = include_media_dbs

    def _resolve_account(self) -> dict | None:
        try:
            if self.wxid_override:
                return wx4_paths.find_account(self.wxid_override)
            return wx4_paths.find_account()
        except Exception:
            return None

    def run_cycle(self, now_ts: int | None = None) -> SyncResult:
        t0 = time.time()
        now_ts = int(now_ts or t0)
        cfg = BootstrapConfig.load_or_init(self.bootstrap_path)

        # Determine owner_wxid from vault_meta or active WeChat account
        events_root = cfg.events_root()
        meta = VaultMeta.load(events_root)
        acc = self._resolve_account()
        detected_wxid = (acc or {}).get("wxid", "")
        owner_wxid = meta.owner_wxid if meta else (self.wxid_override or detected_wxid)

        if not owner_wxid:
            return SyncResult(
                ok=False,
                elapsed_sec=time.time() - t0,
                status="degraded",
                message="未检测到已绑定账号或本地微信数据目录",
            )

        private_dir = cfg.private_account_dir(owner_wxid)
        logger = setup_logger(os.path.join(private_dir, "logs", "wxmemsync.log"))

        # Step 1: Safety & circuit-breaker check
        if not self.init_if_empty:
            try:
                cfg.check_circuit_breaker()
            except PathCircuitBreakerError as exc:
                logger.error("路径熔断: %s", exc)
                return SyncResult(
                    ok=False,
                    elapsed_sec=time.time() - t0,
                    status="circuit_breaker",
                    message=str(exc),
                )
        else:
            os.makedirs(private_dir, exist_ok=True)
            os.makedirs(events_root, exist_ok=True)
            os.makedirs(cfg.md_output_root, exist_ok=True)
            meta = VaultMeta.init_or_verify(events_root, owner_wxid, cfg.device_id)

        lock_path = os.path.join(private_dir, ".sync.lock")
        lock = FileLock(lock_path)
        if not lock.acquire():
            return SyncResult(
                ok=False,
                elapsed_sec=time.time() - t0,
                status="degraded",
                message="已有同步任务正在运行",
            )

        try:
            ensure_stignore(cfg.sync_root, cfg.md_output_root)
            rules = SharedRules.load_or_init(events_root)

            cursors_path = os.path.join(private_dir, "event_cursors.json")
            watermarks_path = os.path.join(private_dir, "watermarks.json")
            key_file = os.path.join(private_dir, "wx4_keys.json")
            img_key_file = os.path.join(private_dir, "wx4_img_key.txt")
            decrypt_dir = os.path.join(private_dir, "decrypted")
            archive_path = os.path.join(private_dir, "archive.db")
            pending_path = os.path.join(private_dir, "media_pending.jsonl")

            cursors = load_json(cursors_path, default={"consumed": []})
            consumed_set = set(cursors.get("consumed") or [])
            watermarks = load_json(
                watermarks_path, default={"db_sigs": {}, "tables": {}, "last_sync_ts": now_ts}
            )

            db = ArchiveDB(archive_path)
            try:
                # Reconcile rules changes before consuming/rendering
                dirty_months = db.reconcile_rules(rules, owner_wxid)

                # Step 2: Consume remote immutable segments first
                reader = SegmentReader(events_root)
                remote_events, new_remote_segs = reader.read_unconsumed(consumed_set, logger=logger)
                if remote_events:
                    dirty_months |= db.ingest_events(remote_events, rules, owner_wxid)
                if new_remote_segs:
                    consumed_set.update(new_remote_segs)
                    atomic_write_json(cursors_path, {"consumed": sorted(consumed_set)})

                # Step 3-6: Local WeChat account check + decrypt + extract
                account_mismatch = False
                local_events: list[dict] = []
                dec_report = None

                if acc and detected_wxid and detected_wxid != owner_wxid:
                    account_mismatch = True
                    logger.warning("检测到非主力账号 %s，暂停本机采集", detected_wxid)
                elif acc and os.path.isdir(acc.get("db_storage", "")):
                    dec_report = incremental_decrypt(
                        db_storage=acc["db_storage"],
                        decrypt_dir=decrypt_dir,
                        key_file=key_file,
                        db_sigs=watermarks.setdefault("db_sigs", {}),
                        include_media_dbs=self.include_media_dbs,
                        progress=lambda m: logger.info(m),
                    )
                    if os.path.isdir(decrypt_dir):
                        with Wx4IncrementalExtractor(
                            decrypted_dir=decrypt_dir,
                            owner_wxid=owner_wxid,
                            device_id=cfg.device_id,
                            account_dir=acc.get("path", ""),
                        ) as ext:
                            local_events = ext.extract_incremental(watermarks, rules, now_ts=now_ts)

                    if local_events:
                        writer = SegmentWriter(events_root, cfg.device_id)
                        written_segs = writer.write_events(local_events, now_ts=now_ts)
                        dirty_months |= db.ingest_events(local_events, rules, owner_wxid)
                        consumed_set.update(written_segs)
                        atomic_write_json(cursors_path, {"consumed": sorted(consumed_set)})

                    atomic_write_json(watermarks_path, watermarks)

                # Step 7: Primary media export & deferred backfill
                img_key = load_img_key(img_key_file)
                media_mgr = MediaManager(
                    account_dir=(acc or {}).get("path", ""),
                    vault_root=cfg.sync_root,
                    media_root=cfg.media_root(),
                    img_key=img_key,
                    media_filter=rules.media_filter,
                    pending_path=pending_path,
                    db=db,
                    logger=logger,
                )
                m_res = media_mgr.process_dirty_months(dirty_months)
                dirty_months |= m_res["backfill_dirty_months"]

                v_res = VoiceTranscriber(
                    decrypt_dir=decrypt_dir,
                    media_root=cfg.media_root(),
                    db=db,
                    logger=logger,
                ).process_pending(limit=20)
                dirty_months |= v_res["dirty_months"]

                # Step 8: Incremental monthly READONLY Markdown render
                renderer = MarkdownRenderer(db, cfg.md_output_root, readonly=cfg.readonly_md)
                r_res = renderer.render(dirty_months)

                status = "ok"
                msg = "同步完成"
                key_needed = bool(dec_report and dec_report.key_refresh_needed)
                if account_mismatch:
                    status = "account_mismatch"
                    msg = f"检测到非主力账号({detected_wxid})，已跳过本机采集"
                elif key_needed:
                    status = "key_needed"
                    msg = "部分数据库缺少或需要刷新密钥"

                elapsed = time.time() - t0
                logger.info(
                    "Cycle done in %.2fs | remote=%d local=%d rendered=%d status=%s",
                    elapsed,
                    len(remote_events),
                    len(local_events),
                    r_res["wrote"],
                    status,
                )
                return SyncResult(
                    ok=not account_mismatch,
                    elapsed_sec=elapsed,
                    status=status,
                    remote_events=len(remote_events),
                    local_events=len(local_events),
                    decrypted_dbs=(dec_report.ok if dec_report else []),
                    missing_key_dbs=(dec_report.missing_key_dbs if dec_report else []),
                    key_refresh_needed=key_needed,
                    rendered_files=r_res["wrote"],
                    media_stats=m_res["stats"],
                    message=msg,
                )
            finally:
                db.close()
        finally:
            lock.release()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="WxMemSync Phase 1 incremental sync runner")
    ap.add_argument(
        "--bootstrap",
        default=os.path.join(os.getcwd(), "local_bootstrap.json"),
        help="Path to local_bootstrap.json",
    )
    ap.add_argument("--init", action="store_true", help="Initialize vault_meta and dirs if empty")
    ap.add_argument("--wxid", default="", help="Override owner wxid")
    ap.add_argument("--no-media-dbs", action="store_true", help="Skip decrypting media_*.db")
    ap.add_argument("--scan-orphans", action="store_true", help="Scan orphan media files")
    ap.add_argument("--clean-orphans", action="store_true", help="Delete orphan media files")
    args = ap.parse_args(argv)

    if args.scan_orphans or args.clean_orphans:
        cfg = BootstrapConfig.load_or_init(args.bootstrap)
        meta = VaultMeta.load(cfg.events_root())
        if not meta:
            print("Vault not initialized yet.")
            return 1
        db_path = os.path.join(cfg.private_account_dir(meta.owner_wxid), "archive.db")
        with ArchiveDB(db_path) as db:
            if args.clean_orphans:
                res = db.clean_orphan_media(cfg.media_root())
                print(f"Cleaned orphans: {res}")
            else:
                orphans = db.scan_orphan_media(cfg.media_root())
                total_mb = sum(x["bytes"] for x in orphans) / (1024 * 1024)
                print(f"Orphan media count: {len(orphans)}, total: {total_mb:.2f} MB")
        return 0

    engine = SyncEngine(
        bootstrap_path=args.bootstrap,
        init_if_empty=args.init,
        wxid_override=args.wxid,
        include_media_dbs=not args.no_media_dbs,
    )
    res = engine.run_cycle()
    print(
        f"status={res.status} elapsed={res.elapsed_sec:.2f}s "
        f"decrypted={len(res.decrypted_dbs)} remote={res.remote_events} "
        f"local={res.local_events} rendered={res.rendered_files} "
        f"key_needed={res.key_refresh_needed} msg={res.message}"
    )
    return 0 if res.ok or res.status in ("key_needed", "degraded") else 2


if __name__ == "__main__":
    sys.exit(main())
