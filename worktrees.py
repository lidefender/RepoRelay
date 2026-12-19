"""关联工作树扫描、空闲时间评估与安全清理核心（绝不删主仓库/分支/提交）。"""
from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from relay import OUTPUT, Stop, inside_worktree, is_worktree, linked, run

DEFAULT_IDLE_DAYS = 7
DEFAULT_MAX_WALK_FILES = 2000


@dataclass(frozen=True)
class WorktreeEntry:
    repo_path: Path
    wt_path: Path
    head: str
    branch: str
    detached: bool
    locked: bool
    locked_reason: str
    prunable: bool
    prunable_reason: str
    exists: bool
    dirty_count: int
    last_activity_ts: float | None
    idle_days: float | None
    activity_truncated: bool = False
    error: str = ""

    @property
    def is_missing(self) -> bool:
        return self.prunable or not self.exists

    @property
    def status_label(self) -> str:
        if self.locked:
            return f"已锁定 · {self.locked_reason}" if self.locked_reason else "已锁定"
        if self.error:
            return f"状态异常 · {self.error}"
        if self.is_missing:
            return "目录已失效（可清理记录）"
        if self.dirty_count > 0:
            return f"有 {self.dirty_count} 项未提交/未跟踪改动"
        if self.activity_truncated:
            return "干净（文件过多未全遍历，不自动勾选）"
        return "干净"


def is_auto_selected(entry: WorktreeEntry, days: int = DEFAULT_IDLE_DAYS) -> bool:
    if entry.locked or entry.error:
        return False
    if entry.is_missing:
        return True
    if entry.dirty_count > 0:
        return False
    if entry.activity_truncated or entry.idle_days is None:
        return False
    return entry.idle_days >= days


def _parse_porcelain_records(raw: str, *, nul_delimited: bool) -> list[dict]:
    records: list[dict] = []
    if nul_delimited:
        # git worktree list --porcelain -z 以空字段分隔记录
        cur: dict | None = None
        for token in raw.split("\0"):
            if not token:
                if cur and cur.get("worktree"):
                    records.append(cur)
                cur = None
                continue
            if cur is None:
                cur = {"worktree": "", "head": "", "branch": "", "detached": False,
                       "bare": False, "locked": False, "locked_reason": "",
                       "prunable": False, "prunable_reason": ""}
            _apply_attr(cur, token)
        if cur and cur.get("worktree"):
            records.append(cur)
        return records

    cur = None
    for line in raw.splitlines():
        if not line.strip():
            if cur and cur.get("worktree"):
                records.append(cur)
            cur = None
            continue
        if cur is None:
            cur = {"worktree": "", "head": "", "branch": "", "detached": False,
                   "bare": False, "locked": False, "locked_reason": "",
                   "prunable": False, "prunable_reason": ""}
        _apply_attr(cur, line)
    if cur and cur.get("worktree"):
        records.append(cur)
    return records


def _apply_attr(cur: dict, line: str):
    if line.startswith("worktree "):
        cur["worktree"] = line[9:]
    elif line.startswith("HEAD "):
        cur["head"] = line[5:]
    elif line.startswith("branch "):
        ref = line[7:]
        cur["branch"] = ref[11:] if ref.startswith("refs/heads/") else ref
    elif line == "detached":
        cur["detached"] = True
    elif line == "bare":
        cur["bare"] = True
    elif line == "locked":
        cur["locked"] = True
    elif line.startswith("locked "):
        cur["locked"] = True
        cur["locked_reason"] = line[7:]
    elif line == "prunable":
        cur["prunable"] = True
    elif line.startswith("prunable "):
        cur["prunable"] = True
        cur["prunable_reason"] = line[9:]


def _list_worktree_records(repo_path: Path) -> list[dict]:
    try:
        raw = run(repo_path, "worktree", "list", "--porcelain", "-z")
        return _parse_porcelain_records(raw, nul_delimited=True)
    except Stop:
        raw = run(repo_path, "-c", "core.quotePath=false", "worktree", "list", "--porcelain")
        return _parse_porcelain_records(raw, nul_delimited=False)


def _norm_path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _measure_activity(wt_path: Path, *, dirty_paths: list[str],
                      max_walk_files: int) -> tuple[float | None, bool]:
    latest: float | None = None

    def bump(ts: float):
        nonlocal latest
        if latest is None or ts > latest:
            latest = ts

    # 1. 最新提交时间
    try:
        ct = run(wt_path, "log", "-1", "--format=%ct", optional=True).strip()
        if ct.isdigit():
            bump(float(ct))
    except (Stop, OSError, ValueError):
        pass

    # 2. 工作树 Git 元数据目录 / HEAD / index mtime
    try:
        gd_raw = run(wt_path, "rev-parse", "--path-format=absolute", "--git-dir").rstrip("\r\n")
        gd = Path(gd_raw)
        for p in (gd, gd / "HEAD", gd / "index", gd / "logs" / "HEAD"):
            if p.exists():
                try:
                    bump(p.stat().st_mtime)
                except OSError:
                    pass
    except (Stop, OSError):
        pass

    # 3. 脏文件与未跟踪文件 mtime
    for rel in dirty_paths:
        fp = wt_path / rel
        if fp.exists() and not linked(fp):
            try:
                bump(fp.stat().st_mtime)
            except OSError:
                pass

    # 4. 工作树目录本身及常规文件 mtime（跳过常见构建目录与链接，限制上限防卡顿）
    try:
        bump(wt_path.stat().st_mtime)
    except OSError:
        pass
    skip_dirs = {d.lower() for d in OUTPUT} | {".git"}
    walked = 0
    truncated = False
    for base, dirs, files in os.walk(wt_path, followlinks=False):
        base_p = Path(base)
        dirs[:] = sorted(
            d for d in dirs if d.lower() not in skip_dirs and not linked(base_p / d)
        )
        for fname in files:
            walked += 1
            if walked > max_walk_files:
                truncated = True
                break
            fp = base_p / fname
            if linked(fp):
                continue
            try:
                bump(fp.stat().st_mtime)
            except OSError:
                pass
        if truncated:
            break
    return latest, truncated


def _inspect_dirty(wt_path: Path) -> tuple[int, list[str]]:
    # 不传 -uno：未跟踪草稿文件必须计入 dirty_count
    raw = run(wt_path, "status", "--porcelain=v1", "-z", "--no-renames",
              "--ignore-submodules=none")
    items = [entry[3:] for entry in raw.split("\0") if entry and len(entry) >= 4]
    return len(items), items


def collect_candidate_repos(paths) -> list[Path]:
    result: list[Path] = []
    seen: set[str] = set()
    for raw in paths:
        if not raw:
            continue
        p = Path(raw)
        if not p.is_dir() or linked(p) or not (p / ".git").exists() or linked(p / ".git"):
            continue
        try:
            if is_worktree(p) or inside_worktree(p.parent):
                continue
        except (Stop, OSError):
            continue
        key = _norm_path_key(p.resolve())
        if key not in seen:
            seen.add(key)
            result.append(p.resolve())
    return result


def scan_worktrees(repo_paths, *, now: float | None = None,
                   max_walk_files: int = DEFAULT_MAX_WALK_FILES) -> tuple[list[WorktreeEntry], list[str]]:
    now_ts = time.time() if now is None else now
    repos = collect_candidate_repos(repo_paths)
    entries: list[WorktreeEntry] = []
    errors: list[str] = []

    for repo_path in repos:
        try:
            records = _list_worktree_records(repo_path)
        except (Stop, OSError) as exc:
            errors.append(f"【{repo_path.name}】无法读取工作树列表 · {exc}")
            continue
        repo_resolved = repo_path.resolve()
        for idx, rec in enumerate(records):
            if idx == 0 or rec.get("bare"):
                continue
            wt_path = Path(rec["worktree"])
            try:
                wt_resolved = wt_path.resolve()
            except OSError:
                wt_resolved = wt_path
            if wt_resolved == repo_resolved:
                continue

            branch = "游离 HEAD" if rec.get("detached") or not rec.get("branch") else rec["branch"]
            locked = bool(rec.get("locked"))
            prunable = bool(rec.get("prunable")) and not locked
            exists = wt_path.is_dir() and not linked(wt_path)
            dirty_count = 0
            last_ts: float | None = None
            idle_days: float | None = None
            truncated = False
            err_msg = ""

            if exists and not prunable:
                try:
                    if not is_worktree(wt_path):
                        err_msg = "无法确认为关联工作树"
                    else:
                        dirty_count, dirty_files = _inspect_dirty(wt_path)
                        last_ts, truncated = _measure_activity(
                            wt_path, dirty_paths=dirty_files, max_walk_files=max_walk_files
                        )
                        if last_ts is not None:
                            idle_days = max(0.0, (now_ts - last_ts) / 86400.0)
                except (Stop, OSError) as exc:
                    err_msg = str(exc)

            entries.append(WorktreeEntry(
                repo_path=repo_path,
                wt_path=wt_path,
                head=rec.get("head", ""),
                branch=branch,
                detached=bool(rec.get("detached")),
                locked=locked,
                locked_reason=rec.get("locked_reason", ""),
                prunable=prunable,
                prunable_reason=rec.get("prunable_reason", ""),
                exists=exists,
                dirty_count=dirty_count,
                last_activity_ts=last_ts,
                idle_days=idle_days,
                activity_truncated=truncated,
                error=err_msg,
            ))

    entries.sort(key=lambda e: (e.locked, not e.is_missing, -(e.idle_days or -1.0), str(e.wt_path)))
    return entries, errors


def _remove_single_prunable_admin(repo_path: Path, wt_path: Path) -> bool:
    """精确移除单个失效工作树的元数据目录，不波及同仓其他未勾选的 prunable 记录。"""
    common_raw = run(repo_path, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip("\r\n")
    admin_root = Path(common_raw) / "worktrees"
    if not admin_root.is_dir():
        return False
    expected_gitdir = _norm_path_key(wt_path / ".git")
    for sub in sorted(admin_root.iterdir()):
        if not sub.is_dir() or linked(sub):
            continue
        gitdir_file = sub / "gitdir"
        if not gitdir_file.is_file() or linked(gitdir_file):
            continue
        recorded = gitdir_file.read_text(encoding="utf-8", errors="replace").strip()
        if not recorded:
            continue
        rec_path = Path(recorded) if Path(recorded).is_absolute() else (sub / recorded)
        if _norm_path_key(rec_path) == expected_gitdir:
            if (sub / "locked").exists():
                raise Stop(f"工作树已被锁定，拒绝清理：{wt_path}")
            shutil.rmtree(sub)
            return True
    return False


def remove_worktree(entry: WorktreeEntry, *, force_dirty: bool = False) -> str:
    """安全移除单个关联工作树；不删主仓库、不删分支或提交。"""
    repo_path = entry.repo_path
    wt_path = entry.wt_path
    repo_resolved = repo_path.resolve()
    try:
        wt_resolved = wt_path.resolve()
    except OSError:
        wt_resolved = wt_path
    if wt_resolved == repo_resolved or wt_resolved in repo_resolved.parents:
        raise Stop(f"安全拦截：禁止删除主仓库或其上级目录 · {wt_path}")
    if linked(wt_path):
        raise Stop(f"安全拦截：目标路径为符号链接或重解析点 · {wt_path}")

    # 实时复查当前 worktree 记录（防止扫描后被锁定）
    records = _list_worktree_records(repo_path)
    target_key = _norm_path_key(wt_path)
    live_rec = next(
        (r for i, r in enumerate(records) if i > 0 and _norm_path_key(Path(r["worktree"])) == target_key),
        None,
    )
    if live_rec is None:
        return "工作树记录已不存在，无需清理"
    if live_rec.get("locked"):
        reason = live_rec.get("locked_reason", "")
        raise Stop(f"工作树已锁定，未清理：{wt_path}" + (f" · {reason}" if reason else ""))

    if not wt_path.exists():
        removed = _remove_single_prunable_admin(repo_path, wt_path)
        if not removed:
            raise Stop(f"未找到匹配的失效工作树元数据：{wt_path}")
        return f"已清理失效记录 · {wt_path.name}"

    if not wt_path.is_dir() or not is_worktree(wt_path):
        raise Stop(f"目标不是有效的关联工作树，已拒绝删除：{wt_path}")

    dirty_count, _ = _inspect_dirty(wt_path)
    if dirty_count > 0 and not force_dirty:
        raise Stop(f"工作树存在 {dirty_count} 项未提交/未跟踪改动，已拒绝清理：{wt_path}")

    cmd = ["worktree", "remove"]
    if force_dirty:
        cmd.append("--force")
    cmd.append(str(wt_path))
    run(repo_path, *cmd)
    if wt_path.exists():
        raise Stop(f"执行移除后目录仍存在，请手动核对：{wt_path}")
    return f"已清理工作树 · {wt_path.name}（分支与提交已保留）"


def format_timestamp(ts: float | None) -> str:
    if ts is None:
        return "—"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
