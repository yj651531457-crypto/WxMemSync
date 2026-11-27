# -*- coding: utf-8 -*-
"""Configuration, account lock, shared rules, path safety, and .stignore management."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import os

from .utils import (
    atomic_write_json,
    atomic_write_text,
    generate_device_id,
    get_machine_guid_hash,
    load_json,
)

DEFAULT_PRIVATE_ROOT = r"D:\WxMemSyncData"
DEFAULT_SYNC_ROOT = r"D:\WxMemVault"
EVENTS_DIR_NAME = "_wechat_events"
MD_SUBDIR_NAME = "微信聊天"
MEDIA_SUBDIR_NAME = "_media"

DEFAULT_TEXT_EXTS = [
    ".txt", ".md", ".json", ".env", ".pem", ".ini",
    ".yaml", ".yml", ".conf", ".cfg", ".csv", ".log",
]


class PathCircuitBreakerError(RuntimeError):
    """Raised when configured data directories disappear unexpectedly."""


class AccountMismatchError(RuntimeError):
    """Raised when logged-in WeChat wxid does not match vault_meta owner_wxid."""


def _norm_abs(p: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(p)))


def paths_overlap(a: str, b: str) -> bool:
    """Return True if path a and path b are identical or parent/child of each other."""
    na, nb = _norm_abs(a), _norm_abs(b)
    try:
        common = os.path.commonpath([na, nb])
    except ValueError:
        return False
    return common == na or common == nb


def is_subpath(child: str, parent: str) -> bool:
    """Return True if child is inside or equal to parent."""
    nc, np = _norm_abs(child), _norm_abs(parent)
    try:
        return os.path.commonpath([nc, np]) == np
    except ValueError:
        return False


@dataclass
class BootstrapConfig:
    """Machine-local bootstrap settings (stored outside Syncthing)."""

    machine_guid_hash: str
    device_id: str
    local_private_dir: str = DEFAULT_PRIVATE_ROOT
    sync_root: str = DEFAULT_SYNC_ROOT
    md_output_root: str = os.path.join(DEFAULT_SYNC_ROOT, MD_SUBDIR_NAME)
    sync_interval_minutes: int = 15
    readonly_md: bool = True
    syncthing_url: str = "http://127.0.0.1:8384"
    cloned_detected: bool = False

    def validate_paths(self) -> None:
        if not self.local_private_dir or not self.sync_root or not self.md_output_root:
            raise ValueError("local_private_dir, sync_root, and md_output_root are required")
        if paths_overlap(self.local_private_dir, self.sync_root):
            raise ValueError("local_private_dir must not overlap with sync_root")
        if paths_overlap(self.local_private_dir, self.md_output_root):
            raise ValueError("local_private_dir must not overlap with md_output_root")

    def events_root(self) -> str:
        return os.path.join(self.sync_root, EVENTS_DIR_NAME)

    def media_root(self) -> str:
        return os.path.join(self.sync_root, MD_SUBDIR_NAME, MEDIA_SUBDIR_NAME)

    def private_account_dir(self, wxid: str) -> str:
        return os.path.join(self.local_private_dir, wxid)

    def check_circuit_breaker(self) -> None:
        """Fail closed if an already-initialized environment is missing its folders."""
        meta_path = os.path.join(self.events_root(), "vault_meta.json")
        if not os.path.isdir(self.local_private_dir):
            raise PathCircuitBreakerError(
                f"本机私有目录不存在（疑似盘符变动或目录被移动）: {self.local_private_dir}"
            )
        if not os.path.isdir(self.sync_root):
            raise PathCircuitBreakerError(
                f"同步区目录不存在（疑似盘符变动或目录被移动）: {self.sync_root}"
            )
        if not os.path.isfile(meta_path):
            raise PathCircuitBreakerError(
                f"未找到 vault_meta.json，拒绝自动新建空库: {meta_path}"
            )

    def save(self, path: str) -> None:
        self.validate_paths()
        payload = asdict(self)
        payload.pop("cloned_detected", None)
        atomic_write_json(path, payload)

    @classmethod
    def load_or_init(
        cls,
        path: str,
        local_private_dir: str = DEFAULT_PRIVATE_ROOT,
        sync_root: str = DEFAULT_SYNC_ROOT,
        md_output_root: str | None = None,
    ) -> "BootstrapConfig":
        current_guid = get_machine_guid_hash()
        raw = load_json(path)
        if raw is None:
            cfg = cls(
                machine_guid_hash=current_guid,
                device_id=generate_device_id(),
                local_private_dir=local_private_dir,
                sync_root=sync_root,
                md_output_root=md_output_root or os.path.join(sync_root, MD_SUBDIR_NAME),
            )
            cfg.validate_paths()
            cfg.save(path)
            return cfg

        cloned = raw.get("machine_guid_hash", "") != current_guid
        cfg = cls(
            machine_guid_hash=current_guid,
            device_id=generate_device_id() if cloned else raw.get("device_id") or generate_device_id(),
            local_private_dir=raw.get("local_private_dir", local_private_dir),
            sync_root=raw.get("sync_root", sync_root),
            md_output_root=raw.get(
                "md_output_root",
                os.path.join(raw.get("sync_root", sync_root), MD_SUBDIR_NAME),
            ),
            sync_interval_minutes=int(raw.get("sync_interval_minutes", 15)),
            readonly_md=bool(raw.get("readonly_md", True)),
            syncthing_url=raw.get("syncthing_url", "http://127.0.0.1:8384"),
            cloned_detected=cloned,
        )
        cfg.validate_paths()
        if cloned:
            cfg.save(path)
        return cfg


@dataclass
class VaultMeta:
    """Single-account binding lock stored in _wechat_events/vault_meta.json."""

    owner_wxid: str
    schema_version: int = 2
    created_at: str = ""
    created_by_device: str = ""

    @staticmethod
    def file_path(events_root: str) -> str:
        return os.path.join(events_root, "vault_meta.json")

    @classmethod
    def load(cls, events_root: str) -> "VaultMeta | None":
        data = load_json(cls.file_path(events_root))
        if not data or not data.get("owner_wxid"):
            return None
        return cls(
            owner_wxid=str(data["owner_wxid"]),
            schema_version=int(data.get("schema_version", 2)),
            created_at=str(data.get("created_at", "")),
            created_by_device=str(data.get("created_by_device", "")),
        )

    @classmethod
    def init_or_verify(cls, events_root: str, wxid: str, device_id: str) -> "VaultMeta":
        existing = cls.load(events_root)
        if existing is not None:
            if wxid and existing.owner_wxid != wxid:
                raise AccountMismatchError(
                    f"账号锁冲突: 当前微信({wxid}) 与仓库绑定主力账号({existing.owner_wxid})不一致"
                )
            return existing
        if not wxid:
            raise ValueError("首次初始化 vault_meta.json 需要有效的 owner_wxid")
        meta = cls(
            owner_wxid=wxid,
            schema_version=2,
            created_at=datetime.now().isoformat(timespec="seconds"),
            created_by_device=device_id,
        )
        atomic_write_json(cls.file_path(events_root), asdict(meta))
        return meta


@dataclass
class SharedRules:
    """Cross-device shared filtering, tiering, and extraction rules."""

    version: int = 2
    updated_at: str = ""
    always_primary: list[str] = field(default_factory=lambda: ["filehelper"])
    starred_groups: list[str] = field(default_factory=list)
    hidden_groups: list[str] = field(default_factory=list)
    ignore_list: list[str] = field(default_factory=list)
    ignore_biz: bool = True
    dir_overrides: dict[str, str] = field(default_factory=dict)
    media_filter: dict = field(
        default_factory=lambda: {"min_file_bytes": 5120, "min_edge_px": 128}
    )
    small_text_file: dict = field(
        default_factory=lambda: {
            "enabled": True,
            "max_bytes": 65536,
            "extensions": list(DEFAULT_TEXT_EXTS),
        }
    )

    @staticmethod
    def file_path(events_root: str) -> str:
        return os.path.join(events_root, "rules.json")

    @classmethod
    def load_or_init(cls, events_root: str) -> "SharedRules":
        p = cls.file_path(events_root)
        data = load_json(p)
        if not data:
            rules = cls(updated_at=datetime.now().isoformat(timespec="seconds"))
            rules.save(events_root)
            return rules
        always = list(dict.fromkeys(["filehelper", *(data.get("always_primary") or [])]))
        mf = {"min_file_bytes": 5120, "min_edge_px": 128}
        mf.update(data.get("media_filter") or {})
        stf = {
            "enabled": True,
            "max_bytes": 65536,
            "extensions": list(DEFAULT_TEXT_EXTS),
        }
        stf.update(data.get("small_text_file") or {})
        return cls(
            version=int(data.get("version", 2)),
            updated_at=str(data.get("updated_at", "")),
            always_primary=always,
            starred_groups=list(data.get("starred_groups") or []),
            hidden_groups=list(data.get("hidden_groups") or []),
            ignore_list=list(data.get("ignore_list") or []),
            ignore_biz=bool(data.get("ignore_biz", True)),
            dir_overrides=dict(data.get("dir_overrides") or {}),
            media_filter=mf,
            small_text_file=stf,
        )

    def save(self, events_root: str) -> None:
        self.updated_at = datetime.now().isoformat(timespec="seconds")
        atomic_write_json(self.file_path(events_root), asdict(self))

    def is_protected_session(self, session_wxid: str, owner_wxid: str = "") -> bool:
        return session_wxid in ("filehelper", owner_wxid) or session_wxid in self.always_primary

    def is_ignored(self, session_wxid: str, owner_wxid: str = "") -> bool:
        if not session_wxid:
            return True
        if self.is_protected_session(session_wxid, owner_wxid):
            return False
        if self.ignore_biz and session_wxid.startswith("gh_"):
            return True
        return session_wxid in self.ignore_list

    def resolve_tier(self, session_wxid: str, is_group: bool, owner_wxid: str = "") -> str:
        if self.is_protected_session(session_wxid, owner_wxid):
            return "primary"
        if not is_group:
            return "primary"
        if session_wxid in self.starred_groups:
            return "primary"
        if session_wxid in self.hidden_groups:
            return "hidden"
        return "archive"


def ensure_stignore(sync_root: str, md_output_root: str) -> list[str]:
    """Ensure Syncthing .stignore excludes rendered MD files while keeping _media."""
    if not is_subpath(md_output_root, sync_root):
        return []
    rel = os.path.relpath(_norm_abs(md_output_root), _norm_abs(sync_root)).replace("\\", "/")
    # Preserve original case for display path when inside sync_root
    rel_orig = os.path.relpath(os.path.abspath(md_output_root), os.path.abspath(sync_root)).replace("\\", "/")
    prefix = "" if rel_orig == "." else rel_orig.rstrip("/") + "/"
    required = [
        f"{prefix}*.md",
        f"{prefix}私聊",
        f"{prefix}重要群聊",
        f"{prefix}其他群聊",
    ]
    stignore_path = os.path.join(sync_root, ".stignore")
    existing_lines: list[str] = []
    if os.path.isfile(stignore_path):
        with open(stignore_path, "r", encoding="utf-8") as f:
            existing_lines = [line.rstrip("\r\n") for line in f]

    existing_set = {line.strip() for line in existing_lines}
    added = [rule for rule in required if rule not in existing_set]
    if added or not os.path.isfile(stignore_path):
        new_lines = list(existing_lines)
        header = "// WxMemSync managed rules: 渲染视图由各设备本地确定性生成，严禁跨机同步"
        if header not in existing_set:
            if new_lines and new_lines[-1] != "":
                new_lines.append("")
            new_lines.append(header)
        new_lines.extend(added)
        atomic_write_text(stignore_path, "\n".join(new_lines).rstrip() + "\n")
    return added
