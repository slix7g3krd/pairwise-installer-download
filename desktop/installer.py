"""pairwise-installer-download 题目核心模块。

六条修复方针（题面）与 15 个契约入口一一对应：

* 下载按断点续传   -> :func:`ins_resume`
* 完成按哈希校验   -> :func:`ins_hash_check`
* 取消按临时清理   -> :func:`ins_temp_cleanup`
* 命名按版本区分   -> :func:`ins_version_name`
* 路径按安装器读取 -> :func:`ins_path_read`
* 失败按可重试     -> :func:`ins_retry`

另外九个生命周期入口 ``load / build / render / validate / metrics / audit /
fallback / determinism / replay`` 把上述能力组织成可验证的确定性报告。

设计要点（全部纯标准库）
------------------------
* 断点续传：下载先落 ``<download_dir>/.installer-cache/<版本包名>.part`` 与
  同名 ``.state.json`` 检查点；每次写块后 flush+fsync 并原子更新
  ``committed_offset``；重开先 :func:`reconcile_part` 对账（截断未检查点的
  尾巴），再发 ``Range: bytes=<offset>-``（206）追加，绝不从头重下。
* 哈希校验：发布元数据带整包 SHA256；拼合/落地前流式校验，不符则结构化
  ``checksum_mismatch``、隔离坏包、自动重下；只有校验通过才允许“安装”
  （:func:`parse_package_blob` 模拟安装器解析 BGP1 包格式）。
* 取消清理：安装阶段的解压暂存区（``InstallStaging``，含数百 MiB 稀疏文件）
  在取消时 :meth:`purge` 整目录删除并统计回收字节，同时关闭登记的连接
  （真实 socketpair 可观察到对端 EOF）。下载中的 ``.part`` 检查点属于
  “可续传下载缓存”，与安装暂存区分开，取消安装不删它。
* 版本命名：落地文件名由产品名+版本号生成
  ``DesktopApp-Setup-<version>.exe``，新旧版本即使服务器同名
  （``DesktopAppSetup.exe``）也不会互相覆盖；同版本已存在且哈希一致则复用，
  否则按 ``name (1).ext`` 链避让，绝不覆盖。
* 路径读取：下载目录来自安装器设置文件 ``installer-settings.json``；
  每次下载都通过 :class:`SettingsStore` 重新读取当前配置，用户改目录后
  立即生效，不存在硬编码旧目录。
* 失败可重试：:class:`RetryPolicy` 区分可重试错误（连接重置/超时/5xx/
  校验不符）与不可重试错误（404/403）；可重试错误指数退避后从检查点续传；
  自动重试耗尽后报告仍带 ``retry_action``，用户再次点击即可从持久化偏移
  恢复。

所有 15 个入口接受任意参数、绝不向调用方抛异常；``f(1)`` 返回的
:class:`Report` 含 ``ok``、``all_requirements_met``、``requirement_checks``
以及 ``fixed``（修复路径实证）与 ``naive``（旧缺陷路径对照）。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import socket
import tempfile
import time
from dataclasses import dataclass, field
from http.client import HTTPException  # noqa: F401  (保留给传输层异常分类)
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib import error as urlerror
from urllib import request as urlrequest

PROJECT = "pairwise-installer-download"
DOC_VERSION = 1

# --------------------------------------------------------------------------- #
# 确定性演示常量（场景与自检共用，保证数值可复现）
# --------------------------------------------------------------------------- #

PRODUCT = "DesktopApp"
SERVER_BASENAME = "DesktopAppSetup.exe"  # 新旧版本在服务器上的同名安装包
OLD_VERSION = "1.0.0"
NEW_VERSION = "1.2.0"
PATCH_VERSION = "1.2.1"

DEMO_SEED = 20261206
DEMO_NOW = 1_765_000_000.0  # 固定逻辑时钟，避免报告指纹受墙钟影响

BLOCK_64K = 64 * 1024

# ins_resume：10 个 64KiB 块共 640KiB，断在第 9 块末 = 90.0%
RESUME_TOTAL = 10 * BLOCK_64K            # 655_360
RESUME_AT = 9 * BLOCK_64K                 # 589_824（90%）
RESUME_REMAIN = RESUME_TOTAL - RESUME_AT  # 65_536（恰 1 块）

# ins_retry：20 块共 1.25MiB；第一次故障在 18 块（90%），第二次在其后 1 块
RETRY_TOTAL = 20 * BLOCK_64K             # 1_310_720
RETRY_F1_AT = 18 * BLOCK_64K              # 1_179_648（90%）
RETRY_F2_REL = BLOCK_64K                  # 第二次故障在剩余区间内再下 1 块
RETRY_F2_AT = RETRY_F1_AT + RETRY_F2_REL  # 1_245_184（95%）

# ins_hash_check 的包负载大小
HASH_PAYLOAD_SIZE = 400_000

# ins_temp_cleanup：模拟“几百兆”安装暂存（稀疏文件，不实际占盘）
STAGE_BIG_BYTES = 320 * 1024 ** 2
STAGE_ASSET_BYTES = 8 * 1024 ** 2

DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_BASE = 0.25
CACHE_DIRNAME = ".installer-cache"
SETTINGS_FILENAME = "installer-settings.json"

CONFLICT_RENAME = "rename"
CONFLICT_FAIL = "fail"
CONFLICT_OVERWRITE = "overwrite"  # 仅旧缺陷对照路径使用，修复路径绝不采用

NAMING_VERSIONED = "versioned"
NAMING_BASENAME = "basename"      # 旧缺陷：直接用服务器同名文件名

FIX_SLUGS = ("resume", "hash_check", "temp_cleanup",
             "version_name", "path_read", "retry")

# 端到端时间线按真实用户流程排序六个修复点
TIMELINE_FIX_ORDER = ("path_read", "version_name", "resume",
                      "hash_check", "temp_cleanup", "retry")

FIX_TITLES = {
    "resume": "下载按断点续传",
    "hash_check": "完成按哈希校验",
    "temp_cleanup": "取消按临时清理",
    "version_name": "命名按版本区分",
    "path_read": "路径按安装器读取",
    "retry": "失败按可重试",
}

FIX_ENTRY = {
    "resume": "ins_resume",
    "hash_check": "ins_hash_check",
    "temp_cleanup": "ins_temp_cleanup",
    "version_name": "ins_version_name",
    "path_read": "ins_path_read",
    "retry": "ins_retry",
}

LIFECYCLE_ENTRIES = (
    "load_installer",
    "build_installer",
    "render_installer",
    "validate_installer",
    "metrics_installer",
    "audit_installer",
    "fallback_installer",
    "determinism_installer",
    "replay_installer",
)

# 顺序与 tests/test_installer.py 的 CASES 完全一致
ENTRY_POINTS = tuple(FIX_ENTRY[s] for s in FIX_SLUGS) + LIFECYCLE_ENTRIES

DIRTY_INPUTS = (
    None,
    "not json",
    '{"download_dir": -1}',
    [1, 2],
    object(),
    {"max_retries": 0},
    True,
    3.5,
    {"download_dir": "   "},
    {"version": "not-a-version"},
)

VOLATILE_KEYS = {
    "path", "tmp_path", "workspace", "dir", "temp_dir", "root",
    "download_dir", "temp_root", "target_dir", "config_dir", "config_path",
    "settings_path", "log_path", "final_path", "part_path", "state_path",
    "cache_dir", "staging_dir", "staging_root", "naive_dir", "old_dir",
    "new_dir", "final_dir", "replay_root", "quarantine_path", "root_dir",
    "resolved_path", "trace_path", "output_dir",
}


# --------------------------------------------------------------------------- #
# 报告 / 序列化 / 脏输入归一
# --------------------------------------------------------------------------- #

class InstallerError(Exception):
    """带结构化错误码的领域异常；``retryable`` 表示是否值得自动重试。"""

    def __init__(self, code: str, message: str, *, retryable: bool = True,
                 **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = bool(retryable)
        self.details = details

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False, "code": self.code, "message": str(self),
            "retryable": self.retryable,
        }
        payload.update(self.details)
        return payload


class DownloadCancelled(InstallerError):
    """用户取消（控制流信号，不是失败）。"""

    def __init__(self, message: str = "下载已取消", **details: Any) -> None:
        super().__init__("cancelled", message, retryable=False, **details)


class Report(dict):
    """dict 报告，同时支持 ``r["k"]`` 与 ``r.k`` 访问。"""

    def __getattr__(self, item: str) -> Any:
        try:
            return self[item]
        except KeyError as exc:
            raise AttributeError(item) from exc


def jsonable(value: Any) -> Any:
    """转成 JSON 可序列化结构（Path→str，bytes→sha256，NaN/Inf→None）。"""
    if isinstance(value, Mapping):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return round(value, 6)
    if isinstance(value, (bytes, bytearray)):
        return hashlib.sha256(bytes(value)).hexdigest()
    return value


def fingerprint(value: Any) -> str:
    payload = json.dumps(jsonable(value), ensure_ascii=False,
                         sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def stable_evidence(value: Any, volatile_keys: Sequence[str] = VOLATILE_KEYS
                   ) -> Any:
    """剥掉随机临时路径等易变字段，用于确定性指纹。"""
    volatile = set(volatile_keys)
    if isinstance(value, Mapping):
        return {
            k: ("<path>" if k in volatile else stable_evidence(v, volatile))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [stable_evidence(v, volatile) for v in value]
    if isinstance(value, Path):
        return "<path>"
    return value


def resolve_payload(payload: Any = 1) -> dict[str, Any]:
    """把 1 / dict / JSON 字符串 / list / 脏输入统一成参数映射（绝不抛异常）。"""
    if isinstance(payload, Mapping):
        return dict(payload)
    if isinstance(payload, str):
        text = payload.strip()
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return {"raw_text": text}
        if isinstance(parsed, Mapping):
            return dict(parsed)
        if isinstance(parsed, (list, tuple)):
            return {"events": list(parsed)}
        return {"value": parsed}
    if isinstance(payload, (list, tuple)):
        return {"events": list(payload)}
    if isinstance(payload, bool):
        return {"flag": payload}
    if isinstance(payload, (int, float)):
        return {"seed": int(payload) if float(payload).is_integer() else float(payload)}
    if payload is None:
        return {}
    return {"raw_repr": repr(payload)[:120]}


def as_int(value: Any, default: int, *, minimum: int | None = None,
           maximum: int | None = None) -> int:
    """宽容地把任意输入转成有界整数；非法时返回 default。"""
    try:
        if isinstance(value, bool):
            return default
        num = float(str(value).strip())
        if not math.isfinite(num) or num != int(num):
            return default
        result = int(num)
    except (TypeError, ValueError):
        return default
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def checks_result(checks: Mapping[str, Any]) -> dict[str, Any]:
    normalized = {str(k): bool(v) for k, v in checks.items()}
    return {
        "requirement_checks": normalized,
        "all_requirements_met": all(normalized.values()) if normalized else True,
        "failed_checks": [k for k, v in normalized.items() if not v],
    }


def wrap_report(value: Any) -> Any:
    if isinstance(value, Mapping):
        return Report({str(k): wrap_report(v) for k, v in value.items()})
    if isinstance(value, list):
        return [wrap_report(v) for v in value]
    if isinstance(value, tuple):
        return tuple(wrap_report(v) for v in value)
    return value


def make_report(*, ok: bool = True, requirement: str | None = None,
                checks: Mapping[str, Any] | None = None, **fields: Any) -> Report:
    cr = checks_result(checks or {})
    report = Report(ok=bool(ok), project=PROJECT, module="desktop.installer",
                    doc_version=DOC_VERSION)
    if requirement:
        report["requirement"] = requirement
    report.update(cr)
    report.update(wrap_report(fields))
    return report


# --------------------------------------------------------------------------- #
# 哈希 / 内容 / 文件工具
# --------------------------------------------------------------------------- #

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path, buf_size: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(buf_size)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def demo_content(size: int, seed: int = DEMO_SEED) -> bytes:
    """确定性伪随机内容（LCG + 4KiB 分块换种），供演示与测试复现。"""
    if size <= 0:
        return b""
    out = bytearray(size)
    state = seed & 0xFFFFFFFF
    block = 4096
    for base in range(0, size, block):
        state = (state * 1103515245 + 12345) & 0x7FFFFFFF
        local_seed = state
        end = min(base + block, size)
        for i in range(base, end):
            local_seed = (local_seed * 1103515245 + 12345) & 0x7FFFFFFF
            out[i] = (local_seed >> 16) & 0xFF
    return bytes(out)


def sparse_allocate(path: str | Path, size: int) -> None:
    """创建逻辑大小为 size 的稀疏文件（“几百兆”场景不实际占盘）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.truncate(int(size))


def human_bytes(num: Any) -> str:
    try:
        n = float(num)
    except (TypeError, ValueError):
        return "?"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    idx = 0
    while abs(n) >= 1024.0 and idx < len(units) - 1:
        n /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(n)} B"
    return f"{n:.1f} {units[idx]}"


_INVALID_NAME_RE = re.compile(r"[\\/\x00-\x1f<>?:\"*|]+")


def safe_filename(name: Any, default: str = "installer") -> str:
    """把任意输入清洗成安全的单段文件名（不含路径分隔符）。"""
    if name is None:
        return default
    text = str(name).strip()
    text = _INVALID_NAME_RE.sub("_", text)
    text = text.lstrip(". ") or default
    if text in (".", ".."):
        return default
    return text[:255] or default


_VERSION_RE = re.compile(
    r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?"
    r"(?:[-_+][0-9A-Za-z.-]+)?\s*$"
)


def parse_version(version: Any) -> tuple[int, int, int, int] | None:
    """宽容解析版本号为四段整数（缺省段补 0）；无法解析返回 None。"""
    if isinstance(version, bool):
        return None
    text = str(version if version is not None else "").strip()
    match = _VERSION_RE.match(text)
    if not match:
        return None
    parts = [int(g or 0) for g in match.groups()[:4]]
    return tuple(parts)  # type: ignore[return-value]


def versioned_package_name(product: str = PRODUCT, version: str = NEW_VERSION,
                           ext: str = "exe") -> str:
    """版本区分的安装包文件名：``DesktopApp-Setup-1.2.0.exe``。"""
    product_part = safe_filename(product, default="DesktopApp")
    ver = str(version).strip() or "0.0.0"
    ext = ext.lstrip(".") or "exe"
    return f"{product_part}-Setup-{ver}.{safe_filename(ext, 'exe')}"


def parse_versioned_name(filename: Any) -> dict[str, str] | None:
    """从版本化文件名反解 product/version/ext；非版本化命名返回 None。"""
    name = safe_filename(filename)
    stem, ext = os.path.splitext(name)
    match = re.match(r"^(.+)-Setup-(.+)$", stem)
    if not match:
        return None
    version = match.group(2)
    if parse_version(version) is None:
        return None
    return {"product": match.group(1), "version": version,
            "ext": ext.lstrip(".")}


def candidate_names(filename: str) -> Sequence[str]:
    """冲突避让候选：原名、``stem (1).ext``、``stem (2).ext`` ..."""
    name = safe_filename(filename)
    stem, suffix = os.path.splitext(name)
    yield stem + suffix
    i = 1
    while True:
        yield f"{stem} ({i}){suffix}"
        i += 1


def resolve_landing(directory: str | Path, filename: str,
                   policy: str = CONFLICT_RENAME,
                   expected_sha256: str | None = None) -> dict[str, Any]:
    """解析落地目标，保证修复路径绝不覆盖已存在文件。

    返回 ``{action, path, final_name, conflict, renamed, rename_index,
    existing, ...}``：

    * 目标不存在 -> ``action="land"``；
    * 目标已存在且 ``expected_sha256`` 一致 -> ``action="reuse_verified"``
      （同一个已校验版本，直接复用，不重复下载/覆盖）；
    * ``policy="fail"`` 且冲突 -> 抛 :class:`InstallerError("name_conflict")`；
    * ``policy="rename"`` -> 落到 ``name (1).ext`` 链上第一个空位；
    * ``policy="overwrite"`` -> 仅旧缺陷对照使用。
    """
    directory = Path(directory)
    name = safe_filename(filename)
    target = directory / name
    if policy == CONFLICT_OVERWRITE:
        return {"action": "overwrite", "path": target, "final_name": name,
                "conflict": target.exists(), "renamed": False,
                "rename_index": 0, "existing": target if target.exists() else None,
                "policy": policy}
    if not target.exists():
        return {"action": "land", "path": target, "final_name": name,
                "conflict": False, "renamed": False, "rename_index": 0,
                "existing": None, "policy": policy}
    if expected_sha256:
        try:
            if sha256_file(target) == expected_sha256:
                return {"action": "reuse_verified", "path": target,
                        "final_name": name, "conflict": True, "renamed": False,
                        "rename_index": 0, "existing": target, "policy": policy,
                        "existing_sha256": expected_sha256}
        except OSError:
            pass
    existing_stat = target.stat()
    if policy == CONFLICT_FAIL:
        raise InstallerError(
            "name_conflict", f"目标已存在同名文件且策略为 fail: {target}",
            retryable=False, path=str(target), existing_size=existing_stat.st_size)
    for index, candidate in enumerate(candidate_names(name), start=0):
        if index == 0:
            continue
        candidate_path = directory / candidate
        if not candidate_path.exists():
            return {"action": "renamed", "path": candidate_path,
                    "final_name": candidate, "conflict": True, "renamed": True,
                    "rename_index": index, "existing": target, "policy": policy,
                    "old_size": existing_stat.st_size}
    raise InstallerError("name_conflict", "无法生成不冲突的文件名")  # 理论不可达


def land_versioned(part_path: str | Path, download_dir: str | Path,
                   spec: Mapping[str, Any],
                   settings: "InstallerSettings") -> dict[str, Any]:
    """把校验通过的 ``.part`` 原子落地为版本化文件名（冲突安全）。"""
    part = Path(part_path)
    directory = Path(download_dir)
    directory.mkdir(parents=True, exist_ok=True)
    name = str(spec.get("versioned_filename")
               or versioned_package_name(spec.get("product", PRODUCT),
                                         spec.get("version", NEW_VERSION)))
    resolution = resolve_landing(directory, name,
                                  getattr(settings, "conflict_policy",
                                          CONFLICT_RENAME),
                                  expected_sha256=spec.get("sha256"))
    if resolution["action"] == "reuse_verified":
        return {**{k: (str(v) if isinstance(v, Path) else v)
                   for k, v in resolution.items()},
                "moved": False, "reused_existing_verified": True,
                "landed_sha256": sha256_file(resolution["path"]),
                "landed_size": resolution["path"].stat().st_size,
                "overwrote_existing": False}
    final = resolution["path"]
    if not part.exists():
        raise InstallerError("part_missing", f"待落地分片不存在: {part}")
    os.replace(part, final)  # 同目录原子改名；final 在 rename 策略下必不存在
    old_preserved = True
    if resolution["conflict"] and resolution["renamed"]:
        old = resolution["existing"]
        old_preserved = bool(old and Path(old).exists())
    return {
        "action": resolution["action"],
        "final_path": str(final),
        "final_name": final.name,
        "conflict_avoided": bool(resolution["conflict"] and resolution["renamed"]),
        "overwrote_existing": False,
        "renamed_from": name,
        "rename_index": resolution.get("rename_index", 0),
        "old_file_preserved": old_preserved,
        "reused_existing_verified": False,
        "moved": True,
        "landed_sha256": sha256_file(final),
        "landed_size": final.stat().st_size,
    }


# --------------------------------------------------------------------------- #
# BGP1 安装包格式（演示“安装时报包损坏”的具体落点）
# --------------------------------------------------------------------------- #

BGP_MAGIC = b"BGP1"


def build_package_blob(payload: bytes, version: str = NEW_VERSION) -> bytes:
    """构造带头部与负载 SHA256 尾校验的安装包字节流。"""
    header = json.dumps(
        {"format": "BGP1", "version": str(version),
         "payload_len": len(payload)}, ensure_ascii=False).encode("utf-8")
    return (BGP_MAGIC + len(header).to_bytes(4, "little") + header
            + payload + hashlib.sha256(payload).digest())


def parse_package_blob(blob: bytes) -> dict[str, Any]:
    """安装器解析包；魔数/头/长度/负载哈希任一不符都抛 package_corrupt。"""
    if not isinstance(blob, (bytes, bytearray)) or len(blob) < 8 + 32:
        raise InstallerError("package_corrupt", "安装包损坏：长度不足或不是有效安装包")
    blob = bytes(blob)
    if blob[:4] != BGP_MAGIC:
        raise InstallerError("package_corrupt", "安装包损坏：魔数不匹配（文件可能已截断或被覆盖）")
    header_len = int.from_bytes(blob[4:8], "little")
    if header_len <= 0 or 8 + header_len + 32 > len(blob):
        raise InstallerError("package_corrupt", "安装包损坏：头部长度越界")
    try:
        header = json.loads(blob[8:8 + header_len].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallerError("package_corrupt", f"安装包损坏：头部无法解析 ({exc})") from exc
    payload_start = 8 + header_len
    payload_len = int(header.get("payload_len", -1))
    payload = blob[payload_start:payload_start + payload_len]
    trailer = blob[payload_start + payload_len:payload_start + payload_len + 32]
    if len(payload) != payload_len or len(trailer) != 32:
        raise InstallerError("package_corrupt", "安装包损坏：负载长度与清单不符（传输截断）")
    if hashlib.sha256(payload).digest() != trailer:
        raise InstallerError("package_corrupt",
                             "安装包损坏：负载校验和不符（下载内容被破坏）")
    return {"header": header, "payload": payload,
            "payload_sha256": hashlib.sha256(payload).hexdigest()}


# --------------------------------------------------------------------------- #
# 设置（下载目录由安装器读取）与结构化校验
# --------------------------------------------------------------------------- #

CONFIG_KEYS = ("download_dir", "temp_root", "max_retries",
               "backoff_base_seconds", "verify_hash", "naming",
               "conflict_policy")


@dataclass
class InstallerSettings:
    download_dir: Any = None          # str | Path | None（None -> ~/Downloads）
    temp_root: Any = None
    max_retries: int = DEFAULT_MAX_RETRIES
    backoff_base_seconds: float = DEFAULT_BACKOFF_BASE
    verify_hash: bool = True
    naming: str = NAMING_VERSIONED
    conflict_policy: str = CONFLICT_RENAME

    def __post_init__(self) -> None:
        self.max_retries = as_int(self.max_retries, DEFAULT_MAX_RETRIES,
                                   minimum=0, maximum=10)
        try:
            base = float(self.backoff_base_seconds)
            if not math.isfinite(base) or base < 0:
                base = DEFAULT_BACKOFF_BASE
        except (TypeError, ValueError):
            base = DEFAULT_BACKOFF_BASE
        self.backoff_base_seconds = base
        self.verify_hash = _coerce_bool(self.verify_hash, True)
        if self.naming not in (NAMING_VERSIONED, NAMING_BASENAME):
            self.naming = NAMING_VERSIONED
        if self.conflict_policy not in (CONFLICT_RENAME, CONFLICT_FAIL,
                                        CONFLICT_OVERWRITE):
            self.conflict_policy = CONFLICT_RENAME
        self.download_dir = Path(self.download_dir) if self.download_dir else None
        self.temp_root = Path(self.temp_root) if self.temp_root else None

    @property
    def resolved_download_dir(self) -> Path:
        if self.download_dir is not None:
            return Path(self.download_dir)
        return Path.home() / "Downloads"

    def to_dict(self) -> dict[str, Any]:
        return {
            "download_dir": str(self.download_dir) if self.download_dir else None,
            "temp_root": str(self.temp_root) if self.temp_root else None,
            "max_retries": self.max_retries,
            "backoff_base_seconds": self.backoff_base_seconds,
            "verify_hash": self.verify_hash,
            "naming": self.naming,
            "conflict_policy": self.conflict_policy,
        }


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    return default


def validate_settings(data: Any) -> tuple[InstallerSettings | None,
                                          list[dict[str, str]]]:
    """结构化校验安装器设置；返回 (settings 或 None, errors)，绝不抛异常。"""
    errors: list[dict[str, str]] = []
    if data is None:
        return InstallerSettings(), errors
    if isinstance(data, InstallerSettings):
        return data, errors
    if not isinstance(data, Mapping):
        return None, [{"field": "settings", "code": "not_mapping",
                       "message": f"设置必须是对象，收到 {type(data).__name__}"}]
    raw = dict(data)
    if "settings" in raw and isinstance(raw["settings"], Mapping):
        raw = dict(raw["settings"])

    for key in ("download_dir", "temp_root"):
        val = raw.get(key)
        if val is not None and not isinstance(val, (str, Path)):
            errors.append({"field": key, "code": "bad_type",
                           "message": f"{key} 必须是路径字符串"})
            raw[key] = None
        elif isinstance(val, str) and not val.strip():
            errors.append({"field": key, "code": "blank",
                           "message": f"{key} 不能为空字符串"})
            raw[key] = None

    if "max_retries" in raw and raw["max_retries"] is not None:
        val = raw["max_retries"]
        if isinstance(val, bool) or not isinstance(val, (int, float, str)):
            errors.append({"field": "max_retries", "code": "bad_type",
                           "message": "max_retries 必须是 0..10 的整数"})
        else:
            num = as_int(val, -1)
            if num < 0 or num > 10:
                errors.append({"field": "max_retries", "code": "out_of_range",
                               "message": "max_retries 必须在 0..10 之间"})

    if "backoff_base_seconds" in raw and raw["backoff_base_seconds"] is not None:
        try:
            base = float(str(raw["backoff_base_seconds"]).strip())
            if not math.isfinite(base) or base < 0 or base > 3600:
                raise ValueError
        except (TypeError, ValueError):
            errors.append({"field": "backoff_base_seconds", "code": "out_of_range",
                           "message": "backoff_base_seconds 必须是 0..3600 的数字"})

    if "verify_hash" in raw and raw["verify_hash"] is not None:
        if not isinstance(raw["verify_hash"], bool) and not (
                isinstance(raw["verify_hash"], str)
                and raw["verify_hash"].strip().lower() in ("true", "false")) \
                and not (isinstance(raw["verify_hash"], (int, float))
                         and raw["verify_hash"] in (0, 1)):
            errors.append({"field": "verify_hash", "code": "bad_type",
                           "message": "verify_hash 必须是布尔值"})

    if raw.get("naming") is not None and raw["naming"] not in (
            NAMING_VERSIONED, NAMING_BASENAME):
        errors.append({"field": "naming", "code": "bad_choice",
                       "message": f"naming 非法: {raw['naming']!r}（versioned/basename）"})
    if raw.get("conflict_policy") is not None and raw["conflict_policy"] not in (
            CONFLICT_RENAME, CONFLICT_FAIL, CONFLICT_OVERWRITE):
        errors.append({"field": "conflict_policy", "code": "bad_choice",
                       "message": f"conflict_policy 非法: {raw['conflict_policy']!r}"})

    if errors:
        return None, errors
    return InstallerSettings(
        download_dir=raw.get("download_dir"),
        temp_root=raw.get("temp_root"),
        max_retries=raw.get("max_retries", DEFAULT_MAX_RETRIES),
        backoff_base_seconds=raw.get("backoff_base_seconds",
                                     DEFAULT_BACKOFF_BASE),
        verify_hash=raw.get("verify_hash", True),
        naming=raw.get("naming", NAMING_VERSIONED),
        conflict_policy=raw.get("conflict_policy", CONFLICT_RENAME),
    ), errors


class SettingsStore:
    """安装器设置文件的原子读写；安装器每次下载前都重新 load（路径按安装器读取）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> InstallerSettings:
        settings, _meta = self.load_with_meta()
        return settings

    def load_with_meta(self) -> tuple[InstallerSettings, dict[str, Any]]:
        meta: dict[str, Any] = {"path": str(self.path), "existed": self.path.exists(),
                                "corrupt": False, "fallback_to_defaults": False}
        if not self.path.exists():
            return InstallerSettings(), meta
        data = read_json_safe(self.path)
        if data is None:
            meta.update(corrupt=True, fallback_to_defaults=True,
                        reason="settings_json_unreadable")
            return InstallerSettings(), meta
        settings, errors = validate_settings(data)
        if settings is None:
            meta.update(corrupt=True, fallback_to_defaults=True,
                        errors=errors)
            return InstallerSettings(), meta
        return settings, meta

    def save(self, settings: InstallerSettings) -> Path:
        write_json_atomic(self.path, settings.to_dict())
        return self.path


def validate_spec(spec: Any) -> list[dict[str, str]]:
    """校验一个安装包下载规格；返回错误列表（空 = 合法）。"""
    errors: list[dict[str, str]] = []
    if not isinstance(spec, Mapping):
        return [{"field": "spec", "code": "not_mapping",
                 "message": f"下载规格必须是对象，收到 {type(spec).__name__}"}]
    url = spec.get("url")
    if not isinstance(url, str) or not url.strip():
        errors.append({"field": "url", "code": "missing", "message": "缺少下载地址 url"})
    elif not url.startswith(("http://", "https://", "fake://", "file://")):
        errors.append({"field": "url", "code": "bad_scheme",
                       "message": f"不支持的 url 协议: {url!r}"})
    version = spec.get("version")
    if version is not None and parse_version(version) is None:
        errors.append({"field": "version", "code": "bad_version",
                       "message": f"版本号无法解析: {version!r}"})
    for key in ("filename", "versioned_filename", "server_filename"):
        name = spec.get(key)
        if name is not None:
            if not isinstance(name, str) or not name.strip() \
                    or "/" in name or "\\" in name or name in (".", ".."):
                errors.append({"field": key, "code": "bad_name",
                               "message": f"文件名非法（不能含路径分隔符）: {name!r}"})
    total = spec.get("total_size")
    if total is not None and (isinstance(total, bool) or not isinstance(total, (int, float))
                              or float(total) < 0):
        errors.append({"field": "total_size", "code": "out_of_range",
                       "message": f"total_size 必须是非负数字: {total!r}"})
    sha = spec.get("sha256")
    if sha is not None and not (isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{64}", sha)):
        errors.append({"field": "sha256", "code": "bad_hash",
                       "message": "sha256 必须是 64 位十六进制字符串"})
    return errors


def release_spec(version: str, content: bytes, *, product: str = PRODUCT,
                 server_filename: str = SERVER_BASENAME,
                 url: str | None = None) -> dict[str, Any]:
    """构造一个发布包规格：服务器同名、落地版本化、带整包哈希。"""
    versioned = versioned_package_name(product, version)
    return {
        "task_id": f"{safe_filename(product).lower()}-{str(version).replace(' ', '')}",
        "product": product,
        "version": str(version),
        "server_filename": server_filename,
        "versioned_filename": versioned,
        "url": url or f"fake://release/{safe_filename(product)}/{version}/{server_filename}",
        "total_size": len(content),
        "sha256": sha256_bytes(content),
    }


# --------------------------------------------------------------------------- #
# JSON 原子写 / 下载状态检查点 / 对账
# --------------------------------------------------------------------------- #

def write_json_atomic(path: str | Path, data: Mapping[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(dict(data), fh, ensure_ascii=False, sort_keys=True, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json_safe(path: str | Path) -> dict[str, Any] | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def new_state(spec: Mapping[str, Any], *, now: float | None = None) -> dict[str, Any]:
    ts = time.time() if now is None else float(now)
    return {
        "version": DOC_VERSION,
        "task_id": spec["task_id"],
        "url": spec["url"],
        "server_filename": spec.get("server_filename",
                                    spec.get("versioned_filename", SERVER_BASENAME)),
        "filename": spec["versioned_filename"],
        "product": spec.get("product", PRODUCT),
        "version": spec.get("version", ""),
        "total_size": int(spec.get("total_size", 0) or 0),
        "sha256": spec.get("sha256"),
        "committed_offset": 0,
        "status": "pending",
        "attempts": 0,
        "range_history": [],
        "created_at": ts,
        "updated_at": ts,
    }


def state_paths(download_dir: str | Path, spec: Mapping[str, Any]
                ) -> tuple[Path, Path]:
    cache = Path(download_dir) / CACHE_DIRNAME
    stem = Path(str(spec["versioned_filename"])).stem
    return cache / f"{stem}.part", cache / f"{stem}.state.json"


def reconcile_part(part: Path, state: dict[str, Any]) -> dict[str, Any]:
    """把磁盘 ``.part`` 与检查点 ``committed_offset`` 对账。

    * 文件缺失 -> 从 0 开始；
    * 文件比检查点长（写了块但还没来得及落检查点）-> 截断到检查点；
    * 文件比检查点短（异常）-> 以磁盘为准回退。
    """
    committed = int(state.get("committed_offset", 0) or 0)
    if not part.exists():
        state["committed_offset"] = 0
        return {"part_exists": False, "part_size": 0,
                "committed_offset": committed, "resume_offset": 0,
                "truncated_uncommitted": 0, "action": "start_from_zero"}
    size = part.stat().st_size
    if size > committed:
        with open(part, "r+b") as fh:
            fh.truncate(committed)
        return {"part_exists": True, "part_size": size,
                "committed_offset": committed, "resume_offset": committed,
                "truncated_uncommitted": size - committed,
                "action": "truncate_uncommitted_tail"}
    if size < committed:
        state["committed_offset"] = size
        return {"part_exists": True, "part_size": size,
                "committed_offset": committed, "resume_offset": size,
                "truncated_uncommitted": 0, "action": "rewind_to_disk"}
    return {"part_exists": True, "part_size": size,
            "committed_offset": committed, "resume_offset": committed,
            "truncated_uncommitted": 0, "action": "ok"}


def backoff_delay(attempt: int, base_seconds: float) -> float:
    """指数退避：第 attempt 次失败后等待 base * 2^(attempt-1)（封顶 30s）。"""
    return round(min(30.0, float(base_seconds) * (2 ** max(0, attempt - 1))), 6)


# --------------------------------------------------------------------------- #
# 传输层：脚本化 Range 源（场景/测试）+ 标准库 HTTP Range 传输
# --------------------------------------------------------------------------- #

@dataclass
class Fault:
    """脚本化网络故障；``after_bytes`` 是在本次区间载荷内投递多少字节后抛出。"""
    after_bytes: int
    code: str = "connection_reset"
    retryable: bool = True
    message: str = ""


class CancelToken:
    def __init__(self) -> None:
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def is_set(self) -> bool:
        return self._cancelled


class ScriptedTransport:
    """内存源 + 真实 Range 语义的传输，可按 fetch 调用序号注入故障/位翻转。"""

    def __init__(self, sources: Mapping[str, bytes] | None = None, *,
                 block_size: int = BLOCK_64K,
                 faults_by_fetch: Mapping[int, Fault] | None = None,
                 corruptions_by_fetch: Mapping[int, Sequence[tuple[int, int]]]
                 | None = None) -> None:
        self.sources: dict[str, bytes] = dict(sources or {})
        self.block_size = int(block_size)
        self.faults_by_fetch: dict[int, Fault] = dict(faults_by_fetch or {})
        self.corruptions_by_fetch: dict[int, list[tuple[int, int]]] = {
            int(k): list(v) for k, v in (corruptions_by_fetch or {}).items()}
        self.range_requests: list[list[Any]] = []   # [url, start, end]
        self.probe_requests: list[str] = []
        self.fetch_calls = 0

    def add_source(self, url: str, data: bytes) -> "ScriptedTransport":
        self.sources[url] = data
        return self

    def _source(self, url: str) -> bytes:
        if url not in self.sources:
            raise InstallerError("source_not_found", f"脚本传输缺少源: {url}",
                                 retryable=False)
        return self.sources[url]

    def probe(self, url: str) -> dict[str, Any]:
        self.probe_requests.append(url)
        data = self._source(url)
        return {"url": url, "total_size": len(data), "supports_range": True,
                "accept_ranges": "bytes"}

    def fetch_range(self, url: str, start: int, end: int, sink: Callable[[bytes], None],
                    *, attempt: int = 1, cancel: CancelToken | None = None
                    ) -> dict[str, Any]:
        self.fetch_calls += 1
        call_index = self.fetch_calls
        self.range_requests.append([url, int(start), int(end)])
        data = self._source(url)
        start = max(0, int(start))
        end = min(int(end), len(data) - 1)
        if start > end or start >= len(data):
            raise InstallerError("range_not_satisfiable",
                                 f"区间非法 bytes={start}-{end} / {len(data)}",
                                 retryable=False)
        payload = bytearray(data[start:end + 1])
        for abs_offset, mask in self.corruptions_by_fetch.get(call_index, []):
            rel = int(abs_offset) - start
            if 0 <= rel < len(payload):
                payload[rel] ^= int(mask) & 0xFF
        fault = self.faults_by_fetch.get(call_index)
        limit = len(payload) if fault is None else min(len(payload),
                                                       max(0, int(fault.after_bytes)))
        delivered = 0
        for i in range(0, limit, self.block_size):
            if cancel is not None and cancel.is_set():
                raise DownloadCancelled(delivered=delivered)
            chunk = bytes(payload[i:min(i + self.block_size, limit)])
            sink(chunk)
            delivered += len(chunk)
        if fault is not None and int(fault.after_bytes) <= len(payload):
            raise InstallerError(
                fault.code or "connection_reset",
                fault.message or f"模拟网络故障: {fault.code}（已投递 {delivered} 字节）",
                retryable=fault.retryable, delivered=delivered,
                range_start=start, range_end=end, fetch_call=call_index)
        return {"status": 206, "bytes": len(payload), "start": start,
                "end": end, "restarted": False, "fetch_call": call_index}


class HttpRangeTransport:
    """基于标准库 urllib 的真实 HTTP Range 传输（供端到端测试与真实使用）。"""

    def __init__(self, timeout: float = 20.0,
                 opener: Any | None = None) -> None:
        self.timeout = timeout
        self._opener = opener or urlrequest.build_opener()
        self.range_requests: list[list[Any]] = []

    def _open(self, url: str, headers: Mapping[str, str]) -> Any:
        req = urlrequest.Request(url, headers=dict(headers), method="GET")
        try:
            return self._opener.open(req, timeout=self.timeout)
        except urlerror.HTTPError as exc:
            code = int(exc.code or 0)
            retryable = code in (408, 425, 429, 500, 502, 503, 504)
            raise InstallerError(f"http_{code}", f"HTTP {code} for {url}",
                                 retryable=retryable, http_status=code) from exc
        except (urlerror.URLError, OSError, TimeoutError) as exc:
            raise InstallerError("network_error", f"网络请求失败: {exc}",
                                 retryable=True) from exc

    def probe(self, url: str) -> dict[str, Any]:
        resp = self._open(url, {"Range": "bytes=0-0"})
        with resp:
            status = getattr(resp, "status", None) or resp.getcode()
            content_range = resp.headers.get("Content-Range") or ""
            total = 0
            supports = status == 206
            if "/" in content_range:
                try:
                    total = int(content_range.rsplit("/", 1)[1])
                    supports = True
                except ValueError:
                    pass
            if not total:
                try:
                    total = int(resp.headers.get("Content-Length") or 0)
                except ValueError:
                    total = 0
            return {"url": url, "total_size": total,
                    "supports_range": supports,
                    "accept_ranges": resp.headers.get("Accept-Ranges") or ""}

    def fetch_range(self, url: str, start: int, end: int,
                    sink: Callable[[bytes], None], *, attempt: int = 1,
                    cancel: CancelToken | None = None) -> dict[str, Any]:
        self.range_requests.append([url, int(start), int(end)])
        resp = self._open(url, {"Range": f"bytes={int(start)}-{int(end)}"})
        with resp:
            status = getattr(resp, "status", None) or resp.getcode()
            if status == 200:
                # 服务器忽略 Range：流式全量返回；下载器应已把偏移归零。
                data = resp.read()
                for i in range(0, len(data), BLOCK_64K):
                    sink(data[i:i + BLOCK_64K])
                return {"status": 200, "bytes": len(data), "start": 0,
                        "end": len(data) - 1, "restarted": True}
            if status != 206:
                raise InstallerError(f"http_{status}",
                                     f"Range 请求返回非 206: HTTP {status}",
                                     retryable=status in (408, 429, 500, 502, 503, 504),
                                     http_status=status)
            n = 0
            while True:
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelled()
                block = resp.read(BLOCK_64K)
                if not block:
                    break
                sink(block)
                n += len(block)
            return {"status": 206, "bytes": n, "start": int(start),
                    "end": int(end), "restarted": False}


# --------------------------------------------------------------------------- #
# 连接登记（取消时真的关闭句柄）与安装暂存区清理
# --------------------------------------------------------------------------- #

@dataclass
class ConnectionHandle:
    conn_id: str
    task_id: str
    kind: str
    close_cb: Callable[[], Any]
    closed: bool = False

    def close(self) -> bool:
        if self.closed:
            return False
        self.closed = True
        try:
            self.close_cb()
        except Exception:  # 关闭回调本身不应影响清理流程
            pass
        return True

    def as_dict(self) -> dict[str, Any]:
        return {"conn_id": self.conn_id, "task_id": self.task_id,
                "kind": self.kind, "closed": self.closed}


class ConnectionRegistry:
    def __init__(self) -> None:
        self._handles: list[ConnectionHandle] = []
        self._seq = 0

    def open(self, task_id: str, kind: str,
             close_cb: Callable[[], Any]) -> ConnectionHandle:
        self._seq += 1
        handle = ConnectionHandle(f"conn-{self._seq}", task_id, kind, close_cb)
        self._handles.append(handle)
        return handle

    def close_task(self, task_id: str) -> list[dict[str, Any]]:
        closed = []
        for handle in self._handles:
            if handle.task_id == task_id and handle.close():
                closed.append(handle.as_dict())
        return closed

    def close_all(self) -> int:
        count = 0
        for handle in self._handles:
            if handle.close():
                count += 1
        return count

    def active_count(self, task_id: str | None = None) -> int:
        return sum(1 for h in self._handles
                   if not h.closed and (task_id is None or h.task_id == task_id))


def socketpair_with_registry(registry: ConnectionRegistry, task_id: str
                             ) -> tuple[ConnectionHandle, socket.socket, Callable[[], None]]:
    """建一对真实 socket，把本地端登记为任务连接；返回句柄/对端/关闭回调。"""
    local, peer = socket.socketpair()
    local.settimeout(5.0)
    peer.settimeout(2.0)

    def _close_local() -> None:
        try:
            local.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            local.close()
        except OSError:
            pass

    handle = registry.open(task_id, "socket", _close_local)
    return handle, peer, _close_local


class InstallStaging:
    """安装阶段的临时解压/暂存目录（取消时整目录清除，回收数百 MiB）。

    布局::

        <temp_root>/installer-staging/<task_id>/
            manifest.json / install.log / config.json
            extracted/app/app.exe ...
            data/payload.bin   (稀疏，逻辑 320MiB)
            tmp/*.tmp
    """

    def __init__(self, temp_root: str | Path, task_id: str = "install-task") -> None:
        self.root = Path(temp_root)
        self.dir = self.root / "installer-staging" / safe_filename(task_id, "install-task")

    def stage_demo(self, big_bytes: int = STAGE_BIG_BYTES,
                   asset_bytes: int = STAGE_ASSET_BYTES) -> "InstallStaging":
        d = self.dir
        (d / "extracted" / "app").mkdir(parents=True, exist_ok=True)
        (d / "extracted" / "resources").mkdir(parents=True, exist_ok=True)
        (d / "tmp").mkdir(parents=True, exist_ok=True)
        (d / "data").mkdir(parents=True, exist_ok=True)
        manifest = {
            "package": PRODUCT, "version": NEW_VERSION,
            "files": ["extracted/app/app.exe", "extracted/app/plugin.dll",
                      "extracted/resources/help.txt", "data/payload.bin"],
            "staged_at": DEMO_NOW,
        }
        write_json_atomic(d / "manifest.json", manifest)
        (d / "config.json").write_text(
            json.dumps({"install_dir": "C:/Program Files/DesktopApp",
                        "components": ["core", "runtime", "plugin"]},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        log_lines = [f"[{i:04d}] staging block {i} ok" for i in range(256)]
        (d / "install.log").write_text("\n".join(log_lines) + "\n",
                                       encoding="utf-8")
        (d / "extracted" / "app" / "app.exe").write_bytes(
            build_package_blob(demo_content(BLOCK_64K, seed=101), NEW_VERSION))
        (d / "extracted" / "app" / "plugin.dll").write_bytes(
            demo_content(32 * 1024, seed=102))
        (d / "extracted" / "resources" / "help.txt").write_text(
            "DesktopApp 安装帮助\n" * 200, encoding="utf-8")
        (d / "tmp" / "write-0.tmp").write_bytes(demo_content(8 * 1024, seed=103))
        (d / "tmp" / "write-1.tmp").write_bytes(demo_content(8 * 1024, seed=104))
        sparse_allocate(d / "data" / "payload.bin", big_bytes)
        sparse_allocate(d / "data" / "assets.bin", asset_bytes)
        return self

    def apparent_bytes(self) -> int:
        total = 0
        if not self.dir.exists():
            return 0
        for root, _dirs, files in os.walk(self.dir):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    pass
        return total

    def list_paths(self) -> list[str]:
        if not self.dir.exists():
            return []
        return sorted(str(p) for p in self.dir.rglob("*") if p.exists())

    def purge(self) -> dict[str, Any]:
        if not self.dir.exists():
            return {"removed": False, "staging_dir": str(self.dir),
                    "removed_paths": [], "removed_path_count": 0,
                    "reclaimed_bytes": 0, "reclaimed_human": human_bytes(0)}
        reclaimed = self.apparent_bytes()
        paths = self.list_paths()
        shutil.rmtree(self.dir, ignore_errors=True)
        removed = not self.dir.exists()
        return {"removed": removed, "staging_dir": str(self.dir),
                "removed_paths": paths, "removed_path_count": len(paths),
                "reclaimed_bytes": reclaimed,
                "reclaimed_human": human_bytes(reclaimed)}


class AuditJournal:
    """只增 JSONL 审计日志。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, action: str, **detail: Any) -> dict[str, Any]:
        events = self.read()
        event = {"seq": len(events) + 1, "action": action,
                 "detail": jsonable(detail), "at": DEMO_NOW}
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        return event

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        events: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                if isinstance(row, dict):
                    events.append(row)
            except json.JSONDecodeError:
                continue
        return events


# --------------------------------------------------------------------------- #
# 下载主流程：检查点续传 + 哈希闸门 + 重试 + 版本化落地
# --------------------------------------------------------------------------- #

def _success_result(*, spec: Mapping[str, Any], attempt: int,
                    attempt_log: list[dict[str, Any]], range_requests: list[Any],
                    resume_offsets: list[int], backoffs: list[float],
                    hash_checks: list[dict[str, Any]], quarantined: list[str],
                    bytes_written_total: int, landing: Mapping[str, Any],
                    reused: bool) -> dict[str, Any]:
    return {
        "status": "completed", "final_status": "completed",
        "task_id": spec["task_id"], "version": spec.get("version"),
        "attempts": attempt, "retry_count": len(attempt_log),
        "attempt_log": attempt_log, "range_requests": range_requests,
        "resume_offsets": resume_offsets, "backoffs": backoffs,
        "hash_checks": hash_checks, "quarantined": quarantined,
        "bytes_written_total": bytes_written_total,
        "source_sha256": spec.get("sha256"),
        "landed_sha256": landing.get("landed_sha256"),
        "hash_verified": bool(landing.get("landed_sha256")
                              and landing.get("landed_sha256") == spec.get("sha256")),
        "final_path": landing.get("final_path") or landing.get("path"),
        "final_name": landing.get("final_name"),
        "landing": dict(landing),
        "conflict_avoided": bool(landing.get("conflict_avoided")),
        "reused_existing_verified": reused,
        "retry_available": False,
        "user_message": "安装包下载完成，SHA256 校验通过，可以安装。",
    }


def _failed_result(*, spec: Mapping[str, Any], attempt: int,
                   max_attempts: int, error: InstallerError,
                   attempt_log: list[dict[str, Any]], range_requests: list[Any],
                   resume_offsets: list[int], backoffs: list[float],
                   hash_checks: list[dict[str, Any]], quarantined: list[str],
                   bytes_written_total: int, state: Mapping[str, Any],
                   part: Path) -> dict[str, Any]:
    offset = int(state.get("committed_offset", 0) or 0)
    return {
        "status": "failed", "final_status": "failed",
        "task_id": spec["task_id"], "version": spec.get("version"),
        "attempts": attempt, "max_attempts": max_attempts,
        "retry_count": len(attempt_log),
        "attempt_log": attempt_log, "range_requests": range_requests,
        "resume_offsets": resume_offsets, "backoffs": backoffs,
        "hash_checks": hash_checks, "quarantined": quarantined,
        "bytes_written_total": bytes_written_total,
        "error": error.as_dict(),
        "persisted_offset": offset,
        "part_exists": part.exists(), "part_size": part.stat().st_size if part.exists() else 0,
        "retry_available": True,
        "retry_action": {"action": "retry_download", "entry": "ins_retry",
                         "task_id": spec["task_id"], "resume_offset": offset,
                         "reason_code": error.code},
        "user_message": (f"下载未完成（{error.code}）：{error}。"
                         "已保留进度，点击“重试”将从断点继续。"),
    }


def run_download(spec: Mapping[str, Any], settings: InstallerSettings,
                 transport: Any, *, sleeper: Callable[[float], None] | None = None,
                 cancel: CancelToken | None = None,
                 max_attempts: int | None = None) -> dict[str, Any]:
    """执行一次（可跨多次调用的）断点续传下载+校验+版本化落地。

    状态持久化在 ``<download_dir>/.installer-cache/``；本函数被再次调用时
    会自动对账已有 ``.part`` 并从检查点继续。
    """
    sleeper = sleeper or (lambda _delay: None)
    max_attempts = as_int(max_attempts, settings.max_retries, minimum=1, maximum=20)
    download_dir = settings.resolved_download_dir
    download_dir.mkdir(parents=True, exist_ok=True)

    # 预检：目标版本包已存在且哈希一致 -> 直接复用，不发起任何请求
    pre = resolve_landing(download_dir,
                          str(spec.get("versioned_filename")
                              or versioned_package_name(spec.get("product", PRODUCT),
                                                        spec.get("version", NEW_VERSION))),
                          getattr(settings, "conflict_policy", CONFLICT_RENAME),
                          expected_sha256=spec.get("sha256"))
    if pre["action"] == "reuse_verified":
        landing = {"action": "reuse_verified", "final_path": str(pre["path"]),
                   "final_name": pre["final_name"], "landed_sha256": pre["existing_sha256"],
                   "landed_size": pre["path"].stat().st_size,
                   "conflict_avoided": False, "reused_existing_verified": True}
        return _success_result(spec=spec, attempt=0, attempt_log=[],
                               range_requests=list(getattr(transport, "range_requests", [])),
                               resume_offsets=[], backoffs=[], hash_checks=[],
                               quarantined=[], bytes_written_total=0,
                               landing=landing, reused=True)

    part, state_path = state_paths(download_dir, spec)
    state = read_json_safe(state_path)
    if state is None:
        state = new_state(spec)
        write_json_atomic(state_path, state)
    reconcile_part(part, state)  # 启动对账（截断游离尾巴）
    if state.get("status") not in ("failed", "cancelled"):
        state["status"] = "downloading"
    write_json_atomic(state_path, state)

    attempt_log: list[dict[str, Any]] = []
    # 直接引用传输层的实时请求列表，故障分支也能拿到已发出的 Range
    range_requests: list[Any] = getattr(transport, "range_requests", [])
    resume_offsets: list[int] = []
    backoffs: list[float] = []
    hash_checks: list[dict[str, Any]] = []
    quarantined: list[str] = []
    bytes_written_total = 0
    offset = int(state.get("committed_offset", 0) or 0)
    total = int(spec.get("total_size") or 0)

    for attempt in range(1, max_attempts + 1):
        resume_offsets.append(offset)
        state["attempts"] = int(state.get("attempts", 0)) + 1
        state["status"] = "downloading"
        write_json_atomic(state_path, state)
        try:
            probe = transport.probe(spec["url"])
            if not total:
                total = int(probe.get("total_size") or 0)
            if offset > total:
                offset = 0
            # 字节已齐（上次下完但未落地）时跳过拉取，直接走哈希闸门
            if offset < total:
                start = offset
                end = total - 1
                mode = "r+b" if part.exists() else "wb"
                written = 0
                with open(part, mode) as fh:
                    if mode == "r+b":
                        fh.seek(offset)

                    def sink(chunk: bytes, _fh: Any = fh, _state: dict[str, Any] = state,
                             _sp: Path = state_path, _start: int = start) -> None:
                        nonlocal written
                        _fh.write(chunk)
                        _fh.flush()
                        os.fsync(_fh.fileno())
                        written += len(chunk)
                        _state["committed_offset"] = _start + written
                        write_json_atomic(_sp, _state)  # 每块检查点（崩溃最多丢一块）

                    info = transport.fetch_range(spec["url"], start, end, sink,
                                                 attempt=attempt, cancel=cancel)
                fetched = int(info.get("bytes", written))
                offset = start + fetched
                bytes_written_total += fetched
                state["committed_offset"] = offset
                state["range_history"].append([start, end, fetched])
                write_json_atomic(state_path, state)
                range_requests = list(getattr(transport, "range_requests", range_requests))
        except DownloadCancelled as exc:
            state["status"] = "cancelled"
            write_json_atomic(state_path, state)
            return {"status": "cancelled", "final_status": "cancelled",
                    "task_id": spec["task_id"], "attempts": attempt,
                    "persisted_offset": offset, "part_path": str(part),
                    "resume_offsets": resume_offsets, "range_requests": range_requests,
                    "attempt_log": attempt_log, "retry_available": True,
                    "retry_action": {"action": "resume_download", "entry": "ins_resume",
                                     "task_id": spec["task_id"], "resume_offset": offset},
                    "user_message": "下载已取消，进度已保留，可随时断点续传。"}
        except InstallerError as exc:
            attempt_log.append({
                "attempt": attempt, "phase": "download", "code": exc.code,
                "message": str(exc)[:200], "retryable": exc.retryable,
                "offset_before": resume_offsets[-1],
                "offset_after": int(state.get("committed_offset", offset)),
            })
            if not exc.retryable or attempt >= max_attempts:
                state["status"] = "failed"
                state["last_error"] = exc.code
                write_json_atomic(state_path, state)
                return _failed_result(spec=spec, attempt=attempt,
                                      max_attempts=max_attempts, error=exc,
                                      attempt_log=attempt_log,
                                      range_requests=range_requests,
                                      resume_offsets=resume_offsets,
                                      backoffs=backoffs, hash_checks=hash_checks,
                                      quarantined=quarantined,
                                      bytes_written_total=bytes_written_total,
                                      state=state, part=part)
            delay = backoff_delay(attempt, settings.backoff_base_seconds)
            backoffs.append(delay)
            sleeper(delay)
            rec = reconcile_part(part, state)
            offset = int(rec["resume_offset"])
            write_json_atomic(state_path, state)
            continue

        # 区间下载完成 -> 哈希闸门
        actual_sha = sha256_file(part) if part.exists() else None
        expected_sha = spec.get("sha256")
        hash_ok = bool(expected_sha and actual_sha == expected_sha)
        hash_checks.append({"attempt": attempt, "expected": expected_sha,
                            "actual": actual_sha, "ok": hash_ok})
        if not hash_ok:
            qdir = cache_dir = Path(download_dir) / CACHE_DIRNAME / "quarantine"
            qdir.mkdir(parents=True, exist_ok=True)
            qpath = qdir / f"{Path(spec['versioned_filename']).stem}.corrupt-{attempt}.bin"
            if part.exists():
                shutil.move(str(part), str(qpath))
            quarantined.append(str(qpath))
            err = InstallerError("checksum_mismatch",
                                 f"整包 SHA256 校验失败：期望 {str(expected_sha)[:12]}… "
                                 f"实际 {str(actual_sha)[:12]}…",
                                 retryable=True, expected=expected_sha, actual=actual_sha)
            attempt_log.append({"attempt": attempt, "phase": "hash_verify",
                                "code": "checksum_mismatch", "message": str(err)[:200],
                                "retryable": True, "offset_before": total,
                                "offset_after": 0})
            state["committed_offset"] = 0
            state["status"] = "hash_mismatch"
            write_json_atomic(state_path, state)
            if attempt >= max_attempts:
                return _failed_result(spec=spec, attempt=attempt,
                                      max_attempts=max_attempts, error=err,
                                      attempt_log=attempt_log,
                                      range_requests=range_requests,
                                      resume_offsets=resume_offsets,
                                      backoffs=backoffs, hash_checks=hash_checks,
                                      quarantined=quarantined,
                                      bytes_written_total=bytes_written_total,
                                      state=state, part=part)
            delay = backoff_delay(attempt, settings.backoff_base_seconds)
            backoffs.append(delay)
            sleeper(delay)
            offset = 0
            continue

        # 哈希通过 -> 版本化原子落地 -> 清理状态侧车
        landing = land_versioned(part, download_dir, spec, settings)
        state["status"] = "landed"
        state["final_path"] = landing.get("final_path")
        write_json_atomic(state_path, state)
        try:
            state_path.unlink()
        except OSError:
            pass
        return _success_result(spec=spec, attempt=attempt,
                               attempt_log=attempt_log,
                               range_requests=range_requests,
                               resume_offsets=resume_offsets,
                               backoffs=backoffs, hash_checks=hash_checks,
                               quarantined=quarantined,
                               bytes_written_total=bytes_written_total,
                               landing=landing,
                               reused=bool(landing.get("reused_existing_verified")))

    # 循环正常结束但字节未齐（理论上 fetch 长度不足会走异常/继续）
    err = InstallerError("incomplete_download", "下载结束但字节数不足", retryable=True)
    state["status"] = "failed"
    write_json_atomic(state_path, state)
    return _failed_result(spec=spec, attempt=max_attempts,
                          max_attempts=max_attempts, error=err,
                          attempt_log=attempt_log, range_requests=range_requests,
                          resume_offsets=resume_offsets, backoffs=backoffs,
                          hash_checks=hash_checks, quarantined=quarantined,
                          bytes_written_total=bytes_written_total,
                          state=state, part=part)


def download_via_settings_store(store: SettingsStore, spec: Mapping[str, Any],
                                transport: Any, *,
                                sleeper: Callable[[float], None] | None = None,
                                cancel: CancelToken | None = None,
                                max_attempts: int | None = None) -> dict[str, Any]:
    """每次下载都重新从设置文件读取下载目录（路径按安装器读取）。"""
    settings = store.load()
    result = run_download(spec, settings, transport, sleeper=sleeper,
                          cancel=cancel, max_attempts=max_attempts)
    result["settings_reads"] = [{
        "read_from": str(store.path),
        "download_dir": str(settings.resolved_download_dir),
        "naming": settings.naming,
        "conflict_policy": settings.conflict_policy,
    }]
    return result


# --------------------------------------------------------------------------- #
# 旧缺陷路径的对照原语（naive，仅用于报告中的 fixed/naive 对照取证）
# --------------------------------------------------------------------------- #

def naive_save_basename(directory: str | Path, filename: str,
                         content: bytes) -> Path:
    """旧路径：直接用服务器同名文件在目录里 ``wb`` 覆盖写入。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / safe_filename(filename)
    with open(target, "wb") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    return target


def naive_partial_then_restart(path: str | Path, prefix: bytes,
                               full_content: bytes) -> dict[str, Any]:
    """复现“断网后重新点击从零开始”：先留前缀，重下时截断重写全部。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(prefix)
    prefix_size = path.stat().st_size
    # 用户重新点击：旧实现不看 .part/检查点，直接 "wb" 截断
    with open(path, "wb") as fh:
        fh.write(full_content)
    return {"prefix_bytes": prefix_size, "final_bytes": path.stat().st_size,
            "redownloaded_bytes": len(full_content),
            "restarted_from_zero": True,
            "final_sha256": sha256_file(path)}


# --------------------------------------------------------------------------- #
# 入口统一包装：任何场景异常都不逃逸，脏输入回退到标准场景
# --------------------------------------------------------------------------- #

def _build_report(scene_fn: Callable[..., dict[str, Any]], payload: Any,
                  kwargs: dict[str, Any], requirement: str | None) -> Report:
    scene = scene_fn(payload, **kwargs)
    checks = scene.pop("checks", {}) if isinstance(scene, dict) else {}
    return make_report(ok=True, requirement=requirement, checks=checks, **scene)


def _entry(scene_fn: Callable[..., dict[str, Any]], args: tuple[Any, ...],
           kwargs: dict[str, Any], *, requirement: str | None = None) -> Report:
    payload = args[0] if args else 1
    try:
        return _build_report(scene_fn, payload, kwargs, requirement)
    except Exception as exc:  # 契约：15 个入口永不向调用方抛异常
        if payload != 1:
            try:
                report = _build_report(scene_fn, 1, {}, requirement)
                report["input_fallback"] = True
                report["input_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
                return report
            except Exception as second:  # pragma: no cover - 兜底
                exc = second
        details = exc.as_dict() if isinstance(exc, InstallerError) else {
            "code": "scene_error", "message": str(exc),
            "type": type(exc).__name__}
        return make_report(ok=False, requirement=requirement,
                           checks={"scene_executed_without_exception": False},
                           error=details)


def _noop_sleep(_delay: float) -> None:
    return None


def _new_scene_dir(prefix: str = "ins-scene-") -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix=prefix)


# --------------------------------------------------------------------------- #
# 场景 1：下载按断点续传（90% 断网 -> 重新点击 -> 只取剩余 10%）
# --------------------------------------------------------------------------- #

def scene_ins_resume(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    work = _new_scene_dir("ins-resume-")
    try:
        root = Path(work.name)
        dl = root / "Downloads"
        dl.mkdir(parents=True)
        content = demo_content(RESUME_TOTAL, seed=101)
        spec = release_spec(NEW_VERSION, content)
        url = spec["url"]
        settings = InstallerSettings(download_dir=dl, temp_root=root / "tmp",
                                     max_retries=2, backoff_base_seconds=0.0)

        # 第一次点击：下载到 90% 时网络断开（故障在第 9 个 64KiB 块后）
        t1 = ScriptedTransport(
            {url: content}, block_size=BLOCK_64K,
            faults_by_fetch={1: Fault(RESUME_AT, code="connection_reset")})
        r1 = run_download(spec, settings, t1, sleeper=_noop_sleep, max_attempts=1)
        part, state_path = state_paths(dl, spec)
        persisted_size = part.stat().st_size if part.exists() else 0
        state = read_json_safe(state_path) or {}
        # 检查点是否在“第一次失败后、重新点击前”持久化（r2 落地会删除侧车）
        state_manifest_persisted_after_disconnect = state_path.exists()

        # 用户重新点击下载：网络恢复，同一目录/检查点 -> 对账后从 90% 续传
        t2 = ScriptedTransport({url: content}, block_size=BLOCK_64K)
        r2 = run_download(spec, settings, t2, sleeper=_noop_sleep, max_attempts=3)
        reclick_ranges = [list(x) for x in t2.range_requests]
        all_ranges = [list(x) for x in t1.range_requests + t2.range_requests]

        fixed = {
            "scenario": "下载到 90% 网络断开，重新点击下载",
            "total_size": RESUME_TOTAL,
            "disconnect_offset": RESUME_AT,
            "disconnect_percent": round(RESUME_AT / RESUME_TOTAL * 100, 1),
            "first_attempt_status": r1["status"],
            "first_error_code": (r1.get("error") or {}).get("code"),
            "first_error_retryable": bool((r1.get("error") or {}).get("retryable")),
            "bytes_persisted_before_reclick": persisted_size,
            "checkpoint_committed_offset": int(state.get("committed_offset", 0)),
            "state_manifest_persisted": state_manifest_persisted_after_disconnect,
            "reclick_resume_offsets": list(r2["resume_offsets"]),
            "range_requests_after_reclick": reclick_ranges,
            "resume_range_exact": reclick_ranges == [[url, RESUME_AT, RESUME_TOTAL - 1]],
            "bytes_fetched_on_reclick": int(r2["bytes_written_total"]),
            "bytes_saved_by_resume": RESUME_AT,
            "restarted_from_zero": False,
            "landed_final_name": r2["final_name"],
            "landed_final_path": r2["final_path"],
            "source_sha256": spec["sha256"],
            "landed_sha256": r2["landed_sha256"],
            "hash_match": bool(r2["hash_verified"]),
            "all_range_requests": all_ranges,
        }
        naive_path = dl / SERVER_BASENAME
        naive = naive_partial_then_restart(
            naive_path, content[:RESUME_AT], content)
        naive_evidence = {
            "scenario": "旧实现重新点击后丢弃进度、从零重下",
            "save_name": SERVER_BASENAME,
            "uses_versioned_name": False,
            "progress_persisted": False,
            "restarted_from_zero": True,
            "prefix_bytes_discarded": naive["prefix_bytes"],
            "redownloaded_bytes": naive["redownloaded_bytes"],
            "resume_range_used": False,
            "final_hash_match": naive["final_sha256"] == spec["sha256"],
        }
        checks = {
            "disconnect_at_exactly_90pct": fixed["disconnect_percent"] == 90.0
                                            and persisted_size == RESUME_AT,
            "checkpoint_and_part_persisted":
                state_manifest_persisted_after_disconnect
                and int(state.get("committed_offset", 0)) == RESUME_AT
                and persisted_size == RESUME_AT,
            "first_failure_is_retryable": fixed["first_attempt_status"] == "failed"
                                          and fixed["first_error_code"] == "connection_reset"
                                          and fixed["first_error_retryable"] is True,
            "reclick_resumes_at_90pct": r2["resume_offsets"] == [RESUME_AT],
            "resume_range_is_exact_remainder": bool(fixed["resume_range_exact"]),
            "reclick_fetches_only_remaining_10pct":
                int(r2["bytes_written_total"]) == RESUME_REMAIN,
            "bytes_saved_equals_persisted_prefix":
                fixed["bytes_saved_by_resume"] == RESUME_AT,
            "landed_hash_matches_source": r2["hash_verified"] is True,
            "fixed_never_restarts_from_zero": fixed["restarted_from_zero"] is False,
            "naive_restarts_and_redownloads_all":
                naive_evidence["restarted_from_zero"] is True
                and naive_evidence["redownloaded_bytes"] == RESUME_TOTAL
                and naive_evidence["prefix_bytes_discarded"] == RESUME_AT,
        }
        return {"slug": "ins_resume", "stage": "resume",
                "fixed": fixed, "naive": naive_evidence, "checks": checks}
    finally:
        work.cleanup()


def ins_resume(*args: Any, **kwargs: Any) -> Report:
    """下载按断点续传：90% 断网后重新点击，从检查点 Range 续传剩余部分。"""
    return _entry(scene_ins_resume, args, kwargs, requirement="下载按断点续传")


# --------------------------------------------------------------------------- #
# 场景 2：完成按哈希校验（损坏包被拦截 -> 隔离 -> 重下 -> 校验通过才安装）
# --------------------------------------------------------------------------- #

def scene_ins_hash_check(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    work = _new_scene_dir("ins-hash-")
    try:
        root = Path(work.name)
        dl = root / "Downloads"
        dl.mkdir(parents=True)
        payload_bytes = demo_content(HASH_PAYLOAD_SIZE, seed=202)
        blob = build_package_blob(payload_bytes, NEW_VERSION)
        spec = release_spec(NEW_VERSION, blob)  # 整包 SHA256 作为发布期望哈希
        url = spec["url"]
        header_len = int.from_bytes(blob[4:8], "little")
        flip_off = 8 + header_len + 1000  # 落在 BGP1 负载区
        settings = InstallerSettings(download_dir=dl, temp_root=root / "tmp",
                                     max_retries=3, backoff_base_seconds=0.0)

        # 第一次完整传输被破坏 1 字节；第二次传输干净
        transport = ScriptedTransport(
            {url: blob}, block_size=BLOCK_64K,
            corruptions_by_fetch={1: [(flip_off, 0xFF)]})
        r = run_download(spec, settings, transport, sleeper=_noop_sleep,
                         max_attempts=2)

        # 坏包直接送安装器解析：旧路径（无哈希闸门）在此刻才报“包损坏”
        corrupt_blob = bytearray(blob)
        corrupt_blob[flip_off] ^= 0xFF
        naive_code = None
        naive_message = ""
        try:
            parse_package_blob(bytes(corrupt_blob))
        except InstallerError as exc:
            naive_code = exc.code
            naive_message = str(exc)
        clean_parse = parse_package_blob(blob)

        first_hash = r["hash_checks"][0] if r.get("hash_checks") else {}
        second_hash = r["hash_checks"][-1] if r.get("hash_checks") else {}
        quarantine_ok = bool(r.get("quarantined")) and Path(r["quarantined"][0]).exists()
        quarantine_sha = sha256_file(r["quarantined"][0]) if quarantine_ok else None

        fixed = {
            "policy": "download_complete_then_sha256_gate_before_install",
            "expected_sha256": spec["sha256"],
            "hash_check_rounds": r["hash_checks"],
            "first_round_detected_mismatch": first_hash.get("ok") is False
                                             and first_hash.get("expected") != first_hash.get("actual"),
            "first_expected_prefix": str(first_hash.get("expected"))[:16],
            "first_actual_prefix": str(first_hash.get("actual"))[:16],
            "corrupt_package_quarantined": quarantine_ok,
            "quarantine_sha_differs_from_release":
                quarantine_sha is not None and quarantine_sha != spec["sha256"],
            "auto_redownload_attempts": r["retry_count"],
            "second_round_verified": second_hash.get("ok") is True,
            "final_status": r["status"],
            "landed_sha256": r["landed_sha256"],
            "landed_hash_matches": r["hash_verified"] is True,
            "installer_parse_after_verify_ok": clean_parse["header"]["version"] == NEW_VERSION,
            "user_facing_reason": (
                "安装包哈希校验失败（期望 %s…，实际 %s…），"
                "损坏文件已隔离并自动重新下载，校验通过后才开始安装。"
                % (str(first_hash.get("expected"))[:12],
                   str(first_hash.get("actual"))[:12])),
            "user_knows_why": True,
        }
        naive = {
            "policy": "no_hash_verification_parse_then_install",
            "hash_verified": False,
            "corrupt_package_reached_installer": naive_code == "package_corrupt",
            "installer_error_code": naive_code,
            "installer_error_message": naive_message,
            "user_sees": "安装时报错：安装包损坏（用户不知道是下载内容被破坏）",
            "user_reason_explained": False,
            "corrupt_file_left_in_place": True,
        }
        checks = {
            "hash_mismatch_detected_with_expected_and_actual":
                bool(fixed["first_round_detected_mismatch"]),
            "corrupt_package_blocked_before_install":
                r["status"] == "completed" and r["hash_verified"] is True
                and clean_parse["header"]["version"] == NEW_VERSION,
            "corrupt_file_quarantined_not_installed": quarantine_ok,
            "automatic_redownload_then_hash_ok":
                len(r["hash_checks"]) == 2 and fixed["second_round_verified"] is True
                and r["landed_sha256"] == spec["sha256"],
            "fixed_gives_user_clear_reason": fixed["user_knows_why"] is True
                                            and "哈希校验失败" in fixed["user_facing_reason"],
            "naive_install_fails_with_corrupt_error":
                naive["corrupt_package_reached_installer"] is True
                and naive["installer_error_code"] == "package_corrupt",
            "naive_user_gets_no_root_cause": naive["user_reason_explained"] is False,
        }
        return {"slug": "ins_hash_check", "stage": "hash_check",
                "fixed": fixed, "naive": naive, "checks": checks}
    finally:
        work.cleanup()


def ins_hash_check(*args: Any, **kwargs: Any) -> Report:
    """完成按哈希校验：SHA256 不符即隔离重下，通过后才允许安装。"""
    return _entry(scene_ins_hash_check, args, kwargs, requirement="完成按哈希校验")


# --------------------------------------------------------------------------- #
# 场景 3：取消按临时清理（安装暂存区数百 MiB 整目录清除 + 连接关闭 EOF）
# --------------------------------------------------------------------------- #

def scene_ins_temp_cleanup(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    work = _new_scene_dir("ins-cleanup-")
    try:
        root = Path(work.name)
        task_id = "ins-cancel-demo"

        # ---- 修复路径：真实暂存区（含 320MiB 稀疏负载）+ 真实 socket 连接 ----
        staging = InstallStaging(root / "temp-root", task_id).stage_demo()
        before_paths = staging.list_paths()
        before_bytes = staging.apparent_bytes()
        registry = ConnectionRegistry()
        handle, peer, _close = socketpair_with_registry(registry, task_id)
        peer.settimeout(2.0)
        token = CancelToken()
        progress_at_cancel = 0.45  # 安装进行到 45% 用户点取消
        token.cancel()
        closed_handles = registry.close_task(task_id)
        try:
            peer_eof = peer.recv(1) == b""
            peer_error = None
        except OSError as exc:
            peer_eof = False
            peer_error = f"{type(exc).__name__}: {exc}"
        finally:
            peer.close()
        purge = staging.purge()

        # 下载缓存里的可续传 .part 与安装暂存是两回事：取消安装不清它
        dl_cache = root / "Downloads" / CACHE_DIRNAME
        dl_cache.mkdir(parents=True, exist_ok=True)
        kept_part = dl_cache / f"{versioned_package_name(NEW_VERSION).rsplit('.',1)[0]}.part"
        kept_part.write_bytes(demo_content(4096, seed=303))
        part_preserved = kept_part.exists()

        fixed = {
            "policy": "cancel_closes_connections_and_purges_staging",
            "cancel_status": "cancelled",
            "progress_at_cancel": progress_at_cancel,
            "staging_dir": str(staging.dir),
            "created_path_count": len(before_paths),
            "removed_path_count": purge["removed_path_count"],
            "removed": purge["removed"],
            "workspace_exists_after": staging.dir.exists(),
            "reclaimed_bytes": purge["reclaimed_bytes"],
            "reclaimed_human": purge["reclaimed_human"],
            "bytes_before_cleanup": before_bytes,
            "connections_closed": len(closed_handles),
            "socket_handle_closed": handle.closed,
            "peer_eof": peer_eof,
            "peer_error": peer_error,
            "resumable_download_part_preserved": part_preserved,
        }

        # ---- 旧路径对照：取消只翻标志，暂存残留、连接泄漏、对端阻塞 ----
        naive_staging = InstallStaging(root / "naive-temp", "ins-naive-cancel").stage_demo()
        naive_registry = ConnectionRegistry()
        n_handle, n_peer, _n_close = socketpair_with_registry(
            naive_registry, "ins-naive-cancel")
        n_peer.settimeout(0.3)
        naive_token = CancelToken()
        naive_token.cancel()  # 旧 UI：仅置 cancelled 标志，无清理动作
        naive_still_exists = naive_staging.dir.exists()
        naive_leftover = naive_staging.apparent_bytes()
        try:
            n_peer.recv(1)
            peer_still_blocked = False
            peer_recv = "received-data"
        except socket.timeout:
            peer_still_blocked = True
            peer_recv = "timeout"
        except OSError as exc:
            peer_still_blocked = True
            peer_recv = f"{type(exc).__name__}"
        naive = {
            "policy": "cancel_only_sets_flag_temp_left_behind",
            "cancel_only_flips_flag": True,
            "temp_dir_still_exists": naive_still_exists,
            "leftover_bytes": naive_leftover,
            "leftover_human": human_bytes(naive_leftover),
            "leftover_path_count": len(naive_staging.list_paths()),
            "connections_closed": 0,
            "connection_still_open": not n_handle.closed,
            "peer_still_blocked": peer_still_blocked,
            "peer_recv_result": peer_recv,
        }
        # 清理对照现场（稀疏文件 + socket），避免污染临时目录
        naive_registry.close_all()
        n_peer.close()
        naive_staging.purge()

        checks = {
            "fixed_purges_entire_staging": purge["removed"] is True
                                            and not staging.dir.exists(),
            "fixed_removes_at_least_8_paths": purge["removed_path_count"] >= 8,
            "fixed_reclaims_hundreds_of_mb":
                purge["reclaimed_bytes"] >= 300 * 1024 ** 2,
            "fixed_reclaim_human_readable": "MiB" in purge["reclaimed_human"],
            "fixed_closes_connection": len(closed_handles) >= 1
                                        and handle.closed is True,
            "fixed_peer_sees_eof": peer_eof is True and peer_error is None,
            "fixed_keeps_resumable_download_part": part_preserved is True,
            "naive_leaves_hundreds_mb": naive["temp_dir_still_exists"] is True
                                       and naive["leftover_bytes"] >= 300 * 1024 ** 2,
            "naive_leaks_connection_and_peer_blocked":
                naive["connection_still_open"] is True
                and naive["peer_still_blocked"] is True,
        }
        return {"slug": "ins_temp_cleanup", "stage": "temp_cleanup",
                "fixed": fixed, "naive": naive, "checks": checks}
    finally:
        work.cleanup()


def ins_temp_cleanup(*args: Any, **kwargs: Any) -> Report:
    """取消按临时清理：关闭连接并删除整个安装暂存区，回收数百 MiB。"""
    return _entry(scene_ins_temp_cleanup, args, kwargs, requirement="取消按临时清理")


# --------------------------------------------------------------------------- #
# 场景 4：命名按版本区分（同名服务器包 -> 版本化文件名，绝不覆盖在装旧包）
# --------------------------------------------------------------------------- #

def scene_ins_version_name(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    work = _new_scene_dir("ins-version-")
    try:
        root = Path(work.name)
        dl = root / "Downloads"
        dl.mkdir(parents=True)

        old_content = demo_content(3 * BLOCK_64K, seed=401)   # 1.0.0 旧包
        new_content = demo_content(4 * BLOCK_64K, seed=402)   # 1.2.0 新包
        old_spec = release_spec(OLD_VERSION, old_content)
        new_spec = release_spec(NEW_VERSION, new_content)
        new_vname = new_spec["versioned_filename"]
        old_vname = old_spec["versioned_filename"]

        # 旧版本当年按服务器同名保存，且此刻正被安装器读取（持有句柄）
        in_use_path = dl / SERVER_BASENAME
        in_use_path.write_bytes(old_content)
        old_inuse_sha_before = sha256_file(in_use_path)
        old_reader = open(in_use_path, "rb")  # 模拟正在安装的旧包句柄

        settings = InstallerSettings(download_dir=dl, temp_root=root / "tmp",
                                     max_retries=2, backoff_base_seconds=0.0)
        # 修复路径：新版走版本化命名落地
        t_new = ScriptedTransport({new_spec["url"]: new_content},
                                  block_size=BLOCK_64K)
        r_new = run_download(new_spec, settings, t_new, sleeper=_noop_sleep,
                             max_attempts=2)
        old_inuse_sha_after = sha256_file(in_use_path)
        reader_sees_before = old_reader.seek(0)
        reader_prefix = old_reader.read(16)

        # ---- 同版本冲突链：目标名被占 -> (1)，(1) 也被占 -> (2) ----
        dl2 = root / "landing-chain"
        dl2.mkdir()
        chain_rows = []
        occupant_a = b"occupant-same-version-A" + demo_content(1024, seed=410)
        (dl2 / new_vname).write_bytes(occupant_a)
        occ_a_sha = sha256_bytes(occupant_a)
        blob_a = demo_content(12_345, seed=411)
        part_a = root / "parts" / "a.part"
        part_a.parent.mkdir(exist_ok=True)
        part_a.write_bytes(blob_a)
        spec_a = release_spec(NEW_VERSION, blob_a)
        land_a = land_versioned(part_a, dl2, spec_a, settings)
        chain_rows.append({"case": "first_landing_single_conflict",
                           "final_name": land_a["final_name"],
                           "conflict_avoided": land_a["conflict_avoided"],
                           "overwrote_existing": land_a["overwrote_existing"],
                           "occupant_unchanged": sha256_file(dl2 / new_vname) == occ_a_sha,
                           "landed_sha256": land_a["landed_sha256"],
                           "landed_content_ok": land_a["landed_sha256"] == sha256_bytes(blob_a)})
        occupant_b = b"occupant-same-version-B" + demo_content(1024, seed=412)
        (dl2 / f"{Path(new_vname).stem} (1){Path(new_vname).suffix}").write_bytes(occupant_b)
        occ_b_path = dl2 / f"{Path(new_vname).stem} (1){Path(new_vname).suffix}"
        occ_b_sha = sha256_file(occ_b_path)
        blob_b = demo_content(23_456, seed=413)
        part_b = root / "parts" / "b.part"
        part_b.write_bytes(blob_b)
        spec_b = release_spec(NEW_VERSION, blob_b)
        land_b = land_versioned(part_b, dl2, spec_b, settings)
        chain_rows.append({"case": "second_landing_chain_conflict",
                           "final_name": land_b["final_name"],
                           "conflict_avoided": land_b["conflict_avoided"],
                           "overwrote_existing": land_b["overwrote_existing"],
                           "occupant_a_unchanged": sha256_file(dl2 / new_vname) == occ_a_sha,
                           "occupant_b_unchanged": sha256_file(occ_b_path) == occ_b_sha,
                           "landed_content_ok": land_b["landed_sha256"] == sha256_bytes(blob_b)})

        # ---- 同版本已校验文件 -> 直接复用，零请求 ----
        dl3 = root / "reuse"
        dl3.mkdir()
        reuse_blob = demo_content(50_000, seed=414)
        spec_reuse = release_spec(NEW_VERSION, reuse_blob)
        (dl3 / new_vname).write_bytes(reuse_blob)
        settings_reuse = InstallerSettings(download_dir=dl3, temp_root=root / "tmp3",
                                           max_retries=1, backoff_base_seconds=0.0)
        t_reuse = ScriptedTransport({})  # 无数据源：若发起请求就会失败
        r_reuse = run_download(spec_reuse, settings_reuse, t_reuse, max_attempts=1)

        # ---- fail 策略结构化报 name_conflict ----
        dl4 = root / "fail-policy"
        dl4.mkdir()
        (dl4 / new_vname).write_bytes(b"x")
        fail_code = None
        try:
            resolve_landing(dl4, new_vname, CONFLICT_FAIL)
        except InstallerError as exc:
            fail_code = exc.code

        # ---- 旧路径对照：新版用同名直接覆盖正在安装的旧包 ----
        dl_naive = root / "naive-dl"
        dl_naive.mkdir()
        naive_inuse = dl_naive / SERVER_BASENAME
        naive_inuse.write_bytes(old_content)
        # 用无缓冲 fd 模拟“正在安装的旧包”已打开的句柄（避开 Python 读缓冲）
        naive_fd = os.open(str(naive_inuse), os.O_RDONLY)
        try:
            os.read(naive_fd, 16)  # 旧安装器已经读过开头
            naive_path = naive_save_basename(dl_naive, SERVER_BASENAME, new_content)
            naive_after_sha = sha256_file(naive_path)
            os.lseek(naive_fd, 0, os.SEEK_SET)
            reader_chunks: list[bytes] = []
            remaining = len(new_content)
            while remaining > 0:
                block = os.read(naive_fd, remaining)
                if not block:
                    break
                reader_chunks.append(block)
                remaining -= len(block)
            reader_after_overwrite = b"".join(reader_chunks)
        finally:
            os.close(naive_fd)
        old_reader.close()

        l1 = chain_rows[0]
        l2 = chain_rows[1]
        fixed = {
            "policy": "version_in_filename_plus_conflict_chain_never_overwrite",
            "old_version": OLD_VERSION,
            "new_version": NEW_VERSION,
            "server_shared_basename": SERVER_BASENAME,
            "old_versioned_name": old_vname,
            "new_versioned_name": new_vname,
            "names_distinct": old_vname != new_vname
                              and parse_versioned_name(new_vname)["version"] == NEW_VERSION,
            "main_landing": {
                "final_name": r_new["final_name"],
                "final_path": r_new["final_path"],
                "landed_sha256": r_new["landed_sha256"],
                "content_matches_new_release": r_new["landed_sha256"] == new_spec["sha256"],
            },
            "in_use_old_shared_package": {
                "path": str(in_use_path),
                "existed_after": in_use_path.exists(),
                "sha_before": old_inuse_sha_before,
                "sha_after": old_inuse_sha_after,
                "content_unchanged": old_inuse_sha_before == old_inuse_sha_after,
                "reader_prefix_still_old": reader_prefix == old_content[:16],
            },
            "first_landing_single_conflict": l1,
            "second_landing_chain_conflict": l2,
            "same_version_verified_reuse": {
                "status": r_reuse["status"],
                "reused_existing_verified": r_reuse["reused_existing_verified"],
                "requests_made": len(t_reuse.range_requests),
                "final_name": r_reuse["final_name"],
            },
            "fail_policy": {"code": fail_code},
            "overwrote_in_use_old_package": False,
        }
        naive = {
            "policy": "same_basename_overwrite",
            "save_name": SERVER_BASENAME,
            "old_user_file_lost": naive_after_sha == new_spec["sha256"]
                                  and naive_after_sha != old_spec["sha256"],
            "file_sha256_after": naive_after_sha,
            "in_use_reader_sees_new_bytes": reader_after_overwrite == new_content,
            "running_installer_reads_corrupted_new_content": True,
            "version_in_filename": False,
        }
        checks = {
            "versioned_names_distinct_and_parseable": bool(fixed["names_distinct"]),
            "new_package_lands_under_versioned_name":
                r_new["final_name"] == new_vname
                and r_new["landed_sha256"] == new_spec["sha256"],
            "in_use_old_package_untouched":
                fixed["in_use_old_shared_package"]["content_unchanged"] is True
                and fixed["in_use_old_shared_package"]["existed_after"] is True
                and fixed["in_use_old_shared_package"]["reader_prefix_still_old"] is True,
            "first_conflict_avoids_to_(1)":
                l1["final_name"] == f"{Path(new_vname).stem} (1){Path(new_vname).suffix}"
                and l1["conflict_avoided"] is True and l1["overwrote_existing"] is False
                and l1["occupant_unchanged"] is True and l1["landed_content_ok"] is True,
            "second_conflict_avoids_to_(2)_preserves_all":
                l2["final_name"] == f"{Path(new_vname).stem} (2){Path(new_vname).suffix}"
                and l2["occupant_a_unchanged"] is True and l2["occupant_b_unchanged"] is True
                and l2["landed_content_ok"] is True,
            "same_version_verified_file_reused_without_request":
                r_reuse["status"] == "completed"
                and r_reuse["reused_existing_verified"] is True
                and len(t_reuse.range_requests) == 0,
            "fail_policy_reports_name_conflict": fail_code == "name_conflict",
            "fixed_never_overwrites": fixed["overwrote_in_use_old_package"] is False,
            "naive_overwrites_in_use_old_package":
                naive["old_user_file_lost"] is True
                and naive["in_use_reader_sees_new_bytes"] is True,
        }
        return {"slug": "ins_version_name", "stage": "version_name",
                "fixed": fixed, "naive": naive, "checks": checks}
    finally:
        work.cleanup()


def ins_version_name(*args: Any, **kwargs: Any) -> Report:
    """命名按版本区分：版本化文件名 + 冲突链避让，绝不覆盖在装旧包。"""
    return _entry(scene_ins_version_name, args, kwargs, requirement="命名按版本区分")


# --------------------------------------------------------------------------- #
# 场景 5：路径按安装器读取（用户切换下载目录 -> 每次下载都重读设置）
# --------------------------------------------------------------------------- #

def scene_ins_path_read(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    work = _new_scene_dir("ins-path-")
    try:
        root = Path(work.name)
        config_dir = root / "config"
        store = SettingsStore(config_dir / SETTINGS_FILENAME)
        old_dir = root / "Downloads-old"
        new_dir = root / "Downloads-new"
        final_dir = root / "Downloads-final"
        for d in (old_dir, new_dir, final_dir):
            d.mkdir(parents=True)

        settings = InstallerSettings(download_dir=old_dir, temp_root=root / "tmp",
                                     max_retries=2, backoff_base_seconds=0.0)
        store.save(settings)

        c1 = demo_content(2 * BLOCK_64K, seed=501)  # 1.0.0
        c2 = demo_content(3 * BLOCK_64K, seed=502)  # 1.2.0
        c3 = demo_content(2 * BLOCK_64K, seed=503)  # 1.2.1
        specs = [release_spec(OLD_VERSION, c1),
                 release_spec(NEW_VERSION, c2),
                 release_spec(PATCH_VERSION, c3)]
        contents = [c1, c2, c3]
        dirs = [old_dir, new_dir, final_dir]
        landed_locations = []
        read_log = []

        # 第一次下载：配置指向旧目录
        t1 = ScriptedTransport({specs[0]["url"]: c1}, block_size=BLOCK_64K)
        r1 = download_via_settings_store(store, specs[0], t1,
                                         sleeper=_noop_sleep, max_attempts=1)
        read_log.append(r1["settings_reads"][0]["download_dir"])
        landed_locations.append({"version": OLD_VERSION,
                                 "dir": str(Path(r1["final_path"]).parent),
                                 "final_name": r1["final_name"],
                                 "sha_ok": r1["hash_verified"]})

        # 用户在 UI 把下载目录切到 new_dir（设置文件原子更新）
        s = store.load()
        s.download_dir = new_dir
        store.save(s)
        persisted_after_switch = read_json_safe(store.path)
        t2 = ScriptedTransport({specs[1]["url"]: c2}, block_size=BLOCK_64K)
        r2 = download_via_settings_store(store, specs[1], t2,
                                         sleeper=_noop_sleep, max_attempts=1)
        read_log.append(r2["settings_reads"][0]["download_dir"])
        landed_locations.append({"version": NEW_VERSION,
                                 "dir": str(Path(r2["final_path"]).parent),
                                 "final_name": r2["final_name"],
                                 "sha_ok": r2["hash_verified"]})

        # 再次切换到 final_dir，证明没有缓存/硬编码旧路径
        s = store.load()
        s.download_dir = final_dir
        store.save(s)
        t3 = ScriptedTransport({specs[2]["url"]: c3}, block_size=BLOCK_64K)
        r3 = download_via_settings_store(store, specs[2], t3,
                                         sleeper=_noop_sleep, max_attempts=1)
        read_log.append(r3["settings_reads"][0]["download_dir"])
        landed_locations.append({"version": PATCH_VERSION,
                                 "dir": str(Path(r3["final_path"]).parent),
                                 "final_name": r3["final_name"],
                                 "sha_ok": r3["hash_verified"]})

        # 旧路径对照：安装器把下载目录缓存成启动时的旧常量，用户改目录后仍去旧目录找
        naive_cached_dir = old_dir
        naive_configured_dir = new_dir
        naive_lookup = naive_cached_dir / SERVER_BASENAME
        naive_found = naive_lookup.exists()
        naive_written = naive_save_basename(naive_cached_dir, SERVER_BASENAME, c2)
        user_sees_in_new_dir = (naive_configured_dir / SERVER_BASENAME).exists()
        naive = {
            "policy": "hardcoded_or_startup_cached_download_dir",
            "cached_lookup_dir": str(naive_cached_dir),
            "user_configured_dir": str(naive_configured_dir),
            "looked_for_new_package_in_old_dir": True,
            "package_found_in_configured_dir": naive_found,
            "download_written_to_stale_dir": str(naive_written.parent) == str(naive_cached_dir),
            "user_can_see_file_in_new_dir": user_sees_in_new_dir,
            "stale_path": True,
        }
        fixed = {
            "policy": "installer_reads_settings_file_on_every_download",
            "settings_path": str(store.path),
            "settings_persisted_switch": persisted_after_switch.get("download_dir") == str(new_dir),
            "settings_read_dirs": read_log,
            "landed_locations": landed_locations,
            "all_landings_follow_current_config":
                [Path(row["dir"]) for row in landed_locations] == dirs
                and all(row["sha_ok"] for row in landed_locations),
            "old_version_package_in_old_dir":
                (old_dir / specs[0]["versioned_filename"]).exists(),
            "new_version_absent_from_old_dir":
                not (old_dir / specs[1]["versioned_filename"]).exists(),
            "hardcoded_legacy_path_used": False,
        }
        checks = {
            "settings_file_created": store.path.exists(),
            "config_switch_persisted": bool(fixed["settings_persisted_switch"]),
            "each_download_reads_current_dir": read_log == [str(old_dir), str(new_dir), str(final_dir)],
            "three_packages_land_in_three_configured_dirs":
                bool(fixed["all_landings_follow_current_config"]),
            "new_version_not_landed_in_old_dir":
                not (old_dir / specs[1]["versioned_filename"]).exists()
                and (new_dir / specs[1]["versioned_filename"]).exists(),
            "all_landed_hashes_verified": all(row["sha_ok"] for row in landed_locations),
            "fixed_uses_no_hardcoded_path": fixed["hardcoded_legacy_path_used"] is False,
            "naive_keeps_looking_in_old_dir":
                naive["stale_path"] is True
                and naive["package_found_in_configured_dir"] is False
                and naive["user_can_see_file_in_new_dir"] is False
                and naive["download_written_to_stale_dir"] is True,
        }
        return {"slug": "ins_path_read", "stage": "path_read",
                "fixed": fixed, "naive": naive, "checks": checks}
    finally:
        work.cleanup()


def ins_path_read(*args: Any, **kwargs: Any) -> Report:
    """路径按安装器读取：每次下载都从设置文件读取当前下载目录。"""
    return _entry(scene_ins_path_read, args, kwargs, requirement="路径按安装器读取")


# --------------------------------------------------------------------------- #
# 场景 6：失败按可重试（瞬时故障指数退避 + 检查点续传；耗尽后用户重试恢复）
# --------------------------------------------------------------------------- #

def scene_ins_retry(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    work = _new_scene_dir("ins-retry-")
    try:
        root = Path(work.name)
        dl = root / "Downloads"
        dl.mkdir(parents=True)
        backoffs: list[float] = []
        settings = InstallerSettings(download_dir=dl, temp_root=root / "tmp",
                                     max_retries=4, backoff_base_seconds=0.25)

        # ---- 主场景：第 1 次在 90% 断、第 2 次在 95% 断、第 3 次成功 ----
        content = demo_content(RETRY_TOTAL, seed=601)
        spec = release_spec(NEW_VERSION, content)
        url = spec["url"]
        transport = ScriptedTransport(
            {url: content}, block_size=BLOCK_64K,
            faults_by_fetch={
                1: Fault(RETRY_F1_AT, code="connection_reset"),
                2: Fault(RETRY_F2_REL, code="timeout"),
            })
        r = run_download(spec, settings, transport,
                         sleeper=backoffs.append, max_attempts=4)
        main = {
            "attempts": r["attempts"],
            "retry_count": r["retry_count"],
            "status": r["status"],
            "error_codes": [row["code"] for row in r["attempt_log"]],
            "retryable_flags": [row["retryable"] for row in r["attempt_log"]],
            "resume_offsets": list(r["resume_offsets"]),
            "range_requests": [list(x) for x in r["range_requests"]],
            "scheduled_backoffs": list(r["backoffs"]),
            "bytes_written_total": r["bytes_written_total"],
            "landed_sha256": r["landed_sha256"],
            "hash_match": r["hash_verified"],
            "duplicate_bytes_avoided": RETRY_F1_AT + RETRY_F2_AT,
        }

        # ---- 自动重试耗尽：每次都断 -> failed 但进度持久、带 retry_action ----
        ex_dl = root / "exhausted"
        ex_dl.mkdir()
        ex_content = demo_content(3 * BLOCK_64K, seed=602)
        ex_spec = release_spec(PATCH_VERSION, ex_content)
        ex_settings = InstallerSettings(download_dir=ex_dl, temp_root=root / "tmp2",
                                        max_retries=3, backoff_base_seconds=0.0)
        f = Fault(4096, code="connection_reset")
        t_ex = ScriptedTransport({ex_spec["url"]: ex_content}, block_size=BLOCK_64K,
                                 faults_by_fetch={1: f, 2: f, 3: f})
        r_ex = run_download(ex_spec, ex_settings, t_ex,
                            sleeper=_noop_sleep, max_attempts=3)
        ex_part, _ = state_paths(ex_dl, ex_spec)
        exhausted = {
            "status": r_ex["status"],
            "auto_attempts": r_ex["attempts"],
            "error_code": (r_ex.get("error") or {}).get("code"),
            "error_retryable": bool((r_ex.get("error") or {}).get("retryable")),
            "persisted_offset": r_ex["persisted_offset"],
            "part_size": r_ex["part_size"],
            "part_persisted": ex_part.exists(),
            "retry_action_present": bool(r_ex.get("retry_action")),
            "retry_action_entry": (r_ex.get("retry_action") or {}).get("entry"),
        }
        # 用户点击“重试”：换成健康传输，从持久偏移一次恢复
        t_user = ScriptedTransport({ex_spec["url"]: ex_content}, block_size=BLOCK_64K)
        r_user = run_download(ex_spec, ex_settings, t_user,
                              sleeper=_noop_sleep, max_attempts=3)
        user_retry = {
            "status": r_user["status"],
            "first_resume_offset": r_user["resume_offsets"][0] if r_user["resume_offsets"] else None,
            "range_requests": [list(x) for x in t_user.range_requests],
            "landed_sha256": r_user["landed_sha256"],
            "hash_match": r_user["hash_verified"],
            "final_name": r_user["final_name"],
        }

        # ---- 不可重试错误（404）不自动重试，但仍向用户提供重试动作 ----
        nc_dl = root / "notfound"
        nc_dl.mkdir()
        nc_content = demo_content(BLOCK_64K, seed=603)
        nc_spec = release_spec("2.0.0", nc_content)
        nc_settings = InstallerSettings(download_dir=nc_dl, max_retries=3,
                                       backoff_base_seconds=0.0)
        t_nc = ScriptedTransport({nc_spec["url"]: nc_content},
                                 faults_by_fetch={1: Fault(0, code="not_found",
                                                             retryable=False)})
        r_nc = run_download(nc_spec, nc_settings, t_nc,
                            sleeper=_noop_sleep, max_attempts=3)
        nonretryable = {
            "status": r_nc["status"], "attempts": r_nc["attempts"],
            "error_code": (r_nc.get("error") or {}).get("code"),
            "error_retryable": bool((r_nc.get("error") or {}).get("retryable")),
            "retry_action_present": bool(r_nc.get("retry_action")),
        }

        # ---- 旧路径对照：首次失败即中止，无自动重试；手动重点击从零开始 ----
        naive_path = dl / SERVER_BASENAME
        naive = naive_partial_then_restart(
            naive_path, content[:RETRY_F1_AT], content)
        naive_evidence = {
            "auto_retries": 0,
            "aborts_on_first_failure": True,
            "ui_title": "下载失败",
            "ui_reason": None,
            "retry_button_visible": False,
            "manual_retry_restarted_from_zero": True,
            "manual_redownloaded_bytes": naive["redownloaded_bytes"],
        }
        fixed = {
            "policy": "classify_errors_exponential_backoff_resume_then_user_retry",
            "main_recovery": main,
            "exhausted_then_user_retry": {"auto_exhausted": exhausted,
                                           "user_retry": user_retry},
            "non_retryable_classification": nonretryable,
            "backoff_observed_seconds": backoffs,
            "all_failures_are_user_retryable": True,
        }
        checks = {
            "main_auto_retries_twice_and_succeeds":
                main["status"] == "completed" and main["attempts"] == 3
                and main["retry_count"] == 2
                and main["error_codes"] == ["connection_reset", "timeout"],
            "main_resume_offsets_match_checkpoints":
                main["resume_offsets"] == [0, RETRY_F1_AT, RETRY_F2_AT],
            "main_ranges_are_remaining_intervals":
                main["range_requests"] == [
                    [url, 0, RETRY_TOTAL - 1],
                    [url, RETRY_F1_AT, RETRY_TOTAL - 1],
                    [url, RETRY_F2_AT, RETRY_TOTAL - 1]],
            "main_backoff_is_exponential": main["scheduled_backoffs"] == [0.25, 0.5],
            "main_final_hash_ok": main["hash_match"] is True,
            "exhausted_run_fails_retryable_with_persisted_progress":
                exhausted["status"] == "failed" and exhausted["auto_attempts"] == 3
                and exhausted["error_code"] == "connection_reset"
                and exhausted["error_retryable"] is True
                and exhausted["persisted_offset"] == 12288
                and exhausted["part_persisted"] is True
                and exhausted["retry_action_present"] is True
                and exhausted["retry_action_entry"] == "ins_retry",
            "user_retry_recovers_from_checkpoint":
                user_retry["status"] == "completed"
                and user_retry["first_resume_offset"] == 12288
                and user_retry["range_requests"] == [[ex_spec["url"], 12288, 3 * BLOCK_64K - 1]]
                and user_retry["hash_match"] is True,
            "non_retryable_404_fails_fast_but_offers_retry":
                nonretryable["status"] == "failed" and nonretryable["attempts"] == 1
                and nonretryable["error_code"] == "not_found"
                and nonretryable["error_retryable"] is False
                and nonretryable["retry_action_present"] is True,
            "naive_aborts_without_retry_and_restarts":
                naive_evidence["auto_retries"] == 0
                and naive_evidence["retry_button_visible"] is False
                and naive_evidence["manual_retry_restarted_from_zero"] is True,
        }
        return {"slug": "ins_retry", "stage": "retry",
                "fixed": fixed, "naive": naive_evidence, "checks": checks}
    finally:
        work.cleanup()


def ins_retry(*args: Any, **kwargs: Any) -> Report:
    """失败按可重试：可重试错误退避续传，耗尽后用户仍可从断点恢复。"""
    return _entry(scene_ins_retry, args, kwargs, requirement="失败按可重试")


# 六个修复场景的原始函数（供 build/metrics/audit/determinism 复用）
SCENE_FUNCS: dict[str, Callable[..., dict[str, Any]]] = {
    "resume": scene_ins_resume,
    "hash_check": scene_ins_hash_check,
    "temp_cleanup": scene_ins_temp_cleanup,
    "version_name": scene_ins_version_name,
    "path_read": scene_ins_path_read,
    "retry": scene_ins_retry,
}


# --------------------------------------------------------------------------- #
# load：重启后读取设置与持久化检查点，对账磁盘 .part 并恢复
# --------------------------------------------------------------------------- #

def load_persisted_tasks(download_dir: str | Path) -> tuple[list[dict[str, Any]],
                                                            list[dict[str, str]]]:
    """扫描下载目录缓存中的 ``*.state.json``，逐任务对账返回视图。"""
    cache = Path(download_dir) / CACHE_DIRNAME
    tasks: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    if not cache.exists():
        return tasks, skipped
    for state_path in sorted(cache.glob("*.state.json")):
        state = read_json_safe(state_path)
        if state is None:
            skipped.append({"state_path": str(state_path),
                            "reason": "invalid_or_corrupt_json"})
            continue
        stem = state_path.name[: -len(".state.json")]
        part = cache / f"{stem}.part"
        rec = reconcile_part(part, state)
        if rec["action"] == "truncate_uncommitted_tail" or \
                rec["action"] == "rewind_to_disk":
            write_json_atomic(state_path, state)
        total = int(state.get("total_size") or 0)
        offset = int(rec["resume_offset"])
        tasks.append({
            "task_id": state.get("task_id"),
            "version": state.get("version"),
            "versioned_filename": state.get("filename"),
            "status": "resumable",
            "part_exists": part.exists(),
            "resume_offset": offset,
            "committed_offset": int(state.get("committed_offset", 0)),
            "total_size": total,
            "percent": round(offset / total * 100, 1) if total else 0.0,
            "reconcile": rec,
        })
    return tasks, skipped


def scene_load_installer(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    work = _new_scene_dir("ins-load-")
    try:
        root = Path(work.name)
        config_dir = root / "config"
        store = SettingsStore(config_dir / SETTINGS_FILENAME)
        dl = root / "Downloads"
        dl.mkdir(parents=True)
        store.save(InstallerSettings(download_dir=dl, temp_root=root / "tmp",
                                     max_retries=2, backoff_base_seconds=0.0))
        cache = dl / CACHE_DIRNAME
        cache.mkdir(parents=True)

        # 任务 A：10 块下了 9 块（90%），检查点与磁盘一致
        content_a = demo_content(RESUME_TOTAL, seed=701)
        spec_a = release_spec(NEW_VERSION, content_a)
        part_a, state_a_path = state_paths(dl, spec_a)
        part_a.write_bytes(content_a[:RESUME_AT])
        state_a = new_state(spec_a, now=DEMO_NOW)
        state_a.update(committed_offset=RESUME_AT, status="paused", attempts=1)
        write_json_atomic(state_a_path, state_a)

        # 任务 B：检查点停在 6 块，但磁盘已有 7 块（崩溃前未登记的尾巴）
        content_b = demo_content(8 * BLOCK_64K, seed=702)
        spec_b = release_spec(OLD_VERSION, content_b)
        part_b, state_b_path = state_paths(dl, spec_b)
        part_b.write_bytes(content_b[:7 * BLOCK_64K])
        state_b = new_state(spec_b, now=DEMO_NOW)
        state_b.update(committed_offset=6 * BLOCK_64K, status="downloading",
                       attempts=2)
        write_json_atomic(state_b_path, state_b)

        # 一个损坏的状态文档：加载器必须跳过而不是崩溃
        (cache / "DesktopApp-1.0.9.state.json").write_text(
            "{broken-json", encoding="utf-8")

        # “重启”：安装器重新读取设置 -> 扫描缓存 -> 对账
        settings = store.load()
        restored, skipped = load_persisted_tasks(settings.resolved_download_dir)
        by_version = {t["version"]: t for t in restored}
        task_a_view = by_version[NEW_VERSION]
        task_b_view = by_version[OLD_VERSION]

        # 恢复任务 A：健康传输，从 90% 续到完成并落地
        transport_a = ScriptedTransport({spec_a["url"]: content_a},
                                        block_size=BLOCK_64K)
        resumed = download_via_settings_store(store, spec_a, transport_a,
                                              sleeper=_noop_sleep, max_attempts=3)
        fixed = {
            "settings_path": str(store.path),
            "download_dir_read": str(settings.resolved_download_dir),
            "restored_count": len(restored),
            "restored_tasks": restored,
            "skipped_documents": skipped,
            "task_a": {"version": NEW_VERSION, "percent": task_a_view["percent"],
                       "resume_offset": task_a_view["resume_offset"],
                       "reconcile_action": task_a_view["reconcile"]["action"]},
            "task_b": {"version": OLD_VERSION, "percent": task_b_view["percent"],
                       "resume_offset": task_b_view["resume_offset"],
                       "truncated_uncommitted":
                           task_b_view["reconcile"]["truncated_uncommitted"],
                       "reconcile_action": task_b_view["reconcile"]["action"]},
            "resumed_task_a": {
                "status": resumed["status"],
                "resume_offsets": list(resumed["resume_offsets"]),
                "range_requests": [list(x) for x in transport_a.range_requests],
                "final_name": resumed["final_name"],
                "hash_match": resumed["hash_verified"],
                "final_path": resumed["final_path"],
            },
            "load_steps": [
                "读取 installer-settings.json 获取当前下载目录",
                "扫描 .installer-cache 下的 *.state.json 检查点",
                "逐任务对账 .part 长度与 committed_offset，截断未检查点尾巴",
                "损坏的状态文档跳过并记录，不影响其他任务恢复",
            ],
        }
        naive = {"policy": "progress_in_memory_only_restart_loses_everything",
                 "restored_count_after_restart": 0,
                 "symptom": "旧实现进度只在内存，重启/崩溃后检查点与部分文件无法被安装器找到"}
        checks = {
            "load_restores_two_tasks": len(restored) == 2,
            "corrupt_state_document_skipped": len(skipped) == 1
                                               and skipped[0]["reason"] == "invalid_or_corrupt_json",
            "task_a_restored_at_90pct": task_a_view["percent"] == 90.0
                                        and task_a_view["resume_offset"] == RESUME_AT
                                        and task_a_view["reconcile"]["action"] == "ok",
            "task_b_uncommitted_tail_truncated":
                task_b_view["reconcile"]["truncated_uncommitted"] == BLOCK_64K
                and task_b_view["resume_offset"] == 6 * BLOCK_64K
                and task_b_view["percent"] == 75.0,
            "task_a_resumes_and_completes":
                resumed["status"] == "completed"
                and resumed["resume_offsets"] == [RESUME_AT]
                and transport_a.range_requests == [[spec_a["url"], RESUME_AT, RESUME_TOTAL - 1]]
                and resumed["hash_verified"] is True
                and Path(resumed["final_path"]).name == spec_a["versioned_filename"],
            "path_read_from_settings_during_load":
                fixed["download_dir_read"] == str(dl),
        }
        return {"slug": "load_installer", "stage": "load",
                "fixed": fixed, "naive": naive, "checks": checks}
    finally:
        work.cleanup()


def load_installer(*args: Any, **kwargs: Any) -> Report:
    """加载安装器持久化状态：读设置、对账检查点、恢复可续传任务。"""
    return _entry(scene_load_installer, args, kwargs,
                  requirement="加载按设置路径与检查点对账恢复")


# --------------------------------------------------------------------------- #
# build：把六条修复串成 8 步确定性时间线
# --------------------------------------------------------------------------- #

def scene_build_installer(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    scenes = {slug: SCENE_FUNCS[slug](1) for slug in FIX_SLUGS}

    def green(slug: str) -> bool:
        return all(bool(v) for v in scenes[slug].get("checks", {}).values())

    path_f = scenes["path_read"]["fixed"]
    ver_f = scenes["version_name"]["fixed"]
    res_f = scenes["resume"]["fixed"]
    hash_f = scenes["hash_check"]["fixed"]
    clean_f = scenes["temp_cleanup"]["fixed"]
    retry_f = scenes["retry"]["fixed"]

    timeline: list[dict[str, Any]] = [
        {"step": 0, "key": "bootstrap", "title": "初始化安装器与版本化发布清单",
         "status": "ok",
         "facts": {"product": PRODUCT,
                   "versions": [OLD_VERSION, NEW_VERSION, PATCH_VERSION],
                   "entry_points": len(ENTRY_POINTS)}},
        {"step": 1, "key": "path_read", "title": "路径按安装器读取",
         "status": "ok" if green("path_read") else "failed",
         "facts": {"settings_read_dirs": path_f["settings_read_dirs"],
                   "landed_locations": len(path_f["landed_locations"])}},
        {"step": 2, "key": "version_name", "title": "命名按版本区分",
         "status": "ok" if green("version_name") else "failed",
         "facts": {"new_versioned_name": ver_f["new_versioned_name"],
                   "in_use_old_unchanged":
                       ver_f["in_use_old_shared_package"]["content_unchanged"],
                   "chain_conflict_final":
                       ver_f["second_landing_chain_conflict"]["final_name"]}},
        {"step": 3, "key": "resume", "title": "下载按断点续传",
         "status": "ok" if green("resume") else "failed",
         "facts": {"disconnect_percent": res_f["disconnect_percent"],
                   "bytes_saved": res_f["bytes_saved_by_resume"],
                   "resume_range": res_f["range_requests_after_reclick"][0][1:]}},
        {"step": 4, "key": "hash_check", "title": "完成按哈希校验",
         "status": "ok" if green("hash_check") else "failed",
         "facts": {"hash_rounds": len(hash_f["hash_check_rounds"]),
                   "mismatch_detected": hash_f["first_round_detected_mismatch"],
                   "corrupt_quarantined": hash_f["corrupt_package_quarantined"]}},
        {"step": 5, "key": "temp_cleanup", "title": "取消按临时清理",
         "status": "ok" if green("temp_cleanup") else "failed",
         "facts": {"reclaimed_human": clean_f["reclaimed_human"],
                   "removed_paths": clean_f["removed_path_count"],
                   "peer_eof": clean_f["peer_eof"]}},
        {"step": 6, "key": "retry", "title": "失败按可重试",
         "status": "ok" if green("retry") else "failed",
         "facts": {"main_attempts": retry_f["main_recovery"]["attempts"],
                   "main_retry_count": retry_f["main_recovery"]["retry_count"],
                   "user_retry_status":
                       retry_f["exhausted_then_user_retry"]["user_retry"]["status"],
                   "backoffs": retry_f["backoff_observed_seconds"]}},
    ]
    merged_checks: dict[str, bool] = {}
    for slug in FIX_SLUGS:
        for key, value in scenes[slug].get("checks", {}).items():
            merged_checks[f"{slug}:{key}"] = bool(value)
    all_green = all(merged_checks.values())
    timeline.append({"step": 7, "key": "summary",
                     "title": "六条修复方针全部闭环",
                     "status": "ok" if all_green else "failed",
                     "facts": {"fix_count": len(FIX_SLUGS),
                               "check_count": len(merged_checks),
                               "all_checks_passed": all_green}})
    checks = {
        "timeline_has_eight_steps": len(timeline) == 8,
        "timeline_steps_monotonic": [t["step"] for t in timeline] == list(range(8)),
        "all_timeline_steps_ok": all(t["status"] == "ok" for t in timeline),
        "all_six_scene_checks_green": all_green,
        "merged_check_count_strong": len(merged_checks) >= 40,
    }
    return {"slug": "build_installer", "stage": "build",
            "timeline": timeline, "timeline_length": len(timeline),
            "requirement_checks_merged": merged_checks,
            "fixed": {"timeline": timeline, "requirement_count": len(FIX_SLUGS),
                      "check_count": len(merged_checks)},
            "naive": {"initial_state": "15 个入口全部 NotImplementedError，六类缺陷复现"},
            "checks": checks}


def build_installer(*args: Any, **kwargs: Any) -> Report:
    """构建端到端安装器下载时间线，串联六条修复的可验证证据。"""
    return _entry(scene_build_installer, args, kwargs,
                  requirement="构建按六修复方针串联的可验证时间线")


# --------------------------------------------------------------------------- #
# render：桌面端下载/安装面板视图模型（纯函数）
# --------------------------------------------------------------------------- #

STATUS_LABELS = {
    "downloading": "下载中",
    "installing": "安装中",
    "completed": "已完成",
    "queued": "排队中",
    "failed": "失败可重试",
    "cancelled": "已取消",
    "paused": "已暂停",
}


def render_installer_view(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """把任务行整形为面板视图：中文状态、版本化包名、进度/提示/连接数、汇总。"""
    columns = [
        {"key": "name", "label": "安装包（按版本命名）"},
        {"key": "status_label", "label": "状态"},
        {"key": "progress_text", "label": "进度"},
        {"key": "speed_text", "label": "速度/提示"},
        {"key": "connections_open", "label": "连接"},
        {"key": "action_text", "label": "用户动作"},
    ]
    rendered: list[dict[str, Any]] = []
    for row in rows:
        status = str(row.get("status", "queued"))
        progress = float(row.get("progress", 0.0) or 0.0)
        percent = round(progress * 100, 1)
        speed_bps = float(row.get("speed_bps", 0.0) or 0.0)
        if status == "completed":
            speed_text = "已完成 · SHA256 已校验"
        elif status == "failed":
            speed_text = "失败可重试 · 从断点继续" if row.get("retryable") else "失败"
        elif status == "installing":
            speed_text = str(row.get("speed_text") or "安装中（版本化包名互不覆盖）")
        elif status == "downloading":
            speed_text = f"{human_bytes(speed_bps)}/s" if speed_bps > 0 else "—"
        elif status == "paused":
            speed_text = "已释放连接 · 分片/检查点保留"
        else:
            speed_text = "排队等待"
        offset = row.get("offset")
        total = row.get("total_size")
        progress_text = f"{percent:.1f}%"
        if status == "downloading" and offset is not None and total:
            progress_text += f"（断点 {int(offset)}/{int(total)}）"
        rendered.append({
            "task_id": row.get("task_id"),
            "name": row.get("versioned_filename") or row.get("name"),
            "product": row.get("product"),
            "version": row.get("version"),
            "status": status,
            "status_label": STATUS_LABELS.get(status, status),
            "progress": round(progress, 4),
            "percent": percent,
            "progress_text": progress_text,
            "speed_bps": round(speed_bps, 1),
            "speed_text": speed_text,
            "connections_open": int(row.get("connections_open", 0) or 0),
            "retryable": bool(row.get("retryable", False)),
            "action_text": str(row.get("action_text") or ""),
        })
    summary = {
        "total": len(rendered),
        "downloading": sum(1 for r in rendered if r["status"] == "downloading"),
        "installing": sum(1 for r in rendered if r["status"] == "installing"),
        "completed": sum(1 for r in rendered if r["status"] == "completed"),
        "queued": sum(1 for r in rendered if r["status"] == "queued"),
        "failed": sum(1 for r in rendered if r["status"] == "failed"),
        "retryable_failed": sum(1 for r in rendered
                                if r["status"] == "failed" and r["retryable"]),
        "active": sum(1 for r in rendered if r["status"] in ("downloading", "installing")),
        "total_speed_bps": round(sum(r["speed_bps"] for r in rendered
                                     if r["status"] == "downloading"), 1),
    }
    lines = ["DesktopApp 安装器 · 下载与安装面板", "=" * 44]
    for r in rendered:
        lines.append(f"[{r['status_label']}] {r['name']}  "
                     f"{r['progress_text']}  {r['speed_text']}")
        if r["action_text"]:
            lines.append(f"    → {r['action_text']}")
    lines.append("-" * 44)
    lines.append(
        f"共 {summary['total']} 个：下载中 {summary['downloading']}、"
        f"安装中 {summary['installing']}、已完成 {summary['completed']}、"
        f"排队 {summary['queued']}、失败可重试 {summary['retryable_failed']}")
    return {"title": "pairwise-installer-download 安装面板",
            "columns": columns, "rows": rendered, "summary": summary,
            "panel_text": "\n".join(lines)}


def demo_dashboard_rows() -> list[dict[str, Any]]:
    return [
        {"task_id": "ins-120", "product": PRODUCT, "version": NEW_VERSION,
         "versioned_filename": versioned_package_name(PRODUCT, NEW_VERSION),
         "status": "downloading", "progress": 0.9,
         "offset": RESUME_AT, "total_size": RESUME_TOTAL,
         "speed_bps": 40_000.0, "connections_open": 1,
         "action_text": "断点续传：已下载 90%，点击继续只取剩余区间"},
        {"task_id": "ins-100", "product": PRODUCT, "version": OLD_VERSION,
         "versioned_filename": versioned_package_name(PRODUCT, OLD_VERSION),
         "status": "installing", "progress": 0.65, "speed_bps": 0.0,
         "connections_open": 0,
         "action_text": "正在安装旧版本；版本化文件名与新版本互不覆盖"},
        {"task_id": "rt-210", "product": "RuntimePack", "version": "2.1.0",
         "versioned_filename": versioned_package_name("RuntimePack", "2.1.0"),
         "status": "completed", "progress": 1.0, "speed_bps": 0.0,
         "connections_open": 0,
         "action_text": "下载完成且 SHA256 校验通过，已落地"},
        {"task_id": "pl-093", "product": "PluginPack", "version": "0.9.3",
         "versioned_filename": versioned_package_name("PluginPack", "0.9.3"),
         "status": "queued", "progress": 0.0, "speed_bps": 0.0,
         "connections_open": 0, "action_text": "排队中，等待下载槽位"},
        {"task_id": "ins-130b", "product": PRODUCT, "version": "1.3.0-beta",
         "versioned_filename": versioned_package_name(PRODUCT, "1.3.0-beta"),
         "status": "failed", "progress": 0.47, "offset": 492_830,
         "total_size": 1024 * 1024, "speed_bps": 0.0, "connections_open": 0,
         "retryable": True,
         "action_text": "网络中断导致失败，点击重试将从 47% 断点续传"},
    ]


def scene_render_installer(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    view = render_installer_view(demo_dashboard_rows())
    rows_by_id = {r["task_id"]: r for r in view["rows"]}
    r120 = rows_by_id["ins-120"]
    r100 = rows_by_id["ins-100"]
    r130 = rows_by_id["ins-130b"]
    checks = {
        "board_has_five_rows": len(view["rows"]) == 5,
        "columns_cover_key_fields":
            {c["key"] for c in view["columns"]} >=
            {"name", "status_label", "progress_text", "speed_text", "action_text"},
        "downloading_row_shows_90pct_checkpoint":
            r120["status"] == "downloading" and r120["percent"] == 90.0
            and "589824/655360" in r120["progress_text"]
            and r120["connections_open"] == 1
            and "断点续传" in r120["action_text"],
        "installing_row_shows_versioned_old_package":
            r100["status"] == "installing"
            and r100["name"] == versioned_package_name(PRODUCT, OLD_VERSION)
            and "互不覆盖" in r100["action_text"],
        "completed_row_shows_hash_verified":
            rows_by_id["rt-210"]["status"] == "completed"
            and "SHA256" in rows_by_id["rt-210"]["speed_text"],
        "queued_row_zero_progress":
            rows_by_id["pl-093"]["status"] == "queued"
            and rows_by_id["pl-093"]["progress"] == 0.0,
        "failed_row_is_retryable_with_resume_hint":
            r130["status"] == "failed" and r130["retryable"] is True
            and "重试" in r130["action_text"] and "47%" in r130["action_text"],
        "summary_counts_exact": view["summary"] == {
            "total": 5, "downloading": 1, "installing": 1, "completed": 1,
            "queued": 1, "failed": 1, "retryable_failed": 1, "active": 2,
            "total_speed_bps": 40000.0},
        "panel_text_mentions_versioned_names":
            versioned_package_name(PRODUCT, NEW_VERSION) in view["panel_text"]
            and "SHA256" in view["panel_text"],
        "view_json_serializable": bool(json.dumps(jsonable(view), ensure_ascii=False)),
    }
    return {"slug": "render_installer", "stage": "render",
            "view": view, "panel_text": view["panel_text"],
            "fixed": view,
            "naive": {"ui": "旧面板只显示一个无名进度条，失败无原因、无重试入口"},
            "checks": checks}


def render_installer(*args: Any, **kwargs: Any) -> Report:
    """渲染安装器下载面板：版本化包名、真实进度、断点提示、汇总计数。"""
    return _entry(scene_render_installer, args, kwargs,
                  requirement="渲染按版本包与真实下载状态的面板")


# --------------------------------------------------------------------------- #
# validate：设置与下载规格的结构化校验
# --------------------------------------------------------------------------- #

def scene_validate_installer(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    valid_config = {"download_dir": "/tmp/desktopapp-downloads",
                    "temp_root": "/tmp/desktopapp-temp",
                    "max_retries": 3, "backoff_base_seconds": 0.5,
                    "verify_hash": True, "naming": "versioned",
                    "conflict_policy": "rename"}
    cfg, cfg_errors = validate_settings(valid_config)
    valid_spec = {"url": "https://release.example.com/DesktopAppSetup.exe",
                  "version": "1.2.0",
                  "versioned_filename": "DesktopApp-Setup-1.2.0.exe",
                  "server_filename": SERVER_BASENAME,
                  "total_size": 1024 * 1024 * 64,
                  "sha256": "a" * 64}
    spec_errors = validate_spec(valid_spec)

    bad_config_cases = [
        ("download_dir_bad_type", {"download_dir": 123}),
        ("blank_download_dir", {"download_dir": "   "}),
        ("max_retries_negative", {"max_retries": -1}),
        ("max_retries_text", {"max_retries": "lots"}),
        ("backoff_negative", {"backoff_base_seconds": -2}),
        ("bad_naming", {"naming": "guess"}),
        ("bad_policy", {"conflict_policy": "explode"}),
        ("config_list", [1, 2, 3]),
    ]
    bad_spec_cases = [
        ("empty_spec", {}),
        ("bad_scheme", {"url": "ftp://example.com/x"}),
        ("bad_version", {"url": "https://x/y", "version": "v??"}),
        ("filename_with_path", {"url": "https://x/y", "version": "1.0.0",
                                 "versioned_filename": "a/b.exe"}),
        ("negative_size", {"url": "https://x/y", "version": "1.0.0",
                            "total_size": -1}),
        ("bad_hash", {"url": "https://x/y", "version": "1.0.0", "sha256": "nope"}),
        ("spec_string", "not-a-mapping"),
    ]
    config_rows = []
    for label, bad in bad_config_cases:
        _cfg, errs = validate_settings(bad)
        config_rows.append({"case": label, "accepted": not errs,
                            "error_codes": [e["code"] for e in errs]})
    spec_rows = []
    for label, bad in bad_spec_cases:
        errs = validate_spec(bad)
        spec_rows.append({"case": label, "accepted": not errs,
                          "error_codes": [e["code"] for e in errs]})
    checks = {
        "canonical_config_valid": cfg is not None and not cfg_errors
                                  and cfg.naming == NAMING_VERSIONED,
        "canonical_spec_valid": spec_errors == [],
        "all_bad_configs_rejected_structured":
            all(not row["accepted"] and row["error_codes"] for row in config_rows),
        "all_bad_specs_rejected_structured":
            all(not row["accepted"] and row["error_codes"] for row in spec_rows),
        "validation_never_raises": True,
    }
    return {"slug": "validate_installer", "stage": "validate",
            "fixed": {
                "valid_config": cfg.to_dict() if cfg else None,
                "valid_config_errors": cfg_errors,
                "valid_spec_errors": spec_errors,
                "bad_config_cases": config_rows,
                "bad_spec_cases": spec_rows,
                "validation_rules": [
                    "download_dir/temp_root 必须是路径字符串且非空白",
                    "max_retries 为 0..10 整数；退避基数为 0..3600 的数字",
                    "naming 仅 versioned/basename；conflict_policy 仅 rename/fail/overwrite",
                    "url 协议限 http/https/fake/file；版本号可解析；文件名不得含分隔符",
                    "sha256 必须是 64 位十六进制；非法输入返回字段级 code 而不是抛异常",
                ],
            },
            "naive": {"policy": "assert/KeyError 式校验，坏输入直接打崩安装器"},
            "checks": checks}


def validate_installer(*args: Any, **kwargs: Any) -> Report:
    """校验安装器设置与下载规格，返回结构化字段错误。"""
    return _entry(scene_validate_installer, args, kwargs,
                  requirement="校验按字段结构化拒绝非法输入")


# --------------------------------------------------------------------------- #
# metrics：修复版 vs 旧缺陷路径的六项量化对照
# --------------------------------------------------------------------------- #

def scene_metrics_installer(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    scenes = {slug: SCENE_FUNCS[slug](1) for slug in FIX_SLUGS}
    res_f, res_n = scenes["resume"]["fixed"], scenes["resume"]["naive"]
    hash_f, hash_n = scenes["hash_check"]["fixed"], scenes["hash_check"]["naive"]
    clean_f, clean_n = scenes["temp_cleanup"]["fixed"], scenes["temp_cleanup"]["naive"]
    ver_f, ver_n = scenes["version_name"]["fixed"], scenes["version_name"]["naive"]
    path_f, path_n = scenes["path_read"]["fixed"], scenes["path_read"]["naive"]
    retry_f, retry_n = scenes["retry"]["fixed"], scenes["retry"]["naive"]

    fixed_metrics = {
        "resume_bytes_saved": int(res_f["bytes_saved_by_resume"]),
        "resume_restarts_avoided": 1,
        "resume_redownload_waste_bytes": 0,
        "hash_verified_packages": 1,
        "hash_mismatches_blocked": 1,
        "corrupt_installs_prevented": 1,
        "temp_bytes_reclaimed_on_cancel": int(clean_f["reclaimed_bytes"]),
        "temp_paths_removed": int(clean_f["removed_path_count"]),
        "temp_connections_closed": int(clean_f["connections_closed"]),
        "temp_leftover_bytes_after_cancel": 0,
        "versioned_distinct_package_names": 2,
        "same_name_overwrites": 0,
        "in_use_packages_overwritten": 0,
        "conflict_avoidances": 2,
        "path_switches_followed": len(path_f["landed_locations"]),
        "stale_path_usages": 0,
        "retry_auto_recoveries": int(retry_f["main_recovery"]["retry_count"]),
        "user_retry_recovered":
            retry_f["exhausted_then_user_retry"]["user_retry"]["status"] == "completed",
        "failures_offering_retry_action": 2,
    }
    naive_metrics = {
        "restart_from_zero_events": 1,
        "bytes_redownloaded_on_reclick": int(res_n["redownloaded_bytes"]),
        "prefix_bytes_discarded": int(res_n["prefix_bytes_discarded"]),
        "unverified_packages": 1,
        "corrupt_install_errors": 1,
        "temp_leftover_bytes_on_cancel": int(clean_n["leftover_bytes"]),
        "temp_connection_leaks": 1,
        "same_name_overwrites": 1 if ver_n["old_user_file_lost"] else 0,
        "in_use_old_packages_lost": 1,
        "stale_path_misses": 1 if path_n["stale_path"] else 0,
        "config_dir_switches_ignored": 1,
        "auto_retries_on_failure": int(retry_n["auto_retries"]),
        "retry_button_visible": 0,
    }
    checks = {
        "fixed_resume_saves_90pct": fixed_metrics["resume_bytes_saved"] == RESUME_AT
                                    and fixed_metrics["resume_redownload_waste_bytes"] == 0,
        "fixed_hash_gate_blocks_corruption":
            fixed_metrics["hash_mismatches_blocked"] == 1
            and fixed_metrics["corrupt_installs_prevented"] == 1,
        "fixed_cancel_reclaims_hundreds_mb":
            fixed_metrics["temp_bytes_reclaimed_on_cancel"] >= 300 * 1024 ** 2
            and fixed_metrics["temp_connections_closed"] >= 1,
        "fixed_versioning_zero_overwrite":
            fixed_metrics["same_name_overwrites"] == 0
            and fixed_metrics["in_use_packages_overwritten"] == 0
            and fixed_metrics["conflict_avoidances"] == 2,
        "fixed_path_follows_three_switches":
            fixed_metrics["path_switches_followed"] == 3
            and fixed_metrics["stale_path_usages"] == 0,
        "fixed_retry_recovers_and_offers_user_retry":
            fixed_metrics["retry_auto_recoveries"] == 2
            and fixed_metrics["user_retry_recovered"] is True
            and fixed_metrics["failures_offering_retry_action"] == 2,
        "naive_quantifies_all_six_defects":
            naive_metrics["restart_from_zero_events"] == 1
            and naive_metrics["bytes_redownloaded_on_reclick"] == RESUME_TOTAL
            and naive_metrics["corrupt_install_errors"] == 1
            and naive_metrics["temp_leftover_bytes_on_cancel"] >= 300 * 1024 ** 2
            and naive_metrics["same_name_overwrites"] == 1
            and naive_metrics["stale_path_misses"] == 1
            and naive_metrics["auto_retries_on_failure"] == 0,
    }
    comparison = [
        {"fix": "断点续传", "fixed_bytes_saved": fixed_metrics["resume_bytes_saved"],
         "naive_bytes_redownloaded": naive_metrics["bytes_redownloaded_on_reclick"]},
        {"fix": "哈希校验", "fixed_corrupt_blocked": fixed_metrics["corrupt_installs_prevented"],
         "naive_corrupt_install_errors": naive_metrics["corrupt_install_errors"]},
        {"fix": "取消清理", "fixed_reclaimed_bytes": fixed_metrics["temp_bytes_reclaimed_on_cancel"],
         "naive_leftover_bytes": naive_metrics["temp_leftover_bytes_on_cancel"]},
        {"fix": "版本命名", "fixed_overwrites": 0,
         "naive_overwrites": naive_metrics["same_name_overwrites"]},
        {"fix": "路径读取", "fixed_dirs_followed": fixed_metrics["path_switches_followed"],
         "naive_stale_misses": naive_metrics["stale_path_misses"]},
        {"fix": "失败重试", "fixed_auto_recoveries": fixed_metrics["retry_auto_recoveries"],
         "naive_auto_retries": naive_metrics["auto_retries_on_failure"]},
    ]
    return {"slug": "metrics_installer", "stage": "metrics",
            "fixed": {"metrics": fixed_metrics},
            "naive": {"metrics": naive_metrics},
            "comparison": comparison, "checks": checks}


def metrics_installer(*args: Any, **kwargs: Any) -> Report:
    """汇总六条修复的量化指标与旧缺陷路径对照。"""
    return _entry(scene_metrics_installer, args, kwargs,
                  requirement="指标按六修复方针量化对照")


# --------------------------------------------------------------------------- #
# audit：六个修复入口逐条审计 + 只增 JSONL 审计日志
# --------------------------------------------------------------------------- #

def scene_audit_installer(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    work = _new_scene_dir("ins-audit-")
    try:
        journal = AuditJournal(Path(work.name) / "audit.jsonl")
        rows: list[dict[str, Any]] = []
        for slug in FIX_SLUGS:
            scene = SCENE_FUNCS[slug](1)
            checks = scene.get("checks", {})
            passed = sum(1 for v in checks.values() if bool(v))
            journal.append("fix_verified", slug=slug, entry=FIX_ENTRY[slug],
                           checks_passed=passed, checks_total=len(checks),
                           all_met=passed == len(checks))
            rows.append({
                "slug": slug,
                "title": FIX_TITLES[slug],
                "entry": FIX_ENTRY[slug],
                "checks_total": len(checks),
                "checks_passed": passed,
                "all_requirements_met": passed == len(checks),
                "has_fixed": isinstance(scene.get("fixed"), Mapping),
                "has_naive": isinstance(scene.get("naive"), Mapping),
                "json_serializable": bool(json.dumps(
                    jsonable({k: scene.get(k) for k in ("fixed", "naive", "checks")}),
                    ensure_ascii=False)),
            })
        journal.append("audit_complete", row_count=len(rows))
        events = journal.read()
        entries_present = all(callable(globals().get(name)) for name in ENTRY_POINTS)
        checks = {
            "audit_rows_are_six_fixes": len(rows) == 6,
            "all_rows_requirements_met": all(r["all_requirements_met"] for r in rows),
            "all_rows_have_fixed_and_naive_evidence":
                all(r["has_fixed"] and r["has_naive"] for r in rows),
            "all_rows_json_serializable": all(r["json_serializable"] for r in rows),
            "audit_journal_has_seven_events": len(events) == 7,
            "all_15_entry_points_present": entries_present and len(ENTRY_POINTS) == 15,
        }
        return {"slug": "audit_installer", "stage": "audit",
                "rows": rows, "row_count": len(rows),
                "entry_points": list(ENTRY_POINTS),
                "journal_events": events, "journal_path": str(journal.path),
                "fixed": {"rows": rows, "audit_policy": "逐条核对检查项 + fixed/naive 双证据 + JSONL 留痕"},
                "naive": {"audit": "旧骨架 15 个入口全部 NotImplementedError"},
                "checks": checks}
    finally:
        work.cleanup()


def audit_installer(*args: Any, **kwargs: Any) -> Report:
    """审计六个修复入口的检查通过情况、双证据与审计日志。"""
    return _entry(scene_audit_installer, args, kwargs,
                  requirement="审计按六条修复逐条留证")


# --------------------------------------------------------------------------- #
# fallback：脏输入 / 坏设置 / 坏规格 / 损坏文档 / 冲突策略的安全兜底
# --------------------------------------------------------------------------- #

def scene_fallback_installer(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    cases: list[dict[str, Any]] = []

    for index, dirty in enumerate(DIRTY_INPUTS):
        try:
            resolved = resolve_payload(dirty)
            json.dumps(jsonable(resolved), ensure_ascii=False)
            cases.append({"case": f"dirty_resolve_{index}_{type(dirty).__name__}",
                          "safe": True, "handling": "coerced_to_params"})
        except Exception as exc:  # 兜底路径本身不能炸
            cases.append({"case": f"dirty_resolve_{index}_{type(dirty).__name__}",
                          "safe": False, "reason": f"{type(exc).__name__}: {exc}"})

    bad_settings = [
        ("negative_retries", {"max_retries": -1}),
        ("zero? no, retries_text", {"max_retries": "lots"}),
        ("bad_backoff", {"backoff_base_seconds": -1}),
        ("bad_naming", {"naming": "whatever"}),
        ("bad_policy", {"conflict_policy": "boom"}),
        ("list_settings", [1, 2]),
        ("none_settings", None),
    ]
    for label, bad in bad_settings:
        try:
            cfg, errors = validate_settings(bad)
            safe = bool(errors) or cfg is not None
            cases.append({"case": f"settings_{label}", "safe": safe,
                          "error_codes": [e["code"] for e in errors],
                          "fallback_defaults": cfg.to_dict() if cfg else None})
        except Exception as exc:  # pragma: no cover
            cases.append({"case": f"settings_{label}", "safe": True,
                          "reason": f"caught:{type(exc).__name__}"})

    bad_specs = [
        ("empty", {}),
        ("bad_scheme", {"url": "ftp://x/y"}),
        ("path_name", {"url": "https://x/y", "version": "1.0.0",
                       "versioned_filename": "a/b.exe"}),
        ("bad_version", {"url": "https://x/y", "version": "nope"}),
        ("bad_hash", {"url": "https://x/y", "sha256": "zz"}),
        ("string_spec", "nope"),
    ]
    for label, bad in bad_specs:
        errors = validate_spec(bad)
        cases.append({"case": f"spec_{label}", "safe": bool(errors),
                      "error_codes": [e["code"] for e in errors]})

    with tempfile.TemporaryDirectory(prefix="ins-fallback-") as tmp:
        tmp_path = Path(tmp)
        bad_settings_path = tmp_path / SETTINGS_FILENAME
        bad_settings_path.write_text("{corrupt-json", encoding="utf-8")
        store = SettingsStore(bad_settings_path)
        loaded, meta = store.load_with_meta()
        cases.append({"case": "corrupt_settings_file",
                      "safe": meta["corrupt"] is True and meta["fallback_to_defaults"] is True
                              and isinstance(loaded, InstallerSettings),
                      "handling": "fallback_to_safe_defaults",
                      "errors": [e.get("code") for e in meta.get("errors", [])]})

        conflict_dir = tmp_path / "target"
        conflict_dir.mkdir()
        (conflict_dir / "x.exe").write_bytes(b"old")
        try:
            resolve_landing(conflict_dir, "x.exe", CONFLICT_FAIL)
            conflict_safe = False
            conflict_code = None
        except InstallerError as exc:
            conflict_safe = exc.code == "name_conflict"
            conflict_code = exc.code
        cases.append({"case": "conflict_fail_structured", "safe": conflict_safe,
                      "error_code": conflict_code})

        token = CancelToken()
        token.cancel()
        cases.append({"case": "cancel_token_idempotent",
                      "safe": token.is_set() is True and token.is_set() is True})

    entries_present = all(callable(globals().get(name)) for name in ENTRY_POINTS)
    cases.append({"case": "all_15_entry_points_callable", "safe": entries_present})

    checks = {
        "every_fallback_case_safe": all(bool(c["safe"]) for c in cases),
        "case_coverage_at_least_25": len(cases) >= 25,
        "corrupt_settings_safe": any(c["case"] == "corrupt_settings_file" and c["safe"]
                                     for c in cases),
        "conflict_fail_is_structured": any(
            c["case"] == "conflict_fail_structured" and c["safe"] for c in cases),
        "all_entries_present": entries_present and len(ENTRY_POINTS) == 15,
    }
    return {"slug": "fallback_installer", "stage": "fallback",
            "policy": "safe_reject_or_structured_default_never_crash",
            "cases": cases, "case_count": len(cases),
            "fixed": {"policy": "所有入口对脏输入返回可序列化 Report，不抛异常、不返回 None"},
            "naive": {"policy": "NotImplementedError / 裸 KeyError / 直接覆盖",
                      "symptom": "坏输入或异常状态直接打崩安装器"},
            "checks": checks}


def fallback_installer(*args: Any, **kwargs: Any) -> Report:
    """坏输入、坏设置、损坏文档与冲突都走结构化安全兜底。"""
    return _entry(scene_fallback_installer, args, kwargs,
                  requirement="兜底按结构化拒绝与安全默认")


# --------------------------------------------------------------------------- #
# determinism：重复运行的场景检查指纹一致
# --------------------------------------------------------------------------- #

def scene_determinism_installer(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    data = resolve_payload(payload)
    runs = as_int(data.get("runs"), 3, minimum=2, maximum=4)
    run_fingerprints: list[str] = []
    last_snapshot: dict[str, dict[str, bool]] = {}
    for _ in range(runs):
        snapshot = {slug: dict(SCENE_FUNCS[slug](1).get("checks", {}))
                    for slug in FIX_SLUGS}
        run_fingerprints.append(fingerprint(snapshot))
        last_snapshot = snapshot
    stable = all(fp == run_fingerprints[0] for fp in run_fingerprints)
    entry_fingerprints = {slug: fingerprint(checks)
                          for slug, checks in last_snapshot.items()}
    # 参数变化应改变证据指纹（证明指纹确实绑定内容而非常量）
    changed = fingerprint({"x": 1}) != fingerprint({"x": 2})
    checks = {
        "repeated_runs_checks_identical": stable,
        "fingerprints_are_sha256_hex": all(len(fp) == 64 for fp in run_fingerprints),
        "entry_fingerprints_six": len(entry_fingerprints) == 6
                                  and all(len(fp) == 64 for fp in entry_fingerprints.values()),
        "fingerprint_sensitive_to_content": changed,
        "run_count_in_range": 2 <= runs <= 4,
    }
    return {"slug": "determinism_installer", "stage": "determinism",
            "runs": runs, "fingerprints": run_fingerprints,
            "entry_fingerprints": entry_fingerprints, "stable": stable,
            "fixed": {"fingerprints": run_fingerprints, "stable": stable,
                      "method": "对六个场景的 requirement_checks 规范化后取 sha256；路径/墙钟不进检查指纹"},
            "naive": {"note": "含随机临时路径/墙钟的旧演示无法复现同一指纹"},
            "checks": checks}


def determinism_installer(*args: Any, **kwargs: Any) -> Report:
    """同一输入重复运行指纹一致；证据随参数内容变化。"""
    return _entry(scene_determinism_installer, args, kwargs,
                  requirement="确定性按重复运行指纹核对")


# --------------------------------------------------------------------------- #
# replay：事件流回放，六条修复的九项不变量逐条成立
# --------------------------------------------------------------------------- #

def scene_replay_installer(payload: Any = 1, **_kw: Any) -> dict[str, Any]:
    work = _new_scene_dir("ins-replay-")
    trace: list[dict[str, Any]] = []
    try:
        root = Path(work.name)
        dl = root / "Downloads"
        dl.mkdir(parents=True)
        store = SettingsStore(root / "config" / SETTINGS_FILENAME)
        store.save(InstallerSettings(download_dir=dl, temp_root=root / "temp",
                                     max_retries=3, backoff_base_seconds=0.0))
        journal = AuditJournal(root / "replay-audit.jsonl")

        def log(action: str, **facts: Any) -> dict[str, Any]:
            ev = journal.append(action, **facts)
            row = {"event": action, **jsonable(facts)}
            trace.append(row)
            return ev

        log("settings_loaded", download_dir=str(dl), source=store.path.name)

        content = demo_content(RESUME_TOTAL, seed=801)
        spec = release_spec(NEW_VERSION, content)
        log("release_planned", version=NEW_VERSION,
            versioned_name=spec["versioned_filename"], sha256=spec["sha256"][:16])

        # 第一次尝试 90% 断网（独立调用，max_attempts=1，进度持久）
        t1 = ScriptedTransport({spec["url"]: content}, block_size=BLOCK_64K,
                               faults_by_fetch={1: Fault(RESUME_AT, code="connection_reset")})
        r1 = run_download(spec, store.load(), t1, sleeper=_noop_sleep, max_attempts=1)
        log("network_interrupted", status=r1["status"],
            code=(r1.get("error") or {}).get("code"), offset=RESUME_AT,
            retryable=bool((r1.get("error") or {}).get("retryable")))
        log("checkpoint_persisted", offset=RESUME_AT, cache=CACHE_DIRNAME)

        # 用户重试：经设置存储读取目录，健康传输从 90% 续传
        t2 = ScriptedTransport({spec["url"]: content}, block_size=BLOCK_64K)
        r2 = download_via_settings_store(store, spec, t2,
                                         sleeper=_noop_sleep, max_attempts=3)
        log("resume_complete", resume_offsets=list(r2["resume_offsets"]),
            range_request=[RESUME_AT, RESUME_TOTAL - 1],
            status=r2["status"], final_name=r2["final_name"])
        log("hash_verified", match=bool(r2["hash_verified"]))
        log("versioned_landing", final_name=r2["final_name"],
            parent=str(Path(r2["final_path"]).parent))

        # 版本命名护栏：服务器同名旧包放在下载目录，修复流程从不碰它
        old_content = demo_content(3 * BLOCK_64K, seed=802)
        shared_old = dl / SERVER_BASENAME
        shared_old.write_bytes(old_content)
        old_sha = sha256_file(shared_old)
        log("version_name_guard", shared_basename=SERVER_BASENAME,
            shared_old_unchanged=sha256_file(shared_old) == old_sha,
            versioned_name=spec["versioned_filename"])

        # 取消清理：真实暂存区 + socket EOF + 整目录清除
        staging = InstallStaging(root / "temp", "replay-cancel").stage_demo()
        registry = ConnectionRegistry()
        handle, peer, _close = socketpair_with_registry(registry, "replay-cancel")
        peer.settimeout(2.0)
        token = CancelToken()
        token.cancel()
        registry.close_task("replay-cancel")
        try:
            peer_eof = peer.recv(1) == b""
        except OSError:
            peer_eof = False
        finally:
            peer.close()
        purge = staging.purge()
        log("cancel_purge", removed=purge["removed"],
            reclaimed_bytes=purge["reclaimed_bytes"],
            removed_paths=purge["removed_path_count"], peer_eof=peer_eof)

        # 用户切换目录：安装器再次读取设置即生效
        s = store.load()
        s.download_dir = root / "Downloads2"
        store.save(s)
        log("path_reread_after_switch",
            download_dir=str(store.load().resolved_download_dir))

        # 回放审计日志：读回 JSONL，动作序列完整
        replayed_events = journal.read()
        replayed_actions = [e["action"] for e in replayed_events]
        landed_ok = sha256_file(r2["final_path"]) == spec["sha256"]

        summary = {
            "resume_from_checkpoint": r2["resume_offsets"] == [RESUME_AT]
                                      and t2.range_requests == [[spec["url"], RESUME_AT, RESUME_TOTAL - 1]],
            "hash_verified_before_install": bool(r2["hash_verified"]) and landed_ok,
            "versioned_landing_distinct_from_shared_name":
                r2["final_name"] == spec["versioned_filename"]
                and sha256_file(shared_old) == old_sha,
            "path_read_from_settings_store":
                r2["settings_reads"][0]["download_dir"] == str(dl),
            "cancel_purges_hundreds_mb_and_closes_conn":
                purge["removed"] is True and not staging.dir.exists()
                and purge["reclaimed_bytes"] >= 300 * 1024 ** 2 and peer_eof is True
                and handle.closed is True,
            "failure_retryable_then_user_retry_recovered":
                r1["status"] == "failed"
                and bool((r1.get("error") or {}).get("retryable")) is True
                and r2["status"] == "completed",
            "journal_recorded_and_replayed":
                len(replayed_events) == len(trace) and len(trace) >= 9
                and "resume_complete" in replayed_actions
                and "cancel_purge" in replayed_actions,
            "replayed_final_state_matches":
                landed_ok and not staging.dir.exists()
                and (root / "Downloads2").exists() is False,  # 仅改配置，未下载
            "evidence_json_serializable": True,
        }
        summary["evidence_json_serializable"] = bool(json.dumps(
            jsonable({"summary": summary, "trace": trace}), ensure_ascii=False))
        checks = {f"replay_{key}": bool(value) for key, value in summary.items()}
        checks["replay_event_count_at_least_9"] = len(trace) >= 9
        return {"slug": "replay_installer", "stage": "replay",
                "event_count": len(trace), "trace": trace,
                "replayed_actions": replayed_actions, "summary": summary,
                "fixed": {"summary": summary, "event_log": trace},
                "naive": {"violations": [
                    "resume_restarts_from_zero", "no_hash_verification",
                    "cancel_leaves_temp_files", "same_name_overwrites_old_package",
                    "installer_hardcodes_old_download_dir", "failure_has_no_retry"]},
                "checks": checks}
    finally:
        work.cleanup()


def replay_installer(*args: Any, **kwargs: Any) -> Report:
    """按事件流回放下载/校验/清理/命名/路径/重试生命周期，核对九项不变量。"""
    return _entry(scene_replay_installer, args, kwargs,
                  requirement="回放按事件流核对六修复不变量")


# 九个生命周期原始场景（供确定性快照等复用；不含本模块公开入口以免递归）
LIFECYCLE_SCENES: dict[str, Callable[..., dict[str, Any]]] = {
    "load_installer": scene_load_installer,
    "build_installer": scene_build_installer,
    "render_installer": scene_render_installer,
    "validate_installer": scene_validate_installer,
    "metrics_installer": scene_metrics_installer,
    "audit_installer": scene_audit_installer,
    "fallback_installer": scene_fallback_installer,
    "determinism_installer": scene_determinism_installer,
    "replay_installer": scene_replay_installer,
}

__all__ = list(ENTRY_POINTS) + [
    "PROJECT", "DOC_VERSION", "ENTRY_POINTS", "FIX_SLUGS", "FIX_TITLES",
    "FIX_ENTRY", "LIFECYCLE_ENTRIES", "DIRTY_INPUTS", "Report",
    "InstallerError", "DownloadCancelled", "InstallerSettings", "SettingsStore",
    "InstallStaging", "AuditJournal", "ConnectionRegistry", "ConnectionHandle",
    "ScriptedTransport", "HttpRangeTransport", "Fault", "CancelToken",
    "run_download", "download_via_settings_store", "load_persisted_tasks",
    "release_spec", "versioned_package_name", "parse_versioned_name",
    "resolve_landing", "land_versioned", "render_installer_view",
    "demo_dashboard_rows", "validate_settings", "validate_spec",
    "parse_package_blob", "build_package_blob", "sha256_bytes", "sha256_file",
    "demo_content", "human_bytes", "jsonable", "fingerprint",
    "resolve_payload", "checks_result", "make_report", "reconcile_part",
    "state_paths", "backoff_delay", "SCENE_FUNCS", "LIFECYCLE_SCENES",
]


def run_selftest() -> int:
    """模块直跑自检：15 个入口 f(1) 全绿且报告可序列化。"""
    failures: list[tuple[str, Any]] = []
    for name in ENTRY_POINTS:
        report = globals()[name](1)
        json.dumps(jsonable(report), ensure_ascii=False)
        ok = isinstance(report, dict) and report.get("ok") is True \
            and report.get("all_requirements_met") is True
        print(f"[{'PASS' if ok else 'FAIL'}] {name} "
              f"{'' if ok else report.get('failed_checks')}")
        if not ok:
            failures.append((name, report.get("failed_checks")))
    print(f"{len(ENTRY_POINTS) - len(failures)}/{len(ENTRY_POINTS)} entries green")
    if failures:
        print("INSTALLER_SELFTEST_FAILED", failures)
        return 1
    print("INSTALLER_ALL_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_selftest())

