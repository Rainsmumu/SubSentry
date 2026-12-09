"""
sync_current_faults.py — 值班机当前中断海缆一键同步脚本

将当前 data/fault_state.json 中的未修复海缆记录同步为已核实的 5 条在途中断：
  上海出口（3 条）：
    - APCN2 S3  (2026-08-26 14:37)
    - TPE S4    (2026-09-22 15:45)
    - NCP S3    (2026-11-09 21:31)
  外地出口（青岛 2 条）：
    - TPE S1N   (2026-10-30 19:24)
    - TPE S2    (2026-11-05 12:47)

执行前自动备份原 fault_state.json；已完成终报/已修复的历史记录原样保留；
若存在其他不在上述清单内的旧未修复记录，自动归档至 deleted_events 留存备查。
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import sys

import app as subsentry_app
from cable_config import get_cable_short_name
from fault_workflow import event_resolved_at


def sync_duty_state() -> dict:
    state = subsentry_app._load_state()
    backup_path = subsentry_app._backup_state("sync-current-faults")
    now_iso = datetime.now().isoformat(timespec="seconds")

    target_sh_ids = {item["cable_id"] for item in subsentry_app.DEC2026_BASELINE_SHANGHAI}
    target_ext_ids = {item["cable_id"] for item in subsentry_app.DEC2026_BASELINE_EXTERNAL}

    # 将不在目标 3 条之列的其他未修复上海记录移入存档，避免残留脏测试记录干扰并发统计
    kept_events = []
    for ev in state.get("events", []):
        if not event_resolved_at(ev) and ev.get("cable_id") not in target_sh_ids:
            archived = deepcopy(ev)
            archived["deleted_at"] = now_iso
            archived["delete_reason"] = "同步当前在途海缆时归档非在途记录"
            archived["deleted_scope"] = "shanghai"
            state.setdefault("deleted_events", []).insert(0, archived)
        else:
            kept_events.append(ev)
    state["events"] = kept_events

    kept_ext = []
    for ext in state.get("external_events", []):
        if not str(ext.get("repaired_at") or "").strip() and ext.get("cable_id") not in target_ext_ids:
            archived = deepcopy(ext)
            archived["deleted_at"] = now_iso
            archived["delete_reason"] = "同步当前在途海缆时归档非在途记录"
            archived["deleted_scope"] = "external"
            state.setdefault("deleted_events", []).insert(0, archived)
        else:
            kept_ext.append(ext)
    state["external_events"] = kept_ext

    # 校准 5 条目标海缆时间，并按当前槽路表重新生成对应的快照
    subsentry_app.calibrate_dec2026_baseline(state, refresh_snapshots=False)
    active_sh = [
        ev for ev in state["events"]
        if ev.get("cable_id") in target_sh_ids and not event_resolved_at(ev)
    ]
    for ev in sorted(active_sh, key=lambda e: subsentry_app._norm_ts(e.get("fault_time"))):
        subsentry_app._capture_event_snapshot(
            state, ev, trigger="sync_script", reason="同步当前在途中断海缆并生成快照"
        )

    subsentry_app._save_state(state)
    return {
        "backup_path": backup_path,
        "shanghai_active": [
            (get_cable_short_name(e["cable_id"]), e["fault_time"])
            for e in state["events"]
            if not event_resolved_at(e)
        ],
        "external_active": [
            (get_cable_short_name(e["cable_id"]), e["fault_time"])
            for e in state["external_events"]
            if not str(e.get("repaired_at") or "").strip()
        ],
    }


def main() -> int:
    result = sync_duty_state()
    print()
    print("======================================================")
    print("  SubSentry 当前在途中断海缆同步完成")
    print("======================================================")
    if result["backup_path"]:
        print(f"  原状态已自动备份至: {result['backup_path']}")
    print()
    print("  上海出口中断海缆（3 条）：")
    for label, ft in result["shanghai_active"]:
        print(f"    - {label:<10} 中断时间：{ft.replace('T', ' ')}")
    print()
    print("  外地出口中断海缆（2 条）：")
    for label, ft in result["external_active"]:
        print(f"    - {label:<10} 中断时间：{ft.replace('T', ' ')}")
    print("======================================================")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
