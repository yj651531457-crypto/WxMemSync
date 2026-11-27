# -*- coding: utf-8 -*-
"""Immutable per-device segmented JSONL event stream writer and reader."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import json
import os
import time

from .utils import atomic_write_text


def _month_for_event(ev: dict, fallback_ts: int) -> str:
    ts = ev.get("create_time") if ev.get("ev") == "msg" else fallback_ts
    ts = ts or fallback_ts
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m")
    except (OSError, ValueError, OverflowError):
        return datetime.fromtimestamp(fallback_ts).strftime("%Y-%m")


class SegmentWriter:
    """Write immutable JSONL segments under _wechat_events/devices/<device_id>/<YYYY-MM>/."""

    def __init__(self, events_root: str, device_id: str):
        self.events_root = events_root
        self.device_id = device_id
        self.device_root = os.path.join(events_root, "devices", device_id)

    def write_events(self, events: list[dict], now_ts: int | None = None) -> list[str]:
        """Partition events by YYYY-MM and atomically emit immutable segment files."""
        if not events:
            return []
        ts = int(now_ts or time.time())
        buckets: dict[str, list[dict]] = defaultdict(list)
        for ev in events:
            buckets[_month_for_event(ev, ts)].append(ev)

        written_rels: list[str] = []
        seq = 1
        for month_key in sorted(buckets):
            month_dir = os.path.join(self.device_root, month_key)
            os.makedirs(month_dir, exist_ok=True)
            while True:
                fname = f"seg_{ts}_{seq:03d}.jsonl"
                target = os.path.join(month_dir, fname)
                if not os.path.exists(target):
                    break
                seq += 1
            lines = [json.dumps(ev, ensure_ascii=False) for ev in buckets[month_key]]
            atomic_write_text(target, "\n".join(lines) + "\n", readonly=False)
            rel = os.path.relpath(target, self.events_root).replace("\\", "/")
            written_rels.append(rel)
            seq += 1
        return written_rels


class SegmentReader:
    """Read unconsumed immutable segment files across all devices."""

    def __init__(self, events_root: str):
        self.events_root = events_root
        self.devices_root = os.path.join(events_root, "devices")

    def list_all_segments(self) -> list[str]:
        """Return sorted relative paths of all seg_*.jsonl files across all devices."""
        if not os.path.isdir(self.devices_root):
            return []
        rels: list[str] = []
        for root, _dirs, files in os.walk(self.devices_root):
            for fname in files:
                if fname.startswith("seg_") and fname.endswith(".jsonl"):
                    full = os.path.join(root, fname)
                    rels.append(os.path.relpath(full, self.events_root).replace("\\", "/"))
        rels.sort()
        return rels

    def read_unconsumed(
        self,
        consumed_segments: set[str],
        logger=None,
    ) -> tuple[list[dict], list[str]]:
        """Read all new segment files; skip malformed partial files for retry."""
        events: list[dict] = []
        newly_consumed: list[str] = []
        for rel in self.list_all_segments():
            if rel in consumed_segments:
                continue
            full = os.path.join(self.events_root, rel.replace("/", os.sep))
            parsed_file: list[dict] = []
            ok = True
            try:
                with open(full, "r", encoding="utf-8") as f:
                    for line_no, raw_line in enumerate(f, 1):
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            parsed_file.append(json.loads(line))
                        except json.JSONDecodeError:
                            if logger:
                                logger.warning(
                                    "Partial or malformed JSONL line in %s:%d; will retry",
                                    rel,
                                    line_no,
                                )
                            ok = False
                            break
            except OSError as exc:
                if logger:
                    logger.warning("Failed reading segment %s: %s", rel, exc)
                ok = False

            if ok:
                events.extend(parsed_file)
                newly_consumed.append(rel)
        return events, newly_consumed
