"""
data_source.py — 槽路表数据源管理与新鲜度/质量自检

统一管理"当前使用的槽路表 Excel 文件"：
  - 优先使用用户通过网页上传、保存到 data/uploads/ 的最新文件；
  - 若尚未上传，则回退到项目内自带的默认槽路表。

包含：
  - 上传校验与历史版本自动备份（保留最近 30 份）
  - 文件指纹（SHA256 前 12 位）记录，供故障快照溯源（R9）
  - 数据源新鲜度计算（距今天数，>7天标黄、>14天标红）（R7）
  - 临时导通告警 + 青岛模糊路由写法自检汇总（R6、R8）
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from datetime import datetime

import openpyxl

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.abspath(
    os.environ.get("SUBSENTRY_DATA_DIR", os.path.join(BASE_DIR, "data"))
)
BACKUP_DIR = os.path.abspath(
    os.environ.get("SUBSENTRY_BACKUP_DIR", os.path.join(DATA_DIR, "backups"))
)

# 需要读取的目标 sheet 名
TARGET_SHEET = "金桥机房电路"

# 上传目录与当前数据源固定文件名
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
CURRENT_FILE = os.path.join(UPLOAD_DIR, "current_circuit_table.xlsx")
META_FILE = os.path.join(UPLOAD_DIR, "current_meta.json")

# 尚未上传时使用的初始数据源（优先环境变量，其次选择项目根目录下最新的槽路表）
LEGACY_SOURCE = os.path.join(BASE_DIR, "金桥机房电路表.xlsx")
FALLBACK_0407_SOURCE = os.path.join(BASE_DIR, "上海ITMC电路槽路表0407改进版.xlsx")

_hash_cache: dict[tuple[str, float], str] = {}


def _resolve_default_source() -> str:
    env_source = os.environ.get("SUBSENTRY_DEFAULT_SOURCE")
    if env_source:
        return os.path.abspath(env_source)
    try:
        candidates = sorted(
            (
                os.path.join(BASE_DIR, name)
                for name in os.listdir(BASE_DIR)
                if name.startswith("上海ITMC电路槽路表")
                and os.path.splitext(name)[1].lower() in {".xlsx", ".xlsm"}
                and not name.startswith("~$")
            ),
            key=lambda p: (os.path.getmtime(p), os.path.basename(p)),
            reverse=True,
        )
        if candidates:
            return candidates[0]
    except OSError:
        pass
    return FALLBACK_0407_SOURCE


DEFAULT_SOURCE = _resolve_default_source()

ALLOWED_EXT = {".xlsx", ".xlsm"}


class DataSourceError(Exception):
    """数据源校验/保存过程中的可读错误。"""


def get_current_path() -> str:
    """返回当前应读取的数据源文件绝对路径（含回退逻辑）。"""
    if os.path.exists(CURRENT_FILE):
        return CURRENT_FILE
    default_source = _resolve_default_source()
    if os.path.exists(default_source):
        return default_source
    return LEGACY_SOURCE


def _compute_sha256_short(path: str) -> str:
    """计算文件 SHA256 前 12 位并按 (path, mtime) 缓存。"""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return ""
    key = (path, mtime)
    if key in _hash_cache:
        return _hash_cache[key]
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        digest = h.hexdigest()[:12]
        _hash_cache[key] = digest
        return digest
    except OSError:
        return ""


def _read_meta() -> dict:
    if os.path.exists(META_FILE):
        try:
            with open(META_FILE, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _write_meta(meta: dict) -> None:
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="meta-", suffix=".json", dir=UPLOAD_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, META_FILE)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _backup_current_source() -> None:
    """上传新槽路表前备份当前文件和元信息，最多保留最近30份。"""
    if not os.path.exists(CURRENT_FILE):
        return

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    target_dir = os.path.join(BACKUP_DIR, f"datasource-{timestamp}")
    os.makedirs(target_dir, exist_ok=True)
    shutil.copy2(CURRENT_FILE, os.path.join(target_dir, "current_circuit_table.xlsx"))
    if os.path.exists(META_FILE):
        shutil.copy2(META_FILE, os.path.join(target_dir, "current_meta.json"))

    backups = sorted(
        (
            os.path.join(BACKUP_DIR, name)
            for name in os.listdir(BACKUP_DIR)
            if name.startswith("datasource-")
            and os.path.isdir(os.path.join(BACKUP_DIR, name))
        ),
        key=os.path.getmtime,
        reverse=True,
    )
    for old_dir in backups[30:]:
        shutil.rmtree(old_dir, ignore_errors=True)


def validate_workbook(path: str) -> None:
    """
    校验一个 Excel 文件是否可用作数据源。
    失败时抛出 DataSourceError，附带可读原因。
    """
    ext = os.path.splitext(path)[1].lower()
    if ext not in ALLOWED_EXT:
        raise DataSourceError(f"文件不是 Excel（仅支持 {'/'.join(sorted(ALLOWED_EXT))}）")

    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as e:
        raise DataSourceError(f"无法打开 Excel 文件：{e}")

    try:
        if TARGET_SHEET not in wb.sheetnames:
            raise DataSourceError(
                f"缺少必需的 sheet「{TARGET_SHEET}」。当前包含：{', '.join(wb.sheetnames)}"
            )
        ws = wb[TARGET_SHEET]
        if ws.max_row < 3 or ws.max_column < 91:
            raise DataSourceError("「金桥机房电路」表结构不符合预期（行/列数不足）")
    finally:
        wb.close()


def save_uploaded(tmp_path: str, original_name: str) -> dict:
    """
    校验并把上传的临时文件保存为当前数据源。
    返回最新的数据源元信息 dict。校验失败抛 DataSourceError。
    """
    validate_workbook(tmp_path)

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    _backup_current_source()
    fd, staged_path = tempfile.mkstemp(
        prefix="circuit-table-", suffix=".xlsx", dir=UPLOAD_DIR
    )
    os.close(fd)
    try:
        shutil.copyfile(tmp_path, staged_path)
        os.replace(staged_path, CURRENT_FILE)
    finally:
        if os.path.exists(staged_path):
            os.remove(staged_path)

    meta = {
        "original_name": original_name,
        "uploaded_at": datetime.now().isoformat(timespec="seconds"),
        "size_bytes": os.path.getsize(CURRENT_FILE),
        "sha256_short": _compute_sha256_short(CURRENT_FILE),
    }
    _write_meta(meta)
    return get_status()


def _compute_freshness(is_uploaded: bool, uploaded_at: str | None) -> tuple[int | None, str]:
    """
    计算槽路表上传距今天数与新鲜度等级：
      - unuploaded:   尚未上传正式槽路表
      - fresh:        <= 7 天
      - stale_warn:   8 ~ 14 天（标黄提醒）
      - stale_danger: > 14 天（标红强提醒）
    """
    if not is_uploaded or not uploaded_at:
        return None, "unuploaded"
    try:
        dt = datetime.fromisoformat(str(uploaded_at).replace(" ", "T"))
        days = max(0, (datetime.now() - dt).days)
    except ValueError:
        return None, "unuploaded"
    if days > 14:
        return days, "stale_danger"
    if days > 7:
        return days, "stale_warn"
    return days, "fresh"


def get_source_fingerprint() -> dict:
    """返回轻量级数据源版本信息，用于写入故障事件与锁定快照供事后溯源（R9）。"""
    path = get_current_path()
    is_uploaded = os.path.exists(CURRENT_FILE)
    meta = _read_meta() if is_uploaded else {}
    filename = (
        (meta.get("original_name") or os.path.basename(CURRENT_FILE))
        if is_uploaded
        else os.path.basename(path)
    )
    uploaded_at = meta.get("uploaded_at")
    age_days, freshness_level = _compute_freshness(is_uploaded, uploaded_at)
    sha256_short = meta.get("sha256_short") or _compute_sha256_short(path)
    return {
        "filename": filename,
        "is_uploaded": is_uploaded,
        "uploaded_at": uploaded_at,
        "age_days": age_days,
        "freshness_level": freshness_level,
        "sha256_short": sha256_short,
    }


def get_status() -> dict:
    """返回当前数据源状态、新鲜度、临时导通自检与青岛模糊写法自检，供前端展示。"""
    path = get_current_path()
    fp = get_source_fingerprint()

    try:
        display_path = (
            os.path.relpath(path, BASE_DIR)
            if os.path.commonpath([BASE_DIR, path]) == BASE_DIR
            else path
        )
    except ValueError:
        display_path = path

    status: dict = {
        "filename": fp["filename"],
        "is_uploaded": fp["is_uploaded"],
        "uploaded_at": fp["uploaded_at"],
        "age_days": fp["age_days"],
        "freshness_level": fp["freshness_level"],
        "sha256_short": fp["sha256_short"],
        "path": display_path,
        "readable": False,
        "circuit_count": None,
        "temp_reroute": None,
        "route_quality": None,
        "error": None,
    }

    try:
        from circuit_analyzer import (
            get_route_quality_report,
            get_temp_reroute_info,
            load_circuits,
        )
        circuits = load_circuits()
        temp_info = get_temp_reroute_info()
        quality = get_route_quality_report()
        status["readable"] = True
        status["circuit_count"] = len(circuits)
        status["temp_reroute"] = {
            "sheet_present": temp_info["sheet_present"],
            "applied_circuit_count": temp_info["applied_circuit_count"],
            "applied_row_count": temp_info["applied_row_count"],
            "external_transit_count": temp_info["external_transit_count"],
            "warning_count": temp_info["warning_count"],
            "warnings": temp_info["warnings"],
            "date_warning_count": temp_info.get("date_warning_count", 0),
            "date_warnings": temp_info.get("date_warnings", []),
        }
        status["route_quality"] = quality
    except FileNotFoundError:
        status["error"] = "找不到数据源文件"
    except KeyError:
        status["error"] = f"数据源缺少「{TARGET_SHEET}」sheet"
    except Exception as e:
        status["error"] = f"读取失败：{e}"

    return status
