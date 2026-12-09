"""
app.py — SubSentry 海缆故障传报系统
Flask Web 服务入口

核心能力：
  - 上海 8 段海缆故障传报全流程 + 独立「海缆已修复」生命周期（R1）
  - 出报前并发中断海缆（上海在途 + 青岛出口 TPE S1N / TPE S2）强确认（R2、R6）
  - 独立「模拟演练 / 影响试算」页面（/drill），零状态污染（R3）
  - 银行式业务锁：禁止同海缆静默覆盖、录入即固化快照、软作废留痕可恢复、自动备份（R4、R9）
  - 严格按实际业务中断时间（fault_time）排因果先后 + 路由腿级新增断腿差分（R5）
  - 临时路由倒接按故障日期双向区间过滤（R8）与槽路表新鲜度强提示（R7）
"""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from datetime import datetime
import gzip as _gzip
import json
import os
import shutil
import tempfile
from typing import Any
import uuid

from flask import Flask, Response, jsonify, render_template, request

from cable_config import (
    ALL_CABLE_BY_ID,
    ALL_CABLES,
    CABLE_BY_ID,
    CABLES,
    EXTERNAL_CABLE_BY_ID,
    EXTERNAL_CABLES,
    get_cable_short_name,
    match_route_to_cable_ids,
)
from circuit_analyzer import (
    analyze,
    bw_to_gbps,
    invalidate_cache,
    is_outbound,
    load_circuits_with_temp,
    parse_fault_date,
)
from comparison import compare as compare_manual
import data_source
from excel_builder import build_excel
from fault_workflow import (
    ensure_event_workflow,
    event_resolved_at,
    mark_event_repaired,
    normalize_iso_minutes,
    parse_iso_datetime,
    reopen_repaired_event,
    set_task_completed,
    stage_completed,
    stage_ready,
    update_stage_fields,
    workflow_view,
)
from report_builder import build_reports
from supervisor_excel import build_supervisor_excel

# ── 配置 ─────────────────────────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.abspath(
    os.environ.get("SUBSENTRY_DATA_DIR", os.path.join(BASE_DIR, "data"))
)
HOST = os.environ.get("SUBSENTRY_HOST", "0.0.0.0")
PORT = int(os.environ.get("SUBSENTRY_PORT", "8080"))
STATE_FILE = os.path.join(DATA_DIR, "fault_state.json")

# 2026-12 标准在途并发中断基线（依据用户核实与联通 2026-12-03 故障修复简报）
DEC2026_BASELINE_SHANGHAI = [
    {
        "cable_id": "APCN2_S3",
        "fault_time": "2026-08-26T14:37",
        "source_note": "值班核实补录（2026-08-26 14:37起持续中断，APCN2即将退役）",
    },
    {
        "cable_id": "TPE_S4",
        "fault_time": "2026-09-22T15:45",
        "source_note": (
            "值班机11-27备份业务中断时间；联通12-03简报：01-28 06:32发现Shunt故障，"
            "09-22重埋期间业务已中断，10-02恶化至光缆故障"
        ),
    },
    {
        "cable_id": "NCP_S3",
        "fault_time": "2026-11-09T21:31",
        "source_note": "按联通12-03简报校准实际故障时间（原11-09 21:39快照 / 12-02重录11-11 14:13）",
    },
]

DEC2026_BASELINE_EXTERNAL = [
    {
        "cable_id": "TPE_S1N",
        "fault_time": "2026-10-30T19:24",
        "source_note": "联通12-03简报：中国青岛-BU1，原故障点已修复，维修中发现新故障点",
    },
    {
        "cable_id": "TPE_S2",
        "fault_time": "2026-11-05T12:47",
        "source_note": "联通12-03简报：中国青岛-韩国巨济",
    },
]

app = Flask(__name__)
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 86400

app.config["COMPRESS_MIMETYPES"] = [
    "text/html", "text/css", "text/xml", "application/json",
    "application/javascript", "text/javascript",
]
app.config["COMPRESS_MIN_SIZE"] = 500
try:
    from flask_compress import Compress
    Compress(app)
except ImportError:
    pass


def _warm_cache() -> None:
    """启动时预读一次数据源。"""
    try:
        from circuit_analyzer import load_circuits
        load_circuits()
    except Exception as e:
        print(f"[warm_cache] 预加载数据源失败（首个请求将稍慢）：{e}")


_warm_cache()


# ── 时间与确认辅助 ────────────────────────────────────────────────────

def _norm_ts(value: str | None) -> str:
    """将时间字符串规范化为可按字典序精确比较的 ISO 秒级字符串。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return parse_iso_datetime(text).strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return text.replace(" ", "T")


def _short_mmdd(value: str | None) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        dt = parse_iso_datetime(text)
        return f"{dt.month:02d}-{dt.day:02d}"
    except ValueError:
        d = parse_fault_date(text)
        return f"{d.month:02d}-{d.day:02d}" if d else text[:10]


def _days_since(value: str | None) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = parse_iso_datetime(text)
        return max(0, (datetime.now() - dt).days)
    except ValueError:
        return None


def _matches_cable_confirm(cable_id: str, user_input: str) -> bool:
    """校验用户手工输入的海缆确认名（如 'NCP S3' / 'ncps3' / 'NCP_S3'）。"""
    clean = "".join(str(user_input or "").upper().split()).replace("_", "").replace("-", "")
    if not clean:
        return False
    expected_short = "".join(get_cable_short_name(cable_id).upper().split()).replace("_", "").replace("-", "")
    expected_id = "".join(cable_id.upper().split()).replace("_", "").replace("-", "")
    return clean in {expected_short, expected_id}


# ── 状态持久化与自动备份 ──────────────────────────────────────────────

def _ensure_external_event_shape(ev: dict) -> dict:
    ev.setdefault("repaired_at", "")
    ev.setdefault("repair_note", "")
    ev.setdefault("source_note", "")
    ev.setdefault("edit_history", [])
    return ev


def _load_state() -> dict:
    """从 JSON 文件加载故障状态，向后兼容仅含 events 的旧版文件。"""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                state = json.load(f)
                state.setdefault("events", [])
                state.setdefault("external_events", [])
                state.setdefault("deleted_events", [])
                for event in state["events"]:
                    ensure_event_workflow(event)
                for ext_ev in state["external_events"]:
                    _ensure_external_event_shape(ext_ev)
                return state
        except (json.JSONDecodeError, OSError):
            pass
    return {"events": [], "external_events": [], "deleted_events": []}


def _backup_state(reason: str) -> str:
    """受保护操作前自动备份 fault_state.json，保留最近 50 份。"""
    if not os.path.exists(STATE_FILE):
        return ""
    backup_root = os.path.join(data_source.BACKUP_DIR, "fault_state")
    os.makedirs(backup_root, exist_ok=True)
    safe_reason = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in reason)[:32]
    ts = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dst = os.path.join(backup_root, f"fault_state-{ts}-{safe_reason}.json")
    shutil.copy2(STATE_FILE, dst)

    backups = sorted(
        (
            os.path.join(backup_root, name)
            for name in os.listdir(backup_root)
            if name.startswith("fault_state-") and name.endswith(".json")
        ),
        key=os.path.getmtime,
        reverse=True,
    )
    for old_file in backups[50:]:
        try:
            os.remove(old_file)
        except OSError:
            pass
    return dst


def _save_state(state: dict) -> None:
    state.setdefault("events", [])
    state.setdefault("external_events", [])
    state.setdefault("deleted_events", [])
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix="fault-state-", suffix=".json", dir=os.path.dirname(STATE_FILE)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, STATE_FILE)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _external_resolved_at(ext_ev: dict) -> str:
    return str(ext_ev.get("repaired_at") or "").strip()


def _get_shanghai_broken_ids(state: dict) -> list[str]:
    """提取当前未恢复的上海 8 段海缆 id 列表。"""
    seen = set()
    result = []
    for ev in state.get("events", []):
        ensure_event_workflow(ev)
        if event_resolved_at(ev):
            continue
        cid = ev["cable_id"]
        if cid in CABLE_BY_ID and cid not in seen:
            seen.add(cid)
            result.append(cid)
    return result


def _get_external_broken_ids(state: dict) -> list[str]:
    """提取当前未恢复的外地出口（青岛）海缆 id 列表。"""
    seen = set()
    result = []
    for ev in state.get("external_events", []):
        if _external_resolved_at(ev):
            continue
        cid = ev.get("cable_id", "")
        if cid in EXTERNAL_CABLE_BY_ID and cid not in seen:
            seen.add(cid)
            result.append(cid)
    return result


def _get_broken_ids(state: dict) -> list[str]:
    """提取当前所有处于中断状态的海缆 id 列表（上海在途 + 外地出口并发）。"""
    seen = set()
    result = []
    for cid in [*_get_shanghai_broken_ids(state), *_get_external_broken_ids(state)]:
        if cid not in seen:
            seen.add(cid)
            result.append(cid)
    return result


def _build_active_concurrent_list(
    state: dict,
    exclude_cable_id: str = "",
    as_of_fault_time: str = "",
) -> list[dict]:
    """
    构建当前（或在指定 as_of_fault_time 时点）处于中断状态的在途海缆清单，
    供首页顶部常驻横幅与出报前并发确认弹窗展示（R2）。
    """
    target_ts = _norm_ts(as_of_fault_time) if as_of_fault_time else ""
    items: list[dict] = []

    all_records = [
        *(
            {**ev, "_scope": "shanghai", "_resolved_at": event_resolved_at(ev)}
            for ev in state.get("events", [])
        ),
        *(
            {**ev, "_scope": "external", "_resolved_at": _external_resolved_at(ev)}
            for ev in state.get("external_events", [])
        ),
    ]
    all_records.sort(key=lambda r: (_norm_ts(r.get("fault_time")), _norm_ts(r.get("created_at"))))

    for rec in all_records:
        cid = rec.get("cable_id", "")
        if not cid or cid == exclude_cable_id:
            continue
        resolved_at = rec["_resolved_at"]
        fault_ts = _norm_ts(rec.get("fault_time"))

        if target_ts:
            # 若指定了目标故障时间，仅列出在该故障发生时已断且尚未修复的前序海缆
            if fault_ts and fault_ts > target_ts:
                continue
            if resolved_at and _norm_ts(resolved_at) <= target_ts:
                continue
        else:
            if resolved_at:
                continue

        cable_info = ALL_CABLE_BY_ID.get(cid, {})
        days = _days_since(rec.get("fault_time"))
        items.append({
            "event_id": rec.get("id", ""),
            "cable_id": cid,
            "cable_label": get_cable_short_name(cid),
            "landing": cable_info.get("landing", ""),
            "route_desc": cable_info.get("route_desc", ""),
            "is_external": rec["_scope"] == "external",
            "fault_time": rec.get("fault_time", ""),
            "days_active": days,
            "long_running": bool(days is not None and days >= 30),
            "source_note": rec.get("source_note", ""),
        })
    return items


def _build_cables_status(state: dict) -> list[dict]:
    broken_set = set(_get_shanghai_broken_ids(state))
    return [
        {"id": c["id"], "status": "broken" if c["id"] in broken_set else "normal"}
        for c in CABLES
    ]


def _build_external_cables_view(state: dict) -> list[dict]:
    ext_broken = set(_get_external_broken_ids(state))
    active_by_cid: dict[str, dict] = {}
    for ev in state.get("external_events", []):
        if not _external_resolved_at(ev):
            active_by_cid[ev["cable_id"]] = ev

    result = []
    for c in EXTERNAL_CABLES:
        active_ev = active_by_cid.get(c["id"])
        result.append({
            "id": c["id"],
            "cable": c["cable"],
            "segment": c["segment"],
            "label": f"{c['cable']} {c['segment']}",
            "landing": c["landing"],
            "route_desc": c["route_desc"],
            "direction": c["direction"],
            "is_external": True,
            "status": "broken" if c["id"] in ext_broken else "normal",
            "active_event": active_ev,
        })
    return result


def _state_payload(state: dict) -> dict:
    return {
        "events": state.get("events", []),
        "external_events": state.get("external_events", []),
        "deleted_events": state.get("deleted_events", []),
        "cables": _build_cables_status(state),
        "external_cables": _build_external_cables_view(state),
        "active_concurrent": _build_active_concurrent_list(state),
    }


# ── 路由 ──────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/drill")
def drill_page():
    """独立的「模拟演练 / 影响试算」页面，完全不修改正式故障记录（R3）。"""
    return render_template("drill.html")


# ── 前端第三方资源（预压缩）──────────────────────────────────────────
_VENDOR_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "vendor")
_VENDOR_GZ_CACHE: dict[str, bytes] = {}
_VENDOR_MIME = {".js": "text/javascript", ".css": "text/css"}


@app.route("/assets/vendor/<path:filename>")
def vendor_asset(filename: str):
    safe = os.path.basename(filename)
    path = os.path.join(_VENDOR_DIR, safe)
    if not os.path.isfile(path):
        return jsonify({"error": "not found"}), 404

    ctype = _VENDOR_MIME.get(os.path.splitext(safe)[1].lower(), "application/octet-stream")
    accepts_gzip = "gzip" in request.headers.get("Accept-Encoding", "")

    if accepts_gzip:
        body = _VENDOR_GZ_CACHE.get(safe)
        if body is None:
            with open(path, "rb") as f:
                body = _gzip.compress(f.read(), 6)
            _VENDOR_GZ_CACHE[safe] = body
        resp = Response(body, mimetype=ctype)
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
    else:
        with open(path, "rb") as f:
            resp = Response(f.read(), mimetype=ctype)

    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


# ── 数据源（槽路表上传与新鲜度）─────────────────────────────────────

@app.route("/api/datasource")
def api_datasource():
    return jsonify(data_source.get_status())


@app.route("/api/upload", methods=["POST"])
def api_upload():
    if "file" not in request.files:
        return jsonify({"error": "未收到上传文件（字段名应为 file）"}), 400
    f = request.files["file"]
    if not f or not f.filename:
        return jsonify({"error": "未选择文件"}), 400

    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in data_source.ALLOWED_EXT:
        return jsonify({"error": f"文件不是 Excel（仅支持 {'/'.join(sorted(data_source.ALLOWED_EXT))}）"}), 400

    tmp_fd, tmp_path = tempfile.mkstemp(suffix=ext)
    try:
        os.close(tmp_fd)
        f.save(tmp_path)
        status = data_source.save_uploaded(tmp_path, f.filename)
    except data_source.DataSourceError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"保存失败：{e}"}), 500
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    invalidate_cache()
    # 重新读取一次以确保最新统计被缓存并返回
    return jsonify({"ok": True, "datasource": data_source.get_status()})


@app.route("/api/compare")
def api_compare():
    cable_id = request.args.get("cable_id", "").strip()
    if not cable_id or cable_id not in CABLE_BY_ID:
        return jsonify({"error": "无效的 cable_id"}), 400
    return jsonify(compare_manual(cable_id))


@app.route("/api/cables")
def api_cables():
    """返回上海 8 条海缆段落配置 + 当前故障状态。"""
    state = _load_state()
    broken_set = set(_get_shanghai_broken_ids(state))

    result = []
    for c in CABLES:
        result.append({
            "id":        c["id"],
            "cable":     c["cable"],
            "segment":   c["segment"],
            "landing":   c["landing"],
            "route_desc": c["route_desc"],
            "direction": c["direction"],
            "noc":       c["noc"],
            "workflow_type": c["workflow_type"],
            "responsible": c["responsible"],
            "status":    "broken" if c["id"] in broken_set else "normal",
        })
    return jsonify(result)


@app.route("/api/external-cables")
def api_external_cables():
    """返回外地出口（青岛 TPE S1N / TPE S2）海缆配置与在途状态（R6）。"""
    state = _load_state()
    return jsonify({
        "external_cables": _build_external_cables_view(state),
        "external_events": state.get("external_events", []),
    })


# ── 正式故障生命周期与业务锁（R1、R2、R4、R9）────────────────────────

@app.route("/api/fault/precheck", methods=["POST"])
def api_precheck_fault():
    """出报前预检：检查同海缆未修复冲突、并发在途海缆清单、槽路表新鲜度及历史日期提示。"""
    data = request.get_json(silent=True) or {}
    cable_id = str(data.get("cable_id", "")).strip()
    fault_time = str(data.get("fault_time", "")).strip()
    if not cable_id or cable_id not in CABLE_BY_ID:
        return jsonify({"error": "无效的 cable_id"}), 400
    if not fault_time:
        return jsonify({"error": "缺少 fault_time"}), 400
    try:
        norm_ft = normalize_iso_minutes(fault_time)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    state = _load_state()
    existing = next(
        (e for e in state["events"] if e["cable_id"] == cable_id and not event_resolved_at(e)),
        None,
    )
    concurrent = _build_active_concurrent_list(
        state, exclude_cable_id=cable_id, as_of_fault_time=norm_ft
    )
    days_ago = _days_since(norm_ft)
    return jsonify({
        "cable_id": cable_id,
        "cable_label": get_cable_short_name(cable_id),
        "fault_time": norm_ft,
        "conflict_event": existing,
        "active_concurrent": concurrent,
        "is_historical_warning": bool(days_ago is not None and days_ago >= 7),
        "fault_days_ago": days_ago,
        "datasource": data_source.get_source_fingerprint(),
    })


@app.route("/api/fault", methods=["POST"])
def api_add_fault():
    """
    正式录入一条上海海缆故障事件：
      1. R4.1 禁止静默覆盖同海缆未修复记录（返回 409 ACTIVE_FAULT_CONFLICT）
      2. R2   存在其他并发中断海缆时，必须经前端显式确认（concurrent_confirmed=True）
      3. R4.2 录入当下立即生成锁定快照（含数据源版本、并发条件与分析结果）
    """
    data = request.get_json(silent=True) or {}
    cable_id = str(data.get("cable_id", "")).strip()
    fault_time_raw = str(data.get("fault_time", "")).strip()
    source_note = str(data.get("source_note", "")).strip()
    concurrent_confirmed = bool(data.get("concurrent_confirmed", False))

    if not cable_id or cable_id not in CABLE_BY_ID:
        return jsonify({"error": "无效的 cable_id"}), 400
    if not fault_time_raw:
        return jsonify({"error": "缺少 fault_time"}), 400
    try:
        fault_time = normalize_iso_minutes(fault_time_raw)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    state = _load_state()

    # R4.1：同海缆已有未修复记录时严禁静默覆盖
    existing = next(
        (e for e in state["events"] if e["cable_id"] == cable_id and not event_resolved_at(e)),
        None,
    )
    if existing:
        return jsonify({
            "error": (
                f"{get_cable_short_name(cable_id)} 已有未修复的在途故障记录"
                f"（故障时间：{existing.get('fault_time', '')}），受业务锁保护禁止直接覆盖。"
            ),
            "code": "ACTIVE_FAULT_CONFLICT",
            "existing_event": {
                "id": existing["id"],
                "cable_id": cable_id,
                "cable_label": get_cable_short_name(cable_id),
                "fault_time": existing.get("fault_time", ""),
                "created_at": existing.get("created_at", ""),
            },
        }), 409

    # R2：存在其他并发中断海缆时必须逐条核实确认
    concurrent = _build_active_concurrent_list(
        state, exclude_cable_id=cable_id, as_of_fault_time=fault_time
    )
    if concurrent and not concurrent_confirmed:
        return jsonify({
            "error": "当前存在其他在途中断海缆，请先核实并发状态后再生成正式通报",
            "code": "CONCURRENT_CONFIRM_REQUIRED",
            "active_concurrent": concurrent,
            "datasource": data_source.get_source_fingerprint(),
        }), 409

    now_iso = datetime.now().isoformat(timespec="seconds")
    ds_fp = data_source.get_source_fingerprint()
    event = {
        "id": str(uuid.uuid4()),
        "cable_id": cable_id,
        "fault_time": fault_time,
        "created_at": now_iso,
        "source_note": source_note,
        "datasource_at_entry": ds_fp,
        "concurrent_confirmed_at": now_iso if concurrent else "",
    }
    ensure_event_workflow(event)
    state["events"].append(event)

    # R4.2：录入当下立即固化初始快照，避免后续换表或补录静默篡改已发结果
    _capture_event_snapshot(state, event, trigger="entry", reason="正式录入自动锁定初始快照")
    _save_state(state)

    return _build_analysis_response_for_event(state, event["id"])


@app.route("/api/fault/<event_id>/repair", methods=["POST"])
def api_repair_fault(event_id: str):
    """一键标记海缆已修复（南汇与崇明通用，不删除历史记录）（R1）。"""
    data = request.get_json(silent=True) or {}
    repaired_at = str(data.get("repaired_at", "")).strip() or datetime.now().strftime("%Y-%m-%dT%H:%M")
    repair_note = str(data.get("repair_note", "")).strip()

    state = _load_state()
    event = _find_target_event(state, event_id, "", "")
    if not event:
        return jsonify({"error": "找不到该故障事件"}), 404
    try:
        mark_event_repaired(event, repaired_at, repair_note)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    _save_state(state)
    return _build_analysis_response_for_event(state, event_id)


@app.route("/api/fault/<event_id>/reopen", methods=["POST"])
def api_reopen_fault(event_id: str):
    """受保护撤销「海缆已修复」状态，需输入海缆名与原因（R1、R4）。"""
    data = request.get_json(silent=True) or {}
    confirm_cable = str(data.get("confirm_cable", "")).strip()
    reason = str(data.get("reason", "")).strip()

    state = _load_state()
    event = _find_target_event(state, event_id, "", "")
    if not event:
        return jsonify({"error": "找不到该故障事件"}), 404
    cable_id = event["cable_id"]

    if not _matches_cable_confirm(cable_id, confirm_cable):
        return jsonify({
            "error": f"海缆名称核验未通过，请输入「{get_cable_short_name(cable_id)}」确认撤销修复状态"
        }), 400

    clash = next(
        (
            e for e in state["events"]
            if e["id"] != event_id and e["cable_id"] == cable_id and not event_resolved_at(e)
        ),
        None,
    )
    if clash:
        return jsonify({
            "error": f"{get_cable_short_name(cable_id)} 当前已有另一条在途未修复记录，不能同时重新打开本条"
        }), 409

    try:
        _backup_state("reopen-fault")
        reopen_repaired_event(event, reason)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    _save_state(state)
    return _build_analysis_response_for_event(state, event_id)


@app.route("/api/fault/<event_id>/meta", methods=["PATCH"])
def api_update_fault_meta(event_id: str):
    """更正故障时间与来源备注，完整记录旧值与原因留痕（R4.4）。"""
    data = request.get_json(silent=True) or {}
    new_ft_raw = str(data.get("fault_time", "")).strip()
    new_note = data.get("source_note")
    reason = str(data.get("reason", "")).strip()
    recalc = bool(data.get("recalculate_snapshot", False))

    state = _load_state()
    event = _find_target_event(state, event_id, "", "")
    if not event:
        return jsonify({"error": "找不到该故障事件"}), 404
    ensure_event_workflow(event)

    changed = False
    if new_ft_raw:
        try:
            norm_ft = normalize_iso_minutes(new_ft_raw)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if norm_ft != event.get("fault_time"):
            if not reason:
                return jsonify({"error": "更正故障发生时间必须填写更正原因或依据"}), 400
            if event.get("repaired_at"):
                if parse_iso_datetime(event["repaired_at"]) < parse_iso_datetime(norm_ft):
                    return jsonify({"error": "更正后的故障时间不能晚于已记录的修复时间"}), 400
            _backup_state("edit-fault-time")
            old_ft = event.get("fault_time", "")
            event["fault_time"] = norm_ft
            event["edit_history"].append({
                "action": "edit_fault_time",
                "at": datetime.now().isoformat(timespec="seconds"),
                "old_value": old_ft,
                "new_value": norm_ft,
                "reason": reason,
            })
            changed = True

    if new_note is not None:
        clean_note = str(new_note).strip()
        if clean_note != event.get("source_note", ""):
            old_note = event.get("source_note", "")
            event["source_note"] = clean_note
            event["edit_history"].append({
                "action": "edit_source_note",
                "at": datetime.now().isoformat(timespec="seconds"),
                "old_value": old_note,
                "new_value": clean_note,
                "reason": reason or "补充来源备注",
            })
            changed = True

    if recalc:
        if not changed:
            _backup_state("recalc-meta")
        _capture_event_snapshot(
            state, event, trigger="edit_meta", reason=reason or "更正事件信息后重新核算快照"
        )

    _save_state(state)
    return _build_analysis_response_for_event(state, event_id)


@app.route("/api/fault/<event_id>/recalculate", methods=["POST"])
def api_recalculate_snapshot(event_id: str):
    """
    显式基于当前最新槽路表与并发状态重新核算本次故障快照（R4.2）。
    旧快照自动归档至 snapshot_history，不静默丢失。
    """
    data = request.get_json(silent=True) or {}
    reason = str(data.get("reason", "")).strip() or "值班员手动基于当前槽路表重新核算"

    state = _load_state()
    event = _find_target_event(state, event_id, "", "")
    if not event:
        return jsonify({"error": "找不到该故障事件"}), 404

    _backup_state("recalc-snapshot")
    _capture_event_snapshot(state, event, trigger="recalculate", reason=reason)
    _save_state(state)
    return _build_analysis_response_for_event(state, event_id)


@app.route("/api/fault/<event_id>/workflow", methods=["PATCH"])
def api_update_workflow(event_id: str):
    data = request.get_json(silent=True) or {}
    stage_id = str(data.get("stage_id", "")).strip()
    fields = data.get("fields") or {}
    state = _load_state()
    event = _find_target_event(state, event_id, "", "")
    if not event:
        return jsonify({"error": "找不到该故障事件"}), 404
    try:
        update_stage_fields(event, stage_id, fields)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    _save_state(state)
    return _build_analysis_response_for_event(state, event_id)


@app.route("/api/fault/<event_id>/task", methods=["PATCH"])
def api_update_task(event_id: str):
    """确认传报渠道完成状态。注意：取消勾选不再抹除已锁定的业务影响快照（修复 P6）。"""
    data = request.get_json(silent=True) or {}
    stage_id = str(data.get("stage_id", "")).strip()
    channel_id = str(data.get("channel_id", "")).strip()
    completed = bool(data.get("completed", False))
    state = _load_state()
    event = _find_target_event(state, event_id, "", "")
    if not event:
        return jsonify({"error": "找不到该故障事件"}), 404
    cable = CABLE_BY_ID.get(event.get("cable_id"))
    try:
        set_task_completed(event, cable, stage_id, channel_id, completed)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if stage_id == "impact_report" and completed and stage_completed(event, "impact_report"):
        if not event.get("impact_snapshot"):
            _capture_event_snapshot(
                state, event, trigger="workflow_lock", reason="影响传报渠道确认完成固化快照"
            )
        else:
            event["impact_snapshot"]["workflow_confirmed_at"] = datetime.now().isoformat(
                timespec="seconds"
            )
    _save_state(state)
    return _build_analysis_response_for_event(state, event_id)


def _void_shanghai_event(state: dict, event_id: str, confirm_cable: str, reason: str):
    event = _find_target_event(state, event_id, "", "")
    if not event:
        return None, ("找不到该故障事件", 404)
    cid = event["cable_id"]
    short = get_cable_short_name(cid)
    if not _matches_cable_confirm(cid, confirm_cable):
        return None, (f"受业务锁保护：作废记录必须准确输入海缆名称「{short}」", 400)
    if not reason:
        return None, ("受业务锁保护：作废故障记录必须填写作废原因", 400)

    _backup_state("void-fault")
    state["events"] = [e for e in state["events"] if e["id"] != event_id]
    archived = deepcopy(event)
    archived["deleted_at"] = datetime.now().isoformat(timespec="seconds")
    archived["delete_reason"] = reason
    archived["deleted_scope"] = "shanghai"
    state.setdefault("deleted_events", []).insert(0, archived)
    _save_state(state)
    return archived, None


@app.route("/api/fault/<event_id>/void", methods=["POST"])
def api_void_fault(event_id: str):
    """受业务锁保护的误录作废（软删除，移入 deleted_events 可审计可恢复）（R4.3）。"""
    data = request.get_json(silent=True) or {}
    confirm_cable = str(data.get("confirm_cable", "")).strip()
    reason = str(data.get("reason", "")).strip()
    state = _load_state()
    _, err = _void_shanghai_event(state, event_id, confirm_cable, reason)
    if err:
        return jsonify({"error": err[0]}), err[1]
    return jsonify(_state_payload(state))


@app.route("/api/fault/<event_id>", methods=["DELETE"])
def api_remove_fault(event_id: str):
    """兼容 DELETE 路径，但同样强制执行业务锁校验（禁止无确认直接物理删除）。"""
    data = request.get_json(silent=True) or {}
    confirm_cable = str(
        data.get("confirm_cable") or request.args.get("confirm_cable") or ""
    ).strip()
    reason = str(data.get("reason") or request.args.get("reason") or "").strip()
    state = _load_state()
    _, err = _void_shanghai_event(state, event_id, confirm_cable, reason)
    if err:
        return jsonify({"error": err[0], "code": "BUSINESS_LOCK_REQUIRED"}), err[1]
    return jsonify(_state_payload(state))


@app.route("/api/deleted-fault/<event_id>/restore", methods=["POST"])
def api_restore_deleted_fault(event_id: str):
    """从已作废记录列表恢复一条故障记录（R4.3）。"""
    state = _load_state()
    deleted_list = state.get("deleted_events", [])
    target = next((e for e in deleted_list if e.get("id") == event_id), None)
    if not target:
        return jsonify({"error": "找不到该已作废记录"}), 404

    scope = target.get("deleted_scope", "shanghai")
    cid = target.get("cable_id", "")

    if scope == "external":
        if not _external_resolved_at(target):
            clash = next(
                (e for e in state["external_events"] if e["cable_id"] == cid and not _external_resolved_at(e)),
                None,
            )
            if clash:
                return jsonify({"error": f"{get_cable_short_name(cid)} 当前已有在途记录，无法直接恢复未修复旧记录"}), 409
    else:
        if not event_resolved_at(target):
            clash = next(
                (e for e in state["events"] if e["cable_id"] == cid and not event_resolved_at(e)),
                None,
            )
            if clash:
                return jsonify({"error": f"{get_cable_short_name(cid)} 当前已有在途记录，无法直接恢复未修复旧记录"}), 409

    _backup_state("restore-fault")
    state["deleted_events"] = [e for e in deleted_list if e.get("id") != event_id]
    restored = deepcopy(target)
    old_reason = restored.pop("delete_reason", "")
    restored.pop("deleted_at", None)
    restored.pop("deleted_scope", None)
    restored.setdefault("edit_history", []).append({
        "action": "restore_deleted",
        "at": datetime.now().isoformat(timespec="seconds"),
        "note": f"从作废记录恢复（原作废原因：{old_reason}）",
    })
    if scope == "external":
        state["external_events"].append(_ensure_external_event_shape(restored))
    else:
        state["events"].append(ensure_event_workflow(restored))
    _save_state(state)
    return jsonify(_state_payload(state))


# ── 外地出口（青岛 TPE S1N / TPE S2）并发中断管理（R6）────────────────

@app.route("/api/external-fault", methods=["POST"])
def api_add_external_fault():
    """登记一条外地出口（青岛）并发中断海缆记录。"""
    data = request.get_json(silent=True) or {}
    cable_id = str(data.get("cable_id", "")).strip()
    fault_time_raw = str(data.get("fault_time", "")).strip()
    source_note = str(data.get("source_note", "")).strip()

    if cable_id not in EXTERNAL_CABLE_BY_ID:
        return jsonify({"error": "无效的外地出口海缆段落"}), 400
    if not fault_time_raw:
        return jsonify({"error": "请填写外地海缆故障发生时间"}), 400
    try:
        fault_time = normalize_iso_minutes(fault_time_raw)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    state = _load_state()
    existing = next(
        (
            e for e in state["external_events"]
            if e["cable_id"] == cable_id and not _external_resolved_at(e)
        ),
        None,
    )
    if existing:
        return jsonify({
            "error": f"{get_cable_short_name(cable_id)} 已处于并发中断状态（{existing.get('fault_time', '')}），请勿重复登记",
            "code": "ACTIVE_FAULT_CONFLICT",
            "existing_event": existing,
        }), 409

    ext_ev = _ensure_external_event_shape({
        "id": str(uuid.uuid4()),
        "cable_id": cable_id,
        "fault_time": fault_time,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "source_note": source_note,
    })
    state["external_events"].append(ext_ev)
    _save_state(state)
    return jsonify(_state_payload(state))


@app.route("/api/external-fault/<ext_id>/repair", methods=["POST"])
def api_repair_external_fault(ext_id: str):
    """标记外地出口海缆已修复，退出并发计算并保留历史。"""
    data = request.get_json(silent=True) or {}
    repaired_at_raw = str(data.get("repaired_at", "")).strip() or datetime.now().strftime("%Y-%m-%dT%H:%M")
    repair_note = str(data.get("repair_note", "")).strip()

    state = _load_state()
    ext_ev = next((e for e in state["external_events"] if e["id"] == ext_id), None)
    if not ext_ev:
        return jsonify({"error": "找不到该外地出口故障记录"}), 404

    try:
        norm_rep = normalize_iso_minutes(repaired_at_raw)
        if parse_iso_datetime(norm_rep) < parse_iso_datetime(ext_ev["fault_time"]):
            return jsonify({"error": "修复时间不能早于故障发生时间"}), 400
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    _ensure_external_event_shape(ext_ev)
    old_val = ext_ev.get("repaired_at", "")
    ext_ev["repaired_at"] = norm_rep
    ext_ev["repair_note"] = repair_note
    ext_ev["edit_history"].append({
        "action": "mark_repaired",
        "at": datetime.now().isoformat(timespec="seconds"),
        "old_value": old_val,
        "new_value": norm_rep,
        "note": repair_note,
    })
    _save_state(state)
    return jsonify(_state_payload(state))


@app.route("/api/external-fault/<ext_id>/meta", methods=["PATCH"])
def api_update_external_fault_meta(ext_id: str):
    """更正外地出口故障时间或备注（留痕）。"""
    data = request.get_json(silent=True) or {}
    new_ft_raw = str(data.get("fault_time", "")).strip()
    new_note = data.get("source_note")
    reason = str(data.get("reason", "")).strip()

    state = _load_state()
    ext_ev = next((e for e in state["external_events"] if e["id"] == ext_id), None)
    if not ext_ev:
        return jsonify({"error": "找不到该外地出口故障记录"}), 404
    _ensure_external_event_shape(ext_ev)

    if new_ft_raw:
        try:
            norm_ft = normalize_iso_minutes(new_ft_raw)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if norm_ft != ext_ev.get("fault_time"):
            if not reason:
                return jsonify({"error": "更正故障时间请填写原因或依据"}), 400
            _backup_state("edit-external-time")
            old_ft = ext_ev.get("fault_time", "")
            ext_ev["fault_time"] = norm_ft
            ext_ev["edit_history"].append({
                "action": "edit_fault_time",
                "at": datetime.now().isoformat(timespec="seconds"),
                "old_value": old_ft,
                "new_value": norm_ft,
                "reason": reason,
            })

    if new_note is not None:
        clean_note = str(new_note).strip()
        if clean_note != ext_ev.get("source_note", ""):
            old_note = ext_ev.get("source_note", "")
            ext_ev["source_note"] = clean_note
            ext_ev["edit_history"].append({
                "action": "edit_source_note",
                "at": datetime.now().isoformat(timespec="seconds"),
                "old_value": old_note,
                "new_value": clean_note,
                "reason": reason or "更新来源备注",
            })

    _save_state(state)
    return jsonify(_state_payload(state))


@app.route("/api/external-fault/<ext_id>/void", methods=["POST"])
def api_void_external_fault(ext_id: str):
    """受保护作废外地出口故障记录。"""
    data = request.get_json(silent=True) or {}
    confirm_cable = str(data.get("confirm_cable", "")).strip()
    reason = str(data.get("reason", "")).strip()

    state = _load_state()
    ext_ev = next((e for e in state["external_events"] if e["id"] == ext_id), None)
    if not ext_ev:
        return jsonify({"error": "找不到该外地出口故障记录"}), 404

    cid = ext_ev["cable_id"]
    if not _matches_cable_confirm(cid, confirm_cable):
        return jsonify({"error": f"请输入海缆名称「{get_cable_short_name(cid)}」确认作废"}), 400
    if not reason:
        return jsonify({"error": "请填写作废原因"}), 400

    _backup_state("void-external")
    state["external_events"] = [e for e in state["external_events"] if e["id"] != ext_id]
    archived = deepcopy(ext_ev)
    archived["deleted_at"] = datetime.now().isoformat(timespec="seconds")
    archived["delete_reason"] = reason
    archived["deleted_scope"] = "external"
    state.setdefault("deleted_events", []).insert(0, archived)
    _save_state(state)
    return jsonify(_state_payload(state))


# ── 值班机 2026-12 五条在途中断一键校准（§5 & §9.3）────────────────────

def calibrate_dec2026_baseline(state: dict, refresh_snapshots: bool = True) -> dict:
    """
    将 state 中的在途海缆校准为确认的 5 条基线（上海 APCN2 S3 / TPE S4 / NCP S3
    + 青岛 TPE S1N / TPE S2）。已有同海缆在途记录时原地更正并记录旧值到 edit_history，
    不丢失任何历史痕迹。
    """
    now_iso = datetime.now().isoformat(timespec="seconds")
    ds_fp = data_source.get_source_fingerprint()
    touched_sh_events: list[dict] = []

    for item in DEC2026_BASELINE_SHANGHAI:
        cid = item["cable_id"]
        target_ft = item["fault_time"]
        note = item["source_note"]
        existing = next(
            (e for e in state["events"] if e["cable_id"] == cid and not event_resolved_at(e)),
            None,
        )
        if existing:
            ensure_event_workflow(existing)
            if existing.get("fault_time") != target_ft:
                old_ft = existing.get("fault_time", "")
                existing["fault_time"] = target_ft
                existing["edit_history"].append({
                    "action": "baseline_calibrate",
                    "at": now_iso,
                    "old_value": old_ft,
                    "new_value": target_ft,
                    "reason": note,
                })
            existing["source_note"] = note
            touched_sh_events.append(existing)
        else:
            ev = ensure_event_workflow({
                "id": str(uuid.uuid4()),
                "cable_id": cid,
                "fault_time": target_ft,
                "created_at": now_iso,
                "source_note": note,
                "datasource_at_entry": ds_fp,
            })
            ev["edit_history"].append({
                "action": "baseline_backfill",
                "at": now_iso,
                "old_value": "",
                "new_value": target_ft,
                "reason": note,
            })
            state["events"].append(ev)
            touched_sh_events.append(ev)

    for item in DEC2026_BASELINE_EXTERNAL:
        cid = item["cable_id"]
        target_ft = item["fault_time"]
        note = item["source_note"]
        existing = next(
            (e for e in state["external_events"] if e["cable_id"] == cid and not _external_resolved_at(e)),
            None,
        )
        if existing:
            _ensure_external_event_shape(existing)
            if existing.get("fault_time") != target_ft:
                old_ft = existing.get("fault_time", "")
                existing["fault_time"] = target_ft
                existing["edit_history"].append({
                    "action": "baseline_calibrate",
                    "at": now_iso,
                    "old_value": old_ft,
                    "new_value": target_ft,
                    "reason": note,
                })
            existing["source_note"] = note
        else:
            ext_ev = _ensure_external_event_shape({
                "id": str(uuid.uuid4()),
                "cable_id": cid,
                "fault_time": target_ft,
                "created_at": now_iso,
                "source_note": note,
            })
            ext_ev["edit_history"].append({
                "action": "baseline_backfill",
                "at": now_iso,
                "old_value": "",
                "new_value": target_ft,
                "reason": note,
            })
            state["external_events"].append(ext_ev)

    # 按实际故障时间排序事件列表，方便前端直观展示
    state["events"].sort(key=lambda e: (_norm_ts(e.get("fault_time")), _norm_ts(e.get("created_at"))), reverse=True)
    state["external_events"].sort(key=lambda e: (_norm_ts(e.get("fault_time")), _norm_ts(e.get("created_at"))), reverse=True)

    if refresh_snapshots:
        for ev in sorted(touched_sh_events, key=lambda e: _norm_ts(e.get("fault_time"))):
            if not ev.get("impact_snapshot"):
                _capture_event_snapshot(
                    state, ev, trigger="calibrate", reason="2026-12在途海缆基线校准补齐快照"
                )
    return state


@app.route("/api/admin/calibrate-202612", methods=["POST"])
def api_calibrate_202612():
    """一键校准值班机当前 5 条在途中断海缆（自动备份原 fault_state.json）。"""
    data = request.get_json(silent=True) or {}
    recalc_all = bool(data.get("recalculate_snapshots", False))
    state = _load_state()
    backup_path = _backup_state("calibrate-202612")
    calibrate_dec2026_baseline(state, refresh_snapshots=True)
    if recalc_all:
        for ev in state["events"]:
            if ev["cable_id"] in {"APCN2_S3", "TPE_S4", "NCP_S3"} and not event_resolved_at(ev):
                _capture_event_snapshot(
                    state, ev, trigger="calibrate", reason="基线校准按当前槽路表刷新快照"
                )
    _save_state(state)
    payload = _state_payload(state)
    payload["ok"] = True
    payload["backup_file"] = os.path.basename(backup_path) if backup_path else ""
    return jsonify(payload)


# ── 状态查询、正式分析与下载 ─────────────────────────────────────────

@app.route("/api/state")
def api_state():
    state = _load_state()
    return jsonify(_state_payload(state))


@app.route("/api/analysis")
def api_analysis():
    event_id = request.args.get("event_id", "").strip()
    cable_id = request.args.get("cable_id", "").strip()
    fault_time = request.args.get("fault_time", "").strip()

    state = _load_state()
    target_event = _find_target_event(state, event_id, cable_id, fault_time)
    if not target_event:
        return jsonify({"error": "找不到该故障事件"}), 404

    return _build_analysis_response_for_event(state, target_event["id"])


@app.route("/api/download")
def api_download():
    event_id = request.args.get("event_id", "").strip()
    cable_id = request.args.get("cable_id", "").strip()
    fault_time = request.args.get("fault_time", "").strip()
    state = _load_state()

    target_event = _find_target_event(state, event_id, cable_id, fault_time)
    if target_event:
        cable_id = target_event["cable_id"]
        fault_time = target_event["fault_time"]
        result = _analyze_event_independent_impact(state, target_event)
    else:
        return jsonify({"error": "找不到该故障事件（若需无记录试算下载，请使用模拟演练页面）"}), 404

    excel_bytes = build_excel(cable_id, fault_time, result["circuits"])
    cable = CABLE_BY_ID[cable_id]
    filename = f"国际海缆故障影响业务统计表 {cable['cable']} {cable['segment']}（{cable['route_desc']}）.xlsx"

    return Response(
        excel_bytes,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{_url_encode(filename)}"
        },
    )


@app.route("/api/supervisor-download")
def api_supervisor_download():
    event_id = request.args.get("event_id", "").strip()
    stage_id = request.args.get("stage_id", "first_report").strip()
    state = _load_state()
    event = _find_target_event(state, event_id, "", "")
    if not event:
        return jsonify({"error": "找不到该故障事件"}), 404
    cable = CABLE_BY_ID.get(event.get("cable_id"))
    if not cable or cable.get("landing") != "崇明":
        return jsonify({"error": "专业主管文件仅适用于崇明出口海缆"}), 400
    if stage_id not in {
        "first_report", "breakpoint_report", "repair_plan_report", "final_report"
    }:
        return jsonify({"error": "无效的专业主管文件阶段"}), 400
    if not stage_ready(event, stage_id):
        return jsonify({
            "error": "请先填写并保存本阶段信息，再下载专业主管文件"
        }), 400

    result = _analyze_event_independent_impact(state, event)
    try:
        excel_bytes = build_supervisor_excel(event, result["summary"], stage_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    filename = (
        f"{cable['cable']}海缆{cable['segment']}段故障专业主管传报文件.xlsx"
    )
    return Response(
        excel_bytes,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{_url_encode(filename)}"
        },
    )


# ── 模拟演练 / 影响试算无状态接口（绝不写入 fault_state.json）（R3）───

def _run_drill_calculation(
    target_cable_id: str,
    fault_time: str,
    prior_broken_ids: list[str],
    mode: str = "differential",
) -> dict:
    """纯内存无状态演练试算，绝不触碰或写入 fault_state.json。"""
    norm_ft = normalize_iso_minutes(fault_time)
    as_of_date = parse_fault_date(norm_ft)

    valid_prior = []
    seen = set()
    for cid in prior_broken_ids:
        if cid in ALL_CABLE_BY_ID and cid != target_cable_id and cid not in seen:
            seen.add(cid)
            valid_prior.append(cid)

    prior_meta = {
        cid: {
            "short_name": get_cable_short_name(cid),
            "date_short": "演练前序",
            "is_external": cid in EXTERNAL_CABLE_BY_ID,
        }
        for cid in valid_prior
    }

    if mode == "total" or not target_cable_id:
        all_ids = [*valid_prior]
        if target_cable_id and target_cable_id in ALL_CABLE_BY_ID and target_cable_id not in seen:
            all_ids.append(target_cable_id)
        total_res = analyze(all_ids, as_of_date=as_of_date, prior_broken_meta=prior_meta if target_cable_id else None)
        circuits = total_res["circuits"]
        return {
            "mode": "total",
            "target_cable_id": target_cable_id,
            "fault_time": norm_ft,
            "broken_before": valid_prior,
            "broken_ids": all_ids,
            "circuits": circuits,
            "summary": _summarize_circuits(circuits),
            "ambiguous_qingdao_alerts": total_res.get("ambiguous_qingdao_alerts", []),
            "temp_date_review_notes": total_res.get("temp_date_review_notes", []),
            "temp_skipped_post_fault": total_res.get("temp_skipped_post_fault", []),
            "temp_reroute_notes": _build_temp_reroute_notes(target_cable_id, as_of_date=as_of_date),
        }

    broken_after = [*valid_prior, target_cable_id]
    before_result = analyze(valid_prior, as_of_date=as_of_date) if valid_prior else {"circuits": []}
    after_result = analyze(broken_after, as_of_date=as_of_date, prior_broken_meta=prior_meta)
    diff_circuits = _diff_independent_circuits(before_result["circuits"], after_result["circuits"])
    diff_cids = {c.get("circuit_id") for c in diff_circuits}
    alerts = [
        a for a in after_result.get("ambiguous_qingdao_alerts", [])
        if a.get("circuit_id") in diff_cids
    ]

    return {
        "mode": "differential",
        "target_cable_id": target_cable_id,
        "fault_time": norm_ft,
        "broken_before": valid_prior,
        "broken_ids": broken_after,
        "circuits": diff_circuits,
        "summary": _summarize_circuits(diff_circuits),
        "ambiguous_qingdao_alerts": alerts,
        "temp_date_review_notes": after_result.get("temp_date_review_notes", []),
        "temp_skipped_post_fault": after_result.get("temp_skipped_post_fault", []),
        "temp_reroute_notes": _build_temp_reroute_notes(target_cable_id, as_of_date=as_of_date),
    }


@app.route("/api/drill/catalog")
def api_drill_catalog():
    """演练页初始化信息：海缆清单、数据源状态及当前正式在途中断快照（只读，供一键带入）。"""
    state = _load_state()
    return jsonify({
        "shanghai_cables": [
            {
                "id": c["id"],
                "label": f"{c['cable']} {c['segment']}",
                "landing": c["landing"],
                "route_desc": c["route_desc"],
                "direction": c["direction"],
            }
            for c in CABLES
        ],
        "external_cables": [
            {
                "id": c["id"],
                "label": f"{c['cable']} {c['segment']}",
                "landing": c["landing"],
                "route_desc": c["route_desc"],
                "direction": c["direction"],
            }
            for c in EXTERNAL_CABLES
        ],
        "live_active_ids": _get_broken_ids(state),
        "live_active_concurrent": _build_active_concurrent_list(state),
        "datasource": data_source.get_status(),
    })


def _build_drill_workflow_bundle(
    target_cable_id: str,
    fault_time: str,
    summary: dict,
    circuits: list[dict],
    raw_workflow: dict | None = None,
) -> tuple[dict | None, dict | None, dict | None, dict | None]:
    """构建无状态演练用的完整五阶段流程视图、全部阶段文案与海缆静态信息。"""
    if target_cable_id not in CABLE_BY_ID:
        return None, None, None, None

    virtual_event = ensure_event_workflow({
        "id": "drill-session",
        "cable_id": target_cable_id,
        "fault_time": fault_time,
        "workflow": deepcopy(raw_workflow) if isinstance(raw_workflow, dict) else {},
    })
    broken_customer = [
        c for c in circuits if c["type"] == "IEPL" and c["is_broken"]
    ]
    raw_reports = build_reports(
        target_cable_id, fault_time, summary, broken_customer, virtual_event
    )
    watermark = "【模拟演练试算 · 严禁对外发送】\n"
    watermarked_stages = {
        st_id: {ch_id: watermark + txt for ch_id, txt in ch_map.items()}
        for st_id, ch_map in raw_reports["stages"].items()
    }
    reports = {
        "stages": watermarked_stages,
        "first_email": watermark + raw_reports["first_email"],
        "first_sms": watermark + raw_reports["first_sms"],
        "follow_email": watermark + raw_reports["follow_email"],
        "follow_wechat": watermark + raw_reports["follow_wechat"],
    }
    cable_cfg = CABLE_BY_ID[target_cable_id]
    wf_view = workflow_view(virtual_event, cable_cfg)
    cable_meta = {
        key: cable_cfg[key]
        for key in (
            "id", "cable", "segment", "landing", "route_desc", "direction",
            "noc", "workflow_type", "responsible",
        )
    }
    return reports, wf_view, virtual_event["workflow"], cable_meta


def _format_drill_response(
    calc: dict,
    target_cable_id: str,
    raw_workflow: dict | None = None,
) -> Response:
    reports, wf_view, wf_state, cable_meta = _build_drill_workflow_bundle(
        target_cable_id, calc["fault_time"], calc["summary"], calc["circuits"], raw_workflow
    )
    return jsonify({
        "is_drill": True,
        "mode": calc["mode"],
        "target_cable_id": target_cable_id,
        "target_cable_label": get_cable_short_name(target_cable_id) if target_cable_id else "多海缆组合试算",
        "fault_time": calc["fault_time"],
        "broken_before": calc["broken_before"],
        "broken_before_labels": [get_cable_short_name(x) for x in calc["broken_before"]],
        "broken_ids": calc["broken_ids"],
        "broken_labels": [get_cable_short_name(x) for x in calc["broken_ids"]],
        "summary": calc["summary"],
        "reports": reports,
        "workflow": wf_view,
        "workflow_state": wf_state,
        "cable": cable_meta,
        "iepl": [c for c in calc["circuits"] if c["type"] == "IEPL"],
        "ip": [c for c in calc["circuits"] if c["type"] == "IP"],
        "ambiguous_qingdao_alerts": calc["ambiguous_qingdao_alerts"],
        "temp_date_review_notes": calc["temp_date_review_notes"],
        "temp_skipped_post_fault": calc["temp_skipped_post_fault"],
        "temp_reroute_notes": calc["temp_reroute_notes"],
        "datasource": data_source.get_source_fingerprint(),
    })


@app.route("/api/drill/analyze", methods=["POST"])
def api_drill_analyze():
    """无状态模拟演练试算接口（完全不写入正式故障记录）。"""
    data = request.get_json(silent=True) or {}
    target_cable_id = str(data.get("target_cable_id", "")).strip()
    fault_time = str(data.get("fault_time", "")).strip() or datetime.now().strftime("%Y-%m-%dT%H:%M")
    prior_broken_ids = data.get("prior_broken_ids") or []
    mode = str(data.get("mode", "differential")).strip()
    raw_workflow = data.get("workflow_state")

    if mode == "differential":
        if not target_cable_id or target_cable_id not in CABLE_BY_ID:
            return jsonify({"error": "请选择本次模拟故障的上海海缆段落"}), 400
    else:
        if not target_cable_id and not prior_broken_ids:
            return jsonify({"error": "请至少勾选一条模拟中断的海缆段落"}), 400

    try:
        calc = _run_drill_calculation(target_cable_id, fault_time, prior_broken_ids, mode=mode)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    return _format_drill_response(calc, target_cable_id, raw_workflow=raw_workflow)


@app.route("/api/drill/workflow", methods=["POST"])
def api_drill_workflow():
    """无状态演练五阶段变量保存与渠道勾选接口（仅在内存中校验并更新文案，绝不写入 fault_state.json）。"""
    data = request.get_json(silent=True) or {}
    target_cable_id = str(data.get("target_cable_id", "")).strip()
    fault_time = str(data.get("fault_time", "")).strip() or datetime.now().strftime("%Y-%m-%dT%H:%M")
    prior_broken_ids = data.get("prior_broken_ids") or []
    mode = str(data.get("mode", "differential")).strip()
    action = str(data.get("action", "")).strip()
    stage_id = str(data.get("stage_id", "")).strip()
    raw_workflow = data.get("workflow_state")

    if not target_cable_id or target_cable_id not in CABLE_BY_ID:
        return jsonify({"error": "演练流程仅适用于单条上海海缆故障模式"}), 400

    virtual_event = ensure_event_workflow({
        "id": "drill-session",
        "cable_id": target_cable_id,
        "fault_time": fault_time,
        "workflow": deepcopy(raw_workflow) if isinstance(raw_workflow, dict) else {},
    })
    cable_cfg = CABLE_BY_ID[target_cable_id]

    try:
        if action == "save_fields":
            update_stage_fields(virtual_event, stage_id, data.get("fields") or {})
        elif action == "toggle_task":
            set_task_completed(
                virtual_event,
                cable_cfg,
                stage_id,
                str(data.get("channel_id", "")).strip(),
                bool(data.get("completed", False)),
            )
        else:
            return jsonify({"error": "无效的演练流程动作"}), 400
        calc = _run_drill_calculation(target_cable_id, fault_time, prior_broken_ids, mode=mode)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    return _format_drill_response(calc, target_cable_id, raw_workflow=virtual_event["workflow"])


@app.route("/api/drill/supervisor-download", methods=["POST"])
def api_drill_supervisor_download():
    """无状态下载崇明出口演练用的专业主管传报文件（绝不写入 fault_state.json）。"""
    data = request.get_json(silent=True) or {}
    target_cable_id = str(data.get("target_cable_id", "")).strip()
    fault_time = str(data.get("fault_time", "")).strip() or datetime.now().strftime("%Y-%m-%dT%H:%M")
    prior_broken_ids = data.get("prior_broken_ids") or []
    mode = str(data.get("mode", "differential")).strip()
    stage_id = str(data.get("stage_id", "first_report")).strip()
    raw_workflow = data.get("workflow_state")

    cable = CABLE_BY_ID.get(target_cable_id)
    if not cable or cable.get("landing") != "崇明":
        return jsonify({"error": "专业主管文件仅适用于崇明出口海缆"}), 400
    if stage_id not in {
        "first_report", "breakpoint_report", "repair_plan_report", "final_report"
    }:
        return jsonify({"error": "无效的专业主管文件阶段"}), 400

    virtual_event = ensure_event_workflow({
        "id": "drill-session",
        "cable_id": target_cable_id,
        "fault_time": fault_time,
        "workflow": deepcopy(raw_workflow) if isinstance(raw_workflow, dict) else {},
    })
    if not stage_ready(virtual_event, stage_id):
        return jsonify({"error": "请先填写并保存本阶段信息，再下载专业主管文件"}), 400

    try:
        calc = _run_drill_calculation(target_cable_id, fault_time, prior_broken_ids, mode=mode)
        excel_bytes = build_supervisor_excel(virtual_event, calc["summary"], stage_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    filename = f"【模拟演练-严禁外发】{cable['cable']}海缆{cable['segment']}段故障专业主管传报文件.xlsx"
    return Response(
        excel_bytes,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{_url_encode(filename)}"
        },
    )


@app.route("/api/drill/download", methods=["POST"])
def api_drill_download():
    """下载带「模拟演练 · 严禁对外发送」醒目标识的统计表 Excel（无状态，不写正式记录）。"""
    data = request.get_json(silent=True) or {}
    target_cable_id = str(data.get("target_cable_id", "")).strip()
    fault_time = str(data.get("fault_time", "")).strip() or datetime.now().strftime("%Y-%m-%dT%H:%M")
    prior_broken_ids = data.get("prior_broken_ids") or []
    mode = str(data.get("mode", "differential")).strip()

    excel_cable_id = target_cable_id
    if not excel_cable_id and prior_broken_ids:
        excel_cable_id = prior_broken_ids[0]
    if not excel_cable_id or excel_cable_id not in ALL_CABLE_BY_ID:
        return jsonify({"error": "请选择用于生成演练表格的目标海缆段落"}), 400

    try:
        calc = _run_drill_calculation(target_cable_id, fault_time, prior_broken_ids, mode=mode)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    prior_names = "、".join(get_cable_short_name(x) for x in calc["broken_before"]) or "无"
    subtitle = f"（前置并发中断：{prior_names}）"
    excel_bytes = build_excel(
        excel_cable_id,
        calc["fault_time"],
        calc["circuits"],
        is_drill=True,
        extra_subtitle=subtitle,
    )
    cable = ALL_CABLE_BY_ID[excel_cable_id]
    filename = (
        f"【模拟演练-严禁外发】国际海缆故障影响业务统计表 "
        f"{cable['cable']} {cable['segment']}（{cable['route_desc']}）.xlsx"
    )
    return Response(
        excel_bytes,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{_url_encode(filename)}"
        },
    )


# ── 核心因果时间轴与差分计算辅助（R5、R6、R8）─────────────────────────

def _find_target_event(state: dict, event_id: str, cable_id: str, fault_time: str) -> dict | None:
    if event_id:
        for ev in state.get("events", []):
            if ev["id"] == event_id:
                return ev
        return None

    if cable_id and fault_time:
        for ev in state.get("events", []):
            if ev["cable_id"] == cable_id and ev["fault_time"] == fault_time:
                return ev
    return None


def _get_broken_context_for_event(
    state: dict, target_event: dict
) -> tuple[list[str], list[str], dict[str, dict[str, Any]]]:
    """
    严格按实际故障发生时间（fault_time）排列上海与外地出口故障因果顺序（R5）：
      - 仅将 fault_time 早于（或同刻先序）目标事件、且在目标事件发生时尚未恢复的海缆纳入 before；
      - 返回 (broken_before, broken_after, prior_broken_meta)。
    """
    target_id = target_event.get("id", "")
    target_cid = target_event.get("cable_id", "")

    timeline: list[dict[str, Any]] = []
    found_target = False
    for ev in state.get("events", []):
        ensure_event_workflow(ev)
        is_t = ev.get("id") == target_id
        if is_t:
            found_target = True
        timeline.append({
            "id": ev.get("id", ""),
            "cable_id": ev.get("cable_id", ""),
            "fault_time": ev.get("fault_time", ""),
            "fault_ts": _norm_ts(ev.get("fault_time")) or _norm_ts(ev.get("created_at")),
            "created_ts": _norm_ts(ev.get("created_at")),
            "resolved_ts": _norm_ts(event_resolved_at(ev)),
            "is_external": False,
            "is_target": is_t,
        })

    if not found_target:
        timeline.append({
            "id": target_id,
            "cable_id": target_cid,
            "fault_time": target_event.get("fault_time", ""),
            "fault_ts": _norm_ts(target_event.get("fault_time")) or _norm_ts(target_event.get("created_at")),
            "created_ts": _norm_ts(target_event.get("created_at")),
            "resolved_ts": _norm_ts(event_resolved_at(target_event)),
            "is_external": False,
            "is_target": True,
        })

    for ext in state.get("external_events", []):
        timeline.append({
            "id": ext.get("id", ""),
            "cable_id": ext.get("cable_id", ""),
            "fault_time": ext.get("fault_time", ""),
            "fault_ts": _norm_ts(ext.get("fault_time")) or _norm_ts(ext.get("created_at")),
            "created_ts": _norm_ts(ext.get("created_at")),
            "resolved_ts": _norm_ts(_external_resolved_at(ext)),
            "is_external": True,
            "is_target": False,
        })

    # 严格按实际故障时间排序；若故障时间完全相同，外地/非目标事件排在目标前，再按 created_ts 稳定排序
    timeline.sort(
        key=lambda item: (
            item["fault_ts"],
            1 if item["is_target"] else 0,
            item["created_ts"],
            item["id"],
        )
    )

    target_ts = _norm_ts(target_event.get("fault_time")) or _norm_ts(target_event.get("created_at"))
    before: list[str] = []
    prior_meta: dict[str, dict[str, Any]] = {}
    seen = set()

    for item in timeline:
        cid = item["cable_id"]
        if item["is_target"]:
            after = before.copy()
            if cid and cid not in seen:
                after.append(cid)
            return before, after, prior_meta

        # 在目标事件发生前已经修复的历史事件，不计入当时并发中断
        if item["resolved_ts"] and target_ts and item["resolved_ts"] <= target_ts:
            continue
        if cid and cid not in seen:
            seen.add(cid)
            before.append(cid)
            prior_meta[cid] = {
                "short_name": get_cable_short_name(cid),
                "date_short": _short_mmdd(item["fault_time"]),
                "fault_time": item["fault_time"],
                "is_external": item["is_external"],
            }

    full = _get_broken_ids(state)
    return full, full, prior_meta


def _get_broken_ids_before_after_event(state: dict, target_event: dict) -> tuple[list[str], list[str]]:
    """兼容旧调用签名，返回 (before, after)。"""
    before, after, _ = _get_broken_context_for_event(state, target_event)
    return before, after


def _circuit_key(c: dict) -> tuple:
    return (
        c.get("type", ""),
        c.get("circuit_id", ""),
        c.get("customer", ""),
        c.get("site_a", ""),
        c.get("site_b", ""),
        c.get("route1", ""),
        c.get("route2", ""),
        c.get("route3", ""),
        c.get("route4", ""),
        c.get("bandwidth", ""),
    )


def _diff_independent_circuits(
    before_circuits: list[dict], after_circuits: list[dict]
) -> list[dict]:
    """
    路由腿级差分判定（R5）：
      - 之前未受影响 -> 新增纳入；
      - 整体影响状态变化（如 主用/备用 -> 主备双断）-> 纳入；
      - 3 腿及以上电路中，只要本次使任一原本存活的路由腿新变为中断 -> 纳入；
      - 已在前序故障中断死的串联腿（如 NCP S3+TPE S4 在 TPE S4 已断后）本次无新断腿 -> 不重复纳入。
    """
    before_index: dict[tuple, list[tuple[str, bool, list[bool]]]] = defaultdict(list)
    for c in before_circuits:
        before_index[_circuit_key(c)].append(
            (c["impact_status"], c["is_broken"], list(c.get("broken_legs") or []))
        )

    independent_circuits = []
    for c in after_circuits:
        key = _circuit_key(c)
        prev_list = before_index.get(key)
        if not prev_list:
            independent_circuits.append(c)
            continue

        prev_status, prev_is_broken, prev_legs = prev_list.pop()
        curr_legs = list(c.get("broken_legs") or [])
        newly_broken_leg = any(
            (not p_b) and a_b for p_b, a_b in zip(prev_legs, curr_legs)
        )
        if (
            prev_status != c["impact_status"]
            or prev_is_broken != c["is_broken"]
            or newly_broken_leg
        ):
            independent_circuits.append(c)

    return independent_circuits


def _summarize_circuits(circuits: list[dict]) -> dict:
    iepl_total     = sum(1 for c in circuits if c["type"] == "IEPL")
    iepl_broken    = sum(1 for c in circuits if c["type"] == "IEPL" and c["is_broken"])
    iepl_broken_sh = sum(1 for c in circuits if c["type"] == "IEPL" and c["is_broken"] and c["is_shanghai"])
    iepl_broken_sh_outbound = sum(
        1 for c in circuits
        if c["type"] == "IEPL" and c["is_broken"] and c["is_shanghai"]
        and is_outbound(c.get("cooperation", ""))
    )
    iepl_broken_bw = sum(
        bw_to_gbps(c["bandwidth"])
        for c in circuits if c["type"] == "IEPL" and c["is_broken"]
    )
    iepl_broken_sh_bw = sum(
        bw_to_gbps(c["bandwidth"])
        for c in circuits
        if c["type"] == "IEPL" and c["is_broken"] and c["is_shanghai"]
    )
    iepl_broken_sh_outbound_bw = sum(
        bw_to_gbps(c["bandwidth"])
        for c in circuits
        if c["type"] == "IEPL" and c["is_broken"] and c["is_shanghai"]
        and is_outbound(c.get("cooperation", ""))
    )

    ip_loss    = sum(bw_to_gbps(c["bandwidth"]) for c in circuits if c["type"] == "IP" and c["is_broken"])
    ip_loss_sh = sum(
        bw_to_gbps(c["bandwidth"])
        for c in circuits
        if c["type"] == "IP" and c["is_broken"] and c["is_shanghai"]
    )

    return {
        "iepl_total":                   iepl_total,
        "iepl_broken":                  iepl_broken,
        "iepl_broken_sh":               iepl_broken_sh,
        "iepl_broken_sh_outbound":      iepl_broken_sh_outbound,
        "iepl_broken_gbps":             round(iepl_broken_bw, 4),
        "iepl_broken_sh_gbps":          round(iepl_broken_sh_bw, 4),
        "iepl_broken_sh_outbound_gbps": round(iepl_broken_sh_outbound_bw, 4),
        "ip_loss_gbps":                 round(ip_loss, 4),
        "ip_loss_sh_gbps":              round(ip_loss_sh, 4),
    }


def _ensure_summary_outbound(summary: dict, circuits: list[dict]) -> dict:
    if "iepl_broken_sh_outbound" in summary:
        return summary
    computed = _summarize_circuits(circuits)
    return {
        **summary,
        "iepl_broken_sh_outbound": computed["iepl_broken_sh_outbound"],
        "iepl_broken_sh_outbound_gbps": computed["iepl_broken_sh_outbound_gbps"],
    }


def _build_temp_reroute_notes(cable_id: str, as_of_date=None) -> dict:
    """构建当前故障海缆在故障发生日期的临时导通参考说明。"""
    empty = {"diverted_away": [], "external_transits": []}
    if not cable_id:
        return empty

    try:
        all_circuits, temp_info = load_circuits_with_temp(as_of_date=as_of_date)
    except Exception:
        return empty

    diverted_away = []
    for c in all_circuits:
        if not c.get("is_temp_rerouted"):
            continue
        orig_routes = c.get("orig_routes") or []
        eff_routes = c.get("effective_routes") or []
        orig_hit = any(cable_id in match_route_to_cable_ids(leg) for leg in orig_routes)
        eff_hit = any(cable_id in match_route_to_cable_ids(leg) for leg in eff_routes)
        if orig_hit and not eff_hit:
            tr = c.get("temp_reroute") or {}
            diverted_away.append({
                "circuit_id": c.get("circuit_id", ""),
                "customer": c.get("customer", ""),
                "type": c.get("source_type") or c.get("type", ""),
                "site_a": c.get("site_a", ""),
                "site_b": c.get("site_b", ""),
                "bandwidth": c.get("bandwidth", ""),
                "channel_name": tr.get("channel_name", ""),
                "switch_time": tr.get("switch_time", ""),
                "orig_routes": orig_routes,
                "effective_routes": eff_routes,
            })

    external_transits = [
        {
            "row": item["row"],
            "customer": item.get("customer", ""),
            "channel_name": item.get("channel_name", ""),
            "circuit_name": item.get("circuit_name", ""),
            "bandwidth": item.get("bandwidth", ""),
            "orig_route": item.get("orig_route", ""),
            "new_route": item.get("new_route", ""),
            "switch_time": item.get("switch_time", ""),
            "note": item.get("note", ""),
        }
        for item in temp_info.get("external_transits", [])
        if cable_id in item.get("matched_cable_ids", [])
    ]

    return {
        "diverted_away": diverted_away,
        "external_transits": external_transits,
    }


def _capture_event_snapshot(
    state: dict, event: dict, trigger: str, reason: str = ""
) -> dict:
    """计算并将事件独立影响结果连同数据源指纹、并发条件固化为 impact_snapshot。"""
    ensure_event_workflow(event)
    if event.get("impact_snapshot"):
        archived_snap = deepcopy(event["impact_snapshot"])
        archived_snap["archived_at"] = datetime.now().isoformat(timespec="seconds")
        archived_snap["archive_reason"] = reason
        history = event.setdefault("snapshot_history", [])
        history.insert(0, archived_snap)
        del history[10:]

    impact = _analyze_event_independent_impact(state, event, use_snapshot=False)
    snap = {
        "captured_at": datetime.now().isoformat(timespec="seconds"),
        "capture_trigger": trigger,
        "reason": reason,
        "datasource": data_source.get_source_fingerprint(),
        "broken_before": impact.get("broken_before", []),
        "broken_ids": impact["broken_ids"],
        "prior_broken_meta": impact.get("prior_broken_meta", {}),
        "circuits": impact["circuits"],
        "summary": impact["summary"],
        "temp_reroute_notes": impact.get(
            "temp_reroute_notes",
            {"diverted_away": [], "external_transits": []},
        ),
        "ambiguous_qingdao_alerts": impact.get("ambiguous_qingdao_alerts", []),
        "temp_date_review_notes": impact.get("temp_date_review_notes", []),
        "temp_skipped_post_fault": impact.get("temp_skipped_post_fault", []),
    }
    event["impact_snapshot"] = snap
    return snap


def _analyze_event_independent_impact(
    state: dict, target_event: dict, use_snapshot: bool = True
) -> dict:
    """
    计算某个事件的独立影响：
      - 若存在已固化快照且 use_snapshot=True，优先返回原快照（防止换表或补录静默篡改已发通报）；
      - 否则按实际故障时间因果顺序 + 当日有效临时导通 + 路由腿级新增断腿重新计算。
    """
    if use_snapshot and target_event.get("impact_snapshot"):
        snapshot = target_event["impact_snapshot"]
        snap_circuits = snapshot["circuits"]
        return {
            "from_snapshot": True,
            "snapshot_meta": {
                "captured_at": snapshot.get("captured_at", ""),
                "capture_trigger": snapshot.get("capture_trigger", "legacy"),
                "reason": snapshot.get("reason", ""),
                "datasource": snapshot.get("datasource"),
                "workflow_confirmed_at": snapshot.get("workflow_confirmed_at", ""),
            },
            "broken_before": snapshot.get("broken_before", []),
            "broken_ids": snapshot["broken_ids"],
            "prior_broken_meta": snapshot.get("prior_broken_meta", {}),
            "circuits": snap_circuits,
            "summary": _ensure_summary_outbound(snapshot["summary"], snap_circuits),
            "temp_reroute_notes": snapshot.get(
                "temp_reroute_notes",
                {"diverted_away": [], "external_transits": []},
            ),
            "ambiguous_qingdao_alerts": snapshot.get("ambiguous_qingdao_alerts", []),
            "temp_date_review_notes": snapshot.get("temp_date_review_notes", []),
            "temp_skipped_post_fault": snapshot.get("temp_skipped_post_fault", []),
        }

    as_of_date = parse_fault_date(target_event.get("fault_time"))
    broken_before, broken_after, prior_meta = _get_broken_context_for_event(state, target_event)

    before_result = (
        analyze(broken_before, as_of_date=as_of_date)
        if broken_before
        else {"circuits": []}
    )
    after_result = analyze(
        broken_after, as_of_date=as_of_date, prior_broken_meta=prior_meta
    )

    independent_circuits = _diff_independent_circuits(
        before_result["circuits"], after_result["circuits"]
    )
    ind_cids = {c.get("circuit_id") for c in independent_circuits}
    alerts = [
        a for a in after_result.get("ambiguous_qingdao_alerts", [])
        if a.get("circuit_id") in ind_cids
    ]

    return {
        "from_snapshot": False,
        "snapshot_meta": None,
        "broken_before": broken_before,
        "broken_ids": after_result["broken_ids"],
        "prior_broken_meta": prior_meta,
        "circuits": independent_circuits,
        "summary": _summarize_circuits(independent_circuits),
        "temp_reroute_notes": _build_temp_reroute_notes(
            target_event.get("cable_id", ""), as_of_date=as_of_date
        ),
        "ambiguous_qingdao_alerts": alerts,
        "temp_date_review_notes": after_result.get("temp_date_review_notes", []),
        "temp_skipped_post_fault": after_result.get("temp_skipped_post_fault", []),
    }


def _build_analysis_response_for_event(state: dict, event_id: str) -> Response:
    target_event = _find_target_event(state, event_id, "", "")
    if not target_event:
        return jsonify({"error": "找不到该故障事件"}), 404

    cable_id = target_event["cable_id"]
    fault_time = target_event["fault_time"]
    if cable_id not in CABLE_BY_ID:
        return jsonify({"error": "无效的 cable_id"}), 400

    result = _analyze_event_independent_impact(state, target_event)
    return _build_analysis_response_from_result(
        result=result,
        cable_id=cable_id,
        fault_time=fault_time,
        events=state.get("events", []),
        broken=_get_shanghai_broken_ids(state),
        event_id=event_id,
        state=state,
    )


def _build_analysis_response_from_result(
    result: dict,
    cable_id: str,
    fault_time: str,
    events: list | None = None,
    broken: list[str] | None = None,
    event_id: str | None = None,
    state: dict | None = None,
) -> Response:
    if state is None:
        state = {
            "events": events if isinstance(events, list) else [],
            "external_events": [],
            "deleted_events": [],
        }
    broken_customer_circuits = [
        c for c in result["circuits"]
        if c["type"] == "IEPL" and c["is_broken"]
    ]

    target_event = _find_target_event(state, event_id or "", cable_id, fault_time)
    reports = build_reports(
        cable_id, fault_time, result["summary"], broken_customer_circuits, target_event
    )

    iepl_circuits = [c for c in result["circuits"] if c["type"] == "IEPL"]
    ip_circuits   = [c for c in result["circuits"] if c["type"] == "IP"]

    current_fp = data_source.get_source_fingerprint()
    snap_meta = result.get("snapshot_meta")
    snap_ds = (snap_meta or {}).get("datasource") or (
        target_event.get("datasource_at_entry") if target_event else None
    )
    datasource_changed = bool(
        snap_ds
        and snap_ds.get("sha256_short")
        and current_fp.get("sha256_short")
        and snap_ds.get("sha256_short") != current_fp.get("sha256_short")
    )

    return jsonify({
        "cable_id":   cable_id,
        "fault_time": fault_time,
        "event_id":   event_id,
        "broken_before": result.get("broken_before", []),
        "broken_before_labels": [get_cable_short_name(x) for x in result.get("broken_before", [])],
        "broken_ids": result["broken_ids"],
        "broken_labels": [get_cable_short_name(x) for x in result["broken_ids"]],
        "prior_broken_meta": result.get("prior_broken_meta", {}),
        "summary":    result["summary"],
        "reports":    reports,
        "workflow":   workflow_view(target_event, CABLE_BY_ID[cable_id]) if target_event else None,
        "event_meta": {
            "source_note": target_event.get("source_note", "") if target_event else "",
            "repaired_at": target_event.get("repaired_at", "") if target_event else "",
            "repair_note": target_event.get("repair_note", "") if target_event else "",
            "created_at": target_event.get("created_at", "") if target_event else "",
            "edit_history": target_event.get("edit_history", []) if target_event else [],
            "snapshot_history_count": len(target_event.get("snapshot_history", [])) if target_event else 0,
        },
        "snapshot_info": {
            "from_snapshot": bool(result.get("from_snapshot")),
            "captured_at": (snap_meta or {}).get("captured_at", ""),
            "capture_trigger": (snap_meta or {}).get("capture_trigger", ""),
            "reason": (snap_meta or {}).get("reason", ""),
            "snapshot_datasource": snap_ds,
            "current_datasource": current_fp,
            "datasource_changed": datasource_changed,
        },
        "cable": {
            key: CABLE_BY_ID[cable_id][key]
            for key in (
                "id", "cable", "segment", "landing", "route_desc", "direction",
                "noc", "workflow_type", "responsible",
            )
        },
        "iepl":       iepl_circuits,
        "ip":         ip_circuits,
        "ambiguous_qingdao_alerts": result.get("ambiguous_qingdao_alerts", []),
        "temp_date_review_notes": result.get("temp_date_review_notes", []),
        "temp_skipped_post_fault": result.get("temp_skipped_post_fault", []),
        "temp_reroute_notes": result.get(
            "temp_reroute_notes",
            {"diverted_away": [], "external_transits": []},
        ),
        **_state_payload(state),
        **(
            {
                "cables": [
                    {"id": c["id"], "status": "broken" if c["id"] in set(broken) else "normal"}
                    for c in CABLES
                ]
            }
            if broken is not None
            else {}
        ),
    })


def _url_encode(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")


# ── 启动 ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print()
    print("  ┌─────────────────────────────────────────────────────┐")
    print("  │         SubSentry  海缆故障传报系统                 │")
    print("  │         上海国际局 · 崇明/南汇出口                  │")
    print("  └─────────────────────────────────────────────────────┘")
    print()
    print(f"  启动地址: http://localhost:{PORT}")
    print("  按 Ctrl+C 停止\n")
    app.run(host=HOST, port=PORT, debug=False)
