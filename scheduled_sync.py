"""RepoRelay 定时自动同步：计划模型、持久化、可控时钟调度、单飞守卫与执行策略。"""
from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import relay
from large_files import check_committed_large_files
from relay import MergeConflict, MergePending, NoRemote, Stop


class ScheduleError(Stop):
    """定时同步计划、持久化或调度状态不满足继续条件。"""


RESULT_SUCCESS = "成功"
RESULT_NOOP = "无需同步"
RESULT_SKIPPED = "跳过"
RESULT_CONFLICT = "冲突"
RESULT_FAILED = "失败"
RESULT_CATEGORIES = (RESULT_SUCCESS, RESULT_NOOP, RESULT_SKIPPED, RESULT_CONFLICT, RESULT_FAILED)

ACTION_PUSH = "推送"
ACTION_FAST_FORWARD = "快进"
ACTION_SNAPSHOT_PUSH = "快照并推送"
ACTION_SNAPSHOT_ONLY = "仅快照（未推送）"
ACTION_NONE = "无操作"
ACTION_SKIP = "跳过"
ACTION_FAILED = "失败"

STAGE_EXECUTE = "执行阶段"

MODE_SYNC = "sync"
MODE_SYNC_SNAPSHOT = "sync_snapshot"
APP_OPERATIONS = {
    MODE_SYNC: "一键同步",
    MODE_SYNC_SNAPSHOT: "一键提交本地快照并同步",
}

TRIGGER_SCHEDULED = "scheduled"
TRIGGER_MANUAL = "manual"
TRIGGER_LABELS = {
    TRIGGER_SCHEDULED: "定时",
    TRIGGER_MANUAL: "立即试跑",
}

PLAN_STORE_VERSION = 1
DEFAULT_SNAPSHOT_MESSAGE_PREFIX = "RepoRelay 定时自动同步"
RUN_WHILE_OPEN_NOTICE = (
    "定时自动同步仅在 RepoRelay 应用运行期间生效，退出应用后停止；"
    "重新启动后按已保存的计划恢复计时。"
)
AUTO_SNAPSHOT_RISK_NOTICE = (
    "自动快照模式会在同步前自动提交工作区中符合规则的本机改动到当前分支，"
    "再尝试普通推送。Git 忽略项、常见构建产物、密钥或私钥内容、超过 10 MiB 的文件、"
    "链接和二进制文件仍会被排除；部分暂存或已暂存排除项会阻止自动提交。"
    "若远端已领先或本地与远端分叉，将跳过该仓库并保留本地改动，不会自动合并或强推。"
    "请先确认排除规则，避免把不该提交的内容写入本地历史并推送。"
)

_DAILY_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_PLAN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:token|password|passwd|secret|passphrase|credential|credentials|"
    r"private[_-]?key)(?:[^a-z0-9]|$)"
)
_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,})\b")
_URL_CRED_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@")
_SECRET_ASSIGN_RE = re.compile(r"(?i)\b(token|password|passwd|secret|passphrase)\s*[=:]\s*([^\s'\"]+)")
_HEX_COMMIT_RE = re.compile(r"(?<![0-9a-f])([0-9a-f]{7,64})(?![0-9a-f])")

_AUTH_HINTS = (
    "permission denied", "authentication failed", "could not read username",
    "could not read password", "publickey", "access denied", "terminal prompts disabled",
    "invalid username or password", "not authorized", "unauthenticated", "401", "403",
    "gh auth", "gh 登录", "私钥不可用", "未配置", "请为仓库指定凭证",
    "gh 登录凭证仅适用于", "请选择存在的 ssh 私钥", "host key verification failed",
)
_NETWORK_HINTS = (
    "could not resolve hostname", "connection timed out", "failed to connect",
    "network is unreachable", "connection refused", "timed out", "could not read from remote repository",
    "ssh: connect", "no route to host", "name or service not known", "temporary failure in name resolution",
)
_PUSH_REJECT_HINTS = (
    "rejected", "non-fast-forward", "fetch first", "failed to push some refs",
    "updates were rejected", "cannot lock ref", "remote contains work", "stale info",
)
_INSPECT_SKIP_HINTS = (
    "游离 HEAD", "请配置上游", "多地址", "镜像", "子模块", "关联工作树",
    "仓库根目录变更", "Git 操作未结束", "链接或仓库已移动",
)
_SNAPSHOT_BLOCK_HINTS = (
    "部分暂存", "已暂存的排除项", "新顶层目录有暂存改动", "父仓库与子仓库重叠",
    "父仓库变更与关联工作树重叠", "工作区或暂存区已变化", "工作区已变化",
    "快照包含计划外的文件", "预览后文件或暂存区变化", "提交前仓库或暂存区变化",
    "仓库已变化", "仓库根目录变更",
)
_CHANNEL_SKIP_HINTS = (
    "远端有未整合的提交", "远端已更新", "仓库已变化", "两端没有共同历史",
    "本地与远端不是单向落后", "快进前暂存区或已跟踪文件仍有变化",
    "快进前仓库变化", "快进更新后 HEAD 不匹配",
)


def _plan_config_key(plan):
    return (
        plan.root, tuple(plan.repos), plan.branch, plan.remote, plan.target_branch,
        bool(plan.auto_snapshot), plan.schedule_kind, int(plan.interval_minutes),
        plan.daily_time,
    )


def format_local_time(timestamp, local_time=None):
    """将 epoch 秒按本机/注入本地时区格式化为中文可读时间。"""
    if timestamp is None:
        return "—"
    helper = local_time or LocalTime()
    dt = helper.to_local_datetime(float(timestamp))
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _first_line(text):
    for line in str(text).splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _redact(text, identity=None):
    out = str(text or "")
    out = _TOKEN_RE.sub("***", out)
    out = _URL_CRED_RE.sub(r"\1***@", out)
    out = _SECRET_ASSIGN_RE.sub(r"\1=***", out)
    if identity is not None:
        candidates = []
        filename = getattr(identity, "filename", "")
        if filename:
            candidates.extend([str(filename), str(Path(filename).resolve())])
        for item in getattr(identity, "protected", ()) or ():
            if item:
                candidates.append(str(item))
        for secret_path in candidates:
            if secret_path:
                out = out.replace(secret_path, "***")
    return out


def _normalize_rel_key(value):
    text = str(value or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    return text or "."


def _key_depth(key):
    normalized = _normalize_rel_key(key)
    return 0 if normalized == "." else len(normalized.split("/"))


def _is_sensitive_key(key):
    text = str(key or "").lower()
    if not text:
        return False
    return bool(_SENSITIVE_KEY_RE.search(text))


def _find_sensitive_keys(data, prefix=""):
    found = []
    if isinstance(data, dict):
        for key, value in data.items():
            name = str(key)
            location = f"{prefix}.{name}" if prefix else name
            if _is_sensitive_key(name):
                found.append(location)
            else:
                found.extend(_find_sensitive_keys(value, location))
    elif isinstance(data, (list, tuple)):
        for index, value in enumerate(data):
            found.extend(_find_sensitive_keys(value, f"{prefix}[{index}]"))
    return found


def _has_control(value):
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _ensure_finite_number(value, field_name, *, allow_none=True):
    if value is None:
        if allow_none:
            return
        raise ScheduleError(f"计划字段 {field_name} 无效：不能为空")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScheduleError(f"计划字段 {field_name} 无效：必须为数字")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise ScheduleError(f"计划字段 {field_name} 无效：必须为有限数字")


def validate_daily_time(value):
    if not isinstance(value, str) or not _DAILY_RE.fullmatch(value.strip()):
        raise ScheduleError(f"每日执行时间无效：{value!r}（需为 00:00–23:59 的 HH:MM）")
    return value.strip()


def _validate_branch_name(value, field_name):
    if not isinstance(value, str) or not value:
        raise ScheduleError(f"计划字段 {field_name} 无效：不能为空")
    if (value.startswith(("-", "/", ".")) or value.endswith(("/", ".", ".lock"))
            or ".." in value or "//" in value or "@{" in value
            or _has_control(value) or any(ch.isspace() for ch in value)
            or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", value)):
        raise ScheduleError(f"计划字段 {field_name} 无效：分支名不合法 · {value}")
    return value


def _validate_remote_name(value):
    if not isinstance(value, str) or not value:
        raise ScheduleError("计划字段 remote 无效：不能为空")
    if value.startswith(("-", ".")) or ".." in value or _has_control(value) or any(ch.isspace() for ch in value):
        raise ScheduleError(f"计划字段 remote 无效：远端名不合法 · {value}")
    return value


def validate_repo_keys(repos):
    if not isinstance(repos, (list, tuple)):
        raise ScheduleError("计划字段 repos 无效：必须为相对路径列表")
    result = []
    seen = set()
    for item in repos:
        if not isinstance(item, str) or not item:
            raise ScheduleError("计划字段 repos 无效：仓库键必须为非空字符串")
        if item != item.strip() or "\\" in item or _has_control(item):
            raise ScheduleError(f"仓库键无效：{item!r}")
        if item.startswith("/") or re.match(r"^[A-Za-z]:", item):
            raise ScheduleError(f"仓库键必须为相对路径：{item}")
        normalized = item
        while normalized.startswith("./"):
            normalized = normalized[2:]
        normalized = normalized.rstrip("/") or "."
        parts = normalized.split("/") if normalized != "." else []
        if any(part in ("", ".", "..") for part in parts):
            raise ScheduleError(f"仓库键包含非法路径段：{item}")
        folded = normalized.casefold()
        if normalized in seen or folded in {key.casefold() for key in seen}:
            raise ScheduleError(f"仓库键重复：{item}")
        seen.add(normalized)
        result.append(normalized)
    if not result:
        raise ScheduleError("计划至少需要选择一个仓库")
    return tuple(result)


@dataclass(frozen=True)
class ScheduledPlan:
    plan_id: str
    root: str
    repos: tuple = ()
    branch: str = ""
    remote: str = "origin"
    target_branch: str = ""
    schedule_kind: str = "interval"
    interval_minutes: int = 60
    daily_time: str = "09:00"
    auto_snapshot: bool = False
    enabled: bool = False
    paused: bool = False
    anchor_at: float | None = None
    next_run_at: float | None = None
    last_run_at: float | None = None
    last_trigger: str = ""
    last_summary: str = ""
    last_results: tuple = ()
    last_skip_reason: str = ""
    last_skip_at: float | None = None
    last_slot: str = ""
    generation: int = 0
    running_lease: str = ""
    running_trigger: str = ""
    running_started_at: float | None = None
    extra: dict = field(default_factory=dict, compare=False, repr=False)

    def risk_notice(self):
        return AUTO_SNAPSHOT_RISK_NOTICE if self.auto_snapshot else ""

    def effective_target(self):
        return self.target_branch or self.branch


_PLAN_KNOWN_FIELDS = (
    "plan_id", "root", "repos", "branch", "remote", "target_branch", "schedule_kind",
    "interval_minutes", "daily_time", "auto_snapshot", "enabled", "paused", "anchor_at",
    "next_run_at", "last_run_at", "last_trigger", "last_summary", "last_results",
    "last_skip_reason", "last_skip_at", "last_slot", "generation", "running_lease",
    "running_trigger", "running_started_at",
)


def validate_plan(plan):
    if not isinstance(plan, ScheduledPlan):
        raise ScheduleError("计划对象类型无效")
    if not isinstance(plan.plan_id, str) or not _PLAN_ID_RE.fullmatch(plan.plan_id):
        raise ScheduleError(f"计划标识无效：{plan.plan_id!r}（仅允许字母、数字、点、下划线和连字符）")
    if not isinstance(plan.root, str) or not plan.root or _has_control(plan.root):
        raise ScheduleError("计划字段 root 无效：不能为空且不能包含控制字符")
    if "\\" in plan.root and os.name != "nt":
        raise ScheduleError(f"计划字段 root 无效：路径必须已规范化 · {plan.root}")
    if not Path(plan.root).is_absolute():
        raise ScheduleError(f"计划字段 root 无效：必须为绝对路径 · {plan.root}")
    if os.path.normpath(plan.root) != plan.root:
        raise ScheduleError(f"计划字段 root 无效：路径必须已规范化 · {plan.root}")
    try:
        if Path(plan.root).is_symlink():
            raise ScheduleError(f"计划字段 root 无效：工作区根目录不能是符号链接 · {plan.root}")
    except OSError:
        pass
    validate_repo_keys(plan.repos if isinstance(plan.repos, (list, tuple)) else None)
    if not isinstance(plan.repos, tuple):
        raise ScheduleError("计划字段 repos 无效：必须为相对路径元组")
    _validate_branch_name(plan.branch, "branch")
    _validate_remote_name(plan.remote)
    if not isinstance(plan.target_branch, str) or _has_control(plan.target_branch):
        raise ScheduleError("计划字段 target_branch 无效")
    if plan.target_branch:
        _validate_branch_name(plan.target_branch, "target_branch")
    if plan.schedule_kind not in ("interval", "daily"):
        raise ScheduleError(f"调度方式无效：{plan.schedule_kind!r}（仅支持 interval 或 daily）")
    if type(plan.interval_minutes) is not int or plan.interval_minutes <= 0:
        raise ScheduleError("间隔时间无效：必须为正整数分钟")
    validate_daily_time(plan.daily_time)
    for name in ("auto_snapshot", "enabled", "paused"):
        if type(getattr(plan, name)) is not bool:
            raise ScheduleError(f"计划字段 {name} 无效：必须为布尔值")
    if plan.paused and not plan.enabled:
        raise ScheduleError("计划状态无效：未启用的计划不能处于暂停状态")
    for name in ("anchor_at", "next_run_at", "last_run_at", "last_skip_at", "running_started_at"):
        _ensure_finite_number(getattr(plan, name), name)
    if (not plan.enabled or plan.paused) and plan.next_run_at is not None:
        raise ScheduleError("计划状态无效：未启用或已暂停的计划不应设置下次执行时间")
    if not isinstance(plan.last_trigger, str) or plan.last_trigger not in ("", TRIGGER_SCHEDULED, TRIGGER_MANUAL):
        raise ScheduleError(f"上次触发方式无效：{plan.last_trigger!r}")
    if not isinstance(plan.last_summary, str):
        raise ScheduleError("计划字段 last_summary 无效：必须为字符串")
    if not isinstance(plan.last_results, (list, tuple)) or any(not isinstance(x, dict) for x in plan.last_results):
        raise ScheduleError("计划字段 last_results 无效：必须为结果对象列表")
    if not isinstance(plan.last_skip_reason, str):
        raise ScheduleError("计划字段 last_skip_reason 无效：必须为字符串")
    if not isinstance(plan.last_slot, str) or not isinstance(plan.running_lease, str) or not isinstance(plan.running_trigger, str):
        raise ScheduleError("计划运行状态字段无效")
    if plan.running_trigger not in ("", TRIGGER_SCHEDULED, TRIGGER_MANUAL):
        raise ScheduleError(f"运行中触发方式无效：{plan.running_trigger!r}")
    if type(plan.generation) is not int or plan.generation < 0:
        raise ScheduleError("计划字段 generation 无效：必须为非负整数")
    if not isinstance(plan.extra, dict):
        raise ScheduleError("计划字段 extra 无效：必须为对象")
    sensitive = _find_sensitive_keys(plan.extra)
    if sensitive:
        raise ScheduleError("计划包含不允许保存的凭据类字段：" + "、".join(sensitive))
    return plan


def new_plan(root, repos, branch, remote="origin", *, plan_id="", target_branch="",
             schedule_kind="interval", interval_minutes=60, daily_time="09:00",
             auto_snapshot=False, enabled=False, paused=False, **extra):
    """构造并校验新计划；默认关闭（enabled=False、auto_snapshot=False）。"""
    root_text = os.path.normpath(str(root))
    keys = [_normalize_rel_key(item) for item in (repos or ())]
    if not isinstance(repos, (list, tuple)):
        raise ScheduleError("计划字段 repos 无效：必须为相对路径列表")
    plan = ScheduledPlan(
        plan_id=plan_id or secrets.token_hex(8),
        root=root_text,
        repos=tuple(keys),
        branch=str(branch),
        remote=str(remote),
        target_branch=str(target_branch or ""),
        schedule_kind=schedule_kind,
        interval_minutes=interval_minutes,
        daily_time=daily_time,
        auto_snapshot=auto_snapshot,
        enabled=enabled,
        paused=paused,
        extra=dict(extra),
    )
    return validate_plan(plan)


def plan_to_dict(plan):
    validate_plan(plan)
    data = {
        "plan_id": plan.plan_id,
        "root": plan.root,
        "repos": list(plan.repos),
        "branch": plan.branch,
        "remote": plan.remote,
        "target_branch": plan.target_branch,
        "schedule_kind": plan.schedule_kind,
        "interval_minutes": plan.interval_minutes,
        "daily_time": plan.daily_time,
        "auto_snapshot": plan.auto_snapshot,
        "enabled": plan.enabled,
        "paused": plan.paused,
        "anchor_at": plan.anchor_at,
        "next_run_at": plan.next_run_at,
        "last_run_at": plan.last_run_at,
        "last_trigger": plan.last_trigger,
        "last_summary": plan.last_summary,
        "last_results": [dict(item) for item in plan.last_results],
        "last_skip_reason": plan.last_skip_reason,
        "last_skip_at": plan.last_skip_at,
        "last_slot": plan.last_slot,
        "generation": plan.generation,
        "running_lease": plan.running_lease,
        "running_trigger": plan.running_trigger,
        "running_started_at": plan.running_started_at,
    }
    for key, value in plan.extra.items():
        if key not in data:
            data[key] = value
    sensitive = _find_sensitive_keys(data)
    if sensitive:
        raise ScheduleError("计划包含不允许保存的凭据类字段：" + "、".join(sensitive))
    return data


def plan_from_dict(data):
    if not isinstance(data, dict):
        raise ScheduleError("计划数据格式无效：必须为 JSON 对象")
    sensitive = _find_sensitive_keys(data)
    if sensitive:
        raise ScheduleError("计划包含不允许保存的凭据类字段：" + "、".join(sensitive))
    unknown = {key: value for key, value in data.items() if key not in _PLAN_KNOWN_FIELDS}
    defaults = {
        "plan_id": "", "root": "", "repos": (), "branch": "", "remote": "origin",
        "target_branch": "", "schedule_kind": "interval", "interval_minutes": 60,
        "daily_time": "09:00", "auto_snapshot": False, "enabled": False, "paused": False,
        "anchor_at": None, "next_run_at": None, "last_run_at": None, "last_trigger": "",
        "last_summary": "", "last_results": (), "last_skip_reason": "", "last_skip_at": None,
        "last_slot": "", "generation": 0, "running_lease": "", "running_trigger": "",
        "running_started_at": None,
    }
    values = {}
    for key, default in defaults.items():
        value = data.get(key, default)
        if key == "repos":
            if not isinstance(value, (list, tuple)):
                raise ScheduleError("计划字段 repos 无效：必须为相对路径列表")
            value = tuple(value)
        elif key == "last_results":
            if not isinstance(value, (list, tuple)) or any(not isinstance(x, dict) for x in value):
                raise ScheduleError("计划字段 last_results 无效：必须为结果对象列表")
            value = tuple(dict(x) for x in value)
        values[key] = value
    plan = ScheduledPlan(extra=unknown, **values)
    return validate_plan(plan)


@dataclass(frozen=True)
class PlanLoadResult:
    plans: tuple
    errors: tuple
    document_extra: dict = field(default_factory=dict)


def serialize_plans(plans, document_extra=None):
    entries = []
    seen = set()
    for plan in plans:
        validate_plan(plan)
        if plan.plan_id in seen:
            raise ScheduleError(f"计划标识重复：{plan.plan_id}")
        seen.add(plan.plan_id)
        entries.append(plan_to_dict(plan))
    data = {"version": PLAN_STORE_VERSION, "plans": entries}
    for key, value in dict(document_extra or {}).items():
        if key in data:
            raise ScheduleError(f"计划文件扩展字段与保留字段冲突：{key}")
        data[key] = value
    sensitive = _find_sensitive_keys(data)
    if sensitive:
        raise ScheduleError("计划文件包含不允许保存的凭据类字段：" + "、".join(sensitive))
    try:
        json.dumps(data, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ScheduleError(f"计划数据无法序列化为 JSON：{exc}") from exc
    return data


def deserialize_plans(data):
    if isinstance(data, (bytes, bytearray)):
        try:
            data = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            return PlanLoadResult((), (f"计划文件损坏：无法按 UTF-8 解码 · {exc}",), {})
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError) as exc:
            return PlanLoadResult((), (f"计划文件损坏，无法解析 JSON：{exc}",), {})
    if not isinstance(data, dict):
        return PlanLoadResult((), ("计划文件格式无效：根节点必须为 JSON 对象",), {})
    if "version" not in data:
        return PlanLoadResult((), ("计划文件缺少版本号，无法读取",), {})
    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        return PlanLoadResult((), (f"计划文件版本号无效：{version!r}",), {})
    if version != PLAN_STORE_VERSION:
        return PlanLoadResult(
            (),
            (f"计划文件版本 {version} 不受支持，当前仅支持版本 {PLAN_STORE_VERSION}",),
            {},
        )
    raw_plans = data.get("plans", [])
    if not isinstance(raw_plans, list):
        return PlanLoadResult((), ("计划文件格式无效：plans 必须为列表",), {})
    plans = []
    errors = []
    seen = set()
    for index, raw in enumerate(raw_plans):
        try:
            plan = plan_from_dict(raw)
            if plan.plan_id in seen:
                raise ScheduleError(f"计划标识重复：{plan.plan_id}")
            seen.add(plan.plan_id)
            plans.append(plan)
        except ScheduleError as exc:
            errors.append(f"第 {index + 1} 个计划无效：{exc}")
    document_extra = {key: value for key, value in data.items() if key not in ("version", "plans")}
    return PlanLoadResult(tuple(plans), tuple(errors), document_extra)


class PlanFileStore:
    """JSON 计划文件存储：原子写入、权限收紧、损坏/旧版本拒绝静默覆盖。"""

    def __init__(self, path):
        self.path = Path(path)
        self.load_errors = ()
        self.document_extra = {}
        self._blocked = False
        self._lock = threading.RLock()

    def load(self):
        with self._lock:
            self.load_errors = ()
            self.document_extra = {}
            self._blocked = False
            try:
                if self.path.is_symlink() or (self.path.exists() and relay.linked(self.path)):
                    error = f"计划文件是符号链接，已拒绝读取：{self.path}"
                    self.load_errors = (error,)
                    self._blocked = True
                    return PlanLoadResult((), (error,), {})
                if not self.path.exists():
                    return PlanLoadResult((), (), {})
                text = self.path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                error = f"无法读取计划文件：{exc}"
                self.load_errors = (error,)
                self._blocked = True
                return PlanLoadResult((), (error,), {})
            result = deserialize_plans(text)
            self.load_errors = result.errors
            self.document_extra = dict(result.document_extra)
            self._blocked = bool(result.errors)
            return result

    def clear_load_errors(self):
        with self._lock:
            self._blocked = False
            self.load_errors = ()

    def save(self, plans, *, overwrite_load_errors=False):
        with self._lock:
            if self._blocked and not overwrite_load_errors:
                raise ScheduleError(
                    "计划文件加载时存在错误，为避免覆盖原文件已拒绝保存；请先备份并显式确认覆盖"
                )
            try:
                if self.path.is_symlink() or (self.path.exists() and relay.linked(self.path)):
                    raise ScheduleError(f"计划文件是符号链接，已拒绝写入：{self.path}")
            except OSError as exc:
                raise ScheduleError(f"检查计划文件失败：{exc}") from exc
            data = serialize_plans(tuple(plans), self.document_extra)
            text = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
            parent = self.path.parent
            tmp_path = None
            try:
                parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(prefix=".scheduled-sync-", suffix=".tmp", dir=str(parent))
                tmp_path = Path(tmp_name)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(text)
                    stream.flush()
                    os.fsync(stream.fileno())
                if os.name != "nt":
                    os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, self.path)
                tmp_path = None
                if os.name != "nt":
                    try:
                        directory_fd = os.open(str(parent), os.O_RDONLY)
                        try:
                            os.fsync(directory_fd)
                        finally:
                            os.close(directory_fd)
                    except OSError:
                        pass
            except ScheduleError:
                raise
            except OSError as exc:
                raise ScheduleError(f"保存计划文件失败：{exc}") from exc
            finally:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
            if overwrite_load_errors:
                self._blocked = False
                self.load_errors = ()


class MemoryPlanStore:
    """可注入的内存计划存储，便于测试调度与持久化顺序。"""

    def __init__(self, initial=(), *, document_extra=None):
        self._data = serialize_plans(tuple(initial), document_extra)
        self.load_errors = ()
        self.document_extra = dict(document_extra or {})
        self._blocked = False
        self._lock = threading.RLock()
        self.save_count = 0
        self.load_count = 0

    def load(self):
        with self._lock:
            self.load_count += 1
            result = deserialize_plans(json.loads(json.dumps(self._data, ensure_ascii=False)))
            self.load_errors = result.errors
            self.document_extra = dict(result.document_extra)
            self._blocked = bool(result.errors)
            return result

    def clear_load_errors(self):
        with self._lock:
            self._blocked = False
            self.load_errors = ()

    def save(self, plans, *, overwrite_load_errors=False):
        with self._lock:
            if self._blocked and not overwrite_load_errors:
                raise ScheduleError(
                    "计划存储加载时存在错误，为避免覆盖原数据已拒绝保存；请先显式确认覆盖"
                )
            data = serialize_plans(tuple(plans), self.document_extra)
            self._data = data
            self.save_count += 1
            if overwrite_load_errors:
                self._blocked = False
                self.load_errors = ()


def default_plan_path():
    return Path.home() / ".reporelay" / "scheduled-sync.json"


class SystemClock:
    def now(self):
        return time.time()


_EPOCH_NAIVE = datetime(1970, 1, 1)
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)


class LocalTime:
    """本地日历时间换算；默认系统本地时区，可注入 tzinfo 或假对象用于测试。"""

    def __init__(self, tz=None):
        self.tz = tz

    def to_local_datetime(self, timestamp):
        timestamp = float(timestamp)
        try:
            if self.tz is not None:
                return datetime.fromtimestamp(timestamp, self.tz)
            return datetime.fromtimestamp(timestamp)
        except (OSError, OverflowError, ValueError):
            # Windows 无法转换 1970 年前的负时间戳；回退用标准偏移近似，仅作为异常路径。
            if self.tz is not None:
                return (_EPOCH_UTC + timedelta(seconds=timestamp)).astimezone(self.tz)
            return (_EPOCH_NAIVE + timedelta(seconds=timestamp)) - timedelta(seconds=time.timezone)

    def _to_timestamp(self, value):
        try:
            return value.timestamp()
        except (OSError, OverflowError, ValueError):
            # Windows CRT 拒绝 1970 年前后的本地时间；标准偏移仅用于平台无法表示的范围。
            if value.tzinfo is not None:
                return (value.astimezone(timezone.utc) - _EPOCH_UTC).total_seconds()
            return (value - _EPOCH_NAIVE).total_seconds() + time.timezone

    def _daily_candidates(self, day, hour, minute):
        def matches(timestamp):
            back = self.to_local_datetime(timestamp)
            return (back.year, back.month, back.day, back.hour, back.minute) == (
                day.year, day.month, day.day, hour, minute)

        if self.tz is not None:
            c0 = datetime(day.year, day.month, day.day, hour, minute, tzinfo=self.tz, fold=0)
            c1 = datetime(day.year, day.month, day.day, hour, minute, tzinfo=self.tz, fold=1)
        else:
            c0 = datetime(day.year, day.month, day.day, hour, minute, fold=0)
            c1 = datetime(day.year, day.month, day.day, hour, minute, fold=1)
        ts0, ts1 = self._to_timestamp(c0), self._to_timestamp(c1)
        match0, match1 = matches(ts0), matches(ts1)
        if match0 and match1 and ts0 != ts1:
            return sorted({ts0, ts1})
        if match0:
            return [ts0]
        if match1:
            return [ts1]
        # 不存在的本地时间（春季跳时）：按平台/时区规范化后的时间戳，仍须严格大于 now。
        return [ts0]

    def next_daily_timestamp(self, now, hhmm):
        hour, minute = map(int, parse_daily_time(hhmm).split(":"))
        now = float(now)
        base = self.to_local_datetime(now)
        for offset in range(0, 5):
            day = (base.date() + timedelta(days=offset))
            for candidate in self._daily_candidates(day, hour, minute):
                if candidate > now:
                    return candidate
        raise ScheduleError(f"无法计算下一个每日执行时间：{hhmm}")


def parse_daily_time(value):
    if not isinstance(value, str) or not _DAILY_RE.fullmatch(value.strip()):
        raise ScheduleError(f"每日执行时间无效：{value!r}（需为 00:00–23:59 的 HH:MM）")
    return value.strip()


def next_interval_time(now, anchor, interval_seconds):
    now = float(now)
    anchor = float(anchor)
    interval_seconds = int(interval_seconds)
    if interval_seconds <= 0:
        raise ScheduleError("间隔时间无效：必须为正整数分钟")
    if anchor > now:
        candidate = anchor + interval_seconds
    else:
        steps = int((now - anchor) // interval_seconds) + 1
        candidate = anchor + steps * interval_seconds
    while candidate <= now:
        candidate += interval_seconds
    return float(candidate)


def next_daily_time(now, hhmm, local_time=None):
    helper = local_time or LocalTime()
    return float(helper.next_daily_timestamp(float(now), parse_daily_time(hhmm)))


def compute_next_run(plan, now, local_time=None):
    if not plan.enabled or plan.paused:
        return None
    now = float(now)
    if plan.schedule_kind == "interval":
        anchor = plan.anchor_at if plan.anchor_at is not None else now
        return next_interval_time(now, anchor, int(plan.interval_minutes) * 60)
    return next_daily_time(now, plan.daily_time, local_time)


@dataclass(frozen=True)
class WorkspaceScope:
    root: Path
    children: tuple = ()
    ignored: frozenset = frozenset()
    workspace_repos: tuple | None = None

    def __post_init__(self):
        object.__setattr__(self, "root", Path(self.root))
        object.__setattr__(self, "children", tuple(Path(x) for x in self.children))
        object.__setattr__(self, "ignored", frozenset(str(x) for x in self.ignored))
        if self.workspace_repos is not None:
            object.__setattr__(self, "workspace_repos",
                               tuple(_normalize_rel_key(x) for x in self.workspace_repos))


@dataclass(frozen=True)
class RunContext:
    plan_id: str
    trigger: str
    due_at: float | None
    slot_id: str
    generation: int
    lease_id: str
    now: float = 0.0


@dataclass(frozen=True)
class RunLease:
    plan_id: str
    lease_id: str
    generation: int
    slot_id: str
    trigger: str
    started_at: float


@dataclass(frozen=True)
class ScheduledRepoResult:
    repo_key: str
    path: Path
    name: str
    mode: str
    branch: str
    remote: str
    target: str
    category: str
    action: str
    reason: str
    suggestion: str
    detail: str
    commit: str = ""
    upstream: str = ""
    snapshot_commit: str = ""
    remote_verified: bool = False
    ahead: int = 0
    behind: int = 0
    changed_count: int = 0
    excluded_count: int = 0
    started_at: float = 0.0
    finished_at: float = 0.0
    stage: str = STAGE_EXECUTE

    @property
    def operation(self):
        return APP_OPERATIONS.get(self.mode, self.mode)

    @property
    def preview_failed(self):
        return False

    @property
    def execution_failed(self):
        return self.category in (RESULT_CONFLICT, RESULT_FAILED)

    @property
    def preview_result(self):
        return ""

    @property
    def execution_result(self):
        parts = [self.category, self.action]
        first = _first_line(self.reason)
        if first and first not in parts:
            parts.append(first)
        return " · ".join(part for part in parts if part)

    def to_app_dict(self):
        return {
            "path": Path(self.path),
            "name": self.name,
            "mode": self.mode,
            "operation": self.operation,
            "stage": self.stage,
            "category": self.category,
            "reason": self.reason,
            "suggestion": self.suggestion,
            "detail": self.detail,
            "preview_result": self.preview_result,
            "execution_result": self.execution_result,
            "preview_failed": self.preview_failed,
            "execution_failed": self.execution_failed,
            "commit": self.commit,
        }


@dataclass(frozen=True)
class ScheduledBatchResult:
    plan_id: str
    mode: str
    trigger: str
    root: Path
    started_at: float
    finished_at: float
    items: tuple = ()
    unselected: tuple = ()
    message: str = ""
    slot_id: str = ""
    generation: int = 0
    lease_id: str = ""

    def __post_init__(self):
        object.__setattr__(self, "root", Path(self.root))
        object.__setattr__(self, "items", tuple(self.items))
        object.__setattr__(self, "unselected", tuple(self.unselected))

    @property
    def operation(self):
        return APP_OPERATIONS.get(self.mode, self.mode)

    @property
    def trigger_label(self):
        return TRIGGER_LABELS.get(self.trigger, self.trigger)

    @property
    def total(self):
        return len(self.items)

    @property
    def counts(self):
        counts = {category: 0 for category in RESULT_CATEGORIES}
        for item in self.items:
            counts[item.category] = counts.get(item.category, 0) + 1
        return counts

    @property
    def success_count(self):
        return self.counts[RESULT_SUCCESS]

    @property
    def noop_count(self):
        return self.counts[RESULT_NOOP]

    @property
    def skipped_count(self):
        return self.counts[RESULT_SKIPPED]

    @property
    def conflict_count(self):
        return self.counts[RESULT_CONFLICT]

    @property
    def failed_count(self):
        return self.counts[RESULT_FAILED]

    @property
    def problem_count(self):
        counts = self.counts
        return counts[RESULT_SKIPPED] + counts[RESULT_CONFLICT] + counts[RESULT_FAILED]

    @property
    def unselected_count(self):
        return len(self.unselected)

    @property
    def all_success(self):
        if self.total <= 0 or self.unselected:
            return False
        return all(item.category in (RESULT_SUCCESS, RESULT_NOOP) for item in self.items)

    def summary_text(self):
        counts = self.counts
        body = (
            f"{self.operation}（{self.trigger_label}） · 成功 {counts[RESULT_SUCCESS]} 个"
            f" · 无需同步 {counts[RESULT_NOOP]} 个 · 跳过 {counts[RESULT_SKIPPED]} 个"
            f" · 冲突 {counts[RESULT_CONFLICT]} 个 · 失败 {counts[RESULT_FAILED]} 个"
            f" · 共 {self.total} 个仓库"
        )
        if self.unselected:
            body += f" · 未选定 {len(self.unselected)} 个"
        if self.message:
            body += f" · {self.message}"
        return body

    def to_app_dict(self):
        return {
            "mode": self.mode,
            "operation": self.operation,
            "trigger": self.trigger,
            "trigger_label": self.trigger_label,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "root": Path(self.root),
            "summary": self.summary_text(),
            "counts": self.counts,
            "total": self.total,
            "unselected": list(self.unselected),
            "items": [item.to_app_dict() for item in self.items],
        }


def _ignored_index(scope, root):
    keys = set()
    paths = set()
    root_norm = os.path.normpath(str(root))
    for raw in scope.ignored:
        text = str(raw)
        if not text:
            continue
        candidate = Path(text)
        if candidate.is_absolute():
            paths.add(os.path.normpath(text))
            try:
                rel = os.path.relpath(os.path.normpath(text), root_norm)
                if rel != os.pardir and not rel.startswith(os.pardir + os.sep):
                    keys.add(_normalize_rel_key(rel.replace(os.sep, "/")))
            except ValueError:
                pass
        else:
            keys.add(_normalize_rel_key(text))
    return keys, paths


def _is_ignored(key, path, ignored_keys, ignored_paths):
    if key in ignored_keys:
        return True
    normalized = os.path.normpath(str(path))
    if normalized in ignored_paths:
        return True
    for raw in ignored_paths:
        try:
            if os.path.normpath(raw) == normalized:
                return True
        except OSError:
            continue
    return False


def _safe_repo_path(root, key):
    normalized = _normalize_rel_key(key)
    if normalized == ".":
        return Path(root)
    if normalized.startswith("/") or ".." in normalized.split("/"):
        raise ScheduleError(f"仓库键越界：{key}")
    root_path = Path(os.path.normpath(str(root)))
    target = root_path / normalized
    try:
        root_abs = os.path.abspath(str(root_path))
        target_abs = os.path.abspath(str(target))
        if os.path.commonpath([root_abs, target_abs]) != root_abs:
            raise ScheduleError(f"仓库键越界：{key}")
    except ValueError as exc:
        raise ScheduleError(f"仓库键越界：{key}") from exc
    return target


def _workspace_status(path):
    raw = relay.run(path, "status", "--porcelain=v1", "-z", "--no-renames",
                    "--ignore-submodules=none", "--untracked-files=normal")
    entries = [entry for entry in raw.split("\0") if entry]
    return bool(entries), entries


def _ahead_behind(path, head, upstream):
    if head and upstream:
        if head == upstream:
            return 0, 0
        out = relay.run(path, "rev-list", "--left-right", "--count", f"{head}...{upstream}")
        parts = out.split()
        if len(parts) != 2:
            raise Stop("无法计算本地与远端的提交差异")
        return int(parts[0]), int(parts[1])
    if upstream and not head:
        return 0, int(relay.run(path, "rev-list", "--count", upstream))
    if head and not upstream:
        return int(relay.run(path, "rev-list", "--count", head)), 0
    return 0, 0


def _classify_git_failure(prefix, exc, identity=None):
    raw = _redact(str(exc).strip(), identity)
    low = raw.lower()
    if any(hint in low for hint in _AUTH_HINTS):
        return (
            RESULT_FAILED,
            f"{prefix}：需要授权或凭证不可用 · {_first_line(raw)}",
            "检查账号凭证、SSH 私钥、gh 登录与远端权限后手动重试；定时同步不会弹出交互授权",
        )
    if any(hint in low for hint in _NETWORK_HINTS):
        return (
            RESULT_FAILED,
            f"{prefix}：网络错误或远端不可达 · {_first_line(raw)}",
            "检查网络连接与远端地址后重试；其他仓库不受影响",
        )
    if any(hint in low for hint in _PUSH_REJECT_HINTS):
        return (
            RESULT_FAILED,
            f"{prefix}：推送被远端拒绝（未使用强推）· {_first_line(raw)}",
            "本地提交已保留，请手动整合远端或检查分支保护后重试",
        )
    if "推送前复核发现" in raw or "超过 10 MiB" in raw:
        return (
            RESULT_SKIPPED,
            f"{prefix}：{_first_line(raw)}",
            "请人工处理待推送提交中的大文件后重试；不会自动改写历史",
        )
    return (
        RESULT_FAILED,
        f"{prefix} · {_first_line(raw) or raw}",
        "查看详情并排查该仓库问题后手动试跑",
    )


def _verify_remote_tip(repo, expected, identity):
    ref = "refs/heads/" + repo.target
    tip = relay.run(repo.path, "ls-remote", "--refs", repo.remote, ref, key=identity).split()
    return bool(tip) and tip[0] == expected


def _fast_forward_only(repo, upstream, children):
    path = repo.path
    if relay.inspect(path) != repo:
        raise Stop("快进前仓库变化，请重新运行")
    relay.check_children(path, children, upstream)
    if not repo.head:
        raise Stop("本地尚无提交，未自动快进")
    if repo.head == upstream:
        return repo.head
    left, right = map(int, relay.run(path, "rev-list", "--left-right", "--count",
                                     f"{repo.head}...{upstream}").split())
    if left or not right:
        raise Stop("本地与远端不是单向落后，未自动快进")
    if not relay.run(path, "merge-base", repo.head, upstream, optional=True):
        raise Stop("两端没有共同历史，未自动快进")
    incoming = relay.run(path, "diff", "--name-status", "--no-renames", "-z",
                         repo.head, upstream).split("\0")
    relay.guard_worktrees(path, incoming[1::2])
    for kind, name in zip(incoming[::2], incoming[1::2]):
        if kind != "A":
            continue
        if os.path.lexists(path / name):
            raise Stop(f"远端新增路径与本地文件重叠 · {name}")
        for parent in Path(name).parents:
            if parent != Path(".") and os.path.lexists(path / parent) and (
                    relay.linked(path / parent) or not (path / parent).is_dir()):
                raise Stop(f"远端新增路径与本地文件重叠 · {parent}")
    if relay.run(path, "status", "--porcelain", "-z", "-uno", "--ignore-submodules=none"):
        raise Stop("快进前暂存区或已跟踪文件仍有变化")
    if relay.inspect(path) != repo:
        raise Stop("快进前仓库变化，请重新运行")
    try:
        relay.run(path, "-c", "rerere.enabled=false", "-c", f"branch.{repo.branch}.mergeOptions=",
                  "merge", "--ff-only", "--no-edit", "--commit", "--no-autostash",
                  "--no-overwrite-ignore", "--no-rerere-autoupdate", upstream)
    except Stop as exc:
        git_dir_merge = path / ".git" / "MERGE_HEAD"
        if git_dir_merge.exists():
            raise relay.merge_issue(path, exc) from exc
        raise
    head = relay.run(path, "rev-parse", "HEAD")
    if head != upstream:
        raise Stop("快进更新后 HEAD 不匹配，请手动检查")
    return head


def _is_snapshot_blocked(text):
    return any(hint in str(text) for hint in _SNAPSHOT_BLOCK_HINTS)


def _classify_snapshot_failure(exc, identity=None):
    raw = str(exc).strip()
    if _is_snapshot_blocked(raw):
        return (
            RESULT_SKIPPED,
            f"自动快照被阻止 · {_first_line(raw)}",
            "整理暂存区或处理阻止原因后重试；定时同步未提交任何改动",
        )
    return _classify_git_failure("自动快照失败", exc, identity)


def _format_skipped(skipped, limit=30):
    if not skipped:
        return []
    lines = []
    for name, why in list(skipped)[:limit]:
        lines.append(f"排除项：{name} · {why}")
    if len(skipped) > limit:
        lines.append(f"其余 {len(skipped) - limit} 个排除项未列出")
    return lines


def _format_changes(changes, limit=50):
    if not changes:
        return []
    lines = []
    for name, op in list(changes)[:limit]:
        lines.append(f"变更：{op} · {name}")
    if len(changes) > limit:
        lines.append(f"其余 {len(changes) - limit} 项变更未列出")
    return lines


class _RepoExecutor:
    def __init__(self, plan, key, *, root, scope, identity_for, mode, trigger, now, clock,
                 local_time, message_prefix):
        self.plan = plan
        self.key = _normalize_rel_key(key)
        self.root = Path(root)
        self.path = _safe_repo_path(self.root, self.key)
        self.scope = scope
        self.identity_for = identity_for
        self.mode = mode
        self.trigger = trigger
        self.now = float(now)
        self.clock = clock
        self.local_time = local_time or LocalTime()
        self.message_prefix = message_prefix
        self.branch = plan.branch
        self.remote = plan.remote
        self.target = plan.effective_target()
        self.ident = None

    def finish(self, category, action, reason, suggestion, *, detail_lines=(), commit="",
               upstream="", snapshot_commit="", remote_verified=False, ahead=0, behind=0,
               changed_count=0, excluded_count=0):
        finished = self.clock.now() if self.clock is not None else self.now
        reason_text = _redact(reason, self.ident)
        suggestion_text = _redact(suggestion, self.ident)
        lines = [
            f"仓库：{self.path}",
            f"目标：{self.branch} ↔ {self.remote}/{self.target}",
            f"结果：{category} · {action}",
        ]
        if commit:
            lines.append(f"提交：{commit}")
        if upstream:
            lines.append(f"已获取远端：{upstream}")
        if snapshot_commit:
            lines.append(f"本地快照：{snapshot_commit}")
        if ahead or behind:
            lines.append(f"提交差异：本地领先 {ahead}，远端领先 {behind}")
        lines.append(f"原因：{reason_text}")
        if suggestion_text:
            lines.append(f"建议：{suggestion_text}")
        lines.extend(line for line in detail_lines if line)
        detail = _redact("\n".join(lines), self.ident)
        return ScheduledRepoResult(
            repo_key=self.key,
            path=self.path,
            name="根仓库" if self.key == "." else self.key,
            mode=self.mode,
            branch=self.branch,
            remote=self.remote,
            target=self.target,
            category=category,
            action=action,
            reason=reason_text,
            suggestion=suggestion_text,
            detail=detail,
            commit=commit or "",
            upstream=upstream or "",
            snapshot_commit=snapshot_commit or "",
            remote_verified=bool(remote_verified),
            ahead=int(ahead or 0),
            behind=int(behind or 0),
            changed_count=int(changed_count or 0),
            excluded_count=int(excluded_count or 0),
            started_at=self.now,
            finished_at=finished,
        )

    def _snapshot_message(self):
        try:
            stamp = self.local_time.to_local_datetime(self.now).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            stamp = str(int(self.now))
        return f"{self.message_prefix} {stamp}"

    def run(self):
        ignored_keys, ignored_paths = _ignored_index(self.scope, self.root)
        if _is_ignored(self.key, self.path, ignored_keys, ignored_paths):
            return self.finish(
                RESULT_SKIPPED, ACTION_SKIP, "仓库已被忽略，跳过定时同步",
                "如需同步，请在「已忽略」中恢复显示并重新扫描后更新计划",
            )
        if self.scope.workspace_repos is not None:
            ready_keys = frozenset(self.scope.workspace_repos)
            if self.key not in ready_keys:
                return self.finish(
                    RESULT_SKIPPED, ACTION_SKIP,
                    "仓库不在当前工作区已扫描就绪仓库列表（缺失、未就绪或地址清单不匹配），已跳过定时同步",
                    "请重新扫描当前工作区、核对地址清单或更新计划后再试；定时同步不会向未就绪仓库写入",
                    detail_lines=[f"当前就绪仓库数：{len(ready_keys)}"],
                )
        if relay.linked(self.path):
            return self.finish(
                RESULT_SKIPPED, ACTION_SKIP, "仓库路径是链接或重解析点，已跳过",
                "请确认仓库路径并重新扫描后更新计划",
            )
        if not self.path.exists():
            return self.finish(
                RESULT_SKIPPED, ACTION_SKIP, "仓库目录不存在，已跳过",
                "请重新扫描工作区并更新计划中选择的仓库",
            )
        if not self.path.is_dir():
            return self.finish(
                RESULT_SKIPPED, ACTION_SKIP, "仓库路径不是目录，已跳过",
                "请重新扫描工作区并更新计划中选择的仓库",
            )
        if not (self.path / ".git").exists():
            return self.finish(
                RESULT_SKIPPED, ACTION_SKIP, "路径不是 Git 仓库或仓库目录缺失，已跳过",
                "请确认仓库存在并重新扫描后更新计划",
            )

        try:
            repo = relay.inspect(self.path)
        except MergeConflict as exc:
            return self.finish(
                RESULT_CONFLICT, ACTION_SKIP,
                _first_line(str(exc)) or "存在未解决合并冲突",
                "请先人工解决合并冲突并完成合并（提交），或放弃合并（保留改动）；定时同步不会自动重试未解决冲突",
                detail_lines=[f"诊断：{exc}"],
            )
        except MergePending as exc:
            return self.finish(
                RESULT_SKIPPED, ACTION_SKIP,
                _first_line(str(exc)) or "合并待提交",
                "请核对后执行 git merge --continue；定时同步不会自动继续未完成的合并",
                detail_lines=[f"诊断：{exc}"],
            )
        except NoRemote as exc:
            return self.finish(
                RESULT_SKIPPED, ACTION_SKIP,
                _first_line(str(exc)) or "未配置远端",
                "请配置上游分支或 origin，并更新定时计划后再试",
                detail_lines=[f"诊断：{exc}"],
            )
        except Stop as exc:
            raw = str(exc).strip()
            if any(hint in raw for hint in _INSPECT_SKIP_HINTS):
                return self.finish(
                    RESULT_SKIPPED, ACTION_SKIP,
                    _first_line(raw) or "仓库状态不满足自动同步条件",
                    "按原因手动处理该仓库后重新试跑定时同步",
                    detail_lines=[f"诊断：{raw}"],
                )
            category, reason, suggestion = _classify_git_failure("读取仓库状态失败", exc, self.ident)
            return self.finish(category, ACTION_FAILED, reason, suggestion,
                               detail_lines=[f"诊断：{raw}"])
        except Exception as exc:
            return self.finish(
                RESULT_FAILED, ACTION_FAILED, f"读取仓库状态异常：{exc}",
                "查看详情并排查该仓库问题后重试",
                detail_lines=[f"诊断：{exc!r}"],
            )

        self.branch, self.remote, self.target = repo.branch, repo.remote, repo.target
        if (repo.branch != self.plan.branch or repo.remote != self.plan.remote
                or repo.target != self.plan.effective_target()):
            return self.finish(
                RESULT_SKIPPED, ACTION_SKIP,
                f"目标变化：当前 {repo.branch} ↔ {repo.remote}/{repo.target}，"
                f"计划 {self.plan.branch} ↔ {self.plan.remote}/{self.plan.effective_target()}",
                "重新扫描并更新定时计划的分支、远端或目标分支后再同步",
                detail_lines=[f"当前仓库：{repo}"],
            )

        try:
            self.ident = self.identity_for(repo) if self.identity_for is not None else relay.Identity("", "", frozenset())
            if self.ident is None:
                self.ident = relay.Identity("", "", frozenset())
            self.ident.check()
        except Stop as exc:
            raw = _redact(str(exc).strip(), self.ident)
            return self.finish(
                RESULT_FAILED, ACTION_FAILED,
                f"需要授权或凭证不可用 · {_first_line(raw)}",
                "检查账号凭证、SSH 私钥、gh 登录与远端权限后手动重试；定时同步不会弹出交互授权",
                detail_lines=[f"诊断：{raw}"],
            )
        except Exception as exc:
            return self.finish(
                RESULT_FAILED, ACTION_FAILED, f"凭证检查异常：{exc}",
                "检查账号凭证配置后重试",
                detail_lines=[f"诊断：{exc!r}"],
            )

        try:
            upstream = relay.fetch(repo, self.ident, allow_new=True)
        except Stop as exc:
            category, reason, suggestion = _classify_git_failure("获取远端失败", exc, self.ident)
            return self.finish(category, ACTION_FAILED, reason, suggestion,
                               detail_lines=[f"诊断：{exc}"])
        except Exception as exc:
            return self.finish(
                RESULT_FAILED, ACTION_FAILED, f"获取远端异常：{exc}",
                "检查网络连接与远端地址后重试；其他仓库不受影响",
                detail_lines=[f"诊断：{exc!r}"],
            )

        try:
            dirty, status_entries = _workspace_status(self.path)
        except Stop as exc:
            category, reason, suggestion = _classify_git_failure("读取工作区状态失败", exc, self.ident)
            return self.finish(category, ACTION_FAILED, reason, suggestion,
                               upstream=upstream, detail_lines=[f"诊断：{exc}"])
        try:
            ahead, behind = _ahead_behind(self.path, repo.head, upstream)
        except Stop as exc:
            category, reason, suggestion = _classify_git_failure("计算提交差异失败", exc, self.ident)
            return self.finish(category, ACTION_FAILED, reason, suggestion,
                               upstream=upstream, detail_lines=[f"诊断：{exc}"])

        if not repo.head and upstream:
            return self.finish(
                RESULT_SKIPPED, ACTION_SKIP,
                "本地尚无提交（未出生分支），远端已有提交，未自动快进",
                "请手动初始化并整合远端分支后重试；定时同步不会创建分支初始化",
                upstream=upstream, ahead=ahead, behind=behind,
                detail_lines=[f"诊断：本地 HEAD 为空，远端 {upstream}"],
            )

        if repo.head and upstream and ahead > 0 and behind > 0:
            try:
                common = relay.run(self.path, "merge-base", repo.head, upstream, optional=True)
            except Stop as exc:
                category, reason, suggestion = _classify_git_failure("检查共同历史失败", exc, self.ident)
                return self.finish(category, ACTION_FAILED, reason, suggestion,
                                   upstream=upstream, ahead=ahead, behind=behind,
                                   detail_lines=[f"诊断：{exc}"])
            if not common:
                return self.finish(
                    RESULT_SKIPPED, ACTION_SKIP, "两端没有共同历史，未自动合并或强推",
                    "请人工核对远端与分支历史，解决后再试定时同步",
                    upstream=upstream, ahead=ahead, behind=behind,
                )
            return self.finish(
                RESULT_SKIPPED, ACTION_SKIP,
                f"本地与远端均有新提交（分叉：本地领先 {ahead}，远端领先 {behind}），未自动合并或强推",
                "请手动合并/变基并推送后重新启用计划；定时同步不会自动合并分叉",
                upstream=upstream, ahead=ahead, behind=behind,
            )

        status_note = []
        if dirty:
            sample = "；".join(entry[:120] for entry in status_entries[:5])
            status_note.append(f"工作区状态：{len(status_entries)} 项未提交或未跟踪（{sample}）")

        if not self.plan.auto_snapshot:
            if dirty:
                return self.finish(
                    RESULT_SKIPPED, ACTION_SKIP,
                    "工作区有未提交或未跟踪的非忽略改动，默认模式只同步已提交内容",
                    "请先提交或清理改动，或显式启用自动快照模式；定时同步不会自动提交",
                    upstream=upstream, ahead=ahead, behind=behind, commit=repo.head,
                    detail_lines=status_note,
                )
            return self._run_clean(repo, upstream, ahead, behind)

        if not dirty:
            return self._run_clean(repo, upstream, ahead, behind)

        if behind > 0:
            return self.finish(
                RESULT_SKIPPED, ACTION_SKIP,
                f"工作区有未提交改动，且远端已领先本地 {behind} 个提交；为避免分叉或自动合并，已跳过自动快照",
                "请先手动整合远端，再处理本地改动；定时自动快照不会自动合并或产生分叉",
                upstream=upstream, ahead=ahead, behind=behind, commit=repo.head,
                detail_lines=status_note,
            )
        return self._run_auto_snapshot(repo, upstream, ahead, behind, status_note)

    def _run_clean(self, repo, upstream, ahead, behind):
        if ahead == 0 and behind == 0:
            reason = "空仓库，无需同步" if not repo.head and not upstream else "本地与远端一致，无需同步"
            return self.finish(
                RESULT_NOOP, ACTION_NONE, reason, "无需操作",
                upstream=upstream, commit=repo.head, remote_verified=True,
                detail_lines=["远端核对：本地与获取到的远端提交一致"],
            )
        if behind > 0 and ahead == 0:
            try:
                head = _fast_forward_only(repo, upstream, self.scope.children)
            except (MergeConflict, MergePending) as exc:
                category = RESULT_CONFLICT
                return self.finish(
                    category, ACTION_SKIP, _first_line(str(exc)) or "快进时遇到合并冲突",
                    "请人工解决合并冲突并完成或放弃合并；定时同步不会自动合并",
                    upstream=upstream, behind=behind, detail_lines=[f"诊断：{exc}"],
                )
            except Stop as exc:
                raw = str(exc).strip()
                if any(hint in raw for hint in _CHANNEL_SKIP_HINTS):
                    return self.finish(
                        RESULT_SKIPPED, ACTION_SKIP, f"安全快进未执行：{_first_line(raw)}",
                        "请重新扫描并手动整合远端；定时同步不会自动合并分叉",
                        upstream=upstream, ahead=ahead, behind=behind, commit=repo.head,
                        detail_lines=[f"诊断：{raw}"],
                    )
                category, reason, suggestion = _classify_git_failure("安全快进失败", exc, self.ident)
                return self.finish(category, ACTION_FAILED, reason, suggestion,
                                   upstream=upstream, ahead=ahead, behind=behind,
                                   detail_lines=[f"诊断：{raw}"])
            try:
                verified = _verify_remote_tip(repo, head, self.ident)
            except Stop as exc:
                category, reason, suggestion = _classify_git_failure("快进后核对远端失败", exc, self.ident)
                return self.finish(category, ACTION_FAILED, reason, suggestion,
                                   upstream=upstream, ahead=ahead, behind=behind, commit=head,
                                   detail_lines=[f"诊断：{exc}", f"本地 HEAD 已快进至 {head}"])
            if not verified:
                return self.finish(
                    RESULT_FAILED, ACTION_FAILED,
                    "快进后远端分支与预期提交不一致，可能远端已被其他操作更新",
                    "请重新扫描并手动核对远端分支后重试；本地已停留在安全快进提交",
                    upstream=upstream, ahead=ahead, behind=behind, commit=head,
                    detail_lines=[f"本地 HEAD：{head}", f"远端核对：refs/heads/{self.target} 与 {head} 不一致"],
                )
            return self.finish(
                RESULT_SUCCESS, ACTION_FAST_FORWARD,
                f"已安全快进 {behind} 个提交至 {head[:8]}",
                "无需操作", upstream=upstream, ahead=0, behind=0, commit=head,
                remote_verified=True,
                detail_lines=[f"远端核对：refs/heads/{self.target} = {head}"],
            )
        if ahead > 0 and behind == 0:
            return self._push_existing(repo, upstream, ahead, 0)
        return self.finish(
            RESULT_SKIPPED, ACTION_SKIP,
            f"本地与远端状态不满足单向同步条件（本地领先 {ahead}，远端领先 {behind}）",
            "请手动核对分支状态后重试；定时同步不会自动合并或强推",
            upstream=upstream, ahead=ahead, behind=behind,
        )

    def _push_existing(self, repo, upstream, ahead, behind, *, excluded_count=0,
                       changed_count=0, note=""):
        children = self.scope.children
        note_lines = [note] if note else []
        try:
            push_plan = relay.preview(repo, children, self.ident, sync=False, take_snapshot=False)
        except Stop as exc:
            raw = str(exc).strip()
            if (any(hint in raw for hint in _CHANNEL_SKIP_HINTS)
                    or "未整合" in raw or "暂无提交" in raw):
                return self.finish(
                    RESULT_SKIPPED, ACTION_SKIP, f"推送前预览未通过：{_first_line(raw)}",
                    "远端或本地状态已变化，请重新试跑或手动同步",
                    upstream=upstream, ahead=ahead, behind=behind, commit=repo.head,
                    detail_lines=[f"诊断：{raw}", *note_lines],
                    changed_count=changed_count, excluded_count=excluded_count,
                )
            category, reason, suggestion = _classify_git_failure("推送前预览失败", exc, self.ident)
            return self.finish(category, ACTION_FAILED, reason, suggestion,
                               upstream=upstream, ahead=ahead, behind=behind, commit=repo.head,
                               detail_lines=[f"诊断：{raw}", *note_lines],
                               changed_count=changed_count, excluded_count=excluded_count)
        except Exception as exc:
            return self.finish(
                RESULT_FAILED, ACTION_FAILED, f"推送前预览异常：{exc}",
                "查看详情并排查该仓库问题后重试",
                upstream=upstream, detail_lines=[f"诊断：{exc!r}", *note_lines],
                changed_count=changed_count, excluded_count=excluded_count,
            )
        current_upstream = push_plan.upstream
        if current_upstream != upstream or push_plan.behind:
            return self.finish(
                RESULT_SKIPPED, ACTION_SKIP,
                "推送前复核发现远端已变化，尚未推送",
                "请重新试跑或手动同步远端更新后重试；不会强推",
                upstream=current_upstream, ahead=push_plan.ahead, behind=push_plan.behind,
                commit=push_plan.repo.head,
                detail_lines=[f"原远端：{upstream or '无'}", f"现远端：{current_upstream or '无'}",
                              *note_lines],
                changed_count=changed_count, excluded_count=excluded_count,
            )
        head = push_plan.repo.head
        if not push_plan.ahead and not push_plan.changes:
            return self.finish(
                RESULT_NOOP, ACTION_NONE, "本地与远端一致，无需推送", "无需操作",
                upstream=current_upstream, commit=head, remote_verified=True,
                detail_lines=["远端核对：本地与远端提交一致", *note_lines],
                changed_count=changed_count, excluded_count=excluded_count,
            )
        try:
            report = check_committed_large_files(push_plan.repo, current_upstream)
        except Stop as exc:
            return self.finish(
                RESULT_FAILED, ACTION_FAILED,
                f"已提交大文件检查失败 · {_first_line(str(exc))}",
                "请核对 Git 版本及本地提交对象是否完整后重试",
                commit=head, upstream=current_upstream, ahead=push_plan.ahead,
                behind=push_plan.behind, detail_lines=[f"诊断：{exc}", *note_lines],
                changed_count=changed_count, excluded_count=excluded_count,
            )
        if report.has_issues:
            return self.finish(
                RESULT_SKIPPED, ACTION_SKIP,
                f"{report.summary} · 待推送提交中有 {len(report.items)} 项超过 10 MiB，未推送",
                report.advice,
                commit=head, upstream=current_upstream, ahead=push_plan.ahead,
                behind=push_plan.behind,
                detail_lines=[relay.large_file_details(report), f"建议：{report.advice}", *note_lines],
                changed_count=changed_count, excluded_count=excluded_count,
            )
        message = self._snapshot_message()
        try:
            text = relay.publish(push_plan, children, self.ident, message,
                                 sync=False, take_snapshot=False)
        except Stop as exc:
            raw = str(exc).strip()
            if ("推送前复核发现" in raw or "超过 10 MiB" in raw or "远端已更新" in raw
                    or "远端有未整合" in raw or "已变化" in raw or "状态变化" in raw):
                suggestion = (
                    "请人工处理待推送提交中的大文件后重试；不会自动改写历史"
                    if ("10 MiB" in raw or "大文件" in raw or "推送前复核" in raw)
                    else "请重新试跑或手动同步；本地状态未被自动改写"
                )
                return self.finish(
                    RESULT_SKIPPED, ACTION_SKIP, f"推送前复核未通过：{_first_line(raw)}",
                    suggestion,
                    commit=head, upstream=current_upstream, ahead=push_plan.ahead,
                    behind=push_plan.behind, detail_lines=[f"诊断：{raw}", *note_lines],
                    changed_count=changed_count, excluded_count=excluded_count,
                )
            category, reason, suggestion = _classify_git_failure("推送失败", exc, self.ident)
            return self.finish(
                category, ACTION_FAILED, reason, suggestion,
                commit=head, upstream=current_upstream, ahead=push_plan.ahead,
                behind=push_plan.behind, detail_lines=[f"诊断：{raw}", *note_lines],
                changed_count=changed_count, excluded_count=excluded_count,
            )
        if text.startswith("无需推送") or text.startswith("已是最新"):
            return self.finish(
                RESULT_NOOP, ACTION_NONE, _first_line(text), "无需操作",
                upstream=current_upstream, commit=head, remote_verified=True,
                detail_lines=[text, *note_lines],
                changed_count=changed_count, excluded_count=excluded_count,
            )
        reason = f"已推送并核对 {head[:8]}（{push_plan.ahead} 个提交）"
        if note:
            reason += f"；{note}"
        return self.finish(
            RESULT_SUCCESS, ACTION_PUSH, reason, "无需操作",
            commit=head, upstream=current_upstream, ahead=push_plan.ahead, behind=0,
            remote_verified=True,
            detail_lines=[f"远端核对：refs/heads/{self.target} = {head}", text, *note_lines],
            changed_count=changed_count, excluded_count=excluded_count,
        )

    def _run_auto_snapshot(self, repo, upstream, ahead, behind, status_note):
        children = self.scope.children
        try:
            snapshot_plan = relay.preview_snapshot(repo, children, self.ident)
        except Stop as exc:
            raw = str(exc).strip()
            category, reason, suggestion = _classify_snapshot_failure(exc, self.ident)
            return self.finish(
                category, ACTION_SKIP if category == RESULT_SKIPPED else ACTION_FAILED,
                reason, suggestion, upstream=upstream, ahead=ahead, behind=behind,
                commit=repo.head, detail_lines=[f"诊断：{raw}", *status_note],
            )
        except Exception as exc:
            return self.finish(
                RESULT_FAILED, ACTION_FAILED, f"自动快照预览异常：{exc}",
                "查看详情并排查该仓库问题后重试",
                upstream=upstream, ahead=ahead, behind=behind, commit=repo.head,
                detail_lines=[f"诊断：{exc!r}", *status_note],
            )
        changes = tuple(snapshot_plan.changes)
        skipped = tuple(snapshot_plan.skipped)
        excluded_count = len(skipped)
        if not changes:
            if ahead > 0:
                return self._push_existing(
                    repo, upstream, ahead, 0, excluded_count=excluded_count,
                    changed_count=0, note=f"无合规改动，未产生空提交（排除 {excluded_count} 项）")
            reason = f"无合规改动，未产生空提交（排除 {excluded_count} 项）"
            return self.finish(
                RESULT_NOOP, ACTION_NONE, reason,
                "无需操作；已排除项不会提交，可在详情核对排除原因",
                upstream=upstream, ahead=ahead, behind=behind, commit=repo.head,
                remote_verified=True, changed_count=0, excluded_count=excluded_count,
                detail_lines=["远端核对：本地与获取到的远端提交一致", *_format_skipped(skipped)],
            )

        message = self._snapshot_message()
        try:
            relay.save_snapshot(snapshot_plan, children, self.ident, message)
        except Stop as exc:
            raw = str(exc).strip()
            match = re.search(r"本地已提交\s+([0-9a-f]{7,64})", raw)
            if match:
                head = match.group(1)
                return self.finish(
                    RESULT_FAILED, ACTION_SNAPSHOT_ONLY,
                    f"自动快照已本地提交 {head[:8]}，但提交后复核异常：{_first_line(raw)}",
                    "请手动核对本地提交与暂存区，暂不推送；确认后可手动处理",
                    commit=head, snapshot_commit=head, upstream=upstream, ahead=ahead + 1,
                    behind=behind, changed_count=len(changes), excluded_count=excluded_count,
                    detail_lines=[f"诊断：{raw}", *_format_skipped(skipped)],
                )
            category, reason, suggestion = _classify_snapshot_failure(exc, self.ident)
            return self.finish(
                category, ACTION_SKIP if category == RESULT_SKIPPED else ACTION_FAILED,
                reason, suggestion, upstream=upstream, ahead=ahead, behind=behind,
                commit=repo.head, changed_count=0, excluded_count=excluded_count,
                detail_lines=[f"诊断：{raw}", *_format_skipped(skipped)],
            )
        except Exception as exc:
            return self.finish(
                RESULT_FAILED, ACTION_FAILED, f"自动快照提交异常：{exc}",
                "请手动检查仓库与暂存区状态后重试",
                upstream=upstream, ahead=ahead, behind=behind, commit=repo.head,
                changed_count=len(changes), excluded_count=excluded_count,
                detail_lines=[f"诊断：{exc!r}", *_format_skipped(skipped)],
            )

        try:
            new_repo = relay.inspect(self.path)
        except Exception as exc:
            head = ""
            try:
                head = relay.run(self.path, "rev-parse", "HEAD")
            except Exception:
                head = ""
            return self.finish(
                RESULT_FAILED, ACTION_SNAPSHOT_ONLY,
                f"自动快照后读取仓库状态失败：{exc}",
                "本地快照可能已提交；请手动核对仓库状态后再处理",
                commit=head, snapshot_commit=head, upstream=upstream, behind=behind,
                changed_count=len(changes), excluded_count=excluded_count,
                detail_lines=[f"诊断：{exc!r}", *_format_skipped(skipped)],
            )
        new_head = new_repo.head
        self.branch, self.remote, self.target = new_repo.branch, new_repo.remote, new_repo.target
        if new_head == repo.head or not new_head:
            return self.finish(
                RESULT_FAILED, ACTION_FAILED, "自动快照后 HEAD 未变化，请手动核对仓库",
                "请检查仓库钩子与暂存区状态后重试",
                commit=new_head or repo.head, upstream=upstream, ahead=ahead, behind=behind,
                changed_count=len(changes), excluded_count=excluded_count,
                detail_lines=[*_format_skipped(skipped)],
            )
        if (new_repo.branch != self.plan.branch or new_repo.remote != self.plan.remote
                or new_repo.target != self.plan.effective_target()):
            return self.finish(
                RESULT_SKIPPED, ACTION_SNAPSHOT_ONLY,
                f"快照后目标分支/远端已变化，未推送并保留本地快照 {new_head[:8]}",
                "请重新扫描并更新计划目标后重试；本地快照已保留",
                commit=new_head, snapshot_commit=new_head, upstream=upstream, ahead=ahead + 1,
                behind=behind, changed_count=len(changes), excluded_count=excluded_count,
                detail_lines=[f"当前目标：{new_repo.branch} ↔ {new_repo.remote}/{new_repo.target}",
                              *_format_skipped(skipped)],
            )

        try:
            report = check_committed_large_files(new_repo, upstream)
        except Stop as exc:
            return self.finish(
                RESULT_FAILED, ACTION_SNAPSHOT_ONLY,
                f"快照后已提交大文件检查失败：{_first_line(str(exc))}；未推送并保留本地快照 {new_head[:8]}",
                "请核对 Git 版本与本地提交对象是否完整后重试；本地快照已保留",
                commit=new_head, snapshot_commit=new_head, upstream=upstream, ahead=ahead + 1,
                behind=behind, changed_count=len(changes), excluded_count=excluded_count,
                detail_lines=[f"诊断：{exc}", *_format_skipped(skipped)],
            )
        if report.has_issues:
            return self.finish(
                RESULT_SKIPPED, ACTION_SNAPSHOT_ONLY,
                f"自动快照后的提交包含超过 10 MiB 的文件，未推送并保留本地快照 {new_head[:8]}",
                report.advice,
                commit=new_head, snapshot_commit=new_head, upstream=upstream, ahead=ahead + 1,
                behind=behind, changed_count=len(changes), excluded_count=excluded_count,
                detail_lines=[relay.large_file_details(report), f"建议：{report.advice}",
                              *_format_skipped(skipped)],
            )

        try:
            current_upstream = relay.fetch(new_repo, self.ident, allow_new=True)
        except Stop as exc:
            category, reason, suggestion = _classify_git_failure(
                f"快照后获取远端失败，未推送并保留本地快照 {new_head[:8]}", exc, self.ident)
            return self.finish(
                category, ACTION_SNAPSHOT_ONLY, reason, suggestion,
                commit=new_head, snapshot_commit=new_head, upstream=upstream, ahead=ahead + 1,
                behind=behind, changed_count=len(changes), excluded_count=excluded_count,
                detail_lines=[f"诊断：{exc}", *_format_skipped(skipped)],
            )
        if current_upstream != upstream:
            return self.finish(
                RESULT_SKIPPED, ACTION_SNAPSHOT_ONLY,
                f"快照后远端已变化（原 {upstream[:8] if upstream else '无'}，"
                f"现 {current_upstream[:8] if current_upstream else '无'}），"
                f"未推送并保留本地快照 {new_head[:8]}",
                "请手动整合远端后重试；本地快照已保留，不会强推或自动合并",
                commit=new_head, snapshot_commit=new_head, upstream=current_upstream,
                ahead=ahead + 1, behind=0,
                changed_count=len(changes), excluded_count=excluded_count,
                detail_lines=[*_format_skipped(skipped)],
            )

        try:
            push_plan = relay.preview(new_repo, children, self.ident, sync=False, take_snapshot=False)
        except Stop as exc:
            raw = str(exc).strip()
            if (any(hint in raw for hint in _CHANNEL_SKIP_HINTS)
                    or "未整合" in raw or "状态变化" in raw):
                return self.finish(
                    RESULT_SKIPPED, ACTION_SNAPSHOT_ONLY,
                    f"快照后推送预览未通过，未推送并保留本地快照 {new_head[:8]}：{_first_line(raw)}",
                    "请手动整合远端后重试；本地快照已保留",
                    commit=new_head, snapshot_commit=new_head, upstream=upstream,
                    ahead=ahead + 1, behind=behind, changed_count=len(changes),
                    excluded_count=excluded_count,
                    detail_lines=[f"诊断：{raw}", *_format_skipped(skipped)],
                )
            category, reason, suggestion = _classify_git_failure(
                f"快照后推送预览失败，未推送并保留本地快照 {new_head[:8]}", exc, self.ident)
            return self.finish(
                category, ACTION_SNAPSHOT_ONLY, reason, suggestion,
                commit=new_head, snapshot_commit=new_head, upstream=upstream, ahead=ahead + 1,
                behind=behind, changed_count=len(changes), excluded_count=excluded_count,
                detail_lines=[f"诊断：{raw}", *_format_skipped(skipped)],
            )
        if push_plan.upstream != upstream or push_plan.behind:
            return self.finish(
                RESULT_SKIPPED, ACTION_SNAPSHOT_ONLY,
                f"快照后远端已变化或已领先，未推送并保留本地快照 {new_head[:8]}",
                "请手动整合远端后重试；本地快照已保留",
                commit=new_head, snapshot_commit=new_head, upstream=push_plan.upstream,
                ahead=push_plan.ahead, behind=push_plan.behind, changed_count=len(changes),
                excluded_count=excluded_count,
                detail_lines=[*_format_skipped(skipped)],
            )
        try:
            text = relay.publish(push_plan, children, self.ident, message,
                                 sync=False, take_snapshot=False)
        except Stop as exc:
            raw = str(exc).strip()
            if ("推送前复核发现" in raw or "超过 10 MiB" in raw or "远端已更新" in raw
                    or "远端有未整合" in raw or "已变化" in raw or "状态变化" in raw):
                return self.finish(
                    RESULT_SKIPPED, ACTION_SNAPSHOT_ONLY,
                    f"快照后推送前复核未通过，未推送并保留本地快照 {new_head[:8]}：{_first_line(raw)}",
                    "请人工处理待推送内容或远端更新后重试；本地快照已保留",
                    commit=new_head, snapshot_commit=new_head, upstream=push_plan.upstream,
                    ahead=push_plan.ahead, behind=push_plan.behind, changed_count=len(changes),
                    excluded_count=excluded_count,
                    detail_lines=[f"诊断：{raw}", *_format_skipped(skipped)],
                )
            category, reason, suggestion = _classify_git_failure(
                f"快照后推送失败，未推送并保留本地快照 {new_head[:8]}", exc, self.ident)
            return self.finish(
                category, ACTION_SNAPSHOT_ONLY, reason, suggestion,
                commit=new_head, snapshot_commit=new_head, upstream=push_plan.upstream,
                ahead=push_plan.ahead, behind=push_plan.behind, changed_count=len(changes),
                excluded_count=excluded_count,
                detail_lines=[f"诊断：{raw}", *_format_skipped(skipped)],
            )
        return self.finish(
            RESULT_SUCCESS, ACTION_SNAPSHOT_PUSH,
            f"已自动快照 {new_head[:8]}（{len(changes)} 项）并推送核对，排除 {excluded_count} 项",
            "无需操作",
            commit=new_head, snapshot_commit=new_head, upstream=upstream,
            ahead=push_plan.ahead, behind=0, remote_verified=True,
            changed_count=len(changes), excluded_count=excluded_count,
            detail_lines=[f"远端核对：refs/heads/{self.target} = {new_head}", text,
                          *_format_changes(changes), *_format_skipped(skipped)],
        )


def execute_plan(plan, *, trigger=TRIGGER_SCHEDULED, now=None, clock=None, local_time=None,
                 identity_for=None, scope=None, context=None,
                 message_prefix=DEFAULT_SNAPSHOT_MESSAGE_PREFIX):
    validate_plan(plan)
    if trigger not in (TRIGGER_SCHEDULED, TRIGGER_MANUAL):
        raise ScheduleError(f"触发方式无效：{trigger!r}")
    if now is None:
        now_ts = float(clock.now() if clock is not None else SystemClock().now())
    else:
        now_ts = float(now)
    if scope is None:
        scope = WorkspaceScope(root=Path(plan.root))
    else:
        if not isinstance(scope, WorkspaceScope):
            raise ScheduleError("计划作用域类型无效")
        if os.path.normpath(str(scope.root)) != os.path.normpath(plan.root):
            raise ScheduleError("作用域根目录与计划不一致")
    if context is None:
        context = RunContext(
            plan_id=plan.plan_id, trigger=trigger, due_at=None, slot_id="",
            generation=plan.generation, lease_id="", now=now_ts)
    mode = MODE_SYNC_SNAPSHOT if plan.auto_snapshot else MODE_SYNC
    keys = []
    seen = set()
    for raw in plan.repos:
        key = _normalize_rel_key(raw)
        if key not in seen:
            seen.add(key)
            keys.append(key)
    ordered = sorted(keys, key=lambda key: (-_key_depth(key), key))
    items = []
    for key in ordered:
        try:
            executor = _RepoExecutor(
                plan, key, root=Path(plan.root), scope=scope, identity_for=identity_for,
                mode=mode, trigger=trigger, now=now_ts, clock=clock, local_time=local_time,
                message_prefix=message_prefix)
            result = executor.run()
        except Exception as exc:
            path = Path(plan.root) if key == "." else Path(plan.root) / key
            finished = float(clock.now()) if clock is not None else now_ts
            detail = "\n".join([
                f"仓库：{path}",
                f"结果：{RESULT_FAILED} · {ACTION_FAILED}",
                f"原因：执行异常：{exc}",
                "建议：查看详情并排查该仓库问题后手动试跑",
            ])
            result = ScheduledRepoResult(
                repo_key=key, path=path, name="根仓库" if key == "." else key, mode=mode,
                branch=plan.branch, remote=plan.remote, target=plan.effective_target(),
                category=RESULT_FAILED, action=ACTION_FAILED,
                reason=f"执行异常：{exc}",
                suggestion="查看详情并排查该仓库问题后手动试跑",
                detail=detail, started_at=now_ts, finished_at=finished,
            )
        items.append(result)
    unselected = ()
    if scope.workspace_repos is not None:
        ignored_keys, _ignored_paths = _ignored_index(scope, Path(plan.root))
        picked = []
        for raw in scope.workspace_repos:
            key = _normalize_rel_key(raw)
            if key in seen or key in ignored_keys:
                continue
            if key not in picked:
                picked.append(key)
        unselected = tuple(picked)
    finished = float(clock.now()) if clock is not None else now_ts
    return ScheduledBatchResult(
        plan_id=plan.plan_id, mode=mode, trigger=trigger, root=Path(plan.root),
        started_at=now_ts, finished_at=finished, items=tuple(items), unselected=unselected,
        slot_id=context.slot_id, generation=context.generation, lease_id=context.lease_id,
    )


def _last_results(batch):
    return tuple({
        "repo_key": item.repo_key,
        "name": item.name,
        "category": item.category,
        "action": item.action,
        "reason": _redact(_first_line(item.reason)),
        "commit": item.commit,
        "suggestion": _redact(item.suggestion),
    } for item in batch.items)


@dataclass(frozen=True)
class StartReport:
    now: float
    missed: tuple = ()
    recovered: tuple = ()
    persist_error: str = ""


@dataclass(frozen=True)
class TickOutcome:
    plan_id: str
    action: str
    started: bool = False
    reason: str = ""
    batch: ScheduledBatchResult | None = None
    due_at: float | None = None
    slot_id: str = ""
    generation: int = 0
    lease_id: str = ""
    persist_error: str = ""


@dataclass(frozen=True)
class TickReport:
    now: float
    outcomes: tuple = ()

    @property
    def ran(self):
        return tuple(outcome for outcome in self.outcomes if outcome.action == "ran")

    @property
    def skipped(self):
        return tuple(outcome for outcome in self.outcomes if outcome.action == "skipped")

    @property
    def errors(self):
        return tuple(outcome for outcome in self.outcomes if outcome.action == "error")


@dataclass(frozen=True)
class RunOutcome:
    plan_id: str
    started: bool
    reason: str = ""
    batch: ScheduledBatchResult | None = None
    slot_id: str = ""
    generation: int = 0
    lease_id: str = ""
    persist_error: str = ""


@dataclass(frozen=True)
class EngineStatus:
    busy: bool
    stopped: bool
    manual_busy: bool
    manual_reason: str
    active_lease: RunLease | None
    plan_count: int
    last_error: str
    persist_error: str


class ScheduledSyncEngine:
    """计划存储 + 可注入时钟 + 单飞租约 + 执行策略的统一入口。"""

    def __init__(self, store, *, clock=None, local_time=None, identity_for=None,
                 scope_for=None, manual_busy=None, runner=None, scope_validator=None):
        if store is None:
            raise ScheduleError("计划存储不能为空")
        self.store = store
        self.clock = clock or SystemClock()
        self.local_time = local_time or LocalTime()
        self.identity_for = identity_for
        self.scope_for = scope_for
        self.scope_validator = scope_validator
        self._manual_busy = manual_busy
        self.runner = runner
        self._lock = threading.RLock()
        self._plans = {}
        self._active = None
        self._stopped = False
        self._started = False
        self._manual_flag = ""
        self.load_errors = ()
        self.last_error = ""
        self.persist_error = ""
        self.last_start_report = None
        self._load_from_store()
        self.start()

    def _now(self, now=None):
        if now is not None:
            return float(now)
        return float(self.clock.now())

    def _scope_valid(self):
        if self.scope_validator is None:
            return True
        try:
            return bool(self.scope_validator())
        except Exception:
            return False

    def _load_from_store(self):
        try:
            result = self.store.load()
        except Exception as exc:
            error = f"无法加载定时同步计划：{exc}"
            self.load_errors = (error,)
            self.last_error = error
            self._plans = {}
            return
        self.load_errors = tuple(getattr(result, "errors", ()) or ())
        if self.load_errors:
            self.last_error = "；".join(self.load_errors)
        self._plans = {}
        for plan in getattr(result, "plans", ()) or ():
            try:
                validated = validate_plan(plan)
            except ScheduleError as exc:
                self.load_errors = (*self.load_errors, f"计划 {getattr(plan, 'plan_id', '')} 无效：{exc}")
                continue
            self._plans[validated.plan_id] = validated

    def _persist_locked(self):
        plans = tuple(sorted(self._plans.values(), key=lambda plan: plan.plan_id))
        try:
            self.store.save(plans)
        except ScheduleError:
            raise
        except Exception as exc:
            raise ScheduleError(f"保存计划失败：{exc}") from exc

    def _replace_and_save(self, new_plan, *, old_plan=None):
        plan_id = new_plan.plan_id
        previous = old_plan if old_plan is not None else self._plans.get(plan_id)
        if previous is None:
            self._plans[plan_id] = new_plan
        else:
            self._plans[plan_id] = new_plan
        try:
            self._persist_locked()
        except ScheduleError as exc:
            if previous is None:
                self._plans.pop(plan_id, None)
            else:
                self._plans[plan_id] = previous
            raise ScheduleError(str(exc)) from exc
        return new_plan

    def _with_next_run(self, plan, ref_ts):
        if not plan.enabled or plan.paused:
            return replace(plan, next_run_at=None)
        anchor = plan.anchor_at
        if plan.schedule_kind == "interval" and anchor is None:
            anchor = plan.last_run_at if plan.last_run_at is not None else ref_ts
        candidate = replace(plan, anchor_at=anchor)
        next_at = compute_next_run(candidate, ref_ts, self.local_time)
        if next_at is None or next_at <= float(ref_ts):
            raise ScheduleError("计算下一次执行时间失败：结果不是未来时间")
        return replace(candidate, next_run_at=next_at)

    def start(self, now=None):
        with self._lock:
            now_ts = self._now(now)
            self._stopped = False
            missed = []
            recovered = []
            changed = False
            for plan in list(self._plans.values()):
                new_plan = plan
                if plan.running_lease:
                    recovered.append(plan.plan_id)
                    new_plan = replace(
                        plan, running_lease="", running_trigger="", running_started_at=None)
                    new_plan = self._with_next_run(new_plan, now_ts)
                    new_plan = replace(
                        new_plan,
                        last_skip_reason="上次执行在完成前中断，已按已消费槽位处理，未自动重跑；请手动检查仓库状态，可使用立即试跑",
                        last_skip_at=now_ts,
                    )
                elif not plan.enabled:
                    if plan.next_run_at is not None or plan.anchor_at is not None:
                        new_plan = replace(plan, next_run_at=None, anchor_at=None)
                elif plan.paused:
                    if plan.next_run_at is not None:
                        new_plan = replace(plan, next_run_at=None)
                else:
                    if plan.schedule_kind == "interval" and plan.anchor_at is None:
                        anchor = plan.last_run_at if plan.last_run_at is not None else now_ts
                        new_plan = replace(new_plan, anchor_at=anchor)
                    if plan.next_run_at is None:
                        new_plan = self._with_next_run(new_plan, now_ts)
                    elif plan.next_run_at <= now_ts:
                        missed.append(plan.plan_id)
                        new_plan = replace(
                            new_plan,
                            last_skip_reason="应用未运行期间错过定时槽位，未自动补跑，已排到下一个未来时间",
                            last_skip_at=now_ts,
                        )
                        new_plan = self._with_next_run(new_plan, now_ts)
                if new_plan != plan:
                    self._plans[plan.plan_id] = new_plan
                    changed = True
            persist_error = ""
            if changed:
                try:
                    self._persist_locked()
                except ScheduleError as exc:
                    persist_error = str(exc)
                    self.persist_error = persist_error
                    self.last_error = persist_error
            self._started = True
            report = StartReport(
                now=now_ts, missed=tuple(missed), recovered=tuple(recovered),
                persist_error=persist_error)
            self.last_start_report = report
            return report

    def stop(self):
        with self._lock:
            self._stopped = True

    def set_manual_busy(self, provider):
        with self._lock:
            self._manual_busy = provider

    def begin_manual(self, reason="应用正在执行手动操作"):
        """手动写操作入口的原子守卫：与定时租约预留互斥，返回 (是否允许, 中文原因)。"""
        with self._lock:
            if self._active is not None:
                label = TRIGGER_LABELS.get(self._active.trigger, self._active.trigger)
                return False, (
                    f"定时同步任务正在执行（计划 {self._active.plan_id} · {label}），"
                    "暂不能执行手动操作；请等待完成后重试"
                )
            self._manual_flag = str(reason or "应用正在执行手动操作")
            return True, ""

    def end_manual(self):
        with self._lock:
            self._manual_flag = ""

    def overwrite_plans(self, plans):
        """按用户显式确认覆盖带加载错误的计划文件，保存给定计划集合并清理加载错误。"""
        with self._lock:
            if self._active is not None:
                raise ScheduleError("计划正在执行，暂不能覆盖保存；请等待执行完成")
            validated = {}
            for plan in plans:
                validate_plan(plan)
                if plan.plan_id in validated:
                    raise ScheduleError(f"计划标识重复：{plan.plan_id}")
                validated[plan.plan_id] = plan
            previous = self._plans
            self._plans = dict(validated)
            ordered = tuple(sorted(self._plans.values(), key=lambda plan: plan.plan_id))
            try:
                try:
                    self.store.save(ordered, overwrite_load_errors=True)
                except ScheduleError:
                    raise
                except Exception as exc:
                    raise ScheduleError(f"保存计划失败：{exc}") from exc
            except ScheduleError:
                self._plans = previous
                raise
            self.load_errors = ()
            self.last_error = ""
            self.persist_error = ""
            return ordered

    def _manual_busy_reason(self):
        if self._manual_flag:
            return self._manual_flag
        provider = self._manual_busy
        if provider is None:
            return ""
        try:
            if hasattr(provider, "manual_busy_reason") and callable(provider.manual_busy_reason):
                value = provider.manual_busy_reason()
            elif callable(provider):
                value = provider()
            elif hasattr(provider, "is_busy"):
                attr = provider.is_busy
                value = attr() if callable(attr) else attr
            else:
                value = bool(provider)
        except Exception:
            return "无法确认应用手动任务状态，已按占用处理"
        if isinstance(value, str):
            return value.strip()
        return "应用正在执行手动操作" if value else ""

    def plans(self):
        with self._lock:
            return tuple(sorted(self._plans.values(), key=lambda plan: plan.plan_id))

    def get(self, plan_id):
        with self._lock:
            return self._plans.get(plan_id)

    def is_busy(self):
        with self._lock:
            return self._active is not None

    def active_lease(self):
        with self._lock:
            return self._active

    def status(self, now=None):
        with self._lock:
            manual_reason = self._manual_busy_reason()
            return EngineStatus(
                busy=self._active is not None,
                stopped=self._stopped,
                manual_busy=bool(manual_reason),
                manual_reason=manual_reason,
                active_lease=self._active,
                plan_count=len(self._plans),
                last_error=self.last_error,
                persist_error=self.persist_error,
            )

    def _require_plan(self, plan_id):
        plan = self._plans.get(plan_id)
        if plan is None:
            raise ScheduleError(f"定时同步计划不存在：{plan_id}")
        return plan

    def add_plan(self, plan):
        validate_plan(plan)
        with self._lock:
            if plan.plan_id in self._plans:
                raise ScheduleError(f"计划标识已存在：{plan.plan_id}")
            now_ts = self._now()
            prepared = plan
            if prepared.enabled and not prepared.paused:
                if prepared.schedule_kind == "interval" and prepared.anchor_at is None:
                    prepared = replace(prepared, anchor_at=now_ts)
                if prepared.next_run_at is None:
                    prepared = self._with_next_run(prepared, now_ts)
                validate_plan(prepared)
            self._replace_and_save(prepared, old_plan=None)
            return prepared

    def update_config(self, plan_id, **changes):
        allowed = {"root", "repos", "branch", "remote", "target_branch", "schedule_kind",
                   "interval_minutes", "daily_time", "auto_snapshot", "extra"}
        unknown = sorted(set(changes) - allowed)
        if unknown:
            raise ScheduleError("不支持更新计划字段：" + "、".join(unknown))
        with self._lock:
            existing = self._require_plan(plan_id)
            if self._active is not None and self._active.plan_id == plan_id:
                raise ScheduleError("计划正在执行，暂不能修改配置；请等待执行完成")
            updates = dict(changes)
            if "root" in updates:
                updates["root"] = os.path.normpath(str(updates["root"]))
            if "repos" in updates:
                updates["repos"] = validate_repo_keys(updates["repos"])
            if updates.get("auto_snapshot") and not existing.auto_snapshot:
                raise ScheduleError(
                    "请使用 set_auto_snapshot(..., acknowledged=True) 确认风险后再启用自动快照模式"
                )
            if "extra" in updates and _find_sensitive_keys(updates["extra"]):
                raise ScheduleError("计划扩展字段包含不允许保存的凭据类字段")
            candidate = replace(existing, **updates)
            now_ts = self._now()
            if candidate.enabled and not candidate.paused:
                candidate = replace(candidate, anchor_at=now_ts if candidate.schedule_kind == "interval" else candidate.anchor_at)
                candidate = self._with_next_run(candidate, now_ts)
            else:
                candidate = replace(candidate, next_run_at=None)
            validate_plan(candidate)
            self._replace_and_save(candidate, old_plan=existing)
            return candidate

    def remove_plan(self, plan_id):
        with self._lock:
            existing = self._require_plan(plan_id)
            if self._active is not None and self._active.plan_id == plan_id:
                raise ScheduleError("计划正在执行，暂不能删除；请等待执行完成")
            self._plans.pop(plan_id, None)
            try:
                self._persist_locked()
            except ScheduleError as exc:
                self._plans[plan_id] = existing
                raise ScheduleError(str(exc)) from exc

    def set_auto_snapshot(self, plan_id, enabled, *, acknowledged=False):
        if type(enabled) is not bool:
            raise ScheduleError("自动快照开关必须为布尔值")
        with self._lock:
            existing = self._require_plan(plan_id)
            if self._active is not None and self._active.plan_id == plan_id:
                raise ScheduleError("计划正在执行，暂不能修改自动快照设置；请等待执行完成")
            if enabled and not existing.auto_snapshot and not acknowledged:
                raise ScheduleError(f"自动快照模式需要先确认风险：{AUTO_SNAPSHOT_RISK_NOTICE}")
            candidate = validate_plan(replace(existing, auto_snapshot=enabled))
            self._replace_and_save(candidate, old_plan=existing)
            return candidate

    def enable(self, plan_id, *, now=None, acknowledge_auto_snapshot=False):
        with self._lock:
            existing = self._require_plan(plan_id)
            if existing.enabled:
                return existing
            if existing.auto_snapshot and not acknowledge_auto_snapshot:
                raise ScheduleError(f"启用自动快照计划前需确认风险：{AUTO_SNAPSHOT_RISK_NOTICE}")
            now_ts = self._now(now)
            candidate = replace(existing, enabled=True, paused=False, anchor_at=now_ts, next_run_at=None)
            candidate = self._with_next_run(candidate, now_ts)
            candidate = validate_plan(candidate)
            self._replace_and_save(candidate, old_plan=existing)
            return candidate

    def disable(self, plan_id):
        with self._lock:
            existing = self._require_plan(plan_id)
            if not existing.enabled and not existing.paused and existing.next_run_at is None:
                return existing
            candidate = replace(existing, enabled=False, paused=False, anchor_at=None, next_run_at=None)
            candidate = validate_plan(candidate)
            self._replace_and_save(candidate, old_plan=existing)
            return candidate

    def pause(self, plan_id, *, now=None):
        with self._lock:
            existing = self._require_plan(plan_id)
            if not existing.enabled:
                raise ScheduleError("计划尚未启用，无法暂停")
            if existing.paused:
                return existing
            candidate = validate_plan(replace(existing, paused=True, next_run_at=None))
            self._replace_and_save(candidate, old_plan=existing)
            return candidate

    def resume(self, plan_id, *, now=None):
        with self._lock:
            existing = self._require_plan(plan_id)
            if not existing.enabled:
                raise ScheduleError("计划尚未启用，无法恢复")
            if not existing.paused:
                return existing
            now_ts = self._now(now)
            candidate = replace(existing, paused=False, anchor_at=now_ts, next_run_at=None)
            candidate = self._with_next_run(candidate, now_ts)
            candidate = validate_plan(candidate)
            self._replace_and_save(candidate, old_plan=existing)
            return candidate

    def _resolve_scope(self, plan):
        if self.scope_for is None:
            return WorkspaceScope(root=Path(plan.root))
        try:
            scope = self.scope_for(Path(plan.root))
        except Exception as exc:
            raise ScheduleError(f"无法获取计划工作区作用域：{exc}") from exc
        if scope is None:
            raise ScheduleError("工作区尚未扫描或根目录已切换，未执行定时同步；请先扫描该工作区")
        if not isinstance(scope, WorkspaceScope):
            raise ScheduleError("计划作用域类型无效：需要 WorkspaceScope")
        if os.path.normpath(str(scope.root)) != os.path.normpath(plan.root):
            raise ScheduleError("作用域根目录与计划不一致")
        return scope

    def _failed_batch(self, plan, trigger, now_ts, exc, context, finished=None):
        mode = MODE_SYNC_SNAPSHOT if plan.auto_snapshot else MODE_SYNC
        finished_ts = float(finished) if finished is not None else float(
            self.clock.now() if hasattr(self.clock, "now") else now_ts)
        keys = []
        for raw in plan.repos:
            key = _normalize_rel_key(raw)
            if key not in keys:
                keys.append(key)
        ordered = sorted(keys, key=lambda key: (-_key_depth(key), key))
        items = []
        for key in ordered:
            path = Path(plan.root) if key == "." else Path(plan.root) / key
            reason = f"定时同步执行异常：{exc}"
            detail = "\n".join([
                f"仓库：{path}",
                f"目标：{plan.branch} ↔ {plan.remote}/{plan.effective_target()}",
                f"结果：{RESULT_FAILED} · {ACTION_FAILED}",
                f"原因：{reason}",
                "建议：查看详情并排查该仓库问题后手动试跑",
            ])
            items.append(ScheduledRepoResult(
                repo_key=key, path=path, name="根仓库" if key == "." else key, mode=mode,
                branch=plan.branch, remote=plan.remote, target=plan.effective_target(),
                category=RESULT_FAILED, action=ACTION_FAILED, reason=reason,
                suggestion="查看详情并排查该仓库问题后手动试跑", detail=detail,
                started_at=now_ts, finished_at=finished_ts,
            ))
        return ScheduledBatchResult(
            plan_id=plan.plan_id, mode=mode, trigger=trigger, root=Path(plan.root),
            started_at=now_ts, finished_at=finished_ts, items=tuple(items),
            message="执行异常", slot_id=context.slot_id, generation=context.generation,
            lease_id=context.lease_id,
        )

    def _consume_skip_locked(self, plan, slot, due_at, now_ts, reason, *, next_ref=None):
        updated = replace(plan, last_slot=slot, last_skip_reason=reason, last_skip_at=now_ts)
        try:
            updated = self._with_next_run(updated, now_ts if next_ref is None else next_ref)
            self._replace_and_save(updated, old_plan=plan)
        except ScheduleError as exc:
            return TickOutcome(
                plan_id=plan.plan_id, action="error", started=False,
                reason=f"保存跳过状态失败：{exc}", due_at=due_at, slot_id=slot,
                generation=plan.generation, persist_error=str(exc))
        return TickOutcome(
            plan_id=plan.plan_id, action="skipped", started=False, reason=reason,
            due_at=due_at, slot_id=slot, generation=plan.generation)

    def _execute_with_lease(self, plan_for_run, context, scope, now_ts):
        batch = None
        engine_error = ""
        try:
            if self.runner is not None:
                batch = self.runner(plan_for_run, context, scope)
            else:
                batch = execute_plan(
                    plan_for_run, trigger=context.trigger, now=now_ts, clock=self.clock,
                    local_time=self.local_time, identity_for=self.identity_for, scope=scope,
                    context=context)
            if not isinstance(batch, ScheduledBatchResult):
                raise ScheduleError("执行器返回值不是 ScheduledBatchResult")
        except Exception as exc:
            engine_error = f"定时同步执行异常：{exc}"
            batch = self._failed_batch(plan_for_run, context.trigger, now_ts, exc, context)
        try:
            finished = max(float(self.clock.now()), float(now_ts))
        except Exception:
            finished = float(now_ts)
        return batch, engine_error, finished

    def _finish_run_locked(self, plan_id, lease_id, trigger, batch, finished):
        persist_error = ""
        latest = self._plans.get(plan_id)
        if latest is not None:
            cleared = replace(latest, running_lease="", running_trigger="", running_started_at=None)
            updated = replace(
                cleared, last_run_at=finished, last_trigger=trigger,
                last_summary=batch.summary_text(), last_results=_last_results(batch),
                last_skip_reason="", last_skip_at=None)
            try:
                updated = self._with_next_run(updated, finished)
            except ScheduleError as exc:
                persist_error = str(exc)
                updated = replace(updated, next_run_at=None)
            self._plans[plan_id] = updated
            try:
                self._persist_locked()
            except ScheduleError as exc:
                persist_error = str(exc)
                self.persist_error = persist_error
                self.last_error = persist_error
        if self._active is not None and self._active.lease_id == lease_id:
            self._active = None
        return persist_error

    def _process_due(self, plan_id, now_ts, *, other_due=(), skipped_outcomes=None):
        with self._lock:
            if self._stopped:
                plan = self._plans.get(plan_id)
                if plan is None or plan.next_run_at is None or plan.next_run_at > now_ts:
                    return None
                due_at = plan.next_run_at
                return TickOutcome(
                    plan_id=plan_id, action="skipped", started=False,
                    reason="调度器已停止，未执行定时同步", due_at=due_at,
                    slot_id=f"{plan_id}@{int(due_at)}", generation=plan.generation)
            plan = self._plans.get(plan_id)
            if (plan is None or not plan.enabled or plan.paused
                    or plan.next_run_at is None or plan.next_run_at > now_ts):
                return None
            due_at = plan.next_run_at
            slot = f"{plan_id}@{int(due_at)}"
            if self._active is not None:
                if self._active.plan_id == plan_id:
                    return TickOutcome(
                        plan_id=plan_id, action="skipped", started=False,
                        reason=f"同一计划正在执行（租约 {self._active.lease_id}），本次触发跳过，不排队",
                        due_at=due_at, slot_id=slot, generation=plan.generation,
                        lease_id=self._active.lease_id)
                return self._consume_skip_locked(
                    plan, slot, due_at, now_ts,
                    f"已有计划 {self._active.plan_id} 正在执行，本次定时同步已跳过，不排队")
            if plan.last_slot == slot:
                return self._consume_skip_locked(
                    plan, slot, due_at, now_ts, "重复槽位已忽略，未重复执行")
            manual_reason = self._manual_busy_reason()
            if manual_reason:
                return self._consume_skip_locked(
                    plan, slot, due_at, now_ts,
                    f"{manual_reason}，已跳过本次定时同步（不排队）")
            snapshot = plan
        try:
            scope = self._resolve_scope(snapshot)
            scope_error = ""
        except ScheduleError as exc:
            scope = None
            scope_error = str(exc)
        with self._lock:
            if self._stopped:
                return TickOutcome(
                    plan_id=plan_id, action="skipped", started=False,
                    reason="调度器已停止，未执行定时同步", due_at=due_at, slot_id=slot,
                    generation=snapshot.generation)
            latest = self._plans.get(plan_id)
            if (latest is None or not latest.enabled or latest.paused
                    or latest.next_run_at is None or latest.next_run_at > now_ts):
                return None
            due_at = latest.next_run_at
            slot = f"{plan_id}@{int(due_at)}"
            if latest.generation != snapshot.generation or latest.next_run_at != snapshot.next_run_at:
                return None
            if self._active is not None:
                if self._active.plan_id == plan_id:
                    return TickOutcome(
                        plan_id=plan_id, action="skipped", started=False,
                        reason=f"同一计划正在执行（租约 {self._active.lease_id}），本次触发跳过，不排队",
                        due_at=due_at, slot_id=slot, generation=latest.generation,
                        lease_id=self._active.lease_id)
                return self._consume_skip_locked(
                    latest, slot, due_at, now_ts,
                    f"已有计划 {self._active.plan_id} 正在执行，本次定时同步已跳过，不排队")
            if latest.last_slot == slot:
                return self._consume_skip_locked(
                    latest, slot, due_at, now_ts, "重复槽位已忽略，未重复执行")
            manual_reason = self._manual_busy_reason()
            if manual_reason:
                return self._consume_skip_locked(
                    latest, slot, due_at, now_ts,
                    f"{manual_reason}，已跳过本次定时同步（不排队）")
            if _plan_config_key(latest) != _plan_config_key(snapshot):
                return None
            if scope_error:
                return self._consume_skip_locked(
                    latest, slot, due_at, now_ts,
                    f"工作区作用域不可用：{scope_error}")
            if not self._scope_valid():
                return self._consume_skip_locked(
                    latest, slot, due_at, now_ts,
                    "工作区范围在调度检查期间已变化，未执行定时同步；已跳过本次槽位，不排队")
            generation = latest.generation + 1
            lease_id = secrets.token_hex(8)
            lease = RunLease(
                plan_id=plan_id, lease_id=lease_id, generation=generation, slot_id=slot,
                trigger=TRIGGER_SCHEDULED, started_at=now_ts)
            try:
                scheduled = self._with_next_run(latest, now_ts)
            except ScheduleError as exc:
                return TickOutcome(
                    plan_id=plan_id, action="error", started=False,
                    reason=f"计算下一次执行时间失败：{exc}", due_at=due_at, slot_id=slot,
                    generation=latest.generation, persist_error=str(exc))
            reserved = replace(
                scheduled, generation=generation, last_slot=slot, running_lease=lease_id,
                running_trigger=TRIGGER_SCHEDULED, running_started_at=now_ts)
            try:
                self._replace_and_save(reserved, old_plan=latest)
            except ScheduleError as exc:
                return TickOutcome(
                    plan_id=plan_id, action="error", started=False,
                    reason=f"保存槽位预留失败，未执行定时同步：{exc}", due_at=due_at,
                    slot_id=slot, generation=latest.generation, lease_id="",
                    persist_error=str(exc))
            self._active = lease
            plan_for_run = reserved
            if other_due and skipped_outcomes is not None:
                for other_id, _other_due in other_due:
                    if other_id == plan_id:
                        continue
                    other = self._plans.get(other_id)
                    if (other is None or not other.enabled or other.paused
                            or other.next_run_at is None or other.next_run_at > now_ts):
                        continue
                    other_due_at = other.next_run_at
                    other_slot = f"{other_id}@{int(other_due_at)}"
                    if other.last_slot == other_slot:
                        outcome = self._consume_skip_locked(
                            other, other_slot, other_due_at, now_ts,
                            "重复槽位已忽略，未重复执行")
                    else:
                        outcome = self._consume_skip_locked(
                            other, other_slot, other_due_at, now_ts,
                            f"已有计划 {plan_id} 在同一轮检查中执行，本次定时同步已跳过，不排队")
                    skipped_outcomes.append(outcome)
        context = RunContext(
            plan_id=plan_id, trigger=TRIGGER_SCHEDULED, due_at=due_at, slot_id=slot,
            generation=generation, lease_id=lease_id, now=now_ts)
        try:
            batch, engine_error, finished = self._execute_with_lease(
                plan_for_run, context, scope, now_ts)
        except BaseException:
            with self._lock:
                if self._active is not None and self._active.lease_id == lease_id:
                    self._active = None
            raise
        with self._lock:
            persist_error = self._finish_run_locked(
                plan_id, lease_id, TRIGGER_SCHEDULED, batch, finished)
        reason = engine_error or batch.summary_text()
        return TickOutcome(
            plan_id=plan_id, action="ran", started=True, reason=reason, batch=batch,
            due_at=due_at, slot_id=slot, generation=generation, lease_id=lease_id,
            persist_error=persist_error)

    def _advance_skipped_plans(self, skipped_outcomes):
        try:
            current = self._now()
        except Exception:
            return
        changed_error = ""
        with self._lock:
            for outcome in skipped_outcomes:
                if outcome.action != "skipped":
                    continue
                plan = self._plans.get(outcome.plan_id)
                if (plan is None or not plan.enabled or plan.paused
                        or plan.next_run_at is None or plan.next_run_at > current
                        or plan.last_slot != outcome.slot_id):
                    continue
                try:
                    updated = self._with_next_run(plan, current)
                except ScheduleError as exc:
                    changed_error = str(exc)
                    continue
                try:
                    self._replace_and_save(updated, old_plan=plan)
                except ScheduleError as exc:
                    changed_error = str(exc)
            if changed_error:
                self.persist_error = changed_error
                self.last_error = changed_error

    def tick(self, now=None, *, skip_busy_only=False, busy_plan_id=""):
        now_ts = self._now(now)
        if skip_busy_only:
            with self._lock:
                owner = str(busy_plan_id or "").strip()
                if not owner and self._active is not None:
                    owner = self._active.plan_id
                if not owner:
                    return TickReport(now=now_ts, outcomes=())
                try:
                    current_ref = max(now_ts, float(self.clock.now()))
                except Exception:
                    current_ref = now_ts
                due_plans = sorted(
                    (plan for plan in self._plans.values()
                     if plan.plan_id != owner and plan.enabled and not plan.paused
                     and plan.next_run_at is not None and plan.next_run_at <= now_ts),
                    key=lambda item: (item.next_run_at, item.plan_id))
                outcomes = []
                for item in due_plans:
                    latest = self._plans.get(item.plan_id)
                    if (latest is None or not latest.enabled or latest.paused
                            or latest.next_run_at is None or latest.next_run_at > now_ts):
                        continue
                    due_at = latest.next_run_at
                    slot = f"{latest.plan_id}@{int(due_at)}"
                    if latest.last_slot == slot:
                        outcome = self._consume_skip_locked(
                            latest, slot, due_at, now_ts, "重复槽位已忽略，未重复执行",
                            next_ref=current_ref)
                    else:
                        outcome = self._consume_skip_locked(
                            latest, slot, due_at, now_ts,
                            f"已有计划 {owner} 正在执行，本次定时同步已跳过，不排队",
                            next_ref=current_ref)
                    outcomes.append(outcome)
                return TickReport(now=now_ts, outcomes=tuple(outcomes))
        due = []
        with self._lock:
            for plan in sorted(self._plans.values(), key=lambda item: item.plan_id):
                if (plan.enabled and not plan.paused and plan.next_run_at is not None
                        and plan.next_run_at <= now_ts):
                    due.append((plan.plan_id, plan.next_run_at))
            if self._stopped:
                outcomes = tuple(
                    TickOutcome(
                        plan_id=plan_id, action="skipped", started=False,
                        reason="调度器已停止，未执行定时同步", due_at=due_at,
                        slot_id=f"{plan_id}@{int(due_at)}",
                        generation=self._plans[plan_id].generation)
                    for plan_id, due_at in sorted(due, key=lambda item: (item[1], item[0]))
                )
                return TickReport(now=now_ts, outcomes=outcomes)
        due.sort(key=lambda item: (item[1], item[0]))
        outcomes = []
        for index, (plan_id, _due) in enumerate(due):
            rest = tuple(due[index + 1:])
            skipped_outcomes = []
            outcome = self._process_due(
                plan_id, now_ts, other_due=rest, skipped_outcomes=skipped_outcomes)
            if outcome is not None:
                outcomes.append(outcome)
            outcomes.extend(skipped_outcomes)
            if outcome is not None and outcome.action == "ran":
                if skipped_outcomes:
                    self._advance_skipped_plans(skipped_outcomes)
                break
        return TickReport(now=now_ts, outcomes=tuple(outcomes))

    def run_now(self, plan_id, now=None):
        now_ts = self._now(now)
        with self._lock:
            if self._stopped:
                return RunOutcome(plan_id, False, "调度器已停止，未执行立即试跑")
            plan = self._require_plan(plan_id)
            if plan.paused:
                return RunOutcome(plan_id, False, "计划已暂停，未执行立即试跑；请先恢复计划")
            if self._active is not None:
                return RunOutcome(
                    plan_id, False,
                    f"已有同步任务正在执行（计划 {self._active.plan_id}），立即试跑已跳过（不排队）")
            manual_reason = self._manual_busy_reason()
            if manual_reason:
                return RunOutcome(plan_id, False, f"{manual_reason}，立即试跑已跳过，请稍后重试")
            snapshot = plan
        try:
            scope = self._resolve_scope(snapshot)
        except ScheduleError as exc:
            return RunOutcome(plan_id, False, f"工作区作用域不可用：{exc}")
        with self._lock:
            if self._stopped:
                return RunOutcome(plan_id, False, "调度器已停止，未执行立即试跑")
            plan = self._require_plan(plan_id)
            if plan.paused:
                return RunOutcome(plan_id, False, "计划已暂停，未执行立即试跑；请先恢复计划")
            if self._active is not None:
                return RunOutcome(
                    plan_id, False,
                    f"已有同步任务正在执行（计划 {self._active.plan_id}），立即试跑已跳过（不排队）")
            manual_reason = self._manual_busy_reason()
            if manual_reason:
                return RunOutcome(plan_id, False, f"{manual_reason}，立即试跑已跳过，请稍后重试")
            if _plan_config_key(plan) != _plan_config_key(snapshot):
                return RunOutcome(
                    plan_id, False, "计划配置在试跑准备期间已变化，未执行立即试跑；请重新试跑")
            if not self._scope_valid():
                return RunOutcome(
                    plan_id, False, "工作区范围在试跑准备期间已变化，未执行立即试跑；请重新试跑")
            generation = plan.generation + 1
            lease_id = secrets.token_hex(8)
            slot = f"manual@{generation}@{int(now_ts)}"
            lease = RunLease(
                plan_id=plan_id, lease_id=lease_id, generation=generation, slot_id=slot,
                trigger=TRIGGER_MANUAL, started_at=now_ts)
            try:
                scheduled = self._with_next_run(plan, now_ts)
            except ScheduleError as exc:
                return RunOutcome(
                    plan_id, False, f"计算下一次执行时间失败：{exc}",
                    slot_id=slot, generation=plan.generation, persist_error=str(exc))
            reserved = replace(
                scheduled, generation=generation, last_slot=slot, running_lease=lease_id,
                running_trigger=TRIGGER_MANUAL, running_started_at=now_ts)
            try:
                self._replace_and_save(reserved, old_plan=plan)
            except ScheduleError as exc:
                return RunOutcome(
                    plan_id, False, f"保存运行预留失败，未执行立即试跑：{exc}",
                    slot_id=slot, generation=plan.generation, persist_error=str(exc))
            self._active = lease
            plan_for_run = reserved
        context = RunContext(
            plan_id=plan_id, trigger=TRIGGER_MANUAL, due_at=None, slot_id=slot,
            generation=generation, lease_id=lease_id, now=now_ts)
        batch, engine_error, finished = self._execute_with_lease(
            plan_for_run, context, scope, now_ts)
        with self._lock:
            persist_error = self._finish_run_locked(
                plan_id, lease_id, TRIGGER_MANUAL, batch, finished)
        reason = engine_error or batch.summary_text()
        return RunOutcome(
            plan_id, True, reason, batch=batch, slot_id=slot, generation=generation,
            lease_id=lease_id, persist_error=persist_error)
