"""多设备同步状态总览：状态模型、本机远端实测、设备快照交换与总览聚合。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

import relay
from relay import Identity, MergeConflict, MergePending, Stop

SNAPSHOT_VERSION = 1
DEFAULT_EXPIRY_SECONDS = 24 * 60 * 60
FUTURE_TOLERANCE_SECONDS = 300
MAX_SNAPSHOT_BYTES = 1024 * 1024
MAX_SNAPSHOT_REPOS = 2000
SETTINGS_KEY = "device_status_v1"

STATUS_CONFLICT = "conflict"
STATUS_DIVERGED = "diverged"
STATUS_DIRTY = "dirty"
STATUS_AHEAD = "ahead"
STATUS_BEHIND = "behind"
STATUS_SYNCED = "synced"
STATUS_UNKNOWN = "unknown"
STATUS_CODES = (STATUS_CONFLICT, STATUS_DIVERGED, STATUS_DIRTY,
                STATUS_AHEAD, STATUS_BEHIND, STATUS_SYNCED, STATUS_UNKNOWN)
STATUS_LABELS = {
    STATUS_CONFLICT: "冲突",
    STATUS_DIVERGED: "分叉",
    STATUS_DIRTY: "本机未提交",
    STATUS_AHEAD: "待推送",
    STATUS_BEHIND: "待拉取",
    STATUS_SYNCED: "已同步",
    STATUS_UNKNOWN: "未知",
}
RISK_STATUSES = frozenset({STATUS_CONFLICT, STATUS_DIVERGED, STATUS_DIRTY,
                           STATUS_AHEAD, STATUS_BEHIND, STATUS_UNKNOWN})

SOURCE_LIVE = "remote_live"
SOURCE_REPORTED = "device_report"
SOURCE_LOCAL = "local_only"
SOURCE_LABELS = {
    SOURCE_LIVE: "远端实测",
    SOURCE_REPORTED: "设备最后上报",
    SOURCE_LOCAL: "本机本地（未核验远端）",
}

DEVICE_OK = "ok"
DEVICE_DISABLED = "disabled"
DEVICE_OFFLINE = "offline"
DEVICE_EMPTY = "empty"
DEVICE_STALE = "stale"
DEVICE_AUTH_FAILED = "auth_failed"
DEVICE_CORRUPTED = "corrupted"
DEVICE_INVALID = "invalid"
DEVICE_UNKNOWN = "unknown"
DEVICE_PARTIAL = "partial"
PUBLISH_STALE = "stale_refresh"
PUBLISH_STALE_MESSAGE = "刷新已过期或已取消，已跳过旧快照上报（未写入旧状态）"
MULTI_COPY_SUMMARY = "同仓库同分支存在多个本地副本且状态不一致，状态未知"
DEVICE_STATE_LABELS = {
    DEVICE_OK: "正常",
    DEVICE_DISABLED: "未开启",
    DEVICE_OFFLINE: "离线/读取失败",
    DEVICE_EMPTY: "无快照",
    DEVICE_STALE: "已过期",
    DEVICE_AUTH_FAILED: "授权失败",
    DEVICE_CORRUPTED: "快照损坏",
    DEVICE_INVALID: "设置无效",
    DEVICE_UNKNOWN: "未知",
    DEVICE_PARTIAL: "部分异常",
}

MODE_SNAPSHOT = "snapshot"
MODE_PUSH = "push"
MODE_SYNC = "sync"

_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_GITHUB_RE = re.compile(r"git@github\.com:([\w-]+)/([\w.-]+?)(?:\.git)?$", re.I)
_BRANCH_BAD_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")
_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,})\b")
_URL_CRED_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@")
_SECRET_ASSIGN_RE = re.compile(r"(?i)\b(token|password|passwd|secret)\s*[=:]\s*([^\s'\"]+)")
_AUTH_HINTS = (
    "permission denied", "authentication failed", "could not read username",
    "could not read password", "publickey", "access denied", "terminal prompts disabled",
    "invalid username or password", "not authorized", "unauthenticated", "401", "403",
    "gh auth", "gh 登录", "私钥不可用", "未配置", "请为仓库指定凭证", "gh 登录凭证仅适用于",
    "请选择存在的 ssh 私钥",
)
_PUSH_REJECT_HINTS = (
    "rejected", "non-fast-forward", "fetch first", "failed to push some refs",
    "updates were rejected", "cannot lock ref", "remote contains work", "stale info",
)


class DeviceSettingsError(Stop):
    """设备快照设置或存储边界不满足继续条件。"""


class SnapshotFormatError(Stop):
    """设备快照格式无效或版本不支持。"""


def redact(text, *, secret_paths=()):
    """移除文本中的 token、带凭据 URL、密钥路径等敏感片段。"""
    out = str(text or "")
    out = _TOKEN_RE.sub("***", out)
    out = _URL_CRED_RE.sub(r"\1***@", out)
    out = _SECRET_ASSIGN_RE.sub(r"\1=***", out)
    for item in secret_paths:
        if not item:
            continue
        raw = str(item)
        if raw:
            out = out.replace(raw, "***")
        name = Path(raw).name
        if name and name not in (".", ".."):
            out = out.replace(name, "***")
    return out


def _has_control(value):
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def parse_utc(value):
    """解析带时区的 ISO 8601 时间为 UTC datetime；兼容 Python 3.10 的 Z 后缀。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("时间缺失或无效")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"时间格式无效：{value}") from exc
    if dt.tzinfo is None:
        raise ValueError(f"时间缺少时区：{value}")
    return dt.astimezone(timezone.utc)


def utc_now(now=None):
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        dt = now
    elif isinstance(now, (int, float)):
        dt = datetime.fromtimestamp(now, timezone.utc)
    else:
        dt = parse_utc(now)
    if dt.tzinfo is None:
        raise ValueError("时间缺少时区")
    return dt.astimezone(timezone.utc)


def iso_utc(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_now_iso(now=None):
    return iso_utc(utc_now(now))


def display_time(value):
    """供界面展示的本地时间；空值或非法值原样/占位返回。"""
    if not value:
        return "—"
    try:
        dt = parse_utc(value).astimezone()
    except ValueError:
        return str(value)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def human_duration(seconds):
    seconds = int(seconds)
    if seconds % 3600 == 0:
        return f"{seconds // 3600} 小时"
    if seconds % 60 == 0:
        return f"{seconds // 60} 分钟"
    return f"{seconds} 秒"


def validate_branch(branch):
    if not isinstance(branch, str) or not branch:
        raise DeviceSettingsError("设备快照设置无效：分支名不能为空")
    if (branch.startswith(("-", "/", ".")) or branch.endswith(("/", ".", ".lock"))
            or ".." in branch or "//" in branch or "@{" in branch
            or _BRANCH_BAD_RE.search(branch)):
        raise DeviceSettingsError(f"设备快照设置无效：分支名不合法 · {branch}")
    return branch


def validate_directory(directory):
    if not isinstance(directory, str) or not directory:
        raise DeviceSettingsError("设备快照设置无效：目录不能为空")
    if directory.startswith("/") or "\\" in directory or ":" in directory or _has_control(directory):
        raise DeviceSettingsError(f"设备快照设置无效：目录必须为安全的相对路径 · {directory}")
    for part in directory.split("/"):
        if part in ("", ".", ".."):
            raise DeviceSettingsError(f"设备快照设置无效：目录不能包含空段、. 或 .. · {directory}")
    return directory


def validate_device_id(device_id):
    if device_id and not _DEVICE_ID_RE.fullmatch(device_id):
        raise DeviceSettingsError("设备快照设置无效：设备 ID 只能包含字母、数字、下划线和连字符")
    return device_id


def validate_device_name(device_name):
    if not isinstance(device_name, str):
        raise DeviceSettingsError("设备快照设置无效：设备名无效")
    if len(device_name) > 80 or _has_control(device_name):
        raise DeviceSettingsError("设备快照设置无效：设备名需为 80 字以内且不含控制字符")
    return device_name


def validate_expiry(value):
    if type(value) is not int or value <= 0:
        raise DeviceSettingsError("设备快照设置无效：过期阈值必须为正整数秒")
    return value


def _canonical_remote_text(url):
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text and not re.match(r"^[^/\s]+@[^:/\s]+:", text):
        path = Path(text).expanduser()
        try:
            return str(path.resolve())
        except OSError:
            return str(path.absolute())
    clean = _URL_CRED_RE.sub(r"\1", text)
    match = re.match(r"^([^/@\s]+)@([^:/\s]+):(.+)$", clean)
    if match:
        return f"{match.group(2).lower()}:{match.group(3)}".rstrip("/")
    if "://" in clean:
        scheme, rest = clean.split("://", 1)
        host, sep, tail = rest.partition("/")
        clean = f"{scheme.lower()}://{host.lower()}{sep}{tail}"
    return clean.rstrip("/")


def repo_key(url="", path=None):
    """稳定且不含本机路径的仓库键：GitHub slug、远端哈希或无远端路径哈希。"""
    raw = str(url or "").strip()
    if raw:
        canonical = relay.ssh_url(raw)
        match = _GITHUB_RE.fullmatch(canonical)
        if match:
            return f"github:{match.group(1).casefold()}/{match.group(2).casefold()}"
        text = _canonical_remote_text(raw)
        if text:
            return "remote-sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    if path is not None:
        try:
            resolved = str(Path(path).resolve())
        except OSError:
            resolved = str(Path(path).absolute())
        return "path-sha256:" + hashlib.sha256(resolved.encode("utf-8")).hexdigest()
    return "path-sha256:" + hashlib.sha256(b"").hexdigest()


def _remote_url_for_git(remote):
    text = str(remote or "").strip()
    if "://" in text or re.match(r"^[^/\s]+@[^:/\s]+:", text):
        return text
    return str(Path(text).expanduser().resolve())


def suggested_preview_mode(status):
    if status == STATUS_DIRTY:
        return MODE_SNAPSHOT
    if status == STATUS_AHEAD:
        return MODE_PUSH
    return MODE_SYNC


@dataclass(frozen=True)
class DeviceSettings:
    enabled: bool = False
    remote: str = ""
    branch: str = "main"
    directory: str = "devices"
    device_id: str = ""
    device_name: str = ""
    expiry_seconds: int = DEFAULT_EXPIRY_SECONDS
    extra: dict = field(default_factory=dict, compare=False, repr=False)
    last_error: str = field(default="", compare=False)

    @classmethod
    def load(cls, settings):
        if settings is None:
            return cls()
        raw = settings.value(SETTINGS_KEY, "")
        if not raw:
            return cls()
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            return cls(last_error="设备快照设置格式无效，已按未开启处理")
        if not isinstance(data, dict):
            return cls(last_error="设备快照设置格式无效，已按未开启处理")
        known = {"enabled", "remote", "branch", "directory", "device_id",
                 "device_name", "expiry_seconds"}
        extra = {k: v for k, v in data.items() if k not in known}
        errors = []
        enabled = data.get("enabled", False)
        if not isinstance(enabled, bool):
            enabled = False
            errors.append("启用开关类型无效")
        remote = data.get("remote", "")
        if not isinstance(remote, str):
            remote = ""
            errors.append("快照远端类型无效")
        branch = data.get("branch", "main")
        if not isinstance(branch, str):
            branch = "main"
            errors.append("分支类型无效")
        directory = data.get("directory", "devices")
        if not isinstance(directory, str):
            directory = "devices"
            errors.append("目录类型无效")
        device_id = data.get("device_id", "")
        if not isinstance(device_id, str):
            device_id = ""
            errors.append("设备 ID 类型无效")
        elif device_id and not _DEVICE_ID_RE.fullmatch(device_id):
            device_id = ""
            errors.append("设备 ID 格式无效")
        device_name = data.get("device_name", "")
        if not isinstance(device_name, str):
            device_name = ""
            errors.append("设备名类型无效")
        expiry = data.get("expiry_seconds", DEFAULT_EXPIRY_SECONDS)
        if type(expiry) is not int or expiry <= 0:
            expiry = DEFAULT_EXPIRY_SECONDS
            errors.append("过期阈值类型无效")
        return cls(
            enabled=enabled, remote=remote, branch=branch, directory=directory,
            device_id=device_id, device_name=device_name, expiry_seconds=expiry,
            extra=extra,
            last_error=("设备快照设置部分无效：" + "、".join(errors)) if errors else "",
        )

    def save(self, settings):
        data = {
            "enabled": bool(self.enabled),
            "remote": str(self.remote).strip(),
            "branch": str(self.branch).strip(),
            "directory": str(self.directory).strip(),
            "device_id": str(self.device_id).strip(),
            "device_name": str(self.device_name).strip(),
            "expiry_seconds": self.expiry_seconds,
        }
        for key, value in (self.extra or {}).items():
            if key not in data:
                data[key] = value
        settings.setValue(SETTINGS_KEY, json.dumps(data, ensure_ascii=False, sort_keys=True))
        sync = getattr(settings, "sync", None)
        if callable(sync):
            sync()

    def normalized(self, *, require_enabled=True):
        if not isinstance(self.enabled, bool):
            raise DeviceSettingsError("设备快照设置无效：启用开关无效")
        remote = str(self.remote or "").strip()
        if require_enabled and self.enabled and not remote:
            raise DeviceSettingsError("设备快照设置无效：已开启多设备同步状态交换，但尚未填写快照远端")
        branch = validate_branch(str(self.branch or "main").strip())
        directory = validate_directory(str(self.directory or "devices").strip())
        expiry = validate_expiry(self.expiry_seconds)
        device_id = validate_device_id(str(self.device_id or "").strip())
        device_name = validate_device_name(str(self.device_name or "").strip())
        return replace(self, remote=remote, branch=branch, directory=directory,
                       expiry_seconds=expiry, device_id=device_id, device_name=device_name)

    def ensure_device(self):
        if not self.enabled:
            return self
        normalized = self.normalized()
        device_id = normalized.device_id or secrets.token_hex(8)
        device_name = normalized.device_name or f"设备-{device_id[:6]}"
        return replace(normalized, device_id=device_id, device_name=device_name)


def default_store_dir():
    return Path.home() / ".reporelay" / "device-snapshots"


@dataclass(frozen=True)
class RepoState:
    repo_key: str
    branch: str
    status: str
    dirty: bool = False
    dirty_count: int = 0
    ahead: int = 0
    behind: int = 0
    diverged: bool = False
    conflict: bool = False
    verified_at: str = ""
    summary: str = ""
    reason: str = field(default="", compare=False)
    repo_path: Path | None = field(default=None, compare=False)
    realtime: bool = field(default=True, compare=False)
    verified_remote: bool = field(default=True, compare=False)

    @property
    def status_label(self):
        return STATUS_LABELS.get(self.status, self.status)

    @property
    def is_risk(self):
        return self.status in RISK_STATUSES

    @property
    def display_name(self):
        return self.repo_path.name if self.repo_path is not None else self.repo_key

    def snapshot_dict(self):
        return {
            "key": self.repo_key,
            "branch": self.branch,
            "status": self.status,
            "dirty": bool(self.dirty),
            "dirty_count": int(self.dirty_count),
            "ahead": int(self.ahead),
            "behind": int(self.behind),
            "diverged": bool(self.diverged),
            "conflict": bool(self.conflict),
            "verified_at": self.verified_at,
            "summary": snapshot_summary(self),
        }


def snapshot_summary(state):
    status = state.status
    if status == STATUS_CONFLICT:
        return "存在未解决合并冲突"
    if status == STATUS_DIVERGED:
        return f"分叉：本地领先 {state.ahead}，远端领先 {state.behind} 个提交"
    if status == STATUS_DIRTY:
        parts = [f"本机未提交 {state.dirty_count} 项"]
        if state.ahead:
            parts.append(f"待推送 {state.ahead} 个提交")
        if state.behind:
            parts.append(f"待拉取 {state.behind} 个提交")
        return " · ".join(parts)
    if status == STATUS_AHEAD:
        return f"待推送 {state.ahead} 个提交"
    if status == STATUS_BEHIND:
        return f"待拉取 {state.behind} 个提交"
    if status == STATUS_SYNCED:
        return "与远端一致，本地干净"
    if (state.summary == MULTI_COPY_SUMMARY and not state.dirty
            and state.dirty_count == 0 and state.ahead == 0
            and state.behind == 0 and not state.diverged and not state.conflict):
        return MULTI_COPY_SUMMARY
    return "状态未知"


def _strict_bool(value, name):
    if not isinstance(value, bool):
        raise SnapshotFormatError(f"快照字段 {name} 必须为布尔值")
    return value


def _strict_int(value, name):
    if type(value) is not int or value < 0:
        raise SnapshotFormatError(f"快照字段 {name} 必须为非负整数")
    return value


def _strict_text(value, name, *, limit, allow_empty=True):
    if not isinstance(value, str):
        raise SnapshotFormatError(f"快照字段 {name} 必须为字符串")
    if not allow_empty and not value:
        raise SnapshotFormatError(f"快照字段 {name} 不能为空")
    if len(value) > limit:
        raise SnapshotFormatError(f"快照字段 {name} 超过长度上限 {limit}")
    if _has_control(value):
        raise SnapshotFormatError(f"快照字段 {name} 含控制字符")
    return value


def _repo_state_from_snapshot_dict(data):
    if not isinstance(data, dict):
        raise SnapshotFormatError("快照仓库项必须为对象")
    key = _strict_text(data.get("key"), "repos[].key", limit=256, allow_empty=False)
    branch = _strict_text(data.get("branch"), "repos[].branch", limit=255)
    status = data.get("status")
    if status not in STATUS_CODES:
        raise SnapshotFormatError(f"快照仓库状态无效：{status!r}")
    dirty = _strict_bool(data.get("dirty"), "repos[].dirty")
    dirty_count = _strict_int(data.get("dirty_count"), "repos[].dirty_count")
    ahead = _strict_int(data.get("ahead"), "repos[].ahead")
    behind = _strict_int(data.get("behind"), "repos[].behind")
    diverged = _strict_bool(data.get("diverged"), "repos[].diverged")
    conflict = _strict_bool(data.get("conflict"), "repos[].conflict")
    verified = _strict_text(data.get("verified_at"), "repos[].verified_at", limit=64, allow_empty=False)
    try:
        parse_utc(verified)
    except ValueError as exc:
        raise SnapshotFormatError(f"快照仓库最后核验时间无效：{exc}") from exc
    summary = _strict_text(data.get("summary"), "repos[].summary", limit=200)
    _validate_state_consistency(status, dirty, dirty_count, ahead, behind, diverged, conflict)
    state = RepoState(
        key, branch, status, dirty, dirty_count, ahead, behind, diverged, conflict,
        summary=summary)
    return RepoState(
        repo_key=key, branch=branch, status=status, dirty=dirty, dirty_count=dirty_count,
        ahead=ahead, behind=behind, diverged=diverged, conflict=conflict,
        verified_at=verified, summary=snapshot_summary(state),
        realtime=False,
    )


def _validate_state_consistency(status, dirty, dirty_count, ahead, behind, diverged, conflict):
    def bad(msg):
        raise SnapshotFormatError(f"快照状态与计数字段不一致：{msg}")
    if status == STATUS_SYNCED and (dirty or dirty_count or ahead or behind or diverged or conflict):
        bad("已同步必须本地干净且与远端一致")
    if status == STATUS_CONFLICT and not conflict:
        bad("冲突状态必须 conflict=true")
    if status == STATUS_DIVERGED and (not diverged or ahead <= 0 or behind <= 0):
        bad("分叉必须 diverged=true 且本地/远端均领先")
    if status == STATUS_DIRTY and (not dirty or dirty_count <= 0):
        bad("本机未提交必须 dirty=true 且 dirty_count>0")
    if status == STATUS_AHEAD and (ahead <= 0 or behind or dirty or diverged or conflict):
        bad("待推送必须 ahead>0、behind=0 且无其他未决状态")
    if status == STATUS_BEHIND and (behind <= 0 or ahead or dirty or diverged or conflict):
        bad("待拉取必须 behind>0、ahead=0 且无其他未决状态")


@dataclass(frozen=True)
class DeviceSnapshot:
    device_id: str
    device_name: str
    generated_at: str
    repos: tuple[RepoState, ...] = ()
    version: int = SNAPSHOT_VERSION

    @classmethod
    def from_states(cls, states, *, device_id, device_name, now=None):
        validate_device_id(str(device_id or ""))
        validate_device_name(str(device_name or ""))
        if not isinstance(device_id, str) or not device_id:
            raise SnapshotFormatError("设备 ID 不能为空")
        if not isinstance(device_name, str) or not device_name:
            raise SnapshotFormatError("设备名不能为空")
        stamp = utc_now_iso(now)
        groups = {}
        order = []
        for state in states:
            if not isinstance(state, RepoState):
                raise SnapshotFormatError("仓库状态项类型无效")
            entry = RepoState(
                repo_key=state.repo_key,
                branch=state.branch,
                status=state.status,
                dirty=bool(state.dirty),
                dirty_count=int(state.dirty_count),
                ahead=int(state.ahead),
                behind=int(state.behind),
                diverged=bool(state.diverged),
                conflict=bool(state.conflict),
                verified_at=state.verified_at or stamp,
                summary=snapshot_summary(state),
                realtime=False,
            )
            group_key = (entry.repo_key, entry.branch)
            if group_key not in groups:
                groups[group_key] = []
                order.append(group_key)
            groups[group_key].append(entry)

        def earliest_verified(entries):
            parsed = []
            for entry in entries:
                try:
                    parsed.append((parse_utc(entry.verified_at), entry.verified_at))
                except ValueError:
                    return entries[0].verified_at
            return min(parsed, key=lambda item: item[0])[1]

        def signature(entry):
            return (entry.status, entry.dirty, entry.dirty_count, entry.ahead,
                    entry.behind, entry.diverged, entry.conflict)

        normalized = []
        for group_key in order:
            entries = groups[group_key]
            if len(entries) == 1:
                normalized.append(entries[0])
                continue
            verified = earliest_verified(entries)
            if len({signature(entry) for entry in entries}) == 1:
                first = entries[0]
                canonical = RepoState(
                    repo_key=first.repo_key, branch=first.branch,
                    status=first.status, dirty=first.dirty,
                    dirty_count=first.dirty_count, ahead=first.ahead,
                    behind=first.behind, diverged=first.diverged,
                    conflict=first.conflict, summary="")
                normalized.append(RepoState(
                    repo_key=first.repo_key, branch=first.branch,
                    status=first.status, dirty=first.dirty,
                    dirty_count=first.dirty_count, ahead=first.ahead,
                    behind=first.behind, diverged=first.diverged,
                    conflict=first.conflict, verified_at=verified,
                    summary=snapshot_summary(canonical), realtime=False))
            else:
                normalized.append(RepoState(
                    repo_key=group_key[0], branch=group_key[1],
                    status=STATUS_UNKNOWN, verified_at=verified,
                    summary=MULTI_COPY_SUMMARY, realtime=False))
        return cls(device_id=device_id, device_name=device_name,
                   generated_at=stamp, repos=tuple(normalized))

    def to_dict(self):
        return {
            "version": self.version,
            "device": {"id": self.device_id, "name": self.device_name},
            "generated_at": self.generated_at,
            "repos": [state.snapshot_dict() for state in self.repos],
        }

    def to_json(self):
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise SnapshotFormatError("快照顶层必须为对象")
        version = data.get("version")
        if type(version) is not int:
            raise SnapshotFormatError("快照缺少有效的版本号")
        if version != SNAPSHOT_VERSION:
            raise SnapshotFormatError(f"快照版本不受支持：{version}")
        device = data.get("device")
        if not isinstance(device, dict):
            raise SnapshotFormatError("快照缺少设备信息")
        device_id = device.get("id")
        if not isinstance(device_id, str) or not _DEVICE_ID_RE.fullmatch(device_id):
            raise SnapshotFormatError("快照设备 ID 无效")
        device_name = device.get("name")
        if not isinstance(device_name, str) or not device_name or len(device_name) > 80 or _has_control(device_name):
            raise SnapshotFormatError("快照设备名无效")
        generated_at = data.get("generated_at")
        if not isinstance(generated_at, str):
            raise SnapshotFormatError("快照缺少生成时间")
        try:
            parse_utc(generated_at)
        except ValueError as exc:
            raise SnapshotFormatError(f"快照生成时间无效：{exc}") from exc
        repos = data.get("repos")
        if not isinstance(repos, list):
            raise SnapshotFormatError("快照 repos 必须为数组")
        if len(repos) > MAX_SNAPSHOT_REPOS:
            raise SnapshotFormatError(f"快照仓库数量超过上限 {MAX_SNAPSHOT_REPOS}")
        states = []
        seen = set()
        for entry in repos:
            state = _repo_state_from_snapshot_dict(entry)
            duplicate_key = (state.repo_key, state.branch)
            if duplicate_key in seen:
                raise SnapshotFormatError(f"快照包含重复的仓库键与分支：{state.repo_key} / {state.branch}")
            seen.add(duplicate_key)
            states.append(state)
        return cls(device_id=device_id, device_name=device_name,
                   generated_at=generated_at.strip(), repos=tuple(states))


@dataclass(frozen=True)
class SnapshotReadError:
    path: str
    device_key: str
    device_name: str
    message: str


@dataclass(frozen=True)
class PullResult:
    ok: bool
    state: str
    snapshots: tuple[DeviceSnapshot, ...] = ()
    errors: tuple[SnapshotReadError, ...] = ()
    message: str = ""


@dataclass(frozen=True)
class PublishResult:
    ok: bool
    state: str
    message: str = ""
    commit: str = ""


@dataclass(frozen=True)
class DeviceSummary:
    device_id: str
    device_name: str
    is_local: bool
    state: str
    message: str
    reported_at: str = ""

    @property
    def key(self):
        return self.device_id or self.device_name

    @property
    def state_label(self):
        return DEVICE_STATE_LABELS.get(self.state, self.state)


@dataclass(frozen=True)
class DeviceRepoRow:
    repo_key: str
    repo_name: str
    branch: str
    device_id: str
    device_name: str
    status: str
    source: str
    last_verified: str
    reported_at: str
    reason: str
    summary: str = ""
    expired: bool = False
    is_local: bool = False
    realtime: bool = False
    repo_path: Path | None = None

    @property
    def status_label(self):
        base = STATUS_LABELS.get(self.status, self.status)
        return "未知（已过期）" if self.expired and self.status == STATUS_UNKNOWN else base

    @property
    def source_label(self):
        return SOURCE_LABELS.get(self.source, self.source)

    @property
    def device_key(self):
        return self.device_id or self.device_name

    @property
    def is_risk(self):
        return self.status in RISK_STATUSES

    @property
    def suggested_mode(self):
        return suggested_preview_mode(self.status)


@dataclass(frozen=True)
class DeviceOverview:
    enabled: bool
    state: str
    message: str
    generated_at: str
    rows: tuple[DeviceRepoRow, ...] = ()
    devices: tuple[DeviceSummary, ...] = ()

    @property
    def state_label(self):
        return DEVICE_STATE_LABELS.get(self.state, self.state)

    @property
    def risk_count(self):
        return sum(1 for row in self.rows if row.is_risk)


def _local_rows(settings, local_statuses, now_dt):
    device_id = settings.device_id or "local"
    device_name = settings.device_name or "本机"
    rows = []
    for state in local_statuses:
        if not isinstance(state, RepoState):
            continue
        verified = state.verified_at or iso_utc(now_dt)
        reason = state.reason or _local_reason(state)
        source = SOURCE_LIVE if state.verified_remote else SOURCE_LOCAL
        rows.append(DeviceRepoRow(
            repo_key=state.repo_key,
            repo_name=state.repo_path.name if state.repo_path is not None else state.repo_key,
            branch=state.branch,
            device_id=device_id,
            device_name=device_name,
            status=state.status,
            source=source,
            last_verified=verified,
            reported_at="",
            reason=reason,
            summary=state.summary or snapshot_summary(state),
            expired=False,
            is_local=True,
            realtime=state.verified_remote,
            repo_path=state.repo_path,
        ))
    return rows


def _local_reason(state):
    status = state.status
    if status == STATUS_CONFLICT:
        return "存在未解决的合并冲突"
    if status == STATUS_DIVERGED:
        return f"本地与远端分叉（本地领先 {state.ahead}，远端领先 {state.behind}），需手动整合"
    if status == STATUS_DIRTY:
        return f"本机有 {state.dirty_count} 项未提交改动，未满足已同步条件"
    if status == STATUS_AHEAD:
        return f"本地领先远端 {state.ahead} 个提交，待推送"
    if status == STATUS_BEHIND:
        return f"远端领先本地 {state.behind} 个提交，待拉取"
    if status == STATUS_SYNCED:
        return "已通过远端实测核验：与远端一致且本地无未提交改动"
    return "状态未知"


def _is_future(dt, now_dt):
    return (dt - now_dt).total_seconds() > FUTURE_TOLERANCE_SECONDS


def _sort_rows(rows):
    return tuple(sorted(rows, key=lambda row: (
        0 if row.is_risk else 1,
        0 if row.is_local else 1,
        row.repo_key,
        row.device_name,
        row.branch,
        row.source,
    )))


def build_overview(settings, local_statuses=(), *, pull_result=None, now=None):
    """聚合本机实测与设备快照读取结果；纯函数，不访问网络或磁盘。"""
    settings = settings or DeviceSettings()
    now_dt = utc_now(now)
    stamp = iso_utc(now_dt)
    local_states = tuple(s for s in (local_statuses or ()) if isinstance(s, RepoState))
    local_id = settings.device_id or "local"
    local_name = settings.device_name or "本机"
    local_rows = _local_rows(settings, local_states, now_dt)
    if not local_rows:
        local_message = "本机暂无仓库状态"
    elif any(row.source == SOURCE_LIVE for row in local_rows):
        local_message = f"本机远端实测 {len(local_rows)} 个仓库"
    else:
        local_message = f"本机本地信息 {len(local_rows)} 个仓库（未核验远端）"
    local_summary = DeviceSummary(local_id, local_name, True, DEVICE_OK, local_message)
    expiry = settings.expiry_seconds if type(settings.expiry_seconds) is int and settings.expiry_seconds > 0 else DEFAULT_EXPIRY_SECONDS
    duration = human_duration(expiry)

    if not settings.enabled:
        other = DeviceSummary("", "其他设备", False, DEVICE_DISABLED,
                              "未开启跨设备状态交换，其他设备状态未知")
        message = ("多设备同步状态交换未开启：仅展示本机可用信息，其他设备状态未知。"
                   "可在设置中启用并填写私有快照远端。")
        return DeviceOverview(
            enabled=False, state=DEVICE_DISABLED, message=message, generated_at=stamp,
            rows=_sort_rows(local_rows), devices=(local_summary, other))

    rows = list(local_rows)
    summaries = [local_summary]
    errors = []
    if pull_result is None:
        other = DeviceSummary("", "其他设备", False, DEVICE_UNKNOWN,
                              "尚未读取设备快照，其他设备状态未知")
        return DeviceOverview(
            enabled=True, state=DEVICE_UNKNOWN,
            message="尚未读取设备快照，其他设备状态未知",
            generated_at=stamp, rows=_sort_rows(rows), devices=(local_summary, other))

    if pull_result.state != DEVICE_OK:
        state = pull_result.state if pull_result.state in {
            DEVICE_DISABLED, DEVICE_OFFLINE, DEVICE_AUTH_FAILED, DEVICE_EMPTY,
            DEVICE_INVALID, DEVICE_UNKNOWN,
        } else DEVICE_OFFLINE
        detail = pull_result.message or DEVICE_STATE_LABELS.get(state, "状态未知")
        other = DeviceSummary("", "其他设备", False, state, detail)
        message = detail if "其他设备" in detail else f"{detail}；其他设备状态未知"
        return DeviceOverview(
            enabled=state != DEVICE_DISABLED, state=state, message=message,
            generated_at=stamp, rows=_sort_rows(rows), devices=(local_summary, other))

    issues = {"stale": 0, "corrupted": 0}
    other_count = 0
    ok_devices = 0
    for err in pull_result.errors or ():
        issues["corrupted"] += 1
        other_count += 1
        device_key = err.device_key or err.path
        device_name = err.device_name or f"未知设备（{device_key or 'snapshot'}）"
        msg = err.message or "读取设备快照失败，状态未知"
        summaries.append(DeviceSummary(device_key, device_name, False, DEVICE_CORRUPTED, msg))
        rows.append(DeviceRepoRow(
            repo_key=f"snapshot-error:{device_key or 'unknown'}",
            repo_name=f"设备快照（{device_name}）",
            branch="",
            device_id=device_key,
            device_name=device_name,
            status=STATUS_UNKNOWN,
            source=SOURCE_REPORTED,
            last_verified="",
            reported_at="",
            reason=f"读取设备快照失败：{msg}；该设备状态未知，不视为已同步",
            summary="状态未知",
        ))

    for snapshot in pull_result.snapshots or ():
        if settings.device_id and snapshot.device_id == settings.device_id:
            continue
        other_count += 1
        reported_at = snapshot.generated_at
        try:
            generated_dt = parse_utc(reported_at)
        except ValueError as exc:
            issues["corrupted"] += 1
            msg = f"快照生成时间无效：{exc}"
            summaries.append(DeviceSummary(snapshot.device_id, snapshot.device_name, False,
                                           DEVICE_CORRUPTED, msg, reported_at))
            rows.append(DeviceRepoRow(
                repo_key=f"snapshot-error:{snapshot.device_id}",
                repo_name=f"设备快照（{snapshot.device_name}）",
                branch="", device_id=snapshot.device_id, device_name=snapshot.device_name,
                status=STATUS_UNKNOWN, source=SOURCE_REPORTED, last_verified="",
                reported_at=reported_at, reason=f"读取设备快照失败：{msg}；该设备状态未知，不视为已同步",
                summary="状态未知"))
            continue
        if _is_future(generated_dt, now_dt):
            issues["corrupted"] += 1
            msg = f"设备快照上报时间晚于本机时间（{reported_at}），状态未知"
            summaries.append(DeviceSummary(snapshot.device_id, snapshot.device_name, False,
                                           DEVICE_CORRUPTED, msg, reported_at))
            rows.append(DeviceRepoRow(
                repo_key=f"snapshot-error:{snapshot.device_id}",
                repo_name=f"设备快照（{snapshot.device_name}）",
                branch="", device_id=snapshot.device_id, device_name=snapshot.device_name,
                status=STATUS_UNKNOWN, source=SOURCE_REPORTED, last_verified="",
                reported_at=reported_at, reason=msg, summary="状态未知"))
            continue
        device_expired = (now_dt - generated_dt).total_seconds() > expiry
        if device_expired:
            issues["stale"] += 1
            msg = (f"设备最后上报已超过 {duration}，已过期，状态未知"
                   f"（最后上报时间 {reported_at}，非实时状态）")
            summaries.append(DeviceSummary(snapshot.device_id, snapshot.device_name, False,
                                           DEVICE_STALE, msg, reported_at))
            for state in snapshot.repos:
                rows.append(DeviceRepoRow(
                    repo_key=state.repo_key,
                    repo_name=state.repo_key,
                    branch=state.branch,
                    device_id=snapshot.device_id,
                    device_name=snapshot.device_name,
                    status=STATUS_UNKNOWN,
                    source=SOURCE_REPORTED,
                    last_verified=state.verified_at,
                    reported_at=reported_at,
                    reason=(f"设备最后上报已超过 {duration}，已过期，不能视为实时状态；"
                            f"最后上报时间 {reported_at}（来源：设备最后上报）"),
                    summary=f"已过期（最后上报：{state.summary or '状态未知'}）",
                    expired=True,
                    is_local=False,
                    realtime=False,
                ))
            continue
        summaries.append(DeviceSummary(
            snapshot.device_id, snapshot.device_name, False, DEVICE_OK,
            f"设备最后上报时间 {reported_at}（非实时状态）", reported_at))
        ok_devices += 1
        for state in snapshot.repos:
            row_expired = False
            row_reason = ""
            try:
                verified_dt = parse_utc(state.verified_at)
            except ValueError as exc:
                row_expired = False
                row_reason = f"设备最后上报的最后核验时间无效：{exc}；状态未知"
            else:
                if _is_future(verified_dt, now_dt):
                    row_reason = (f"设备最后上报的最后核验时间晚于本机时间（{state.verified_at}），"
                                  "状态未知")
                elif (now_dt - verified_dt).total_seconds() > expiry:
                    row_expired = True
                    row_reason = (f"该仓库最后核验时间已超过 {duration}，已过期，不能视为实时状态；"
                                  f"最后上报时间 {reported_at}")
            if row_reason:
                rows.append(DeviceRepoRow(
                    repo_key=state.repo_key,
                    repo_name=state.repo_key,
                    branch=state.branch,
                    device_id=snapshot.device_id,
                    device_name=snapshot.device_name,
                    status=STATUS_UNKNOWN,
                    source=SOURCE_REPORTED,
                    last_verified=state.verified_at,
                    reported_at=reported_at,
                    reason=row_reason,
                    summary="状态未知",
                    expired=row_expired,
                    is_local=False,
                    realtime=False,
                ))
            else:
                rows.append(DeviceRepoRow(
                    repo_key=state.repo_key,
                    repo_name=state.repo_key,
                    branch=state.branch,
                    device_id=snapshot.device_id,
                    device_name=snapshot.device_name,
                    status=state.status,
                    source=SOURCE_REPORTED,
                    last_verified=state.verified_at,
                    reported_at=reported_at,
                    reason=(f"设备最后上报（非实时状态）：{state.summary or snapshot_summary(state)}；"
                            f"最后核验时间 {state.verified_at}"),
                    summary=state.summary or snapshot_summary(state),
                    expired=False,
                    is_local=False,
                    realtime=False,
                ))

    if other_count == 0:
        message = "快照远端暂无其他设备快照（仅本机快照），其他设备状态未知"
        other = DeviceSummary("", "其他设备", False, DEVICE_EMPTY, message)
        return DeviceOverview(
            enabled=True, state=DEVICE_EMPTY, message=message, generated_at=stamp,
            rows=_sort_rows(rows), devices=tuple(summaries + [other]))

    if issues["stale"] or issues["corrupted"]:
        state = "partial"
        parts = []
        if issues["stale"]:
            parts.append(f"过期设备 {issues['stale']} 台")
        if issues["corrupted"]:
            parts.append(f"损坏/无法读取快照 {issues['corrupted']} 个")
        message = (f"已读取其他设备快照（设备最后上报，非实时状态），"
                   f"其中{'、'.join(parts)}，相关状态按未知处理")
    else:
        state = DEVICE_OK
        message = (f"已读取 {other_count} 台其他设备快照（设备最后上报，非实时状态）；"
                   f"本机 {len(local_rows)} 个仓库为远端实测")
    return DeviceOverview(
        enabled=True, state=state, message=message, generated_at=stamp,
        rows=_sort_rows(rows), devices=tuple(summaries))


def _store_lock(workdir):
    key = str(Path(os.path.abspath(workdir)))
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


class SnapshotStore:
    """独立裸仓缓存的设备快照存储；只读写快照远端分支，不触碰业务仓库。"""

    def __init__(self, settings, workdir=None, *, protected_remotes=(), protected_paths=()):
        self.settings = settings
        self.workdir = Path(workdir) if workdir is not None else default_store_dir()
        self.protected_remotes = tuple(str(x).strip() for x in (protected_remotes or ()) if str(x).strip())
        self.protected_paths = tuple(Path(x) for x in (protected_paths or ()))
        self._lock = _store_lock(self.workdir)

    def validate_config(self):
        settings = self.settings.normalized()
        if not settings.enabled:
            raise DeviceSettingsError("多设备同步状态交换未开启，未访问网络或写入快照")
        self._check_workdir()
        if settings.remote:
            target_key = repo_key(settings.remote)
            for remote in self.protected_remotes:
                if repo_key(remote) == target_key:
                    raise DeviceSettingsError(
                        "设备快照设置无效：快照远端不能与业务代码远端相同或等价")
        return settings

    def _check_workdir(self):
        workdir = self.workdir
        if relay.linked(workdir):
            raise DeviceSettingsError("设备快照设置无效：快照缓存目录不能是符号链接")
        try:
            resolved = workdir.resolve() if workdir.exists() else Path(os.path.abspath(workdir))
        except OSError as exc:
            raise DeviceSettingsError(f"设备快照设置无效：无法解析快照缓存目录 · {exc}") from exc
        for base in self.protected_paths:
            try:
                base_resolved = base.resolve()
            except OSError:
                base_resolved = Path(os.path.abspath(base))
            if (resolved == base_resolved or base_resolved in resolved.parents
                    or resolved in base_resolved.parents):
                raise DeviceSettingsError("设备快照设置无效：快照缓存目录不能位于工作区或业务仓库内")
        if workdir.exists():
            if not workdir.is_dir():
                raise DeviceSettingsError("设备快照设置无效：快照缓存路径不是目录")
            if (workdir / ".git").exists():
                raise DeviceSettingsError("设备快照设置无效：快照缓存目录不能是已有工作仓库")
            entries = list(workdir.iterdir())
            if entries and not ((workdir / "HEAD").is_file() and (workdir / "objects").is_dir()):
                raise DeviceSettingsError("设备快照设置无效：快照缓存目录不是独立的裸仓库缓存")

    def _ensure_bare(self, settings):
        if not (self.workdir / "HEAD").is_file() or not (self.workdir / "objects").is_dir():
            if not self.workdir.exists():
                self.workdir.parent.mkdir(parents=True, exist_ok=True)
            relay.run(self.workdir.parent, "init", "--bare", "-b", settings.branch, str(self.workdir))
        base = str(self.workdir)
        for key, value in (("user.name", "RepoRelay"),
                           ("user.email", "reporelay@localhost"),
                           ("commit.gpgsign", "false")):
            relay.run(base, "config", key, value)
        url = _remote_url_for_git(settings.remote)
        current = relay.run(base, "config", "--get", "remote.origin.url", optional=True)
        if not current:
            relay.run(base, "remote", "add", "origin", url)
        elif current != url:
            relay.run(base, "remote", "set-url", "origin", url)
        return base

    def _check_key(self, key):
        if isinstance(key, Identity):
            key.check()
        elif key:
            path = Path(str(key)).expanduser()
            if not path.is_file() or path.suffix.lower() == ".pub":
                raise Stop("请选择存在的 SSH 私钥，不能使用 .pub 公钥")

    def _secret_paths(self, key):
        if isinstance(key, Identity):
            return (key.filename,) if key.filename else ()
        return (str(key),) if key else ()

    def _failure_state(self, message):
        lower = str(message).lower()
        if any(hint in lower for hint in _AUTH_HINTS):
            return DEVICE_AUTH_FAILED
        return DEVICE_OFFLINE

    def _failure_message(self, state, message, key):
        detail = redact(message, secret_paths=self._secret_paths(key))
        if state == DEVICE_AUTH_FAILED:
            return f"设备快照授权失败：{detail}（其他设备状态未知，未保存任何 token）"
        return f"无法访问设备快照远端：{detail}（其他设备状态未知）"

    def _fetch_tracking(self, base, branch, key):
        refspec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
        try:
            relay.run(base, "fetch", "--no-tags", "origin", refspec, key=key)
        except Stop as exc:
            text = str(exc).lower()
            if "couldn't find remote ref" in text or "could not find remote ref" in text:
                return ""
            raise
        try:
            return relay.run(base, "rev-parse", "--verify",
                             f"refs/remotes/origin/{branch}^{{commit}}")
        except Stop:
            return ""

    def _blob_at(self, base, commit, rel_path):
        if not commit:
            return ""
        try:
            return relay.run(base, "rev-parse", "--verify", f"{commit}:{rel_path}")
        except Stop:
            return ""

    def pull(self, key=""):
        try:
            settings = self.validate_config()
        except DeviceSettingsError as exc:
            state = DEVICE_DISABLED if "未开启" in str(exc) else DEVICE_INVALID
            return PullResult(False, state, message=str(exc))
        with self._lock:
            try:
                self._check_key(key)
            except (Stop, OSError) as exc:
                state = DEVICE_AUTH_FAILED
                return PullResult(False, state, message=self._failure_message(state, str(exc), key))
            try:
                base = self._ensure_bare(settings)
                tip = self._fetch_tracking(base, settings.branch, key)
            except (Stop, OSError) as exc:
                state = self._failure_state(str(exc))
                return PullResult(False, state, message=self._failure_message(state, str(exc), key))
            if not tip:
                return PullResult(True, DEVICE_EMPTY, message="快照远端暂无设备快照，其他设备状态未知")
            try:
                raw = relay.run(base, "ls-tree", "-r", "-z", tip, "--", settings.directory)
            except (Stop, OSError) as exc:
                state = self._failure_state(str(exc))
                return PullResult(False, state, message=self._failure_message(state, str(exc), key))
            prefix = settings.directory + "/"
            snapshots = []
            errors = []
            for record in raw.split("\0"):
                if not record or "\t" not in record:
                    continue
                meta, path = record.split("\t", 1)
                if not path.startswith(prefix) or not path.endswith(".json"):
                    continue
                stem = path[len(prefix):-5]
                if "/" in stem or not _DEVICE_ID_RE.fullmatch(stem):
                    errors.append(SnapshotReadError(path, stem, f"未知设备（{stem or 'snapshot'}）",
                                                    "快照路径或设备标识无效"))
                    continue
                fields = meta.split()
                if len(fields) != 3:
                    errors.append(SnapshotReadError(path, stem, f"未知设备（{stem}）",
                                                    "快照树条目格式无效"))
                    continue
                mode, kind, obj = fields
                if mode != "100644" or kind != "blob":
                    errors.append(SnapshotReadError(path, stem, f"未知设备（{stem}）",
                                                    "快照不是普通文件（拒绝链接或子模块）"))
                    continue
                try:
                    text = relay.run(base, "cat-file", "blob", obj)
                except UnicodeDecodeError:
                    errors.append(SnapshotReadError(path, stem, f"未知设备（{stem}）",
                                                    "快照文件不是有效的 UTF-8 文本"))
                    continue
                except (Stop, OSError) as exc:
                    errors.append(SnapshotReadError(path, stem, f"未知设备（{stem}）",
                                                    f"读取快照失败：{redact(exc)}"))
                    continue
                if len(text.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
                    errors.append(SnapshotReadError(path, stem, f"未知设备（{stem}）",
                                                    f"快照文件超过大小上限 {MAX_SNAPSHOT_BYTES} 字节"))
                    continue
                try:
                    data = json.loads(text)
                    snapshot = DeviceSnapshot.from_dict(data)
                except (json.JSONDecodeError, SnapshotFormatError, ValueError) as exc:
                    errors.append(SnapshotReadError(path, stem, f"未知设备（{stem}）",
                                                    f"快照格式无效：{exc}"))
                    continue
                if snapshot.device_id != stem:
                    errors.append(SnapshotReadError(
                        path, stem, snapshot.device_name or f"未知设备（{stem}）",
                        "快照设备 ID 与文件名不一致"))
                    continue
                snapshots.append(snapshot)
            if not snapshots and not errors:
                return PullResult(True, DEVICE_EMPTY,
                                  message="快照远端暂无设备快照，其他设备状态未知")
            return PullResult(True, DEVICE_OK, snapshots=tuple(snapshots),
                              errors=tuple(errors), message="已读取设备快照（设备最后上报，非实时状态）")

    def publish(self, snapshot, key="", *, is_current=None):
        def stale():
            return is_current is not None and not is_current()

        try:
            settings = self.validate_config()
        except DeviceSettingsError as exc:
            state = DEVICE_DISABLED if "未开启" in str(exc) else DEVICE_INVALID
            return PublishResult(False, state, message=str(exc))
        if not isinstance(snapshot, DeviceSnapshot):
            return PublishResult(False, DEVICE_INVALID, message="设备快照对象无效")
        if snapshot.device_id != settings.device_id:
            return PublishResult(False, DEVICE_INVALID,
                                 message="设备快照设置无效：快照设备 ID 与当前设备设置不一致")
        try:
            validated = DeviceSnapshot.from_dict(snapshot.to_dict())
        except SnapshotFormatError as exc:
            return PublishResult(False, DEVICE_INVALID, message=f"设备快照格式无效：{exc}")
        data = validated.to_json().encode("utf-8")
        if len(data) > MAX_SNAPSHOT_BYTES:
            return PublishResult(False, DEVICE_INVALID,
                                 message=f"设备快照超过大小上限 {MAX_SNAPSHOT_BYTES} 字节")
        with self._lock:
            if stale():
                return PublishResult(False, PUBLISH_STALE, message=PUBLISH_STALE_MESSAGE)
            try:
                self._check_key(key)
            except (Stop, OSError) as exc:
                state = DEVICE_AUTH_FAILED
                return PublishResult(False, state, message=self._failure_message(state, str(exc), key))
            rel_path = f"{settings.directory}/{validated.device_id}.json"
            initial_base = None
            for attempt in range(2):
                if stale():
                    return PublishResult(False, PUBLISH_STALE, message=PUBLISH_STALE_MESSAGE)
                try:
                    base = self._ensure_bare(settings)
                    base_sha = self._fetch_tracking(base, settings.branch, key)
                except (Stop, OSError) as exc:
                    state = self._failure_state(str(exc))
                    return PublishResult(False, state, message=self._failure_message(state, str(exc), key))
                if stale():
                    return PublishResult(False, PUBLISH_STALE, message=PUBLISH_STALE_MESSAGE)
                if attempt == 0:
                    initial_base = base_sha
                elif base_sha != initial_base:
                    before = self._blob_at(base, initial_base, rel_path)
                    after = self._blob_at(base, base_sha, rel_path)
                    if before != after:
                        return PublishResult(
                            False, "conflict",
                            message=("设备快照推送冲突：远端同设备文件已被另一台设备更新，未覆盖；"
                                     "请修改设备 ID 或确认是否有多台电脑使用相同设备 ID"))
                try:
                    commit, changed = self._build_snapshot_commit(
                        base, base_sha, rel_path, data, validated.device_id)
                except (Stop, OSError) as exc:
                    state = self._failure_state(str(exc))
                    return PublishResult(False, state, message=self._failure_message(state, str(exc), key))
                if not changed:
                    return PublishResult(True, DEVICE_OK, "设备快照未变化，无需推送", commit=base_sha)
                if stale():
                    return PublishResult(False, PUBLISH_STALE, message=PUBLISH_STALE_MESSAGE)
                try:
                    relay.run(base, "push", "--no-follow-tags", "origin",
                              f"{commit}:refs/heads/{settings.branch}", key=key)
                    return PublishResult(True, DEVICE_OK, "设备快照已上报", commit=commit)
                except (Stop, OSError) as exc:
                    text = str(exc)
                    state = self._failure_state(text)
                    if state == DEVICE_AUTH_FAILED:
                        return PublishResult(False, state,
                                             message=self._failure_message(state, text, key))
                    if any(hint in text.lower() for hint in _PUSH_REJECT_HINTS):
                        if attempt == 0:
                            continue
                        return PublishResult(
                            False, "conflict",
                            message=("设备快照推送冲突：远端持续更新，未覆盖其他设备文件，"
                                     f"请稍后重试（{redact(text, secret_paths=self._secret_paths(key))}）"))
                    return PublishResult(False, DEVICE_OFFLINE,
                                         message=self._failure_message(DEVICE_OFFLINE, text, key))
            return PublishResult(False, "conflict", message="设备快照推送冲突，未覆盖其他设备文件")

    def _build_snapshot_commit(self, base, base_sha, rel_path, data, device_id):
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp) / "index"
            if base_sha:
                relay.run(base, "read-tree", base_sha, index=index)
            blob = relay.run(base, "hash-object", "-w", "--stdin", data=data)
            relay.run(base, "update-index", "--add", "--cacheinfo",
                      "100644", blob, rel_path, index=index)
            tree = relay.run(base, "write-tree", index=index)
            if base_sha:
                base_tree = relay.run(base, "rev-parse", f"{base_sha}^{{tree}}")
                if tree == base_tree:
                    return base_sha, False
            args = ["commit-tree", tree]
            if base_sha:
                args += ["-p", base_sha]
            args += ["-m", f"设备快照更新 {device_id}"]
            commit = relay.run(base, *args)
        return commit, True


def report_snapshot(settings, local_statuses, *, key="", store=None, workdir=None,
                    protected_remotes=(), protected_paths=(), now=None, is_current=None):
    """显式上报当前设备快照；未开启时立即返回且不做任何网络/磁盘写入。"""
    if not settings or not settings.enabled:
        return PublishResult(False, DEVICE_DISABLED,
                             "多设备同步状态交换未开启，未访问网络或写入快照")
    try:
        normalized = settings.normalized().ensure_device()
    except DeviceSettingsError as exc:
        return PublishResult(False, DEVICE_INVALID, message=str(exc))
    try:
        snapshot = DeviceSnapshot.from_states(
            [s for s in (local_statuses or ()) if isinstance(s, RepoState)],
            device_id=normalized.device_id, device_name=normalized.device_name, now=now)
    except (SnapshotFormatError, DeviceSettingsError) as exc:
        return PublishResult(False, DEVICE_INVALID, message=f"设备快照设置无效：{exc}")
    if is_current is not None and not is_current():
        return PublishResult(False, PUBLISH_STALE, message=PUBLISH_STALE_MESSAGE)
    store = store or SnapshotStore(
        normalized, workdir, protected_remotes=protected_remotes, protected_paths=protected_paths)
    return store.publish(snapshot, key=key, is_current=is_current)


def collect_overview(settings, local_statuses=(), *, key="", store=None, workdir=None,
                     protected_remotes=(), protected_paths=(), now=None):
    """读取设备快照并聚合总览；未开启时不调用存储、不访问网络。"""
    raw_settings = settings or DeviceSettings()
    if not raw_settings.enabled:
        return build_overview(raw_settings, local_statuses, pull_result=None, now=now)
    try:
        normalized = raw_settings.normalized().ensure_device()
    except DeviceSettingsError as exc:
        result = PullResult(False, DEVICE_INVALID, message=str(exc))
        return build_overview(raw_settings, local_statuses, pull_result=result, now=now)
    if store is None:
        store = SnapshotStore(
            normalized, workdir, protected_remotes=protected_remotes, protected_paths=protected_paths)
    pull = store.pull(key)
    return build_overview(normalized, local_statuses, pull_result=pull, now=now)


def _dirty_count(path):
    raw = relay.run(path, "status", "--porcelain=v1", "-z", "--no-renames",
                    "--untracked-files=normal", "--ignore-submodules=none")
    return sum(1 for entry in raw.split("\0") if entry)


def _local_identity_info(path):
    branch = ""
    url = ""
    try:
        branch = relay.run(path, "symbolic-ref", "-q", "--short", "HEAD", optional=True) or ""
    except (Stop, OSError):
        branch = ""
    remote = ""
    if branch:
        try:
            remote = relay.run(path, "config", "--get", f"branch.{branch}.remote",
                               optional=True) or ""
        except (Stop, OSError):
            remote = ""
    if not remote:
        remote = "origin"
    try:
        url = relay.run(path, "remote", "get-url", remote, optional=True) or ""
    except (Stop, OSError):
        url = ""
    if not url and remote != "origin":
        try:
            url = relay.run(path, "remote", "get-url", "origin", optional=True) or ""
        except (Stop, OSError):
            url = ""
    return branch, url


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


def measure_repo(path, key="", *, now=None, fetch=True):
    """测量本机单个仓库状态；fetch=False 时完全离线，不产生「已同步」。"""
    path = Path(path)
    stamp = iso_utc(utc_now(now))
    verified_remote = bool(fetch)
    try:
        repo = relay.inspect(path)
    except MergeConflict as exc:
        branch, url = _local_identity_info(path)
        try:
            dirty = _dirty_count(path)
        except (Stop, OSError):
            dirty = 0
        return RepoState(
            repo_key=repo_key(url, path), branch=branch, status=STATUS_CONFLICT,
            dirty=dirty > 0, dirty_count=dirty, conflict=True, verified_at=stamp,
            summary="存在未解决合并冲突", reason=str(exc) or "存在未解决的合并冲突",
            repo_path=path, realtime=verified_remote, verified_remote=verified_remote)
    except MergePending as exc:
        branch, url = _local_identity_info(path)
        try:
            dirty = _dirty_count(path)
        except (Stop, OSError):
            dirty = 0
        return RepoState(
            repo_key=repo_key(url, path), branch=branch, status=STATUS_UNKNOWN,
            dirty=dirty > 0, dirty_count=dirty, conflict=False, verified_at=stamp,
            summary="合并待提交", reason=str(exc) or "合并待提交，请核对后执行 git merge --continue",
            repo_path=path, realtime=verified_remote, verified_remote=verified_remote)
    except (Stop, OSError) as exc:
        branch, url = _local_identity_info(path)
        try:
            dirty = _dirty_count(path)
        except (Stop, OSError):
            dirty = 0
        return RepoState(
            repo_key=repo_key(url, path), branch=branch, status=STATUS_UNKNOWN,
            dirty=dirty > 0, dirty_count=dirty, verified_at=stamp,
            summary="状态未知", reason=f"无法读取仓库状态：{exc}；状态未知",
            repo_path=path, realtime=verified_remote, verified_remote=verified_remote)

    try:
        dirty = _dirty_count(path)
    except (Stop, OSError) as exc:
        return RepoState(
            repo_key=repo_key(repo.url, path), branch=repo.branch, status=STATUS_UNKNOWN,
            verified_at=stamp, summary="状态未知",
            reason=f"读取本地状态失败：{exc}；状态未知",
            repo_path=path, realtime=verified_remote, verified_remote=verified_remote)

    if not fetch:
        if dirty > 0:
            return RepoState(
                repo_key=repo_key(repo.url, path), branch=repo.branch, status=STATUS_DIRTY,
                dirty=True, dirty_count=dirty, verified_at=stamp,
                summary=f"本机未提交 {dirty} 项（未核验远端）",
                reason="多设备同步状态交换未开启且未核验远端；本机存在未提交改动，状态未知",
                repo_path=path, realtime=False, verified_remote=False)
        return RepoState(
            repo_key=repo_key(repo.url, path), branch=repo.branch, status=STATUS_UNKNOWN,
            verified_at=stamp, summary="状态未知（未核验远端）",
            reason="未开启多设备状态交换且未核验远端，状态未知（本地干净）",
            repo_path=path, realtime=False, verified_remote=False)

    try:
        upstream = relay.fetch(repo, key, allow_new=True)
    except (Stop, OSError) as exc:
        branch, url = _local_identity_info(path)
        try:
            current_dirty = _dirty_count(path)
        except (Stop, OSError):
            current_dirty = dirty
        return RepoState(
            repo_key=repo_key(url or repo.url, path), branch=branch or repo.branch,
            status=STATUS_UNKNOWN, dirty=current_dirty > 0, dirty_count=current_dirty,
            verified_at=stamp, summary="状态未知（远端核验失败）",
            reason=f"远端核验失败：{exc}；状态未知，未沿用旧值",
            repo_path=path, realtime=True, verified_remote=True)

    try:
        after = relay.inspect(path)
    except MergeConflict as exc:
        branch, url = _local_identity_info(path)
        try:
            current_dirty = _dirty_count(path)
        except (Stop, OSError):
            current_dirty = dirty
        return RepoState(
            repo_key=repo_key(url or repo.url, path), branch=branch or repo.branch,
            status=STATUS_CONFLICT, dirty=current_dirty > 0, dirty_count=current_dirty,
            conflict=True, verified_at=stamp, summary="存在未解决合并冲突",
            reason=str(exc) or "存在未解决的合并冲突",
            repo_path=path, realtime=True, verified_remote=True)
    except MergePending as exc:
        branch, url = _local_identity_info(path)
        try:
            current_dirty = _dirty_count(path)
        except (Stop, OSError):
            current_dirty = dirty
        return RepoState(
            repo_key=repo_key(url or repo.url, path), branch=branch or repo.branch,
            status=STATUS_UNKNOWN, dirty=current_dirty > 0, dirty_count=current_dirty,
            conflict=False, verified_at=stamp, summary="合并待提交",
            reason=str(exc) or "合并待提交，请核对后执行 git merge --continue",
            repo_path=path, realtime=True, verified_remote=True)
    except (Stop, OSError) as exc:
        branch, url = _local_identity_info(path)
        try:
            current_dirty = _dirty_count(path)
        except (Stop, OSError):
            current_dirty = dirty
        return RepoState(
            repo_key=repo_key(url or repo.url, path), branch=branch or repo.branch,
            status=STATUS_UNKNOWN, dirty=current_dirty > 0, dirty_count=current_dirty,
            verified_at=stamp, summary="状态未知（测量期间仓库变化）",
            reason=f"远端核验期间仓库状态发生变化或无法读取：{exc}；状态未知，请刷新重试",
            repo_path=path, realtime=True, verified_remote=True)

    try:
        after_dirty = _dirty_count(path)
    except (Stop, OSError) as exc:
        return RepoState(
            repo_key=repo_key(after.url, path), branch=after.branch,
            status=STATUS_UNKNOWN, verified_at=stamp, summary="状态未知（测量期间仓库变化）",
            reason=f"远端核验后读取本地状态失败：{exc}；状态未知，请刷新重试",
            repo_path=path, realtime=True, verified_remote=True)
    if (after.branch != repo.branch or after.remote != repo.remote
            or after.target != repo.target or after.url != repo.url):
        return RepoState(
            repo_key=repo_key(after.url or repo.url, path), branch=after.branch,
            status=STATUS_UNKNOWN, dirty=after_dirty > 0, dirty_count=after_dirty,
            verified_at=stamp, summary="状态未知（测量期间仓库变化）",
            reason="远端核验期间当前分支或远端配置发生变化，状态未知，请刷新重试",
            repo_path=path, realtime=True, verified_remote=True)
    repo = after
    dirty = after_dirty
    try:
        ahead, behind = _ahead_behind(path, repo.head, upstream)
    except (Stop, OSError, ValueError) as exc:
        return RepoState(
            repo_key=repo_key(repo.url, path), branch=repo.branch, status=STATUS_UNKNOWN,
            dirty=dirty > 0, dirty_count=dirty, verified_at=stamp,
            summary="状态未知（差异计算失败）",
            reason=f"计算远端差异失败：{exc}；状态未知，未沿用旧值",
            repo_path=path, realtime=True, verified_remote=True)

    diverged = ahead > 0 and behind > 0
    if diverged:
        status = STATUS_DIVERGED
        summary = f"分叉：本地领先 {ahead}，远端领先 {behind} 个提交"
        reason = f"本地与远端分叉（本地领先 {ahead}，远端领先 {behind}），需手动整合"
        if repo.head and upstream:
            try:
                if not relay.run(path, "merge-base", repo.head, upstream, optional=True):
                    reason = "本地与远端无共同历史，需手动核对整合"
            except (Stop, OSError):
                pass
    elif dirty > 0:
        status = STATUS_DIRTY
        parts = [f"本机未提交 {dirty} 项"]
        if ahead:
            parts.append(f"待推送 {ahead} 个提交")
        if behind:
            parts.append(f"待拉取 {behind} 个提交")
        summary = " · ".join(parts)
        reason = f"本机有 {dirty} 项未提交改动，未满足已同步条件"
        if ahead:
            reason += f"；本地领先远端 {ahead} 个提交，待推送"
        if behind:
            reason += f"；远端领先本地 {behind} 个提交，待拉取"
    elif ahead > 0:
        status = STATUS_AHEAD
        summary = (f"待推送 {ahead} 个提交" if upstream
                   else f"远端尚无该分支，待推送 {ahead} 个提交")
        reason = f"本地领先远端 {ahead} 个提交，待推送"
    elif behind > 0:
        status = STATUS_BEHIND
        summary = f"待拉取 {behind} 个提交"
        reason = f"远端领先本地 {behind} 个提交，待拉取"
    else:
        status = STATUS_SYNCED
        if not upstream and not repo.head:
            summary = "空仓库，远端尚无分支"
            reason = "远端尚无该分支，本地也无提交，视为已同步"
        else:
            summary = "与远端一致，本地干净"
            reason = "已通过远端实测核验：与远端一致且本地无未提交改动"
    return RepoState(
        repo_key=repo_key(repo.url, path), branch=repo.branch, status=status,
        dirty=dirty > 0, dirty_count=dirty, ahead=ahead, behind=behind,
        diverged=diverged, conflict=False, verified_at=stamp,
        summary=summary, reason=reason, repo_path=path,
        realtime=True, verified_remote=True)


@dataclass(frozen=True)
class WorkspaceMeasurement:
    repos: tuple[RepoState, ...] = ()
    errors: tuple[str, ...] = ()


def measure_workspace(root, *, key="", identity_for=None, now=None, fetch=True, exclude=None):
    """复用 relay.scan 测量工作区仓库；exclude(path) 为真时在凭证解析与测量前跳过。"""
    try:
        paths, scan_errors = relay.scan(root)
    except (Stop, OSError) as exc:
        return WorkspaceMeasurement((), (str(exc),))
    states = []
    for path in sorted(paths):
        if exclude is not None and exclude(path):
            continue
        chosen = identity_for(path) if identity_for is not None else key
        states.append(measure_repo(path, chosen, now=now, fetch=fetch))
    return WorkspaceMeasurement(tuple(states), tuple(scan_errors))


def filter_rows(rows, *, risk_only=False, device="", status="", query=""):
    """按设备、风险/状态、关键字筛选总览行。"""
    needle = str(query or "").strip().casefold()
    result = []
    for row in rows:
        if risk_only and not row.is_risk:
            continue
        if device and row.device_key != device:
            continue
        if status and status != "any":
            if status == "risk":
                if not row.is_risk:
                    continue
            elif status == "expired":
                if not row.expired:
                    continue
            elif row.status != status:
                continue
        if needle:
            haystack = " ".join((
                row.repo_key, row.repo_name, row.branch, row.device_name,
                row.status_label, row.source_label, row.reason, row.summary,
            )).casefold()
            if needle not in haystack:
                continue
        result.append(row)
    return result
