"""
temp_reroute.py — 临时路由倒接解析、日期区间过滤与路由腿智能替换（方案 A）

读取槽路表中的「临时路由倒接」工作表（兼容「电路名称 / 业务电路名称」及有/无「通道名称」列的多种表头），
按故障时间（生效时间 <= 故障日期 < 倒回时间）过滤出当时生效的临时导通记录，
将金桥机房电路主表的对应路由腿按「原路由 -> 导通后路由」替换，保留未变动的其他备用保护路由，并收集：
  1. 已生效的临时导通统计
  2. 外局/非主表临时借道上海出口海缆的提示记录（边界 ①）
  3. 因原路由不一致、上海海缆未写明标准段落、电路已关闭等未生效的自检告警（机制 3）
  4. 倒接时间缺失、格式无法解析或与故障同日的待核对记录（R8）
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from cable_config import match_route_to_cable_ids, _normalize_route

TEMP_SHEET_NAME = "临时路由倒接"
CLOSED_SHEET_NAME = "关闭电路"

_SHANGHAI_CABLE_FAMILIES = ("TPE", "APCN2", "APG", "NCP")
_SHANGHAI_HINTS = ("崇明", "南汇", "上海")
_SWITCH_BACK_EMPTY_MARKERS = {"", "/", "-", "—", "无", "未倒回", "NONE"}
_IGNORE_LINE_MARKERS = ("当前业务在用路由", "本地电路编号", "本地电路编码", "电路编码", "电路编号", "BEARER")

_STANDARD_DATE_RE = re.compile(
    r"^\s*(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?"
    r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\s*$"
)


def strip_temp_marker(text: str) -> str:
    """剥离电路名称可能附带的「已临时导通」等人工前缀标记。"""
    if not text:
        return ""
    cleaned = re.sub(r"^\s*[【\[（(]?\s*已临时导通\s*[】\]）)]?\s*[:：\-—]?\s*", "", str(text))
    return cleaned.strip()


def strip_r_suffix(circuit_id: str) -> str:
    """
    剥离临时导通编号末尾的 R / RR 后缀（如 OTU4-011R -> OTU4-011，EP002 R -> EP002）。
    仅在数字末尾后紧跟空白及 R+ 时剥离，避免误伤正常英文单词。
    """
    if not circuit_id:
        return ""
    return re.sub(r"(?<=\d)\s*R+$", "", str(circuit_id).strip(), flags=re.IGNORECASE)


def is_ambiguous_shanghai_route(route_str: str) -> bool:
    """
    检查路由字符串中是否包含未写明标准段落的上海出口海缆写法
    （如「TPE崇明」「APCN2 崇明」「APG南汇」「APCN2」等）。
    """
    if not route_str or not str(route_str).strip():
        return False

    for line in str(route_str).splitlines():
        part_line = line.strip()
        if not part_line or any(m in part_line.upper() for m in _IGNORE_LINE_MARKERS):
            continue
        for segment_part in part_line.split("+"):
            seg = segment_part.strip()
            if not seg:
                continue
            if match_route_to_cable_ids(seg, include_external=False):
                continue
            if match_route_to_cable_ids(seg, include_external=True):
                continue
            norm = _normalize_route(seg)
            if norm in _SHANGHAI_CABLE_FAMILIES:
                return True
            has_family = any(fam in norm for fam in _SHANGHAI_CABLE_FAMILIES)
            has_sh_hint = any(hint in seg for hint in _SHANGHAI_HINTS)
            if has_family and has_sh_hint:
                return True
    return False


def _clean_route_lines(raw_route: str) -> list[str]:
    """拆分多行路由文本，过滤空行与括号说明行。"""
    if not raw_route:
        return []
    lines = []
    for raw_line in str(raw_route).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        stripped_parens = line.strip("()（）").strip()
        if not stripped_parens:
            continue
        if stripped_parens in ("当前业务在用路由",):
            continue
        lines.append(line)
    return lines


def _format_cell_date(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.isoformat()
    return str(val).strip()


def parse_flexible_date(val: Any) -> tuple[date | None, str, bool]:
    """
    解析单元格日期，返回 (parsed_date, display_text, is_unparseable)。
    空值或无倒回占位符返回 (None, "", False)；
    非标准格式（如 '2026/11、10'）返回 (None, raw_text, True)。
    """
    if val is None:
        return None, "", False
    if isinstance(val, datetime):
        d = val.date()
        return d, d.isoformat(), False
    if isinstance(val, date):
        return val, val.isoformat(), False

    raw = str(val).strip()
    if raw.upper() in _SWITCH_BACK_EMPTY_MARKERS:
        return None, "", False

    m = _STANDARD_DATE_RE.match(raw)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return d, d.isoformat(), False
        except ValueError:
            return None, raw, True

    return None, raw, True


def _has_switched_back(val: Any) -> bool:
    text = _format_cell_date(val)
    return text.upper() not in _SWITCH_BACK_EMPTY_MARKERS


def _detect_columns(row1: tuple, row2: tuple) -> dict[str, int | None]:
    """
    根据前两行表头自动识别列索引，同时兼容：
      - 旧表头：客户名称 | 电路名称 | 速率 | 原路由(...) | 导通后路由(...) | ...
      - 过渡表头：客户名称 | 通道名称 | 电路名称 | 速率 | ...
      - 12-08 新表头：通道名称 | 业务电路名称 | 客户名称 | 速率 | ...
    """
    cols: dict[str, int | None] = {
        "customer": None,
        "channel_name": None,
        "circuit_name": None,
        "bandwidth": None,
        "orig_cable": None,
        "orig_detail": None,
        "new_cable": None,
        "new_detail": None,
        "switch_time": None,
        "note": None,
        "switch_back_time": None,
        "biz_type": None,
    }
    width = max(len(row1), len(row2))
    for idx in range(width):
        h1 = str(row1[idx] or "").strip() if idx < len(row1) else ""
        h2 = str(row2[idx] or "").strip() if idx < len(row2) else ""

        if h1 == "客户名称":
            cols["customer"] = idx
        elif "通道" in h1 and "海缆通道" not in h1 and cols["channel_name"] is None:
            cols["channel_name"] = idx
        elif "电路" in h1 and cols["circuit_name"] is None:
            cols["circuit_name"] = idx
        elif "客户" in h1 and cols["customer"] is None:
            cols["customer"] = idx
        elif h1 == "速率":
            cols["bandwidth"] = idx
        elif h1 == "原路由":
            cols["orig_cable"] = idx
            if idx + 1 < width:
                cols["orig_detail"] = idx + 1
        elif h1 == "导通后路由":
            cols["new_cable"] = idx
            if idx + 1 < width:
                cols["new_detail"] = idx + 1
        elif h1 == "倒接时间":
            cols["switch_time"] = idx
        elif "备注" in h1 and cols["note"] is None:
            cols["note"] = idx
        elif h1 == "倒回时间":
            cols["switch_back_time"] = idx

        if h1 == "业务类型" or h2 == "业务类型":
            cols["biz_type"] = idx

    if cols["circuit_name"] is None and cols["channel_name"] is not None:
        cols["circuit_name"] = cols["channel_name"]

    return cols


def _cell_str(row: tuple, idx: int | None) -> str:
    if idx is None or idx >= len(row) or row[idx] is None:
        return ""
    return str(row[idx]).strip()


def _leg_matches_spec(main_leg: str, orig_spec: str) -> bool:
    """严格按归一化文本匹配原路由腿（大小写与空格不敏感）。"""
    if not main_leg or not orig_spec:
        return False
    return _normalize_route(main_leg) == _normalize_route(orig_spec)


def _looks_like_circuit_code(text: str) -> bool:
    """真实电路/通道编号必含数字或斜杠；纯中英文名称（如'集团IP'、'阿里云计算有限公司'）为客户说明。"""
    return bool(re.search(r"[0-9/]", text))


def _extract_candidate_names(raw_circuit_cell: str, extract_fn) -> list[str]:
    """从「电路名称 / 业务电路及客户名称 / 通道名称」单元格拆出候选电路编号列表。"""
    if not raw_circuit_cell:
        return []
    candidates = []
    for raw_line in str(raw_circuit_cell).splitlines():
        line = strip_temp_marker(raw_line).strip().strip("()（）").strip()
        if not line:
            continue
        upper = line.upper()
        if any(marker in upper for marker in ("BEARER", "本地电路编号", "本地电路编码")):
            continue
        if line.startswith("电路编码") or line.startswith("电路编号"):
            continue
        if line in ("临时导通主用", "临时导通备用", "主用", "备用", "集团IP", "国际IP"):
            continue
        if not _looks_like_circuit_code(line):
            continue
        extracted = extract_fn(line)
        cand = extracted or line
        if _looks_like_circuit_code(cand):
            candidates.append(cand)
    return candidates


def _extract_customer_hint(raw_circuit_cell: str) -> str:
    """从合并列「业务电路及客户名称」提取纯客户/业务说明文字（如'集团IP'、'NTT Global Network'）。"""
    if not raw_circuit_cell:
        return ""
    hints = []
    for raw_line in str(raw_circuit_cell).splitlines():
        line = raw_line.strip().strip("()（）").strip()
        if line and not _looks_like_circuit_code(line):
            hints.append(line)
    return " / ".join(hints)


def empty_temp_reroute_info() -> dict[str, Any]:
    return {
        "sheet_present": False,
        "applied_circuit_count": 0,
        "applied_row_count": 0,
        "external_transit_count": 0,
        "warning_count": 0,
        "warnings": [],
        "date_warning_count": 0,
        "date_warnings": [],
        "date_review_notes": [],
        "skipped_post_fault": [],
        "external_transits": [],
        "by_norm_cid": {},
    }


def apply_temp_reroutes_from_rows(
    sheet_present: bool,
    header_rows: list[tuple],
    data_rows: list[tuple[int, tuple]],
    open_circuits: list[dict],
    extract_fn,
    norm_fn,
    other_main_status_by_id: dict[str, tuple[str, str]] | None = None,
    closed_sheet_ids: set[str] | None = None,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """
    基于内存中的「临时路由倒接」表头与数据行，就地更新 open_circuits 的有效路由腿。
    若传入 as_of_date（故障发生日期），则仅套用 倒接日期 <= as_of_date < 倒回日期 的记录。
    """
    for c in open_circuits:
        orig_legs = [
            c.get("route1", ""),
            c.get("route2", ""),
            c.get("route3", ""),
            c.get("route4", ""),
        ]
        c["orig_legs_all"] = orig_legs
        c["orig_routes"] = [x for x in orig_legs if x]
        c["effective_routes"] = list(c["orig_routes"])
        for i in range(1, 5):
            c[f"route{i}_display"] = c.get(f"route{i}", "")
        c["is_temp_rerouted"] = False
        c["temp_reroute"] = None

    if not sheet_present:
        return empty_temp_reroute_info()

    if len(header_rows) < 2:
        return {**empty_temp_reroute_info(), "sheet_present": True}

    cols = _detect_columns(header_rows[0], header_rows[1])
    if cols["circuit_name"] is None or cols["orig_cable"] is None or cols["new_cable"] is None:
        return {
            **empty_temp_reroute_info(),
            "sheet_present": True,
            "warning_count": 1,
            "warnings": [{
                "row": 1,
                "circuit_name": "表头",
                "reason": "「临时路由倒接」缺少必需列（电路名称 / 原路由 / 导通后路由）",
            }],
        }

    # 建立主表开通有效电路索引（精确键 + 去 R/RR 键）
    exact_map: dict[str, list[dict]] = {}
    base_map: dict[str, list[dict]] = {}
    for c in open_circuits:
        keys = set()
        if c.get("circuit_id"):
            keys.add(c["circuit_id"])
        for raw_line in str(c.get("circuit_id_raw", "")).splitlines():
            cleaned = strip_temp_marker(raw_line)
            ext = extract_fn(cleaned)
            if ext:
                keys.add(ext)
        for k in keys:
            nk = norm_fn(k)
            nk_base = norm_fn(strip_r_suffix(k))
            if nk:
                exact_map.setdefault(nk, []).append(c)
            if nk_base:
                base_map.setdefault(nk_base, []).append(c)

    other_main_status_by_id = other_main_status_by_id or {}
    closed_sheet_ids = closed_sheet_ids or set()

    warnings: list[dict] = []
    date_warnings: list[dict] = []
    date_review_notes: list[dict] = []
    skipped_post_fault: list[dict] = []
    external_transits: list[dict] = []
    applied_row_indices: set[int] = set()
    applied_circuit_obj_ids: set[int] = set()
    by_norm_cid: dict[str, dict] = {}

    def _lookup_hits(cands: list[str]) -> list[dict]:
        found: list[dict] = []
        seen: set[int] = set()
        for cand in cands:
            nk = norm_fn(cand)
            nk_base = norm_fn(strip_r_suffix(cand))
            hits = exact_map.get(nk) or base_map.get(nk_base) or []
            for h in hits:
                if id(h) not in seen:
                    seen.add(id(h))
                    found.append(h)
        return found

    for r_idx, row in data_rows:
        if not any(cell is not None and str(cell).strip() != "" for cell in row):
            continue

        customer = _cell_str(row, cols["customer"])
        channel_name = _cell_str(row, cols["channel_name"])
        circuit_cell = _cell_str(row, cols["circuit_name"])
        bandwidth = _cell_str(row, cols["bandwidth"])
        orig_cable = _cell_str(row, cols["orig_cable"])
        orig_detail = _cell_str(row, cols["orig_detail"])
        new_cable = _cell_str(row, cols["new_cable"])
        note = _cell_str(row, cols["note"])
        biz_type = _cell_str(row, cols["biz_type"])

        if not circuit_cell and not channel_name and not orig_cable and not new_cable:
            continue

        sw_raw = (
            row[cols["switch_time"]]
            if cols["switch_time"] is not None and cols["switch_time"] < len(row)
            else None
        )
        back_raw = (
            row[cols["switch_back_time"]]
            if cols["switch_back_time"] is not None and cols["switch_back_time"] < len(row)
            else None
        )
        sw_date, sw_text, sw_unparseable = parse_flexible_date(sw_raw)
        back_date, back_text, back_unparseable = parse_flexible_date(back_raw)
        has_back = _has_switched_back(back_raw)
        switch_time = sw_text or _format_cell_date(sw_raw)

        circuit_candidates = _extract_candidate_names(circuit_cell, extract_fn)
        channel_candidates = _extract_candidate_names(channel_name, extract_fn)
        customer_hint = _extract_customer_hint(circuit_cell)
        if not customer and customer_hint:
            customer = customer_hint
        rough_label = (
            " / ".join(circuit_candidates)
            or " / ".join(channel_candidates)
            or channel_name
            or f"第{r_idx}行"
        )

        # ── 倒回时间与倒接时间区间过滤（R8）──────────────────────────────
        date_uncertainty = ""
        if as_of_date is None:
            if has_back:
                continue
        else:
            if back_date is not None:
                if back_date < as_of_date:
                    continue
                if back_date == as_of_date:
                    date_review_notes.append({
                        "row": r_idx,
                        "circuit_name": rough_label,
                        "switch_time": switch_time,
                        "switch_back_time": back_text,
                        "reason": f"倒回日期（{back_text}）与故障同日，按已倒回未套用，请人工核实先后",
                    })
                    continue
                # back_date > as_of_date：故障发生时尚未倒回，继续按当时临时路由生效！
            elif has_back:
                date_review_notes.append({
                    "row": r_idx,
                    "circuit_name": rough_label,
                    "switch_time": switch_time,
                    "switch_back_time": back_text,
                    "reason": f"倒回时间「{back_text}」未填具体日期，按已倒回未套用，请人工核实",
                })
                continue

            if sw_date is not None and sw_date > as_of_date:
                skipped_post_fault.append({
                    "row": r_idx,
                    "circuit_name": rough_label,
                    "switch_time": switch_time,
                    "orig_route": orig_cable,
                    "new_route": new_cable,
                })
                continue

            if sw_date is not None and sw_date == as_of_date:
                date_uncertainty = f"倒接日期（{sw_text}）与故障同日，请人工核实先后"
            elif sw_date is None:
                date_uncertainty = (
                    f"倒接时间缺失或格式不规范（{switch_time or '未填写'}），"
                    "已暂按生效套用，请人工核对"
                )

        # 兼容 12-08 / 12-10 表将单条专线或 IP 电路编号填在「通道名称」列、
        # 而「业务电路及客户名称」留空或仅填客户说明（如“集团IP”“NTT Global Network”）的情况。
        # 仅当明确标注为「通道/组网通道」且通道名本身不在主表开通电路中时，才提示补充子业务电路。
        candidates = circuit_candidates
        if not candidates and channel_candidates:
            is_unmatched_bearer_channel = (
                biz_type in ("通道", "组网通道")
                and not _lookup_hits(channel_candidates)
            )
            if not is_unmatched_bearer_channel:
                candidates = channel_candidates

        display_label = " / ".join(candidates) or " / ".join(channel_candidates) or channel_name or f"第{r_idx}行"
        if not circuit_candidates and customer_hint and display_label and customer_hint not in display_label:
            display_label = f"{display_label}（{customer_hint}）"

        orig_specs = _clean_route_lines(orig_cable)
        new_specs = _clean_route_lines(new_cable)
        orig_flat = " / ".join(orig_specs)
        new_flat = " / ".join(new_specs)

        if not candidates:
            # 检查是否为外局单通道借道上海（原路由非上海海缆，导通后为上海海缆）
            orig_hits_sh = any(
                match_route_to_cable_ids(s, include_external=False) for s in orig_specs
            ) or is_ambiguous_shanghai_route(orig_cable)
            matched_sh_cables_no_cand: list[str] = []
            for spec in new_specs:
                for cid in match_route_to_cable_ids(spec, include_external=False):
                    if cid not in matched_sh_cables_no_cand:
                        matched_sh_cables_no_cand.append(cid)

            if matched_sh_cables_no_cand and not orig_hits_sh and orig_specs:
                external_transits.append({
                    "row": r_idx,
                    "customer": customer,
                    "channel_name": channel_name,
                    "circuit_name": display_label,
                    "bandwidth": bandwidth,
                    "orig_route": orig_flat or ("不经过上海" if "不经过上海" in orig_detail else ""),
                    "new_route": new_flat,
                    "switch_time": switch_time,
                    "note": note,
                    "matched_cable_ids": matched_sh_cables_no_cand,
                })
                continue

            if channel_name:
                warnings.append({
                    "row": r_idx,
                    "circuit_name": channel_name,
                    "reason": "填写了通道名称，但未在「业务电路名称」列列出通道内涉及的业务电路",
                })
            continue

        # 查找匹配的主表开通有效电路
        matched_circuits: list[dict] = []
        seen_obj_ids: set[int] = set()
        matched_voice_only = False
        matched_closed_reason = None

        for cand in candidates:
            nk = norm_fn(cand)
            nk_base = norm_fn(strip_r_suffix(cand))
            hits = exact_map.get(nk) or base_map.get(nk_base) or []
            for h in hits:
                if id(h) not in seen_obj_ids:
                    seen_obj_ids.add(id(h))
                    matched_circuits.append(h)

            if not hits:
                other_info = (
                    other_main_status_by_id.get(nk)
                    or other_main_status_by_id.get(nk_base)
                )
                if other_info:
                    st, tp = other_info
                    if st == "开通":
                        matched_voice_only = True
                    else:
                        matched_closed_reason = f"对应电路在主表中状态为「{st or '空'}」，未生效"
                elif nk in closed_sheet_ids or nk_base in closed_sheet_ids:
                    matched_closed_reason = "对应电路已在「关闭电路」表中销户，未生效"

        # 若业务电路名称列填的是客户说明而非电路号，回退尝试通道名称列匹配主表开通电路
        if not matched_circuits and not matched_voice_only and not matched_closed_reason and channel_candidates:
            ch_hits = _lookup_hits(channel_candidates)
            if ch_hits:
                matched_circuits = ch_hits

        if matched_circuits:
            if not new_specs:
                warnings.append({
                    "row": r_idx,
                    "circuit_name": display_label,
                    "reason": "「导通后路由」为空，未生效",
                })
                continue

            if is_ambiguous_shanghai_route(new_cable):
                warnings.append({
                    "row": r_idx,
                    "circuit_name": display_label,
                    "reason": f"导通后路由「{new_flat}」未按标准格式写明上海海缆段落（如 TPE S1S / APCN2 S4A），未生效",
                })
                continue

            if not orig_specs:
                warnings.append({
                    "row": r_idx,
                    "circuit_name": display_label,
                    "reason": "「原路由」为空，无法定位需要替换的路由腿，未生效",
                })
                continue

            row_applied_any = False
            for c in matched_circuits:
                base_legs = [x for x in c["orig_legs_all"] if x]
                matched_leg_indices: list[int] = []
                missing_specs: list[str] = []

                for spec in orig_specs:
                    found_idx = None
                    for idx, leg in enumerate(base_legs):
                        if idx not in matched_leg_indices and _leg_matches_spec(leg, spec):
                            found_idx = idx
                            break
                    if found_idx is None:
                        missing_specs.append(spec)
                    else:
                        matched_leg_indices.append(found_idx)

                if missing_specs:
                    warnings.append({
                        "row": r_idx,
                        "circuit_name": c.get("circuit_id") or display_label,
                        "reason": (
                            f"原路由「{orig_flat}」与主表常态路由"
                            f"「{' / '.join(base_legs) or '空'}」不一致，未生效"
                        ),
                    })
                    continue

                if c.get("is_temp_rerouted"):
                    prev_row = c["temp_reroute"]["row"]
                    warnings.append({
                        "row": r_idx,
                        "circuit_name": c.get("circuit_id") or display_label,
                        "reason": f"与第 {prev_row} 行重复登记同一电路，系统以较后的第 {r_idx} 行为准",
                    })

                # 执行路由腿替换（方案 A）：只替换命中的原路由腿，其余备用腿原样保留
                effective_items: list[dict[str, str]] = []
                if len(new_specs) == len(matched_leg_indices):
                    rep_map = dict(zip(matched_leg_indices, new_specs))
                    for idx, leg in enumerate(base_legs):
                        if idx in rep_map:
                            nl = rep_map[idx]
                            effective_items.append({
                                "route": nl,
                                "display": f"{nl}（原：{leg}）",
                            })
                        else:
                            effective_items.append({"route": leg, "display": leg})
                else:
                    first_target = matched_leg_indices[0]
                    matched_set = set(matched_leg_indices)
                    merged_orig = " / ".join(base_legs[i] for i in matched_leg_indices)
                    for idx, leg in enumerate(base_legs):
                        if idx == first_target:
                            for n_idx, nl in enumerate(new_specs):
                                effective_items.append({
                                    "route": nl,
                                    "display": (
                                        f"{nl}（原：{merged_orig}）"
                                        if n_idx == 0
                                        else f"{nl}（临时新增）"
                                    ),
                                })
                        elif idx in matched_set:
                            continue
                        else:
                            effective_items.append({"route": leg, "display": leg})

                for slot in range(4):
                    if slot < len(effective_items):
                        c[f"route{slot + 1}"] = effective_items[slot]["route"]
                        c[f"route{slot + 1}_display"] = effective_items[slot]["display"]
                    else:
                        c[f"route{slot + 1}"] = ""
                        c[f"route{slot + 1}_display"] = ""

                c["effective_routes"] = [item["route"] for item in effective_items]
                c["is_temp_rerouted"] = True
                meta = {
                    "row": r_idx,
                    "channel_name": channel_name,
                    "orig_route": orig_flat,
                    "new_route": new_flat,
                    "orig_routes_full": list(base_legs),
                    "effective_routes_full": list(c["effective_routes"]),
                    "switch_time": switch_time,
                    "date_uncertainty": date_uncertainty,
                }
                c["temp_reroute"] = meta
                applied_row_indices.add(r_idx)
                applied_circuit_obj_ids.add(id(c))
                row_applied_any = True
                if c.get("circuit_id"):
                    by_norm_cid[norm_fn(c["circuit_id"])] = meta

            if row_applied_any:
                if sw_date is None:
                    date_warnings.append({
                        "row": r_idx,
                        "circuit_name": display_label,
                        "switch_time": switch_time,
                        "reason": (
                            f"倒接时间{'格式无法精确解析（' + switch_time + '）' if switch_time else '未填写'}，"
                            "请统一为 YYYY-MM-DD"
                        ),
                    })
                if date_uncertainty:
                    date_review_notes.append({
                        "row": r_idx,
                        "circuit_name": display_label,
                        "switch_time": switch_time,
                        "switch_back_time": back_text,
                        "reason": date_uncertainty,
                    })
            continue

        # 未匹配到开通有效电路的情况
        if matched_voice_only:
            continue

        if matched_closed_reason:
            warnings.append({
                "row": r_idx,
                "circuit_name": display_label,
                "reason": matched_closed_reason,
            })
            continue

        if is_ambiguous_shanghai_route(new_cable):
            warnings.append({
                "row": r_idx,
                "circuit_name": display_label,
                "reason": f"未匹配主表电路，且导通后路由「{new_flat}」未写明具体上海海缆段落",
            })
            continue

        # 边界 ①：检查是否为外局/非主表临时借道上海出口海缆
        matched_sh_cables: list[str] = []
        for spec in new_specs:
            for cid in match_route_to_cable_ids(spec, include_external=False):
                if cid not in matched_sh_cables:
                    matched_sh_cables.append(cid)

        if matched_sh_cables:
            external_transits.append({
                "row": r_idx,
                "customer": customer,
                "channel_name": channel_name,
                "circuit_name": display_label,
                "bandwidth": bandwidth,
                "orig_route": orig_flat or ("不经过上海" if "不经过上海" in orig_detail else ""),
                "new_route": new_flat,
                "switch_time": switch_time,
                "note": note,
                "matched_cable_ids": matched_sh_cables,
            })
            if sw_date is None:
                date_warnings.append({
                    "row": r_idx,
                    "circuit_name": display_label,
                    "switch_time": switch_time,
                    "reason": (
                        f"倒接时间{'格式无法精确解析（' + switch_time + '）' if switch_time else '未填写'}，"
                        "请统一为 YYYY-MM-DD"
                    ),
                })
        elif (
            biz_type in ("通道", "组网通道")
            and "不经过上海" not in orig_detail
            and "未经过上海" not in orig_detail
        ) or (
            channel_name
            and not candidates
            and (
                any(match_route_to_cable_ids(s, include_external=False) for s in orig_specs)
                or is_ambiguous_shanghai_route(orig_cable)
            )
        ):
            warnings.append({
                "row": r_idx,
                "circuit_name": display_label,
                "reason": "未在「金桥机房电路」匹配到开通业务电路（若为通道导通，请补充通道内涉及的业务电路）",
            })

    return {
        "sheet_present": True,
        "applied_circuit_count": len(applied_circuit_obj_ids),
        "applied_row_count": len(applied_row_indices),
        "external_transit_count": len(external_transits),
        "warning_count": len(warnings),
        "warnings": warnings,
        "date_warning_count": len(date_warnings),
        "date_warnings": date_warnings,
        "date_review_notes": date_review_notes,
        "skipped_post_fault": skipped_post_fault,
        "external_transits": external_transits,
        "by_norm_cid": by_norm_cid,
    }


def apply_temp_reroutes_from_workbook(
    wb,
    open_circuits: list[dict],
    extract_fn,
    norm_fn,
    other_main_status_by_id: dict[str, tuple[str, str]] | None = None,
    closed_sheet_ids: set[str] | None = None,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """兼容从 openpyxl 工作簿直接读取并应用临时路由倒接。"""
    if TEMP_SHEET_NAME not in wb.sheetnames:
        return apply_temp_reroutes_from_rows(
            sheet_present=False,
            header_rows=[],
            data_rows=[],
            open_circuits=open_circuits,
            extract_fn=extract_fn,
            norm_fn=norm_fn,
            other_main_status_by_id=other_main_status_by_id,
            closed_sheet_ids=closed_sheet_ids,
            as_of_date=as_of_date,
        )

    ws = wb[TEMP_SHEET_NAME]
    header_rows = list(ws.iter_rows(min_row=1, max_row=2, max_col=30, values_only=True))
    data_rows = list(
        enumerate(ws.iter_rows(min_row=3, max_col=30, values_only=True), start=3)
    )
    return apply_temp_reroutes_from_rows(
        sheet_present=True,
        header_rows=header_rows,
        data_rows=data_rows,
        open_circuits=open_circuits,
        extract_fn=extract_fn,
        norm_fn=norm_fn,
        other_main_status_by_id=other_main_status_by_id,
        closed_sheet_ids=closed_sheet_ids,
        as_of_date=as_of_date,
    )
