"""故障事件的五阶段流程、字段、渠道完成状态及独立「海缆已修复」生命周期。"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime


STAGES = [
    {
        "id": "first_report",
        "label": "首报",
        "channels": [
            ("phone", "电话传报"),
            ("email", "邮件传报"),
            ("sms", "短信传报"),
            ("supervisor_excel", "专业主管文件"),
        ],
        "required_fields": ["complaint_count"],
    },
    {
        "id": "impact_report",
        "label": "业务影响情况传报",
        "channels": [
            ("email_attachment", "邮件及附件"),
            ("wechat", "微信传报"),
        ],
        "required_fields": [],
    },
    {
        "id": "breakpoint_report",
        "label": "断点续报",
        "channels": [
            ("email", "邮件传报"),
            ("sms", "短信传报"),
            ("supervisor_excel", "专业主管文件"),
        ],
        "required_fields": ["distance_km", "complaint_count"],
    },
    {
        "id": "repair_plan_report",
        "label": "维修计划续报",
        "channels": [
            ("email", "邮件传报"),
            ("sms", "短信传报"),
            ("supervisor_excel", "专业主管文件"),
        ],
        "required_fields": [
            "repair_start_date", "expected_restore_date", "complaint_count"
        ],
    },
    {
        "id": "final_report",
        "label": "终报",
        "channels": [
            ("email", "邮件传报"),
            ("sms", "短信传报"),
            ("supervisor_excel", "专业主管文件"),
        ],
        "required_fields": ["actual_restore_time", "fault_cause", "complaint_count"],
    },
]

STAGE_BY_ID = {stage["id"]: stage for stage in STAGES}

DEFAULT_FIELDS = {
    "first_report": {"complaint_count": ""},
    "impact_report": {},
    "breakpoint_report": {"distance_km": "", "complaint_count": "0"},
    "repair_plan_report": {
        "repair_start_date": "",
        "expected_restore_date": "",
        "complaint_count": "0",
    },
    "final_report": {
        "actual_restore_time": "",
        "fault_cause": "",
        "complaint_count": "0",
    },
}


def parse_iso_datetime(value: str) -> datetime:
    """解析常见故障/修复时间字符串。"""
    text = str(value or "").strip()
    for fmt in (
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
    ):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    raise ValueError(f"时间格式无效：{value}（应为 YYYY-MM-DD HH:MM）")


def normalize_iso_minutes(value: str) -> str:
    """规范化时间为 YYYY-MM-DDTHH:MM 格式（若带秒则保留到秒）。"""
    dt = parse_iso_datetime(value)
    if dt.second:
        return dt.strftime("%Y-%m-%dT%H:%M:%S")
    return dt.strftime("%Y-%m-%dT%H:%M")


def applicable_stage_ids(cable: dict) -> list[str]:
    if cable.get("workflow_type") == "nanhui_impact_only":
        return ["impact_report"]
    return [stage["id"] for stage in STAGES]


def ensure_event_workflow(event: dict) -> dict:
    """补齐旧事件缺少的流程结构与生命周期字段，保留已有字段和完成记录。"""
    event.setdefault("repaired_at", "")
    event.setdefault("repair_note", "")
    event.setdefault("source_note", "")
    event.setdefault("edit_history", [])
    event.setdefault("snapshot_history", [])

    workflow = event.setdefault("workflow", {})
    fields = workflow.setdefault("fields", {})
    tasks = workflow.setdefault("tasks", {})

    for stage in STAGES:
        stage_id = stage["id"]
        stage_fields = fields.setdefault(stage_id, {})
        for key, value in DEFAULT_FIELDS[stage_id].items():
            stage_fields.setdefault(key, value)

        stage_tasks = tasks.setdefault(stage_id, {})
        for channel_id, _ in stage["channels"]:
            stage_tasks.setdefault(channel_id, {
                "completed": False,
                "completed_at": "",
            })
    return event


def _has_value(value) -> bool:
    return value is not None and str(value).strip() != ""


def stage_ready(event: dict, stage_id: str) -> bool:
    ensure_event_workflow(event)
    stage = STAGE_BY_ID[stage_id]
    fields = event["workflow"]["fields"][stage_id]
    return all(_has_value(fields.get(key)) for key in stage["required_fields"])


def stage_completed(event: dict, stage_id: str) -> bool:
    ensure_event_workflow(event)
    tasks = event["workflow"]["tasks"][stage_id]
    return bool(tasks) and all(item.get("completed", False) for item in tasks.values())


def event_resolved_at(event: dict) -> str:
    """
    判断海缆故障是否已恢复并返回恢复时间（R1）：
      1. 优先读取独立的 repaired_at（南汇与崇明通用的一键「海缆已修复」）；
      2. 兼容老数据：若 final_report 全部渠道已完成，优先取 actual_restore_time，否则取渠道完成时间。
    未恢复时返回空字符串。
    """
    repaired_at = str(event.get("repaired_at") or "").strip()
    if repaired_at:
        return repaired_at

    if not stage_completed(event, "final_report"):
        return ""
    actual_restore = str(
        event["workflow"]["fields"]["final_report"].get("actual_restore_time", "")
    ).strip()
    if actual_restore:
        return actual_restore
    tasks = event["workflow"]["tasks"]["final_report"].values()
    times = [item.get("completed_at", "") for item in tasks if item.get("completed_at")]
    return max(times) if times else ""


def mark_event_repaired(event: dict, repaired_at: str, repair_note: str = "") -> None:
    """标记海缆已修复（保留历史记录，退出并发中断集合）。"""
    ensure_event_workflow(event)
    norm_repaired = normalize_iso_minutes(repaired_at)
    repair_dt = parse_iso_datetime(norm_repaired)
    if event.get("fault_time"):
        try:
            fault_dt = parse_iso_datetime(event["fault_time"])
            if repair_dt < fault_dt:
                raise ValueError("修复时间不能早于故障发生时间")
        except ValueError as exc:
            if "不能早于" in str(exc):
                raise

    old_val = event.get("repaired_at", "")
    event["repaired_at"] = norm_repaired
    event["repair_note"] = str(repair_note or "").strip()
    event["edit_history"].append({
        "action": "mark_repaired",
        "at": datetime.now().isoformat(timespec="seconds"),
        "old_value": old_val,
        "new_value": norm_repaired,
        "note": event["repair_note"],
    })


def reopen_repaired_event(event: dict, reason: str) -> None:
    """撤销「海缆已修复」状态（受保护操作，需记录原因）。"""
    ensure_event_workflow(event)
    reason_clean = str(reason or "").strip()
    if not reason_clean:
        raise ValueError("撤销已修复状态必须填写原因")
    old_val = event.get("repaired_at", "")
    event["repaired_at"] = ""
    event["edit_history"].append({
        "action": "reopen_repair",
        "at": datetime.now().isoformat(timespec="seconds"),
        "old_value": old_val,
        "new_value": "",
        "reason": reason_clean,
    })


def _previous_applicable_completed(event: dict, cable: dict, stage_id: str) -> bool:
    applicable = applicable_stage_ids(cable)
    index = applicable.index(stage_id)
    return all(stage_completed(event, previous) for previous in applicable[:index])


def workflow_view(event: dict, cable: dict) -> dict:
    ensure_event_workflow(event)
    applicable = applicable_stage_ids(cable)
    stage_views = []
    completed_count = 0

    for stage in STAGES:
        stage_id = stage["id"]
        is_applicable = stage_id in applicable
        ready = stage_ready(event, stage_id)
        complete = is_applicable and stage_completed(event, stage_id)
        previous_complete = is_applicable and _previous_applicable_completed(
            event, cable, stage_id
        )
        tasks = event["workflow"]["tasks"][stage_id]
        any_task = any(item.get("completed", False) for item in tasks.values())
        field_values = event["workflow"]["fields"][stage_id]
        any_field = any(_has_value(value) and str(value) != "0" for value in field_values.values())

        if not is_applicable:
            status = "not_applicable"
        elif complete:
            status = "completed"
            completed_count += 1
        elif not ready and stage["required_fields"]:
            status = "in_progress" if any_task or any_field else "waiting"
        elif any_task:
            status = "in_progress"
        else:
            status = "not_started"

        stage_views.append({
            "id": stage_id,
            "label": stage["label"],
            "applicable": is_applicable,
            "ready": ready,
            "previous_complete": previous_complete,
            "can_complete": ready and previous_complete,
            "status": status,
            "fields": deepcopy(field_values),
            "tasks": [
                {
                    "id": channel_id,
                    "label": channel_label,
                    **deepcopy(tasks[channel_id]),
                }
                for channel_id, channel_label in stage["channels"]
            ],
        })

    total = len(applicable)
    resolved_at = event_resolved_at(event)
    repaired_at = str(event.get("repaired_at") or "").strip()
    return {
        "type": cable.get("workflow_type"),
        "stages": stage_views,
        "completed_count": completed_count,
        "total_count": total,
        "progress_percent": round(completed_count * 100 / total) if total else 0,
        "resolved": bool(resolved_at),
        "resolved_at": resolved_at,
        "repaired_at": repaired_at,
        "repair_note": event.get("repair_note", ""),
        "resolved_by": "manual_repair" if repaired_at else ("final_report" if resolved_at else ""),
    }


def update_stage_fields(event: dict, stage_id: str, values: dict) -> None:
    if stage_id not in STAGE_BY_ID:
        raise ValueError("无效的传报阶段")
    ensure_event_workflow(event)
    if stage_completed(event, stage_id) and stage_ready(event, stage_id):
        raise ValueError("该阶段已经完成，历史传报内容已锁定")
    allowed = set(DEFAULT_FIELDS[stage_id])
    fields = event["workflow"]["fields"][stage_id]

    for key, value in values.items():
        if key not in allowed:
            continue
        text = str(value or "").strip()
        if key == "complaint_count":
            try:
                count = int(text)
            except ValueError as exc:
                raise ValueError("用户申告数必须是非负整数") from exc
            if count < 0:
                raise ValueError("用户申告数不能小于0")
            text = str(count)
        if key == "distance_km" and text:
            try:
                if float(text) < 0:
                    raise ValueError
            except ValueError as exc:
                raise ValueError("断点距离必须是非负数字") from exc
        fields[key] = text


def set_task_completed(
    event: dict, cable: dict, stage_id: str, channel_id: str, completed: bool
) -> None:
    if stage_id not in applicable_stage_ids(cable):
        raise ValueError("该海缆不适用此传报阶段")
    stage = STAGE_BY_ID.get(stage_id)
    if not stage or channel_id not in dict(stage["channels"]):
        raise ValueError("无效的传报渠道")
    ensure_event_workflow(event)

    if completed:
        if not stage_ready(event, stage_id):
            raise ValueError("请先填写本阶段所需信息")
        if not _previous_applicable_completed(event, cable, stage_id):
            raise ValueError("请先完成前一个传报阶段")
    else:
        applicable = applicable_stage_ids(cable)
        stage_index = applicable.index(stage_id)
        for later_stage in applicable[stage_index + 1:]:
            later_tasks = event["workflow"]["tasks"][later_stage].values()
            if any(item.get("completed", False) for item in later_tasks):
                raise ValueError("后续阶段已有完成记录，不能取消当前阶段")

    task = event["workflow"]["tasks"][stage_id][channel_id]
    task["completed"] = bool(completed)
    task["completed_at"] = (
        datetime.now().isoformat(timespec="seconds") if completed else ""
    )
