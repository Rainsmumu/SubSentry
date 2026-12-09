"""
circuit_analyzer.py — 电路影响分析引擎

从金桥机房电路表读取开通的 IP/IEPL/IPLC/DDN/MPLS-VPN/NNI 电路，
叠加在指定故障时间点生效的「临时路由倒接」，并根据当前故障海缆集合（上海 8 段 + 外地出口并发段）
判断每条电路的影响状态。

影响分类：
  无保护   — 单腿电路且该腿已断（业务中断）
  主备双断  — 多腿电路所有路由均已断（业务中断）
  主用     — 第一路由断但有存活备用（业务通过备用存活）
  备用     — 第一路由存活但某备用路由断（保护能力降低）
"""

from __future__ import annotations

from datetime import date, datetime
import os
import re
from typing import Any

import openpyxl

from cable_config import (
    ALL_CABLE_BY_ID,
    CABLE_BY_ID,
    EXTERNAL_CABLE_BY_ID,
    get_cable_short_name,
    is_ambiguous_qingdao_route,
    match_route_to_cable_ids,
)
from temp_reroute import (
    CLOSED_SHEET_NAME,
    TEMP_SHEET_NAME,
    apply_temp_reroutes_from_rows,
    apply_temp_reroutes_from_workbook,
    empty_temp_reroute_info,
    strip_r_suffix,
    strip_temp_marker,
)

# 金桥机房电路表列索引（0-based）
_COL = {
    "site_a":      1,
    "site_b":      10,
    "customer":    12,
    "circuit_id":  22,
    "route1":      26,   # 第一路由（主用）
    "route2":      27,   # 第二路由
    "route3":      28,   # 第三路由
    "route4":      29,   # 第四路由（并列路由腿）
    "bandwidth":   34,
    "type":        38,
    "cooperation": 39,
    "status":      90,
}

# 统计的电路性质：IP，以及 IEPL/IPLC/DDN/MPLS-VPN/NNI 客户专线
_VALID_TYPES = {"IP", "IEPL", "IPLC", "DDN", "MPLS-VPN", "NNI"}

# 这些性质均按客户专线参与页面、通报及汇总；source_type 保留原始性质。
_NORMALIZE_TYPE = {
    "IPLC": "IEPL",
    "DDN": "IEPL",
    "MPLS-VPN": "IEPL",
    "NNI": "IEPL",
}

# 影响状态常量
STATUS_NO_PROTECT   = "无保护"      # 业务中断（单腿断）
STATUS_DUAL_BREAK   = "主备双断"    # 业务中断（多腿全断）
STATUS_PRIMARY      = "主用"        # 主用受影响（业务通过备用存活）
STATUS_BACKUP       = "备用"        # 备用受影响（主用存活）

# 中断状态集合（用于统计"中断"数量和带宽）
BROKEN_STATUSES = {STATUS_NO_PROTECT, STATUS_DUAL_BREAK}


# ── 数据加载（带原始内存缓存，按不同故障日期重算无需重读 14MB Excel）──
_raw_bundle_cache: dict[str, Any] | None = None
_data_cache: list | None = None
_data_mtime: float = 0.0
_data_path: str = ""
_temp_reroute_cache: dict | None = None
_route_quality_cache: dict | None = None
# 全量源表索引（不过滤状态/性质），用于对比诊断按国际电路名回查
_source_index_cache: dict | None = None
_source_index_key: tuple | None = None
_INTERNATIONAL_CIRCUIT_RE = re.compile(r"([A-Z0-9-]+(?:/[A-Z0-9-]+)+\s+[A-Z0-9-]+)", re.IGNORECASE)


def is_outbound(cooperation: str) -> bool:
    """判断电路合作方式是否为 Outbound（忽略大小写和首尾空白）。"""
    return str(cooperation or "").strip().upper() == "OUTBOUND"


def _get_excel_path() -> str:
    """当前使用的数据源路径（由 data_source 统一管理，支持网页上传）。"""
    from data_source import get_current_path
    return get_current_path()


def invalidate_cache() -> None:
    """清空电路数据缓存，使下次分析强制重新读取当前数据源。"""
    global _raw_bundle_cache, _data_cache, _data_mtime, _data_path
    global _temp_reroute_cache, _route_quality_cache, _source_index_cache, _source_index_key
    _raw_bundle_cache = None
    _data_cache = None
    _data_mtime = 0.0
    _data_path = ""
    _temp_reroute_cache = None
    _route_quality_cache = None
    _source_index_cache = None
    _source_index_key = None


def _norm_intl(name: str) -> str:
    """归一化国际电路名作索引键：大写并去除所有空白。"""
    return "".join(str(name or "").upper().split())


def parse_fault_date(fault_time: str | date | datetime | None) -> date | None:
    """从故障时间字符串（如 '2026-11-09T21:31' 或 '2026-11-09 21:31:00'）提取日期。"""
    if fault_time is None:
        return None
    if isinstance(fault_time, datetime):
        return fault_time.date()
    if isinstance(fault_time, date):
        return fault_time
    s = str(fault_time).strip()
    if not s:
        return None
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def _load_raw_bundle(force_reload: bool = False) -> dict[str, Any]:
    """读取并缓存工作簿原始开通电路及临时路由原始行。"""
    global _raw_bundle_cache, _data_cache, _temp_reroute_cache, _route_quality_cache
    global _data_mtime, _data_path

    path = _get_excel_path()
    try:
        mtime = os.path.getmtime(path)
    except FileNotFoundError:
        raise FileNotFoundError(f"找不到槽路表数据源：{path}")

    if (
        not force_reload
        and _raw_bundle_cache is not None
        and mtime == _data_mtime
        and path == _data_path
    ):
        return _raw_bundle_cache

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb["金桥机房电路"]
        base_circuits: list[dict] = []
        other_main_status_by_id: dict[str, tuple[str, str]] = {}

        for row_idx, row in enumerate(ws.iter_rows(min_row=3, max_col=95, values_only=True), start=3):
            status_val = str(row[_COL["status"]] or "").strip()
            ctype = str(row[_COL["type"]] or "").strip()
            raw_circuit_id = str(row[_COL["circuit_id"]] or "").strip()
            cid = extract_international_circuit_id(raw_circuit_id)

            if status_val != "开通" or ctype not in _VALID_TYPES:
                if cid:
                    other_main_status_by_id.setdefault(_norm_intl(cid), (status_val, ctype))
                    other_main_status_by_id.setdefault(
                        _norm_intl(strip_r_suffix(cid)), (status_val, ctype)
                    )
                continue

            base_circuits.append({
                "excel_row": row_idx,
                "site_a":    str(row[_COL["site_a"]]    or "").strip(),
                "site_b":    str(row[_COL["site_b"]]    or "").strip(),
                "customer":  str(row[_COL["customer"]]  or "").strip(),
                "circuit_id_raw": raw_circuit_id,
                "circuit_id": cid,
                "route1":    str(row[_COL["route1"]]    or "").strip(),
                "route2":    str(row[_COL["route2"]]    or "").strip(),
                "route3":    str(row[_COL["route3"]]    or "").strip(),
                "route4":    str(row[_COL["route4"]]    or "").strip(),
                "bandwidth": str(row[_COL["bandwidth"]] or "").strip(),
                "source_type": ctype,
                "type":      _NORMALIZE_TYPE.get(ctype, ctype),
                "cooperation": str(row[_COL["cooperation"]] or "").strip(),
            })

        closed_sheet_ids: set[str] = set()
        if CLOSED_SHEET_NAME in wb.sheetnames:
            ws_closed = wb[CLOSED_SHEET_NAME]
            for row in ws_closed.iter_rows(min_row=3, max_col=25, values_only=True):
                if len(row) <= _COL["circuit_id"]:
                    continue
                raw_closed = str(row[_COL["circuit_id"]] or "").strip()
                ext = extract_international_circuit_id(raw_closed)
                if ext:
                    closed_sheet_ids.add(_norm_intl(ext))
                    closed_sheet_ids.add(_norm_intl(strip_r_suffix(ext)))

        temp_sheet_present = TEMP_SHEET_NAME in wb.sheetnames
        temp_header_rows: list[tuple] = []
        temp_data_rows: list[tuple[int, tuple]] = []
        if temp_sheet_present:
            ws_temp = wb[TEMP_SHEET_NAME]
            temp_header_rows = list(
                ws_temp.iter_rows(min_row=1, max_row=2, max_col=30, values_only=True)
            )
            temp_data_rows = list(
                enumerate(ws_temp.iter_rows(min_row=3, max_col=30, values_only=True), start=3)
            )
    finally:
        wb.close()

    bundle = {
        "base_circuits": base_circuits,
        "other_main_status_by_id": other_main_status_by_id,
        "closed_sheet_ids": closed_sheet_ids,
        "temp_sheet_present": temp_sheet_present,
        "temp_header_rows": temp_header_rows,
        "temp_data_rows": temp_data_rows,
    }
    _raw_bundle_cache = bundle
    _data_mtime = mtime
    _data_path = path
    _data_cache = None
    _temp_reroute_cache = None
    _route_quality_cache = None
    return bundle


def load_circuits_with_temp(
    force_reload: bool = False, as_of_date: date | None = None
) -> tuple[list[dict], dict]:
    """
    返回 (叠加临时路由后的开通电路列表, 临时路由解析汇总)。
    - as_of_date is None：当前最新生效状态（带缓存）；
    - as_of_date 为具体日期：按 倒接日期 <= as_of_date < 倒回日期 动态计算（纯内存，毫秒级）。
    """
    global _data_cache, _temp_reroute_cache

    bundle = _load_raw_bundle(force_reload=force_reload)
    if as_of_date is None and not force_reload and _data_cache is not None and _temp_reroute_cache is not None:
        return _data_cache, _temp_reroute_cache

    circuits = [dict(c) for c in bundle["base_circuits"]]
    temp_info = apply_temp_reroutes_from_rows(
        sheet_present=bundle["temp_sheet_present"],
        header_rows=bundle["temp_header_rows"],
        data_rows=bundle["temp_data_rows"],
        open_circuits=circuits,
        extract_fn=extract_international_circuit_id,
        norm_fn=_norm_intl,
        other_main_status_by_id=bundle["other_main_status_by_id"],
        closed_sheet_ids=bundle["closed_sheet_ids"],
        as_of_date=as_of_date,
    )

    if as_of_date is None:
        _data_cache = circuits
        _temp_reroute_cache = temp_info
    return circuits, temp_info


def load_circuits(force_reload: bool = False, as_of_date: date | None = None) -> list[dict]:
    """加载开通有效电路并叠加临时导通（默认取当前最新状态）。"""
    circuits, _ = load_circuits_with_temp(force_reload=force_reload, as_of_date=as_of_date)
    return circuits


def get_temp_reroute_info(force_reload: bool = False, as_of_date: date | None = None) -> dict:
    """返回当前槽路表的临时路由倒接解析结果。"""
    _, temp_info = load_circuits_with_temp(force_reload=force_reload, as_of_date=as_of_date)
    return temp_info or empty_temp_reroute_info()


def get_route_quality_report(force_reload: bool = False) -> dict[str, Any]:
    """
    扫描当前槽路表中的模糊青岛路由写法（如仅写 'TPE青岛'、'青岛出口' 而未区分 S1N / S2），
    供数据源状态栏与并发确认弹窗提示核对。
    """
    global _route_quality_cache
    circuits = load_circuits(force_reload=force_reload)
    if not force_reload and _route_quality_cache is not None:
        return _route_quality_cache

    ambiguous_qingdao: list[dict[str, Any]] = []
    for c in circuits:
        legs = _route_legs(c)
        bad_legs = [leg for leg in legs if is_ambiguous_qingdao_route(leg)]
        if bad_legs:
            ambiguous_qingdao.append({
                "row": c.get("excel_row"),
                "circuit_id": c.get("circuit_id", ""),
                "customer": c.get("customer", ""),
                "bandwidth": c.get("bandwidth", ""),
                "type": c.get("source_type") or c.get("type", ""),
                "site_a": c.get("site_a", ""),
                "site_b": c.get("site_b", ""),
                "ambiguous_legs": bad_legs,
                "routes": legs,
            })

    report = {
        "ambiguous_qingdao_count": len(ambiguous_qingdao),
        "ambiguous_qingdao": ambiguous_qingdao,
    }
    _route_quality_cache = report
    return report


def build_source_index(force_reload: bool = False) -> dict[str, list[dict]]:
    """
    按国际电路名索引槽路表「金桥机房电路」的**全部行**（不过滤状态/性质），
    供对比诊断在系统结果之外回查一条电路的真实状态、性质、路由。
    """
    global _source_index_cache, _source_index_key

    path = _get_excel_path()
    try:
        mtime = os.path.getmtime(path)
    except FileNotFoundError:
        raise FileNotFoundError(f"找不到槽路表数据源：{path}")

    key = (path, mtime)
    if not force_reload and _source_index_cache is not None and _source_index_key == key:
        return _source_index_cache

    temp_by_cid = get_temp_reroute_info(force_reload=force_reload).get("by_norm_cid", {})
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb["金桥机房电路"]

    index: dict[str, list[dict]] = {}
    for row in ws.iter_rows(min_row=3, max_col=95, values_only=True):
        raw = str(row[_COL["circuit_id"]] or "").strip()
        intl = extract_international_circuit_id(raw)
        nk = _norm_intl(intl)
        if not nk:
            continue
        index.setdefault(nk, []).append({
            "circuit_id":     intl,
            "circuit_id_raw": raw,
            "status":    str(row[_COL["status"]]    or "").strip(),
            "type":      str(row[_COL["type"]]      or "").strip(),
            "route1":    str(row[_COL["route1"]]    or "").strip(),
            "route2":    str(row[_COL["route2"]]    or "").strip(),
            "route3":    str(row[_COL["route3"]]    or "").strip(),
            "route4":    str(row[_COL["route4"]]    or "").strip(),
            "site_a":    str(row[_COL["site_a"]]    or "").strip(),
            "site_b":    str(row[_COL["site_b"]]    or "").strip(),
            "customer":  str(row[_COL["customer"]]  or "").strip(),
            "bandwidth": str(row[_COL["bandwidth"]] or "").strip(),
            "cooperation": str(row[_COL["cooperation"]] or "").strip(),
            "temp_reroute": temp_by_cid.get(nk),
        })

    wb.close()
    _source_index_cache = index
    _source_index_key = key
    return index


def extract_international_circuit_id(raw_value: str) -> str:
    """从"电路代号"列中提取国际电路编码。"""
    if not raw_value:
        return ""

    lines = [
        strip_temp_marker(line).strip()
        for line in str(raw_value).splitlines()
        if line and strip_temp_marker(line).strip()
    ]
    for line in lines:
        match = _INTERNATIONAL_CIRCUIT_RE.search(line.upper())
        if match:
            return match.group(1).strip()

    for line in lines:
        upper = line.upper()
        if "BEARER" in upper or "本地电路编码" in line or "本地电路编号" in line:
            continue
        return line
    return lines[0] if lines else ""


# ── 带宽解析 ────────────────────────────────────────────────────────

def bw_to_gbps(bw_str: str) -> float:
    """将带宽字符串转换为 Gbps 浮点值，用于汇总 IP 带宽损失。"""
    if not bw_str:
        return 0.0
    s = bw_str.strip().upper().replace(" ", "")
    try:
        if s.endswith("G"):
            return float(s[:-1])
        if s.endswith("M"):
            return float(s[:-1]) / 1000
        if s.endswith("K") or "K" in s:
            return float(s.replace("K", "")) / 1_000_000
        return float(s) / 1000
    except (ValueError, TypeError):
        return 0.0


def format_gbps(gbps: float) -> str:
    """将 Gbps 浮点值格式化为通报用字符串，如 '128G'、'0.155G'。"""
    if gbps == int(gbps):
        return f"{int(gbps)}G"
    s = f"{gbps:.4f}".rstrip("0").rstrip(".")
    return s + "G"


# ── 核心分析逻辑 ────────────────────────────────────────────────────

def _route_legs(circuit: dict) -> list[str]:
    """返回该电路的所有非空路由腿（第一~第四路由）。"""
    return [r for r in (
        circuit.get("route1", ""),
        circuit.get("route2", ""),
        circuit.get("route3", ""),
        circuit.get("route4", ""),
    ) if r and r.strip()]


def _leg_is_broken(route_str: str, broken_ids: set[str]) -> bool:
    """
    判断一条路由腿是否受影响：
    该腿字段中包含的任一海缆段落（上海段或外地并发段）命中了已断海缆集合即算断。
    """
    matched = match_route_to_cable_ids(route_str, include_external=True)
    return any(cid in broken_ids for cid in matched)


def _classify_from_broken_vec(is_broken: list[bool]) -> str | None:
    if not is_broken:
        return None
    confirmed_broken = sum(is_broken)
    total = len(is_broken)
    if confirmed_broken == 0:
        return None
    if confirmed_broken == total:
        return STATUS_NO_PROTECT if total == 1 else STATUS_DUAL_BREAK
    if is_broken[0]:
        return STATUS_PRIMARY
    return STATUS_BACKUP


def _classify_circuit(circuit: dict, broken_ids: set[str]) -> str | None:
    """对单条电路进行影响分类，不受影响返回 None。"""
    routes = _route_legs(circuit)
    if not routes:
        return None
    return _classify_from_broken_vec([_leg_is_broken(r, broken_ids) for r in routes])


def circuit_sort_key(circuit: dict) -> tuple:
    """排序：真实中断优先，再按上海优先、带宽从大到小。"""
    broken_order = 0 if circuit.get("is_broken") else 1
    sh_order = 0 if circuit.get("is_shanghai") else 1
    return (
        broken_order,
        sh_order,
        -bw_to_gbps(circuit.get("bandwidth", "")),
        circuit.get("circuit_id", ""),
        circuit.get("customer", ""),
    )


def _annotate_prior_broken_legs(
    circuit: dict,
    prior_broken_meta: dict[str, dict[str, Any]],
) -> list[str]:
    """
    当电路因叠加前序在途中断（尤其是外地出口如 TPE S1N / TPE S2）而判为主备双断时，
    在命中的前序中断路由腿 display 字符串后标注（如 'TPE S1N（10-30已断）'）。
    返回命中的前序中断说明列表。
    """
    notes: list[str] = []
    for slot in range(1, 5):
        raw_leg = circuit.get(f"route{slot}", "")
        if not raw_leg:
            continue
        matched_ids = match_route_to_cable_ids(raw_leg, include_external=True)
        prior_hits = [cid for cid in matched_ids if cid in prior_broken_meta]
        if not prior_hits:
            continue
        disp = circuit.get(f"route{slot}_display") or raw_leg
        tag_parts = []
        for cid in prior_hits:
            meta = prior_broken_meta[cid]
            short_name = meta.get("short_name") or get_cable_short_name(cid)
            date_short = meta.get("date_short", "")
            note_item = f"{short_name}（{date_short}已断）" if date_short else f"{short_name}（前序已断）"
            if note_item not in notes:
                notes.append(note_item)
            # 若整条腿名称本身即该海缆段（如 'TPE S1N'），只加（10-30已断）避免重复海缆名
            if raw_leg.strip().upper() == short_name.upper():
                tag_parts.append(f"{date_short}已断" if date_short else "前序已断")
            else:
                tag_parts.append(f"{short_name} {date_short}已断".strip() if date_short else f"{short_name}已断")
        suffix = f"（{'、'.join(tag_parts)}）"
        if suffix not in disp:
            circuit[f"route{slot}_display"] = f"{disp}{suffix}"
    return notes


def analyze(
    broken_cable_ids: list[str],
    as_of_date: date | None = None,
    prior_broken_meta: dict[str, dict[str, Any]] | None = None,
) -> dict:
    """
    给定当前已断海缆 id 列表，分析所有受影响电路。
    可选参数：
      - as_of_date: 故障发生日期，用于按区间过滤「临时路由倒接」；
      - prior_broken_meta: 前序已断海缆元数据（{cable_id: {short_name, date_short, is_external}}），
        用于在主备双断电路的路由展示中标注前序已断段落。
    """
    broken_ids = set(broken_cable_ids)
    if as_of_date is None:
        circuits = load_circuits()
        temp_info = _temp_reroute_cache or empty_temp_reroute_info()
    else:
        circuits, temp_info = load_circuits_with_temp(as_of_date=as_of_date)
    any_external_broken = any(cid in EXTERNAL_CABLE_BY_ID for cid in broken_ids)

    result_circuits = []
    ambiguous_qingdao_alerts = []

    for c in circuits:
        routes = _route_legs(c)
        if not routes:
            continue
        broken_vec = [_leg_is_broken(r, broken_ids) for r in routes]
        status = _classify_from_broken_vec(broken_vec)
        if status is None:
            continue
        is_sh = (c["site_a"] == "上海")
        is_broken = status in BROKEN_STATUSES

        item = {
            **c,
            "impact_status": status,
            "is_shanghai": is_sh,
            "is_broken": is_broken,
            "broken_legs": broken_vec,
            "concurrent_prior_notes": [],
        }
        if status == STATUS_DUAL_BREAK and prior_broken_meta:
            item["concurrent_prior_notes"] = _annotate_prior_broken_legs(
                item, prior_broken_meta
            )

        # 若青岛任一段处于并发中断，而本条受影响电路因另一腿写为模糊「TPE青岛/青岛出口」被判为存活，
        # 立即列入分析页顶部的待人工核对清单，严防静默漏报双断！
        if any_external_broken and not is_broken:
            surviving_ambiguous = [
                leg
                for leg, leg_broken in zip(routes, broken_vec)
                if not leg_broken and is_ambiguous_qingdao_route(leg)
            ]
            if surviving_ambiguous:
                item["has_ambiguous_qingdao_leg"] = True
                ambiguous_qingdao_alerts.append({
                    "row": c.get("excel_row"),
                    "circuit_id": c.get("circuit_id", ""),
                    "customer": c.get("customer", ""),
                    "type": c.get("source_type") or c.get("type", ""),
                    "bandwidth": c.get("bandwidth", ""),
                    "site_a": c.get("site_a", ""),
                    "site_b": c.get("site_b", ""),
                    "cooperation": c.get("cooperation", ""),
                    "impact_status": status,
                    "ambiguous_legs": surviving_ambiguous,
                    "routes": routes,
                })

        result_circuits.append(item)

    result_circuits.sort(key=circuit_sort_key)

    # 汇总统计
    iepl_total     = sum(1 for c in result_circuits if c["type"] == "IEPL")
    iepl_broken    = sum(1 for c in result_circuits if c["type"] == "IEPL" and c["is_broken"])
    iepl_broken_sh = sum(1 for c in result_circuits if c["type"] == "IEPL" and c["is_broken"] and c["is_shanghai"])
    iepl_broken_sh_outbound = sum(
        1 for c in result_circuits
        if c["type"] == "IEPL" and c["is_broken"] and c["is_shanghai"]
        and is_outbound(c.get("cooperation", ""))
    )

    ip_loss     = sum(bw_to_gbps(c["bandwidth"]) for c in result_circuits if c["type"] == "IP" and c["is_broken"])
    ip_loss_sh  = sum(bw_to_gbps(c["bandwidth"]) for c in result_circuits
                      if c["type"] == "IP" and c["is_broken"] and c["is_shanghai"])

    return {
        "broken_ids": list(broken_ids),
        "circuits": result_circuits,
        "ambiguous_qingdao_alerts": ambiguous_qingdao_alerts,
        "temp_date_review_notes": temp_info.get("date_review_notes", []),
        "temp_skipped_post_fault": temp_info.get("skipped_post_fault", []),
        "summary": {
            "iepl_total":              iepl_total,
            "iepl_broken":             iepl_broken,
            "iepl_broken_sh":          iepl_broken_sh,
            "iepl_broken_sh_outbound": iepl_broken_sh_outbound,
            "ip_loss_gbps":            round(ip_loss, 4),
            "ip_loss_sh_gbps":         round(ip_loss_sh, 4),
        },
    }
