"""
cable_config.py — 海缆段落硬编码配置

包含：
  1. 上海国际局负责的 8 条海缆段落（CABLES，走上海首报/影响/续报/终报流程）
  2. 外地出口并发中断海缆段落（EXTERNAL_CABLES，本期聚焦青岛出口 TPE S1N / TPE S2，
     仅参与并发主备双断判断，不单独生成上海传报流程）
  3. 路由字段关键字匹配与模糊写法自检规则
"""

from __future__ import annotations

import re

# 上海国际局负责的 8 条海缆段落配置
# id: 系统内唯一标识符
# cable: 海缆名称（通报中使用）
# segment: 段落编号（通报中使用）
# landing: 登陆站（崇明 / 南汇）
# route_desc: 路由描述（通报中"XX-XX"部分）
# direction: 影响方向（通报中"影响XX、XX方向"）
# match_all: 海缆名称与段落编号。匹配时两者必须在同一路由片段中成对出现。
CABLES = [
    {
        "id": "TPE_S1S",
        "cable": "TPE",
        "segment": "S1S",
        "landing": "崇明",
        "route_desc": "崇明-BU1",
        "direction": "日本、美国",
        "match_all": ["TPE", "S1S"],
    },
    {
        "id": "TPE_S4",
        "cable": "TPE",
        "segment": "S4",
        "landing": "崇明",
        "route_desc": "崇明-淡水",
        "direction": "台湾、日本",
        "match_all": ["TPE", "S4"],
    },
    {
        "id": "APCN2_S3",
        "cable": "APCN2",
        "segment": "S3",
        "landing": "崇明",
        "route_desc": "崇明-香港",
        "direction": "香港、美国",
        "match_all": ["APCN2", "S3"],
    },
    {
        "id": "APCN2_S4A",
        "cable": "APCN2",
        "segment": "S4A",
        "landing": "崇明",
        "route_desc": "崇明-BU1",
        "direction": "韩国、日本",
        "match_all": ["APCN2", "S4A"],
    },
    {
        "id": "APG_S3",
        "cable": "APG",
        "segment": "S3",
        "landing": "崇明",
        "route_desc": "崇明-BU2",
        "direction": "韩国、日本",
        "match_all": ["APG", "S3"],
    },
    {
        "id": "NCP_S1_1",
        "cable": "NCP",
        "segment": "S1.1",
        "landing": "崇明",
        "route_desc": "崇明-BU1",
        "direction": "日本、美国",
        "match_all": ["NCP", "S1.1"],
    },
    {
        "id": "APG_S4",
        "cable": "APG",
        "segment": "S4",
        "landing": "南汇",
        "route_desc": "南汇-BU3",
        "direction": "日本、新加坡",
        "match_all": ["APG", "S4"],
    },
    {
        "id": "NCP_S3",
        "cable": "NCP",
        "segment": "S3",
        "landing": "南汇",
        "route_desc": "南汇-BU1",
        "direction": "日本、美国",
        "match_all": ["NCP", "S3"],
    },
]

# 外地出口并发中断海缆段落（本期聚焦青岛出口两段独立判断，结构支持后续扩展）
EXTERNAL_CABLES = [
    {
        "id": "TPE_S1N",
        "cable": "TPE",
        "segment": "S1N",
        "landing": "青岛",
        "route_desc": "青岛-BU1",
        "direction": "日本、美国",
        "match_all": ["TPE", "S1N"],
        "is_external": True,
        "noc": "TPE NOC",
        "workflow_type": "external_concurrent_only",
    },
    {
        "id": "TPE_S2",
        "cable": "TPE",
        "segment": "S2",
        "landing": "青岛",
        "route_desc": "青岛-韩国巨济",
        "direction": "韩国、美国",
        "match_all": ["TPE", "S2"],
        "is_external": True,
        "noc": "TPE NOC",
        "workflow_type": "external_concurrent_only",
    },
]

# 传报流程使用的固定信息。海缆段落一经选定，值班人员无需重复填写。
DEFAULT_RESPONSIBLE = {
    "name": "邹斌",
    "phone": "18601723639",
}

for _cable in CABLES:
    _cable["is_external"] = False
    _cable["noc"] = f"{_cable['cable']} NOC"
    _cable["workflow_type"] = (
        "chongming_full" if _cable["landing"] == "崇明" else "nanhui_impact_only"
    )
    _cable["responsible"] = DEFAULT_RESPONSIBLE.copy()

ALL_CABLES = [*CABLES, *EXTERNAL_CABLES]

# 索引：CABLE_BY_ID 保持仅含上海 8 段（兼容传报流程与校验），ALL_CABLE_BY_ID 含外地出口段
CABLE_BY_ID = {c["id"]: c for c in CABLES}
EXTERNAL_CABLE_BY_ID = {c["id"]: c for c in EXTERNAL_CABLES}
ALL_CABLE_BY_ID = {c["id"]: c for c in ALL_CABLES}


def get_cable_display_name(cable_id: str) -> str:
    """返回通报中使用的海缆显示名，如 'TPE海缆S4段'"""
    c = ALL_CABLE_BY_ID.get(cable_id)
    if not c:
        return cable_id
    return f"{c['cable']}海缆{c['segment']}段"


def get_cable_short_name(cable_id: str) -> str:
    """返回简短标准名，如 'NCP S3'、'TPE S1N'。"""
    c = ALL_CABLE_BY_ID.get(cable_id)
    if not c:
        return cable_id
    return f"{c['cable']} {c['segment']}"


def _normalize_route(route_str: str) -> str:
    """归一化路由字段：转大写并去除所有空白，兼容空格/大小写差异。"""
    return "".join(str(route_str).upper().split())


def match_route_to_cable_ids(
    route_str: str, include_external: bool = True
) -> list[str]:
    """
    判断一个路由字段值命中了哪些海缆段落，返回所有命中段落 id 列表。

    采用"海缆名+明确段落号成对"匹配，兼容：
      - 拼接海缆："APCN2 S4A+PC1崇明" → ["APCN2_S4A"]
      - 空格/大小写差异："apcn2  s4a" / "TPE s2" → ["APCN2_S4A"] / ["TPE_S2"]
      - 中间夹带对应登陆站的过渡写法："TPE青岛S1N" → ["TPE_S1N"]、"TPE崇明 S1S" → ["TPE_S1S"]
      - 前后附带登陆站/后缀："青岛TPE S2" → ["TPE_S2"]、"NCP S3南汇" → ["NCP_S3"]

    严格边界：
      - 未写段落号的模糊写法绝不猜测："TPE青岛" → []、"青岛出口" → []、"TPE崇明" → []
      - 海缆名和段落不能跨拼接片段组合："NCP S3+APG S4" 不会错误命中 APG S3
      - 段落号严格隔离："TPE S1N" 与 "TPE S1S"、"TPE S2" 与 "TPE S20" 互不误命中
    """
    if not route_str:
        return []

    norm = _normalize_route(route_str)
    pool = ALL_CABLES if include_external else CABLES
    matched = []
    for cable in pool:
        cable_name, segment = (_normalize_route(kw) for kw in cable["match_all"])
        landing_norm = _normalize_route(cable.get("landing", ""))
        # 允许海缆名与段落号之间出现 -、_、/ 或该段落自身的登陆站名，但禁止跨 + 拼接段借号
        mid = rf"(?:[-_/]|{re.escape(landing_norm)})*" if landing_norm else r"[-_/]*"
        pattern = (
            rf"(?<![A-Z0-9]){re.escape(cable_name)}{mid}"
            rf"{re.escape(segment)}(?![A-Z0-9.])"
        )
        if re.search(pattern, norm):
            matched.append(cable["id"])
    return matched


def match_route_to_cable(
    route_str: str, include_external: bool = True
) -> str | None:
    """返回路由字段命中的第一条海缆段落 id（无则 None）。保留供单值场景使用。"""
    ids = match_route_to_cable_ids(route_str, include_external=include_external)
    return ids[0] if ids else None


def is_ambiguous_qingdao_route(route_str: str) -> bool:
    """
    检查路由字符串中是否包含未写明具体段落（S1N / S2）的青岛出口模糊写法，
    如 'TPE青岛'、'青岛出口'、'青岛TPE'、'青岛'。
    若片段已明确包含段号（如 'TPE S1N'、'TPE青岛S1N'、'青岛TPE S2'），则不视为模糊。
    """
    if not route_str or not str(route_str).strip():
        return False

    for line in str(route_str).splitlines():
        part_line = line.strip()
        if not part_line:
            continue
        for piece in part_line.split("+"):
            seg = piece.strip()
            if not seg:
                continue
            matched = match_route_to_cable_ids(seg, include_external=True)
            if any(cid in EXTERNAL_CABLE_BY_ID for cid in matched):
                continue
            if "青岛" in seg:
                return True
    return False
